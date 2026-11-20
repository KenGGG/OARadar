"""Bounded fresh-code drain for local classification refresh delivery only."""
import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from oa_knowledge.config import load_settings
from oa_knowledge.db.models import PipelineTask
from oa_knowledge.web.worker import OperationWorker


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--limit', type=int, default=25)
    args = parser.parse_args()
    config = Path('config.yaml').resolve()
    worker = OperationWorker(load_settings(config), config_path=config)
    attempted = set()
    try:
        for _ in range(args.limit):
            with Session(worker.engine) as db:
                db.execute(text('BEGIN IMMEDIATE'))
                candidates = db.scalars(select(PipelineTask).where(
                    PipelineTask.idempotency_key.like('classification-refresh:%'),
                    PipelineTask.queue_name == 'markdown_delivery',
                    PipelineTask.stage.in_(['classify', 'index_publish']),
                    PipelineTask.status.in_(['local_queued', 'failed']),
                ).order_by(PipelineTask.id)).all()
                task = next((t for t in candidates if t.id not in attempted
                    and json.loads(t.payload_json or '{}').get('local_delivery') is True
                    and (t.status != 'failed' or t.recoverable)), None)
                if task is None:
                    db.rollback()
                    break
                task.status = 'running'
                task.lease_owner = worker.owner
                task.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
                task.attempts += 1
                db.commit()
                db.refresh(task)
                db.expunge(task)
            worker._execute_pipeline_task(task)
            with Session(worker.engine) as db:
                result = db.get(PipelineTask, task.id)
                print(json.dumps({'id': result.id, 'stage': result.stage,
                                  'status': result.status, 'error_code': result.error_code}), flush=True)
                # Permit a successful transition to index publication once.
                if result.stage == task.stage or result.status != 'local_queued':
                    attempted.add(task.id)
    finally:
        worker.engine.dispose()


if __name__ == '__main__':
    main()
