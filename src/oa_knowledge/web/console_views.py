"""Console views for the product-aligned WebUI (plan-0807-1 §3-§10).

These wrap the existing read-only lifecycle/status functions and add the new
business-chain framing: 待办通知 / 已办归档 / Markdown 输出, plus a single
overview ``/api/dashboard``. Internal stage/status codes are localized here so
the frontend never has to display raw English codes (§11).
"""

from __future__ import annotations

import csv
import io
import os
from datetime import datetime, timezone
from typing import Any

import yaml
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from oa_knowledge.archive_paths import count_original_files, original_file_names
from oa_knowledge.config import Settings, load_settings, validate_feishu_runtime_config
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.models import (
    ArchivedFile, ContentObject, ItemOccurrence, KnowledgeDocument, LogicalItem,
    MarkdownExport, NotificationDelivery, OAItem, OAManifestItem, ParseArtifact,
    PipelineTask, SourceAttachment, SummaryVersion, SummaryJob,
)
from oa_knowledge.notifications.feishu_service import retry_pending_summary_delivery
from oa_knowledge.pending_cleanup import delivery_for_occurrence, perform_cleanup, cleanup_eligibility
from oa_knowledge.markdown_queue import enqueue_file
from oa_knowledge.web.lifecycle_views import (
    done_list as lifecycle_done_list,
    knowledge_list as lifecycle_knowledge_list,
    pending_detail as lifecycle_pending_detail,
    pending_list as lifecycle_pending_list,
)
from oa_knowledge.web.provider_settings import provider_settings_view
from oa_knowledge.web.delivery_facts import delivery_facts
from oa_knowledge.web.simple_status import (
    _classify_done_item,
    _done_simple_status_map,
    _latest_done_task_facts,
    _SIMPLE_DONE_LABELS,
)
from oa_knowledge.web.status import dashboard_status, maintenance_status, retry_manifest_failed_items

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


def _delivery_status(session: Session, occurrence: ItemOccurrence) -> str | None:
    if occurrence.logical_item_id is None:
        return None
    delivery = session.scalar(select(NotificationDelivery).where(
        NotificationDelivery.logical_item_id == occurrence.logical_item_id,
        NotificationDelivery.channel == "feishu",
        NotificationDelivery.notification_type == "pending_summary",
    ).order_by(NotificationDelivery.id.desc()).limit(1))
    return delivery.status if delivery else None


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


def _oa_activity(base: dict, schedule: dict) -> dict:
    """Return a privacy-safe live OA activity card without titles or credentials."""
    runtime = base.get("worker_runtime") or {}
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
    login = schedule.get("oa_login") or {}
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


def _summary_status(session: Session, occurrence: ItemOccurrence) -> str:
    version = session.scalar(select(SummaryVersion).where(
        SummaryVersion.logical_item_id == occurrence.logical_item_id,
        SummaryVersion.summary_kind == "pending",
    ).order_by(SummaryVersion.id.desc()).limit(1))
    job = session.scalar(select(SummaryJob).where(
        SummaryJob.logical_item_id == occurrence.logical_item_id,
        SummaryJob.summary_kind == "pending",
    ).order_by(SummaryJob.id.desc()).limit(1))
    if job and (version is None or job.snapshot_id == version.snapshot_id and job.status == "failed"):
        return job.status
    return version.status if version else "pending"


# ---------------------------------------------------------------------------
# Dashboard / overview (§4)
# ---------------------------------------------------------------------------

def build_dashboard(settings: Settings) -> dict:
    from oa_knowledge.web.schedule_views import schedule_status

    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            base = dashboard_status(settings)
            schedule = schedule_status(settings)
            feishu_state = validate_feishu_runtime_config(settings)

            pending = session.scalars(select(ItemOccurrence).where(
                ItemOccurrence.channel == "pending",
                ItemOccurrence.occurrence_status == "active",
            )).all()
            statuses = [_delivery_status(session, o) for o in pending]
            feishu_sent = sum(1 for s in statuses if s == "sent")
            feishu_failed = sum(1 for s in statuses if s in {"failed", "rejected", "misconfigured"})
            cleanup_failed = sum(1 for o in pending if o.cleanup_status == "cleanup_failed")

            done = lifecycle_done_list(settings, page=1, page_size=1)
            metrics = done.get("metrics", {})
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
                    "awaiting_cleanup": sum(1 for o in pending if o.cleanup_status in {None, "not_eligible", "pending_cleanup"}),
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
                "oa_activity": _oa_activity(base, schedule),
                "needs_attention": attention,
            }
    finally:
        engine.dispose()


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


