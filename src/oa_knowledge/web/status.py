from __future__ import annotations

from contextlib import nullcontext

import json
import hashlib
import re
import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from oa_knowledge.batches import BatchPlan, plan_batch
from oa_knowledge.config import Settings
from oa_knowledge.constants import BatchStatus
from oa_knowledge.db.engine import create_db_engine, managed_session
from oa_knowledge.web.cli_runner import run_cli
from oa_knowledge.db.models import (
    ArchivedFile,
    BatchItem,
    CollectionBatch,
    ExclusionPolicy,
    ExclusionPolicyRevision,
    OAItem,
    OAManifestItem,
    OperationEvent,
    OperationJob,
    ReviewEntry,
    Run,
)
from oa_knowledge.full_manifest import classify_manifest_rows, effective_exclusion_keywords


from oa_knowledge.web.manifest_status import (
    _iso_utc as _iso_utc,
    full_manifest_status as full_manifest_status,
    start_full_manifest_job as start_full_manifest_job,
    start_done_incremental_job as start_done_incremental_job,
    full_manifest_report_path as full_manifest_report_path,
    _split_csv as _split_csv,
    _display_manifest_status as _display_manifest_status,
    _manifest_filter_query as _manifest_filter_query,
    _attachment_counts as _attachment_counts,
    list_manifest_items as list_manifest_items,
    _manifest_items_payload as _manifest_items_payload,
    _matches_attachment_filter as _matches_attachment_filter,
    _manifest_sort_value as _manifest_sort_value,
    manifest_item_detail as manifest_item_detail,
    _manifest_status_message as _manifest_status_message,
    retry_manifest_failed_items as retry_manifest_failed_items,
    recheck_manifest_no_attachment as recheck_manifest_no_attachment,
    audit_all_manifest_items as audit_all_manifest_items,
    mark_manifest_manual_review as mark_manifest_manual_review,
    open_archived_file as open_archived_file,
)


def _read_dashboard_facts(session: Session) -> dict[str, Any]:
    counts = {
        "items": _count(session, OAItem),
        "files": _count(session, ArchivedFile),
        "batches": _count(session, CollectionBatch),
        "runs": _count(session, Run),
        "pending_reviews": session.scalar(
            select(func.count()).select_from(ReviewEntry).where(ReviewEntry.status == "pending")
        ) or 0,
    }
    archive_counts = dict(
        session.execute(
            select(BatchItem.archive_status, func.count())
            .group_by(BatchItem.archive_status)
        ).all()
    )
    latest_batch = session.scalar(
        select(CollectionBatch).order_by(CollectionBatch.created_at.desc(), CollectionBatch.id.desc()).limit(1)
    )
    return {"counts": counts, "archive_counts": archive_counts, "latest_batch": latest_batch}


_OA_JOB_ACTIVITY = {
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
}

def oa_activity_card(base: dict, schedule: dict) -> dict[str, Any]:
    """隐私安全的 OA 后台活动卡，不含标题或凭据（spec §5 / §8）。"""
    runtime = base.get("worker_runtime") or {}
    daily = schedule.get("daily_done") or {}
    if daily.get("status") == "auth_required":
        return {'status':'disconnected','label':'每日已办更新等待 OA 登录',
                'detail':'请在本机完成 OA 登录，系统会沿用断点继续同步、下载并转换分类。',
                'heartbeat_at':daily.get('heartbeat_at'),'progress_current':None,'progress_total':None}
    if runtime.get("status") == "logging_in":
        return {
            "status": "logging_in", "label": "正在登录 OA",
            "detail": runtime.get("activity") or "正在验证 OA 登录",
            "heartbeat_at": runtime.get("heartbeat_at"), "progress_current": None,
            "progress_total": None,
        }
    if runtime.get("status") == "idle":
        return {
            "status": "disconnected", "label": "OA 已退出",
            "detail": runtime.get("activity") or "当前未登录 OA，等待下次定时任务",
            "heartbeat_at": runtime.get("heartbeat_at"), "progress_current": None,
            "progress_total": None,
        }
    worker = base.get("worker") or {}
    activity = runtime.get("activity") or _OA_JOB_ACTIVITY.get(worker.get("type"))
    if activity:
        return {
            "status": "working", "label": "正在处理 OA 工作",
            "detail": activity, "heartbeat_at": runtime.get("heartbeat_at") or worker.get("heartbeat_at"),
            "progress_current": worker.get("progress_current"), "progress_total": worker.get("progress_total"),
        }
    login = schedule.get("oa_login") or schedule.get("summary", {}).get("oa_login") or {}
    if login.get("status") == "authenticated":
        return {
            "status": "authenticated", "label": "OA 登录已验证",
            "detail": "当前没有 OA 任务，等待下次定时检查", "heartbeat_at": login.get("checked_at"),
            "progress_current": None, "progress_total": None,
        }
    return {
        "status": "unknown", "label": "OA 登录状态尚未确认",
        "detail": "Worker 正在等待任务或下一次定时检查", "heartbeat_at": runtime.get("heartbeat_at"),
        "progress_current": None, "progress_total": None,
    }


def worker_activity(settings: Settings, session: Session) -> dict[str, Any]:
    active_job = session.scalar(
        select(OperationJob)
        .where(OperationJob.status.in_(("queued", "running", "paused", "auth_required")))
        .order_by(OperationJob.created_at.desc(), OperationJob.id.desc())
        .limit(1)
    )
    runtime = _worker_runtime(settings)
    return {"worker": _job_payload(active_job) or runtime, "worker_runtime": runtime}


