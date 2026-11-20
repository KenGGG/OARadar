"""Durable per-run count-only Feishu receipts for newly discovered Done items."""
import json
import subprocess
import os
from pathlib import Path
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.archive.writer import atomic_write_bytes
from oa_knowledge.db.models import OperationJob, OAManifestItem, OAItem, PipelineTask
from oa_knowledge.web.delivery_facts import delivery_facts
from oa_knowledge.notifications.feishu_service import FeishuService
from oa_knowledge.notifications.models import DeliveryResult


KENRADAR_RECEIPT_CODE = r'''
import json,sys
from urllib.parse import urlsplit
try:
 from kenradar.core.config import load_config
 c=load_config(sys.argv[1]);url=c.feishu_webhook_url;p=urlsplit(url)
 ready=bool(c.get('notification.enabled',False) and c.get('notification.channels.feishu.enabled',False) and p.scheme=='https' and p.hostname in ('open.feishu.cn','open.feishu.com','www.feishu.cn') and p.path.startswith('/open-apis/bot/'))
 if not ready:
  print(json.dumps({'status':'missing_kenradar_channel'}));sys.exit(0)
 if sys.argv[2]=='check':
  print(json.dumps({'status':'ready'}));sys.exit(0)
 import requests
 payload=json.load(sys.stdin)
 with requests.Session() as session:
  session.trust_env=False
  response=session.post(url,json=payload,timeout=30,allow_redirects=False)
  body=response.json() if response.status_code==200 else {}
  status='sent' if response.status_code==200 and body.get('code',body.get('StatusCode',-1))==0 else 'unknown_outcome'
 print(json.dumps({'status':status}))
except Exception:
 print(json.dumps({'status':'unknown_outcome'}))
'''


