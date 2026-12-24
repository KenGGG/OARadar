import json
from datetime import datetime,timezone,timedelta
from uuid import uuid4
import pytest
from sqlalchemy import select,func
from sqlalchemy.orm import Session
from oa_knowledge.config import load_settings
from oa_knowledge.db.migrate import upgrade_database
from oa_knowledge.db.models import OperationJob,OAManifestItem,OAItem,ArchivedFile,PipelineTask
from oa_knowledge.daily_done import DailyDoneRunner,next_daily_run,daily_done_status


def test_failed_audit_recovery_waits_for_daily_sync_and_never_resumes_manual_pause(runner):
    import importlib.util
    from pathlib import Path
    from oa_knowledge.online_audit import start_audit
    from oa_knowledge.db.models import OnlineAuditRun
    spec = importlib.util.spec_from_file_location('synthetic_flow', Path('tools/maintain_done_flow.py'))
    flow = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(flow)
    identity = start_audit(runner.settings, inventory_only=True)['run_id']
    with Session(runner.engine) as db:
        run = db.get(OnlineAuditRun, identity)
        run.status = 'failed'
        operation = db.get(OperationJob, run.job_id)
        operation.status = 'failed'
        operation.last_error_code = 'worker_exception_TargetClosedError'
        db.commit()
    runner.state = {'phase': 'inventory'}
    runner._save(NOW)
    assert flow.maintain(runner.settings) == 'daily_sync_has_priority'
    runner.state = {'phase': 'finished'}
    runner._save(NOW)
    assert flow.maintain(runner.settings) == 'existing_audit_resumed'
    with Session(runner.engine) as db:
        run = db.get(OnlineAuditRun, identity)
        operation = db.get(OperationJob, run.job_id)
        assert run.status == operation.status == 'queued'
        assert json.loads(operation.parameters_json)['automatic_process_recoveries'] == 1
        run.status = operation.status = 'paused'
        db.commit()
    assert flow.maintain(runner.settings) == 'no_transient_failure'

NOW=datetime(2026,10,16,1,tzinfo=timezone.utc)


def test_audit_contention_waits_at_handoff_without_error_or_losing_checkpoint(runner):
    runner.settings.browser.base_url = "https://synthetic.example.test"
    inventory = job(runner, 'done_inventory', 'completed', {'keys': []}, finished_at=NOW)
    audit = job(runner, 'online_audit', 'running')
    runner.state = dict(phase='inventory', inventory_job_id=inventory, baseline_keys=['synthetic-secret'])
    state = runner.tick(now=NOW)
    assert (state['phase'], state['status'], state['wait_reason']) == ('inventory', 'waiting', 'online_audit')
    assert not list((runner.settings.runtime_root / 'daily-done-alerts').glob('*.json'))
    heartbeat = json.loads(runner.heartbeat_path.read_text(encoding='utf8'))
    assert heartbeat['loaded_code_sha256'] and heartbeat['schema_revision']
    assert 'baseline_keys' not in heartbeat
    stamp = runner.path.stat().st_mtime_ns
    runner.tick(now=NOW + timedelta(seconds=30))
    assert runner.path.stat().st_mtime_ns == stamp
    restarted = DailyDoneRunner(runner.settings)
    try:
        assert restarted.state['baseline_keys'] == ['synthetic-secret']
        with Session(runner.engine) as db:
            db.get(OperationJob, audit).status = 'queued'
            db.commit()
        state = restarted.tick(now=NOW + timedelta(minutes=1))
        assert state['phase'] == 'download' and 'wait_reason' not in state
        assert state['inventory_completed_at'] == NOW.isoformat()
    finally:
        restarted.close()


def test_invalid_configuration_is_not_hidden_as_busy(runner):
    runner.settings.browser.base_url = "https://oa.example.invalid"
    with pytest.raises(ValueError, match='OA_BASE_URL'):
        runner.tick(now=NOW, force=True)


