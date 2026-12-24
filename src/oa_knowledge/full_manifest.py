from __future__ import annotations

import csv
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from oa_knowledge.collector.done import DiscoveredDoneItem, DoneDiscovery
from oa_knowledge.db.models import ArchivedFile, OAItem, OAManifestItem, OAManifestSync


MANIFEST_STATUSES = {
    "discovered", "skipped", "pending_download", "processing",
    "downloaded", "no_attachment", "download_failed",
}
ATTACHMENT_ROLES = {"direct_attachment", "official_attachment", "official_body"}


def synchronize_manifest(session: Session, discovery: DoneDiscovery) -> OAManifestSync:
    """Upsert every discovered list row before any detail page is opened."""
    now = datetime.now(timezone.utc)
    source_total = discovery.source_total_count
    source_pages = discovery.source_total_pages
    if source_total is None or source_pages is None:
        raise ValueError("OA source totals are required for full-manifest reconciliation")

    upsert_manifest_page(session, discovery.items, now)
    session.flush()
    return finalize_manifest_sync(session, discovery, now)


def upsert_manifest_page(
    session: Session,
    items: tuple[DiscoveredDoneItem, ...] | list[DiscoveredDoneItem],
    synced_at: datetime | None = None,
) -> None:
    """Persist one OA list page before any detail work for that page starts."""
    now = synced_at or datetime.now(timezone.utc)
    keys = {source.oa_item_key for source in items}
    archived_items = {item.oa_item_key: item for item in session.scalars(
        select(OAItem).where(OAItem.oa_item_key.in_(keys)))}
    manifest = {row.oa_item_key: row for row in session.scalars(
        select(OAManifestItem).where(OAManifestItem.oa_item_key.in_(keys)))}
    for source in items:
        archived = archived_items.get(source.oa_item_key)
        if archived is not None and source.created_at is not None:
            archived.initiated_at = source.created_at
        row = manifest.get(source.oa_item_key)
        if row is None:
            row = OAManifestItem(
                oa_item_key=source.oa_item_key,
                workitem_id_text=source.workitem_id_text or None,
                title=source.title,
                sender=source.sender,
                initiated_at=source.created_at,
                completed_at=source.completed_at,
                completed_at_text=source.completed_at_text,
                list_page=source.list_page,
                list_ordinal=source.ordinal,
                first_seen_at=now,
                last_synced_at=now,
                processing_status="discovered",
            )
            session.add(row)
            manifest[source.oa_item_key] = row
        else:
            row.workitem_id_text = source.workitem_id_text or row.workitem_id_text
            row.title = source.title
            row.sender = source.sender
            row.initiated_at = source.created_at or row.initiated_at
            row.completed_at = source.completed_at
            row.completed_at_text = source.completed_at_text
            row.list_page = source.list_page
            row.list_ordinal = source.ordinal
            row.last_synced_at = now
    session.flush()


def finalize_manifest_sync(session: Session, discovery: DoneDiscovery, started_at: datetime | None = None) -> OAManifestSync:
    source_total = discovery.source_total_count
    source_pages = discovery.source_total_pages
    if source_total is None or source_pages is None:
        raise ValueError("OA source totals are required for full-manifest reconciliation")
    local_count = session.scalar(select(func.count()).select_from(OAManifestItem)) or 0
    complete = (
        local_count == source_total
        and len(discovery.items) == source_total
        and discovery.scanned_row_count >= source_total
        and discovery.pages_scanned == source_pages
    )
    sync = OAManifestSync(
        oa_total_count=source_total,
        local_manifest_count=local_count,
        pages_scanned=discovery.pages_scanned,
        source_total_pages=source_pages,
        status="manifest_complete" if complete else "manifest_incomplete",
        started_at=started_at or datetime.now(timezone.utc),
        finished_at=datetime.now(timezone.utc),
    )
    session.add(sync)
    session.flush()
    return sync


def classify_manifest(session: Session, keywords: tuple[str, ...], data_root: Path) -> dict[str, int]:
    latest = session.scalar(select(OAManifestSync).order_by(OAManifestSync.id.desc()).limit(1))
    if latest is None or latest.status != "manifest_complete":
        raise ValueError("manifest_incomplete: classification/download is blocked until OA totals reconcile")
    classify_manifest_rows(session, session.scalars(select(OAManifestItem).order_by(OAManifestItem.id)).all(), keywords, data_root)
    session.flush()
    return manifest_counts(session)


def classify_manifest_rows(session: Session, rows: list[OAManifestItem], keywords: tuple[str, ...], data_root: Path,
                           *, prepare_download: bool = False) -> None:
    """Classify a persisted page and verify reuse without requiring final reconciliation."""
    from oa_knowledge.title_screening import active_context
    screening = active_context(session, include_archive=not prepare_download)
    archives = _archive_evidence(session, [row.oa_item_key for row in rows])
    for row in rows:
        if row.processing_status == "depth_limit_reached":
            continue
        evidence = archives.get(row.oa_item_key)
        decision = screening.decision(row) if screening else None
        if row.processing_status == "skipped" and (row.matched_exclusion_keyword or "").startswith("manual:") and not (decision and decision.get("manual_override")):
            continue
        keyword = (f"title-plan:{decision['version']}:{decision['rule_id']}" if decision and decision["action"] == "skip" else None) if screening else next((word for word in keywords if word and word in row.title), None)
        if keyword:
            # An exclusion controls future retrieval; verified historical
            # originals retain their independently established state.
            if not _reuse_archive(row, data_root, evidence):
                row.processing_status = "skipped"
            row.matched_exclusion_keyword = keyword
            row.last_error = None
            row.failure_stage = None
            continue
        row.matched_exclusion_keyword = None
        if row.processing_status in {"skipped", "discovered", "processing"}:
            row.processing_status = "pending_download"
        if (
            row.processing_status in {"downloaded", "no_attachment"}
            and not _verified_archive_exists(row, data_root, evidence)
        ):
            row.processing_status = "download_failed"
            row.failure_stage = "local_verification"
            row.last_error = "verified archive file is missing"
        if row.processing_status in {"pending_download", "download_failed"}:
            _reuse_archive(row, data_root, evidence)
    if not prepare_download:
        session.flush()


