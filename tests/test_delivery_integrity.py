import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from oa_knowledge.classification_refresh import RefreshMonitor, refresh_classification
from oa_knowledge.db.models import ArchivedFile, OAManifestItem
from oa_knowledge.db.readiness import require_ready
from oa_knowledge.delivery_integrity import delivery_integrity
from oa_knowledge.delivery_repair import repair_local_delivery
from oa_knowledge.source_markdown.service import publish_active_artifact
from test_source_library import setup_case


def test_repair_cli_defaults_to_read_only_and_requires_idle_maintenance(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from oa_knowledge.ops.cli import app
    from oa_knowledge.db.models import PipelineTask
    settings, engine = setup_case(tmp_path, "Synthetic", "synthetic text")
    monkeypatch.setattr("oa_knowledge.ops.cli.load_settings", lambda _: settings)
    calls = []
    monkeypatch.setattr("oa_knowledge.delivery_repair.repair_local_delivery",
                        lambda *_: calls.append(True) or {"counts": {}})
    runner = CliRunner()
    try:
        result = runner.invoke(app, ["repair-delivery"])
        assert result.exit_code == 0 and not json.loads(result.stdout)["applied"]
        assert runner.invoke(app, ["repair-delivery", "--apply"]).exit_code == 2
        settings.runtime_root.mkdir(parents=True, exist_ok=True)
        (settings.runtime_root / "delivery.maintenance").touch()
        with Session(engine) as db:
            task = PipelineTask(queue_name="markdown_delivery", stage="classify", priority=50,
                                logical_item_key="synthetic", status="running", idempotency_key="synthetic")
            db.add(task)
            db.commit()
            assert runner.invoke(app, ["repair-delivery", "--apply"]).exit_code == 2
            assert not calls
            task.status = "completed"
            db.commit()
        result = runner.invoke(app, ["repair-delivery", "--apply"])
        assert result.exit_code == 0 and json.loads(result.stdout)["applied"] and calls == [True]
    finally:
        engine.dispose()


def test_projection_guard_refuses_partial_database(tmp_path):
    settings, engine = setup_case(tmp_path, "Synthetic", "example")
    try:
        require_ready(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP TABLE item_delivery_projection")
        with pytest.raises(RuntimeError, match="migrate"):
            require_ready(engine)
    finally:
        engine.dispose()


def test_scan_verifies_complete_items_and_preserves_edits(tmp_path):
    settings, engine = setup_case(tmp_path, "合成测试", "普通合成文档")
    try:
        with Session(engine) as db:
            source = db.scalar(select(ArchivedFile))
            record = publish_active_artifact(db, settings, source.id)
            db.commit()
            path = settings.workspace_root / record.markdown_relpath
        assert not delivery_integrity(settings, engine)[1]
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM markdown_search_index"))
        assert delivery_integrity(settings, engine)[0]["unindexed"] == 1
        assert repair_local_delivery(settings, engine)["counts"]["reindexed"] == 1
        path.write_text("manual edits", encoding="utf8")
        assert delivery_integrity(settings, engine, save=True)[0]["mismatch"] == 1
        assert repair_local_delivery(settings, engine)["counts"]["manual_review"] == 1
        assert path.read_text(encoding="utf8") == "manual edits"
        path.unlink()
        assert delivery_integrity(settings, engine)[0]["missing"] == 1
        assert repair_local_delivery(settings, engine)["counts"]["published_cached"] == 1
        assert not delivery_integrity(settings, engine)[1]
        with engine.begin() as conn:
            conn.execute(text("UPDATE markdown_exports SET source_sha256='different'"))
        assert delivery_integrity(settings, engine)[0]["source_mismatch"] == 1
        assert repair_local_delivery(settings, engine)["counts"]["manual_review"] == 1
    finally:
        engine.dispose()


def test_failure_backoff_bounded_until_input_changes(tmp_path, monkeypatch):
    settings, engine = setup_case(tmp_path, "合成测试", "普通合成文档")
    state_path = settings.runtime_root / "classification-refresh.json"

    def fail(*args, **kwargs):
        raise PermissionError("do not log file content")

    monkeypatch.setattr("oa_knowledge.classification_refresh.classify_library_item", fail)
    try:
        for attempt in range(1, 4):
            assert refresh_classification(settings, engine)["failed"] == 1
            assert refresh_classification(settings, engine)["evaluated"] == 0
            state = json.loads(state_path.read_text())
            failure = next(iter(state["failures"].values()))
            assert refresh_classification(
                settings, engine, target_keys=set(state["failures"])
            )["evaluated"] == 0
            assert failure["attempts"] == attempt
            assert failure["needs_review"] == (attempt == 3)
            assert "do not log" not in str(failure)
            if attempt < 3:
                failure["retry_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
                state_path.write_text(json.dumps(state))
        monkeypatch.undo()
        with Session(engine) as db:
            row = db.scalar(select(OAManifestItem))
            key = row.oa_item_key
            row.sender = "synthetic update"
            db.commit()
        stats = refresh_classification(settings, engine)
        assert stats["evaluated"] == 1 and not stats["failed"]
        assert not json.loads(state_path.read_text())["failures"]
        assert refresh_classification(settings, engine, target_keys={key})["evaluated"] == 0
        monitor = RefreshMonitor()
        assert monitor.due(settings)
        monitor.finished(settings, stats)
        assert not monitor.due(settings)
    finally:
        engine.dispose()


def test_multiframe_jpeg_is_submitted_as_one_local_pdf(tmp_path, monkeypatch):
    from PIL import Image
    import fitz
    from oa_knowledge.parsers import mineru_parser
    path = tmp_path / "multi.jpg"
    Image.new("RGB", (64, 64), "red").save(
        path, format="MPO", save_all=True, append_images=[Image.new("RGB", (32, 32), "blue")]
    )
    original = path.read_bytes()

    def submit(file, settings, parse_method):
        assert file.suffix == ".pdf" and parse_method == "ocr"
        with fitz.open(file) as document:
            return len(document)

    monkeypatch.setattr(mineru_parser, "_request_parse", submit)
    assert mineru_parser._request_image_aware(path, None, tmp_path, "auto") == 2
    assert path.read_bytes() == original and not (tmp_path / "frames.pdf").exists()
