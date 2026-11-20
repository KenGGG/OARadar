"""Scoped alias rechecks; preserve originals and refresh the local report."""
import argparse
from datetime import datetime, timezone
from pathlib import Path
import json
import subprocess
import sys
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from oa_knowledge.config import load_settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.models import OnlineAuditItem, OnlineAuditRun, OperationJob
from oa_knowledge.online_audit import _local_counts, _refresh_run_counts, _event, serialize_attachment_evidence


def finish(settings):
    path = settings.runtime_root / 'alias-recheck-plan.json'
    if not path.exists(): return
    plan = json.loads(path.read_text(encoding='utf8'))
    if plan['status'] != 'queued': return
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as db:
            run = db.get(OnlineAuditRun, plan['run_id'])
            rows = db.scalars(select(OnlineAuditItem).where(OnlineAuditItem.id.in_(plan['item_ids']))).all()
            if run.status != 'completed' or any(r.status in {'pending', 'running'} for r in rows): return
            plan['results'] = [{'id': r.id, 'status': r.status, 'local_files': r.downloaded_attachments} for r in rows]
        subprocess.run([sys.executable, '-X', 'utf8', str(Path(__file__).with_name('export_online_audit_report.py')), '--output-directory', plan['report_directory']], check=True)
        plan.update(status='completed', finished_at=datetime.now(timezone.utc).isoformat())
        path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding='utf8')
    finally: engine.dispose()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--report-directory', type=Path, required=True)
    args = parser.parse_args()
    settings = load_settings(Path(__file__).resolve().parents[1] / 'config.yaml')
    path = settings.runtime_root / 'alias-recheck-plan.json'
    if path.exists() and json.loads(path.read_text(encoding='utf8'))['status'] == 'queued':
        raise ValueError('Alias recheck is already queued')
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as db:
            db.execute(text('BEGIN IMMEDIATE'))
            run = db.scalar(select(OnlineAuditRun).order_by(OnlineAuditRun.id.desc()).limit(1))
            if run.status != 'completed': raise ValueError('Wait for the active audit')
            rows = list(db.scalars(select(OnlineAuditItem).where(OnlineAuditItem.run_id == run.id)))
            targets = [r for r in rows if r.status == 'access_failed' and 'identity is ambiguous' in (r.error_detail or '')]
            baseline = [{k: getattr(r, k) for k in ('id', 'status', 'error_detail', 'downloaded_attachments', 'recognized_attachments')} for r in targets]
            for row in rows:
                if row.status != 'access_failed': continue
                (row.database_attachments, row.downloaded_attachments, row.markdown_attachments,
                 row.local_inventory_sha256, row.local_content_sha256, evidence) = _local_counts(db, row)
                row.local_evidence_json = serialize_attachment_evidence(evidence)
            for row in targets: row.status = 'pending'
            _refresh_run_counts(db, run)
            run.status = 'queued'; run.finished_at = None
            job = db.get(OperationJob, run.job_id)
            job.status = 'queued'; job.progress_current = run.completed_items
            job.finished_at = job.lease_owner = job.lease_expires_at = job.last_error_code = None
            _event(db, run.id, 'alias_mapping_recheck_queued', 'Scoped attachment alias recheck', details={'items': len(targets)})
            plan = {'status': 'queued', 'run_id': run.id, 'item_ids': [r.id for r in targets], 'before': baseline,
                    'report_directory': str(args.report_directory.resolve()), 'created_at': datetime.now(timezone.utc).isoformat()}
            path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding='utf8')
            db.commit()
            print(json.dumps({'recheck_items': len(targets)}))
    finally: engine.dispose()


if __name__ == '__main__': main()