def dashboard_status(settings: Settings, *, engine=None, session: Session | None = None) -> dict[str, Any]:
    with (nullcontext(session) if session is not None else managed_session(settings, engine)) as db:
        facts = _read_dashboard_facts(db)
        activity = worker_activity(settings, db)
        schema = _schema_version(settings, session=db)
    counts = facts["counts"]
    archive_counts = facts["archive_counts"]
    latest_batch = facts["latest_batch"]
    usage = shutil.disk_usage(settings.data_root)
    return {
        "service": "oa-knowledge-web",
        "stage": "2B-3",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "schema": schema,
        "oa_auth": {"status": "unknown", "checked_at": None, "read_only": True},
        "counts": {**counts, "archive_statuses": archive_counts},
        "batch": _batch_payload(latest_batch),
        **activity,
        "storage": {
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
            "used_percent": round(usage.used / usage.total * 100, 1) if usage.total else 0,
        },
    }


def _worker_runtime(settings: Settings) -> dict[str, Any] | None:
    path = settings.runtime_root / "operation-worker.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        heartbeat = datetime.fromisoformat(payload["heartbeat_at"])
        if not 0 <= (datetime.now(timezone.utc) - heartbeat).total_seconds() <= 15:
            return None
        return {
            "key": payload["owner"], "type": "daemon", "status": payload["status"],
            "progress_current": 0, "progress_total": None,
            "heartbeat_at": payload["heartbeat_at"],
            "activity": payload.get("activity"),
        }
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None


def archive_date_status(settings: Settings, *, session: Session | None = None) -> dict[str, Any]:
    """Counts of Done archives by initiation-date correctness plus any active job."""
    from oa_knowledge.archive_reconciliation import reconciliation_counts

    with (nullcontext(session) if session is not None else managed_session(settings)) as session:
        counts = reconciliation_counts(session)
        active = session.scalar(select(OperationJob).where(
            OperationJob.job_type == "archive_date_reconcile",
            OperationJob.status.in_(("queued", "running", "paused")),
        ).order_by(OperationJob.id.desc()).limit(1))
        return {**counts, "job": job_progress(settings, active.id, session=session) if active else None}


def start_archive_date_job(settings: Settings) -> dict[str, Any]:
    """Queue a durable, read-only reconciliation of Done archives by initiation date."""
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            active = session.scalar(select(OperationJob).where(
                OperationJob.job_type == "archive_date_reconcile",
                OperationJob.status.in_(("queued", "running")),
            ).limit(1))
            if active is not None:
                raise ValueError(f"an archive-date reconciliation is already active: {active.job_key}")
            total = session.scalar(select(func.count()).select_from(OAItem).where(
                OAItem.source_channel == "done", OAItem.archive_relpath.is_not(None))) or 0
            job = OperationJob(
                job_key=f"archive-date-{uuid4().hex[:10]}",
                job_type="archive_date_reconcile",
                status="queued",
                idempotency_key=f"archive-date-{uuid4().hex}",
                parameters_json=json.dumps({}),
                progress_total=total,
            )
            job.events.append(OperationEvent(
                sequence=1, event_type="created", status="queued",
                details_json=json.dumps({"job_type": "archive_date_reconcile"}),
            ))
            session.add(job)
            session.commit()
            return {"job_id": job.id, "job_key": job.job_key, "status": job.status}
    finally:
        engine.dispose()


def set_archive_date_job_paused(settings: Settings, paused: bool) -> dict[str, Any]:
    """Pause or resume the active archive-date reconciliation job."""
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            job = session.scalar(select(OperationJob).where(
                OperationJob.job_type == "archive_date_reconcile",
                OperationJob.status.in_(("queued", "running", "paused")),
            ).order_by(OperationJob.id.desc()).limit(1))
            if job is None:
                raise LookupError("no active archive-date reconciliation job")
            job.status = "paused" if paused else "queued"
            session.commit()
            return {"job_id": job.id, "job_key": job.job_key, "status": job.status}
    finally:
        engine.dispose()


def start_backfill_campaign(
    settings: Settings,
    from_date: str = "2019-01-01",
    to_date: str = "2026-01-01",
    chunk_size: int = 20,
    time_budget_seconds: int = 1800,
) -> dict[str, Any]:
    """Queue the durable Stage 2A-7 campaign on the single OA worker."""
    from datetime import date

    start = date.fromisoformat(from_date)
    end = date.fromisoformat(to_date)
    if start >= end:
        raise ValueError("from_date must be earlier than to_date")
    if not 1 <= chunk_size <= 20:
        raise ValueError("chunk_size must be between 1 and 20")
    if not 60 <= time_budget_seconds <= 1800:
        raise ValueError("time_budget_seconds must be between 60 and 1800")

    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            active = session.scalar(select(OperationJob).where(
                OperationJob.job_type == "backfill_campaign",
                OperationJob.status.in_(("queued", "running", "paused", "auth_required")),
            ).order_by(OperationJob.id.desc()).limit(1))
            if active is not None:
                resumed = active.status in {"paused", "auth_required"}
                if resumed:
                    active.status = "queued"
                    active.last_error_code = None
                    active.finished_at = None
                    active.lease_owner = None
                    active.lease_expires_at = None
                    sequence = (session.scalar(select(func.max(OperationEvent.sequence)).where(
                        OperationEvent.job_id == active.id,
                    )) or 0) + 1
                    active.events.append(OperationEvent(
                        sequence=sequence, event_type="resumed", status="queued",
                        details_json=json.dumps({"source": "backfill_start"}),
                    ))
                    session.commit()
                return {
                    "job_id": active.id, "job_key": active.job_key,
                    "status": active.status, "created": False, "resumed": resumed,
                }
            campaign_key = f"backfill-{from_date}-{to_date}"
            job = OperationJob(
                job_key=f"{campaign_key}-{uuid4().hex[:10]}",
                job_type="backfill_campaign", status="queued",
                idempotency_key=f"{campaign_key}-{uuid4().hex}",
                parameters_json=json.dumps({
                    "from_date": from_date, "to_date": to_date,
                    "chunk_size": chunk_size, "time_budget_seconds": time_budget_seconds,
                }),
            )
            job.events.append(OperationEvent(
                sequence=1, event_type="created", status="queued",
                details_json=json.dumps({"from_date": from_date, "to_date": to_date, "chunk_size": chunk_size}),
            ))
            session.add(job)
            session.commit()
            return {"job_id": job.id, "job_key": job.job_key, "status": job.status, "created": True, "resumed": False}
    finally:
        engine.dispose()