def _archive_evidence(session: Session, keys: list[str]) -> dict:
    """Fetch just the fields needed for local presence checks in bounded batches."""
    archives = {}
    files = defaultdict(list)
    for offset in range(0, len(keys), 500):
        for item in session.execute(select(OAItem.oa_item_key, OAItem.archive_relpath,
                                           ArchivedFile.id, ArchivedFile.download_status,
                                           ArchivedFile.local_relpath, ArchivedFile.file_role)
                                    .outerjoin(ArchivedFile, ArchivedFile.oa_item_id == OAItem.id)
                                    .where(OAItem.oa_item_key.in_(keys[offset:offset+500]))):
            key = item.oa_item_key
            if item.id is not None:
                files[key].append(item)
            archives[key] = (item.archive_relpath, files[key])
    return archives


def reuse_existing_archive(session: Session, row: OAManifestItem, data_root: Path) -> bool:
    return _reuse_archive(row, data_root, _archive_evidence(session, [row.oa_item_key]).get(row.oa_item_key))


def _reuse_archive(row, data_root, evidence) -> bool:
    if not evidence or not evidence[0] or row.processing_status == "depth_limit_reached":
        return False
    archive_relpath, files = evidence
    if not files:
        if row.no_attachment_confirmed:
            row.processing_status = "no_attachment"
            row.last_error = None
            row.failure_stage = None
            return True
        return False
    if any(f.download_status != "verified" or not f.local_relpath or not (data_root / f.local_relpath).is_file() for f in files):
        return False
    row.archive_relpath = archive_relpath
    if any(f.file_role in ATTACHMENT_ROLES for f in files):
        row.processing_status = "downloaded"
    elif row.no_attachment_confirmed:
        row.processing_status = "no_attachment"
    else:
        return False
    row.last_error = None
    row.failure_stage = None
    return True


def verified_archive_exists(session: Session, row: OAManifestItem, data_root: Path) -> bool:
    return _verified_archive_exists(row, data_root, _archive_evidence(session, [row.oa_item_key]).get(row.oa_item_key))


def _verified_archive_exists(row, data_root, evidence) -> bool:
    if row.processing_status == "depth_limit_reached":
        return False
    if row.processing_status == "no_attachment" and row.no_attachment_confirmed:
        return True
    if not row.archive_relpath or not evidence:
        return False
    _, files = evidence
    return bool(files) and all(
        f.download_status == "verified" and f.local_relpath and (data_root / f.local_relpath).is_file()
        for f in files
    )


def archive_proxy(row: OAManifestItem) -> SimpleNamespace:
    """Shape expected by the existing read-only detail archiver."""
    return SimpleNamespace(
        oa_item_key=row.oa_item_key, workitem_id_text=row.workitem_id_text or "",
        title=row.title, sender=row.sender, created_at=row.initiated_at, completed_at=row.completed_at,
        category=None, oa_item_id=None, detail_url=None, archive_manifest_relpath=None,
        archive_status="processing", archived_at=None, last_error=None,
    )


def manifest_counts(session: Session) -> dict[str, int]:
    values = dict(session.execute(
        select(OAManifestItem.processing_status, func.count()).group_by(OAManifestItem.processing_status)
    ).all())
    total = sum(values.values())
    pending = values.get("discovered", 0) + values.get("pending_download", 0) + values.get("processing", 0)
    return {
        "local_manifest_count": total,
        "skipped": values.get("skipped", 0),
        "needs_download": total - values.get("skipped", 0),
        "downloaded": values.get("downloaded", 0),
        "no_attachment": values.get("no_attachment", 0),
        "download_failed": values.get("download_failed", 0),
        "auth_required": values.get("auth_required", 0),
        "pending": pending,
    }


def effective_exclusion_keywords(session: Session) -> tuple[str, ...]:
    """Return enabled title policies managed by the Web console."""
    from oa_knowledge.db.models import ExclusionPolicy
    values = [policy.pattern for policy in session.scalars(select(ExclusionPolicy).where(
        ExclusionPolicy.enabled.is_(True), ExclusionPolicy.action.in_(("skip", "metadata_only")), ExclusionPolicy.scope == "title",
    )).all()]
    return tuple(dict.fromkeys(value for value in values if value))


def export_manifest_csv(session: Session, data_root: Path) -> Path:
    destination = data_root / "runtime" / "reports" / "oa_manifest.csv"
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".csv.tmp")
    with temporary.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("事项ID", "标题", "发起人", "发起时间", "处理时间", "处理状态", "命中的排除关键词", "是否需要下载", "本地归档目录", "重试次数", "最后错误"))
        for row in session.scalars(select(OAManifestItem).order_by(OAManifestItem.list_page, OAManifestItem.id)):
            writer.writerow((
                row.workitem_id_text or row.oa_item_key, row.title, row.sender or "",
                row.initiated_at.isoformat(sep=" ") if row.initiated_at else "",
                row.completed_at.isoformat(sep=" ") if row.completed_at else row.completed_at_text or "", row.processing_status,
                row.matched_exclusion_keyword or "", "否" if row.processing_status == "skipped" else "是",
                row.archive_relpath or "", row.retry_count, row.last_error or "",
            ))
    temporary.replace(destination)
    return destination
