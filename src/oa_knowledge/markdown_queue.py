from __future__ import annotations
import json
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from oa_knowledge.config import Settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.models import ArchivedFile, MarkdownExport, MarkdownQueueControl, MarkdownTask, MarkdownTaskEvent, PipelineTask
from oa_knowledge.markdown_export.render import SCHEMA_VERSION
from oa_knowledge.source_roles import MARKDOWN_SOURCE_ROLES

# Kept for backward compatibility with callers importing the old names.
ATTACHMENT_ROLES = MARKDOWN_SOURCE_ROLES
PDF_CAMPAIGN_ROLES = MARKDOWN_SOURCE_ROLES
_TRANSFER_PAGE_SIZE = 250


def _legacy_transfer_rows(session):
    query = (select(MarkdownTask, ArchivedFile)
             .outerjoin(ArchivedFile, ArchivedFile.id == MarkdownTask.source_file_id)
             .where(MarkdownTask.status.in_(("queued", "running", "failed")))
             .order_by(MarkdownTask.id).limit(_TRANSFER_PAGE_SIZE))
    page = session.execute(query).all()
    while page:
        last_id = page[-1][0].id
        yield from page
        page = session.execute(query.where(MarkdownTask.id > last_id)).all()

def migrate_legacy_queue(engine) -> dict[str, int]:
    """Transfer queued attachments with supported engine requirements atomically."""
    from oa_knowledge.db.engine import begin_immediate
    from oa_knowledge.web.workflow_views import enqueue_local_retry

    counts = {"transferred": 0, "tasks_created": 0, "held": 0}
    with Session(engine) as session:
        begin_immediate(session)
        control = session.get(MarkdownQueueControl, 1)
        for task, source in _legacy_transfer_rows(session):
            if control and (control.pdf_mineru_paused if task.campaign == "pdf_mineru" else control.paused):
                counts["held"] += 1
                continue
            if (task.status != "queued" or task.requested_engine not in (None, "mineru")
                    or task.campaign not in ("standard", "pdf_mineru")
                    or (task.campaign == "pdf_mineru" and task.requested_engine != "mineru")
                    or source is None or source.file_role not in MARKDOWN_SOURCE_ROLES
                    or source.download_status != "verified" or not source.local_relpath):
                counts["held"] += 1
                continue
            try:
                with session.begin_nested():
                    result = enqueue_local_retry(session, source.oa_item_id)
                    delivery = session.get(PipelineTask, result["task_id"])
                    payload = json.loads(delivery.payload_json or "{}")
                    repair_files = payload.get("repair_file_ids")
                    if isinstance(repair_files, list) and source.id not in repair_files:
                        raise ValueError("Source outside the delivery repair scope")
                    if task.requested_engine:
                        if delivery.stage != "attachment_inventory" or delivery.status != "local_queued":
                            raise ValueError("Delivery already passed engine selection")
                        payload.setdefault("requested_engines", {})[str(source.id)] = task.requested_engine
                        delivery.payload_json = json.dumps(payload)
                    task.status = "transferred"
            except (ValueError, LookupError):
                counts["held"] += 1
                continue
            counts["transferred"] += 1
            counts["tasks_created"] += int(result["enqueued"])
        session.commit()
    return counts