def execute_archive_job(settings: Settings, job_id: int, config_path: Path | None) -> None:
    """Execute one validated archive job through the existing bounded CLI runner."""
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None or job.status != "queued":
                return
            parameters = json.loads(job.parameters_json)
            job.status = "running"
            job.started_at = datetime.now(timezone.utc)
            job.heartbeat_at = job.started_at
            next_sequence = (session.scalar(select(func.max(OperationEvent.sequence)).where(OperationEvent.job_id == job.id)) or 0) + 1
            job.events.append(OperationEvent(sequence=next_sequence, event_type="started", status="running"))
            session.commit()
        returncode, payload = run_cli(
            [
                "batch", "run", parameters["batch_key"],
                "--max-items", str(parameters["max_items"]),
                "--time-budget-seconds", str(parameters["time_budget_seconds"]),
                "--operation-job-id", str(job_id),
            ],
            config_path,
            parameters["time_budget_seconds"] + 120,
        )
        with Session(engine) as session:
            job = session.get(OperationJob, job_id)
            if job is None:
                return
            job.progress_current = int(payload.get("processed", 0))
            run_status = str(payload.get("run_status", ""))
            if run_status == "auth_required":
                job.status = "auth_required"
            elif run_status == "item_failed":
                job.status = "failed"
            elif run_status in {"paused", "budget_exhausted"}:
                job.status = "paused"
            else:
                job.status = "completed" if returncode == 0 else "failed"
            job.last_error_code = (
                "item_failed" if run_status == "item_failed"
                else None if returncode == 0
                else (run_status or f"exit_{returncode}")
            )
            job.finished_at = datetime.now(timezone.utc)
            job.heartbeat_at = job.finished_at
            job.lease_owner = None
            job.lease_expires_at = None
            next_sequence = (session.scalar(select(func.max(OperationEvent.sequence)).where(OperationEvent.job_id == job.id)) or 0) + 1
            job.events.append(OperationEvent(
                sequence=next_sequence, event_type="finished", status=job.status,
                details_json=json.dumps({"processed": job.progress_current, "run_status": run_status}),
            ))
            session.commit()
    except (subprocess.TimeoutExpired, OSError) as exc:
        with Session(engine) as session:
            job = session.get(OperationJob, job_id)
            if job is not None:
                job.status = "failed"
                job.last_error_code = type(exc).__name__
                job.finished_at = datetime.now(timezone.utc)
                job.lease_owner = None
                job.lease_expires_at = None
                session.commit()
    finally:
        engine.dispose()


def pause_archive_batch(settings: Settings, batch_id: int) -> dict[str, Any]:
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            batch = session.get(CollectionBatch, batch_id)
            if batch is None:
                raise LookupError("batch not found")
            if batch.status == BatchStatus.RUNNING:
                batch.status = BatchStatus.PAUSED
            elif batch.status != BatchStatus.PAUSED:
                raise ValueError(f"batch cannot pause from status: {batch.status}")
            session.commit()
            return {"batch_id": batch.id, "status": batch.status}
    finally:
        engine.dispose()


def resume_archive_batch(settings: Settings, batch_id: int) -> dict[str, Any]:
    """Resume a paused batch — moves it to running state."""
    from oa_knowledge.state import validate_transition
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            batch = session.get(CollectionBatch, batch_id)
            if batch is None:
                raise LookupError("batch not found")
            validate_transition(BatchStatus(batch.status), BatchStatus.RUNNING, {
                BatchStatus.PAUSED: {BatchStatus.RUNNING},
            })
            batch.status = BatchStatus.RUNNING
            session.commit()
            return {"batch_id": batch.id, "status": batch.status}
    finally:
        engine.dispose()


def freeze_archive_batch(settings: Settings, batch_id: int) -> dict[str, Any]:
    """Freeze a planned batch — locks the item list for discovery."""
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            batch = session.get(CollectionBatch, batch_id)
            if batch is None:
                raise LookupError("batch not found")
            if batch.status != BatchStatus.PLANNED:
                raise ValueError(f"only planned batches can be frozen, current: {batch.status}")
            if batch.frozen_at is None:
                batch.frozen_at = datetime.now(timezone.utc)
            session.commit()
            return {"batch_id": batch.id, "status": batch.status, "frozen": True}
    finally:
        engine.dispose()