def pending_notifications_list(settings: Settings, filter_kind: str | None = None, *, page: int = 1, page_size: int = 50, query: str | None = None) -> dict:
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            stmt = select(ItemOccurrence).where(ItemOccurrence.channel == "pending")
            if filter_kind in {"processing", "summary_failed", "feishu_failed", "awaiting_cleanup", "cleanup_failed"}:
                stmt = stmt.where(ItemOccurrence.occurrence_status == "active")
            elif filter_kind == "recent_success":
                stmt = stmt.where(ItemOccurrence.occurrence_status == "cleaned")
            if query:
                pattern = f"%{query.strip()}%"
                stmt = stmt.where(ItemOccurrence.title.ilike(pattern) | ItemOccurrence.sender.ilike(pattern) | ItemOccurrence.current_node.ilike(pattern))
            rows = session.scalars(stmt.order_by(ItemOccurrence.received_at.desc(), ItemOccurrence.id)).all()
            items = []
            for row in rows:
                delivery = _delivery_status(session, row)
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
                    "summary_status": _summary_status(session, row),
                    "feishu_status": delivery or "pending",
                    "cleanup_status": row.cleanup_status or "not_eligible",
                    "occurrence_status": row.occurrence_status,
                    "cleaned_at": row.cleaned_at.isoformat() if row.cleaned_at else None,
                    "notify_fingerprint": row.notify_fingerprint,
                    "allow_renotify": row.allow_renotify,
                })
            predicates = {
                "processing": lambda it: it["occurrence_status"] == "active" and it["feishu_status"] not in {"sent", "failed", "unknown", "unknown_outcome"},
                "summary_failed": lambda it: it["summary_status"] == "failed",
                "feishu_failed": lambda it: it["feishu_status"] in {"failed", "rejected", "misconfigured"},
                "feishu_unknown": lambda it: it["feishu_status"] in {"unknown", "unknown_outcome"},
                "awaiting_cleanup": lambda it: it["feishu_status"] == "sent" and it["cleanup_status"] not in {"cleaned", "cleaning"},
                "cleanup_failed": lambda it: it["cleanup_status"] == "cleanup_failed",
                "recent_success": lambda it: it["cleanup_status"] == "cleaned",
            }
            if filter_kind in predicates:
                items = [it for it in items if predicates[filter_kind](it)]
            total = len(items)
            return {"items": items[(page - 1) * page_size:page * page_size], "total": total, "page": page, "page_size": page_size}
    finally:
        engine.dispose()


def pending_notification_detail(settings: Settings, occurrence_id: int) -> dict:
    detail = lifecycle_pending_detail(settings, occurrence_id)
    engine = create_db_engine(settings.database_path)
    try:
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
    finally:
        engine.dispose()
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


def retry_pending_summary(settings: Settings, occurrence_id: int) -> dict:
    engine = create_db_engine(settings.database_path)
    try:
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
    finally:
        engine.dispose()


def retry_pending_delivery(settings: Settings, occurrence_id: int) -> dict:
    engine = create_db_engine(settings.database_path)
    try:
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
    finally:
        engine.dispose()


def cleanup_pending(settings: Settings, occurrence_id: int, *, force: bool = False) -> dict:
    engine = create_db_engine(settings.database_path)
    try:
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
    finally:
        engine.dispose()


def reconcile_pending_delivery(settings: Settings, occurrence_id: int, *, delivery_id: int, outcome: str, confirmed: bool) -> dict:
    """Record the operator's observation locally; never send or clean implicitly."""
    if confirmed is not True or outcome not in {"sent", "failed"}:
        raise ValueError("请先在飞书核对投递结果并明确确认")
    from oa_knowledge.db.models import PipelineEvent
    import json
    engine = create_db_engine(settings.database_path)
    try:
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
    finally:
        engine.dispose()


def sync_pending_occurrence(settings: Settings, occurrence_id: int) -> dict:
    """Enqueue an on-demand OA re-sync for one cleaned Pending occurrence.

    Refreshes only the display columns (title/sender/current_node/deadline) from
    OA without re-capturing or re-notifying (plan-0807-1 §sync). Returns the
    enqueued task id; an already-queued request returns the existing task id.
    """
    from oa_knowledge.production_pipeline import ProductionQueue

    engine = create_db_engine(settings.database_path)
    try:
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
    finally:
        engine.dispose()


