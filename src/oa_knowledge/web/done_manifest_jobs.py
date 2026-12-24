"""Execute durable Done manifest discovery and retry jobs."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from oa_knowledge.constants import LEASE_TTL
from oa_knowledge.db.models import OAManifestItem, OperationJob


def _pump_stream(stream, buffer: list[str]) -> None:
    try:
        for line in stream:
            buffer.append(line)
    finally:
        stream.close()


@dataclass(frozen=True)
class ManifestRetrySnapshot:
    """Durable facts for one immutable manifest-retry target list."""

    total: int
    success: int
    failed: int
    pending_keys: tuple[str, ...]

    @property
    def progress_current(self) -> int:
        return self.success + self.failed

    @property
    def complete(self) -> bool:
        return not self.pending_keys and self.failed == 0 and self.progress_current == self.total


def _run_piped(command: list[str], cwd: Path, poll_callback, poll_interval: float = 5.0):
    """Run a subprocess with PIPEd stdout/stderr.

    The pipes are drained on background threads so a chatty child cannot fill the
    OS pipe buffer (~64KB) and deadlock the parent while it polls. Returns
    ``(returncode, stdout, stderr)``.
    """
    process = subprocess.Popen(
        command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    stdout_buf: list[str] = []
    stderr_buf: list[str] = []
    out_thread = threading.Thread(target=_pump_stream, args=(process.stdout, stdout_buf), daemon=True)
    err_thread = threading.Thread(target=_pump_stream, args=(process.stderr, stderr_buf), daemon=True)
    out_thread.start()
    err_thread.start()
    while process.poll() is None:
        if poll_callback() is False:
            # Download completion APIs can wait indefinitely. The parent owns
            # the durable checkpoint and can stop only its own child tree.
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            else:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
            break
        time.sleep(poll_interval)
    process.wait()
    out_thread.join()
    err_thread.join()
    return process.returncode, "".join(stdout_buf), "".join(stderr_buf)


class DoneManifestHandlers:
    @staticmethod
    def _retry_progress(total_targets: int, resumed: int, completed_after_resume: int) -> int:
        return min(total_targets, resumed + completed_after_resume)


    def _manifest_retry_snapshot(self, job_id: int) -> ManifestRetrySnapshot:
        """Return retry progress from target facts, never from a list offset."""
        terminal = {"downloaded", "no_attachment", "skipped"}
        failed_statuses = {"download_failed", "auth_required", "depth_limit_reached", "partial"}
        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None:
                raise LookupError(f"manifest retry job {job_id} is missing")
            parameters = json.loads(job.parameters_json or "{}")
            keys = tuple(parameters.get("oa_item_keys") or ())
            source_status = parameters.get("source_status")
            started_at = job.started_at
            rows = {
                row.oa_item_key: row
                for row in session.scalars(select(OAManifestItem).where(
                    OAManifestItem.oa_item_key.in_(keys),
                ))
            }

        success = 0
        failed = 0
        pending: list[str] = []
        for key in keys:
            row = rows.get(key)
            if row is None:
                failed += 1
                continue
            attempted = bool(started_at and row.last_retry_at and row.last_retry_at >= started_at)
            if row.processing_status in terminal:
                if (
                    row.processing_status == "no_attachment"
                    and source_status == "no_attachment"
                    and not attempted
                ):
                    pending.append(key)
                    continue
                success += 1
                continue
            if attempted and row.processing_status in failed_statuses:
                failed += 1
            else:
                pending.append(key)
        return ManifestRetrySnapshot(len(keys), success, failed, tuple(pending))


    def _execute_full_manifest(self, job_id: int) -> None:
        """Run the page pipeline while publishing durable DB progress to Web."""
        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None or job.status not in {"queued", "running"}:
                return
            job.status = "running"
            job.started_at = job.started_at or datetime.now(timezone.utc)
            job.heartbeat_at = datetime.now(timezone.utc)
            job.lease_expires_at = job.heartbeat_at + LEASE_TTL
            job.progress_current = session.scalar(select(func.count()).select_from(OAManifestItem)) or 0
            job.progress_total = 0
            self._event(session, job, "manifest_started", "running", {})
            session.commit()
        command = [sys.executable, "-m", "oa_knowledge.cli", "manifest", "run"]
        if self.config_path is not None:
            command.extend(("--config", str(self.config_path)))

        def heartbeat() -> None:
            with Session(self.engine) as session:
                job = session.get(OperationJob, job_id)
                if job is None:
                    return
                job.progress_current = session.scalar(select(func.count()).select_from(OAManifestItem)) or 0
                job.progress_total = 0
                job.heartbeat_at = datetime.now(timezone.utc)
                job.lease_expires_at = job.heartbeat_at + LEASE_TTL
                session.commit()

        returncode, stdout, _stderr = _run_piped(command, Path.cwd(), heartbeat, poll_interval=5.0)
        payload = {}
        for line in reversed(stdout.splitlines()):
            try:
                payload = json.loads(line); break
            except json.JSONDecodeError:
                continue
        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None: return
            job.progress_current = session.scalar(select(func.count()).select_from(OAManifestItem)) or 0
            job.progress_total = payload.get("oa_total_count")
            job.last_error_code = None if returncode == 0 else (payload.get("manifest_status") or f"exit_{returncode}")
            job.status = "completed" if returncode == 0 else "failed"
            job.finished_at = datetime.now(timezone.utc); job.lease_owner = None; job.lease_expires_at = None
            self._event(session, job, "manifest_finished", job.status, {
                "manifest_status": payload.get("manifest_status"), "progress_current": job.progress_current,
            })
            session.commit()


    def _execute_full_manifest_retry(self, job_id: int) -> None:
        with Session(self.engine) as session:
            initial_job = session.get(OperationJob, job_id)
            initial_params = json.loads(initial_job.parameters_json or "{}") if initial_job else {}
        if initial_params.get("source_status") == "audit_all":
            refresh_command = [sys.executable, "-m", "oa_knowledge.cli", "manifest", "refresh-head"]
            if self.config_path is not None:
                refresh_command.extend(("--config", str(self.config_path)))
            refreshed = subprocess.run(refresh_command, cwd=Path.cwd(), capture_output=True, text=True)
            if refreshed.returncode != 0:
                with Session(self.engine) as session:
                    job = session.get(OperationJob, job_id)
                    if job is not None:
                        self._set_failed(session, job, f"manifest_head_refresh_exit_{refreshed.returncode}")
                        session.commit()
                return
            with Session(self.engine) as session:
                job = session.get(OperationJob, job_id)
                if job is None:
                    return
                refreshed_keys = list(session.scalars(select(OAManifestItem.oa_item_key).order_by(OAManifestItem.id)))
                params = json.loads(job.parameters_json or "{}")
                params["oa_item_keys"] = refreshed_keys
                job.parameters_json = json.dumps(params, ensure_ascii=False)
                job.progress_current = 0
                job.progress_total = len(refreshed_keys)
                session.commit()
        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None or job.status not in {"queued", "running"}:
                return
            params = json.loads(job.parameters_json or "{}")
            keys = list(params.get("oa_item_keys") or [])
            total_targets = len(keys)
            source_status = params.get("source_status", "download_failed")
            job.status = "running"
            # The first start is an immutable attempt boundary. A numeric
            # progress value cannot safely identify a position in the key list.
            job.started_at = job.started_at or datetime.now(timezone.utc)
            job.progress_current = 0
            job.progress_total = total_targets
            job.heartbeat_at = datetime.now(timezone.utc)
            job.lease_expires_at = job.heartbeat_at + LEASE_TTL
            self._event(session, job, "manifest_retry_started", "running", {"target_count": len(keys)})
            session.commit()
        if not keys:
            self._finish(job_id, "completed")
            return
        last_error: str | None = None
        stderr = ""
        browser_restarts = 0
        while True:
            snapshot = self._manifest_retry_snapshot(job_id)
            with Session(self.engine) as session:
                job = session.get(OperationJob, job_id)
                if job is None:
                    return
                job.progress_current = snapshot.progress_current
                job.progress_total = snapshot.total
                job.heartbeat_at = datetime.now(timezone.utc)
                job.lease_expires_at = job.heartbeat_at + LEASE_TTL
                session.commit()
            if not snapshot.pending_keys:
                break
            chunk = snapshot.pending_keys[:100]
            command = [sys.executable, "-m", "oa_knowledge.cli", "manifest", "download", "--max-items", str(len(chunk))]
            # Target selection is always explicit.  In particular, audit_all
            # must audit the immutable retry target list, not every manifest row.
            command.extend(("--item-ids", ",".join(chunk)))
            if source_status == "download_failed":
                command.append("--failed-only")
            elif source_status == "no_attachment":
                command.append("--recheck-no-attachment")
            elif source_status == "audit_all":
                command.append("--audit-all")
            if self.config_path is not None:
                command.extend(("--config", str(self.config_path)))

            def heartbeat() -> None:
                snapshot = self._manifest_retry_snapshot(job_id)
                with Session(self.engine) as session:
                    job = session.get(OperationJob, job_id)
                    if job is None:
                        return
                    job.progress_current = snapshot.progress_current
                    job.progress_total = snapshot.total
                    job.heartbeat_at = datetime.now(timezone.utc)
                    job.lease_expires_at = job.heartbeat_at + LEASE_TTL
                    active = session.scalar(select(OAManifestItem).where(
                        OAManifestItem.oa_item_key.in_(chunk),
                        OAManifestItem.processing_status == "processing",
                    ).order_by(OAManifestItem.last_retry_at.desc(), OAManifestItem.id.desc()).limit(1))
                    if active:
                        self._event(session, job, "manifest_retry_item_started", "running", {"oa_item_key": active.oa_item_key, "manifest_id": active.id, "item_id": active.workitem_id_text or active.oa_item_key, "title": active.title, "stage": "正在进入 OA 详情页并识别附件"})
                    session.commit()

            returncode, _stdout, stderr = _run_piped(command, Path.cwd(), heartbeat, poll_interval=2.0)
            if returncode == 5 and browser_restarts < 3:
                # The CLI restored the interrupted target to its pre-attempt
                # state. A new child process gives the next try a fresh browser.
                browser_restarts += 1
                continue
            if returncode != 0:
                last_error = f"retry_exit_{returncode}"
                break
            updated_snapshot = self._manifest_retry_snapshot(job_id)
            if updated_snapshot.pending_keys == snapshot.pending_keys:
                last_error = "retry_made_no_durable_progress"
                break

        final_snapshot = self._manifest_retry_snapshot(job_id)
        with Session(self.engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None:
                return
            job.progress_current = final_snapshot.progress_current
            job.progress_total = final_snapshot.total
            job.status = "completed" if final_snapshot.complete and last_error is None else "failed"
            job.last_error_code = last_error or (None if final_snapshot.failed == 0 else "manifest_retry_item_failures")
            job.finished_at = datetime.now(timezone.utc)
            job.lease_owner = None
            job.lease_expires_at = None
            self._event(session, job, "manifest_retry_finished", job.status, {
                "processed": final_snapshot.progress_current,
                "failed": final_snapshot.failed,
                "remaining": len(final_snapshot.pending_keys),
                "stderr_tail": (stderr or "")[-2000:] if last_error is not None else "",
            })
            session.commit()
