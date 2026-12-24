"""Synthetic database facts must not turn an index into complete delivery."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from oa_knowledge.config import load_settings
from oa_knowledge.db.models import (
    ArchivedFile, Base, ClassificationDecision, ClassificationRun,
    MarkdownExport, MarkdownTask, OAItem, OAManifestItem, ParseJob,
    PipelineTask,
)
from oa_knowledge.web.simple_status import (
    _attention_list, _done_simple_status_map, _done_summary, _pending_summary,
    _workflow_summaries,
)
from oa_knowledge.web.delivery_facts import delivery_facts, delivery_facts_map


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as value:
        yield value
    engine.dispose()


def _item(session, key="synthetic", processing_status="downloaded"):
    item = OAItem(oa_item_key=key, title="合成事项", source_channel="done",
                  pipeline_status=processing_status)
    manifest = OAManifestItem(oa_item_key=key, title="合成事项", list_page=1,
                              processing_status=processing_status, no_attachment_confirmed=processing_status == "no_attachment")
    session.add_all([item, manifest])
    session.flush()
    return item, manifest


def test_confirmed_empty_attachment_only_item_needs_no_source_review(session):
    import json
    from oa_knowledge.db.models import ArchiveClassificationPlan, ArchiveClassificationResult
    item, manifest = _item(session, processing_status='no_attachment')
    plan = ArchiveClassificationPlan(version='synthetic', spec_json=json.dumps({'delivery': {'attachments_only': True}}), source_sha256='0'*64, active=True)
    session.add(plan); session.flush()
    session.add(ArchiveClassificationResult(plan_id=plan.id, oa_item_key=item.oa_item_key,
        input_sha256='1'*64, result_json=json.dumps({'classification_status':'needs_confirmation','archive_category_id':'UNKNOWN'})))
    session.flush()
    facts = delivery_facts(session, item)
    assert facts['status'] == 'complete'
    assert facts['classification_status'] == 'needs_review'
    assert facts['expected'] == 0 and facts['index_required'] is False
    manifest.no_attachment_confirmed = False
    session.flush()
    assert delivery_facts(session, item)['status'] == 'needs_review'


def test_newer_library_decision_beats_later_legacy_write(session):
    import json
    from oa_knowledge.db.models import ArchiveClassificationPlan, ArchiveClassificationResult

    item, _ = _item(session)
    plan = ArchiveClassificationPlan(version="synthetic", spec_json=json.dumps({"delivery": {"attachments_only": True}}), source_sha256="0" * 64, active=True)
    session.add(plan)
    session.flush()
    current = {"library_revision": "five-category-source-180", "library_metadata": True,
               "classification_status": "classified", "archive_category_id": "GROUP"}
    stale = {"classification_status": "needs_confirmation", "archive_category_id": "UNKNOWN"}
    for index, value in enumerate((current, stale), 1):
        session.add(ArchiveClassificationResult(plan_id=plan.id, oa_item_key=item.oa_item_key,
                    input_sha256=str(index) * 64, result_json=json.dumps(value)))
    file = _file(session, item)
    _export(session, item, file)
    facts = delivery_facts(session, item)
    assert facts["archive_category_id"] == "GROUP"
    assert facts["classification_status"] == "classified"
    assert facts["status"] == "complete"


def _file(session, item, key="one"):
    file = ArchivedFile(oa_item_id=item.id, original_name="synthetic.pdf",
                        attachment_key=key, file_role="direct_attachment",
                        source_container_key="synthetic", download_status="downloaded")
    session.add(file)
    session.flush()
    return file


def _export(session, item, file=None, status="success", legacy=False):
    export = MarkdownExport(
        oa_item_id=None if legacy else item.id,
        source_file_id=file.id if file else None,
        document_kind="attachment" if file else "item_index",
        source_sha256="0" * 64, source_relpath="synthetic/source",
        markdown_relpath=f"synthetic/{item.id}/{file.id if file else 'index'}.md",
        parse_engine="synthetic", parse_engine_version="v1", parse_config_hash="synthetic",
        schema_version="v1", status=status,
    )
    session.add(export)
    session.flush()
    return export


def _pipeline_task(session, key, queue, stage, status, *, recoverable=True):
    task = PipelineTask(
        queue_name=queue, priority=10 if queue == "realtime_done" else 50,
        logical_item_key=key, stage=stage, status=status,
        idempotency_key=f"synthetic:{key}:{queue}:{stage}:{status}",
        recoverable=recoverable,
    )
    session.add(task)
    session.flush()
    return task


def test_failed_download_task_is_attention_not_waiting(session):
    _, manifest = _item(session, processing_status="pending_download")
    _pipeline_task(session, manifest.oa_item_key, "realtime_done", "done_capture_and_archive", "failed")
    state, _, reason = _done_simple_status_map(session)[manifest.id]
    assert state == "attention"
    assert reason == "原件下载失败"


def test_nightly_file_check_downgrades_missing_source_markdown(session):
    item, _ = _item(session)
    source = _file(session, item)
    _export(session, item)
    _export(session, item, source)

    facts = delivery_facts_map(session, [item], file_exists=lambda path: path.endswith("index.md"))[item.id]

    assert facts["status"] == "partial"
    assert facts["successful"] == 0
    assert facts["index_status"] == "success"

def test_missing_download_task_is_attention_not_waiting(session):
    _, manifest = _item(session, processing_status="pending_download")
    state, _, reason = _done_simple_status_map(session)[manifest.id]
    assert state == "attention"
    assert reason == "缺少原件下载任务"


def test_active_download_and_markdown_tasks_are_the_only_waiting_states(session):
    _, downloading = _item(session, key="synthetic-download", processing_status="pending_download")
    _pipeline_task(session, downloading.oa_item_key, "realtime_done", "done_capture_and_archive", "queued")
    _, markdown = _item(session, key="synthetic-markdown", processing_status="downloaded")
    _pipeline_task(session, markdown.oa_item_key, "markdown_delivery", "attachment_inventory", "running")
    states = _done_simple_status_map(session)
    assert states[downloading.id][:2] == ("waiting_download", "后台下载中")
    assert states[markdown.id][:2] == ("waiting_markdown", "后台 MD 处理中")


def test_active_download_repair_overrides_stale_manifest_failure(session, config_file):
    _, manifest = _item(session, key="synthetic-download-repair", processing_status="download_failed")
    _pipeline_task(session, manifest.oa_item_key, "realtime_done", "done_capture_and_archive", "queued")

    state, _, reason = _done_simple_status_map(session)[manifest.id]
    archive = _workflow_summaries(session, load_settings(config_file), {})["archive"]

    assert state == "waiting_download"
    assert reason is None
    assert archive["failed"] == 0
    assert archive["pending"] == 1


def test_scanned_word_layout_review_is_visible_in_attachment_details(session):
    item, _ = _item(session)
    file = _file(session, item)
    session.add(ParseJob(file_id=file.id, engine="synthetic", engine_version="v1",
                         config_hash="synthetic", status="skipped", error_code="word_scan_layout_requires_review"))
    session.flush()
    assert delivery_facts(session, item)["attachment_status"][file.id] == "扫描版 Word 需人工复核版式"


def test_terminal_markdown_failure_and_excluded_stale_task(session):
    _, failed = _item(session, key="synthetic-failed", processing_status="downloaded")
    _pipeline_task(session, failed.oa_item_key, "markdown_delivery", "parse", "failed", recoverable=False)
    _, excluded = _item(session, key="synthetic-excluded", processing_status="skipped")
    _pipeline_task(session, excluded.oa_item_key, "markdown_delivery", "parse", "failed", recoverable=False)
    states = _done_simple_status_map(session)
    assert states[failed.id][0] == "attention"
    assert states[failed.id][2] == "Markdown 交付失败"
    assert states[excluded.id][0] == "excluded"


def test_active_markdown_task_overrides_stale_delivery_failure(session):
    item, manifest = _item(session, key="synthetic-active-repair", processing_status="downloaded")
    _pipeline_task(session, item.oa_item_key, "markdown_delivery", "parse", "queued")

    state, _, reason = _done_simple_status_map(
        session, items=[item], facts={item.id: {"status": "failed", "unsupported": 0}},
    )[manifest.id]

    assert state == "waiting_markdown"
    assert reason is None


def test_workflow_summary_counts_active_repair_as_working_not_failed(session, config_file):
    item, _ = _item(session, key="synthetic-workflow-repair", processing_status="downloaded")
    file = _file(session, item)
    _export(session, item, file, status="failed")
    _pipeline_task(session, item.oa_item_key, "markdown_delivery", "parse", "queued")

    summary = _workflow_summaries(session, load_settings(config_file), {})["markdown"]

    assert summary["working"] == 1
    assert summary["failed"] == 0


@pytest.mark.parametrize("failure", ["missing", "export", "parse", "task", "unsupported"])
def test_successful_index_cannot_hide_missing_or_failed_source(session, failure):
    item, manifest = _item(session)
    file = _file(session, item)
    _export(session, item)
    if failure in {"export", "unsupported"}:
        _export(session, item, file, status="failed" if failure == "export" else "unsupported")
    elif failure == "parse":
        session.add(ParseJob(file_id=file.id, engine="synthetic", engine_version="v1",
                             config_hash="synthetic", status="failed"))
    elif failure == "task":
        session.add(MarkdownTask(source_file_id=file.id, schema_version="v1", status="failed"))
    session.flush()

    state = _done_simple_status_map(session)[manifest.id][0]
    assert state == "attention"
    assert _done_summary(session, {})["published_items"] == 0


def test_index_without_attachment_evidence_does_not_claim_completion(session):
    item, manifest = _item(session)
    _export(session, item)
    assert _done_simple_status_map(session)[manifest.id][0] == "attention"


def test_legacy_attachment_export_and_index_can_complete(session):
    item, manifest = _item(session)
    file = _file(session, item)
    _export(session, item, file, legacy=True)
    _export(session, item)
    assert _done_simple_status_map(session)[manifest.id][0] == "completed"


def test_confirmed_no_attachment_can_complete_with_index(session):
    item, manifest = _item(session, processing_status="no_attachment")
    _export(session, item)
    assert _done_simple_status_map(session)[manifest.id][0] == "completed"


def test_excluded_records_do_not_prevent_eligible_completion(session):
    item, _ = _item(session)
    _export(session, item, _file(session, item))
    _export(session, item)
    _item(session, "excluded", "skipped")
    summary = _done_summary(session, {})
    assert summary["status"] == "completed"
    assert summary["excluded"] == 1


def test_enabled_pending_without_execution_is_not_success(session, config_file):
    settings = load_settings(config_file)
    settings.feishu.enabled = True
    settings.llm.enabled = True
    summary = _pending_summary(session, settings, {})
    assert summary["status"] == "not_run"
    assert "发送成功" not in summary["headline"]


def test_disabled_pending_is_explicit(session, config_file):
    summary = _pending_summary(session, load_settings(config_file), {})
    assert summary["status"] == "disabled"
    assert summary["feishu_enabled"] is False
    assert summary["model_enabled"] is False


def test_pending_alerts_route_to_affected_records():
    alerts = _attention_list({"failed_items": 1}, {
        "feishu_failed": 2, "feishu_unknown": 3, "model_failed": 4,
    })
    assert [(alert["jump"], alert.get("filter")) for alert in alerts] == [
        ("done", "attention"), ("pending", "feishu_failed"),
        ("pending", "feishu_unknown"), ("pending", "summary_failed"),
    ]


@pytest.mark.parametrize("classification", ["needs_review", "excluded"])
def test_classification_blocks_complete_delivery(session, classification):
    item, manifest = _item(session)
    _export(session, item, _file(session, item))
    _export(session, item)
    run = ClassificationRun(
        run_id="synthetic", run_kind="full", input_signature="0" * 64,
        manifest_sha256="0" * 64, exclusion_policy_sha256="0" * 64,
        rule_version="v1", schema_version="v1", prompt_version="v1",
        model_name="synthetic", private_config_sha256="0" * 64,
    )
    session.add(run)
    session.flush()
    session.add(ClassificationDecision(
        classification_run_id=run.id, oa_item_key=item.oa_item_key,
        version=1, is_current=True, decision_input_sha256="0" * 64,
        decision_source="metadata_rule", classification_status=classification,
        content_integrity_status="ok", initiator_type="unknown",
        normalized_title="合成事项", classification_confidence=0,
        rule_version="v1", private_config_sha256="0" * 64,
    ))
    session.flush()
    facts = delivery_facts(session, item)
    assert facts["status"] == classification
    assert facts["classification_status"] == classification
    assert _done_simple_status_map(session)[manifest.id][0] == (
        "attention" if classification == "needs_review" else "excluded"
    )
    if classification == "needs_review":
        summary = _done_summary(session, {})
        assert summary["review_items"] == 1
        assert summary["failed_items"] == 0


def test_delivery_facts_count_attachments_and_not_index_as_success(session):
    item, _ = _item(session)
    _export(session, item, _file(session, item), legacy=True)
    _export(session, item, _file(session, item, "two"), status="unsupported")
    _file(session, item, "three")
    _export(session, item)
    facts = delivery_facts(session, item)
    assert facts["status"] == "partial"
    assert (facts["expected"], facts["successful"], facts["unsupported"], facts["failed"]) == (3, 1, 1, 0)
    assert facts["index_status"] == "success"
    assert facts["index_relpath"].endswith("/index.md")


def test_depth_limit_cannot_be_complete_even_with_all_exports(session):
    item, manifest = _item(session, processing_status="depth_limit_reached")
    _export(session, item, _file(session, item))
    _export(session, item)
    assert delivery_facts(session, item)["status"] == "needs_review"
    summary = _done_summary(session, {})
    assert summary["archive_complete"] == 0
    assert summary["download_issue_items"] == 1
    assert _done_simple_status_map(session)[manifest.id][0] == "attention"


def test_authentication_failure_is_actionable_not_a_download_queue(session):
    _, manifest = _item(session, processing_status="auth_required")
    assert _done_simple_status_map(session)[manifest.id][0] == "attention"


def test_archive_and_markdown_summaries_show_independent_outcomes(session, config_file):
    from oa_knowledge.web import simple_status as status_module
    item, _ = _item(session)
    _export(session, item, _file(session, item), status="unsupported")
    _export(session, item)
    _item(session, "excluded", "skipped")
    summaries = getattr(status_module, "_workflow_summaries", lambda *args: {})(
        session, load_settings(config_file), {"hourly_enabled": True, "next_run_at": "synthetic-next"},
    )
    assert "archive" in summaries and "markdown" in summaries
    assert summaries["archive"]["status"] == "completed"
    assert summaries["archive"]["complete"] == 1
    assert summaries["archive"]["excluded"] == 1
    assert summaries["markdown"]["status"] == "attention"
    assert summaries["markdown"]["complete"] == 0
    assert summaries["markdown"]["partial"] == 1
    assert summaries["markdown"]["unsupported_files"] == 1
    assert summaries["archive"]["next_run_at"] == "synthetic-next"


def test_success_of_one_pending_stage_does_not_claim_both_succeeded(session, config_file):
    settings = load_settings(config_file)
    settings.feishu.enabled = settings.llm.enabled = True
    summary = _pending_summary(session, settings, {"notifications": {"counts": {"sent": 1}}})
    assert summary["status"] == "working"
    assert "运行正常" not in summary["headline"]


def test_done_summary_counts_running_tasks_separately_from_waiting(session):
    item, _ = _item(session)
    file = _file(session, item)
    session.add(MarkdownTask(source_file_id=file.id, schema_version="v1", status="running"))
    session.flush()
    summary = _done_summary(session, {})
    assert summary["running_items"] == 1
    assert summary["queued_items"] == 0


def test_successful_current_export_supersedes_an_old_failed_parse(session):
    item, _ = _item(session)
    file = _file(session, item)
    session.add(ParseJob(file_id=file.id, engine="old", engine_version="1", config_hash="old", status="failed"))
    _export(session, item, file)
    _export(session, item)
    assert delivery_facts(session, item)["status"] == "complete"


def test_current_parser_supersedes_failed_legacy_task_for_same_attachment(session):
    item, _ = _item(session)
    file = _file(session, item)
    session.add(MarkdownTask(source_file_id=file.id, schema_version="v1", status="failed"))
    session.add(ParseJob(file_id=file.id, engine="synthetic", engine_version="1", config_hash="new", status="running"))
    session.flush()
    facts = delivery_facts(session, item)
    assert facts["failed"] == 0
    assert facts["attachment_status"][file.id] == "转换中"


def test_skipped_parse_is_partial_even_when_index_is_successful(session):
    item, _ = _item(session)
    file = _file(session, item)
    session.add(ParseJob(file_id=file.id, engine="old", engine_version="1", config_hash="old", status="skipped"))
    _export(session, item)
    facts = delivery_facts(session, item)
    assert facts["unsupported"] == 1
    assert facts["attachment_status"][file.id] == "暂不支持转换"


def test_changed_original_does_not_reuse_stale_successful_export(session):
    item, _ = _item(session)
    file = _file(session, item)
    file.sha256 = "1" * 64
    _export(session, item, file)
    _export(session, item)
    assert delivery_facts(session, item)["status"] != "complete"
    assert delivery_facts(session, item)["successful"] == 0


def test_unconfirmed_empty_inventory_needs_review_even_with_index(session):
    item, manifest = _item(session, processing_status="no_attachment")
    manifest.no_attachment_confirmed = False
    _export(session, item)
    assert delivery_facts(session, item)["status"] == "needs_review"
    summary = _done_summary(session, {})
    assert summary["archive_complete"] == 0
    assert summary["download_issue_items"] == 1

def test_materialized_delivery_matches_facts_and_invalidates_on_change(config_file):
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from oa_knowledge.config import load_settings
    from oa_knowledge.db.engine import create_db_engine
    from oa_knowledge.db.migrate import upgrade_database
    from oa_knowledge.db.models import ItemDeliveryProjection
    from oa_knowledge.web.delivery_facts import delivery_facts_map, refresh_missing_delivery_facts
    from test_workflow_console import seed_done

    settings = load_settings(config_file)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            item, manifest, _, _ = seed_done(session)
            before = delivery_facts_map(session, [item])
            assert refresh_missing_delivery_facts(session, limit=1) == 1
            assert refresh_missing_delivery_facts(session, limit=1) == 0
            session.commit()
            assert session.scalar(select(ItemDeliveryProjection.status)) == before[item.id]["status"]
            assert delivery_facts_map(session, [item]) == before
            manifest.processing_status = "depth_limit_reached"
            session.flush()
            assert session.scalar(select(ItemDeliveryProjection.status)) is None
            assert delivery_facts_map(session, [item])[item.id]["status"] == "needs_review"
            assert refresh_missing_delivery_facts(session) == 1
            assert session.scalar(select(ItemDeliveryProjection.status)) == "needs_review"
            session.rollback()
            assert delivery_facts_map(session, [item]) == before
    finally:
        engine.dispose()


def test_current_parse_and_delivery_supersede_historical_failures(session):
    item, manifest = _item(session)
    source = _file(session, item)
    for engine, status in (("old", "failed"), ("new", "running")):
        session.add(ParseJob(file_id=source.id, engine=engine, engine_version="1", config_hash=engine, status=status))
        session.flush()
    facts = delivery_facts(session, item)
    assert facts["failed"] == 0 and facts["attachment_status"][source.id] == "转换中"
    _export(session, item, source)
    _export(session, item)
    _pipeline_task(session, item.oa_item_key, "markdown_delivery", "parse", "failed")
    assert _done_simple_status_map(session)[manifest.id][0] == "completed"


def test_excluded_attachments_do_not_distort_delivery_totals(session, config_file):
    item, _ = _item(session, "included")
    excluded, _ = _item(session, "excluded", "skipped")
    _export(session, item, _file(session, item))
    _export(session, item)
    _export(session, excluded, _file(session, excluded), status="failed")
    summary = _workflow_summaries(session, load_settings(config_file), {})["markdown"]
    assert summary["eligible"] == summary["complete"] == 1
    assert summary["expected_files"] == summary["successful_files"] == 1
    assert summary["failed_files"] == 0 and summary["status"] == "completed"


def test_summary_distinguishes_running_task_from_queued(session):
    for key, task_status in (("active", "running"), ("next", "local_queued")):
        item, _ = _item(session, key)
        _pipeline_task(session, item.oa_item_key, "markdown_delivery", "parse", task_status)
    summary = _done_summary(session, {})
    assert summary["running_items"] == summary["queued_items"] == 1