def cancel_archive_batch(settings: Settings, batch_id: int) -> dict[str, Any]:
    """Cancel a planned batch that hasn't been frozen yet."""
    from oa_knowledge.state import validate_transition
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            batch = session.get(CollectionBatch, batch_id)
            if batch is None:
                raise LookupError("batch not found")
            if batch.frozen_at is not None:
                raise ValueError("frozen batch cannot be cancelled; preserve it for audit")
            validate_transition(BatchStatus(batch.status), BatchStatus.CANCELLED, {
                BatchStatus.PLANNED: {BatchStatus.CANCELLED},
            })
            batch.status = BatchStatus.CANCELLED
            batch.finished_at = datetime.now(timezone.utc)
            session.commit()
            return {"batch_id": batch.id, "status": batch.status}
    finally:
        engine.dispose()


def retry_batch_items(settings: Settings, batch_id: int) -> dict[str, Any]:
    """Retry all failed items in a batch — resets collect/download failures."""
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            batch = session.get(CollectionBatch, batch_id)
            if batch is None:
                raise LookupError("batch not found")
            failed = session.scalars(select(BatchItem).where(
                BatchItem.batch_id == batch.id,
                BatchItem.archive_status.in_({"collect_failed", "download_failed", "review_required"}),
            )).all()
            retried = 0
            for item in failed:
                item.archive_status = "pending"
                item.last_error = None
                retried += 1
            session.commit()
            return {"batch_id": batch.id, "retried": retried, "total_failed": len(failed)}
    finally:
        engine.dispose()


def batch_items_preview(settings: Settings, batch_id: int) -> dict[str, Any]:
    """Preview all items in a batch with their current status and policy classification."""
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            batch = session.get(CollectionBatch, batch_id)
            if batch is None:
                raise LookupError("batch not found")

            items = session.scalars(
                select(BatchItem)
                .where(BatchItem.batch_id == batch.id)
                .order_by(BatchItem.ordinal)
            ).all()

            # Get active policies for classification
            policies = session.scalars(
                select(ExclusionPolicy).where(ExclusionPolicy.enabled == True)
            ).all()

            # Classify items by policy
            metadata_only = []
            full_archive = []
            review_required = []
            skip_confirmed = []

            for item in items:
                if item.archive_status == "confirmed_skip":
                    skip_confirmed.append({
                        "ordinal": item.ordinal,
                        "title": item.title,
                        "skip_reason": item.skip_reason,
                        "policy_version": item.policy_version,
                    })
                    continue

                matched_policy = None
                for policy in policies:
                    if _policy_matches(
                        policy.pattern, policy.scope, item.title, item.sender, item.category
                    ):
                        matched_policy = policy
                        break

                if matched_policy:
                    if matched_policy.action == "metadata_only":
                        metadata_only.append({
                            "ordinal": item.ordinal,
                            "title": item.title,
                            "policy": matched_policy.name,
                        })
                    else:
                        full_archive.append({
                            "ordinal": item.ordinal,
                            "title": item.title,
                        })
                else:
                    full_archive.append({
                        "ordinal": item.ordinal,
                        "title": item.title,
                    })

            # Count files per item for budget estimate
            file_counts: dict[int, int] = {}
            if items:
                for row in session.execute(
                    select(ArchivedFile.oa_item_id, func.count())
                    .where(ArchivedFile.oa_item_id.in_([
                        i.oa_item_id for i in items if i.oa_item_id is not None
                    ]))
                    .group_by(ArchivedFile.oa_item_id)
                ).all():
                    file_counts[row[0]] = row[1]

            # Archive status breakdown
            status_breakdown = dict(
                session.execute(
                    select(BatchItem.archive_status, func.count())
                    .where(BatchItem.batch_id == batch.id)
                    .group_by(BatchItem.archive_status)
                ).all()
            )
    finally:
        engine.dispose()

    return {
        "batch_id": batch.id,
        "batch_key": batch.batch_key,
        "status": batch.status,
        "total_items": len(items),
        "policy_classification": {
            "metadata_only": len(metadata_only),
            "page_only": 0,
            "full_archive": len(full_archive),
            "skip_confirmed": len(skip_confirmed),
            "review_required": len(review_required),
        },
        "archive_status_breakdown": status_breakdown,
        "items": [
            {
                "ordinal": item.ordinal,
                "title": item.title,
                "workitem_id": item.workitem_id_text,
                "sender": item.sender,
                "archive_status": item.archive_status,
                "discovery_status": item.discovery_status,
                "policy_version": item.policy_version,
                "file_count": file_counts.get(item.oa_item_id, 0) if item.oa_item_id else 0,
                "skip_reason": item.skip_reason,
            }
            for item in items
        ],
    }


def job_progress(settings: Settings, job_id: int, *, session: Session | None = None) -> dict[str, Any] | None:
    """Get current progress for a specific operation job."""
    with (nullcontext(session) if session is not None else managed_session(settings)) as session:
        job = session.get(OperationJob, job_id)
        if job is None:
            return None
        events = session.scalars(
            select(OperationEvent)
            .where(OperationEvent.job_id == job.id)
            .order_by(OperationEvent.sequence)
        ).all()
        payload = {
            "id": job.id,
            "job_key": job.job_key,
            "job_type": job.job_type,
            "status": job.status,
            "progress_current": job.progress_current,
            "progress_total": job.progress_total,
            "lease_owner": job.lease_owner,
            "heartbeat_at": job.heartbeat_at.isoformat() if job.heartbeat_at else None,
            "last_error_code": job.last_error_code,
            "events": [
                {
                    "sequence": e.sequence,
                    "event_type": e.event_type,
                    "status": e.status,
                    "details": json.loads(e.details_json) if e.details_json else {},
                    "created_at": e.created_at.isoformat() if e.created_at else None,
                }
                for e in events
            ],
        }
        if job.job_type == "backfill_campaign":
            payload["backfill"] = _backfill_progress_payload(session)
        return payload


