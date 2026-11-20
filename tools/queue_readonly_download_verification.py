"""Prioritize metadata verification; never queue speculative recaptures."""
from datetime import datetime, timezone
from pathlib import Path
import json
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from oa_knowledge.config import load_settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.models import OnlineAuditItem, OnlineAuditRun, OperationJob, OAManifestItem
from oa_knowledge.online_audit import _refresh_run_counts, _event


def main():
    settings = load_settings(Path(__file__).resolve().parents[1] / 'config.yaml')
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as db:
            db.execute(text('BEGIN IMMEDIATE'))
            run = db.scalar(select(OnlineAuditRun).order_by(OnlineAuditRun.id.desc()).limit(1))
            if run.status not in {'paused', 'completed'}:
                raise ValueError('Wait for the audit to reach a safe pause boundary')
            inventory = db.scalar(select(OperationJob).where(OperationJob.job_type=='done_inventory',OperationJob.status=='completed').order_by(OperationJob.id.desc()).limit(1))
            keys = set(json.loads(inventory.parameters_json or '{}').get('keys', []))
            if not keys:
                raise ValueError('A complete online source manifest is required')
            eligible = set(db.scalars(select(OAManifestItem.oa_item_key).where(
                OAManifestItem.processing_status != 'skipped',
                (OAManifestItem.matched_exclusion_keyword.is_(None)) | (OAManifestItem.matched_exclusion_keyword == '')))) & keys
            rows = list(db.scalars(select(OnlineAuditItem).where(OnlineAuditItem.run_id==run.id)))
            targets = [r for r in rows if r.oa_item_key in eligible and r.status != 'matched']
            before = [{'id':r.id,'status':r.status,'error':r.error_detail} for r in targets]
            for row in targets:
                row.status = 'pending'
            job = db.get(OperationJob, run.job_id)
            parameters = json.loads(job.parameters_json or '{}')
            # Fresh metadata first. The worker may supplement only a complete
            # inventory of real numeric OA IDs missing from the archive; UI
            # ambiguity, unavailable inventories and manual imports are held.
            parameters.update(inventory_only=True, verification_only=True, confirmed_missing_downloads=True)
            job.parameters_json = json.dumps(parameters)
            _refresh_run_counts(db, run)
            job.progress_current = run.completed_items
            _event(db,run.id,'download_coverage_verification_queued','Read-only coverage checks prioritized; only proven missing canonical IDs may authorize a supplement',details={'items':len(targets)})
            plan = {'created_at':datetime.now(timezone.utc).isoformat(),'run_id':run.id,
                    'inventory_job_id':inventory.id,'eligible_online_items':len(eligible),
                    'metadata_rechecks':len(targets),'before':before,'item_ids':[r.id for r in targets],
                    'speculative_download_tasks_created':0}
            path=settings.runtime_root/'download-coverage-verification.json'
            path.write_text(json.dumps(plan,ensure_ascii=False,indent=2),encoding='utf8')
            db.commit()
            print(json.dumps({k:v for k,v in plan.items() if k not in {'before','item_ids'}}))
    finally:
        engine.dispose()


if __name__=='__main__':
    main()
