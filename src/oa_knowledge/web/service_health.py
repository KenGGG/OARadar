"""One local inventory for desktop workers and systemd units."""
from datetime import datetime, timezone
import json

from oa_knowledge.web.local_conversion import process_running


def service_health(settings):
    from oa_knowledge.web.schedule_views import SYSTEMD_UNITS, _unit_detail
    services = []
    for name, filename, owner in (
        ('OA 任务执行器', 'operation-worker.json', 'worker'),
        ('桌面采集', 'desktop-collection.json', 'desktop_collection'),
        ('本地交付', 'local-delivery-worker.json', 'local_delivery_worker'),
        ('每日已办同步', 'daily-done.json', 'daily_done'),
    ):
        entry = {'name': name, 'owner': owner, 'state': 'not_registered', 'pid': None, 'status': None,
                 'heartbeat_at': None, 'next_run_at': None, 'last_success_at': None,
                 'reason': '未发现本地服务登记'}
        try:
            raw = json.loads((settings.runtime_root / filename).read_text(encoding='utf8'))
            alive = process_running(int(raw['pid']))
            beat = raw.get('heartbeat_at')
            stale = False
            if beat:
                timestamp = datetime.fromisoformat(beat)
                stale = not 0 <= (datetime.now(timezone.utc) - timestamp).total_seconds() <= 120
            state = ('stopped' if alive is False else 'stale' if stale else 'running' if alive is True and beat
                     else 'heartbeat_only' if beat and alive is None else 'unknown')
            entry.update(state=state, pid=raw['pid'], status=raw.get('status'), heartbeat_at=beat, next_run_at=raw.get('next_run_at'),
                         last_success_at=raw.get('inventory_completed_at'),
                         reason=raw.get('last_error') or {'running': '心跳及进程正常', 'stopped': '进程已退出',
                         'stale': '心跳时间异常或超过两分钟未更新', 'heartbeat_only': '业务心跳正常，Windows 限制进程状态核验',
                         'unknown': '缺少心跳或进程状态无法确认'}[state])
        except (OSError, ValueError, TypeError, KeyError):
            pass
        services.append(entry)
    import os
    if os.name != 'nt':
        for name, unit in SYSTEMD_UNITS.items():
            detail = _unit_detail(unit)
            services.append({'name': name, 'owner': 'systemd',
                'state': 'running' if detail['active'] else 'stopped' if detail['installed'] else 'not_registered',
                'heartbeat_at': detail['last_started_at'], 'next_run_at': detail['next_run_at'],
                'last_success_at': None, 'reason': detail['last_error'] or unit})
    classification = None
    try:
        raw = json.loads((settings.runtime_root / 'classification-refresh.json').read_text(encoding='utf8'))
        classification = {key: raw.get(key) for key in ('revision', 'plan_id', 'updated_at', 'last_batch', 'totals')}
    except (OSError, ValueError, TypeError):
        pass
    from oa_knowledge.web.local_conversion import read_pipeline_conversion
    conversion = read_pipeline_conversion(settings)
    return {'services': services, 'classification': classification, 'conversion': conversion}