def audit_handoff(engine, settings: Settings) -> dict:
    """Report the health of the archive→Markdown handoff (plan-0805-02 §4.4).

    Counts verified source files, Markdown task coverage, successful exports,
    pending/failed tasks, orphan exports (no backing ArchivedFile), and
    references whose on-disk file is missing.
    """
    with Session(engine) as session:
        verified_source_files = session.scalar(select(func.count()).select_from(ArchivedFile).where(
            ArchivedFile.file_role.in_(MARKDOWN_SOURCE_ROLES),
            ArchivedFile.download_status == "verified",
            ArchivedFile.local_relpath.is_not(None),
        ))
        legacy_counts = dict(session.execute(
            select(MarkdownTask.status, func.count()).group_by(MarkdownTask.status)
        ).all())
        delivery_counts = dict(session.execute(
            select(PipelineTask.status, func.count()).where(PipelineTask.queue_name == "markdown_delivery")
            .group_by(PipelineTask.status)
        ).all())
        markdown_success = session.scalar(
            select(func.count()).select_from(MarkdownExport).where(MarkdownExport.status == "success")
        ) or 0
        orphan_exports = session.scalar(select(func.count()).select_from(MarkdownExport)
            .outerjoin(ArchivedFile, ArchivedFile.id == MarkdownExport.source_file_id)
            .where(ArchivedFile.id.is_(None)))
        task_paths = (select(ArchivedFile.local_relpath, func.count()).select_from(MarkdownTask)
                      .outerjoin(ArchivedFile, ArchivedFile.id == MarkdownTask.source_file_id)
                      .group_by(ArchivedFile.local_relpath))
        export_paths = select(MarkdownExport.source_relpath, func.count()).group_by(MarkdownExport.source_relpath)
        missing_paths = 0
        for root, query in ((settings.data_root, task_paths), (settings.archive_root, export_paths)):
            for path, references in session.execute(query.execution_options(yield_per=250)):
                if not path or not (root / path).exists():
                    missing_paths += references
    return {
        "verified_source_files": verified_source_files,
        "markdown_tasks": sum(delivery_counts.values()),
        "queue_source": "pipeline",
        "legacy_markdown_tasks": {"total": sum(legacy_counts.values()),
                                 "pending": legacy_counts.get("queued", 0) + legacy_counts.get("running", 0),
                                 "failed": legacy_counts.get("failed", 0)},
        "markdown_success": markdown_success,
        "pending": sum(delivery_counts.get(state, 0) for state in ("queued", "local_queued", "running")),
        "failed": delivery_counts.get("failed", 0),
        "orphan_exports": orphan_exports,
        "missing_paths": missing_paths,
    }

def pdf_mineru_view(session: Session, settings: Settings) -> dict:
    successful_exports = (
        select(MarkdownExport.source_file_id, func.count().label("total"))
        .where(MarkdownExport.schema_version == SCHEMA_VERSION, MarkdownExport.status == "success",
               MarkdownExport.parse_engine == "mineru")
        .group_by(MarkdownExport.source_file_id).subquery()
    )
    files = (select(ArchivedFile.local_relpath, successful_exports.c.total)
             .outerjoin(successful_exports, successful_exports.c.source_file_id == ArchivedFile.id)
             .where(ArchivedFile.file_role.in_(PDF_CAMPAIGN_ROLES), ArchivedFile.download_status == "verified",
                    ArchivedFile.local_relpath.is_not(None)))
    pdf_count = success = 0
    for path, exports in session.execute(files.execution_options(yield_per=250)):
        if path and (settings.data_root / path).suffix.lower() == ".pdf":
            pdf_count += 1
            success += exports or 0
    statuses=dict(session.execute(select(MarkdownTask.status,func.count()).where(MarkdownTask.campaign=="pdf_mineru").group_by(MarkdownTask.status)).all())
    paused = session.scalar(select(MarkdownQueueControl.pdf_mineru_paused).where(MarkdownQueueControl.id == 1))
    return {"paused": bool(paused), "total": pdf_count, "queued": statuses.get("queued", 0),
            "running": statuses.get("running", 0), "succeeded": success, "failed": statuses.get("failed", 0),
            "skipped": max(pdf_count - sum(statuses.values()), 0)}

def queue_view(settings: Settings) -> dict:
    engine=create_db_engine(settings.database_path)
    try:
        with Session(engine) as s:
            statuses=dict(s.execute(select(MarkdownTask.status, func.count()).group_by(MarkdownTask.status)).all())
            events=s.scalars(select(MarkdownTaskEvent).order_by(MarkdownTaskEvent.id.desc()).limit(100)).all()
            return {"paused": bool(s.scalar(select(MarkdownQueueControl.paused).where(MarkdownQueueControl.id == 1))), "discovered": sum(statuses.values())-statuses.get("excluded",0), "queued": statuses.get("queued",0), "running": statuses.get("running",0), "succeeded": statuses.get("succeeded",0), "failed": statuses.get("failed",0), "excluded":statuses.get("excluded",0), "pdf_mineru":pdf_mineru_view(s,settings), "events":[{"id":e.id,"event_type":e.event_type,"level":e.level,"message":e.message,"created_at":e.created_at.isoformat() if e.created_at else None} for e in events]}
    finally: engine.dispose()
