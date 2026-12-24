from __future__ import annotations

import json
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.db.models import ItemOccurrence, ItemSnapshot, NotificationDelivery, ParseJob, PipelineTask, SourceAttachment, SummaryVersion
from oa_knowledge.resources import PipelineResourceBusyError


class PendingJobHandlers:
    def _pipeline_pending_detail(self, task: PipelineTask) -> None:
        from oa_knowledge.collector.browser import BrowserSession, LoginState
        from oa_knowledge.collector.detail import CollaborationDetailAdapter
        from oa_knowledge.collector.pending import PendingAdapter
        from oa_knowledge.db.models import ItemOccurrence
        from oa_knowledge.pending_archive import persist_pending_capture
        from oa_knowledge.resources import ResourceCoordinator
        payload = json.loads(task.payload_json or "{}")
        with Session(self.engine) as session:
            occurrence = session.get(ItemOccurrence, int(payload["occurrence_id"]))
            if occurrence is None or not occurrence.affair_id_text:
                self.production_queue.fail(task.id, self.owner, "PENDING_IDENTITY_INCOMPLETE", "missing affair id", recoverable=False)
                return
            occurrence_key, affair_id = occurrence.occurrence_key, occurrence.affair_id_text
        coordinator = ResourceCoordinator(self.engine); lease_owner = f"{self.owner}:pending:{task.id}"
        lease = coordinator.acquire("oa_browser", lease_owner, ttl_seconds=600, uses_local_gpu=False)
        if lease is None:
            raise PipelineResourceBusyError("OA browser is busy")
        try:
            with BrowserSession(self.settings, headed=False) as browser:
                if self._verify_oa_login(browser) != LoginState.AUTHENTICATED:
                    self.production_queue.fail(task.id, self.owner, "OA_AUTH_EXPIRED", "saved OA session is not authenticated", recoverable=True)
                    return
                if browser.page is None:
                    raise RuntimeError("browser page is not available")
                capture = CollaborationDetailAdapter(browser.page).capture(
                    affair_id, max_depth=self.settings.collector.max_attachment_depth,
                    total_timeout_seconds=self.settings.collector.attachment_total_timeout_seconds,
                    download_timeout_seconds=self.settings.collector.download_timeout_seconds,
                    direct_url=PendingAdapter.detail_url(browser.base_url, affair_id),
                )
            with Session(self.engine) as session:
                persist_pending_capture(session, occurrence_key, capture, self.settings.data_root); session.commit()
        finally:
            coordinator.release(lease, lease_owner)
        self.production_queue.advance(task.id, self.owner, "pending_parse")

    def _pipeline_pending_parse(self, task: PipelineTask) -> None:
        from oa_knowledge.pipeline import ParsePipeline
        with Session(self.engine) as session:
            snapshot = session.scalar(select(ItemSnapshot).where(
                ItemSnapshot.logical_item_id == task.logical_item_id,
            ).order_by(ItemSnapshot.id.desc()).limit(1))
            source_ids = list(session.scalars(select(SourceAttachment.source_file_id).where(
                SourceAttachment.snapshot_id == snapshot.id,
                SourceAttachment.source_file_id.is_not(None),
                SourceAttachment.download_status == "verified",
            ))) if snapshot else []
            pipeline = ParsePipeline(self.settings, self.engine)
            for file_id in source_ids:
                pipeline.enqueue(file_id, session=session)
            session.commit()
            jobs = session.scalars(select(ParseJob).where(ParseJob.file_id.in_(source_ids)).order_by(ParseJob.id)).all() if source_ids else []
            retry_limit = min(task.max_attempts, 3)
            if task.attempts < retry_limit:
                for job in jobs:
                    if job.status == "failed" and job.attempts < retry_limit:
                        job.status = "queued"
                        job.error_code = None
                session.commit()
            queued = next((job for job in jobs if job.status == "queued"), None)
        if queued is not None:
            try:
                ParsePipeline(self.settings, self.engine).run(queued.id)
            except Exception as exc:
                if self._handle_nonfatal_parse_error(queued.id, exc):
                    pass
                elif task.attempts < retry_limit:
                    raise
                else:
                    with Session(self.engine) as session:
                        job = session.get(ParseJob, queued.id)
                        if job is not None:
                            job.status = "failed"
                            job.error_code = "parse_unavailable"
                            session.commit()
            self.production_queue.advance(task.id, self.owner, "pending_parse")
            return
        self.production_queue.advance(task.id, self.owner, "pending_summary")

    def _pipeline_pending_summary(self, task: PipelineTask) -> None:
        from oa_knowledge.pending_summary import summarize_pending
        summarize_pending(self.settings, self.engine, int(task.logical_item_key))
        # Notification delivery is decoupled from the OA capture pipeline. The
        # notify flag decides whether the summary advances into the delivery
        # stage (notify=True) or is considered complete as-is (notify=False,
        # e.g. the first-deploy baseline). A requested notification must never
        # advance into an unsupported stage.
        payload = json.loads(task.payload_json or "{}")
        if payload.get("notify", True):
            self.production_queue.advance(task.id, self.owner, "notify_feishu")
        else:
            self.production_queue.complete(task.id, self.owner)

    def _pipeline_notify_feishu(self, task: PipelineTask) -> None:
        from oa_knowledge.collector.pending import PendingAdapter
        from oa_knowledge.config import validate_feishu_runtime_config
        from oa_knowledge.notifications.feishu_service import FeishuService, apply_delivery_result
        from oa_knowledge.pending_summary import PendingSummary

        logical_item_id = int(task.logical_item_key)
        payload = json.loads(task.payload_json or "{}")

        # Honor feishu.enabled and fail loudly on misconfiguration. Never treat
        # a broken config as a successful send (plan-0805-02 §1.1).
        state = validate_feishu_runtime_config(self.settings)
        if state == "disabled":
            self.production_queue.complete(task.id, self.owner)
            return
        if state != "ready":
            safe_error = {
                "missing_webhook": "feishu webhook not configured",
                "missing_secret": "feishu signing secret not configured",
                "invalid_webhook": "feishu webhook URL is invalid",
            }.get(state, "feishu misconfigured")
            self.production_queue.fail(
                task.id, self.owner, "FEISHU_MISCONFIGURED", safe_error, recoverable=False
            )
            return

        service = FeishuService(self.settings)

        with Session(self.engine) as session:
            version = session.scalar(
                select(SummaryVersion).where(
                    SummaryVersion.logical_item_id == logical_item_id,
                    SummaryVersion.summary_kind == "pending",
                    SummaryVersion.status == "current",
                ).order_by(SummaryVersion.version.desc()).limit(1)
            )
            if version is None:
                self.production_queue.fail(task.id, self.owner, "PENDING_SUMMARY_MISSING", "no current pending summary", recoverable=False)
                return
            summary = PendingSummary.model_validate_json(version.structured_json)

            occurrence = None
            occurrence_id = payload.get("occurrence_id")
            if occurrence_id is not None:
                occurrence = session.get(ItemOccurrence, int(occurrence_id))
            if occurrence is None:
                occurrence = session.scalar(select(ItemOccurrence).where(
                    ItemOccurrence.logical_item_id == logical_item_id,
                    ItemOccurrence.channel == "pending",
                ).order_by(ItemOccurrence.id.desc()).limit(1))
            title = (occurrence.title if occurrence else None) or summary.matter_type or f"待办 {logical_item_id}"
            sender = occurrence.sender if occurrence else None
            current_node = occurrence.current_node if occurrence else None
            deadline_text = occurrence.deadline_text if occurrence else None
            detail_url = occurrence.detail_url if (occurrence and occurrence.detail_url) else None
            if not detail_url and occurrence and occurrence.affair_id_text:
                detail_url = PendingAdapter.detail_url(self.settings.browser.base_url, occurrence.affair_id_text)

            idem_key = f"feishu:pending:{logical_item_id}:{version.input_hash}"
            existing = session.scalar(select(NotificationDelivery).where(
                NotificationDelivery.idempotency_key == idem_key,
            ))
            if existing is not None and existing.status == "sent":
                session.expunge(existing)
                self.production_queue.advance(task.id, self.owner, "pending_cleanup")
                return
            if existing is not None and existing.status in {"sending", "unknown"}:
                if existing.status == "sending":
                    existing.status = "unknown"
                    existing.error_code = "delivery_outcome_unknown"
                    existing.last_error = "worker stopped while Feishu delivery was in progress"
                    existing.next_retry_at = None
                    session.commit()
                self.production_queue.fail(
                    task.id, self.owner, "FEISHU_OUTCOME_UNKNOWN",
                    "Feishu delivery may have succeeded; verify before retrying",
                    recoverable=False,
                )
                return
            delivery = existing or NotificationDelivery(
                logical_item_id=logical_item_id,
                snapshot_id=version.snapshot_id,
                channel="feishu",
                notification_type="pending_summary",
                idempotency_key=idem_key,
                status="queued",
            )
            delivery.channel = "feishu"
            delivery.notification_type = "pending_summary"
            delivery.attempts = (delivery.attempts or 0) + 1
            delivery.status = "sending"
            session.add(delivery)
            session.commit()

        result = service.send_pending_summary(
            summary,
            title=title,
            sender=sender or "",
            current_node=current_node or "",
            deadline_text=deadline_text or "",
            detail_url=detail_url or "",
        )
        now = datetime.now(timezone.utc)
        with Session(self.engine) as session:
            delivery = session.scalar(select(NotificationDelivery).where(
                NotificationDelivery.idempotency_key == idem_key,
            ))
            if delivery is None:
                delivery = NotificationDelivery(
                    logical_item_id=logical_item_id,
                    snapshot_id=version.snapshot_id,
                    channel="feishu",
                    notification_type="pending_summary",
                    idempotency_key=idem_key,
                )
                session.add(delivery)
            apply_delivery_result(delivery, result, now)
            session.commit()

        # A successful send advances to the independent cleanup stage. A
        # retryable transport error is re-queued (with backoff) by the queue;
        # anything else is parked for manual retry so we never blindly re-push
        # an uncertain delivery (§3.2).
        if result.status == "sent":
            self.production_queue.advance(task.id, self.owner, "pending_cleanup")
        else:
            self.production_queue.fail(
                task.id, self.owner, "FEISHU_SEND_FAILED",
                result.safe_error or "feishu delivery failed", recoverable=result.retryable,
            )

    def _pipeline_pending_cleanup(self, task: PipelineTask) -> None:
        from oa_knowledge.pending_cleanup import CLEANED, perform_cleanup

        payload = json.loads(task.payload_json or "{}")
        occurrence_id = payload.get("occurrence_id")
        with Session(self.engine) as session:
            occurrence = session.get(ItemOccurrence, occurrence_id) if occurrence_id is not None else session.scalar(
                select(ItemOccurrence).where(
                    ItemOccurrence.logical_item_id == int(task.logical_item_key),
                    ItemOccurrence.channel == "pending",
                ).order_by(ItemOccurrence.id.desc()).limit(1)
            )
            if occurrence is None:
                self.production_queue.fail(task.id, self.owner, "PENDING_OCCURRENCE_MISSING", "pending occurrence missing", recoverable=False)
                return
            if occurrence.cleanup_status == CLEANED:
                self.production_queue.complete(task.id, self.owner)
                return
            try:
                perform_cleanup(
                    session, occurrence, self.settings, datetime.now(timezone.utc),
                    retry_failed=True,
                )
                session.commit()
            except ValueError as exc:
                session.rollback()
                self.production_queue.fail(task.id, self.owner, "PENDING_CLEANUP_NOT_READY", str(exc), recoverable=True)
                return
            except Exception as exc:  # cleanup stores its failure status for retry
                # ``perform_cleanup`` records ``cleanup_failed`` before it
                # raises. Persist that ledger state; rolling back here would
                # turn a retry into an opaque repeated failure.
                session.commit()
                self.production_queue.fail(task.id, self.owner, "PENDING_CLEANUP_FAILED", type(exc).__name__, recoverable=True)
                return
        self.production_queue.complete(task.id, self.owner)
