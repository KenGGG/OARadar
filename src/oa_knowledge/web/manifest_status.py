from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from oa_knowledge.config import Settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.models import (
    ArchivedFile,
    OAItem,
    OAManifestItem,
    OAManifestSync,
    OperationEvent,
    OperationJob,
    ReviewEntry,
)
from oa_knowledge.full_manifest import export_manifest_csv, manifest_counts


def _iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()


def full_manifest_status(settings: Settings) -> dict[str, Any]:
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            latest = session.scalar(select(OAManifestSync).order_by(OAManifestSync.id.desc()).limit(1))
            counts = manifest_counts(session)
            job = session.scalar(
                select(OperationJob)
                .where(
                    OperationJob.job_type.in_(("full_manifest", "full_manifest_retry")),
                    OperationJob.status.in_(("running", "queued")),
                )
                .order_by(case((OperationJob.status == "running", 0), else_=1), OperationJob.id.desc())
                .limit(1)
            )
            active = None
            active_event = None
            if job and job.status == "running":
                latest_event = session.scalar(select(OperationEvent).where(OperationEvent.job_id == job.id).order_by(OperationEvent.sequence.desc()).limit(1))
                if latest_event and latest_event.event_type == "manifest_retry_item_started":
                    active_event = latest_event
                if active_event:
                    event_details = json.loads(active_event.details_json or "{}")
                    active = session.get(OAManifestItem, event_details.get("manifest_id")) if event_details.get("manifest_id") else None
            active_counts = _attachment_counts(session, [active.oa_item_key]) if active else {}
            active_attachment_counts = active_counts.get(active.oa_item_key, {}) if active else {}
            active_retrying_count = active_attachment_counts.get("failed", 0) if active else 0
            failure_count = 0
            if job and job.started_at:
                target_keys = list(json.loads(job.parameters_json or "{}").get("oa_item_keys") or [])
                if target_keys:
                    failure_count = session.scalar(
                        select(func.count()).select_from(OAManifestItem).where(
                            OAManifestItem.oa_item_key.in_(target_keys),
                            OAManifestItem.processing_status == "download_failed",
                            OAManifestItem.last_retry_at.is_not(None),
                            OAManifestItem.last_retry_at >= job.started_at,
                        )
                    ) or 0
            return counts | {
                "oa_total_count": latest.oa_total_count if latest else None,
                "manifest_status": latest.status if latest else "manifest_incomplete",
                "aligned": bool(latest and latest.status == "manifest_complete"),
                "pages_scanned": latest.pages_scanned if latest else 0,
                "source_total_pages": latest.source_total_pages if latest else None,
                "job": {
                    "id": job.id, "job_key": job.job_key, "status": job.status,
                    "progress_current": job.progress_current, "progress_total": job.progress_total or (latest.oa_total_count if latest else None),
                    "failure_count": failure_count,
                    "job_type": job.job_type,
                    "started_at": _iso_utc(job.started_at),
                    "heartbeat_at": _iso_utc(job.heartbeat_at),
                    "last_error_code": job.last_error_code,
                } if job else None,
                "active_item": {
                    "id": active.id,
                    "item_id": active.workitem_id_text or active.oa_item_key,
                    "title": active.title,
                    "sender": active.sender,
                    "status": "processing",
                    "attachment_total": active_attachment_counts.get("total", 0),
                    "attachment_success": active_attachment_counts.get("success", 0),
                    "attachment_failed": 0,
                    "attachment_pending": active_attachment_counts.get("pending", 0) + active_retrying_count,
                    "stage": (json.loads(active_event.details_json or "{}").get("stage") if active_event else None) or active.failure_stage or "正在进入 OA 详情页并识别附件",
                } if active else None,
            }
    finally:
        engine.dispose()


def start_full_manifest_job(settings: Settings) -> dict[str, Any]:
    """Queue the restart-safe page-by-page full manifest pipeline."""
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            active = session.scalar(select(OperationJob).where(
                OperationJob.job_type == "full_manifest",
                OperationJob.status.in_(("queued", "running", "paused")),
            ).order_by(OperationJob.id.desc()).limit(1))
            if active is not None:
                return {"job_id": active.id, "job_key": active.job_key, "status": active.status, "created": False}
            job = OperationJob(
                job_key=f"full-manifest-{uuid4().hex[:12]}", job_type="full_manifest", status="queued",
                idempotency_key=f"full-manifest-{uuid4().hex}", parameters_json="{}",
            )
            job.events.append(OperationEvent(sequence=1, event_type="created", status="queued", details_json="{}"))
            session.add(job); session.commit()
            return {"job_id": job.id, "job_key": job.job_key, "status": job.status, "created": True}
    finally:
        engine.dispose()


