"""极简状态聚合接口（plan-0808 WebUI 简化，spec §4-§5）。

本模块聚合现有事实表和本地任务快照，不读取 OA 正文、凭据或模型输入输出。
已登记的本地转换任务可显示当前事项标题与附件名。所有数字均来自数据库事实。

暴露：
- ``simple_status(settings) -> dict``：供 ``GET /api/simple-status`` 调用。
- ``_done_simple_status_map(session)``：供已办列表做服务端简化状态筛选复用。
- ``_classify_done_item`` / ``_SIMPLE_DONE_LABELS``：供列表单条计算复用。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from oa_knowledge.config import Settings, validate_feishu_runtime_config
from oa_knowledge.db.engine import managed_session
from oa_knowledge.db.models import (
    ArchivedFile, ItemOccurrence, MarkdownExport, OAItem, OAManifestItem,
    PipelineTask, SummaryJob, SummaryVersion,
)
from oa_knowledge.web.schedule_views import schedule_status
from oa_knowledge.web.status import oa_activity_card, worker_activity
from oa_knowledge.web.service_health import integrity_snapshot
from oa_knowledge.delivery_facts import delivery_facts_map, done_overview_facts

# 已办事项的简化状态及中文标签（spec §4.1 / §6.2）。
_SIMPLE_DONE_LABELS: dict[str, str] = {
    "waiting_download": "后台下载中",
    "waiting_markdown": "后台 MD 处理中",
    "completed": "已完成",
    "attention": "需要处理",
    "excluded": "已按规则排除",
}

_ALLOWED_SIMPLE_STATES = tuple(_SIMPLE_DONE_LABELS)

# 已办扫描频率固定从已部署计划事实翻译（spec §4.3 / §5）。
_DONE_SCAN_FREQUENCY_TEXT = "每小时 05 分检查"


def _classify_done_item(
    *,
    processing_status: str,
    has_success_item_index: bool,
    markdown_failed: bool,
    task_status: str | None = None,
    task_phase: str | None = None,
) -> tuple[str, str | None]:
    """按 spec §4.1 优先级计算单个已办事项的主状态。

    返回 ``(state, attention_reason)``。``attention_reason`` 仅在需要处理时给出简短
    中文原因；其余状态为 ``None``。
    """
    if processing_status == "skipped":
        return "excluded", None
    if processing_status == "depth_limit_reached":
        # depth_limit_reached 永远属于“需要处理”，不得显示为已完成（spec §4.1）。
        return "attention", "容器层级超过上限，需人工确认"
    verified = processing_status in {"downloaded", "no_attachment"}
    if not verified:
        # A queued/running repair is the current fact; the manifest retains the
        # previous failure until that repair completes.
        if task_phase == "download" and task_status in {"queued", "running"}:
            return "waiting_download", None
        if processing_status == "auth_required":
            return "attention", "OA 登录失效，需要重新验证"
        if processing_status in {"download_failed", "partial"}:
            return "attention", "原件下载失败"
        if task_phase == "download" and task_status == "failed":
            return "attention", "原件下载失败"
        return "attention", "缺少原件下载任务"
    # 原件已验证。
    if task_phase == "markdown" and task_status in {"queued", "running"}:
        return "waiting_markdown", None
    if markdown_failed:
        return "attention", "Markdown 交付失败"
    if task_phase == "markdown" and task_status == "failed" and not has_success_item_index:
        return "attention", "Markdown 交付失败"
    if not has_success_item_index:
        return "attention", "缺少 Markdown 任务"
    return "completed", None


def _chunks(values: list[str | int], size: int = 500):
    for idx in range(0, len(values), size):
        yield values[idx : idx + size]


def _latest_done_task_facts(session: Session, keys: list[str] | None = None) -> dict[str, dict[str, tuple[str, bool]]]:
    """Load the newest tasks for the full manifest or a caller-selected subset."""
    download_stages = ("done_capture_and_archive", "archive_verify")
    markdown_stages = ("attachment_inventory", "parse", "source_publish", "classify", "index_publish")
    result: dict[str, dict[str, tuple[str, bool]]] = {}
    phase = case((PipelineTask.stage.in_(download_stages), "download"), else_="markdown")
    latest = func.row_number().over(
        partition_by=(PipelineTask.logical_item_key, phase),
        order_by=(PipelineTask.created_at.desc(), PipelineTask.id.desc()),
    )
    key_groups = (select(OAManifestItem.oa_item_key),) if keys is None else _chunks(keys)
    for chunk in key_groups:
        ranked = select(
            PipelineTask.logical_item_key, phase.label("phase"), PipelineTask.status, PipelineTask.recoverable,
            latest.label("position"),
        ).where(
            PipelineTask.logical_item_key.in_(chunk),
            PipelineTask.stage.in_((*download_stages, *markdown_stages)),
        ).subquery()
        rows = select(ranked.c.logical_item_key, ranked.c.phase, ranked.c.status, ranked.c.recoverable).where(
            ranked.c.position == 1)
        for key, task_phase, status, recoverable in session.execute(rows):
            result.setdefault(key, {})[task_phase] = ("queued" if status == "local_queued" else status, recoverable)
    return result


def _done_state(processing_status: str, item_facts: dict, tasks: dict) -> tuple[str, str, str | None]:
    """Single precedence rule for the list, filter, CSV export and overview."""
    phase = "markdown" if processing_status in {"downloaded", "no_attachment"} else "download"
    task = tasks.get(phase)
    status = item_facts.get("status")
    state, reason = _classify_done_item(
        processing_status=processing_status, has_success_item_index=status == "complete",
        markdown_failed=status == "failed" or bool(item_facts.get("unsupported")),
        task_status=task[0] if task else None, task_phase=phase if task else None,
    )
    if processing_status not in {"depth_limit_reached", "skipped"}:
        if status == "excluded":
            state, reason = "excluded", None
        elif status == "working" and phase == "markdown" and not task:
            state, reason = "waiting_markdown", None
        elif status == "needs_review" and state not in {"waiting_markdown", "waiting_download"}:
            state, reason = "attention", item_facts["reason"]
        elif status == "partial" and state == "attention" and phase == "markdown":
            reason = item_facts.get("reason") or reason
    return state, _SIMPLE_DONE_LABELS[state], reason


def _done_simple_status_map(
    session: Session, *, items=None, facts=None, manifests=None, task_facts=None,
) -> dict[int, tuple[str, str, str | None]]:
    """为全部已办事项计算简化状态，返回 ``{manifest_id: (state, label, reason)}``。

    用于已办列表的服务端状态筛选，保证 total / 页数基于完整筛选结果（plan Task 2）。
    """
    if manifests is None:
        manifests = session.execute(
            select(
                OAManifestItem.id,
                OAManifestItem.processing_status,
                OAManifestItem.oa_item_key,
            )
        ).all()

    if items is None:
        items = list(session.scalars(select(OAItem).where(OAItem.source_channel == "done")))
    if facts is None:
        facts = delivery_facts_map(session, items)
    facts_by_key = {item.oa_item_key: facts[item.id] for item in items}
    if task_facts is None:
        task_facts = _latest_done_task_facts(session, [row.oa_item_key for row in manifests])

    result: dict[int, tuple[str, str, str | None]] = {}
    for row in manifests:
        mid, processing_status, key = row.id, row.processing_status, row.oa_item_key
        item_facts = facts_by_key.get(key, {})
        result[mid] = _done_state(processing_status, item_facts, task_facts.get(key, {}))
    return result


def _done_summary(
    session: Session, schedule: dict, *, items=None, facts=None, manifests=None, task_facts=None,
) -> dict[str, Any]:
    """聚合已办知识库业务口径（spec §4.1-§4.2 / §5）。"""
    if manifests is None:
        manifests = session.execute(
            select(
                OAManifestItem.id,
                OAManifestItem.processing_status,
                OAManifestItem.no_attachment_confirmed,
                OAManifestItem.oa_item_key,
            )
        ).all()

    archive_complete = sum(
        1 for row in manifests
        if row.processing_status == "downloaded" or row.processing_status == "no_attachment" and row.no_attachment_confirmed
    )
    no_attachment = sum(1 for row in manifests if row.processing_status == "no_attachment")
    waiting_download_items = sum(
        1 for row in manifests if row.processing_status in {"discovered", "pending_download", "processing"}
    )
    download_issue_items = sum(
        1 for row in manifests
        if row.processing_status in {"download_failed", "auth_required", "partial", "depth_limit_reached"}
        or row.processing_status == "no_attachment" and not row.no_attachment_confirmed
    )

    if items is None:
        items = list(session.scalars(select(OAItem).where(OAItem.source_channel == "done")))
    if facts is None:
        facts = delivery_facts_map(session, items)
    if task_facts is None:
        task_facts = _latest_done_task_facts(session, [row.oa_item_key for row in manifests])
    status_map = _done_simple_status_map(
        session, items=items, facts=facts, manifests=manifests, task_facts=task_facts,
    )

    state_counts: dict[str, int] = {state: 0 for state in _SIMPLE_DONE_LABELS}
    failed_items = 0
    review_items = 0
    for row in manifests:
        state, _label, reason = status_map[row.id]
        state_counts[state] += 1
        if state == "attention":
            if reason and ("复核" in reason or "层级" in reason):
                review_items += 1
            else:
                failed_items += 1

    oa_total = len(manifests)
    excluded = state_counts["excluded"]
    published_items = state_counts["completed"]
    markdown_ready_items = sum(
        value["successful"] > 0 and value["status"] != "excluded" for value in facts.values()
    )
    queued_items = state_counts["waiting_markdown"]
    # Pre-pipeline parser jobs have no queue row. Count those only when
    # a newer delivery task does not already specify the current state.
    running_keys = {item.oa_item_key for item in items if facts[item.id]["status"] == "working"}
    running_items = sum(
        status_map[row.id][0] == "waiting_markdown"
        and (task[0] == "running" if (task := task_facts.get(row.oa_item_key, {}).get("markdown"))
             else row.oa_item_key in running_keys)
        for row in manifests
    )
    queued_items = max(0, queued_items - running_items)

    attention_count = failed_items + review_items

    if oa_total == 0:
        headline = "已办知识库尚未同步任何事项。"
        status = "working"
    elif published_items == oa_total - excluded and attention_count == 0 and queued_items == 0:
        headline = f"已办知识库已完成：共 {oa_total} 项，已归档并发布 {published_items} 项，按规则排除 {excluded} 项。"
        status = "completed"
    else:
        headline = (
            f"已办知识库尚未完成：已同步 {oa_total} 项，{archive_complete} 项原件完整，"
            f"{published_items} 项已完成 Markdown 交付，"
            f"待下载 {waiting_download_items} 项、待 MD 化 {queued_items} 项。"
        )
        if attention_count > 0:
            headline += f"其中 {attention_count} 项需要处理。"
        status = "attention" if attention_count > 0 else "working"

    return {
        "status": status,
        "headline": headline,
        "oa_total": oa_total,
        "archive_complete": archive_complete,
        "waiting_download_items": waiting_download_items,
        "download_issue_items": download_issue_items,
        "excluded": excluded,
        "no_attachment": no_attachment,
        "markdown_ready_items": markdown_ready_items,
        "published_items": published_items,
        "queued_items": queued_items,
        "running_items": running_items,
        "failed_items": failed_items,
        "review_items": review_items,
        "last_scan_at": schedule.get("last_scan_at"),
    }


def _workflow_summaries(
    session: Session, settings: Settings, schedule: dict, *, items=None, facts=None, manifests=None, task_facts=None,
) -> dict[str, dict]:
    """Keep raw archive progress separate from complete Markdown delivery."""
    if manifests is None:
        manifests = list(session.scalars(select(OAManifestItem)))
    if items is None:
        items = list(session.scalars(select(OAItem).where(OAItem.source_channel == "done")))
    if facts is None:
        facts = delivery_facts_map(session, items)
    facts_by_key = {item.oa_item_key: facts[item.id] for item in items}
    if task_facts is None:
        task_facts = _latest_done_task_facts(session, [row.oa_item_key for row in manifests])
    archive_complete = [row for row in manifests if row.processing_status == "downloaded" or row.processing_status == "no_attachment" and row.no_attachment_confirmed]
    archive_excluded = sum(row.processing_status == "skipped" for row in manifests)
    archive_failed = sum(
        (row.processing_status in {"download_failed", "auth_required", "partial", "depth_limit_reached"}
         or row.processing_status == "no_attachment" and not row.no_attachment_confirmed)
        and not (
            row.processing_status != "depth_limit_reached"
            and (task_facts.get(row.oa_item_key, {}).get("download") or (None,))[0] in {"queued", "running"}
        )
        for row in manifests
    )
    archive_pending = len(manifests) - len(archive_complete) - archive_excluded - archive_failed
    daily = schedule.get('daily_done',{})
    archive_enabled = bool(daily.get('enabled')and daily.get('active'))or schedule.get("hourly_enabled")
    archive_last_success = session.scalar(
        select(func.max(ArchivedFile.verified_at)).join(OAItem).where(OAItem.source_channel == "done")
    )
    archive = {
        "enabled": archive_enabled, "total": len(manifests),
        "eligible": len(manifests) - archive_excluded,
        "complete": len(archive_complete), "pending": archive_pending,
        "failed": archive_failed, "excluded": archive_excluded,
        "no_attachment": sum(row.processing_status == "no_attachment" for row in manifests),
        "last_success_at": archive_last_success.isoformat() if archive_last_success else None,
        "last_scan_at": daily.get('last_scan_at')or schedule.get("last_scan_at"),
        "next_run_at": daily.get('next_run_at')or schedule.get("next_run_at"),
        "daily_sync": daily,
    }
    states = {key: 0 for key in ("pending", "working", "partial", "failed", "complete", "needs_review", "excluded")}
    for manifest in manifests:
        if manifest.oa_item_key not in facts_by_key:
            state = "excluded" if manifest.processing_status == "skipped" else (
                "needs_review" if manifest.processing_status == "depth_limit_reached" else "pending"
            )
            states[state] += 1
    for item in items:
        item_facts = facts[item.id]
        active = task_facts.get(item.oa_item_key, {}).get("markdown")
        state = (
            "working" if active and active[0] in {"queued", "running"}
            and item_facts["status"] not in {"complete", "excluded"}
            else item_facts["status"]
        )
        states[state] += 1
    eligible = [value for value in facts.values() if value["status"] != "excluded"]
    complete_ids = [item_id for item_id, value in facts.items() if value["status"] == "complete"]
    markdown_last_success = None
    if complete_ids:
        # One bound JSON array keeps this aggregate below SQLite's parameter limit.
        completed = func.json_each(json.dumps(complete_ids)).table_valued("value")
        # Libraries without item indexes publish only attachments.
        kind = "item_index" if facts[complete_ids[0]].get("index_required", True) else "attachment"
        markdown_last_success = session.scalar(select(func.max(MarkdownExport.generated_at)).where(
            MarkdownExport.oa_item_id.in_(select(completed.c.value)), MarkdownExport.document_kind == kind,
            MarkdownExport.status == "success",
        ))
    markdown = {
        "enabled": settings.markdown_export.enabled and settings.processing.enabled,
        "total": sum(states.values()), "eligible": sum(states.values()) - states["excluded"],
        "complete": states["complete"], "pending": states["pending"],
        "failed": states["failed"], "excluded": states["excluded"],
        "working": states["working"], "partial": states["partial"], "review": states["needs_review"],
        "expected_files": sum(value["expected"] for value in eligible),
        "successful_files": sum(value["successful"] for value in eligible),
        "unsupported_files": sum(value["unsupported"] for value in eligible),
        "failed_files": sum(value["failed"] for value in eligible),
        "last_success_at": markdown_last_success.isoformat() if markdown_last_success else None,
        "last_scan_at": schedule.get("last_scan_at"), "next_run_at": None,
    }
    for label, summary in (("原件归档", archive), ("Markdown 交付", markdown)):
        issues = summary["failed"] + summary.get("review", 0) + summary.get("unsupported_files", 0)
        if issues:
            status = "attention"
        elif summary["total"] and summary["complete"] == summary["eligible"]:
            status = "completed"
        elif summary["enabled"] is False:
            status = "disabled"
        elif not summary["total"]:
            status = "not_run"
        else:
            status = "working"
        summary["status"] = status
        summary["headline"] = (
            f"{label}：共 {summary['total']} 项，已完成 {summary['complete']} 项，"
            f"待处理 {summary['pending']} 项，失败 {summary['failed']} 项，排除 {summary['excluded']} 项。"
        )
    return {"archive": archive, "markdown": markdown}


def _pending_summary(session: Session, settings: Settings, schedule: dict) -> dict[str, Any]:
    """聚合待办提醒业务口径（spec §4.3 / §5）。"""
    notifications = schedule.get("notifications", {})
    counts = notifications.get("counts", {}) or {}
    feishu_sent = int(counts.get("sent", 0))
    feishu_failed = int(counts.get("failed", 0)) + int(counts.get("rejected", 0)) + int(counts.get("misconfigured", 0))
    feishu_unknown = int(counts.get("unknown", 0)) + int(counts.get("unknown_outcome", 0))
    last_feishu_success_at = notifications.get("last_success_at")

    model_success = session.scalar(
        select(func.count(func.distinct(SummaryVersion.logical_item_id)))
        .where(
            SummaryVersion.summary_kind == "pending",
            SummaryVersion.status == "current",
            SummaryVersion.model_name != "deterministic-fallback",
        )
    ) or 0
    model_fallback = session.scalar(
        select(func.count(func.distinct(SummaryVersion.logical_item_id)))
        .where(
            SummaryVersion.summary_kind == "pending",
            SummaryVersion.status == "current",
            SummaryVersion.model_name == "deterministic-fallback",
        )
    ) or 0
    failed_versions = (
        select(SummaryVersion.logical_item_id)
        .where(SummaryVersion.summary_kind == "pending", SummaryVersion.status == "failed")
    )
    failed_jobs = (
        select(SummaryJob.logical_item_id)
        .where(SummaryJob.summary_kind == "pending", SummaryJob.status == "failed")
    )
    model_failed = session.scalar(select(func.count()).select_from(failed_versions.union(failed_jobs).subquery()))

    oa_pending_count = session.scalar(
        select(func.count())
        .select_from(ItemOccurrence)
        .where(ItemOccurrence.channel == "pending", ItemOccurrence.occurrence_status == "active")
    ) or 0

    if feishu_failed > 0 or feishu_unknown > 0 or model_failed > 0:
        status = "attention"
    elif model_fallback > 0:
        status = "fallback_used"
    elif not settings.feishu.enabled or not settings.llm.enabled:
        status = "disabled"
    elif feishu_sent == 0 and model_success == 0:
        status = "not_run"
    elif feishu_sent == 0 or model_success == 0:
        status = "working"
    else:
        status = "normal"

    if status == "normal":
        headline = "待办提醒运行正常：飞书发送成功，本地模型正常输出。"
    elif status == "fallback_used":
        headline = f"待办摘要使用 {model_fallback} 次保守兜底；飞书已发送 {feishu_sent} 条。"
    elif status == "disabled":
        disabled = "、".join(name for name, enabled in (("飞书通知", settings.feishu.enabled), ("本地模型", settings.llm.enabled)) if not enabled)
        headline = f"待办提醒部分功能未启用：{disabled}。"
    elif status == "not_run":
        headline = "待办提醒尚无执行记录，等待下一次扫描。"
    elif status == "working":
        headline = f"待办提醒处理中：模型成功 {model_success} 项，飞书已发送 {feishu_sent} 条。"
    else:
        parts: list[str] = []
        if feishu_failed:
            parts.append(f"飞书失败 {feishu_failed} 条")
        if feishu_unknown:
            parts.append(f"飞书结果未知 {feishu_unknown} 条")
        if model_failed:
            parts.append(f"摘要失败 {model_failed} 条")
        detail = "，".join(parts) if parts else "存在未知异常"
        headline = f"待办提醒需要处理：{detail}。"

    return {
        "status": status,
        "headline": headline,
        "frequency_text": _DONE_SCAN_FREQUENCY_TEXT,
        "last_scan_at": schedule.get("last_scan_at"),
        "next_scan_at": schedule.get("next_run_at"),
        "oa_pending_count": oa_pending_count,
        "model_name": settings.llm.ollama_model,
        "model_enabled": settings.llm.enabled,
        "feishu_enabled": settings.feishu.enabled,
        "feishu_config_status": validate_feishu_runtime_config(settings),
        "model_success": int(model_success),
        "model_fallback": int(model_fallback),
        "model_failed": int(model_failed),
        "feishu_sent": feishu_sent,
        "feishu_failed": feishu_failed,
        "feishu_unknown": feishu_unknown,
        "last_feishu_success_at": last_feishu_success_at,
    }


def _attention_list(done: dict, pending: dict) -> list[dict[str, Any]]:
    """聚合“需要处理”的条目，只列明确动作与入口（spec §6.1）。"""
    items: list[dict[str, Any]] = []
    done_attention = done.get("failed_items", 0) + done.get("review_items", 0)
    if done_attention > 0:
        items.append({
            "label": f"{done_attention} 项已办需要处理（下载 / 归类 / 复核）",
            "severity": "error",
            "jump": "done",
            "filter": "attention",
        })
    if pending.get("feishu_failed", 0) > 0:
        items.append({
            "label": f"{pending['feishu_failed']} 条飞书发送失败",
            "severity": "error",
            "jump": "pending",
            "filter": "feishu_failed",
        })
    if pending.get("feishu_unknown", 0) > 0:
        items.append({
            "label": f"{pending['feishu_unknown']} 条飞书发送结果未知",
            "severity": "error",
            "jump": "pending",
            "filter": "feishu_unknown",
        })
    if pending.get("model_failed", 0) > 0:
        items.append({
            "label": f"{pending['model_failed']} 条待办摘要失败",
            "severity": "error",
            "jump": "pending",
            "filter": "summary_failed",
        })
    return items


def _overall_status(done: dict, pending: dict, attention: list[dict]) -> str:
    """顶部总体结论状态（spec §6.1）。前端按该状态渲染中文横幅。"""
    if attention:
        return "attention"
    if done.get("status") == "completed" and pending.get("status") in {"normal", "fallback_used"}:
        return "normal"
    return "working"


def local_delivery_progress(settings: Settings, session=None) -> dict[str, Any]:
    """Read one atomic batch snapshot; never infer success from processing count."""
    from oa_knowledge.web.local_conversion import read_local_conversion, read_pipeline_conversion
    pipeline = read_pipeline_conversion(settings, session)
    if pipeline is not None:
        return pipeline
    live = read_local_conversion(settings, session)
    if live is not None:
        return live
    try:
        paths = list((settings.data_root / 'runs').glob('local-markdown-*/summary.json'))
        if not paths:
            return {'available': False, 'message': '尚无本地批量交付台账'}
        path = max(paths, key=lambda p: p.stat().st_mtime)
        raw = json.loads(path.read_text(encoding='utf-8'))
        fields = ('scope_done_items', 'processed', 'excluded', 'complete_new_or_updated',
                  'complete_reused', 'partial', 'final_needs_review', 'failed_or_missing',
                  'awaiting_evidence', 'not_processed', 'attachment_markdown', 'item_indexes')
        result = {key: raw[key] for key in fields}
        if any(type(value) is not int or value < 0 for value in result.values()):
            raise ValueError('invalid counts')
        states = ('excluded', 'complete_new_or_updated', 'complete_reused', 'partial',
                  'final_needs_review', 'failed_or_missing', 'awaiting_evidence')
        if sum(result[key] for key in states) != result['processed'] or result['processed'] + result['not_processed'] != result['scope_done_items']:
            raise ValueError('inconsistent snapshot')
        updated = datetime.fromisoformat(raw['updated_at'])
        result.update(available=True, updated_at=updated.isoformat(),
                      stale=(datetime.now(timezone.utc) - updated).total_seconds() > 900)
        try:
            current = json.loads(path.with_name('current.json').read_text(encoding='utf-8'))
            result['stage'] = str(current.get('stage', 'unknown'))
        except (OSError, ValueError, TypeError):
            result['stage'] = 'unknown'
        return result
    except (OSError, ValueError, KeyError, TypeError):
        return {'available': False, 'message': '批量台账暂不可读或统计不一致，请稍后刷新'}


def simple_status(settings: Settings, *, engine=None) -> dict[str, Any]:
    """聚合极简业务状态。只读数据库与本地调度事实，不触碰任何 OA 内容。"""
    with managed_session(settings, engine) as session:
        schedule = schedule_status(settings, session=session, include_system_info=False)
        base = worker_activity(settings, session)
        manifests = session.execute(select(OAManifestItem.id, OAManifestItem.oa_item_key,
                                           OAManifestItem.processing_status, OAManifestItem.no_attachment_confirmed)).all()
        items, facts = done_overview_facts(session)
        task_facts = _latest_done_task_facts(session)
        done = _done_summary(
            session, schedule, items=items, facts=facts, manifests=manifests, task_facts=task_facts,
        )
        pending = _pending_summary(session, settings, schedule)
        oa_activity = oa_activity_card(base, schedule)
        workflows = _workflow_summaries(
            session, settings, schedule, items=items, facts=facts, manifests=manifests, task_facts=task_facts,
        )
        attention = _attention_list({"failed_items": workflows["archive"]["failed"]}, pending)
        for count, status, label in (
            (workflows["markdown"]["failed"], "failed", "Markdown 交付失败"),
            (workflows["markdown"]["review"], "needs_review", "文档交付需人工核对"),
            (workflows["markdown"]["partial"], "partial", "Markdown 部分交付"),
        ):
            if count:
                matches = [row for row in facts.values() if row["status"] == status]
                breakdown = None
                if status == "needs_review":
                    source = sum(row["reason"] == "分类需要人工复核" for row in matches)
                    converted = sum(row["reason"] == "分类需要人工复核" and 0 < row["expected"] == row["successful"] for row in matches)
                    breakdown = f"来源待核对 {source} 项，其中 {converted} 项附件已全部转为 Markdown。原件证据待核对 {len(matches) - source} 项。"
                elif status == "partial":
                    unsupported = sum(row["unsupported"] > 0 for row in matches)
                    breakdown = f"{unsupported} 项含暂不支持转换的附件；其余 {len(matches) - unsupported} 项缺少有效附件输出或索引。"
                attention.append({"label": f"{count} 项{label}", "detail": breakdown, "severity": "warning" if status == "partial" else "error", "jump": "markdown", "filter": status})
        check = integrity_snapshot(settings)
        overall_status = _overall_status(done, pending, attention)
        if check and any(value for key, value in check.items() if key not in {"checked", "checked_at"}):
            overall_status = "attention"
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "overall_status": overall_status,
            "done": done,
            "pending": pending,
            **workflows,
            "oa_activity": oa_activity,
            "attention": attention,
            "local_delivery": local_delivery_progress(settings, session),
            **({"integrity_check": check} if check else {}),
        }
