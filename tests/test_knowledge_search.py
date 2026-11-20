from pathlib import Path

from sqlalchemy.orm import Session

from oa_knowledge.archive_classification import CATEGORIES
from oa_knowledge.config import load_settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.models import ArchivedFile, Base, ClassificationDecision, ClassificationRun, MarkdownExport, OAItem, OAManifestItem
from oa_knowledge.web import knowledge_search


def test_search_matches_body_only_with_independent_source_and_tag_filters(config_file, monkeypatch):
    settings = load_settings(config_file)
    engine = create_db_engine(settings.database_path)
    Base.metadata.create_all(engine)
    source_dir = settings.markdown_export.source_markdown_dir
    with Session(engine) as session:
        for key, status, category in (("keep", "downloaded", "GROUP"), ("skip", "skipped", "GROUP"),
                ("other", "downloaded", "SELF"), ("unsafe", "downloaded", "GROUP"), ("excluded", "downloaded", "GROUP")):
            item = OAItem(oa_item_key=key, title="合成标题", source_channel="done")
            session.add_all([item, OAManifestItem(oa_item_key=key, title=item.title, list_page=1, processing_status=status)])
            session.flush()
            file = ArchivedFile(oa_item_id=item.id, attachment_key=key, original_name=f"{key}.txt",
                file_role="direct_attachment", source_container_key=key)
            session.add(file)
            session.flush()
            relative = source_dir / f"{key}.md" if key != "unsafe" else Path("outside/unsafe.md")
            if key == "keep":
                relative = Path(CATEGORIES["GROUP"]) / "synthetic" / "keep.md"
            export = MarkdownExport(oa_item_id=item.id, source_file_id=file.id, source_sha256="a" * 64,
                source_relpath=f"originals/{key}.txt", markdown_relpath=relative.as_posix(),
                parse_engine="synthetic", parse_engine_version="1", parse_config_hash="1", schema_version="1", status="success")
            session.add(export)
            if key == "keep":
                session.flush()
                export_id = export.id
            target = settings.workspace_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"---\narchive_category_id: {category}\ntags: [合成标签]\n---\n合成正文内容\n", encoding="utf-8")
        run = ClassificationRun(run_id="synthetic", run_kind="full", input_signature="0" * 64,
            manifest_sha256="0" * 64, exclusion_policy_sha256="0" * 64, rule_version="1",
            schema_version="1", prompt_version="1", model_name="synthetic", private_config_sha256="0" * 64)
        session.add(run)
        session.flush()
        session.add(ClassificationDecision(classification_run_id=run.id, oa_item_key="excluded",
            version=1, is_current=True, decision_input_sha256="0" * 64, decision_source="metadata_rule",
            classification_status="excluded", content_integrity_status="ok", initiator_type="unknown",
            normalized_title="合成标题", classification_confidence=0, rule_version="1", private_config_sha256="0" * 64))
        session.commit()
    engine.dispose()

    from oa_knowledge.web.workflow_views import markdown_document_path

    assert markdown_document_path(settings, export_id).read_text(encoding="utf8").endswith("合成正文内容\n")
    search = knowledge_search.search_knowledge
    result = search(settings, query="正文", category="GROUP", tag="合成标签", before=None)
    assert [item["filename"] for item in result["items"]] == ["keep.txt"]
    assert result["items"][0]["snippet"] == "合成正文内容"
    assert result["unavailable"] == 1
    assert result["next_cursor"] is None
    assert search(settings, query="合成标签", category="", tag="", before=None)["items"] == []

    monkeypatch.setattr(knowledge_search, "SCAN_LIMIT", 2)
    first = search(settings, query="正文", category="GROUP", tag="", before=None)
    assert first["items"] == []
    assert first["next_cursor"] is not None
    second = search(settings, query="正文", category="GROUP", tag="", before=first["next_cursor"])
    assert [item["filename"] for item in second["items"]] == ["keep.txt"]
    assert second["next_cursor"] is None

    monkeypatch.setattr(knowledge_search, "MAX_DOCUMENT_BYTES", 1)
    assert search(settings, query="正文", category="", tag="", before=first["next_cursor"])["unavailable"] == 2