def start_done_incremental_job(settings: Settings) -> dict[str, Any]:
    """Queue one durable newest-three-pages Done refresh."""
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            active = session.scalar(select(OperationJob).where(
                OperationJob.job_type == "done_incremental",
                OperationJob.status.in_(("queued", "running")),
            ).order_by(OperationJob.id.desc()).limit(1))
            if active is not None:
                return {"job_id": active.id, "job_key": active.job_key, "status": active.status, "created": False}
            job = OperationJob(
                job_key=f"done-incremental-{uuid4().hex[:12]}",
                job_type="done_incremental",
                status="queued",
                idempotency_key=f"done-incremental-{uuid4().hex}",
                parameters_json=json.dumps({"max_pages": 3}),
            )
            job.events.append(OperationEvent(sequence=1, event_type="created", status="queued", details_json="{}"))
            session.add(job)
            session.commit()
            return {"job_id": job.id, "job_key": job.job_key, "status": job.status, "created": True}
    finally:
        engine.dispose()


def full_manifest_report_path(settings: Settings) -> Path:
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            path = export_manifest_csv(session, settings.data_root)
            session.commit()
            return path
    finally:
        engine.dispose()


MANIFEST_LEDGER_STATUSES = (
    "downloaded", "no_attachment", "download_failed", "skipped", "processing", "pending_download",
)
ATTACHMENT_FILE_ROLES = ("direct_attachment", "official_attachment", "official_body", "opinion_attachment")


def _split_csv(value: str | None) -> list[str]:
    return [part.strip() for part in (value or "").split(",") if part.strip()]


def _display_manifest_status(status: str) -> str:
    # Older manifests used discovered before the ledger status vocabulary was finalized.
    return "pending_download" if status == "discovered" else status