def cleanup_eligible_pending(settings: Settings) -> dict:
    engine = create_db_engine(settings.database_path)
    try:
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
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Done archives (§7) — split archive / markdown / handoff statuses
# ---------------------------------------------------------------------------

_ARCHIVE_STATUS_MAP = {
    "discovered": "待扫描", "scanning": "正在下载", "downloaded": "完整归档",
    "no_attachment": "确认无附件", "partial": "部分缺失", "download_failed": "下载失败",
}


def done_archives_list(
    settings: Settings, *, page: int = 1, page_size: int = 100,
    query: str | None = None, archive_status: str | None = None,
    markdown_status: str | None = None, handoff_status: str | None = None,
    simple_status: str | None = None,
    attachment_review: str | None = None,
) -> dict:
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            if simple_status is not None or attachment_review is not None:
                # 服务端按简化状态筛选：先算出候选 manifest id 集合，再正确分页
                # 与计数，避免“先分页后过滤”导致 total / 页数错误（plan Task 2）。
                status_map = _done_simple_status_map(session)
                candidate_ids = [mid for mid, (state, _label, _reason) in status_map.items() if state == simple_status]
                stmt = select(OAManifestItem)
                if attachment_review == "no_attachment":
                    stmt = stmt.where(OAManifestItem.processing_status == "no_attachment")
                if query:
                    pattern = f"%{query.strip()}%"
                    stmt = stmt.where(
                        OAManifestItem.title.ilike(pattern) | OAManifestItem.sender.ilike(pattern)
                    )
                if simple_status is not None:
                    if candidate_ids:
                        stmt = stmt.where(OAManifestItem.id.in_(candidate_ids))
                    else:
                        stmt = stmt.where(False)
                total = session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
                rows = session.scalars(
                    stmt.order_by(OAManifestItem.list_page, OAManifestItem.list_ordinal, OAManifestItem.id)
                    .offset((page - 1) * page_size).limit(page_size)
                ).all()
                items = []
                for row in rows:
                    archived = session.scalar(select(OAItem).where(OAItem.oa_item_key == row.oa_item_key))
                    archive_relpath = row.archive_relpath or (archived.archive_relpath if archived else None)
                    file_count = (
                        0 if row.processing_status == "no_attachment"
                        else count_original_files(settings.data_root, archive_relpath) if archive_relpath else None
                    )
                    simple = _enrich_done_item(session, settings, row, archived, None, None)
                    if simple is None:
                        continue
                    items.append({
                        "id": row.id,
                        "item_id": row.workitem_id_text,
                        "title": row.title,
                        "sender": row.sender,
                        "initiated_at": row.initiated_at.isoformat() if row.initiated_at else None,
                        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
                        "completed_at_text": row.completed_at_text,
                        "pipeline_status": row.processing_status,
                        "no_attachment_confirmed": row.no_attachment_confirmed,
                        "archive_relpath": row.archive_relpath or (archived.archive_relpath if archived else None),
                        "file_count": file_count,
                        "attachment_review_label": (
                            "0（待人工复核）" if row.processing_status == "no_attachment" else None
                        ),
                        "attachment_names": original_file_names(settings.data_root, archive_relpath),
                        "simple_status": simple["state"],
                        "delivery": delivery_facts(session, archived) if archived else None,
                        "simple_status_label": simple["label"],
                        "attention_reason": simple["reason"],
                        "updated_at": simple["updated_at"],
                    })
                return {
                    "items": items,
                    "total": total,
                    "page": page,
                    "page_size": page_size,
                    "metrics": _done_list_metrics(settings, session),
                    "lifecycle_pilot_status": "validated" if total else "waiting_for_user_completion",
                }

            base = lifecycle_done_list(settings, page=page, page_size=page_size, query=query)
            enriched = []
            for it in base["items"]:
                manifest = session.get(OAManifestItem, it["id"])
                archive_status_label = _ARCHIVE_STATUS_MAP.get(manifest.processing_status, manifest.processing_status) if manifest else None
                md = _markdown_status_for_item(session, it, manifest)
                handoff = _handoff_status_for_item(settings, md)
                archived = session.scalar(select(OAItem).where(
                    OAItem.oa_item_key == manifest.oa_item_key
                )) if manifest else None
                stages = _done_pipeline_stages(session, manifest, archived, md)
                if archive_status and archive_status_label != archive_status:
                    continue
                if markdown_status and md["label"] != markdown_status:
                    continue
                if handoff_status and handoff["label"] != handoff_status:
                    continue
                single = _enrich_done_item(session, settings, manifest, archived, md, stages)
                if single is None:
                    continue
                enriched.append({
                    **it,
                    "no_attachment_confirmed": manifest.no_attachment_confirmed if manifest else False,
                    "file_count": 0 if manifest and manifest.processing_status == "no_attachment" else it.get("file_count"),
                    "attachment_review_label": (
                        "0（待人工复核）" if manifest and manifest.processing_status == "no_attachment" else None
                    ),
                    "archive_status_label": archive_status_label,
                    "markdown": md,
                    "handoff": handoff,
                    "stages": stages,
                    "local_dir": str(settings.archive_root / manifest.archive_relpath) if manifest and manifest.archive_relpath else None,
                    "simple_status": single["state"],
                    "delivery": delivery_facts(session, archived) if archived else None,
                    "simple_status_label": single["label"],
                    "attention_reason": single["reason"],
                    "updated_at": manifest.last_synced_at.isoformat() if manifest and manifest.last_synced_at else None,
                })
            base["items"] = enriched
            return base
    finally:
        engine.dispose()