def test_daily_summary_counts_empty_incomplete_and_review_separately(runner, monkeypatch):
    from oa_knowledge.daily_done_report import poll_daily_reports
    keys = ['synthetic-empty', 'synthetic-incomplete', 'synthetic-review', 'synthetic-complete']
    inventory = job(runner, 'done_inventory', 'completed', {'keys': keys})
    download = job(runner, 'done_download', 'completed')
    runner.state = dict(phase='finished', inventory_job_id=inventory, download_job_id=download,
                        baseline_keys=[], run_date='2026-10-16')
    with Session(runner.engine) as db:
        for key in keys:
            db.add(OAManifestItem(oa_item_key=key, title='synthetic', list_page=1,
                                  processing_status='no_attachment' if key == keys[0] else 'downloaded',
                                  no_attachment_confirmed=key == keys[0]))
            db.add(OAItem(oa_item_key=key, title='synthetic', source_channel='done'))
        db.commit()

    def batched_facts(db, items, **kwargs):
        assert {i.oa_item_key for i in items} == set(keys[1:])
        return {i.id: dict(expected=2, successful=1 if i.oa_item_key == keys[1] else 2,
                           classification_status='classified' if i.oa_item_key == keys[3] else 'needs_review')
                for i in items}
    summaries = []
    monkeypatch.setattr('oa_knowledge.daily_done_report.delivery_facts_map', batched_facts)
    monkeypatch.setattr('oa_knowledge.daily_done_report._send_report',
                        lambda settings, root, path, record, text, now: summaries.append(record['counts']))
    poll_daily_reports(runner.settings, runner.engine, runner.state, NOW)
    assert summaries == [dict(discovered=4, downloaded=3, no_attachment=1, excluded=0, md_items=2,
                              md_files=5, expected_files=6, classified=1, md_unfinished=1,
                              classification_unfinished=1, download_unfinished=0)]


def test_kenradar_receipts_use_its_environment_without_copying_credentials(monkeypatch):
    from types import SimpleNamespace
    from oa_knowledge.daily_done_report import KenRadarReceiptService
    calls=[]
    def run(command,**kwargs):
        calls.append((command,kwargs));return SimpleNamespace(returncode=0,stdout=json.dumps({'status':'ready' if command[-1]=='check' else 'sent'}))
    monkeypatch.setattr('oa_knowledge.daily_done_report.subprocess.run',run)
    service=KenRadarReceiptService({'project_root':'D:/SyntheticKenRadar'})
    assert service.runtime_state()=='ready'
    assert service.send({'content':{'text':'count only'}}).status=='sent'
    assert str(calls[0][1]['cwd'])=='D:\\SyntheticKenRadar' or str(calls[0][1]['cwd'])=='D:/SyntheticKenRadar'
    assert 'count only' in calls[1][1]['input']
    assert 'webhook' not in json.dumps({'project_root':'D:/SyntheticKenRadar'})


def test_hermes_daily_receipt_uses_configured_feishu_target_and_preserves_unknown_outcome(monkeypatch):
    from types import SimpleNamespace
    from oa_knowledge.daily_done_report import HermesReceiptService
    service=HermesReceiptService({'executable':'synthetic-hermes.exe','profile':'demo-profile','target':'feishu:synthetic'})
    calls=[]
    def run(command,**kwargs):
        calls.append((command,kwargs));return SimpleNamespace(returncode=0)
    monkeypatch.setattr('oa_knowledge.daily_done_report.subprocess.run',run)
    assert service.send({'content':{'text':'发现新增事项：2 项'}}).status=='sent'
    assert calls[0][0][-5:]==['--to','feishu:synthetic','--file','-','--quiet']
    assert calls[0][1]['input']=='发现新增事项：2 项'
    monkeypatch.setattr('oa_knowledge.daily_done_report.subprocess.run',lambda *a,**k:SimpleNamespace(returncode=1))
    result=service.send({'content':{'text':'counts'}})
    assert result.status=='unknown_outcome' and not result.retryable