def _manifest_filter_query(
    *,
    statuses: str | None = None,
    status: str | None = None,
    search: str | None = None,
    sender: str | None = None,
    keyword: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> Any:
    query = select(OAManifestItem)
    selected_statuses = _split_csv(statuses) or ([status] if status else [])
    if selected_statuses:
        raw_statuses = ["discovered" if value == "pending_download" else value for value in selected_statuses]
        query = query.where(OAManifestItem.processing_status.in_(raw_statuses))
    if search:
        term = f"%{search}%"
        query = query.where(or_(OAManifestItem.title.like(term), OAManifestItem.workitem_id_text.like(term), OAManifestItem.oa_item_key.like(term)))
    if sender:
        query = query.where(OAManifestItem.sender.like(f"%{sender}%"))
    if keyword:
        query = query.where(OAManifestItem.matched_exclusion_keyword.like(f"%{keyword}%"))
    if start_date:
        query = query.where(OAManifestItem.completed_at >= datetime.fromisoformat(start_date).replace(tzinfo=timezone.utc))
    if end_date:
        query = query.where(OAManifestItem.completed_at < datetime.fromisoformat(end_date).replace(tzinfo=timezone.utc) + timedelta(days=1))
    return query


def _attachment_counts(session: Session, oa_item_keys: list[str]) -> dict[str, dict[str, int]]:
    if not oa_item_keys:
        return {}
    rows = session.execute(
        select(
            OAItem.oa_item_key,
            func.count(ArchivedFile.id),
            func.sum(case((ArchivedFile.download_status == "verified", 1), else_=0)),
            func.sum(case((ArchivedFile.download_status.in_(("failed", "download_failed", "error")), 1), else_=0)),
            func.sum(case((ArchivedFile.download_status.in_(("discovered", "pending", "pending_download")), 1), else_=0)),
        )
        .join(ArchivedFile, ArchivedFile.oa_item_id == OAItem.id)
        .where(OAItem.oa_item_key.in_(oa_item_keys), ArchivedFile.file_role.in_(ATTACHMENT_FILE_ROLES))
        .group_by(OAItem.oa_item_key)
    ).all()
    return {
        key: {"total": total or 0, "success": success or 0, "failed": failed or 0, "pending": pending or 0}
        for key, total, success, failed, pending in rows
    }


def list_manifest_items(
    settings: Settings,
    page: int = 1,
    page_size: int = 20,
    status: str | None = None,
    search: str | None = None,
    statuses: str | None = None,
    sender: str | None = None,
    keyword: str | None = None,
    attachment_filter: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    sort: str = "completed_at",
    direction: str = "desc",
) -> dict[str, Any]:
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            query = _manifest_filter_query(statuses=statuses, status=status, search=search, sender=sender, keyword=keyword, start_date=start_date, end_date=end_date)
            # The common path can stay in SQLite: filtering, counting, sorting and pagination
            # avoid materializing thousands of manifest rows on every keystroke.
            if not attachment_filter and sort in {"completed_at", "status", "retry_count", "last_processed_at"}:
                sort_columns = {
                    "completed_at": OAManifestItem.completed_at,
                    "status": OAManifestItem.processing_status,
                    "retry_count": OAManifestItem.retry_count,
                    "last_processed_at": func.coalesce(OAManifestItem.last_retry_at, OAManifestItem.last_synced_at),
                }
                sort_column = sort_columns[sort]
                order_column = sort_column.asc() if direction == "asc" else sort_column.desc()
                total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
                rows = session.scalars(query.order_by(order_column, OAManifestItem.id.desc()).offset((page - 1) * page_size).limit(page_size)).all()
                counts = _attachment_counts(session, [row.oa_item_key for row in rows])
                breakdown = dict(session.execute(select(OAManifestItem.processing_status, func.count()).group_by(OAManifestItem.processing_status)).all())
                summary = {status_key: int(breakdown.get(status_key, 0)) for status_key in MANIFEST_LEDGER_STATUSES}
                summary["pending_download"] += int(breakdown.get("discovered", 0))
                return _manifest_items_payload(rows, counts, page, page_size, total, breakdown, summary)
            prefiltered = session.scalars(query).all()
            counts = _attachment_counts(session, [row.oa_item_key for row in prefiltered])
            if attachment_filter:
                prefiltered = [row for row in prefiltered if _matches_attachment_filter(counts.get(row.oa_item_key, {}), attachment_filter)]
            reverse = direction != "asc"
            prefiltered.sort(key=lambda row: _manifest_sort_value(row, counts.get(row.oa_item_key, {}), sort), reverse=reverse)
            total = len(prefiltered)
            rows = prefiltered[(page - 1) * page_size:page * page_size]
            breakdown = dict(session.execute(select(OAManifestItem.processing_status, func.count()).group_by(OAManifestItem.processing_status)).all())
            summary = {status_key: int(breakdown.get(status_key, 0)) for status_key in MANIFEST_LEDGER_STATUSES}
            summary["pending_download"] += int(breakdown.get("discovered", 0))
            return _manifest_items_payload(rows, counts, page, page_size, total, breakdown, summary)
    finally:
        engine.dispose()


def _manifest_items_payload(rows: list[OAManifestItem], counts: dict[str, dict[str, int]], page: int, page_size: int, total: int, breakdown: dict[str, int], summary: dict[str, int]) -> dict[str, Any]:
    return {"items": [{
                "id": row.id, "item_id": row.workitem_id_text or row.oa_item_key, "title": row.title,
                "sender": row.sender, "completed_at": row.completed_at.isoformat() if row.completed_at else None,
                "list_page": row.list_page, "status": _display_manifest_status(row.processing_status),
                "matched_keyword": row.matched_exclusion_keyword, "archive_relpath": row.archive_relpath,
                "retry_count": row.retry_count, "last_error": row.last_error, "failure_stage": row.failure_stage,
                "last_error_summary": (row.last_error or "").splitlines()[0][:160] if row.last_error else None,
                "last_processed_at": (row.last_retry_at or row.last_synced_at).isoformat() if (row.last_retry_at or row.last_synced_at) else None,
                "needs_download": row.processing_status not in {"skipped", "no_attachment"},
                "attachment_total": counts.get(row.oa_item_key, {}).get("total", 0),
                "attachment_success": counts.get(row.oa_item_key, {}).get("success", 0),
                "attachment_failed": counts.get(row.oa_item_key, {}).get("failed", 0),
                "attachment_pending": counts.get(row.oa_item_key, {}).get("pending", 0),
        } for row in rows], "pagination": {"page": page, "page_size": page_size, "total": total, "total_pages": max(1, (total + page_size - 1) // page_size)}, "breakdown": breakdown, "summary": summary}


def _matches_attachment_filter(counts: dict[str, int], attachment_filter: str) -> bool:
    total = counts.get("total", 0)
    failed = counts.get("failed", 0)
    pending = counts.get("pending", 0)
    success = counts.get("success", 0)
    return {
        "has_attachment": total > 0,
        "no_attachment": total == 0,
        "has_failed": failed > 0,
        "all_success": total > 0 and failed == 0 and pending == 0 and success == total,
    }.get(attachment_filter, True)


def _manifest_sort_value(row: OAManifestItem, counts: dict[str, int], sort: str) -> Any:
    def comparable_time(value: datetime | None) -> datetime:
        if value is None:
            return datetime.min
        return value.replace(tzinfo=None)

    values = {
        "completed_at": comparable_time(row.completed_at),
        "status": row.processing_status,
        "attachment_total": counts.get("total", 0),
        "retry_count": row.retry_count,
        "last_processed_at": comparable_time(row.last_retry_at or row.last_synced_at),
    }
    return values.get(sort, values["completed_at"])


def manifest_item_detail(settings: Settings, manifest_id: int) -> dict[str, Any]:
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            row = session.get(OAManifestItem, manifest_id)
            if row is None:
                raise LookupError("manifest item not found")
            item = session.scalar(select(OAItem).where(OAItem.oa_item_key == row.oa_item_key))
            files = [] if item is None else session.scalars(
                select(ArchivedFile).where(ArchivedFile.oa_item_id == item.id, ArchivedFile.file_role.in_(ATTACHMENT_FILE_ROLES))
                .order_by(ArchivedFile.file_role, ArchivedFile.original_name)
            ).all()
            summary = {
                "total": len(files),
                "success": sum(file.download_status == "verified" for file in files),
                "failed": sum(file.download_status in {"failed", "download_failed", "error"} for file in files),
                "pending": sum(file.download_status in {"discovered", "pending", "pending_download"} for file in files),
            }
            return {
                "id": row.id,
                "oa_item_key": row.oa_item_key,
                "item_id": row.workitem_id_text or row.oa_item_key,
                "title": row.title,
                "sender": row.sender,
                "completed_at": row.completed_at.isoformat() if row.completed_at else None,
                "status": _display_manifest_status(row.processing_status),
                "needs_download": row.processing_status not in {"skipped", "no_attachment"},
                "matched_keyword": row.matched_exclusion_keyword,
                "category": None,
                "archive_relpath": row.archive_relpath or (item.archive_relpath if item else None),
                "first_seen_at": row.first_seen_at.isoformat() if row.first_seen_at else None,
                "last_processed_at": (row.last_retry_at or row.last_synced_at).isoformat() if (row.last_retry_at or row.last_synced_at) else None,
                "retry_count": row.retry_count,
                "last_error": row.last_error,
                "failure_stage": row.failure_stage,
                "attachment_summary": summary,
                "status_message": _manifest_status_message(row),
                "attachments": [{
                    "id": file.id,
                    "original_name": file.original_name,
                    "file_type": file.mime_type or Path(file.original_name).suffix.lstrip(".").upper() or "未知",
                    "size_bytes": file.size_bytes,
                    "download_status": file.download_status,
                    "local_relpath": file.local_relpath,
                    "failure_reason": row.last_error if file.download_status in {"failed", "download_failed", "error"} else None,
                    "retry_count": file.download_attempts,
                } for file in files],
            }
    finally:
        engine.dispose()


def _manifest_status_message(row: OAManifestItem) -> str | None:
    if row.processing_status == "no_attachment":
        return "已检查OA详情页，确认没有附件"
    if row.processing_status == "skipped":
        keyword = row.matched_exclusion_keyword or "未知"
        if row.matched_exclusion_keyword == "manual:source_zero_byte":
            return "人工确认 OA 源附件为 0 字节；此事项已忽略，未将空文件计作下载成功。"
        return f"该事项命中排除关键词“{keyword}”，未进入详情页，因此没有下载正文和附件。"
    return None


def retry_manifest_failed_items(
    settings: Settings,
    search: str | None = None,
    statuses: str | None = None,
    sender: str | None = None,
    keyword: str | None = None,
    manifest_id: int | None = None,
    target_status: str = "download_failed",
    job_key_prefix: str = "manifest-retry",
) -> dict[str, Any]:
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            query = _manifest_filter_query(statuses=statuses, search=search, sender=sender, keyword=keyword).where(OAManifestItem.processing_status == target_status)
            if manifest_id is not None:
                query = query.where(OAManifestItem.id == manifest_id)
            keys = [row.oa_item_key for row in session.scalars(query.order_by(OAManifestItem.retry_count.asc(), OAManifestItem.completed_at.desc(), OAManifestItem.id.desc())).all()]
            job = OperationJob(
                job_key=f"{job_key_prefix}-{uuid4().hex[:12]}",
                job_type="full_manifest_retry",
                status="queued",
                idempotency_key=f"manifest-retry-{uuid4().hex}",
                parameters_json=json.dumps({"oa_item_keys": keys, "source_status": target_status}, ensure_ascii=False),
                progress_total=len(keys),
            )
            job.events.append(OperationEvent(sequence=1, event_type="created", status="queued", details_json=json.dumps({"target_count": len(keys)})))
            session.add(job)
            session.commit()
            return {"job_id": job.id, "job_key": job.job_key, "status": job.status, "target_count": len(keys)}
    finally:
        engine.dispose()


def recheck_manifest_no_attachment(
    settings: Settings,
    search: str | None = None,
    sender: str | None = None,
    keyword: str | None = None,
    manifest_id: int | None = None,
) -> dict[str, Any]:
    return retry_manifest_failed_items(
        settings, search=search, sender=sender, keyword=keyword, manifest_id=manifest_id,
        target_status="no_attachment", job_key_prefix="manifest-no-attachment-recheck",
    )


def audit_all_manifest_items(settings: Settings) -> dict[str, Any]:
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            keys = list(session.scalars(select(OAManifestItem.oa_item_key).order_by(OAManifestItem.id)))
            job = OperationJob(
                job_key=f"manifest-audit-all-{uuid4().hex[:12]}",
                job_type="full_manifest_retry",
                status="queued",
                idempotency_key=f"manifest-audit-all-{uuid4().hex}",
                parameters_json=json.dumps({"oa_item_keys": keys, "source_status": "audit_all"}, ensure_ascii=False),
                progress_total=len(keys),
            )
            job.events.append(OperationEvent(sequence=1, event_type="created", status="queued", details_json=json.dumps({"target_count": len(keys)})))
            session.add(job)
            session.commit()
            return {"job_id": job.id, "job_key": job.job_key, "status": job.status, "target_count": len(keys)}
    finally:
        engine.dispose()


def mark_manifest_manual_review(settings: Settings, manifest_id: int) -> dict[str, Any]:
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            row = session.get(OAManifestItem, manifest_id)
            if row is None:
                raise LookupError("manifest item not found")
            item = session.scalar(select(OAItem).where(OAItem.oa_item_key == row.oa_item_key))
            row.failure_stage = "manual_review_required"
            row.last_error = row.last_error or "需要人工处理"
            review = ReviewEntry(
                kind="manual_review_required",
                item_id=item.id if item else None,
                details_json=json.dumps({"manifest_id": row.id, "oa_item_key": row.oa_item_key}, ensure_ascii=False),
            )
            session.add(review)
            session.commit()
            return {"status": "manual_review_required", "review_id": review.id}
    finally:
        engine.dispose()


def open_archived_file(settings: Settings, file_id: int, target: str = "file") -> dict[str, Any]:
    if target not in {"file", "directory"}:
        raise ValueError("target must be file or directory")
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            file = session.get(ArchivedFile, file_id)
            if file is None or not file.local_relpath:
                raise LookupError("file path not found")
            root = settings.data_root.resolve()
            path = (root / file.local_relpath).resolve()
            if root not in path.parents and path != root:
                raise ValueError("file path escapes data_root")
            target_path = path.parent if target == "directory" else path
            if not target_path.exists():
                raise FileNotFoundError(str(target_path))
            opener = shutil.which("xdg-open") or shutil.which("open")
            if opener is None:
                raise RuntimeError("no desktop opener available")
            subprocess.Popen([opener, str(target_path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"opened": True, "target": target, "path": file.local_relpath}
    finally:
        engine.dispose()