def _backfill_progress_payload(session: Session) -> dict[str, Any]:
    batches = session.scalars(
        select(CollectionBatch)
        .where(CollectionBatch.notes.like("backfill:v1%"))
        .order_by(CollectionBatch.window_start.desc(), CollectionBatch.id.desc())
    ).all()
    active = next((batch for batch in batches if batch.status != BatchStatus.COMPLETED), None)

    discovered = sum(batch.discovered_count or 0 for batch in batches)
    source_rows = sum(batch.source_total_count or 0 for batch in batches)
    source_pages = sum(batch.source_total_pages or 0 for batch in batches)
    pages_scanned = sum(batch.pages_scanned or 0 for batch in batches)
    resolved_statuses = ("archived", "confirmed_skip", "review_required")
    resolved = session.scalar(
        select(func.count()).select_from(BatchItem).join(CollectionBatch).where(
            CollectionBatch.notes.like("backfill:v1%"),
            BatchItem.archive_status.in_(resolved_statuses),
        )
    ) or 0

    current_item = None
    current_page = None
    page_items: list[BatchItem] = []
    if active is not None:
        current_item = session.scalar(
            select(BatchItem).where(
                BatchItem.batch_id == active.id,
                BatchItem.archive_status == "archiving",
            ).order_by(BatchItem.ordinal).limit(1)
        )
        if current_item is None:
            current_item = session.scalar(
                select(BatchItem).where(
                    BatchItem.batch_id == active.id,
                    BatchItem.archive_status == "pending",
                ).order_by(BatchItem.ordinal).limit(1)
            )
        if current_item is not None:
            current_page = current_item.list_page or 1
        else:
            current_page = max(
                (item_page or 1 for item_page in session.scalars(
                    select(BatchItem.list_page).where(BatchItem.batch_id == active.id)
                )), default=1,
            )
        page_items = session.scalars(
            select(BatchItem).where(
                BatchItem.batch_id == active.id,
                func.coalesce(BatchItem.list_page, 1) == current_page,
            ).order_by(BatchItem.ordinal)
        ).all()

    oa_item_ids = [item.oa_item_id for item in page_items if item.oa_item_id is not None]
    attachment_counts: dict[int, int] = {}
    if oa_item_ids:
        attachment_counts = dict(session.execute(
            select(ArchivedFile.oa_item_id, func.count()).where(
                ArchivedFile.oa_item_id.in_(oa_item_ids),
                ArchivedFile.file_role.in_((
                    "direct_attachment", "official_attachment", "opinion_attachment",
                )),
                ArchivedFile.download_status == "verified",
            ).group_by(ArchivedFile.oa_item_id)
        ).all())
    page_resolved = sum(item.archive_status in resolved_statuses for item in page_items)
    recent_runs = session.scalars(
        select(Run).where(Run.stage == "2A-4", Run.finished_at.is_not(None))
        .order_by(Run.id.desc()).limit(10)
    ).all()
    recent_items = 0
    recent_seconds = 0.0
    last_finished_at = None
    for run in recent_runs:
        try:
            processed = int((json.loads(run.summary_json or "{}") or {}).get("processed", 0))
        except (TypeError, ValueError, json.JSONDecodeError):
            processed = 0
        if processed > 0 and run.finished_at is not None:
            recent_items += processed
            recent_seconds += max(0.0, (run.finished_at - run.started_at).total_seconds())
            last_finished_at = max(last_finished_at, run.finished_at) if last_finished_at else run.finished_at
    return {
        "discovered_items": discovered,
        "source_rows": source_rows,
        "source_pages": source_pages,
        "pages_scanned": pages_scanned,
        "resolved_items": resolved,
        "completed_batches": sum(batch.status == BatchStatus.COMPLETED for batch in batches),
        "detected_batches": len(batches),
        "recent_items_per_hour": round(recent_items / recent_seconds * 3600, 1) if recent_seconds else None,
        "last_item_finished_at": last_finished_at.isoformat() if last_finished_at else None,
        "active_batch": None if active is None else {
            "batch_key": active.batch_key,
            "window_start": active.window_start.isoformat() if active.window_start else None,
            "window_end": active.window_end.isoformat() if active.window_end else None,
            "discovered_items": active.discovered_count,
            "total_pages": active.source_total_pages,
            "pages_scanned": active.pages_scanned,
            "current_page": current_page,
            "page_resolved": page_resolved,
            "page_total": len(page_items),
            "current_ordinal": current_item.ordinal if current_item else None,
            "current_title": current_item.title if current_item else None,
            "items": [
                {
                    "ordinal": item.ordinal,
                    "title": item.title,
                    "status": item.archive_status,
                    "attachment_count": attachment_counts.get(item.oa_item_id, 0) if item.oa_item_id else 0,
                }
                for item in page_items
            ],
        },
    }


def latest_backfill_campaign(settings: Settings) -> dict[str, Any] | None:
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            job_id = session.scalar(select(OperationJob.id).where(
                OperationJob.job_type == "backfill_campaign",
            ).order_by(OperationJob.id.desc()).limit(1))
    finally:
        engine.dispose()
    return job_progress(settings, job_id) if job_id is not None else None


def _count(session: Session, model: type[Any]) -> int:
    return session.scalar(select(func.count()).select_from(model)) or 0


