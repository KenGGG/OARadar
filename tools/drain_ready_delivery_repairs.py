"""Drain CPU-ready local repair stages without waiting behind large archives.

By default never claims downloads or OCR. An operator may explicitly identify
small repair task IDs to parse. Normal ownership and integrity checks still apply.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.config import load_settings
from oa_knowledge.db.models import ParseJob, PipelineTask
from oa_knowledge.web.worker import OperationWorker


def ready(task, latest, *, parse_task_ids=()):
    if not task.idempotency_key.startswith(('delivery-repair-v1:', 'classification-refresh:')):
        return False
    if task.stage in {'source_publish', 'classify', 'index_publish'}:
        return True
    if task.stage == 'parse' and getattr(task, 'id', None) in parse_task_ids:
        return True
    ids = json.loads(task.payload_json or '{}').get('repair_file_ids', [])
    return task.stage == 'parse' and bool(ids) and all(
        latest.get(identity) in {'completed', 'skipped', 'unsupported'} for identity in ids)


def drain(config, *, max_steps=1000, parse_task_ids=()):
    settings = load_settings(config)
    worker = OperationWorker(settings, config_path=config)
    processed = 0
    try:
        for _ in range(max_steps):
            with Session(worker.engine) as db:
                db.connection().exec_driver_sql('BEGIN IMMEDIATE')
                latest = {}
                for identity, status in db.execute(select(ParseJob.file_id, ParseJob.status).order_by(ParseJob.id.desc())):
                    latest.setdefault(identity, status)
                tasks = db.scalars(select(PipelineTask).where(
                    PipelineTask.queue_name == 'markdown_delivery', PipelineTask.status == 'local_queued',
                    PipelineTask.next_retry_at.is_(None)).order_by(PipelineTask.priority, PipelineTask.id)).all()
                task = next((task for task in tasks if ready(task, latest, parse_task_ids=parse_task_ids)), None)
                if task is None:
                    break
                task.status = 'running'
                task.lease_owner = worker.owner
                task.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
                task.started_at = task.started_at or datetime.now(timezone.utc)
                task.attempts += 1
                db.commit(); db.refresh(task); db.expunge(task)
            worker._execute_pipeline_task(task)
            processed += 1
            if processed % 40 == 0:
                print('Ready local repair stages processed:', processed, flush=True)
        print('Ready local repair stages finished:', processed, flush=True)
        return processed
    finally:
        worker.engine.dispose()


if __name__ == '__main__':
    drain((Path(__file__).resolve().parents[1] / 'config.yaml').resolve())
