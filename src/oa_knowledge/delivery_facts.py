"""Shared delivery evidence and visibility rules for workers, reports and views."""
from __future__ import annotations

from collections import defaultdict
import hashlib
import json
from typing import Any
from collections.abc import Callable

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from oa_knowledge.db.models import (
    ArchivedFile, ClassificationDecision, MarkdownExport, MarkdownTask,
    OAItem, OAManifestItem, ParseJob, ItemDeliveryProjection, TitleScreeningOverride,
)
from oa_knowledge.source_roles import MARKDOWN_SOURCE_ROLES


VERIFICATION_LABELS = {
    "source_mismatch": "原件校验异常，需核对版本",
    "missing": "Markdown 文件缺失",
    "mismatch": "Markdown 内容与交付记录不一致",
    "missing_assets": "Markdown 引用的图片缺失",
    "unreadable": "无法读取 Markdown 文件",
    "unindexed": "已生成 Markdown，尚未建立搜索索引",
}


def delivery_facts(session: Session, item: OAItem, *, checks: dict[int, str] | None = None) -> dict[str, Any]:
    return _compute_facts(session, [item], include_attachment_status=True, checks=checks)[item.id]


def _chunks(values: list | tuple | set, size: int = 500):
    seq = list(values)
    for idx in range(0, len(seq), size):
        yield seq[idx : idx + size]


def classification_facts(session: Session, keys, *, attachments_only: bool):
    """Resolve effective classification without loading attachment delivery history."""
    decisions = {}
    for key_chunk in _chunks(keys):
        for row in session.execute(
            select(ClassificationDecision.oa_item_key, ClassificationDecision.classification_status).where(
                ClassificationDecision.oa_item_key.in_(key_chunk), ClassificationDecision.is_current.is_(True),
            )
        ):
            decisions[row.oa_item_key] = row
    source_decisions = {}
    if attachments_only:
        from oa_knowledge.db.models import ArchiveClassificationPlan, ArchiveClassificationResult
        plan = session.scalar(select(ArchiveClassificationPlan).where(ArchiveClassificationPlan.active.is_(True)))
        from oa_knowledge.archive_classification import library_result_priority
        if plan is not None:
            for key_chunk in _chunks(keys):
                for record in session.scalars(select(ArchiveClassificationResult).where(
                    ArchiveClassificationResult.plan_id == plan.id, ArchiveClassificationResult.oa_item_key.in_(key_chunk)
                ).order_by(ArchiveClassificationResult.id)):
                    payload = json.loads(record.result_json)
                    previous = source_decisions.get(record.oa_item_key)
                    if previous is None or (
                        library_result_priority(payload), bool(payload.get("library_metadata"))
                    ) >= (
                        library_result_priority(previous), bool(previous.get("library_metadata"))
                    ):
                        source_decisions[record.oa_item_key] = payload
    result = {}
    for key in keys:
        decision = decisions.get(key)
        classification = decision.classification_status if decision else "unknown"
        source_decision = source_decisions.get(key, {})
        if source_decision:
            classification = source_decision.get('classification_status','unknown')
            if classification in {'needs_confirmation','source_pending'}:
                classification = 'needs_review'
        result[key] = classification, source_decision
    return result


def delivery_facts_map(
    session: Session, items: list[OAItem] | None = None,
    *, include_attachment_status: bool = False, file_exists: Callable[[str], bool] | None = None,
) -> dict[int, dict[str, Any]]:
    """Load facts in batches; legacy exports may identify only their source file."""
    if items is None:
        items = list(session.scalars(select(OAItem).where(OAItem.source_channel == "done")))
    if not items:
        return {}
    if include_attachment_status or file_exists is not None:
        return _compute_facts(session, items, include_attachment_status, file_exists)
    by_key = {}
    for keys in _chunks([item.oa_item_key for item in items]):
        for key, payload in session.execute(select(
            ItemDeliveryProjection.oa_item_key, ItemDeliveryProjection.facts_json,
        ).where(ItemDeliveryProjection.oa_item_key.in_(keys))):
            by_key[key] = json.loads(payload)
    missing = [item for item in items if item.oa_item_key not in by_key]
    result = {item.id: by_key[item.oa_item_key] for item in items if item.oa_item_key in by_key}
    if missing:
        result.update(_compute_facts(session, missing))
    return result