def _schema_version(settings: Settings, session: Session | None = None) -> str:
    if session is not None:
        row = session.execute(text("SELECT version_num FROM alembic_version")).fetchone()
        return row[0] if row else "unversioned"
    with sqlite3.connect(settings.database_path) as connection:
        row = connection.execute("SELECT version_num FROM alembic_version").fetchone()
    return row[0] if row else "unversioned"


def _batch_payload(batch: CollectionBatch | None) -> dict[str, Any] | None:
    if batch is None:
        return None
    resolved = batch.archived_count + batch.skipped_count + batch.failed_count
    return {
        "key": batch.batch_key,
        "status": batch.status,
        "planned": batch.planned_limit,
        "discovered": batch.discovered_count,
        "archived": batch.archived_count,
        "skipped": batch.skipped_count,
        "failed": batch.failed_count,
        "pending": max(0, batch.discovered_count - resolved),
    }


def _job_payload(job: OperationJob | None) -> dict[str, Any] | None:
    if job is None:
        return None
    return {
        "key": job.job_key,
        "type": job.job_type,
        "status": job.status,
        "progress_current": job.progress_current,
        "progress_total": job.progress_total,
        "heartbeat_at": job.heartbeat_at.isoformat() if job.heartbeat_at else None,
    }


# ---- 2B-1: Discovery jobs and exclusion policies ----


def create_discovery_job(settings: Settings, source_channel: str = "done", days_back: int = 30) -> dict[str, Any]:
    """Create a title-only discovery job for the specified source channel.

    This triggers a batch plan that discovers done items but does NOT enter
    detail views or download attachments (metadata_only mode).
    """
    from datetime import time
    from zoneinfo import ZoneInfo

    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            zone = ZoneInfo(settings.app.timezone)
            today = datetime.now(zone).date()
            window_start = datetime.combine(today - timedelta(days=days_back), time.min, zone)
            window_end = datetime.combine(today + timedelta(days=1), time.min, zone)

            batch, was_created = plan_batch(
                session,
                BatchPlan(
                    source_channel=source_channel,
                    window_start=window_start,
                    window_end=window_end,
                    window_field="completed_at",
                    planned_limit=500,
                    notes="title-only discovery from web console",
                ),
            )

            idempotency_key = f"discovery-{batch.plan_hash}"
            existing_job = session.scalar(select(OperationJob).where(OperationJob.idempotency_key == idempotency_key))
            if existing_job is not None:
                if existing_job.status in {"failed", "auth_required", "cancelled"}:
                    existing_job.status = "queued"
                    existing_job.last_error_code = None
                    existing_job.finished_at = None
                    existing_job.lease_owner = None
                    existing_job.lease_expires_at = None
                    next_sequence = (session.scalar(select(func.max(OperationEvent.sequence)).where(OperationEvent.job_id == existing_job.id)) or 0) + 1
                    existing_job.events.append(OperationEvent(sequence=next_sequence, event_type="requeued", status="queued"))
                    session.commit()
                return {
                    "job_id": existing_job.id, "job_key": existing_job.job_key,
                    "batch_id": batch.id, "batch_key": batch.batch_key,
                    "status": existing_job.status, "mode": "title_only",
                    "progress_current": existing_job.progress_current,
                    "progress_total": existing_job.progress_total,
                    "created": False,
                }

            job = OperationJob(
                job_key=f"discovery-{batch.batch_key}",
                job_type="discovery",
                status="queued",
                idempotency_key=idempotency_key,
                parameters_json=json.dumps({
                    "batch_id": batch.id,
                    "batch_key": batch.batch_key,
                    "source_channel": source_channel,
                    "mode": "title_only",
                    "days_back": days_back,
                }),
                progress_total=500,
            )
            session.add(job)
            session.flush()

            job.events.append(OperationEvent(
                sequence=1,
                event_type="created",
                status="queued",
                details_json=json.dumps({"mode": "title_only", "batch_key": batch.batch_key}),
            ))
            session.commit()

            return {
                "job_id": job.id,
                "job_key": job.job_key,
                "batch_id": batch.id,
                "batch_key": batch.batch_key,
                "status": "queued",
                "mode": "title_only",
                "progress_current": 0,
                "progress_total": 500,
                "created": True,
            }
    finally:
        engine.dispose()


def list_policies(settings: Settings, *, engine=None) -> list[dict[str, Any]]:
    """List every exclusion policy used by classification."""
    with managed_session(settings, engine) as session:
        policies = session.scalars(
            select(ExclusionPolicy)
            .order_by(ExclusionPolicy.updated_at.desc())
        ).all()

    return [
        {
            "id": p.id,
            "name": p.name,
            "description": p.description,
            "pattern": p.pattern,
            "action": p.action,
            "scope": p.scope,
            "enabled": p.enabled,
            "version": p.version,
            "created_at": p.created_at.isoformat() if p.created_at else None,
            "updated_at": p.updated_at.isoformat() if p.updated_at else None,
            "source": "database", "readonly": False,
        }
        for p in policies
    ]


def _reclassify_policy_matches(session: Session, old_pattern: str, data_root: Path) -> dict[str, int]:
    rows = session.scalars(select(OAManifestItem).where(
        OAManifestItem.processing_status == "skipped",
        OAManifestItem.matched_exclusion_keyword == old_pattern,
    )).all()
    classify_manifest_rows(session, rows, effective_exclusion_keywords(session), data_root)
    return {
        "affected_count": len(rows),
        "still_skipped_count": sum(row.processing_status == "skipped" for row in rows),
        "redownload_count": sum(row.processing_status in {"pending_download", "download_failed"} for row in rows),
        "reused_archive_count": sum(row.processing_status in {"downloaded", "no_attachment"} for row in rows),
    }


