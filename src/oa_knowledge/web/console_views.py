"""Console views for the product-aligned WebUI (plan-0807-1 §3-§10).

These wrap the existing read-only lifecycle/status functions and add the new
business-chain framing: 待办通知 / 已办归档 / Markdown 输出, plus a single
overview ``/api/dashboard``. Internal stage/status codes are localized here so
the frontend never has to display raw English codes (§11).
"""

from __future__ import annotations

import csv
import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from oa_knowledge.archive_paths import count_original_files, original_file_names
from oa_knowledge.config import Settings, load_settings, validate_feishu_runtime_config
from oa_knowledge.db.engine import managed_engine, create_db_engine, managed_session
from oa_knowledge.db.models import (
    ArchivedFile, ItemOccurrence, MarkdownExport, NotificationDelivery, OAItem, OAManifestItem, ParseArtifact,
    PipelineTask, SummaryVersion, SummaryJob,
)
from oa_knowledge.notifications.feishu_service import retry_pending_summary_delivery
from oa_knowledge.pending_cleanup import delivery_for_occurrence, perform_cleanup, cleanup_eligibility
from oa_knowledge.web.lifecycle_views import (
    pending_detail as lifecycle_pending_detail,
)
from oa_knowledge.web.provider_settings import provider_settings_view
from oa_knowledge.delivery_facts import delivery_facts_map, done_overview_facts
from oa_knowledge.web.simple_status import (
    _done_state,
    _done_simple_status_map,
    _latest_done_task_facts,
)
from oa_knowledge.web.status import dashboard_status, oa_activity_card

# ---------------------------------------------------------------------------
# Status localization (§11). Raw internal codes -> operator-facing Chinese.
# ---------------------------------------------------------------------------

STATUS_LABELS: dict[str, str] = {
    "scheduled_hourly": "定时扫描",
    "done_capture_and_archive": "抓取并归档已办",
    "attachment_inventory": "核对附件清单",
    "notify_feishu": "发送飞书",
    "auth_required": "OA 登录失效",
    "retry_wait": "等待重试",
    "unknown_outcome": "发送结果待确认",
    "partial": "部分完成",
    "discovered": "待扫描",
    "scanning": "正在扫描",
    "downloaded": "完整归档",
    "no_attachment": "确认无附件",
    "download_failed": "下载失败",
    "queued": "排队中",
    "running": "处理中",
    "completed": "已完成",
    "failed": "失败",
    "sent": "已发送",
    "cleaned": "已清理",
    "cleaning": "清理中",
    "pending_cleanup": "等待清理",
    "not_eligible": "不适用",
    "cleanup_failed": "清理失败",
    "exported": "已交付",
    "export_failed": "交付失败",
}


def localize(status: str | None) -> str:
    if status is None:
        return "未知"
    return STATUS_LABELS.get(status, status)


def _counts(session: Session, model, *conditions) -> int:
    return session.scalar(select(func.count()).select_from(model).where(*conditions)) or 0


def _summary_status(session: Session, occurrence: ItemOccurrence) -> str:
    version = session.scalar(select(SummaryVersion).where(
        SummaryVersion.logical_item_id == occurrence.logical_item_id,
        SummaryVersion.summary_kind == "pending",
    ).order_by(SummaryVersion.id.desc()).limit(1))
    job = session.scalar(select(SummaryJob).where(
        SummaryJob.logical_item_id == occurrence.logical_item_id,
        SummaryJob.summary_kind == "pending",
    ).order_by(SummaryJob.id.desc()).limit(1))
    return _summary_result(version, job)


def _summary_result(version, job) -> str:
    if job and (version is None or job.snapshot_id == version.snapshot_id and job.status == "failed"):
        return job.status
    return version.status if version else "pending"


# ---------------------------------------------------------------------------
# Dashboard / overview (§4)
# ---------------------------------------------------------------------------

def build_dashboard(settings: Settings, *, engine=None) -> dict:
    from oa_knowledge.web.schedule_views import schedule_status

    with managed_engine(settings, engine) as engine:
        with Session(engine) as session:
            base = dashboard_status(settings, session=session)
            schedule = schedule_status(settings, session=session)
            feishu_state = validate_feishu_runtime_config(settings)

            latest_delivery = select(NotificationDelivery.id).where(
                NotificationDelivery.logical_item_id == ItemOccurrence.logical_item_id,
                NotificationDelivery.channel == "feishu",
                NotificationDelivery.notification_type == "pending_summary",
            ).order_by(NotificationDelivery.id.desc()).limit(1).correlate(ItemOccurrence).scalar_subquery()
            feishu_sent, feishu_failed, cleanup_failed, awaiting_cleanup = session.execute(select(
                func.count().filter(NotificationDelivery.status == "sent"),
                func.count().filter(NotificationDelivery.status.in_(("failed", "rejected", "misconfigured"))),
                func.count().filter(ItemOccurrence.cleanup_status == "cleanup_failed"),
                func.count().filter(or_(ItemOccurrence.cleanup_status.is_(None),
                                        ItemOccurrence.cleanup_status.in_(("not_eligible", "pending_cleanup")))),
            ).select_from(ItemOccurrence).outerjoin(NotificationDelivery, NotificationDelivery.id == latest_delivery).where(
                ItemOccurrence.channel == "pending",
                ItemOccurrence.occurrence_status == "active",
            )).one()

            metrics = _done_list_metrics(settings, session)
            download_failed = _counts(session, OAManifestItem, OAManifestItem.processing_status == "download_failed")

            total = _counts(session, MarkdownExport)
            # The conversion pipeline records a delivered Markdown file with status
            # "success" (see markdown_export/service.py); "exported" is only the
            # display label for that terminal state, never a stored status value.
            exported = _counts(session, MarkdownExport, MarkdownExport.status == "success")
            md_failed = _counts(session, MarkdownExport, MarkdownExport.status == "failed")
            md_pending = _counts(session, MarkdownExport, MarkdownExport.status == "pending")

            storage = base.get("storage", {})
            attention = _attention_list(
                settings, base, schedule, feishu_state, feishu_failed, cleanup_failed,
                storage.get("used_percent", 0),
            )

            pending_scan = schedule.get("last_job") or {}
            next_scan = schedule.get("next_run_at")

            return {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "pending_notification": {
                    "status": "normal" if not (feishu_failed or cleanup_failed) else "abnormal",
                    "last_scan_at": pending_scan.get("finished_at"),
                    "next_scan_at": next_scan,
                    "feishu_success": feishu_sent,
                    "feishu_failed": feishu_failed,
                    "awaiting_cleanup": awaiting_cleanup,
                    "cleanup_failed": cleanup_failed,
                },
                "done_archive": {
                    "status": "normal" if download_failed == 0 else "abnormal",
                    "oa_done_total": metrics.get("oa_done_total", 0),
                    "downloaded_items": metrics.get("downloaded_items", 0),
                    "verified_attachments": metrics.get("verified_attachments", 0),
                    "download_failed": download_failed,
                },
                "markdown_delivery": {
                    "status": "normal" if md_failed == 0 else "abnormal",
                    "markdown_total": total,
                    "exported": exported,
                    "pending": md_pending,
                    "failed": md_failed,
                    "source_dir": str(settings.markdown_root),
                    "source_dir_exists": settings.markdown_root.exists(),
                    "source_dir_writable": os.access(settings.markdown_root, os.W_OK),
                },
                "oa_activity": oa_activity_card(base, schedule),
                "needs_attention": attention,
            }