def done_overview_facts(session: Session):
    """Read the overview's item identifiers and persisted facts in one query."""
    items = session.execute(select(
        OAItem.id, OAItem.oa_item_key, OAItem.pipeline_status, ItemDeliveryProjection.facts_json,
    ).outerjoin(ItemDeliveryProjection, ItemDeliveryProjection.oa_item_key == OAItem.oa_item_key)
      .where(OAItem.source_channel == "done")).all()
    facts = {item.id: json.loads(item.facts_json) for item in items if item.facts_json is not None}
    missing = [item for item in items if item.facts_json is None]
    if missing:
        facts.update(_compute_facts(session, missing))
    return items, facts


def search_policy(session, *, load_rules=True):
    from oa_knowledge.db.models import TitleScreeningPlan
    from oa_knowledge.title_screening import TitleRules

    spec = session.scalar(select(TitleScreeningPlan.spec_json).where(TitleScreeningPlan.active.is_(True)))
    if spec is None:
        return "none", None
    return hashlib.sha256(spec.encode()).hexdigest(), TitleRules(json.loads(spec)) if load_rules else None


def screening_actions(session, keys):
    actions = {}
    for chunk in _chunks(keys):
        actions.update(session.execute(
            select(TitleScreeningOverride.oa_item_key, TitleScreeningOverride.action)
            .where(TitleScreeningOverride.oa_item_key.in_(chunk)).order_by(TitleScreeningOverride.id)
        ).all())
    return actions


def search_visible(classification_status, manifest, rules, override=None):
    if classification_status == "excluded":
        return False
    if override and override != "inherit":
        return override != "skip"
    if manifest is None:
        return True
    if manifest.processing_status == "skipped" or manifest.matched_exclusion_keyword:
        return False
    return rules is None or rules.evaluate(manifest)["action"] != "skip"


def refresh_missing_delivery_facts(session: Session, *, limit: int = 50) -> int:
    """Fill one batch of absent projections inside the caller's write transaction."""
    policy, rules = search_policy(session)
    missing = select(ItemDeliveryProjection.oa_item_key).where(
        ItemDeliveryProjection.oa_item_key == OAItem.oa_item_key, ItemDeliveryProjection.search_policy == policy,
    )
    items = list(session.scalars(select(OAItem).where(
        OAItem.source_channel == "done", ~missing.exists(),
    ).order_by(OAItem.id).limit(limit)))
    if items:
        materialize_delivery_facts(session, items, policy_and_rules=(policy, rules))
    return len(items)


def materialize_delivery_facts(session, items, *, policy_and_rules=None):
    """Replace projections in the same write transaction as the underlying facts."""
    from sqlalchemy.dialects.sqlite import insert

    computed = _compute_facts(session, items)
    actions = screening_actions(session, [item.oa_item_key for item in items])
    policy, rules = policy_and_rules or search_policy(session)
    manifests = {}
    for keys in _chunks([item.oa_item_key for item in items]):
        manifests.update((row.oa_item_key, row) for row in session.scalars(
            select(OAManifestItem).where(OAManifestItem.oa_item_key.in_(keys))
        ))
    rows = [
        {"oa_item_key": item.oa_item_key, "status": computed[item.id]["status"],
         "search_policy": policy, "search_visible": search_visible(
             computed[item.id]["classification_status"], manifests.get(item.oa_item_key), rules,
             actions.get(item.oa_item_key)),
         "facts_json": json.dumps(computed[item.id], ensure_ascii=False)}
        for item in items
    ]
    if rows:
        stmt = insert(ItemDeliveryProjection)
        session.execute(stmt.on_conflict_do_update(
            index_elements=["oa_item_key"],
            set_={"status": stmt.excluded.status, "facts_json": stmt.excluded.facts_json,
                  "search_policy": stmt.excluded.search_policy, "search_visible": stmt.excluded.search_visible},
        ), rows)