def _csv_safe(value: object | None) -> str:
    """Neutralize spreadsheet formulas while retaining the visible OA text."""
    text = "" if value is None else str(value)
    return f"'{text}" if text.startswith(("=", "+", "-", "@")) else text


def export_done_archives_csv(
    settings: Settings, *, query: str | None = None,
    simple_status: str | None = None, attachment_review: str | None = None,
) -> bytes:
    """Export every Done row matching the current user-visible filters."""
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            status_map = _done_simple_status_map(session)
            stmt = select(OAManifestItem, OAItem).outerjoin(
                OAItem, OAItem.oa_item_key == OAManifestItem.oa_item_key,
            )
            if query:
                pattern = f"%{query.strip()}%"
                stmt = stmt.where(
                    OAManifestItem.title.ilike(pattern) | OAManifestItem.sender.ilike(pattern)
                )
            if attachment_review == "no_attachment":
                stmt = stmt.where(OAManifestItem.processing_status == "no_attachment")
            if simple_status is not None:
                candidate_ids = [
                    manifest_id for manifest_id, (state, _label, _reason) in status_map.items()
                    if state == simple_status
                ]
                stmt = stmt.where(OAManifestItem.id.in_(candidate_ids)) if candidate_ids else stmt.where(False)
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
    finally:
        engine.dispose()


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
    from oa_knowledge.web.delivery_facts import delivery_facts
    facts = delivery_facts(session, archived) if archived else None
    phase = "markdown" if processing_status in {"downloaded", "no_attachment"} else "download"
    task = _latest_done_task_facts(session, [manifest.oa_item_key]).get(manifest.oa_item_key, {}).get(phase) if manifest else None
    state, reason = _classify_done_item(
        processing_status=processing_status,
        has_success_item_index=bool(facts and facts["status"] == "complete"),
        markdown_failed=bool(facts and (facts["status"] in {"failed", "needs_review"} or facts["unsupported"])),
        task_status=task[0] if task else None,
        task_phase=phase if task else None,
    )
    if facts and facts["status"] == "excluded" and processing_status != "depth_limit_reached":
        state, reason = "excluded", None
    if facts and state == "attention" and facts.get("reason"):
        reason = facts["reason"]
    return {"state": state, "label": _SIMPLE_DONE_LABELS[state], "reason": reason}