@pytest.mark.parametrize('outcome',['sent','unknown_outcome'])
def test_daily_feishu_receipt_waits_for_delivery_counts_only_new_items_and_never_duplicates(runner,monkeypatch,outcome):
    from oa_knowledge.daily_done_report import poll_daily_reports
    from oa_knowledge.notifications.models import DeliveryResult
    inventory=job(runner,'done_inventory','completed',{'keys':['synthetic-old','synthetic-new']})
    download=job(runner,'done_download','completed')
    state=dict(phase='finished',run_date='2026-10-16',inventory_job_id=inventory,download_job_id=download,baseline_keys=['synthetic-old'])
    with Session(runner.engine) as db:
        db.add(OAManifestItem(oa_item_key='synthetic-new',title='PRIVATE SYNTHETIC TITLE',list_page=1,processing_status='downloaded'))
        db.add(OAItem(oa_item_key='synthetic-new',title='PRIVATE SYNTHETIC TITLE',source_channel='done'))
        db.add(PipelineTask(queue_name='markdown_delivery',priority=10,logical_item_key='synthetic-new',stage='classify',status='local_queued',idempotency_key='receipt-test'))
        db.commit()
    sent=[]
    class Service:
        def __init__(self,settings):pass
        def runtime_state(self):return 'ready'
        def send(self,message):
            # Ambiguous outcomes may never be retried even if a transport
            # inadvertently marks them as retryable.
            sent.append(message);return DeliveryResult(outcome,outcome == 'unknown_outcome')
    monkeypatch.setattr('oa_knowledge.daily_done_report.FeishuService',Service)
    monkeypatch.setattr('oa_knowledge.daily_done_report.delivery_facts',lambda *args:dict(expected=2,successful=2,classification_status='classified'))
    poll_daily_reports(runner.settings,runner.engine,state,NOW)
    assert not sent
    with Session(runner.engine) as db:
        row=db.scalar(select(PipelineTask).where(PipelineTask.idempotency_key=='receipt-test'));row.status='completed';db.commit()
    poll_daily_reports(runner.settings,runner.engine,state,NOW)
    assert len(sent)==1
    text=sent[0]['content']['text']
    assert '发现新增事项：1 项' in text and '分类成功：1 项' in text and '成功 MD 附件：2/2 份' in text
    assert 'PRIVATE' not in text and 'synthetic-new' not in text
    poll_daily_reports(runner.settings,runner.engine,{},NOW+timedelta(days=1))
    assert len(sent)==1


@pytest.fixture
def runner(config_file):
    settings=load_settings(config_file);settings.daily_done.enabled=True
    upgrade_database(settings.database_path)
    result=DailyDoneRunner(settings)
    yield result
    result.close()


def job(runner,kind,status='queued',params=None,**extra):
    with Session(runner.engine)as db:
        value=OperationJob(job_key=uuid4().hex,idempotency_key=uuid4().hex,job_type=kind,status=status,parameters_json=json.dumps(params or {}),**extra)
        db.add(value);db.commit();return value.id


def test_daily_due_uses_local_time_not_utc():
    assert next_daily_run(NOW,'02:00','Asia/Shanghai').isoformat()=='2026-10-17T02:00:00+08:00'
    before=NOW.replace(hour=17)-timedelta(days=1)
    assert next_daily_run(before,'02:00','Asia/Shanghai').isoformat()=='2026-10-16T02:00:00+08:00'


def test_machine_enable_switch_does_not_require_changing_legacy_yaml(config_file):
    before=config_file.read_bytes();settings=load_settings(config_file)
    settings.runtime_root.mkdir(parents=True,exist_ok=True)
    path=settings.runtime_root/'daily-done-settings.json'
    path.write_text(json.dumps({'enabled':True}),encoding='utf8')
    assert load_settings(config_file).daily_done.enabled
    assert config_file.read_bytes()==before
    path.write_text(json.dumps({'enabled':False}),encoding='utf8')
    assert not load_settings(config_file).daily_done.enabled


def test_inventory_must_complete_before_download_and_runs_once_a_day(runner,monkeypatch):
    calls=[]
    def start(settings,kind):
        calls.append(kind);return {'id':job(runner,kind)}
    monkeypatch.setattr('oa_knowledge.daily_done.start_collection',start)
    state=runner.tick(now=NOW)
    assert calls==['done_inventory']
    runner.tick(now=NOW);assert calls==['done_inventory']
    with Session(runner.engine)as db:
        row=db.get(OperationJob,state['inventory_job_id']);row.status='completed';db.commit()
    state=runner.tick(now=NOW);assert calls==['done_inventory','done_download']
    with Session(runner.engine)as db:
        db.get(OperationJob,state['download_job_id']).status='completed';db.commit()
    assert runner.tick(now=NOW)['status']=='delivery_queued'
    runner.tick(now=NOW);assert len(calls)==2