def _compute_facts(session, items, include_attachment_status=False, file_exists=None, *, checks=None):
    item_ids = [item.id for item in items]
    keys = [item.oa_item_key for item in items]
    from oa_knowledge.source_library import attachment_only_library
    attachments_only = attachment_only_library(session)
    manifests = {}
    for key_chunk in _chunks(keys):
        for row in session.execute(
            select(OAManifestItem.oa_item_key, OAManifestItem.processing_status,
                   OAManifestItem.no_attachment_confirmed).where(OAManifestItem.oa_item_key.in_(key_chunk))
        ):
            manifests[row.oa_item_key] = row
    classifications = classification_facts(session, keys, attachments_only=attachments_only)
    # "primary" is the pre-role-migration source attachment role.
    files = []
    for id_chunk in _chunks(item_ids):
        files.extend(session.execute(select(ArchivedFile.id, ArchivedFile.oa_item_id, ArchivedFile.sha256).where(
            ArchivedFile.oa_item_id.in_(id_chunk),
            ArchivedFile.file_role.in_((*MARKDOWN_SOURCE_ROLES, "primary")),
        )))
    file_ids = {file.id for file in files}
    files_by_item: dict[int, list] = defaultdict(list)
    for file in files:
        files_by_item[file.oa_item_id].append(file)
    exports_by_file: dict[int, list] = defaultdict(list)
    indexes_by_item: dict[int, list] = defaultdict(list)
    seen_exports: list = []
    if len(item_ids) + len(file_ids) <= 800:
        seen_exports.extend(session.execute(select(
            MarkdownExport.id, MarkdownExport.oa_item_id, MarkdownExport.source_file_id, MarkdownExport.document_kind,
            MarkdownExport.status, MarkdownExport.source_sha256, MarkdownExport.markdown_relpath, MarkdownExport.updated_at,
        ).where(or_(
            MarkdownExport.oa_item_id.in_(item_ids), MarkdownExport.source_file_id.in_(file_ids),
        ))))
    else:
        for id_chunk in _chunks(item_ids):
            seen_exports.extend(session.execute(select(
                MarkdownExport.id, MarkdownExport.oa_item_id, MarkdownExport.source_file_id, MarkdownExport.document_kind,
                MarkdownExport.status, MarkdownExport.source_sha256, MarkdownExport.markdown_relpath, MarkdownExport.updated_at,
            ).where(MarkdownExport.oa_item_id.in_(id_chunk))))
        for fid_chunk in _chunks(file_ids):
            seen_exports.extend(session.execute(select(
                MarkdownExport.id, MarkdownExport.oa_item_id, MarkdownExport.source_file_id, MarkdownExport.document_kind,
                MarkdownExport.status, MarkdownExport.source_sha256, MarkdownExport.markdown_relpath, MarkdownExport.updated_at,
            ).where(MarkdownExport.source_file_id.in_(fid_chunk))))
    deduped_exports = list({row.id: row for row in seen_exports}.values())
    deduped_exports.sort(key=lambda row: (row.updated_at.timestamp() if row.updated_at else 0.0, row.id), reverse=True)
    for export in deduped_exports:
        if export.document_kind == "item_index":
            indexes_by_item[export.oa_item_id].append(export)
        elif export.source_file_id in file_ids:
            exports_by_file[export.source_file_id].append(export)
    latest_job_by_file = {}
    for fid_chunk in _chunks(file_ids):
        for job in session.execute(select(ParseJob.file_id, ParseJob.status, ParseJob.error_code)
                                   .where(ParseJob.file_id.in_(fid_chunk)).order_by(ParseJob.id.desc())):
            latest_job_by_file.setdefault(job.file_id, job)
        legacy_only = [file_id for file_id in fid_chunk if file_id not in latest_job_by_file]
        if not legacy_only:
            continue
        for task in session.execute(select(MarkdownTask.source_file_id, MarkdownTask.status)
                                    .where(MarkdownTask.source_file_id.in_(legacy_only)).order_by(MarkdownTask.id.desc())):
            latest_job_by_file.setdefault(task.source_file_id, task)

    result = {}
    for item in items:
        manifest = manifests.get(item.oa_item_key)
        processing = manifest.processing_status if manifest else item.pipeline_status
        classification, source_decision = classifications[item.oa_item_key]
        indexes = indexes_by_item[item.id]
        index = indexes[0] if indexes else None
        sources = files_by_item[item.id]
        successful = unsupported = failed = running = 0
        attachment_status = {}
        invalid_files = unindexed = 0
        for file in sources:
            exports = exports_by_file[file.id]
            current_export = exports[0] if exports else None
            problem = checks.get(current_export.id) if checks and current_export else None
            if problem and problem != "unindexed":
                invalid_files += 1
                attachment_status[file.id] = VERIFICATION_LABELS[problem]
                continue
            if current_export and current_export.status == "success" and (not file.sha256 or current_export.source_sha256 == file.sha256) and (
                file_exists is None or file_exists(current_export.markdown_relpath)):
                successful += 1
                if include_attachment_status:
                    attachment_status[file.id] = VERIFICATION_LABELS[problem] if problem else "已生成 Markdown"
                    unindexed += problem == "unindexed"
                continue  # A repaired delivery supersedes previous parser attempts.
            latest_job = latest_job_by_file.get(file.id)
            statuses = {latest_job.status} if latest_job else set()
            if current_export and "running" not in statuses:
                statuses.add(current_export.status)
            unsupported += bool(statuses & {"unsupported", "skipped"})
            failed += "failed" in statuses
            running += "running" in statuses
            if include_attachment_status:
                layout_review = (latest_job is not None and latest_job.status == "skipped"
                                 and getattr(latest_job, "error_code", None) == "word_scan_layout_requires_review")
                attachment_status[file.id] = (
                    "扫描版 Word 需人工复核版式" if layout_review else
                    "转换失败" if "failed" in statuses else
                    "暂不支持转换" if statuses & {"unsupported", "skipped"} else
                    "转换中" if "running" in statuses else
                    "原件已变更，需重新转换" if current_export and file.sha256 and current_export.source_sha256 != file.sha256 else
                    "尚无有效 Markdown"
                )
        index_status = index.status if index else "pending"
        if index and index_status == "success" and file_exists is not None and not file_exists(index.markdown_relpath):
            index_status = "pending"
        index_failed = index_status == "failed"
        has_index = index_status == "success"
        if attachments_only:
            index_status, index_failed, has_index = 'not_required', False, False
        no_attachment = bool(manifest and processing == "no_attachment" and manifest.no_attachment_confirmed)
        if processing == "depth_limit_reached":
            status, reason = "needs_review", "容器层级超过上限，需人工确认"
        elif processing == "no_attachment" and not no_attachment:
            status, reason = "needs_review", "未发现附件，但缺少无附件确认，请重新核对归档"
        elif processing == "skipped" or classification == "excluded":
            status, reason = "excluded", "已按规则排除"
        elif attachments_only and no_attachment and not sources:
            # There is no knowledge document to classify or publish. Keep the
            # unresolved source metadata, but do not invent a delivery blocker.
            status, reason = "complete", None
        elif classification == "needs_review":
            status, reason = "needs_review", "分类需要人工复核"
        elif failed or index_failed:
            status, reason = "failed", "附件 Markdown 转换失败" if attachments_only else "Markdown 转换或索引交付失败"
        elif invalid_files or unindexed:
            status, reason = "partial", "本地 Markdown 文件核验异常" if invalid_files else "搜索索引尚未建立"
        elif unsupported:
            status, reason = "partial", "存在暂不支持转换的附件"
        elif running or index_status == "running":
            status, reason = "working", "正在转换 Markdown"
        elif manifest and processing not in {"downloaded", "no_attachment"}:
            status, reason = "pending", "等待原件归档核验"
        elif (attachments_only or has_index) and successful == len(sources) and (sources or no_attachment):
            status, reason = "complete", None
        elif successful or (has_index and sources):
            status, reason = "partial", "附件 Markdown 尚未全部交付" if attachments_only else "附件 Markdown 或事项索引尚未全部交付"
        else:
            status, reason = "pending", "等待附件交付证据或无附件确认" if has_index else "等待 Markdown 交付"
        result[item.id] = {
            "status": status, "expected": len(sources), "successful": successful,
            "unsupported": unsupported, "failed": failed,
            "index_status": index_status,
            "index_relpath": index.markdown_relpath if index and has_index else None,
            "index_required": not attachments_only,
            "classification_status": classification, "reason": reason,
            "archive_category_id": source_decision.get('archive_category_id'),
            "source_review_reason": source_decision.get("classification_reason") if status == "needs_review" and reason == "分类需要人工复核" else None,
            **({"attachment_status": attachment_status} if include_attachment_status else {}),
            **({"invalid_files": invalid_files, "unindexed": unindexed} if checks is not None else {}),
        }
    return result