def create_policy(settings: Settings, name: str, pattern: str, action: str = "metadata_only",
                  scope: str = "title", description: str | None = None, *, engine=None) -> dict[str, Any]:
    """Create/update a policy and immediately apply it to pending batch items."""
    name = name.strip()
    pattern = pattern.strip()
    if not name:
        raise ValueError("policy name must not be empty")
    if not pattern or len(pattern) > 120:
        raise ValueError("policy pattern must contain 1 to 120 characters")
    if action not in ("skip", "metadata_only"):
        raise ValueError(f"invalid action: {action}")
    if scope not in ("title", "sender", "category", "full"):
        raise ValueError(f"invalid scope: {scope}")

    with managed_session(settings, engine) as session:
        existing = session.scalar(
            select(ExclusionPolicy).where(ExclusionPolicy.name == name)
        )
        old_pattern = existing.pattern if existing else None
        if existing:
            existing.pattern = pattern
            existing.action = action
            existing.scope = scope
            existing.description = description
            existing.enabled = True
            current_version = int(existing.version.removeprefix("v")) if existing.version.removeprefix("v").isdigit() else 1
            existing.version = f"v{current_version + 1}"
            existing.updated_at = datetime.now(timezone.utc)
        else:
            existing = ExclusionPolicy(
                name=name,
                description=description,
                pattern=pattern,
                action=action,
                scope=scope,
                enabled=True,
                version="v1",
            )
            session.add(existing)
        session.flush()
        _record_policy_revision(session, existing, "updated" if existing.version != "v1" else "created")
        applied_count = _apply_policy_to_pending(session, existing)
        impact = _reclassify_policy_matches(session, old_pattern, settings.data_root) if old_pattern else {
            "affected_count": 0, "still_skipped_count": 0, "redownload_count": 0, "reused_archive_count": 0,
        }
        payload = {
            "id": existing.id,
            "name": existing.name,
            "description": existing.description,
            "pattern": existing.pattern,
            "action": existing.action,
            "scope": existing.scope,
            "enabled": existing.enabled,
            "version": existing.version,
            "created_at": existing.created_at.isoformat() if existing.created_at else None,
            "updated_at": existing.updated_at.isoformat() if existing.updated_at else None,
            "applied_count": applied_count,
            **impact,
        }
        session.commit()
        return payload


def create_policies_bulk(
    settings: Settings, text: str, action: str = "metadata_only", scope: str = "title", *, engine=None) -> dict[str, Any]:
    """Create/update one policy per pasted line and apply all of them."""
    if action not in ("skip", "metadata_only"):
        raise ValueError(f"invalid action: {action}")
    if scope not in ("title", "sender", "category", "full"):
        raise ValueError(f"invalid scope: {scope}")
    patterns = _parse_policy_lines(text)
    if not patterns:
        raise ValueError("at least one keyword is required")
    if len(patterns) > 100:
        raise ValueError("a single import supports at most 100 keywords")

    with managed_session(settings, engine) as session:
        results: list[dict[str, Any]] = []
        total_applied = 0
        for pattern in patterns:
            name = f"标题排除：{pattern}"
            policy = session.scalar(select(ExclusionPolicy).where(ExclusionPolicy.name == name))
            created = policy is None
            if policy is None:
                policy = ExclusionPolicy(
                    name=name, pattern=pattern, action=action, scope=scope,
                    description="Web 批量录入", enabled=True, version="v1",
                )
                session.add(policy)
            else:
                changed = policy.pattern != pattern or policy.action != action or policy.scope != scope or not policy.enabled
                policy.pattern = pattern
                policy.action = action
                policy.scope = scope
                policy.enabled = True
                if changed:
                    current = int(policy.version.removeprefix("v")) if policy.version.removeprefix("v").isdigit() else 1
                    policy.version = f"v{current + 1}"
                policy.updated_at = datetime.now(timezone.utc)
            session.flush()
            if created or changed:
                _record_policy_revision(session, policy, "created" if created else "updated")
            applied = _apply_policy_to_pending(session, policy)
            total_applied += applied
            results.append({
                "id": policy.id, "name": policy.name, "pattern": pattern,
                "version": policy.version, "created": created, "applied_count": applied,
            })
        session.commit()
        return {
            "keyword_count": len(patterns),
            "created_count": sum(1 for result in results if result["created"]),
            "updated_count": sum(1 for result in results if not result["created"]),
            "applied_count": total_applied,
            "keywords": patterns,
            "policies": results,
        }


def update_title_policy(settings: Settings, policy_id: int, pattern: str, *, engine=None) -> dict[str, Any] | None:
    """Edit one title exclusion policy without replacing its audit identity."""
    pattern = pattern.strip()
    if not pattern or len(pattern) > 120:
        raise ValueError("policy pattern must contain 1 to 120 characters")

    with managed_session(settings, engine) as session:
        policy = session.get(ExclusionPolicy, policy_id)
        if policy is None:
            return None
        if policy.scope != "title":
            raise ValueError("only title exclusion policies can be edited here")

        old_pattern = policy.pattern
        policy.pattern = pattern
        policy.action = "skip"
        policy.enabled = True
        current_version = int(policy.version.removeprefix("v")) if policy.version.removeprefix("v").isdigit() else 1
        policy.version = f"v{current_version + 1}"
        policy.updated_at = datetime.now(timezone.utc)
        session.flush()
        _record_policy_revision(session, policy, "updated")
        applied_count = _apply_policy_to_pending(session, policy)
        impact = _reclassify_policy_matches(session, old_pattern, settings.data_root)
        payload = {
            "id": policy.id,
            "name": policy.name,
            "description": policy.description,
            "pattern": policy.pattern,
            "action": policy.action,
            "scope": policy.scope,
            "enabled": policy.enabled,
            "version": policy.version,
            "created_at": policy.created_at.isoformat() if policy.created_at else None,
            "updated_at": policy.updated_at.isoformat() if policy.updated_at else None,
            "applied_count": applied_count,
            **impact,
        }
        session.commit()
        return payload