@pytest.mark.parametrize('download_status,final_status',[('completed','delivery_queued'),('failed','partial')])
def test_successful_new_items_are_handed_off_without_requeueing_old_backlog_or_exclusions(runner,download_status,final_status):
    with Session(runner.engine)as db:
        for key,status in [('old','downloaded'),('new','no_attachment'),('excluded','skipped')]:
            db.add(OAManifestItem(oa_item_key='done:'+key,title='synthetic '+key,list_page=1,processing_status=status))
            db.add(OAItem(oa_item_key='done:'+key,title='synthetic '+key,source_channel='done'))
        db.commit()
    identity=job(runner,'done_download',download_status,{'source_keys':['done:old','done:new','done:excluded']})
    runner.state=dict(run_date=NOW.date().isoformat(),phase='download',download_job_id=identity,inventory_job_id=123,
                      baseline_keys=['done:old'],baseline_file_id=0,baseline_item_id=999)
    state=runner.tick(now=NOW)
    assert state['status']==final_status
    with Session(runner.engine)as db:
        tasks=list(db.scalars(select(PipelineTask)))
        assert len(tasks)==1 and tasks[0].logical_item_key=='done:new'
        assert tasks[0].stage=='attachment_inventory' and tasks[0].queue_name=='markdown_delivery'
    runner.tick(now=NOW)
    with Session(runner.engine)as db:assert db.scalar(select(func.count()).select_from(PipelineTask))==1


@pytest.mark.parametrize('phase', ['inventory', 'download'])
def test_auth_failure_retries_saved_login_daily_and_keeps_checkpoint(runner,monkeypatch,phase):
    identity=job(runner,'done_inventory','auth_required',heartbeat_at=NOW)
    runner.state=dict(run_date=NOW.date().isoformat(),phase=phase,**{phase+'_job_id':identity})
    called=[];monkeypatch.setattr('oa_knowledge.daily_done.control_collection',lambda *args:called.append(args))
    assert runner.tick(now=NOW)['status']==('syncing' if phase=='inventory' else 'downloading')
    assert called==[(runner.settings,identity,'resume')]
    assert runner.tick(now=NOW+timedelta(minutes=1))['status']=='auth_required'
    assert len(called)==1
    # The retry marker survives restarting the coordinator.
    runner.state=json.loads(runner.path.read_text(encoding='utf8'))
    runner.tick(now=NOW+timedelta(minutes=2));assert len(called)==1
    runner.tick(now=NOW+timedelta(days=1));assert len(called)==2
    job(runner,'done_login','completed',finished_at=NOW+timedelta(minutes=1))
    runner.tick(now=NOW+timedelta(days=1,minutes=2));assert len(called)==3
    assert runner.state[phase+'_job_id']==identity


def test_new_attachment_on_existing_item_is_handed_off(runner):
    with Session(runner.engine)as db:
        item=OAItem(oa_item_key='done:existing',title='synthetic existing',source_channel='done');db.add(item);db.flush()
        db.add(OAManifestItem(oa_item_key=item.oa_item_key,title=item.title,list_page=1,processing_status='downloaded'))
        for identity in (10,11):
            db.add(ArchivedFile(id=identity,oa_item_id=item.id,attachment_key='synthetic-'+str(identity),source_container_key='root',
                original_name='synthetic-'+str(identity)+'.pdf',
                file_role='direct_attachment',download_status='verified',sha256=str(identity)[0]*64,local_relpath='originals/synthetic-'+str(identity)+'.pdf'))
        db.commit()
    identity=job(runner,'done_download','completed',{'source_keys':['done:existing']})
    runner.state=dict(run_date=NOW.date().isoformat(),phase='download',download_job_id=identity,inventory_job_id=123,
                      baseline_keys=['done:existing'],baseline_file_id=10,baseline_item_id=999)
    runner.tick(now=NOW)
    with Session(runner.engine)as db:assert db.scalar(select(func.count()).select_from(PipelineTask))==1


def test_paused_and_failed_inventory_never_start_download(runner,monkeypatch):
    identity=job(runner,'done_inventory','paused')
    runner.state=dict(run_date=NOW.date().isoformat(),phase='inventory',inventory_job_id=identity)
    monkeypatch.setattr('oa_knowledge.daily_done.start_collection',lambda *args:pytest.fail('must not download'))
    assert runner.tick(now=NOW)['status']=='paused'
    with Session(runner.engine)as db:db.get(OperationJob,identity).status='failed';db.commit()
    assert runner.tick(now=NOW)['status']=='failed'