def _enrich_done_item(
    session: Session, settings: Settings, manifest: OAManifestItem | None,
    archived: OAItem | None, md: dict | None, stages: dict | None,
) -> dict | None:
    """计算单个已办事项的简化状态字段（供两种分页路径复用）。"""
    if manifest is None:
        return None
    markdown = md or _markdown_status_for_item(session, {"id": manifest.id}, manifest)
    single = _simple_done_state(session, manifest, archived, markdown)
    return {
        "state": single["state"],
        "label": single["label"],
        "reason": single["reason"],
        "updated_at": manifest.last_synced_at.isoformat() if manifest.last_synced_at else None,
    }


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
) -> dict[str, str]:
    if manifest and (manifest.processing_status == "skipped" or manifest.matched_exclusion_keyword):
        return {"discovery": "done", **{stage: "skipped" for stage in
                ("download", "verification", "markdown", "classification", "publication")}}
    tasks = list(session.scalars(select(PipelineTask).where(
        PipelineTask.logical_item_key == (manifest.oa_item_key if manifest else ""),
        PipelineTask.stage.in_(tuple(_DONE_STAGE_ORDER)),
    )))
    status_rank = {"running": 0, "queued": 1, "failed": 2, "completed": 3}
    tasks.sort(key=lambda row: (
        status_rank.get(row.status, 4), row.priority, -row.id,
    ))
    task = tasks[0] if tasks else None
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
    if manifest and (manifest.processing_status == "skipped" or manifest.matched_exclusion_keyword):
        return {"label": "已排除", "status": "excluded"}
    if manifest is None:
        return {"label": "待转换", "status": "pending"}
    archived = session.scalar(select(OAItem).where(OAItem.oa_item_key == manifest.oa_item_key))
    if archived is None:
        return {"label": "待转换", "status": "pending"}
    exports = session.scalars(select(MarkdownExport).join(
        ArchivedFile, ArchivedFile.id == MarkdownExport.source_file_id
    ).where(ArchivedFile.oa_item_id == archived.id)).all()
    if not exports:
        return {"label": "待转换", "status": "pending"}
    if any(e.status == "failed" for e in exports):
        return {"label": "转换失败", "status": "failed"}
    if any(e.status == "success" for e in exports):
        return {"label": "转换成功", "status": "success"}
    if any(e.status in {"queued", "running"} for e in exports):
        return {"label": "转换中", "status": "running"}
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
    category: str | None = None, issuer: str | None = None,
) -> dict:
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            from oa_knowledge.source_library import attachment_only_library
            attachments_only = attachment_only_library(session)
            condition = MarkdownExport.document_kind != 'item_index' if attachments_only else True
            total = session.scalar(select(func.count()).select_from(MarkdownExport).where(condition)) or 0
            exports = session.scalars(
                select(MarkdownExport)
                .where(condition)
                .order_by(MarkdownExport.generated_at.desc(), MarkdownExport.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).all()
            docs = []
            for export in exports:
                source_file = session.get(ArchivedFile, export.source_file_id) if export.source_file_id else None
                oa_item = session.get(OAItem, source_file.oa_item_id) if source_file and source_file.oa_item_id else None
                manifest = session.scalar(select(OAManifestItem).where(
                    OAManifestItem.oa_item_key == oa_item.oa_item_key
                )) if oa_item else None
                artifact = session.get(ParseArtifact, export.parse_artifact_id) if export.parse_artifact_id else None
                quality = artifact.quality_status if artifact else None
                docs.append({
                    "id": export.id,
                    "markdown_relpath": export.markdown_relpath,
                    "source_file": source_file.original_name if source_file else None,
                    "source_oa_item": manifest.title if manifest else None,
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
            from oa_knowledge.web.delivery_facts import delivery_facts_map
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
            candidates = session.scalars(stmt.order_by(OAItem.completed_at.desc(), OAItem.id.desc())).all()
            facts_map = delivery_facts_map(session, candidates)
            if source_category:
                candidates = [item for item in candidates if facts_map[item.id].get('archive_category_id') == source_category]
            if status:
                candidates = [item for item in candidates if facts_map[item.id]["status"] == status]
            item_total = len(candidates)
            archived_items = candidates[(page - 1) * page_size:page * page_size]
            items = []
            for item in archived_items:
                item_exports = session.scalars(select(MarkdownExport).where(
                    MarkdownExport.oa_item_id == item.id,
                ).order_by(MarkdownExport.id)).all()
                # Older attachment exports did not have oa_item_id.  Read them
                # as facts without manufacturing a new association.
                if not item_exports:
                    item_exports = session.scalars(select(MarkdownExport).join(
                        ArchivedFile, ArchivedFile.id == MarkdownExport.source_file_id,
                    ).where(ArchivedFile.oa_item_id == item.id)).all()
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
    finally:
        engine.dispose()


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

def retry_done_archive(settings: Settings, manifest_id: int) -> dict:
    from uuid import uuid4
    engine = create_db_engine(settings.database_path)
    try:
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
    finally:
        engine.dispose()


def rebuild_markdown_export(settings: Settings, export_id: int) -> dict:
    from oa_knowledge.web.workflow_views import retry_markdown_item
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            export = session.get(MarkdownExport, export_id)
            if export is None:
                raise LookupError("markdown export not found")
            source = session.get(ArchivedFile, export.source_file_id) if export.source_file_id else None
            item_id = export.oa_item_id or (source.oa_item_id if source else None)
            if item_id is None:
                raise LookupError("done item not found")
        return {"export_id": export_id, **retry_markdown_item(settings, item_id)}
    finally:
        engine.dispose()
