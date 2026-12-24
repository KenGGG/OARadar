from __future__ import annotations

import json
import hashlib
from datetime import datetime, timezone
from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.db.models import OAManifestItem, OperationJob

ONLINE_AUDIT_BATCH_SIZE = 25
ONLINE_AUDIT_BATCH_SECONDS = 60


class OnlineAuditHandlers:
    """Read-only online verification and browser lease handling."""

    def _execute_online_audit(self, job_id: int) -> None:
        from oa_knowledge.resources import ResourceCoordinator
        coordinator = ResourceCoordinator(self.engine)
        lease = coordinator.acquire('oa_browser', self.owner, ttl_seconds=1800, uses_local_gpu=False)
        if lease is None:
            with Session(self.engine) as session:
                job = session.get(OperationJob, job_id)
                if job:
                    job.status = 'queued'
                    job.lease_owner = None
                    job.lease_expires_at = None
                    job.finished_at = None
                    session.commit()
            return
        try:
            self._execute_online_audit_with_browser(job_id)
        finally:
            coordinator.release(lease, self.owner)

    def _execute_online_audit_with_browser(self, job_id: int) -> None:
        from oa_knowledge.collector.browser import BrowserSession, LoginState
        from oa_knowledge.collector.detail import CollaborationDetailAdapter
        from oa_knowledge.db.models import OnlineAuditRun
        from oa_knowledge.online_audit import ATTACHMENT_ROLES, AuditObservation, execute_audit, fail_audit, fingerprint_attachments
        with Session(self.engine) as session:
            run = session.scalar(select(OnlineAuditRun).where(OnlineAuditRun.job_id == job_id))
            if run is None:
                self._finish(job_id, "failed", "audit_run_not_found"); return
            run_id = run.id
            job = session.get(OperationJob, job_id)
            inventory_only = bool(json.loads(job.parameters_json or '{}').get('inventory_only')) if job else False
            if job:
                job.status = "running"; job.started_at = job.started_at or datetime.now(timezone.utc)
                session.commit()
        with BrowserSession(self.settings, headed=False) as browser:
            if self._verify_oa_login(browser) != LoginState.AUTHENTICATED:
                fail_audit(self.settings, run_id, "OA_AUTH_EXPIRED")
                self._finish(job_id, "failed", "OA_AUTH_EXPIRED")
                return
            if browser.page is None:
                raise RuntimeError("browser page is not available")
            # Strict verification deliberately downloads fresh OA bytes instead
            # of resolving from the local archive cache. The capture remains in
            # memory and never overwrites an existing original.
            verification_adapter = (CollaborationDetailAdapter(browser.page, inventory_only=True)
                                    if inventory_only else CollaborationDetailAdapter(browser.page))

            def inspect(item) -> AuditObservation:
                if not item.workitem_id_text:
                    raise RuntimeError("OA item identifier unavailable")
                try:
                    capture = verification_adapter.capture_direct(
                        browser.base_url, item.workitem_id_text,
                        max_depth=self.settings.collector.max_attachment_depth,
                        total_timeout_seconds=self.settings.online_audit.item_timeout_seconds,
                        download_timeout_seconds=self.settings.online_audit.download_timeout_seconds,
                    )
                except LookupError:
                    if not inventory_only:
                        raise
                    # An unavailable generic summary is not proof of an empty
                    # inventory. Try the actual Done-list link, still metadata
                    # only, before requiring manual access checks.
                    from oa_knowledge.collector.done import DoneAdapter
                    from oa_knowledge.collector.capture_support import _oa_detail_url
                    with Session(self.engine) as db:
                        manifest = db.get(OAManifestItem, item.manifest_item_id)
                        page_number = manifest.list_page
                    listing = DoneAdapter(browser.page, f'{browser.base_url}{self.settings.browser.done_list_path}')
                    listing.open_list()
                    located = listing.locate_item(page_number, item.title, item.workitem_id_text, self.settings.collector.list_page_delay_seconds)
                    link = listing.detail_link_for_item(located)
                    capture = verification_adapter.capture(
                        located, direct_url=_oa_detail_url(browser.base_url, link) if link else None,
                        max_depth=self.settings.collector.max_attachment_depth,
                        total_timeout_seconds=self.settings.online_audit.item_timeout_seconds,
                        download_timeout_seconds=self.settings.online_audit.download_timeout_seconds,
                    )
                if any(
                    issue.get("kind") == "capture_timeout"
                    for issue in capture.capture_issues
                ):
                    raise TimeoutError("online audit item capture timed out")
                if inventory_only:
                    from oa_knowledge.online_audit import observe_inventory_capture, resolve_inventory_alias
                    return observe_inventory_capture(capture, resolve_alias=lambda alias, candidates, container:
                        resolve_inventory_alias(self.settings, self.engine, item.oa_item_key, alias, candidates, container))
                attachments = list(capture.attachments)
                for container in capture.related_containers:
                    attachments.extend(container.attachments)
                by_key = {}
                for attachment in attachments:
                    if attachment.file_role not in ATTACHMENT_ROLES:
                        continue
                    digest = hashlib.sha256(attachment.content).hexdigest() if attachment.content is not None else None
                    by_key.setdefault(attachment.attachment_key, (
                        attachment.file_role, attachment.attachment_key,
                        attachment.size_bytes, digest,
                    ))
                inventory_hash, content_hash = fingerprint_attachments(list(by_key.values()))
                depth_limit = any(container.has_unvisited_children for container in capture.related_containers)
                depth_limit = depth_limit or any(
                    issue.get("kind") == "depth_limit_reached" for issue in capture.capture_issues
                )
                return AuditObservation(
                    recognized_attachments=len(by_key),
                    online_inventory_sha256=inventory_hash,
                    online_content_sha256=content_hash,
                    depth_limit_reached=depth_limit,
                    attachment_evidence=tuple(by_key.values()),
                )

            try:
                execute_audit(
                    self.settings, run_id,
                    inspect_item=inspect,
                    max_items=ONLINE_AUDIT_BATCH_SIZE,
                    max_seconds=ONLINE_AUDIT_BATCH_SECONDS,
                )
            except Exception:
                fail_audit(self.settings, run_id, "AUDIT_WORKER_ERROR")
                raise