class KenRadarReceiptService:
    """Use KenRadar's effective channel in its own environment; copy no secrets."""
    def __init__(self, config):
        self.config = config

    def _invoke(self, mode, message=None):
        try:
            root = Path(self.config['project_root'])
            result = subprocess.run([str(root/'.venv/python.exe'), '-X', 'utf8', '-c',
                KENRADAR_RECEIPT_CODE, str(root/'config/config.yaml'), mode], cwd=root,
                input=json.dumps(message,ensure_ascii=False) if message else '', capture_output=True,
                text=True, encoding='utf8', timeout=60,
                env={**os.environ,'PYTHONUTF8':'1','PYTHONIOENCODING':'utf-8'},
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            return json.loads(result.stdout)['status'] if result.returncode == 0 else 'unknown_outcome'
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
            return 'unknown_outcome'

    def runtime_state(self):
        return self._invoke('check')

    def send(self, message):
        status = self._invoke('send',message)
        return DeliveryResult(status,False,error_code=None if status=='sent' else 'kenradar_send_unconfirmed')


class HermesReceiptService:
    def __init__(self, config):
        self.config = config

    def runtime_state(self):
        return 'ready' if Path(self.config.get('executable', '')).is_file() and self.config.get('target') else 'missing_hermes_target'

    def send(self, message):
        try:
            result = subprocess.run([self.config['executable'], '-p', self.config['profile'], 'send',
                '--to', self.config['target'], '--file', '-', '--quiet'],
                input=message['content']['text'], capture_output=True, text=True, encoding='utf8',
                env={**os.environ, 'PYTHONUTF8':'1', 'PYTHONIOENCODING':'utf-8'},
                timeout=90, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            return DeliveryResult('sent' if result.returncode == 0 else 'unknown_outcome', False,
                                  error_code=None if result.returncode == 0 else 'hermes_send_unconfirmed')
        except (subprocess.TimeoutExpired, OSError):
            return DeliveryResult('unknown_outcome', False, error_code='hermes_transport_unconfirmed')


def poll_daily_reports(settings, engine, state, now):
    from oa_knowledge.platform_lock import lock_exclusive
    settings.runtime_root.mkdir(parents=True, exist_ok=True)
    with (settings.runtime_root / 'daily-done-report.lock').open('a+') as lock:
        try:
            lock_exclusive(lock.fileno())
        except BlockingIOError:
            return
        _poll_daily_reports(settings, engine, state, now)


def _poll_daily_reports(settings, engine, state, now):
    _poll_failure_reports(settings, engine, state, now)
    root = settings.runtime_root / 'daily-done-reports'
    root.mkdir(parents=True, exist_ok=True)
    identity = state.get('inventory_job_id')
    download_id = state.get('download_job_id')
    if identity and download_id and 'baseline_keys' in state and state.get('phase') == 'finished':
        path = root / f'{identity}.json'
        if not path.exists():
            with Session(engine) as db:
                inventory = db.get(OperationJob, identity)
                if inventory and inventory.status == 'completed':
                    keys = sorted(set(json.loads(inventory.parameters_json).get('keys', [])) - set(state.get('baseline_keys', [])))
                    record = dict(inventory_job_id=identity, download_job_id=download_id, date=state.get('run_date'), keys=keys, status='waiting', attempts=0)
                    atomic_write_bytes(json.dumps(record).encode(), root, path.name)
    for path in root.glob('*.json'):
        record = json.loads(path.read_text(encoding='utf8'))
        if record['status'] in {'sent', 'sending', 'unknown', 'failed'}:
            continue
        if record.get('retry_at') and now < datetime.fromisoformat(record['retry_at']):
            continue
        keys = record['keys']
        with Session(engine) as db:
            download = db.get(OperationJob, record['download_job_id'])
            if not download or download.status not in {'completed', 'failed'}:
                continue
            active = db.scalar(select(PipelineTask.id).where(PipelineTask.logical_item_key.in_(keys),
                PipelineTask.queue_name == 'markdown_delivery', PipelineTask.status.in_(['queued','local_queued','running','paused'])).limit(1))
            if active:
                continue
            manifests = list(db.scalars(select(OAManifestItem).where(OAManifestItem.oa_item_key.in_(keys))))
            items = list(db.scalars(select(OAItem).where(OAItem.oa_item_key.in_(keys))))
            facts = [delivery_facts(db, item) for item in items]
            downloaded = sum(m.processing_status == 'downloaded' for m in manifests)
            empty = sum(m.processing_status == 'no_attachment' for m in manifests)
            excluded = sum(m.processing_status == 'skipped' for m in manifests)
            md = sum(f['expected'] > 0 and f['successful'] == f['expected'] for f in facts)
            classified = sum(f['classification_status'] == 'classified' for f in facts)
            files = sum(f['successful'] for f in facts)
            expected = sum(f['expected'] for f in facts)
        counts = dict(discovered=len(keys), downloaded=downloaded, no_attachment=empty, excluded=excluded,
                      md_items=md, md_files=files, expected_files=expected, classified=classified,
                      classification_unfinished=max(0,len(keys)-excluded-classified),
                      download_unfinished=max(0,len(keys)-downloaded-empty-excluded))
        record['counts'] = counts
        text = (f"OARadar 每日新增 OA 处理汇总 · {record['date']}\n"
                f"发现新增事项：{len(keys)} 项\n附件下载成功：{downloaded} 项\n"
                f"无附件：{empty} 项；按规则排除：{excluded} 项\n"
                f"完整 MD 化：{md} 项；成功 MD 附件：{files}/{expected} 份\n"
                f"分类成功：{classified} 项\n"
                f"下载未完成：{counts['download_unfinished']} 项；分类失败或待复核：{counts['classification_unfinished']} 项\n"
                "统计仅针对本轮新增事项；有异常不代表全部处理成功。")
        _send_report(settings, root, path, record, text, now)


def _send_report(settings, root, path, record, text, now):
    transport_path = settings.runtime_root / 'daily-report-settings.json'
    config = json.loads(transport_path.read_text(encoding='utf8')) if transport_path.exists() else {}
    service = (KenRadarReceiptService(config) if config.get('transport') == 'kenradar' else
               HermesReceiptService(config) if config.get('transport') == 'hermes' else FeishuService(settings))
    if service.runtime_state() != 'ready':
        record['status'] = 'waiting_config'
        atomic_write_bytes(json.dumps(record).encode(), root, path.name)
        return
    # Persist before network I/O. A crash or ambiguous timeout must never
    # blindly duplicate a notification. Reports survive the next daily run.
    record.update(status='sending', attempts=record['attempts']+1)
    atomic_write_bytes(json.dumps(record).encode(), root, path.name)
    result = service.send({'msg_type':'text','content':{'text':text}})
    record['status'] = 'sent' if result.status == 'sent' else 'retry_wait' if result.retryable and record['attempts'] < 3 else 'unknown' if result.status == 'unknown_outcome' else 'failed'
    record['error_code'] = result.error_code
    record['updated_at'] = now.isoformat()
    if record['status'] == 'retry_wait':
        record['retry_at'] = (now+timedelta(minutes=5*record['attempts'])).isoformat()
    atomic_write_bytes(json.dumps(record).encode(), root, path.name)


def _poll_failure_reports(settings, engine, state, now):
    root = settings.runtime_root / 'daily-done-alerts'
    root.mkdir(parents=True, exist_ok=True)
    status = state.get('status')
    identity = state.get('inventory_job_id')
    if identity and status in {'failed', 'auth_required', 'controller_error', 'partial'}:
        phase = state.get('phase', 'unknown')
        path = root / f'{identity}-{phase}-{status}.json'
        if not path.exists():
            with Session(engine) as db:
                job = db.get(OperationJob, state.get('download_job_id') if phase == 'download' else identity)
                current, total = (job.progress_current or 0, job.progress_total) if job else (0, None)
            # Never put raw errors, titles, OA identifiers or URLs in messages.
            reason = {'partial': '部分附件下载失败，已成功的附件继续本地处理', 'failed': '同步任务失败，尚未完成', 'auth_required': '自动登录未成功，需要检查本机登录状态',
                      'controller_error': '同步调度异常，正在保留断点重试'}[status]
            text = (f"OARadar 已办同步异常 · {state.get('run_date', '未知日期')}\n"
                    f"状态：{reason}\n清单或下载进度：{current}/{total if total is not None else '未知'} 项\n"
                    "本轮不能视为同步完成。断点已保留；恢复处理结束后另发结果汇总。")
            record = dict(status='waiting', attempts=0, text=text)
            atomic_write_bytes(json.dumps(record, ensure_ascii=False).encode(), root, path.name)
    for path in root.glob('*.json'):
        record = json.loads(path.read_text(encoding='utf8'))
        if record['status'] in {'sent', 'sending', 'unknown', 'failed'}:
            continue
        if record.get('retry_at') and now < datetime.fromisoformat(record['retry_at']):
            continue
        _send_report(settings, root, path, record, record['text'], now)
