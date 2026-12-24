from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.exc import OperationalError

from oa_knowledge.config import Settings
from oa_knowledge.archive import atomic_write_bytes
from oa_knowledge.constants import BatchStatus, LEASE_TTL
from oa_knowledge.code_revision import package_fingerprint
from oa_knowledge.db.engine import acquire_claim_writer, create_db_engine, schema_revision
from oa_knowledge.db.models import ArchivedFile, BatchItem, CollectionBatch, ExclusionPolicy, OAItem, OAManifestItem, OperationEvent, OperationJob, PipelineTask, ReviewEntry
from oa_knowledge.production_pipeline import ProductionQueue
from oa_knowledge.resources import PipelineResourceBusyError
from oa_knowledge.ops.audit import audit_database
from oa_knowledge.source_roles import MARKDOWN_SOURCE_ROLES
from oa_knowledge.ops.capacity import capacity_report
from oa_knowledge.web.archive_maintenance_jobs import ArchiveMaintenanceHandlers
from oa_knowledge.web.done_manifest_jobs import DoneManifestHandlers
from oa_knowledge.web.pending_jobs import PendingJobHandlers
from oa_knowledge.web.local_delivery_jobs import LocalDeliveryHandlers
from oa_knowledge.web.online_audit_jobs import OnlineAuditHandlers
from oa_knowledge.web.cli_runner import run_cli
from oa_knowledge.web.status import _apply_policy_to_pending, execute_archive_job


ONLINE_AUDIT_YIELD = timedelta(seconds=5)
PIPELINE_HEARTBEAT_SECONDS = 60


def _has_verified_attachment(session: Session, oa_item_key: str) -> bool:
    """True when the OA item already has at least one verified source attachment."""
    item = session.scalar(select(OAItem.id).where(OAItem.oa_item_key == oa_item_key))
    if item is None:
        return False
    count = session.scalar(select(func.count()).select_from(ArchivedFile).where(
        ArchivedFile.oa_item_id == item,
        ArchivedFile.file_role.in_(MARKDOWN_SOURCE_ROLES),
        ArchivedFile.download_status == "verified",
    )) or 0
    return count > 0