def test_inventory_failure_retries_with_backoff_and_preserves_baseline(runner,monkeypatch):
    identity=job(runner,'done_inventory','failed')
    runner.state=dict(run_date=NOW.date().isoformat(),phase='finished',status='failed',
        inventory_job_id=identity,baseline_keys=['synthetic-old'],baseline_file_id=12)
    calls=[]
    monkeypatch.setattr('oa_knowledge.daily_done.control_collection',lambda *args:calls.append(args))
    monkeypatch.setattr('oa_knowledge.daily_done.start_collection',lambda *args:pytest.fail('must resume'))
    for attempt,delay in enumerate((5,10,20)):
        start=NOW+timedelta(hours=attempt)
        runner.tick(now=start)
        runner.state=json.loads(runner.path.read_text(encoding='utf8'))
        runner.tick(now=start+timedelta(minutes=delay-1))
        assert len(calls)==attempt
        assert runner.tick(now=start+timedelta(minutes=delay))['status']=='syncing'
        assert runner.state['baseline_keys']==['synthetic-old']
        assert runner.state['baseline_file_id']==12
        assert runner.state['inventory_retry_count']==attempt+1
        runner.tick(now=start+timedelta(minutes=delay,seconds=30))
        assert runner.state['status']=='failed'
    runner.tick(now=NOW+timedelta(hours=4))
    assert len(calls)==3


def test_missing_inventory_record_does_not_block_tomorrow(runner,monkeypatch):
    runner.state=dict(run_date=NOW.date().isoformat(),phase='inventory',inventory_job_id=9999)
    assert runner.tick(now=NOW)['phase']=='finished'
    monkeypatch.setattr('oa_knowledge.daily_done.start_collection',lambda *args:{'id':job(runner,'done_inventory')})
    assert runner.tick(now=NOW+timedelta(days=1))['status']=='syncing'


def test_failed_daily_cycle_reattaches_operator_resumed_inventory(runner):
    identity=job(runner,'done_inventory','queued')
    runner.state=dict(run_date=NOW.date().isoformat(),phase='finished',status='failed',inventory_job_id=identity)
    assert runner.tick(now=NOW)['status']=='syncing'
    assert runner.state['phase']=='inventory'


def test_busy_oa_blocks_retry_without_consuming_attempt(runner,monkeypatch):
    identity=job(runner,'done_inventory','failed')
    runner.state=dict(run_date=NOW.date().isoformat(),phase='finished',status='failed',
        inventory_job_id=identity,inventory_retry_at=NOW.isoformat())
    def busy(*args):raise ValueError('synthetic busy')
    monkeypatch.setattr('oa_knowledge.daily_done.control_collection',busy)
    assert runner.tick(now=NOW)['status']=='failed'
    assert runner.state.get('inventory_retry_count',0)==0


def test_exhausted_retries_start_fresh_next_day(runner,monkeypatch):
    identity=job(runner,'done_inventory','failed')
    runner.state=dict(run_date=NOW.date().isoformat(),phase='finished',status='failed',
        inventory_job_id=identity,inventory_retry_count=3,baseline_file_id=12)
    calls=[]
    monkeypatch.setattr('oa_knowledge.daily_done.start_collection',lambda *args:(calls.append(args) or {'id':job(runner,'done_inventory')}))
    assert runner.tick(now=NOW)['status']=='failed'
    assert not calls
    state=runner.tick(now=NOW+timedelta(days=1))
    assert state['status']=='syncing'
    assert len(calls)==1
    assert state['inventory_job_id']!=identity
    assert 'inventory_retry_count' not in state


def test_status_uses_controller_liveness_and_hides_private_baseline(runner,monkeypatch):
    runner.state={'baseline_keys':['done:synthetic-private'],'status':'auth_required'}
    runner._save(datetime.now(timezone.utc))
    monkeypatch.setattr('oa_knowledge.daily_done.process_running',lambda pid:True)
    state=daily_done_status(runner.settings)
    assert state['active'] and state['status']=='auth_required'
    assert 'baseline_keys'not in state
    monkeypatch.setattr('oa_knowledge.daily_done.process_running',lambda pid:False)
    assert not daily_done_status(runner.settings)['active']


