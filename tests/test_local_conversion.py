import json
from datetime import datetime,timezone

from oa_knowledge.config import Settings
from oa_knowledge.web.local_conversion import read_local_conversion
from oa_knowledge.web.simple_status import local_delivery_progress


def seed(tmp_path,monkeypatch,stage='markdown_delivery',alive=True):
    settings=Settings(app={'data_root':tmp_path/'data'})
    root=settings.runtime_root;root.mkdir(parents=True)
    (root/'local-conversion.json').write_text(json.dumps({'progress_relpath':'synthetic/progress.json'}),encoding='utf8')
    progress=root/'synthetic/progress.json';progress.parent.mkdir()
    progress.write_text(json.dumps({'stage':stage,'processed':3,'total':10,'pid':12345,'updated_at':datetime.now(timezone.utc).isoformat()}),encoding='utf8')
    monkeypatch.setattr('oa_knowledge.web.local_conversion.process_running',lambda pid:alive)
    return settings,progress


def test_registered_live_progress_takes_precedence_and_is_read_only(tmp_path,monkeypatch):
    settings,path=seed(tmp_path,monkeypatch)
    before=path.read_bytes()
    result=local_delivery_progress(settings)
    assert result['live'] and result['status']=='running'
    assert result['processed']==3 and result['scope_done_items']==10
    assert 'complete_new_or_updated'not in result
    assert path.read_bytes()==before


def test_stopped_worker_is_not_reported_running_from_recent_snapshot(tmp_path,monkeypatch):
    settings,_=seed(tmp_path,monkeypatch,alive=False)
    assert read_local_conversion(settings)['status']=='stopped'


def test_finished_traversal_does_not_claim_all_attachments_succeeded(tmp_path,monkeypatch):
    settings,_=seed(tmp_path,monkeypatch,stage='local_conversion_finished',alive=False)
    result=read_local_conversion(settings)
    assert result['status']=='finished' and 'complete_new_or_updated'not in result


def test_rejects_paths_outside_runtime_and_invalid_counts(tmp_path,monkeypatch):
    settings,path=seed(tmp_path,monkeypatch)
    payload=json.loads(path.read_text());payload['processed']=11
    path.write_text(json.dumps(payload))
    assert not read_local_conversion(settings)['available']
    (settings.runtime_root/'local-conversion.json').write_text(json.dumps({'progress_relpath':'../outside.json'}))
    assert not read_local_conversion(settings)['available']


def pipeline_seed(tmp_path,monkeypatch):
    from oa_knowledge.db.migrate import upgrade_database
    from oa_knowledge.db.engine import create_db_engine
    from sqlalchemy.orm import Session
    from oa_knowledge.db.models import PipelineTask
    settings,_=seed(tmp_path,monkeypatch,stage='local_conversion_finished')
    upgrade_database(settings.database_path)
    engine=create_db_engine(settings.database_path)
    with Session(engine) as db:
        for number,key,status in [(1,'synthetic-a','failed'),(2,'synthetic-a','local_queued'),(3,'synthetic-b','running')]:
            db.add(PipelineTask(id=number,queue_name='markdown_delivery',priority=10,logical_item_key=key,
                stage='parse',status=status,idempotency_key=f'synthetic-{number}',payload_json='{}'))
        db.commit()
    (settings.runtime_root/'local-delivery-worker.json').write_text(json.dumps({'pid':12345,'heartbeat_at':datetime.now(timezone.utc).isoformat()}),encoding='utf8')
    return settings,engine


def test_current_queue_overrides_finished_snapshot_and_superseded_failure(tmp_path,monkeypatch):
    from sqlalchemy.orm import Session
    settings,engine=pipeline_seed(tmp_path,monkeypatch)
    try:
        with Session(engine) as db:
            result=local_delivery_progress(settings,db)
        assert result['source']=='pipeline' and result['status']=='running'
        assert result['queued']==result['waiting_items']==result['running']==1
        assert result['historical_failed']==1 and result['failed']==0
    finally:engine.dispose()


def test_stale_pipeline_heartbeat_is_not_healthy(tmp_path,monkeypatch):
    from oa_knowledge.web.local_conversion import read_pipeline_conversion
    settings,engine=pipeline_seed(tmp_path,monkeypatch)
    try:
        (settings.runtime_root/'local-delivery-worker.json').write_text(json.dumps({'pid':12345,'heartbeat_at':'2020-01-01T00:00:00+00:00'}))
        result=read_pipeline_conversion(settings)
        assert result['stale'] and result['status']=='unknown'
    finally:engine.dispose()


