"""Recover transient audit process failures after daily synchronization is idle."""
import json
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.config import load_settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.models import OnlineAuditRun, OperationJob
from oa_knowledge.online_audit import resume_audit


def maintain(settings):
    state_path = settings.runtime_root / 'daily-done.json'
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding='utf8'))
        if state.get('phase') in {'inventory', 'download'}:
            return 'daily_sync_has_priority'
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as db:
            if db.scalar(select(OperationJob.id).where(
                OperationJob.job_type.in_(('done_inventory', 'done_download', 'done_login', 'done_review')),
                OperationJob.status.in_(('queued', 'running', 'paused', 'auth_required'))).limit(1)):
                return 'collection_requires_completion'
            run = db.scalar(select(OnlineAuditRun).order_by(OnlineAuditRun.id.desc()).limit(1))
            job = db.get(OperationJob, run.job_id) if run and run.job_id else None
            if not run or run.status != 'failed' or not job or job.status != 'failed':
                return 'no_transient_failure'
            recoverable = {'worker_exception_TargetClosedError', 'worker_exception_PendingRollbackError',
                           'worker_exception_OperationalError'}
            if job.last_error_code not in recoverable:
                return 'manual_attention_required'
            parameters = json.loads(job.parameters_json or '{}')
            attempts = int(parameters.get('automatic_process_recoveries', 0))
            if attempts >= 3:
                return 'automatic_recovery_limit_reached'
            parameters['automatic_process_recoveries'] = attempts + 1
            job.parameters_json = json.dumps(parameters)
            run_id = run.id
            db.commit()
        resume_audit(settings, run_id)
        return 'existing_audit_resumed'
    finally:
        engine.dispose()


if __name__ == '__main__':
    settings = load_settings(Path(__file__).resolve().parents[1] / 'config.yaml')
    # Fresh-code watcher also polls receipts, without restarting the live
    # scheduler or conversion worker. A shared lock prevents duplicate sends.
    from datetime import datetime, timezone
    from oa_knowledge.daily_done_report import poll_daily_reports
    report_engine = create_db_engine(settings.database_path)
    try:
        report_state_path = settings.runtime_root / 'daily-done.json'
        report_state = json.loads(report_state_path.read_text(encoding='utf8')) if report_state_path.exists() else {}
        poll_daily_reports(settings, report_engine, report_state, datetime.now(timezone.utc))
    except Exception as exc:
        print('daily_receipt_' + type(exc).__name__)
    finally:
        report_engine.dispose()
    print(maintain(settings))
    from recheck_attachment_aliases import finish
    finish(settings)