def _parse_policy_lines(text: str) -> list[str]:
    patterns: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        value = re.sub(r"^\s*(?:[-*•]+|\d+[.)、])\s*", "", raw_line).strip()
        if not value:
            continue
        if len(value) > 120:
            raise ValueError(f"keyword exceeds 120 characters: {value[:20]}")
        key = value.casefold()
        if key not in seen:
            seen.add(key)
            patterns.append(value)
    return patterns


def delete_policy(settings: Settings, policy_id: int, *, engine=None) -> dict[str, Any] | None:
    """Delete an exclusion policy by ID."""
    with managed_session(settings, engine) as session:
        policy = session.get(ExclusionPolicy, policy_id)
        if policy is None:
            return None
        old_pattern = policy.pattern
        _record_policy_revision(session, policy, "deleted")
        session.delete(policy)
        session.flush()
        impact = _reclassify_policy_matches(session, old_pattern, settings.data_root)
        session.commit()
        return {"deleted": True, "id": policy_id, **impact}


def preview_policy_hits(settings: Settings, pattern: str, scope: str = "title",
                        limit: int = 50, *, engine=None) -> dict[str, Any]:
    """Preview unique OA and frozen-batch items, including items not yet archived."""
    pattern = pattern.strip()
    if not pattern or len(pattern) > 120:
        raise ValueError("policy pattern must contain 1 to 120 characters")
    if scope not in ("title", "sender", "category", "full"):
        raise ValueError(f"invalid scope: {scope}")
    with managed_session(settings, engine) as session:
        hits_by_key: dict[str, dict[str, Any]] = {}
        for item in session.scalars(select(OAItem).order_by(OAItem.last_seen_at.desc())).all():
            if _policy_matches(pattern, scope, item.title, item.sender, None):
                hits_by_key[item.oa_item_key] = {
                    "id": f"item-{item.id}", "oa_item_key": item.oa_item_key,
                    "title": item.title, "sender": item.sender,
                    "pipeline_status": item.pipeline_status, "source_channel": item.source_channel,
                }
        for item in session.scalars(select(BatchItem).order_by(BatchItem.id.desc())).all():
            if item.oa_item_key in hits_by_key:
                continue
            if _policy_matches(pattern, scope, item.title, item.sender, item.category):
                hits_by_key[item.oa_item_key] = {
                    "id": f"batch-{item.id}", "oa_item_key": item.oa_item_key,
                    "title": item.title, "sender": item.sender,
                    "pipeline_status": item.archive_status, "source_channel": "done",
                }
        all_hits = list(hits_by_key.values())
        status_counts: dict[str, int] = {}
        for item in all_hits:
            st = str(item["pipeline_status"])
            status_counts[st] = status_counts.get(st, 0) + 1

    return {
        "pattern": pattern,
        "scope": scope,
        "total_matches": len(all_hits),
        "sample_size": min(limit, len(all_hits)),
        "hits": all_hits[:limit],
        "status_breakdown": status_counts,
    }


def _policy_matches(
    pattern: str, scope: str, title: str | None, sender: str | None, category: str | None,
) -> bool:
    needle = pattern.casefold()
    values = {
        "title": (title,),
        "sender": (sender,),
        "category": (category,),
        "full": (title, sender, category),
    }[scope]
    return any(needle in (value or "").casefold() for value in values)


def _apply_policy_to_pending(session: Session, policy: ExclusionPolicy) -> int:
    pending = session.scalars(
        select(BatchItem).where(BatchItem.archive_status == "pending")
    ).all()
    affected_batches: set[int] = set()
    applied = 0
    for item in pending:
        if not _policy_matches(policy.pattern, policy.scope, item.title, item.sender, item.category):
            continue
        item.archive_status = "confirmed_skip"
        item.skip_reason = f"web_policy:{policy.id}:{policy.action}:{policy.pattern}"
        item.policy_version = f"exclusion-policy-{policy.id}-{policy.version}"
        item.last_error = None
        affected_batches.add(item.batch_id)
        applied += 1
    for batch_id in affected_batches:
        batch = session.get(CollectionBatch, batch_id)
        if batch is not None:
            batch.skipped_count = session.scalar(
                select(func.count()).select_from(BatchItem).where(
                    BatchItem.batch_id == batch_id,
                    BatchItem.archive_status == "confirmed_skip",
                )
            ) or 0
    return applied


def _record_policy_revision(
    session: Session, policy: ExclusionPolicy, change_type: str
) -> None:
    snapshot = json.dumps(
        {
            "id": policy.id,
            "name": policy.name,
            "description": policy.description,
            "pattern": policy.pattern,
            "action": policy.action,
            "scope": policy.scope,
            "enabled": policy.enabled,
            "version": policy.version,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    session.add(ExclusionPolicyRevision(
        policy_id=policy.id,
        policy_name=policy.name,
        version=policy.version,
        change_type=change_type,
        snapshot_json=snapshot,
        snapshot_sha256=hashlib.sha256(snapshot.encode("utf-8")).hexdigest(),
        actor="local_web",
    ))