def test_checkpoint_stall_is_distinct_from_worker_liveness(tmp_path,monkeypatch):
    import os,time
    from sqlalchemy.orm import Session
    from oa_knowledge.db.models import OAItem,ArchivedFile,ParseJob,PipelineTask,ContentObject
    from oa_knowledge.web.local_conversion import read_pipeline_conversion
    settings,engine=pipeline_seed(tmp_path,monkeypatch)
    try:
        with Session(engine) as db:
            db.add(OAItem(id=1,oa_item_key='synthetic-b',title='Synthetic',source_channel='done'))
            db.add(ContentObject(id=1,sha256='a'*64))
            db.flush()
            db.add(ArchivedFile(id=1,oa_item_id=1,content_object_id=1,original_name='synthetic.rar',attachment_key='synthetic',file_role='direct_attachment',source_container_key='root'))
            db.flush()
            db.add(ParseJob(id=1,file_id=1,engine='archive',engine_version='test',config_hash='a'*64,status='queued'))
            db.get(PipelineTask,3).payload_json=json.dumps({'repair_file_ids':[1]})
            db.commit()
        path=settings.parse_work_root/'parse/1/artifact-1/member/member-result.json'
        path.parent.mkdir(parents=True);path.write_text('{}')
        old=time.time()-max(1800,settings.mineru.read_timeout_seconds*2)-60
        os.utime(path,(old,old))
        result=read_pipeline_conversion(settings)
        assert result['stall_suspected'] and result['member_checkpoints']==1
        assert not result['stale']
        with Session(engine) as db:
            db.get(PipelineTask, 3).stage = "classify"
            db.commit()
        advancing = read_pipeline_conversion(settings)
        assert advancing["status"] == "running" and not advancing["stall_suspected"]
        with Session(engine) as db:
            db.get(PipelineTask, 3).stage = "parse"
            db.get(PipelineTask,3).payload_json='{}'
            db.commit()
        os.utime(path,None)
        current=read_pipeline_conversion(settings)
        assert not current['stall_suspected'] and current['member_checkpoints']==1
    finally:engine.dispose()


def test_idle_queue_is_not_blocked_by_terminal_failures(tmp_path, monkeypatch):
    from sqlalchemy.orm import Session
    from oa_knowledge.db.models import ItemDeliveryProjection, PipelineTask
    from oa_knowledge.web.local_conversion import read_pipeline_conversion

    settings, engine = pipeline_seed(tmp_path, monkeypatch)
    try:
        with Session(engine) as db:
            db.get(PipelineTask, 2).status = "failed"
            db.get(PipelineTask, 3).status = "failed"
            db.add(ItemDeliveryProjection(oa_item_key="synthetic-a", status="complete", facts_json="{}"))
            db.commit()
        result = read_pipeline_conversion(settings)
        assert result["status"] == "finished" and result["worker_state"] == "running"
        assert result["historical_failed"] == 3 and result["failed"] == 2
        assert result["failed_complete"] == result["failed_unverified"] == 1
        assert result["failed_incomplete"] == 0
        with Session(engine) as db:
            db.get(ItemDeliveryProjection, "synthetic-a").status = "excluded"
            db.add(ItemDeliveryProjection(oa_item_key="synthetic-b", status="partial", facts_json="{}"))
            db.commit()
        result = read_pipeline_conversion(settings)
        assert result["failed_complete"] == result["failed_unverified"] == 0
        assert result["failed_incomplete"] == result["failed_excluded"] == 1
    finally:
        engine.dispose()


def test_worker_maintenance_is_not_a_stalled_queue(tmp_path, monkeypatch):
    from oa_knowledge.web.local_conversion import read_pipeline_conversion

    settings, engine = pipeline_seed(tmp_path, monkeypatch)
    try:
        path = settings.runtime_root / "local-delivery-worker.json"
        for status in ("maintenance", "migration_required"):
            path.write_text(json.dumps({**json.loads(path.read_text()), "status": status}))
            result = read_pipeline_conversion(settings)
            assert result["worker_state"] == "running" and result["status"] == status
            assert result["queued"] == 1
    finally:
        engine.dispose()