class OperationWorker(PendingJobHandlers, LocalDeliveryHandlers, OnlineAuditHandlers, ArchiveMaintenanceHandlers, DoneManifestHandlers):
    """Single durable worker for Web-enqueued OA read-only operations."""

    def __init__(self, settings: Settings, config_path: Path | None = None) -> None:
        self.settings = settings
        self.config_path = config_path
        self.owner = f"worker-{os.getpid()}"
        self.engine = create_db_engine(settings.database_path)
        self.production_queue = ProductionQueue(self.engine)
        self._runtime_version = None
        self._last_heartbeat = None

    def close(self) -> None:
        self.engine.dispose()
        try:
            (self.settings.runtime_root / "operation-worker.json").unlink(missing_ok=True)
        except PermissionError:
            if os.name != "nt":
                raise

    @staticmethod
    def _completed_scan_progress(pending: dict, done: dict) -> tuple[int, int]:
        """Represent a finished scan as 100%; detailed counts remain separate."""
        processed = (pending.get("source_total", 0) or 0) + (done.get("new_items", 0) or 0)
        return processed, processed

    def recover_expired(self) -> int:
        now = datetime.now(timezone.utc)
        with Session(self.engine) as session:
            candidates = session.scalars(select(OperationJob).where(OperationJob.status.in_(('running', 'queued')))).all()
            jobs = [job for job in candidates if (
                job.lease_expires_at is None
                or (job.lease_expires_at.replace(tzinfo=timezone.utc) if job.lease_expires_at.tzinfo is None else job.lease_expires_at) < now
                or not self._lease_owner_alive(job.lease_owner)
            )]
            for job in jobs:
                if job.status == "running":
                    job.status = "queued"
                job.lease_owner = None
                job.lease_expires_at = None
                job.last_error_code = "recovered_expired_lease"
                self._event(session, job, "recovered", "queued", {"reason": "expired_lease"})
            session.commit()
            operation_count = len(jobs)
        from oa_knowledge.resources import ResourceCoordinator
        lease_count = ResourceCoordinator(self.engine).recover_dead_owners(self._lease_owner_alive)
        return operation_count + self.production_queue.recover_abandoned(self._lease_owner_alive) + lease_count

    @staticmethod
    def _lease_owner_alive(owner: str | None) -> bool:
        if not owner or not owner.startswith("worker-"):
            return False
        try:
            pid = int(owner.removeprefix("worker-"))
            if os.name == "nt":
                import ctypes
                from ctypes import wintypes
                api = ctypes.WinDLL("kernel32", use_last_error=True)
                api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
                api.OpenProcess.restype = wintypes.HANDLE
                api.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
                api.GetExitCodeProcess.restype = wintypes.BOOL
                api.CloseHandle.argtypes = [wintypes.HANDLE]
                handle = api.OpenProcess(0x1000, False, pid)
                if not handle:
                    # Access denied means the PID exists, so do not steal its lease.
                    return ctypes.get_last_error() == 5
                try:
                    code = wintypes.DWORD()
                    return bool(api.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 259)
                finally:
                    api.CloseHandle(handle)
            command = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
        except (ValueError, OSError):
            return False
        return "oa" in command and "worker" in command

    def run_once(self) -> bool:
        # Desktop inventory/download batches release the browser between
        # checkpoints. Do not let audit/realtime work take every intervening
        # slot and starve the daily scan. The separate local delivery worker
        # continues executing conversion stages independently.
        now = datetime.now(timezone.utc)
        with Session(self.engine) as session:
            desktop_collection_waiting = session.scalar(select(OperationJob.id).where(
                OperationJob.job_type.in_(("done_inventory", "done_download")),
                OperationJob.status.in_(("queued", "running")),
                OperationJob.lease_owner.is_not(None),
                OperationJob.lease_owner != self.owner,
                OperationJob.lease_expires_at > now,
            ).limit(1))
        if desktop_collection_waiting is not None:
            return False
        if self._awaiting_download(now):
            return False
        # Keep verified migration ahead of historical Markdown work. During an
        # unfinished audit this is a cheap no-op; after completion it creates
        # the durable migration job before history can be claimed.
        from oa_knowledge.archive_migration_campaign import ensure_verified_archive_migration
        ensure_verified_archive_migration(self.engine)
        job_id = self._claim_next()
        if job_id is None:
            queue_names = None
            with Session(self.engine) as session:
                online_audit_waiting = session.scalar(select(OperationJob.id).where(
                    OperationJob.job_type == "online_audit",
                    OperationJob.status.in_(("queued", "running")),
                ).limit(1)) is not None
            if online_audit_waiting:
                # Audit batches deliberately yield for realtime work. Historical
                # rebuilds wait until verification finishes.
                queue_names = ("realtime_pending", "realtime_done")
            task = self.production_queue.claim(self.owner, queue_names=queue_names)
            if task is None:
                return False
            self._write_runtime_status("working", self._pipeline_activity(task.stage))
            self._execute_pipeline_task(task)
            return True
        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None:
                return False
            job_type = job.job_type
        try:
            self._write_runtime_status("working", self._job_activity(job_type))
            if job_type == "archive_batch":
                execute_archive_job(self.settings, job_id, self.config_path)
            elif job_type == "discovery":
                self._execute_discovery(job_id)
            elif job_type == "backfill_campaign":
                self._execute_backfill_campaign(job_id)
            elif job_type == "full_manifest":
                self._execute_full_manifest(job_id)
            elif job_type == "full_manifest_retry":
                self._execute_full_manifest_retry(job_id)
            elif job_type in {"done_inventory", "done_download", "done_login", "done_review"}:
                from oa_knowledge.done_collection import run_inventory, run_download, run_login, run_review
                {"done_inventory": run_inventory, "done_download": run_download, "done_login": run_login, "done_review": run_review}[job_type](self, job_id)
            elif job_type == "done_incremental":
                self._execute_done_incremental(job_id)
            elif job_type == "online_audit":
                self._execute_online_audit(job_id)
            elif job_type == "verified_archive_migration":
                self._execute_verified_archive_migration(job_id)
            elif job_type == "archive_date_reconcile":
                self._execute_archive_date_reconcile(job_id)
            elif job_type in ("scheduled_bootstrap", "scheduled_hourly", "scheduled_nightly"):
                self._execute_scheduled_scan(job_id)
            elif job_type == "data_governance":
                self._execute_data_governance(job_id)
            else:
                self._finish(job_id, "failed", "unsupported_job_type")
        except Exception as exc:
            if job_type == "online_audit":
                from oa_knowledge.db.models import OnlineAuditRun
                from oa_knowledge.online_audit import fail_audit
                with Session(self.engine) as session:
                    run_id = session.scalar(select(OnlineAuditRun.id).where(OnlineAuditRun.job_id == job_id))
                if run_id is not None:
                    fail_audit(self.settings, run_id, "AUDIT_WORKER_ERROR")
            self._finish(job_id, "failed", f"worker_exception_{type(exc).__name__}")
        return True

    def _awaiting_download(self, now: datetime) -> bool:
        """Leave the browser slot free across the daily inventory/download handoff."""
        try:
            daily = json.loads((self.settings.runtime_root / "daily-done.json").read_text(encoding="utf8"))
            if not isinstance(daily, dict):
                return False
            if daily.get("phase") != "inventory" or daily.get("status") not in ("syncing", "waiting"):
                return False
            age = (now - datetime.fromisoformat(daily["heartbeat_at"])).total_seconds()
            if not 0 <= age <= max(120, self.settings.daily_done.poll_seconds * 3):
                return False
            identity = int(daily["inventory_job_id"])
        except (OSError, KeyError, ValueError, TypeError):
            return False
        with Session(self.engine) as session:
            if session.scalar(select(OperationJob.id).where(
                OperationJob.job_type != "online_audit", OperationJob.status.in_(("queued", "running")),
            ).limit(1)) is not None:
                return False
            return session.scalar(select(OperationJob.id).where(
                OperationJob.id == identity,
                OperationJob.job_type == "done_inventory",
                OperationJob.status == "completed",
            )) is not None

    @staticmethod
    def _job_activity(job_type: str) -> str:
        return {
            "online_audit": "正在逐项核验已办",
            "scheduled_bootstrap": "正在执行初始化扫描",
            "scheduled_hourly": "正在扫描待办与新增已办",
            "scheduled_nightly": "正在执行夜间归档检查",
            "full_manifest": "正在同步 OA 已办清单",
            "full_manifest_retry": "正在重试已办清单同步",
            "done_incremental": "正在增量检查已办",
            "archive_batch": "正在下载并归档已办",
            "backfill_campaign": "正在补齐历史已办",
            "verified_archive_migration": "正在迁移已核验历史原件",
        }.get(job_type, "正在执行本地后台任务")

    @staticmethod
    def _pipeline_activity(stage: str) -> str:
        return {
            "pending_detail": "正在下载待办详情",
            "pending_parse": "正在生成待办 Source Markdown",
            "pending_summary": "正在生成待办摘要",
            "notify_feishu": "正在发送待办飞书提醒",
            "done_capture_and_archive": "正在下载并归档已办",
            "attachment_inventory": "正在核对已办附件清单",
            "parse": "正在生成已办 Source Markdown",
            "source_publish": "正在发布来源 Markdown",
            "curation": "正在整理知识目录",
        }.get(stage, "正在执行 OA 流水线任务")

    def _verify_oa_login(self, browser) -> object:
        self._write_runtime_status("logging_in", "正在验证 OA 登录")
        state = browser.login_with_saved_credentials(30)
        self._write_runtime_status("working", "OA 登录已验证，正在继续当前任务")
        return state

    def _execute_scheduled_scan(self, job_id: int) -> None:
        """Run a scheduled Pending/Done scan as a durable worker job (plan-0806-1 §2.3).

        Delegates to the shared orchestration in ``oa_knowledge.scheduled_sync``
        (the same code the ``oa schedule`` CLI uses) so the browser/lease logic
        lives in exactly one place. The orchestration records a ``Run`` row and
        the worker maps the result into the job's progress/counts.
        """
        from oa_knowledge.db.engine import create_db_engine
        from oa_knowledge.scheduled_sync import (
            run_bootstrap_scan,
            run_hourly_scan,
            run_nightly_scan,
        )

        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None or job.status not in {"queued", "running"}:
                return
            job_type = job.job_type
            job.status = "running"
            job.started_at = job.started_at or datetime.now(timezone.utc)
            job.heartbeat_at = datetime.now(timezone.utc)
            job.lease_expires_at = job.heartbeat_at + LEASE_TTL
            self._event(session, job, "scheduled_scan_started", "running", {"job_type": job_type})
            session.commit()

        scan_func = {
            "scheduled_bootstrap": run_bootstrap_scan,
            "scheduled_hourly": run_hourly_scan,
            "scheduled_nightly": run_nightly_scan,
        }[job_type]

        # Use a throwaway engine so the orchestration's engine.dispose() does not
        # tear down the worker's shared engine.
        scan_engine = create_db_engine(self.settings.database_path)
        try:
            try:
                result = scan_func(scan_engine, self.settings, headed=False)
            except RuntimeError as exc:
                message = str(exc)
                if "authentication" in message.lower():
                    self._finish_scheduled(job_id, "auth_required", "OA_AUTH_EXPIRED", {})
                else:
                    self._finish_scheduled(job_id, "failed", "SCAN_FAILED", {})
                return
            except Exception as exc:
                self._finish_scheduled(job_id, "failed", f"scheduled_exception_{type(exc).__name__}", {})
                return

            pending = result.get("pending", {})
            done = result.get("done", {})
            raw_status = result.get("status", "completed")
            if raw_status == "partial":
                final_status, error = "partial", None
            elif raw_status == "failed":
                final_status, error = "failed", "SCAN_FAILED"
            else:
                final_status, error = "completed", None

            counts = {
                "pending_scanned": pending.get("source_total", 0),
                "pending_created": pending.get("created", 0),
                "pending_updated": pending.get("updated", 0),
                "done_new": done.get("new_items", 0),
                "done_archive_jobs": done.get("download_jobs_enqueued", 0),
                "knowledge_tasks": done.get(
                    "knowledge_tasks_enqueued", done.get("markdown_tasks_enqueued", 0),
                ),
                "feishu_notify_tasks": pending.get("tasks_enqueued", pending.get("created", 0) + pending.get("updated", 0)),
            }
            progress_current, progress_total = self._completed_scan_progress(pending, done)
            self._finish_scheduled(job_id, final_status, error, counts, progress_current, progress_total)
        finally:
            scan_engine.dispose()

    def _finish_scheduled(
        self, job_id: int, status: str, error: str | None, counts: dict,
        progress_current: int = 0, progress_total: int | None = None,
    ) -> None:
        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None:
                return
            job.status = status
            job.last_error_code = error
            job.finished_at = datetime.now(timezone.utc)
            job.progress_current = progress_current
            job.progress_total = progress_total
            job.lease_owner = None
            job.lease_expires_at = None
            self._event(session, job, "scheduled_scan_finished", status, {
                "error": error,
                "counts": counts,
            })
            session.commit()

    def _execute_done_incremental(self, job_id: int) -> None:
        command = [sys.executable, "-m", "oa_knowledge.cli", "manifest", "refresh-head", "--max-pages", "3"]
        if self.config_path is not None:
            command.extend(("--config", str(self.config_path)))
        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None:
                return
            job.status = "running"
            job.started_at = job.started_at or datetime.now(timezone.utc)
            session.commit()
        result = subprocess.run(command, cwd=Path.cwd(), capture_output=True, text=True)
        self._finish(job_id, "completed" if result.returncode == 0 else "failed", None if result.returncode == 0 else f"incremental_exit_{result.returncode}")

    def _heartbeat_pipeline_browser(self, task_id: int) -> None:
        from oa_knowledge.db.models import ResourceLease
        from oa_knowledge.resources import ResourceCoordinator
        owners = tuple(f'{self.owner}:{kind}:{task_id}' for kind in ('done', 'pending', 'oa-resync'))
        with Session(self.engine) as session:
            leases = list(session.execute(select(ResourceLease.id, ResourceLease.owner_id).where(
                ResourceLease.resource_kind == 'oa_browser', ResourceLease.owner_id.in_(owners))))
        coordinator = ResourceCoordinator(self.engine)
        for lease_id, owner in leases:
            coordinator.heartbeat(lease_id, owner, ttl_seconds=600)

    def _execute_pipeline_task(self, task: PipelineTask) -> None:
        from oa_knowledge.production_pipeline import CORE_PIPELINE_STAGES

        if task.stage not in CORE_PIPELINE_STAGES:
            self.production_queue.fail(
                task.id, self.owner, "RETIRED_STAGE", task.stage, recoverable=False,
            )
            return

        heartbeat_stop = threading.Event()

        def refresh_lease() -> None:
            while not heartbeat_stop.wait(PIPELINE_HEARTBEAT_SECONDS):
                try:
                    if not self.production_queue.heartbeat(task.id, self.owner):
                        return
                    # Attachment capture can outlast the browser's ten-minute
                    # lease. Keep that lease alive with its owning task so a
                    # daily scan cannot open the same Chrome profile midway.
                    self._heartbeat_pipeline_browser(task.id)
                except (OSError, OperationalError):
                    logging.getLogger(__name__).debug("pipeline lease heartbeat deferred", exc_info=True)
                    # The business task remains authoritative; a transient
                    # SQLite contention will be retried on the next heartbeat.
                    continue

        self.production_queue.heartbeat(task.id, self.owner)
        heartbeat_thread = threading.Thread(target=refresh_lease, daemon=True)
        heartbeat_thread.start()
        try:
            try:
                if task.stage == "attachment_inventory":
                    self._pipeline_attachment_inventory(task)
                elif task.stage == "parse":
                    self._pipeline_parse(task)
                elif task.stage == "detail_sync" and task.queue_name == "realtime_pending":
                    self._pipeline_pending_detail(task)
                elif task.stage == "pending_summary":
                    self._pipeline_pending_summary(task)
                elif task.stage == "notify_feishu":
                    self._pipeline_notify_feishu(task)
                elif task.stage == "pending_cleanup" and task.queue_name == "realtime_pending":
                    self._pipeline_pending_cleanup(task)
                elif task.stage == "oa_resync" and task.queue_name == "realtime_pending":
                    self._pipeline_oa_resync(task)
                elif task.stage == "done_capture_and_archive" and task.queue_name == "realtime_done":
                    self._pipeline_done_capture_and_archive(task)
                elif task.stage == "archive_verify" and task.queue_name == "realtime_done":
                    self._pipeline_archive_verify(task)
                elif task.stage == "pending_parse":
                    self._pipeline_pending_parse(task)
                elif task.stage == "source_publish":
                    self._pipeline_source_publish(task)
                elif task.stage == "classify":
                    self._pipeline_classify(task)
                elif task.stage == "index_publish":
                    self._pipeline_index_publish(task)
                elif task.stage == "curation":
                    self._pipeline_curation(task)
                elif task.stage == "ollama_extract":
                    # Compatibility for tasks created before the unified pipeline.
                    self._pipeline_done_knowledge(task)
                else:
                    self.production_queue.fail(task.id, self.owner, "PIPELINE_STAGE_NOT_IMPLEMENTED", task.stage, recoverable=False)
            except Exception as exc:
                code = "PIPELINE_RESOURCE_BUSY" if isinstance(exc, PipelineResourceBusyError) else {
                    "TargetClosedError": "BROWSER_CLOSED",
                    "TimeoutError": "OA_TIMEOUT",
                    "PrivateConfigError": "CLASSIFICATION_CONFIG_ERROR",
                    "FileNotFoundError": "ATTACHMENT_DOWNLOAD_FAILED",
                    "DoneKnowledgeError": "OLLAMA_SCHEMA_INVALID",
                    "PendingSummaryError": "OLLAMA_SCHEMA_INVALID",
                }.get(type(exc).__name__, "PIPELINE_TASK_FAILED")
                self.production_queue.fail(
                    task.id, self.owner, code, str(exc) or type(exc).__name__, recoverable=True,
                )
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=1)

    def _pipeline_oa_resync(self, task: PipelineTask) -> None:
        """Re-sync a single cleaned Pending item's display columns from OA.

        Triggered by the web console "与 OA 同步" action. Refreshes only the
        title/sender/current_node/deadline of the targeted occurrence (no
        re-capture, summary, or Feishu re-notify, no business-body persistence);
        if the item is no longer in OA it marks ``oa_gone_at`` (plan-0807-1 §sync).
        """
        from oa_knowledge.pending_sync import resync_pending_item_from_oa
        from oa_knowledge.resources import ResourceCoordinator

        payload = json.loads(task.payload_json or "{}")
        occurrence_id = payload.get("occurrence_id")
        if occurrence_id is None:
            self.production_queue.fail(task.id, self.owner, "OA_RESYNC_NO_OCCURRENCE", "missing occurrence_id", recoverable=False)
            return
        coordinator = ResourceCoordinator(self.engine)
        lease = coordinator.acquire("oa_browser", f"{self.owner}:oa-resync:{task.id}", ttl_seconds=600, uses_local_gpu=False)
        if lease is None:
            raise PipelineResourceBusyError("OA browser is busy")
        try:
            resync_pending_item_from_oa(self.settings, self.engine, int(occurrence_id))
        finally:
            coordinator.release(lease, f"{self.owner}:oa-resync:{task.id}")
        self.production_queue.complete(task.id, self.owner)

    def _pipeline_done_capture_and_archive(self, task: PipelineTask) -> None:
        """Capture + archive a newly discovered Done item, then hand off (plan-0806-1 §3).

        Reuses the existing read-only archive stack (``CollaborationDetailAdapter``,
        ``archive_collaboration_detail``, ``archive_proxy``, ``verified_attachment_resolver``)
        instead of reimplementing archiving. The item is captured, attachments are
        downloaded and verified, the ``OAItem``/``OAManifestItem`` are updated, verified
        files are queued for Markdown export, and the task advances to
        ``attachment_inventory`` for parsing/knowledge extraction.
        """
        from oa_knowledge.collector.capture_support import _oa_detail_url, verified_attachment_resolver
        from oa_knowledge.collector.browser import BrowserSession, LoginState
        from oa_knowledge.collector.detail import AuthRequiredError, CollaborationDetailAdapter
        from oa_knowledge.collector.done import DoneAdapter
        from oa_knowledge.detail_archive import archive_collaboration_detail
        from oa_knowledge.full_manifest import archive_proxy
        from oa_knowledge.resources import ResourceCoordinator

        oa_item_key = task.logical_item_key
        with Session(self.engine) as session:
            manifest = session.scalar(select(OAManifestItem).where(OAManifestItem.oa_item_key == oa_item_key))
            if manifest is None:
                self.production_queue.fail(task.id, self.owner, "MANIFEST_MISSING", "manifest item disappeared", recoverable=False)
                return
            if manifest.processing_status == "skipped" or (manifest.matched_exclusion_keyword or "").strip():
                self.production_queue.complete(task.id, self.owner)
                return
            workitem_id = manifest.workitem_id_text
            manifest_id = manifest.id
            manifest_page = manifest.list_page
            manifest_title = manifest.title
        if not workitem_id:
            self.production_queue.fail(task.id, self.owner, "WORKITEM_ID_MISSING", "no workitem id on manifest", recoverable=False)
            return

        coordinator = ResourceCoordinator(self.engine)
        lease_owner = f"{self.owner}:done:{task.id}"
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
                detail_adapter = CollaborationDetailAdapter(
                    browser.page,
                    attachment_resolver=verified_attachment_resolver(self.engine, self.settings.data_root),
                )
                try:
                    capture = detail_adapter.capture_direct(
                        browser.base_url, workitem_id, max_depth=self.settings.collector.max_attachment_depth,
                        total_timeout_seconds=self.settings.collector.attachment_total_timeout_seconds,
                        download_timeout_seconds=self.settings.collector.download_timeout_seconds,
                    )
                except AuthRequiredError:
                    self.production_queue.fail(task.id, self.owner, "OA_AUTH_EXPIRED", "auth required during detail capture", recoverable=True)
                    return
                except Exception as direct_exc:
                    try:
                        done_adapter = DoneAdapter(
                            browser.page,
                            f"{browser.base_url}{self.settings.browser.done_list_path}",
                        )
                        done_adapter.open_list()
                        located_id = done_adapter.locate_item(
                            manifest_page, manifest_title, workitem_id,
                            self.settings.collector.list_page_delay_seconds,
                        )
                        detail_link = done_adapter.detail_link_for_item(located_id)
                        capture = detail_adapter.capture(
                            located_id, max_depth=self.settings.collector.max_attachment_depth,
                            total_timeout_seconds=self.settings.collector.attachment_total_timeout_seconds,
                            download_timeout_seconds=self.settings.collector.download_timeout_seconds,
                            direct_url=_oa_detail_url(browser.base_url, detail_link) if detail_link else None,
                        )
                    except AuthRequiredError:
                        self.production_queue.fail(task.id, self.owner, "OA_AUTH_EXPIRED", "auth required during detail fallback", recoverable=True)
                        return
                    except Exception as fallback_exc:
                        if type(fallback_exc).__name__ in {"TargetClosedError", "TimeoutError"}:
                            raise
                        raise RuntimeError(
                            f"direct detail failed: {type(direct_exc).__name__}; "
                            f"list fallback failed: {type(fallback_exc).__name__}"
                        ) from fallback_exc
                attachments = list(capture.attachments) + [a for container in capture.related_containers for a in container.attachments]
                with Session(self.engine) as session:
                    manifest = session.get(OAManifestItem, manifest_id)
                    assert manifest is not None
                    proxy = archive_proxy(manifest)
                    archive_collaboration_detail(session, proxy, capture, self.settings.data_root)
                    manifest.archive_relpath = session.scalar(
                        select(OAItem.archive_relpath).where(OAItem.oa_item_key == oa_item_key)
                    )
                    if proxy.archive_status == "archived":
                        if attachments or _has_verified_attachment(session, oa_item_key):
                            manifest.processing_status = "downloaded"
                            manifest.no_attachment_confirmed = False
                            manifest.last_error = None
                            manifest.failure_stage = None
                        elif capture.no_attachment_confirmed:
                            manifest.processing_status = "no_attachment"
                            manifest.no_attachment_confirmed = True
                            manifest.last_error = None
                            manifest.failure_stage = None
                        else:
                            manifest.processing_status = "download_failed"
                            manifest.no_attachment_confirmed = False
                            manifest.retry_count += 1
                            manifest.last_error = "OA attachment inventory was not confirmed"
                            manifest.failure_stage = "attachment_inventory"
                    elif proxy.archive_status == "depth_limit_reached":
                        manifest.processing_status = "depth_limit_reached"
                        manifest.no_attachment_confirmed = False
                        manifest.last_error = "attachment container depth limit reached"
                        manifest.failure_stage = "archive_verify"
                    else:
                        manifest.processing_status = "download_failed"
                        manifest.no_attachment_confirmed = False
                        manifest.retry_count += 1
                        manifest.last_error = proxy.last_error
                        manifest.failure_stage = "attachment"
                    verified_sources = session.scalar(select(func.count()).select_from(ArchivedFile).join(OAItem).where(
                        OAItem.oa_item_key == oa_item_key,
                        ArchivedFile.download_status == "verified",
                        ArchivedFile.file_role.in_(MARKDOWN_SOURCE_ROLES),
                    )) or 0
                    session.commit()
                if proxy.archive_status != "archived":
                    code = "DEPTH_LIMIT_REACHED" if proxy.archive_status == "depth_limit_reached" else "ARCHIVE_FAILED"
                    self.production_queue.fail(
                        task.id, self.owner, code, proxy.last_error or "archive failed",
                        recoverable=code != "DEPTH_LIMIT_REACHED",
                    )
                    return
                self.production_queue.advance(
                    task.id, self.owner, "archive_verify",
                    progress_current=verified_sources, progress_total=len(attachments) if attachments else 0,
                )
        finally:
            coordinator.release(lease, lease_owner)

    def _pipeline_archive_verify(self, task: PipelineTask) -> None:
        from oa_knowledge.done_archive import verify_done_archive

        with Session(self.engine) as session:
            result = verify_done_archive(session, self.settings, task.logical_item_key)
            manifest = session.scalar(select(OAManifestItem).where(
                OAManifestItem.oa_item_key == task.logical_item_key,
            ))
            if result.status == "failed":
                if manifest is not None:
                    manifest.processing_status = "download_failed"
                    manifest.failure_stage = "archive_verify"
                    manifest.last_error = result.reason
                    session.commit()
                self.production_queue.fail(
                    task.id, self.owner, result.reason or "ARCHIVE_VERIFY_FAILED",
                    "local archive verification failed", recoverable=False,
                )
                return
            if manifest is not None:
                manifest.processing_status = "downloaded" if result.status == "verified" else "no_attachment"
                manifest.failure_stage = None
                manifest.last_error = None
                session.commit()

        self.production_queue.enqueue_delivery(task.logical_item_key, result.content_signature)
        self.production_queue.complete(task.id, self.owner)

    def _pipeline_done_knowledge(self, task: PipelineTask) -> None:
        from oa_knowledge.done_knowledge import NoAttachmentEvidence, generate_done_knowledge
        try:
            generate_done_knowledge(self.settings, self.engine, task.logical_item_key)
        except NoAttachmentEvidence:
            self.production_queue.complete(task.id, self.owner)
            return
        except LookupError as exc:
            self.production_queue.fail(task.id, self.owner, "PARSE_QUALITY_REJECTED", type(exc).__name__, recoverable=False)
            return
        self.production_queue.complete(task.id, self.owner)

    def run_forever(self, poll_seconds: float = 2.0) -> None:
        self.recover_expired()
        from oa_knowledge.curation.classifier import PROMPT_VERSION
        from oa_knowledge.curation.rules import RULES_VERSION
        from oa_knowledge.curation.schemas import SCHEMA_VERSION
        self.production_queue.enqueue_stale_curation(
            rules_version=RULES_VERSION,
            prompt_version=PROMPT_VERSION,
            schema_version=SCHEMA_VERSION,
        )
        while True:
            # The worker process is persistent, but an OA browser session is
            # scoped to one operation and closed by BrowserSession.__exit__.
            # Keep that distinction visible while the scheduler waits.
            self._write_runtime_status("idle", "当前未登录 OA，等待下次定时任务")
            if not self.run_once():
                time.sleep(poll_seconds)

    def _write_runtime_status(self, status: str = "idle", activity: str | None = None) -> None:
        now = time.monotonic()
        if self._last_heartbeat:
            previous, prior_status, prior_activity = self._last_heartbeat
            if (status, activity) == (prior_status, prior_activity) and now - previous < 15:
                return
        if self._runtime_version is None:
            self._runtime_version = {
                "loaded_code_sha256": package_fingerprint(),
                "schema_revision": schema_revision(self.engine),
            }
        payload = json.dumps({
            **self._runtime_version,
            "owner": self.owner,
            "pid": os.getpid(),
            "status": status,
            "activity": activity,
            "heartbeat_at": datetime.now(timezone.utc).isoformat(),
        }).encode("utf-8")
        try:
            destination = atomic_write_bytes(payload, self.settings.state_root, "runtime/operation-worker.json")
            os.chmod(destination, 0o600)
            self._last_heartbeat = (now, status, activity)
        except PermissionError:
            # Windows readers/antivirus can momentarily deny atomic replacement.
            # This advisory heartbeat must not stop the durable download worker.
            if os.name != "nt":
                raise

    def _claim_next(self) -> int | None:
        now = datetime.now(timezone.utc)
        with Session(self.engine) as session:
            ready_realtime = session.scalar(select(PipelineTask.id).where(
                PipelineTask.queue_name.in_(("realtime_pending", "realtime_done")),
                PipelineTask.status == "queued",
                or_(PipelineTask.next_retry_at.is_(None), PipelineTask.next_retry_at <= now),
            ).limit(1)) is not None
            priority = case(
                (and_(OperationJob.job_type == "full_manifest_retry", OperationJob.parameters_json.like('%"source_status": "download_failed"%')), 0),
                (OperationJob.job_type == "full_manifest_retry", 1),
                else_=2,
            )
            conditions = [
                OperationJob.status == "queued",
                or_(OperationJob.lease_expires_at.is_(None), OperationJob.lease_expires_at < now, OperationJob.lease_owner == self.owner),
                or_(
                    OperationJob.job_type.notin_(("online_audit", "verified_archive_migration")),
                    OperationJob.heartbeat_at.is_(None),
                    OperationJob.heartbeat_at < now - ONLINE_AUDIT_YIELD,
                ),
            ]
            if ready_realtime:
                conditions.append(OperationJob.job_type.notin_((
                    "online_audit", "verified_archive_migration", "data_governance",
                )))
            candidate = select(OperationJob).where(*conditions).order_by(priority, OperationJob.id.desc()).limit(1)
            if session.scalar(candidate.with_only_columns(OperationJob.id)) is None or not acquire_claim_writer(session):
                return None
            job = session.scalar(candidate)
            if job is None:
                return None
            now = datetime.now(timezone.utc)
            job.lease_owner = self.owner
            job.lease_expires_at = now + LEASE_TTL
            job.heartbeat_at = now
            session.commit()
            return job.id

    def _execute_discovery(self, job_id: int) -> None:
        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None or job.status != "queued" or job.lease_owner != self.owner:
                return
            parameters = json.loads(job.parameters_json)
            batch = session.get(CollectionBatch, int(parameters["batch_id"]))
            if batch is None:
                self._set_failed(session, job, "batch_not_found")
                session.commit()
                return
            if batch.frozen_at is None:
                if batch.status != BatchStatus.PLANNED:
                    self._set_failed(session, job, f"cannot_freeze_{batch.status}")
                    session.commit()
                    return
                batch.frozen_at = datetime.now(timezone.utc)
            job.status = "running"
            job.started_at = job.started_at or datetime.now(timezone.utc)
            job.heartbeat_at = datetime.now(timezone.utc)
            self._event(session, job, "started", "running", {"batch_key": batch.batch_key})
            batch_key = batch.batch_key
            session.commit()

        command = [sys.executable, "-m", "oa_knowledge.cli", "batch", "discover", batch_key]
        if self.config_path is not None:
            command.extend(("--config", str(self.config_path)))
        try:
            result = subprocess.run(
                command, cwd=Path.cwd(), capture_output=True, text=True,
                timeout=1800, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self._finish(job_id, "failed", type(exc).__name__)
            return

        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None:
                return
            payload: dict = {}
            for line in reversed(result.stdout.splitlines()):
                try:
                    payload = json.loads(line)
                    break
                except json.JSONDecodeError:
                    continue
            if result.returncode == 3:
                status, error = "auth_required", "auth_required"
            elif result.returncode != 0:
                status, error = "failed", f"exit_{result.returncode}"
            else:
                status, error = "completed", None
                for policy in session.scalars(select(ExclusionPolicy).where(ExclusionPolicy.enabled.is_(True))).all():
                    _apply_policy_to_pending(session, policy)
            job.status = status
            job.last_error_code = error
            job.progress_current = int(payload.get("discovered_count", 0))
            job.progress_total = int(payload.get("planned_limit", job.progress_total or 0))
            job.finished_at = datetime.now(timezone.utc)
            job.heartbeat_at = job.finished_at
            job.lease_owner = None
            job.lease_expires_at = None
            self._event(session, job, "finished", status, {"discovered": job.progress_current})
            session.commit()

    def _execute_backfill_campaign(self, job_id: int) -> None:
        """Run all Stage 2A-7 windows serially, stopping at every safety gate."""
        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None or job.status != "queued" or job.lease_owner != self.owner:
                return
            parameters = json.loads(job.parameters_json)
            job.status = "running"
            job.started_at = job.started_at or datetime.now(timezone.utc)
            job.progress_current = session.scalar(select(func.count()).select_from(BatchItem).join(CollectionBatch).where(
                CollectionBatch.notes.like("backfill:v1%"),
                BatchItem.archive_status.in_(("archived", "confirmed_skip", "review_required")),
            )) or 0
            self._event(session, job, "started", "running", parameters)
            session.commit()

        consecutive_runner_failures = 0
        while True:
            with Session(self.engine) as session:
                job = session.get(OperationJob, job_id)
                if job is None or job.status != "running":
                    return
                batch = session.scalar(
                    select(CollectionBatch)
                    .where(CollectionBatch.notes.like("backfill:v1%"), CollectionBatch.status != BatchStatus.COMPLETED)
                    .order_by(CollectionBatch.window_start.desc(), CollectionBatch.id.desc()).limit(1)
                )
                if batch is not None:
                    self._resolve_recovered_collection_issues(session, batch.id)
                    failed_items = session.scalars(select(BatchItem).where(
                        BatchItem.batch_id == batch.id,
                        BatchItem.archive_status.in_(("collect_failed", "download_failed")),
                    )).all()
                    pending = session.scalar(select(func.count()).select_from(BatchItem).where(
                        BatchItem.batch_id == batch.id,
                        BatchItem.archive_status.in_(("pending", "archiving")),
                    )) or 0
                    if failed_items:
                        self._record_collection_issues(session, batch.id)
                        for item in failed_items:
                            if item.retry_count < 2:
                                item.archive_status = "pending"
                                item.last_error = None
                            else:
                                item.archive_status = "review_required"
                        self._event(session, job, "items_quarantined", "running", {
                            "batch_id": batch.id,
                            "retrying": sum(item.retry_count < 2 for item in failed_items),
                            "review_required": sum(item.retry_count >= 2 for item in failed_items),
                        })
                        session.flush()
                        archived = session.scalar(select(func.count()).select_from(BatchItem).where(
                            BatchItem.batch_id == batch.id, BatchItem.archive_status == "archived",
                        )) or 0
                        skipped = session.scalar(select(func.count()).select_from(BatchItem).where(
                            BatchItem.batch_id == batch.id, BatchItem.archive_status == "confirmed_skip",
                        )) or 0
                        reviewed = session.scalar(select(func.count()).select_from(BatchItem).where(
                            BatchItem.batch_id == batch.id, BatchItem.archive_status == "review_required",
                        )) or 0
                        active_failed = session.scalar(select(func.count()).select_from(BatchItem).where(
                            BatchItem.batch_id == batch.id,
                            BatchItem.archive_status.in_(("collect_failed", "download_failed")),
                        )) or 0
                        batch.archived_count = archived
                        batch.skipped_count = skipped
                        batch.failed_count = reviewed + active_failed
                        if archived + skipped + reviewed == batch.discovered_count:
                            batch.status = BatchStatus.COMPLETED
                            batch.finished_at = datetime.now(timezone.utc)
                            pending = 0
                            batch_key = batch.batch_key
                        session.commit()
                        if batch.status != BatchStatus.COMPLETED:
                            continue
                    if pending and batch.status == BatchStatus.PAUSED:
                        batch.status = BatchStatus.RUNNING
                    batch_key = batch.batch_key
                else:
                    pending, batch_key = 0, None
                self._heartbeat(session, job)
                session.commit()

            if batch_key is not None and pending:
                result, payload = self._run_cli([
                    "batch", "run", batch_key,
                    "--max-items", str(parameters["chunk_size"]),
                    "--time-budget-seconds", str(parameters["time_budget_seconds"]),
                    "--operation-job-id", str(job_id),
                ], int(parameters["time_budget_seconds"]) + 120)
                if result == 3 or payload.get("run_status") == "auth_required":
                    self._finish(job_id, "auth_required", "auth_required")
                    return
                if result != 0:
                    consecutive_runner_failures += 1
                    self._record_runner_retry(job_id, result, payload, consecutive_runner_failures)
                    if consecutive_runner_failures <= 3:
                        time.sleep(min(2 ** (consecutive_runner_failures - 1), 4))
                        continue
                    self._finish(job_id, "failed", str(payload.get("run_status") or payload.get("reason") or f"exit_{result}"))
                    return
                consecutive_runner_failures = 0
                self._record_campaign_progress(job_id, "chunk_finished", payload)
                if payload.get("run_status") in {"completed", "completed_with_issues"}:
                    error = self._validate_campaign_batch(job_id, batch_key)
                    if error:
                        self._finish(job_id, "failed", error)
                        return
                continue

            if batch_key is not None:
                error = self._validate_campaign_batch(job_id, batch_key)
                if error:
                    self._finish(job_id, "failed", error)
                    return

            result, payload = self._run_cli([
                "backfill", "next", "--from", parameters["from_date"], "--to", parameters["to_date"],
            ], 1920)
            if result == 3:
                self._finish(job_id, "auth_required", "auth_required")
                return
            if result != 0:
                self._finish(job_id, "failed", str(payload.get("reason") or f"exit_{result}"))
                return
            if payload.get("status") == "complete":
                self._finish(job_id, "completed", None)
                return
            self._record_campaign_progress(job_id, "window_discovered", payload)
            new_batch = payload.get("batch") or {}
            if new_batch.get("status") == BatchStatus.COMPLETED:
                error = self._validate_campaign_batch(job_id, str(new_batch["batch_key"]))
                if error:
                    self._finish(job_id, "failed", error)
                    return

    def _validate_campaign_batch(self, job_id: int, batch_key: str) -> str | None:
        result, payload = self._run_cli(["batch", "validate", batch_key], 120)
        if result != 0 or not payload.get("reconciled") or not payload.get("source_match"):
            return "batch_reconciliation_failed"
        if audit_database(self.settings):
            return "archive_audit_failed"
        with Session(self.engine) as session:
            current_items = session.scalar(select(func.count()).select_from(OAItem)) or 0
        if not capacity_report(
            self.settings.database_path, self.settings.data_root, current_items + 500,
        ).allowed:
            return "capacity_gate_failed"
        self._record_campaign_progress(job_id, "batch_validated", payload)
        return None

    def _run_cli(self, arguments: list[str], timeout: int) -> tuple[int, dict]:
        return run_cli(arguments, self.config_path, timeout)

    def _record_runner_retry(self, job_id: int, result: int, payload: dict, attempt: int) -> None:
        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None:
                return
            job.last_error_code = f"runner_retry_{attempt}_exit_{result}"
            self._heartbeat(session, job)
            self._event(session, job, "runner_retry", "running", {
                "attempt": attempt,
                "exit_code": result,
                "reason": payload.get("reason") or payload.get("run_status") or "unknown",
                "stderr_sha256": payload.get("stderr_sha256"),
            })
            session.commit()

    def _record_campaign_progress(self, job_id: int, event_type: str, details: dict) -> None:
        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None:
                return
            resolved = session.scalar(select(func.count()).select_from(BatchItem).join(CollectionBatch).where(
                CollectionBatch.notes.like("backfill:v1%"),
                BatchItem.archive_status.in_(("archived", "confirmed_skip", "review_required")),
            )) or 0
            job.progress_current = resolved
            job.last_error_code = None
            self._heartbeat(session, job)
            self._event(session, job, event_type, "running", details)
            session.commit()

    @staticmethod
    def _heartbeat(session: Session, job: OperationJob) -> None:
        now = datetime.now(timezone.utc)
        job.heartbeat_at = now
        job.lease_expires_at = now + LEASE_TTL

    @staticmethod
    def _record_collection_issues(session: Session, batch_id: int) -> None:
        failed_items = session.scalars(select(BatchItem).where(
            BatchItem.batch_id == batch_id,
            BatchItem.archive_status.in_(("collect_failed", "download_failed")),
        )).all()
        for item in failed_items:
            exists = session.scalar(select(ReviewEntry.id).where(
                ReviewEntry.kind == "collection_issue",
                ReviewEntry.details_json.contains(f'"batch_item_id": {item.id}'),
                ReviewEntry.details_json.contains(f'"retry_count": {item.retry_count}'),
                ReviewEntry.status == "pending",
            ).limit(1))
            if exists is None:
                session.add(ReviewEntry(
                    kind="collection_issue", item_id=item.oa_item_id,
                    details_json=json.dumps({
                        "batch_id": batch_id, "batch_item_id": item.id,
                        "ordinal": item.ordinal, "title": item.title,
                        "retry_count": item.retry_count,
                        "archive_status": item.archive_status,
                        "error": item.last_error,
                    }, ensure_ascii=False),
                ))

    @staticmethod
    def _resolve_recovered_collection_issues(session: Session, batch_id: int) -> None:
        reviews = session.scalars(select(ReviewEntry).where(
            ReviewEntry.kind == "collection_issue", ReviewEntry.status == "pending",
        )).all()
        for review in reviews:
            try:
                details = json.loads(review.details_json)
            except (TypeError, json.JSONDecodeError):
                continue
            if details.get("batch_id") != batch_id:
                continue
            item = session.get(BatchItem, details.get("batch_item_id"))
            if item is not None and item.archive_status in {"archived", "confirmed_skip"}:
                review.status = "resolved"

    def _finish(self, job_id: int, status: str, error: str | None) -> None:
        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None:
                return
            job.status = status
            job.last_error_code = error
            job.finished_at = datetime.now(timezone.utc)
            job.lease_owner = None
            job.lease_expires_at = None
            self._event(session, job, "finished", status, {"error": error})
            session.commit()

    def _set_failed(self, session: Session, job: OperationJob, error: str) -> None:
        job.status = "failed"
        job.last_error_code = error
        job.finished_at = datetime.now(timezone.utc)
        job.lease_owner = None
        job.lease_expires_at = None
        self._event(session, job, "finished", "failed", {"error": error})

    @staticmethod
    def _event(session: Session, job: OperationJob, event_type: str, status: str, details: dict | None = None) -> None:
        sequence = (session.scalar(select(func.max(OperationEvent.sequence)).where(OperationEvent.job_id == job.id)) or 0) + 1
        job.events.append(OperationEvent(
            sequence=sequence, event_type=event_type, status=status,
            details_json=json.dumps(details or {}, ensure_ascii=False),
        ))
