"""Worker handlers for audited archive migrations and local data maintenance."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from oa_knowledge.db.models import (
    MarkdownQueueControl, MarkdownTask, OnlineAuditRun, OperationJob, PipelineTask, ReviewEntry,
)


class ArchiveMaintenanceHandlers:
    def _execute_verified_archive_migration(self, job_id: int) -> None:
        """Move one restart-safe batch after online evidence has passed."""
        from oa_knowledge.archive_migration_campaign import (
            eligible_legacy_done_ids,
            migration_review_count,
        )
        from oa_knowledge.archive_reconciliation import migrate_archive_item_by_id

        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None or job.status not in {"queued", "running"}:
                return
            params = json.loads(job.parameters_json or "{}")
            audit_run_id = int(params["audit_run_id"])
            audit = session.get(OnlineAuditRun, audit_run_id)
            if audit is None or audit.status != "completed":
                job.status = "paused"
                job.last_error_code = "WAITING_FOR_ONLINE_AUDIT"
                job.lease_owner = None
                job.lease_expires_at = None
                self._event(
                    session, job, "verified_archive_migration_waiting",
                    "paused", {"reason": "online_audit_reopened"},
                )
                session.commit()
                return

            control = session.get(MarkdownQueueControl, 1)
            if control is None:
                control = MarkdownQueueControl(id=1, paused=True)
                session.add(control)
                params.setdefault("markdown_was_paused", False)
            else:
                params.setdefault("markdown_was_paused", bool(control.paused))
                control.paused = True
            job.parameters_json = json.dumps(params, sort_keys=True)

            active_markdown = session.scalar(select(func.count()).select_from(MarkdownTask).where(
                MarkdownTask.status == "running",
            )) or 0
            active_pipeline = session.scalar(select(func.count()).select_from(PipelineTask).where(
                PipelineTask.status == "running",
            )) or 0
            if active_markdown or active_pipeline:
                job.status = "queued"
                job.parameters_json = json.dumps(params, sort_keys=True)
                job.heartbeat_at = datetime.now(timezone.utc)
                job.lease_owner = None
                job.lease_expires_at = None
                session.commit()
                return

            job.status = "running"
            job.started_at = job.started_at or datetime.now(timezone.utc)
            failed_ids = {int(value) for value in params.get("failed_item_ids", [])}
            item_ids = eligible_legacy_done_ids(
                session, audit_run_id, exclude_ids=failed_ids, limit=25,
            )
            session.commit()

        migrated = 0
        new_failed_ids: list[int] = []
        for item_id in item_ids:
            try:
                with Session(self.engine) as item_session:
                    migrate_archive_item_by_id(item_session, self.settings, item_id)
                migrated += 1
            except (FileNotFoundError, FileExistsError, OSError, ValueError):
                new_failed_ids.append(item_id)
                with Session(self.engine) as review_session:
                    exists = review_session.scalar(select(ReviewEntry.id).where(
                        ReviewEntry.kind == "archive_path_migration",
                        ReviewEntry.item_id == item_id,
                        ReviewEntry.status == "pending",
                    ).limit(1))
                    if exists is None:
                        review_session.add(ReviewEntry(
                            kind="archive_path_migration",
                            item_id=item_id,
                            details_json=json.dumps({
                                "reason_code": "ARCHIVE_MIGRATION_REVIEW_REQUIRED",
                            }),
                            status="pending",
                        ))
                        review_session.commit()

        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None:
                return
            params = json.loads(job.parameters_json or "{}")
            failed_ids = {int(value) for value in params.get("failed_item_ids", [])}
            failed_ids.update(new_failed_ids)
            params["failed_item_ids"] = sorted(failed_ids)
            params["processed"] = int(params.get("processed", 0)) + len(item_ids)
            params["migrated"] = int(params.get("migrated", 0)) + migrated
            params["failed"] = len(failed_ids)
            remaining = eligible_legacy_done_ids(
                session, int(params["audit_run_id"]), exclude_ids=failed_ids, limit=1,
            )
            job.progress_current = int(params["processed"])
            job.parameters_json = json.dumps(params, sort_keys=True)
            now = datetime.now(timezone.utc)
            job.heartbeat_at = now
            if remaining:
                job.status = "queued"
                job.lease_owner = None
                job.lease_expires_at = None
                session.commit()
                return

            params["review_required"] = migration_review_count(
                session, int(params["audit_run_id"]),
            ) + len(failed_ids)
            params["historical_released_tasks"] = (
                self.production_queue.release_verified_historical_tasks(
                    int(params["audit_run_id"]), session=session,
                )
            )
            params["historical_review_tasks"] = (
                self.production_queue.finalize_ineligible_historical_tasks(
                    int(params["audit_run_id"]), session=session,
                )
            )
            job.parameters_json = json.dumps(params, sort_keys=True)
            control = session.get(MarkdownQueueControl, 1)
            if control is not None:
                control.paused = bool(params.get("markdown_was_paused", False))
            job.status = "completed"
            job.finished_at = now
            job.last_error_code = None
            job.lease_owner = None
            job.lease_expires_at = None
            self._event(session, job, "verified_archive_migration_finished", "completed", {
                "migrated": params["migrated"],
                "failed": params["failed"],
                "review_required": params["review_required"],
                "historical_released_tasks": params["historical_released_tasks"],
                "historical_review_tasks": params["historical_review_tasks"],
            })
            session.commit()

    def _execute_data_governance(self, job_id: int) -> None:
        """Execute one filesystem-heavy governance action outside HTTP requests."""
        from oa_knowledge.data_governance.quarantine import purge_run, quarantine_run, restore_run
        from oa_knowledge.data_governance.service import build_cleanup_plan
        from oa_knowledge.integrity_reconciliation import classify_integrity_issues, persist_integrity_summary

        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None or job.status not in {"queued", "running"}:
                return
            parameters = json.loads(job.parameters_json)
            job.status = "running"
            job.started_at = job.started_at or datetime.now(timezone.utc)
            session.commit()
        action = parameters["action"]
        if action == "integrity_audit":
            result = classify_integrity_issues(self.settings, self.engine)
            summary = {
                "total": result.total,
                "issue_counts": result.issue_counts,
                "reason_counts": result.reason_counts,
            }
            persist_integrity_summary(
                self.engine, result, run_key=f"integrity-reconciliation:{job_id}",
            )
        elif action == "plan":
            result = build_cleanup_plan(
                self.settings, self.engine, categories=set(parameters["categories"]),
            )
            summary = {
                "action": action, "run_id": result.run_id,
                "candidate_count": result.candidate_count,
                "candidate_bytes": result.candidate_bytes,
            }
        else:
            run_id = int(parameters["run_id"])
            if action == "quarantine":
                result = quarantine_run(self.settings, self.engine, run_id)
            elif action == "restore":
                result = restore_run(self.settings, self.engine, run_id)
            elif action == "purge":
                result = purge_run(
                    self.settings, self.engine, run_id,
                    confirmation=str(parameters.get("confirmation", "")),
                )
            else:
                raise ValueError("unsupported data-governance action")
            summary = {
                "action": action, "run_id": run_id,
                "succeeded_count": result.succeeded_count,
                "skipped_count": result.skipped_count,
                "failed_count": result.failed_count,
                "processed_bytes": result.processed_bytes,
            }
        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is not None:
                job.parameters_json = json.dumps(summary, sort_keys=True)
                session.commit()
        self._finish(job_id, "completed", None)

    def _execute_archive_date_reconcile(self, job_id: int) -> None:
        from oa_knowledge.archive_reconciliation import reconcile_item
        from oa_knowledge.db.models import OAItem
        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if not job or job.status not in {"queued", "running"}:
                return
            job.status = "running"; job.started_at = job.started_at or datetime.now(timezone.utc); session.commit()
        with Session(self.engine) as session:
            ids = list(session.scalars(select(OAItem.id).where(OAItem.source_channel == "done", OAItem.archive_relpath.is_not(None)).order_by(OAItem.id)))
        migrated = failed = processed = 0
        for item_id in ids:
            with Session(self.engine) as session:
                job = session.get(OperationJob, job_id)
                if not job or job.status == "paused":
                    return
                try:
                    result = reconcile_item(session, self.settings, item_id)
                    session.commit(); migrated += result.status == "migrated"
                except (FileNotFoundError, FileExistsError, ValueError) as exc:
                    session.rollback(); failed += 1
                    job = session.get(OperationJob, job_id); job.last_error_code = type(exc).__name__.upper(); session.commit()
                processed += 1
                job = session.get(OperationJob, job_id)
                job.parameters_json = json.dumps({"processed": processed, "total": len(ids), "migrated": migrated, "failed": failed})
                job.heartbeat_at = datetime.now(timezone.utc); session.commit()
        self._finish(job_id, "completed", None)
