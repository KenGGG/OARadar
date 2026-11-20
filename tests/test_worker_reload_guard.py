from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
import json
from sqlalchemy.orm import Session
from oa_knowledge.db.models import PipelineTask,ResourceLease
from oa_knowledge.worker_reload import expired_inventory_checkpoint,reload_status
from test_source_markdown_service import _seed


def test_only_expired_local_inventory_is_a_recoverable_checkpoint():
    now=datetime(2026,1,1,tzinfo=timezone.utc)
    fields=dict(queue_name='markdown_delivery',stage='attachment_inventory',payload_json='{"local_delivery":true}',lease_expires_at=now-timedelta(hours=1))
    assert expired_inventory_checkpoint(SimpleNamespace(**fields),now)
    for override in [dict(stage='parse_wait'),dict(payload_json='{}'),dict(lease_expires_at=now+timedelta(seconds=1)),dict(lease_expires_at=None)]:
        assert not expired_inventory_checkpoint(SimpleNamespace(**{**fields,**override}),now)


def test_guard_does_not_mark_checkpoints_complete_and_blocks_held_resources(tmp_path):
    settings,engine,_,_=_seed(tmp_path);now=datetime.now(timezone.utc)
    with Session(engine)as db:
        db.add(PipelineTask(queue_name='markdown_delivery',priority=0,logical_item_key='done:synthetic',stage='attachment_inventory',
            status='running',idempotency_key='synthetic-reload-checkpoint',payload_json=json.dumps({'local_delivery':True}),
            lease_owner='worker-123',lease_expires_at=now-timedelta(hours=1)))
        db.commit()
    status=reload_status(engine,123,now=now)
    assert status['can_reload'] and status['expired_inventory_checkpoints']==1
    with Session(engine)as db:
        assert db.query(PipelineTask).one().status=='running'
        db.add(ResourceLease(resource_key='synthetic-local',resource_kind='local',owner_id='worker-123',acquired_at=now,
            heartbeat_at=now,expires_at=now+timedelta(seconds=30)));db.commit()
    assert not reload_status(engine,123,now=now)['can_reload']