def _attention_list(
    settings: Settings, base: dict, schedule: dict, feishu_state: str,
    feishu_failed: int, cleanup_failed: int, used_percent: float,
) -> list[dict]:
    items: list[dict] = []
    if base.get("oa_auth", {}).get("status") == "auth_required":
        items.append({"code": "oa_login", "label": "OA 登录失效", "severity": "error", "jump": "maintenance"})
    if base.get("worker") is None:
        items.append({"code": "worker_stopped", "label": "Worker 已停止", "severity": "error", "jump": "maintenance"})
    if not schedule.get("enabled", True):
        items.append({"code": "timer_disabled", "label": "定时器未启用", "severity": "warning", "jump": "maintenance"})
    if feishu_state in {"missing_webhook", "missing_secret", "invalid_webhook"}:
        items.append({"code": "feishu_not_configured", "label": "飞书未配置", "severity": "warning", "jump": "settings"})
    if feishu_failed:
        items.append({"code": "feishu_failed", "label": f"{feishu_failed} 条飞书发送失败", "severity": "error", "jump": "pending"})
    if cleanup_failed:
        items.append({"code": "cleanup_failed", "label": f"{cleanup_failed} 条待办清理失败", "severity": "warning", "jump": "pending"})
    if used_percent and used_percent >= 90:
        items.append({"code": "disk_space", "label": f"磁盘空间不足（已用 {used_percent}%）", "severity": "error", "jump": "maintenance"})
    return items


# ---------------------------------------------------------------------------
# Pending notifications (§5)
# ---------------------------------------------------------------------------

_PENDING_FILTERS: dict[str, set[str]] = {
    "processing": {"active"},
    "summary_failed": {"failed"},
    "feishu_failed": {"failed", "rejected", "misconfigured"},
    "awaiting_cleanup": {"active", "cleaned"},
    "cleanup_failed": {"cleanup_failed"},
    "recent_success": {"cleaned"},
}


def pending_notifications_list(settings: Settings, filter_kind: str | None = None, *, page: int = 1, page_size: int = 50, query: str | None = None, engine=None) -> dict:
    with managed_session(settings, engine) as session:
        stmt = select(ItemOccurrence).where(ItemOccurrence.channel == "pending")
        if filter_kind in {"processing", "summary_failed", "feishu_failed", "awaiting_cleanup", "cleanup_failed"}:
            stmt = stmt.where(ItemOccurrence.occurrence_status == "active")
        elif filter_kind == "recent_success":
            stmt = stmt.where(ItemOccurrence.occurrence_status == "cleaned")
        if query:
            pattern = f"%{query.strip()}%"
            stmt = stmt.where(ItemOccurrence.title.ilike(pattern) | ItemOccurrence.sender.ilike(pattern) | ItemOccurrence.current_node.ilike(pattern))
        delivery_status = select(NotificationDelivery.status).where(
            NotificationDelivery.logical_item_id == ItemOccurrence.logical_item_id,
            NotificationDelivery.channel == "feishu",
            NotificationDelivery.notification_type == "pending_summary",
        ).order_by(NotificationDelivery.id.desc()).limit(1).scalar_subquery()
        delivery_status = func.coalesce(delivery_status, "pending")
        summary_status = case(
            (SummaryVersion.id.is_(None), func.coalesce(SummaryJob.status, "pending")),
            ((SummaryJob.status == "failed") & SummaryJob.snapshot_id.is_not_distinct_from(SummaryVersion.snapshot_id), "failed"),
            else_=SummaryVersion.status,
        )
        cleanup_status = func.coalesce(ItemOccurrence.cleanup_status, "not_eligible")
        filters = {
            "processing": delivery_status.not_in(("sent", "failed", "unknown", "unknown_outcome")),
            "summary_failed": summary_status == "failed",
            "feishu_failed": delivery_status.in_(("failed", "rejected", "misconfigured")),
            "feishu_unknown": delivery_status.in_(("unknown", "unknown_outcome")),
            "awaiting_cleanup": (delivery_status == "sent") & cleanup_status.not_in(("cleaned", "cleaning")),
            "cleanup_failed": cleanup_status == "cleanup_failed",
            "recent_success": cleanup_status == "cleaned",
        }
        if filter_kind in filters:
            stmt = stmt.where(filters[filter_kind])
        count_source = stmt
        for model in (SummaryVersion, SummaryJob):
            latest = select(model.id).where(
                model.logical_item_id == ItemOccurrence.logical_item_id, model.summary_kind == "pending",
            ).order_by(model.id.desc()).limit(1).correlate(ItemOccurrence).scalar_subquery()
            stmt = stmt.outerjoin(model, model.id == latest)
        if filter_kind == "summary_failed":
            count_source = stmt
        total = session.scalar(count_source.with_only_columns(func.count(), maintain_column_froms=True))
        stmt = stmt.add_columns(delivery_status, summary_status).offset((page - 1) * page_size).limit(page_size)
        rows = session.execute(stmt.order_by(
            ItemOccurrence.received_at.desc(), ItemOccurrence.id
        )).all()
        items = []
        for row, delivery, summary in rows:
            cleaned = row.cleanup_status == "cleaned" or row.occurrence_status == "cleaned"
            items.append({
                "id": row.id,
                "logical_item_id": row.logical_item_id,
                "occurrence_key": row.occurrence_key,
                "title": None if cleaned else row.title,
                "sender": None if cleaned else row.sender,
                "current_node": None if cleaned else row.current_node,
                "received_at": row.received_at.isoformat() if row.received_at else None,
                "last_seen_at": row.last_seen_at.isoformat() if row.last_seen_at else None,
                "summary_status": summary,
                "feishu_status": delivery or "pending",
                "cleanup_status": row.cleanup_status or "not_eligible",
                "occurrence_status": row.occurrence_status,
                "cleaned_at": row.cleaned_at.isoformat() if row.cleaned_at else None,
                "notify_fingerprint": row.notify_fingerprint,
                "allow_renotify": row.allow_renotify,
            })
        return {"items": items, "total": total, "page": page, "page_size": page_size}