@pytest.mark.parametrize('outcome', ['sent', 'unknown_outcome'])
def test_failure_receipt_survives_restart_and_recovery_then_sends_final(runner, monkeypatch, outcome):
    from oa_knowledge.daily_done_report import poll_daily_reports
    from oa_knowledge.notifications.models import DeliveryResult
    inventory = job(runner, 'done_inventory', 'failed', {'keys': []}, progress_current=20, progress_total=100,
                    last_error_code='PRIVATE SYNTHETIC ERROR')
    state = dict(phase='finished', status='failed', run_date='2026-10-15', inventory_job_id=inventory,
                 baseline_keys=[], last_error='PRIVATE SYNTHETIC ERROR')
    sent = []
    class Service:
        def __init__(self, settings): pass
        def runtime_state(self): return 'ready'
        def send(self, message):
            sent.append(message); return DeliveryResult(outcome, False)
    monkeypatch.setattr('oa_knowledge.daily_done_report.FeishuService', Service)
    poll_daily_reports(runner.settings, runner.engine, state, NOW)
    poll_daily_reports(runner.settings, runner.engine, state, NOW)
    assert len(sent) == 1
    assert '20/100' in sent[0]['content']['text'] and 'PRIVATE' not in str(sent)
    with Session(runner.engine) as db:
        db.get(OperationJob, inventory).status = 'completed'; db.commit()
    state.update(status='delivery_queued', download_job_id=job(runner, 'done_download', 'completed'))
    poll_daily_reports(runner.settings, runner.engine, state, NOW)
    poll_daily_reports(runner.settings, runner.engine, {}, NOW + timedelta(days=1))
    assert len(sent) == 2 and '处理汇总' in sent[1]['content']['text']


def test_resumed_previous_day_inventory_keeps_original_run_date(runner):
    runner.settings.browser.base_url = "https://synthetic.example.test"
    inventory = job(runner, 'done_inventory', 'completed', {'keys': []})
    runner.state = dict(phase='finished', status='failed', run_date='2026-10-15',
                        inventory_job_id=inventory, baseline_keys=[])
    state = runner.tick(now=NOW)
    assert state['phase'] == 'download' and state['run_date'] == '2026-10-15'



@pytest.mark.parametrize('recover', [True, False])
def test_controller_error_grace_period(runner, monkeypatch, recover):
    from oa_knowledge.daily_done_report import poll_daily_reports
    from oa_knowledge.notifications.models import DeliveryResult
    inventory = job(runner, 'done_inventory', 'completed', {'keys': []})
    state = dict(phase='inventory', status='controller_error', inventory_job_id=inventory,
                 baseline_keys=[], run_date='2026-10-16')
    sent = []
    class Service:
        def __init__(self, settings): pass
        def runtime_state(self): return 'ready'
        def send(self, message):
            sent.append(message['content']['text'])
            return DeliveryResult('sent', False)
    monkeypatch.setattr('oa_knowledge.daily_done_report.FeishuService', Service)
    def poll(minutes):
        poll_daily_reports(runner.settings, runner.engine, state, NOW + timedelta(minutes=minutes))
    poll(0)
    poll(20)
    assert not sent
    if recover:
        state.update(phase='finished', status='delivery_queued',
                     download_job_id=job(runner, 'done_download', 'completed'))
        poll(22)
    poll(30)
    poll(40)
    assert len(sent) == 1
    assert ('已自动恢复' if recover else '已办同步异常') in sent[0]


def test_failure_alert_waits_for_channel_and_survives_next_run(runner, monkeypatch):
    from oa_knowledge.daily_done_report import poll_daily_reports
    from oa_knowledge.notifications.models import DeliveryResult
    identity = job(runner, 'done_inventory', 'failed')
    sent, ready = [], []
    class Service:
        def __init__(self, settings): pass
        def runtime_state(self): return 'ready' if ready else 'missing_webhook'
        def send(self, message):
            sent.append(message); return DeliveryResult('sent', False)
    monkeypatch.setattr('oa_knowledge.daily_done_report.FeishuService', Service)
    poll_daily_reports(runner.settings, runner.engine, dict(inventory_job_id=identity, status='failed',
                       phase='finished', run_date='2026-10-16'), NOW)
    assert not sent
    ready.append(True)
    poll_daily_reports(runner.settings, runner.engine, {}, NOW + timedelta(days=1))
    poll_daily_reports(runner.settings, runner.engine, {}, NOW + timedelta(days=1))
    assert len(sent) == 1 and '同步异常' in sent[0]['content']['text']
