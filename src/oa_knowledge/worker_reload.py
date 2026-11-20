"""Read-only checks before replacing the local classification services."""
from datetime import datetime, timedelta, timezone
import json
from sqlalchemy import select, func, text
from sqlalchemy.orm import Session
from oa_knowledge.db.models import PipelineTask, OperationJob, ResourceLease


def expired_inventory_checkpoint(task, now):
    expires = task.lease_expires_at
    if expires is None:
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    try:
        local = json.loads(task.payload_json).get('local_delivery') is True
    except (ValueError, AttributeError):
        return False
    return (task.queue_name == 'markdown_delivery' and task.stage == 'attachment_inventory'
            and local and expires < now - timedelta(minutes=10))


def reload_status(engine, process_id, *, now=None):
    now = now or datetime.now(timezone.utc)
    owner = 'worker-' + str(int(process_id))
    with Session(engine) as db:
        db.execute(text('BEGIN IMMEDIATE'))
        tasks = list(db.scalars(select(PipelineTask).where(PipelineTask.status == 'running', PipelineTask.lease_owner == owner)))
        expired = sum(expired_inventory_checkpoint(task, now) for task in tasks)
        resources = db.scalar(select(func.count()).select_from(ResourceLease).where(ResourceLease.owner_id == owner))
        operations = db.scalar(select(func.count()).select_from(OperationJob).where(OperationJob.status == 'running'))
    # Checkpoints are left running here. Only after the old process actually
    # exits may the normal dead-owner recovery put them back in the queue.
    active = len(tasks) - expired
    return {'can_reload': not (active or resources or operations), 'active_owned_tasks': active,
            'expired_inventory_checkpoints': expired, 'held_resources': resources, 'running_operations': operations}