def pending_notification_detail(settings: Settings, occurrence_id: int, *, engine=None) -> dict:
    detail = lifecycle_pending_detail(settings, occurrence_id, engine=engine)
    with managed_engine(settings, engine) as engine:
        with Session(engine) as session:
            occurrence = session.get(ItemOccurrence, occurrence_id)
            if occurrence is not None:
                delivery = delivery_for_occurrence(session, occurrence)
                delivery_status = delivery.status if delivery is not None else "pending"
                detail["cleanup_status"] = occurrence.cleanup_status or "not_eligible"
                detail["cleaned_at"] = occurrence.cleaned_at.isoformat() if occurrence.cleaned_at else None
                detail["notify_fingerprint"] = occurrence.notify_fingerprint
                detail["allow_renotify"] = occurrence.allow_renotify
                detail["discovery_hash"] = occurrence.discovery_hash
                detail["occurrence_status"] = occurrence.occurrence_status
                detail["feishu_status"] = delivery_status
                detail["delivery_id"] = delivery.id if delivery else None
                detail["can_retry_delivery"] = delivery_status == "failed"
                detail["requires_delivery_reconciliation"] = delivery_status in {"unknown", "unknown_outcome"}
                detail["can_retry_summary"] = occurrence.occurrence_status == "active" and occurrence.cleanup_status not in {"cleaned", "cleaning"} and _summary_status(session, occurrence) == "failed" and delivery_status not in {"sent", "unknown", "unknown_outcome"}
                detail["can_cleanup"], detail["cleanup_reason"] = cleanup_eligibility(
                    occurrence, delivery, settings, datetime.now(timezone.utc), retry_failed=True,
                )
                detail["oa_gone_at"] = occurrence.oa_gone_at.isoformat() if occurrence.oa_gone_at else None
                detail["stages"] = _pending_pipeline_stages(session, occurrence, detail)
                if occurrence.cleanup_status == "cleaned" or occurrence.occurrence_status == "cleaned":
                    detail.update(title=None, sender=None, current_node=None, snapshot=None,
                                  evidence_files=[], attachments=[], ollama_summary=None,
                                  can_retry_summary=False, can_retry_delivery=False, can_cleanup=False)
    return detail


_PENDING_STAGE_ORDER = {
    "detail_sync": 0,
    "pending_parse": 1,
    "pending_summary": 2,
    "notify_feishu": 3,
}


def _pending_pipeline_stages(
    session: Session,
    occurrence: ItemOccurrence,
    detail: dict,
) -> dict[str, str]:
    tasks = list(session.scalars(select(PipelineTask).where(
        PipelineTask.queue_name == "realtime_pending",
        PipelineTask.logical_item_id == occurrence.logical_item_id,
        PipelineTask.stage.in_(tuple(_PENDING_STAGE_ORDER)),
    )))
    status_rank = {"running": 0, "queued": 1, "failed": 2, "completed": 3}
    tasks.sort(key=lambda row: (status_rank.get(row.status, 4), -row.id))
    task = tasks[0] if tasks else None

    def state(target: int) -> str:
        if task is None:
            return "pending"
        current = _PENDING_STAGE_ORDER.get(task.stage, -1)
        if current > target or (current == target and task.status == "completed"):
            return "done"
        if current < target:
            return "pending"
        if task.status == "running":
            return "running"
        if task.status == "failed":
            return "review" if not task.recoverable else "failed"
        return "pending"

    download = "done" if detail.get("snapshot") is not None or (task and _PENDING_STAGE_ORDER.get(task.stage, -1) > 0) else state(0)
    markdown = "done" if detail.get("ollama_summary_status") == "current" or (task and _PENDING_STAGE_ORDER.get(task.stage, -1) > 1) else state(1)
    summary = "done" if detail.get("ollama_summary_status") == "current" else state(2)
    delivery = detail.get("feishu_status")
    if delivery == "sent":
        feishu = "done"
    elif delivery in {"failed", "rejected", "misconfigured"}:
        feishu = "failed"
    elif delivery in {"unknown", "unknown_outcome"}:
        feishu = "review"
    else:
        feishu = state(3)
    cleanup_status = detail.get("cleanup_status")
    cleanup = (
        "done" if cleanup_status == "cleaned"
        else "failed" if cleanup_status == "cleanup_failed"
        else "pending"
    )
    return {
        "discovery": "done",
        "download": download,
        "markdown": markdown,
        "summary": summary,
        "feishu": feishu,
        "cleanup": cleanup,
    }


def retry_pending_summary(settings: Settings, occurrence_id: int, *, engine=None) -> dict:
    with managed_engine(settings, engine) as engine:
        with Session(engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            occurrence = session.get(ItemOccurrence, occurrence_id)
            if occurrence is None or occurrence.logical_item_id is None:
                raise LookupError("pending occurrence not found")
            delivery = delivery_for_occurrence(session, occurrence)
            if occurrence.channel != "pending" or occurrence.occurrence_status != "active" or occurrence.cleanup_status in {"cleaned", "cleaning"}:
                raise ValueError("已清理或已结束的待办不能重新生成摘要")
            if delivery and delivery.status in {"sent", "unknown", "unknown_outcome"}:
                raise ValueError("投递已成功或结果待核对，不能通过重试摘要重复通知")
            active = session.scalar(select(PipelineTask).where(
                PipelineTask.queue_name == "realtime_pending",
                PipelineTask.logical_item_key == str(occurrence.logical_item_id),
                PipelineTask.status.in_(("queued", "running")),
            ).order_by(PipelineTask.id.desc()).limit(1))
            if active:
                return {"task_id": active.id, "stage": active.stage, "status": active.status}
            if _summary_status(session, occurrence) != "failed":
                raise ValueError("只有失败的摘要可以重试")
            from uuid import uuid4
            task = PipelineTask(queue_name="realtime_pending", priority=0,
                logical_item_key=str(occurrence.logical_item_id), logical_item_id=occurrence.logical_item_id,
                stage="pending_summary", idempotency_key=f"retry-summary:{occurrence.id}:{uuid4().hex}",
                payload_json=__import__("json").dumps({"occurrence_id": occurrence_id, "force": True}))
            session.add(task); session.commit()
            return {"task_id": task.id, "stage": task.stage, "status": task.status}


def retry_pending_delivery(settings: Settings, occurrence_id: int, *, engine=None) -> dict:
    with managed_engine(settings, engine) as engine:
        with Session(engine) as session:
            occurrence = session.get(ItemOccurrence, occurrence_id)
            if occurrence is None or occurrence.logical_item_id is None:
                raise LookupError("pending occurrence not found")
            delivery = session.scalar(select(NotificationDelivery).where(
                NotificationDelivery.logical_item_id == occurrence.logical_item_id,
                NotificationDelivery.channel == "feishu",
                NotificationDelivery.notification_type == "pending_summary",
            ).order_by(NotificationDelivery.id.desc()).limit(1))
            if delivery is None:
                raise LookupError("no delivery to retry")
            if delivery.status != "failed":
                raise ValueError(f"delivery retry requires confirmed failure: {delivery.status}")
            result = retry_pending_summary_delivery(engine, settings, delivery.id)
            return {"delivery_id": delivery.id, "status": result.status}


def cleanup_pending(settings: Settings, occurrence_id: int, *, force: bool = False, engine=None) -> dict:
    with managed_engine(settings, engine) as engine:
        with Session(engine) as session:
            occurrence = session.get(ItemOccurrence, occurrence_id)
            if occurrence is None or occurrence.channel != "pending":
                raise LookupError("pending occurrence not found")
            if force and not settings.pending_cleanup.allow_force_cleanup:
                raise ValueError("force cleanup is disabled")
            now = datetime.now(timezone.utc)
            result = perform_cleanup(session, occurrence, settings, now, force=force, retry_failed=True)
            session.commit()
            return result


def reconcile_pending_delivery(settings: Settings, occurrence_id: int, *, delivery_id: int, outcome: str, confirmed: bool, engine=None) -> dict:
    """Record the operator's observation locally; never send or clean implicitly."""
    if confirmed is not True or outcome not in {"sent", "failed"}:
        raise ValueError("请先在飞书核对投递结果并明确确认")
    from oa_knowledge.db.models import PipelineEvent
    import json
    with managed_engine(settings, engine) as engine:
        with Session(engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            occurrence = session.get(ItemOccurrence, occurrence_id)
            if occurrence is None or occurrence.channel != "pending":
                raise LookupError("待办记录不存在")
            delivery = delivery_for_occurrence(session, occurrence)
            if not delivery or delivery.id != delivery_id or delivery.status not in {"unknown", "unknown_outcome"}:
                raise ValueError("投递记录已变化，请刷新后重新核对")
            delivery.status = outcome
            delivery.error_code = "MANUAL_CONFIRMED_SENT" if outcome == "sent" else "MANUAL_CONFIRMED_FAILED"
            delivery.last_error = "用户已在飞书核对投递结果"
            delivery.next_retry_at = None
            if outcome == "sent":
                delivery.sent_at = datetime.now(timezone.utc)
            task_id = session.scalar(select(PipelineTask.id).where(
                PipelineTask.queue_name == "realtime_pending",
                PipelineTask.logical_item_key == str(occurrence.logical_item_id),
            ).order_by(PipelineTask.id.desc()).limit(1))
            if task_id is not None:
                session.add(PipelineEvent(task_id=task_id, event_type="manual_delivery_reconciliation", stage="notify_feishu", status=outcome,
                    details_json=json.dumps({"delivery_id": delivery_id, "occurrence_id": occurrence_id})))
            session.commit()
            return {"delivery_id": delivery_id, "status": outcome}


def sync_pending_occurrence(settings: Settings, occurrence_id: int, *, engine=None) -> dict:
    """Enqueue an on-demand OA re-sync for one cleaned Pending occurrence.

    Refreshes only the display columns (title/sender/current_node/deadline) from
    OA without re-capturing or re-notifying (plan-0807-1 §sync). Returns the
    enqueued task id; an already-queued request returns the existing task id.
    """
    from oa_knowledge.production_pipeline import ProductionQueue

    with managed_engine(settings, engine) as engine:
        with Session(engine) as session:
            occurrence = session.get(ItemOccurrence, occurrence_id)
            if occurrence is None or occurrence.channel != "pending":
                raise LookupError("pending occurrence not found")
            logical_item_id = occurrence.logical_item_id
            if logical_item_id is None:
                raise LookupError("pending occurrence has no logical item")
        queue = ProductionQueue(engine)
        idem = f"oa-resync:{occurrence_id}:{int(datetime.now(timezone.utc).timestamp())}"
        task_id = queue.enqueue(
            "realtime_pending", str(logical_item_id), "oa_resync", idem,
            payload={"occurrence_id": occurrence_id},
        )
        return {"task_id": task_id, "stage": "oa_resync", "status": "queued"}


def cleanup_eligible_pending(settings: Settings, *, engine=None) -> dict:
    with managed_engine(settings, engine) as engine:
        with Session(engine) as session:
            now = datetime.now(timezone.utc)
            rows = session.scalars(select(ItemOccurrence).where(
                ItemOccurrence.channel == "pending",
                ItemOccurrence.occurrence_status == "active",
            )).all()
            cleaned = 0
            for occurrence in rows:
                delivery = delivery_for_occurrence(session, occurrence)
                eligible, _ = cleanup_eligibility(occurrence, delivery, settings, now)
                if eligible:
                    perform_cleanup(session, occurrence, settings, now)
                    cleaned += 1
            session.commit()
            return {"cleaned": cleaned}


# ---------------------------------------------------------------------------
# Done archives (§7) — split archive / markdown / handoff statuses
# ---------------------------------------------------------------------------

_ARCHIVE_STATUS_MAP = {
    "discovered": "待扫描", "scanning": "正在下载", "downloaded": "完整归档",
    "no_attachment": "确认无附件", "partial": "部分缺失", "download_failed": "下载失败",
}


def _done_query(query, attachment_review, ids=None):
    statement = select(OAManifestItem, OAItem).outerjoin(
        OAItem, OAItem.oa_item_key == OAManifestItem.oa_item_key,
    )
    if query:
        pattern = f"%{query.strip()}%"
        statement = statement.where(OAManifestItem.title.ilike(pattern) | OAManifestItem.sender.ilike(pattern))
    if attachment_review == "no_attachment":
        statement = statement.where(OAManifestItem.processing_status == "no_attachment")
    if ids is not None:
        # Large workspaces can exceed SQLite's bound-variable limit.
        included = func.json_each(json.dumps(ids)).table_valued("value")
        statement = statement.where(OAManifestItem.id.in_(select(included.c.value)))
    return statement


def done_archives_list(
    settings: Settings, *, page: int = 1, page_size: int = 100,
    query: str | None = None, archive_status: str | None = None,
    markdown_status: str | None = None, handoff_status: str | None = None,
    simple_status: str | None = None,
    attachment_review: str | None = None,
    engine=None,
) -> dict:
    with managed_session(settings, engine) as session:
        all_facts = status_map = candidate_ids = None
        if simple_status or markdown_status or handoff_status:
            # Apply all derived filters before pagination. Reuse projections for
            # the visible page, without loading every attachment and parser job.
            manifests = session.execute(select(
                OAManifestItem.id, OAManifestItem.oa_item_key, OAManifestItem.processing_status,
                OAManifestItem.matched_exclusion_keyword,
            )).all()
            archives, all_facts = done_overview_facts(session)
            status_map = _done_simple_status_map(
                session, items=archives, facts=all_facts, manifests=manifests,
                task_facts=_latest_done_task_facts(session),
            )
            by_key = {item.oa_item_key: all_facts[item.id] for item in archives}
            candidate_ids = []
            for manifest in manifests:
                if simple_status and status_map[manifest.id][0] != simple_status:
                    continue
                if markdown_status or handoff_status:
                    md = _markdown_state(manifest, by_key.get(manifest.oa_item_key))
                    if markdown_status and md["label"] != markdown_status:
                        continue
                    if handoff_status and _handoff_status_for_item(settings, md)["label"] != handoff_status:
                        continue
                candidate_ids.append(manifest.id)
        stmt = _done_query(query, attachment_review, candidate_ids)
        if archive_status:
            label = case(_ARCHIVE_STATUS_MAP, value=OAManifestItem.processing_status, else_=OAManifestItem.processing_status)
            stmt = stmt.where(label == archive_status)
        total = session.scalar(stmt.with_only_columns(func.count(OAManifestItem.id))) or 0
        rows = session.execute(stmt.order_by(
            OAManifestItem.list_page, OAManifestItem.list_ordinal, OAManifestItem.id,
        ).offset((page - 1) * page_size).limit(page_size)).all()
        archives = [item for _, item in rows if item is not None]
        page_manifests = [manifest for manifest, _ in rows]
        facts = all_facts if all_facts is not None else delivery_facts_map(session, archives)
        if status_map is None:
            status_map = _done_simple_status_map(session, items=archives, facts=facts, manifests=page_manifests)
        tasks = {}
        if page_manifests:
            for task in session.execute(select(
                PipelineTask.id, PipelineTask.logical_item_key, PipelineTask.stage, PipelineTask.status,
                PipelineTask.recoverable,
            ).where(
                PipelineTask.logical_item_key.in_([manifest.oa_item_key for manifest in page_manifests]),
                PipelineTask.stage.in_(tuple(_DONE_STAGE_ORDER)),
            )):
                tasks.setdefault(task.logical_item_key, []).append(task)

        items = []
        for manifest, archived in rows:
            evidence = facts.get(archived.id) if archived else None
            md = _markdown_state(manifest, evidence)
            stages = _done_pipeline_stages(
                session, manifest, archived, md, tasks=tasks.get(manifest.oa_item_key, []),
            )
            state, label, reason = status_map[manifest.id]
            relpath = manifest.archive_relpath or (archived.archive_relpath if archived else None)
            names = original_file_names(settings.data_root, relpath)
            processing = manifest.processing_status
            items.append({
                "id": manifest.id, "item_id": manifest.workitem_id_text, "title": manifest.title,
                "sender": manifest.sender,
                "initiated_at": manifest.initiated_at.isoformat() if manifest.initiated_at else None,
                "completed_at": manifest.completed_at.isoformat() if manifest.completed_at else None,
                "completed_at_text": manifest.completed_at_text,
                "pipeline_status": processing, "no_attachment_confirmed": manifest.no_attachment_confirmed,
                "archive_relpath": relpath, "attachment_names": names,
                "file_count": 0 if processing == "no_attachment" else len(names) if relpath else None,
                "attachment_review_label": "0（待人工复核）" if processing == "no_attachment" else None,
                "archive_status_label": _ARCHIVE_STATUS_MAP.get(processing, processing),
                "markdown": md, "handoff": _handoff_status_for_item(settings, md), "stages": stages,
                "local_dir": str(settings.archive_root / manifest.archive_relpath) if manifest.archive_relpath else None,
                "simple_status": state, "simple_status_label": label,
                "delivery": evidence, "attention_reason": reason,
                "updated_at": manifest.last_synced_at.isoformat() if manifest.last_synced_at else None,
            })
        metrics = _done_list_metrics(settings, session)
        return {
            "items": items, "total": total, "page": page, "page_size": page_size, "metrics": metrics,
            "lifecycle_pilot_status": "validated" if metrics["oa_done_total"] else "waiting_for_user_completion",
        }


def _csv_safe(value: object | None) -> str:
    """Neutralize spreadsheet formulas while retaining the visible OA text."""
    text = "" if value is None else str(value)
    return f"'{text}" if text.startswith(("=", "+", "-", "@")) else text


def export_done_archives_csv(
    settings: Settings, *, query: str | None = None,
    simple_status: str | None = None, attachment_review: str | None = None, engine=None) -> bytes:
    """Export every Done row matching the current user-visible filters."""
    with managed_engine(settings, engine) as engine:
        with Session(engine) as session:
            status_map = _done_simple_status_map(session)
            ids = [mid for mid, (state, _, _) in status_map.items() if state == simple_status] if simple_status else None
            stmt = _done_query(query, attachment_review, ids)
            rows = session.execute(stmt.order_by(
                OAManifestItem.list_page, OAManifestItem.list_ordinal, OAManifestItem.id,
            )).all()

            output = io.StringIO(newline="")
            writer = csv.writer(output)
            writer.writerow(("事项 ID", "标题", "发起人", "发起时间", "完成时间", "附件数量", "状态", "最近同步时间"))
            for manifest, item in rows:
                archive_relpath = manifest.archive_relpath or (item.archive_relpath if item else None)
                file_count = (
                    0 if manifest.processing_status == "no_attachment"
                    else count_original_files(settings.data_root, archive_relpath) if archive_relpath else ""
                )
                _state, simple_label, _reason = status_map[manifest.id]
                visible_status = "确认无附件" if manifest.processing_status == "no_attachment" else simple_label
                writer.writerow(tuple(_csv_safe(value) for value in (
                    manifest.workitem_id_text,
                    manifest.title,
                    manifest.sender,
                    manifest.initiated_at.isoformat() if manifest.initiated_at else None,
                    manifest.completed_at.isoformat() if manifest.completed_at else manifest.completed_at_text,
                    file_count,
                    visible_status,
                    manifest.last_synced_at.isoformat() if manifest.last_synced_at else None,
                )))
            return ("\ufeff" + output.getvalue()).encode("utf-8")


def _done_list_metrics(settings: Settings, session: Session) -> dict:
    oa_done_total = _counts(session, OAManifestItem)
    downloaded_items = session.scalar(
        select(func.count(func.distinct(OAManifestItem.id))).select_from(OAManifestItem)
        .join(OAItem, OAItem.oa_item_key == OAManifestItem.oa_item_key)
        .where(OAManifestItem.processing_status == "downloaded")
    ) or 0
    archive_paths = session.execute(
        select(OAManifestItem.archive_relpath, OAItem.archive_relpath)
        .join(OAItem, OAItem.oa_item_key == OAManifestItem.oa_item_key, isouter=True)
    ).all()
    verified_attachments = sum(
        count_original_files(settings.data_root, archive_path)
        for archive_path in {manifest_path or item_path for manifest_path, item_path in archive_paths}
        if archive_path
    )
    return {
        "oa_done_total": oa_done_total,
        "downloaded_items": downloaded_items,
        "verified_attachments": verified_attachments,
    }


def _simple_done_state(
    session: Session, manifest: OAManifestItem | None, archived: OAItem | None, markdown: dict,
) -> dict[str, str | None]:
    """为单个已办事项计算简化状态（spec §4.1）。"""
    processing_status = manifest.processing_status if manifest is not None else "discovered"
    facts = delivery_facts_map(session, [archived])[archived.id] if archived else {}
    tasks = _latest_done_task_facts(session, [manifest.oa_item_key]).get(manifest.oa_item_key, {}) if manifest else {}
    state, label, reason = _done_state(processing_status, facts, tasks)
    return {"state": state, "label": label, "reason": reason}


_DONE_STAGE_ORDER = {
    "done_capture_and_archive": 0,
    "archive_verify": 1,
    "attachment_inventory": 2,
    "parse": 3,
    "source_publish": 4,
    "classify": 5,
    "index_publish": 6,
}


def _task_stage_state(task: PipelineTask | None, target: int) -> str:
    if task is None:
        return "pending"
    current = _DONE_STAGE_ORDER.get(task.stage, -1)
    if current > target or (current == target and task.status == "completed"):
        return "done"
    if current < target:
        return "pending"
    if task.status == "running":
        return "running"
    if task.status == "failed":
        return "review" if not task.recoverable else "failed"
    return "pending"


def _done_pipeline_stages(
    session: Session,
    manifest: OAManifestItem | None,
    archived: OAItem | None,
    markdown: dict,
    *, tasks=None,
) -> dict[str, str]:
    if manifest and manifest.processing_status == "depth_limit_reached":
        return {"discovery": "done", "download": "review", "verification": "review",
                "markdown": "pending", "classification": "pending", "publication": "pending"}
    if manifest and (manifest.processing_status == "skipped" or manifest.matched_exclusion_keyword):
        return {"discovery": "done", **{stage: "skipped" for stage in
                ("download", "verification", "markdown", "classification", "publication")}}
    if tasks is None:
        tasks = session.scalars(select(PipelineTask).where(
            PipelineTask.logical_item_key == (manifest.oa_item_key if manifest else ""),
            PipelineTask.stage.in_(tuple(_DONE_STAGE_ORDER)),
        ))
    status_rank = {"running": 0, "queued": 1, "local_queued": 1}
    task = min(tasks, key=lambda row: (status_rank.get(row.status, 2), -row.id), default=None)
    manifest_status = manifest.processing_status if manifest else "discovered"
    if manifest_status in {"downloaded", "no_attachment"}:
        download = "done"
    elif manifest_status == "scanning":
        download = "running"
    elif manifest_status in {"partial", "download_failed"}:
        download = "failed"
    else:
        download = _task_stage_state(task, 0)
    verification = (
        "done" if manifest_status in {"downloaded", "no_attachment"}
        else "failed" if manifest_status in {"partial", "download_failed"}
        else _task_stage_state(task, 1)
    )
    task_index = _DONE_STAGE_ORDER.get(task.stage, -1) if task else -1
    if task and task_index > 4:
        markdown_state = "done"
    elif task and task_index in {3, 4}:
        markdown_state = _task_stage_state(task, task_index)
    elif markdown["status"] == "success":
        markdown_state = "done"
    elif markdown["status"] == "failed":
        markdown_state = "failed"
    else:
        markdown_state = "pending"

    classification = _task_stage_state(task, 5)
    publication = _task_stage_state(task, 6)
    return {
        "discovery": "done" if manifest is not None else "pending",
        "download": download,
        "verification": verification,
        "markdown": markdown_state,
        "classification": classification,
        "publication": publication,
    }


def _markdown_status_for_item(session: Session, it: dict, manifest: OAManifestItem | None) -> dict:
    if manifest is None or manifest.processing_status == "skipped" or manifest.matched_exclusion_keyword:
        return _markdown_state(manifest, None)
    archived = session.scalar(select(OAItem).where(OAItem.oa_item_key == manifest.oa_item_key))
    facts = delivery_facts_map(session, [archived])[archived.id] if archived else None
    return _markdown_state(manifest, facts)


def _markdown_state(manifest, facts) -> dict:
    if manifest and manifest.processing_status == "depth_limit_reached":
        return {"label": "需人工复核", "status": "needs_review"}
    if manifest and (manifest.processing_status == "skipped" or manifest.matched_exclusion_keyword):
        return {"label": "已排除", "status": "excluded"}
    if facts:
        if facts["status"] == "excluded":
            return {"label": "已排除", "status": "excluded"}
        if facts["failed"]:
            return {"label": "转换失败", "status": "failed"}
        if facts["expected"] and facts["successful"] == facts["expected"]:
            return {"label": "转换成功", "status": "success"}
        if facts["status"] == "working":
            return {"label": "转换中", "status": "running"}
        if facts["successful"] or facts["unsupported"]:
            return {"label": "部分转换", "status": "partial"}
    return {"label": "待转换", "status": "pending"}


def _handoff_status_for_item(settings: Settings, md: dict) -> dict:
    if md["status"] == "excluded":
        return {"label": "已排除", "status": "excluded"}
    # A successfully converted Markdown file (status "success") is published to
    # markdown_root, so it counts as delivered. "exported" is the display label
    # only.
    if md["status"] != "success":
        return {"label": "待交付", "status": "pending"}
    if not settings.markdown_root.exists():
        return {"label": "来源目录不可用", "status": "unavailable"}
    return {"label": "已交付", "status": "exported"}


# ---------------------------------------------------------------------------
# Markdown outputs (§8)
# ---------------------------------------------------------------------------

def markdown_outputs_list(
    settings: Settings, *, page: int = 1, page_size: int = 50, query: str | None = None, status: str | None = None,
    category: str | None = None, issuer: str | None = None, engine=None,
) -> dict:
    with managed_session(settings, engine) as session:
        from oa_knowledge.source_library import attachment_only_library
        attachments_only = attachment_only_library(session)
        condition = MarkdownExport.document_kind != 'item_index' if attachments_only else True
        total = session.scalar(select(func.count()).select_from(MarkdownExport).where(condition)) or 0
        exports = session.execute(
            select(MarkdownExport, ArchivedFile.original_name, OAManifestItem.title, ParseArtifact.quality_status)
            .select_from(MarkdownExport)
            .outerjoin(ArchivedFile, ArchivedFile.id == MarkdownExport.source_file_id)
            .outerjoin(OAItem, OAItem.id == ArchivedFile.oa_item_id)
            .outerjoin(OAManifestItem, OAManifestItem.oa_item_key == OAItem.oa_item_key)
            .outerjoin(ParseArtifact, ParseArtifact.id == MarkdownExport.parse_artifact_id)
            .where(condition)
            .order_by(MarkdownExport.generated_at.desc(), MarkdownExport.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        docs = []
        for export, source_name, manifest_title, quality in exports:
            docs.append({
                "id": export.id,
                "markdown_relpath": export.markdown_relpath,
                "source_file": source_name,
                "source_oa_item": manifest_title,
                "engine": export.parse_engine,
                "quality": quality or "unknown",
                "generated_at": export.generated_at.isoformat() if export.generated_at else None,
                "oaradar_path": str(settings.markdown_root / export.markdown_relpath),
                "llm_wiki_path": str(settings.markdown_root / export.markdown_relpath),
                "delivery_status": "exported" if export.status == "success" else export.status,
            })
        # V2 consumes Markdown by Done item, while retaining the legacy
        # attachment ledger payload above for existing clients during the
        # compatibility window.  No paths are made absolute or user supplied.
        from oa_knowledge.web.workflow_views import DELIVERY_LABELS
        stmt = select(OAItem).where(OAItem.source_channel == "done")
        if query and query.strip():
            pattern = f"%{query.strip()}%"
            stmt = stmt.where(or_(OAItem.title.ilike(pattern), OAItem.external_issuer.ilike(pattern)))
        source_category = category if attachments_only and category in {'SELF','GROUP','EXTERNAL','PUBLICATION','UNKNOWN'} else None
        if category and not source_category:
            stmt = stmt.where(OAItem.internal_category == category)
        if issuer and issuer.strip():
            stmt = stmt.where(OAItem.external_issuer.ilike(f"%{issuer.strip()}%"))
        if source_category or status:
            from oa_knowledge.db.models import ItemDeliveryProjection as Projection
            projected = stmt.join(Projection, Projection.oa_item_key == OAItem.oa_item_key)
            if status:
                projected = projected.where(Projection.status == status)
            if source_category:
                projected = projected.where(func.json_extract(Projection.facts_json, "$.archive_category_id") == source_category)
            # Historical rows may precede projection backfill. Evaluate only those gaps.
            missing = session.scalars(stmt.where(~select(Projection.oa_item_key).where(
                Projection.oa_item_key == OAItem.oa_item_key).exists())).all()
            matched_ids = []
            if missing:
                for item_id, facts in delivery_facts_map(session, missing).items():
                    if ((not status or facts["status"] == status)
                            and (not source_category or facts.get("archive_category_id") == source_category)):
                        matched_ids.append(item_id)
            matching = projected.with_only_columns(OAItem.id, maintain_column_froms=True)
            matches = OAItem.id.in_(matching)
            if matched_ids:
                legacy_ids = func.json_each(json.dumps(matched_ids)).table_valued("value")
                matches = or_(matches, OAItem.id.in_(select(legacy_ids.c.value)))
            stmt = stmt.where(matches)
        item_total = session.scalar(select(func.count()).select_from(stmt.subquery()))
        archived_items = session.scalars(stmt.order_by(OAItem.completed_at.desc(), OAItem.id.desc())
                                         .offset((page - 1) * page_size).limit(page_size)).all()
        facts_map = delivery_facts_map(session, archived_items)
        exports_by_item = {item.id: [] for item in archived_items}
        if exports_by_item:
            for export in session.scalars(select(MarkdownExport).where(
                MarkdownExport.oa_item_id.in_(exports_by_item),
            ).order_by(MarkdownExport.id)):
                exports_by_item[export.oa_item_id].append(export)
        # Historical exports may identify their item only through the source file.
        missing_ids = [item_id for item_id, exports in exports_by_item.items() if not exports]
        if missing_ids:
            for item_id, export in session.execute(select(ArchivedFile.oa_item_id, MarkdownExport)
                .join_from(MarkdownExport, ArchivedFile, ArchivedFile.id == MarkdownExport.source_file_id)
                .where(ArchivedFile.oa_item_id.in_(missing_ids)).order_by(MarkdownExport.id)):
                exports_by_item[item_id].append(export)
        items = []
        for item in archived_items:
            item_exports = exports_by_item[item.id]
            index = next((row for row in item_exports if row.document_kind == "item_index"), None) if not attachments_only else None
            attachments = [row for row in item_exports if row.document_kind != "item_index"]
            facts = facts_map[item.id]
            delivery_status = DELIVERY_LABELS[facts["status"]]
            items.append({
                "id": item.id,
                "title": item.title,
                "source_type": item.source_type or "unknown",
                "internal_category": item.internal_category,
                "external_issuer": item.external_issuer,
                "markdown_count": sum(row.status == "success" for row in attachments),
                "delivery_status": delivery_status,
                "delivery": facts,
                "status": facts["status"],
                "index_relpath": index.markdown_relpath if index else None,
                "archive_category_id": facts.get('archive_category_id'),
                "source_relpath": item.archive_relpath,
                "updated_at": max((row.generated_at.isoformat() for row in attachments if row.generated_at),default=None),
                "documents": [
                    {"id": row.id, "relpath": row.markdown_relpath, "status": row.status,
                     "source_file_id": row.source_file_id, "error_code": row.last_error_code}
                    for row in attachments
                ],
            })
        return {
            "documents": docs, "total": total, "page": page, "page_size": page_size,
            "items": items, "item_total": item_total,
        }


# ---------------------------------------------------------------------------
# Settings (§9) — read grouped by business chain; write to YAML.
# ---------------------------------------------------------------------------

SETTINGS_SECTIONS = {
    "pending_proxy": {"enabled", "base_url", "api_key_env", "model", "timeout_seconds", "max_tokens", "context_window"},
    "llm": {"enabled", "active_provider", "ollama_base_url", "ollama_model",
            "timeout_seconds", "max_tokens", "temperature", "max_retries", "max_concurrency"},
    "feishu": {"enabled", "message_type", "max_items_per_section", "redact_confidential", "retry_attempts",
               "webhook_env", "secret_env"},
    "pending_cleanup": {"auto_cleanup_after_success", "cleanup_delay_hours", "failed_retention_days",
                        "keep_summary_body", "keep_page_snapshot", "keep_temp_attachments", "allow_force_cleanup"},
    "markdown_export": {"enabled", "workspace_root", "source_markdown_dir", "preserve_source_tree",
                        "write_frontmatter", "atomic_publish"},
}


def settings_view(settings: Settings) -> dict:
    provider = provider_settings_view(settings)
    return {
        "pending_monitor": {
            "feishu_enabled": settings.feishu.enabled,
            "llm_enabled": settings.llm.enabled,
        },
        "summary_model": provider["local_llm"],
        "pending_proxy": {**settings.pending_proxy.model_dump(),
                          "api_key_configured": bool(settings.pending_proxy.resolved_key())},
        "feishu": provider["feishu"],
        "data_cleanup": {name: getattr(settings.pending_cleanup, name) for name in sorted(SETTINGS_SECTIONS["pending_cleanup"])},
        "done_archive": {
            "enabled": settings.processing.enabled,
            "archive_dir": str(settings.archive_root),
            "compute_sha256": settings.storage.compute_sha256,
            "max_attachment_depth": settings.collector.max_attachment_depth,
        },
        "markdown": {name: getattr(settings.markdown_export, name) for name in sorted(SETTINGS_SECTIONS["markdown_export"])},
        "llm_wiki": {
            "workspace_root": str(settings.workspace_root),
            "source_dir": str(settings.markdown_root),
            "source_dir_exists": settings.markdown_root.exists(),
            "source_dir_writable": os.access(settings.markdown_root, os.W_OK),
            "write_frontmatter": settings.markdown_export.write_frontmatter,
            "atomic_publish": settings.markdown_export.atomic_publish,
        },
    }


def update_settings(config_path: Path | None, payload: dict[str, Any]) -> dict:
    if config_path is None:
        raise ValueError("configuration file is unavailable")
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError("configuration root must be a mapping")
    for section, allowed in SETTINGS_SECTIONS.items():
        incoming = payload.get(section)
        if not incoming:
            continue
        if not isinstance(incoming, dict):
            raise ValueError(f"{section} settings must be a mapping")
        unknown = set(incoming) - allowed
        if unknown:
            raise ValueError(f"unsupported {section} settings: {', '.join(sorted(unknown))}")
        current = raw.setdefault(section, {})
        current.update(incoming)
    candidate = config_path.with_suffix(config_path.suffix + ".candidate")
    candidate.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    try:
        updated = load_settings(candidate)
        candidate.replace(config_path)
    finally:
        candidate.unlink(missing_ok=True)
    return {**settings_view(updated), "restart_required": True}


# ---------------------------------------------------------------------------
# Maintenance (§9.5) — consolidated status + action dispatch
# ---------------------------------------------------------------------------

def maintenance_action(settings: Settings, config_path: Path | None, action: str, payload: dict | None = None) -> dict:
    from oa_knowledge.web.schedule_views import (
        notifications_test, schedule_control, trigger_schedule_run,
    )
    if action in {"run_hourly", "run_nightly"}:
        key = "hourly" if action == "run_hourly" else "nightly"
        return trigger_schedule_run(settings, key, config_path=config_path)
    if action == "schedule_control":
        return schedule_control(settings, (payload or {}).get("target"))
    if action == "retry_failed":
        from oa_knowledge.production_pipeline import ProductionQueue
        engine = create_db_engine(settings.database_path)
        try:
            return {"retried": ProductionQueue(engine).retry_failed()}
        finally:
            engine.dispose()
    if action == "notify_test":
        return notifications_test(settings)
    raise ValueError(f"unsupported maintenance action: {action}")


# ---------------------------------------------------------------------------
# Per-item retry (plan §7.2 / §8.2)
# ---------------------------------------------------------------------------

def retry_done_archive(settings: Settings, manifest_id: int, *, engine=None) -> dict:
    from uuid import uuid4
    with managed_engine(settings, engine) as engine:
        with Session(engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            manifest = session.get(OAManifestItem, manifest_id)
            if manifest is None:
                raise LookupError("已办事项不存在")
            if manifest.processing_status not in {"download_failed", "partial", "auth_required"} and not (manifest.processing_status == "no_attachment" and not manifest.no_attachment_confirmed):
                raise ValueError("当前事项无需重试归档；深度受限事项请先人工核对")
            task = session.scalar(select(PipelineTask).where(
                PipelineTask.logical_item_key == manifest.oa_item_key,
                PipelineTask.queue_name == "realtime_done",
                PipelineTask.stage.in_(("done_capture_and_archive", "archive_verify")),
                PipelineTask.status.in_(("queued", "running")),
            ).order_by(PipelineTask.id.desc()).limit(1))
            if task:
                return {"task_id": task.id, "status": task.status, "enqueued": False}
            task = PipelineTask(queue_name="realtime_done", priority=10,
                logical_item_key=manifest.oa_item_key, stage="done_capture_and_archive",
                idempotency_key=f"ui-archive:{manifest.id}:{uuid4().hex}")
            session.add(task); session.commit()
            return {"task_id": task.id, "status": task.status, "enqueued": True}


def rebuild_markdown_export(settings: Settings, export_id: int, *, engine=None) -> dict:
    from oa_knowledge.web.workflow_views import retry_markdown_item
    with managed_engine(settings, engine) as engine:
        with Session(engine) as session:
            export = session.get(MarkdownExport, export_id)
            if export is None:
                raise LookupError("markdown export not found")
            source = session.get(ArchivedFile, export.source_file_id) if export.source_file_id else None
            item_id = export.oa_item_id or (source.oa_item_id if source else None)
            if item_id is None:
                raise LookupError("done item not found")
        return {"export_id": export_id, **retry_markdown_item(settings, item_id, engine=engine)}
