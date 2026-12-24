"""有效 ParseArtifact 到唯一 Source Markdown 的发布测试。"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from oa_knowledge.config import Settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.migrate import upgrade_database
from oa_knowledge.db.models import ArchivedFile, ContentObject, MarkdownExport, OAItem, ParseArtifact, ParseJob
from oa_knowledge.source_markdown.service import publish_active_artifact


def _seed(tmp_path: Path):
    settings = Settings(app={"data_root": tmp_path / "data"})
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    original_relpath = "originals/done/2026/08/OA-SYNTHETIC/report.docx"
    original = settings.data_root / original_relpath
    original.parent.mkdir(parents=True)
    original.write_bytes(b"original-binary-content")
    artifact_body = "# 已解析正文\n\n这是唯一的来源内容。"
    artifact_path = settings.parse_work_root / "parse/item-1/document.md"
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text(artifact_body, encoding="utf-8")
    with Session(engine) as session:
        item = OAItem(
            oa_item_key="done:synthetic", source_channel="done", title="合成事项",
            archive_relpath="originals/done/2026/08/OA-SYNTHETIC",
        )
        session.add(item); session.flush()
        content = ContentObject(
            sha256=hashlib.sha256(original.read_bytes()).hexdigest(),
            size_bytes=original.stat().st_size,
        )
        session.add(content); session.flush()
        source = ArchivedFile(
            oa_item_id=item.id, attachment_key="source-1", file_role="direct_attachment",
            source_container_key="root", original_name="report.docx",
            local_relpath=original_relpath, download_status="verified",
            sha256=content.sha256, content_object_id=content.id,
        )
        session.add(source); session.flush()
        job = ParseJob(
            file_id=source.id, engine="synthetic", engine_version="1",
            config_hash="c" * 64, status="completed",
        )
        session.add(job); session.flush()
        artifact = ParseArtifact(
            parse_job_id=job.id, content_object_id=content.id, engine="synthetic",
            engine_version="1", output_relpath="work/parse/item-1/document.md",
            source_sha256=content.sha256,
            product_sha256=hashlib.sha256(artifact_path.read_bytes()).hexdigest(),
            config_hash="c" * 64, lifecycle_status="valid", quality_score=0.95,
        )
        session.add(artifact); session.flush()
        content.active_parse_artifact_id = artifact.id
        session.commit()
        source_id = source.id
    return settings, engine, source_id, artifact_path


def test_publish_uses_verified_bytes_if_product_changes_during_delivery(tmp_path, monkeypatch):
    settings, engine, source_id, product = _seed(tmp_path)
    original_read = Path.read_bytes

    def replace_after_read(path):
        result = original_read(path)
        if path == product:
            path.write_text("unverified replacement", encoding="utf-8")
        return result

    monkeypatch.setattr(Path, "read_bytes", replace_after_read)
    try:
        with Session(engine) as session:
            record = publish_active_artifact(session, settings, source_id)
            published = (settings.workspace_root / record.markdown_relpath).read_text(encoding="utf-8")
            assert "这是唯一的来源内容" in published
            assert "unverified replacement" not in published
            assert product.read_text(encoding="utf-8") == "unverified replacement"
    finally:
        engine.dispose()


def test_engine_specific_publication_rechecks_product_before_reuse(tmp_path: Path):
    from oa_knowledge.markdown_export.service import convert_file_id

    settings, engine, source_id, product = _seed(tmp_path)
    try:
        with Session(engine) as session:
            with pytest.raises(ValueError, match="engine mismatch"):
                convert_file_id(session, settings, source_id, engine="different")
            assert session.query(MarkdownExport).count() == 0
            assert convert_file_id(session, settings, source_id, engine="synthetic").success == 1
            session.commit()
            product.write_text("changed after publication", encoding="utf-8")
            with pytest.raises(ValueError, match="product hash mismatch"):
                convert_file_id(session, settings, source_id, engine="synthetic")
    finally:
        engine.dispose()


def test_screening_exclusion_blocks_conversion_and_publication(tmp_path: Path):
    from oa_knowledge.db.models import OAManifestItem
    from oa_knowledge.markdown_export.service import convert_file_id
    from oa_knowledge.pipeline import ParsePipeline
    settings, engine, source_id, artifact_path = _seed(tmp_path)
    with Session(engine) as session:
        session.add(OAManifestItem(oa_item_key='done:synthetic', title='合成排除流程',
                                  list_page=1, processing_status='skipped', matched_exclusion_keyword='synthetic-rule'))
        session.commit()
        for operation in (lambda: publish_active_artifact(session, settings, source_id),
                          lambda: convert_file_id(session, settings, source_id),
                          lambda: ParsePipeline(settings).enqueue(source_id, session=session)):
            with pytest.raises(ValueError, match='ATTACHMENT_EXCLUDED_BY_SCREENING'):
                operation()
        assert not session.query(MarkdownExport).count()
        assert artifact_path.is_file()


def test_duplicate_attachment_views_have_distinct_markdown_paths(tmp_path: Path) -> None:
    settings,engine,source_id,_=_seed(tmp_path)
    with Session(engine) as session:
        source=session.get(ArchivedFile,source_id)
        twin=ArchivedFile(oa_item_id=source.oa_item_id,attachment_key='synthetic-second',
            file_role=source.file_role,source_container_key=source.source_container_key,
            original_name=source.original_name,local_relpath=source.local_relpath,
            sha256=source.sha256,download_status='verified',content_object_id=source.content_object_id)
        session.add(twin);session.flush()
        first=publish_active_artifact(session,settings,source.id)
        second=publish_active_artifact(session,settings,twin.id)
        assert first.markdown_relpath!=second.markdown_relpath
        assert (settings.workspace_root/first.markdown_relpath).is_file()
        assert (settings.workspace_root/second.markdown_relpath).is_file()


def test_oa_form_checkbox_icons_preserve_state_without_network_assets(tmp_path: Path):
    settings, engine, source_id, artifact_path = _seed(tmp_path)
    body = '# Synthetic form\n\n![a](/seeyon/common/content/images/checkbox_browse.png?V=1) Option A\n\n![b](/seeyon/common/content/images/checkbox_checked_browse.png?V=1) Option B'
    artifact_path.write_text(body, encoding='utf8')
    with Session(engine) as session:
        artifact = session.query(ParseArtifact).one()
        artifact.product_sha256 = hashlib.sha256(artifact_path.read_bytes()).hexdigest()
        record = publish_active_artifact(session, settings, source_id)
        assert record.status == 'success'
        delivered = (settings.workspace_root/record.markdown_relpath).read_text(encoding='utf8')
        assert '[未勾选] Option A' in delivered
        assert '[已勾选] Option B' in delivered
        assert '/seeyon/common/content/images/' not in delivered
    engine.dispose()


def test_shared_content_reuses_artifact_across_distinct_parse_jobs(tmp_path: Path, monkeypatch):
    from oa_knowledge.pipeline import ParsePipeline
    settings, engine, source_id, artifact_path = _seed(tmp_path)
    monkeypatch.setattr('oa_knowledge.pipeline.preflight', lambda path: {})
    with Session(engine) as session:
        original = session.get(ArchivedFile, source_id)
        other = ArchivedFile(oa_item_id=original.oa_item_id, attachment_key='synthetic-shared',
            original_name=original.original_name, local_relpath=original.local_relpath,
            sha256=original.sha256, content_object_id=original.content_object_id,
            download_status='verified', file_role='direct_attachment', source_container_key='root')
        session.add(other);session.flush()
        job = ParseJob(file_id=other.id,engine='synthetic',engine_version='1',config_hash='',status='queued')
        session.add(job);session.flush();job_id=job.id;session.commit()
    result = ParsePipeline(settings,engine).run(job_id)
    assert result.output_path == artifact_path
    with Session(engine) as session:
        assert session.get(ParseJob,job_id).status == 'completed'
        assert session.query(ParseArtifact).count() == 1
    engine.dispose()


def test_publish_uses_active_artifact_and_never_reparses_original(monkeypatch, tmp_path: Path) -> None:
    settings, engine, source_id, artifact_path = _seed(tmp_path)
    (artifact_path.parent / 'other-oa.md').write_text('Unrelated synthetic OA', encoding='utf-8')
    monkeypatch.setattr(
        "oa_knowledge.markdown_export.service.parse_file",
        lambda *_args, **_kwargs: pytest.fail("source publication must not call parse_file"),
    )

    with Session(engine) as session:
        record = publish_active_artifact(session, settings, source_id)
        session.commit()
        destination = settings.workspace_root / record.markdown_relpath
        content = destination.read_text(encoding="utf-8")

    assert "这是唯一的来源内容。" in content
    assert "original-binary-content" not in content
    assert "parse_artifact_id:" in content
    assert "source_relpath: originals/done/" in content
    assert "[查看原件](" in content
    assert artifact_path.is_file()  # Classification and reruns share this verified product.
    assert not destination.with_name(destination.stem + '.assets').exists()


def test_default_delivery_reuses_valid_artifact_from_another_engine(tmp_path: Path) -> None:
    from oa_knowledge.pipeline import ParsePipeline

    settings, engine, source_id, artifact_path = _seed(tmp_path)
    with Session(engine) as session:
        artifact = session.query(ParseArtifact).one()
        job_id = artifact.parse_job_id
        session.query(ContentObject).one().active_parse_artifact_id = None
        session.commit()
    assert ParsePipeline(settings, engine).enqueue(source_id) == job_id
    with Session(engine) as session:
        assert session.query(ParseJob).count() == 1
        assert session.get(ParseJob, job_id).status == "completed"


def test_republish_restores_missing_delivered_image(tmp_path: Path) -> None:
    settings, engine, source_id, product = _seed(tmp_path)
    product.write_text("Synthetic ![example](figure.png)", encoding="utf8")
    (product.parent / "figure.png").write_bytes(b"synthetic image bytes")
    with Session(engine) as session:
        session.query(ParseArtifact).one().product_sha256 = hashlib.sha256(product.read_bytes()).hexdigest()
        record = publish_active_artifact(session, settings, source_id)
        session.commit()
        image = settings.workspace_root / record.assets_relpath / "figure.png"
        image.unlink()
        publish_active_artifact(session, settings, source_id)
        assert image.read_bytes() == b"synthetic image bytes"
    engine.dispose()


def test_missing_parser_images_are_not_reported_as_success(tmp_path: Path) -> None:
    settings, engine, source_id, artifact_path = _seed(tmp_path)
    artifact_path.write_text('Synthetic body ![](StrangeNoGraphicData)', encoding='utf-8')
    with Session(engine) as session:
        artifact = session.query(ParseArtifact).one()
        artifact.product_sha256 = hashlib.sha256(artifact_path.read_bytes()).hexdigest()
        session.commit()
        record = publish_active_artifact(session, settings, source_id)
        session.commit()
        body = (settings.markdown_root / record.markdown_relpath).read_text(encoding='utf-8')
        assert 'parse_status: failed' in body
        assert 'MISSING_IMAGE_ASSET' in body
        assert record.status == 'failed'


def test_same_artifact_is_idempotent_and_new_product_atomically_replaces(tmp_path: Path) -> None:
    settings, engine, source_id, artifact_path = _seed(tmp_path)
    with Session(engine) as session:
        first = publish_active_artifact(session, settings, source_id)
        session.commit()
        destination = settings.workspace_root / first.markdown_relpath
        first_id, first_attempts = first.id, first.attempts

        again = publish_active_artifact(session, settings, source_id)
        session.commit()
        assert again.id == first_id and again.attempts == first_attempts

        old = session.get(ParseArtifact, again.parse_artifact_id)
        old.lifecycle_status = "superseded"
        artifact_path.parent.mkdir(parents=True, exist_ok=True)
        artifact_path.write_text("# 新解析正文\n\n替换内容", encoding="utf-8")
        replacement = ParseArtifact(
            parse_job_id=old.parse_job_id, content_object_id=old.content_object_id,
            engine="synthetic", engine_version="2", output_relpath="work/parse/item-1/document.md",
            source_sha256=old.source_sha256,
            product_sha256=hashlib.sha256(artifact_path.read_bytes()).hexdigest(),
            config_hash="d" * 64, lifecycle_status="valid", quality_score=1.0,
        )
        session.add(replacement); session.flush()
        content_object = session.get(ContentObject, old.content_object_id)
        content_object.active_parse_artifact_id = replacement.id
        updated = publish_active_artifact(session, settings, source_id)
        session.commit()
        updated_id, updated_attempts = updated.id, updated.attempts

    assert updated_id == first_id and updated_attempts == first_attempts + 1
    assert "替换内容" in destination.read_text(encoding="utf-8")
    assert "唯一的来源内容" not in destination.read_text(encoding="utf-8")


def test_missing_valid_artifact_fails_without_creating_export(tmp_path: Path) -> None:
    settings, engine, source_id, _artifact_path = _seed(tmp_path)
    with Session(engine) as session:
        for artifact in session.query(ParseArtifact):
            artifact.lifecycle_status = "rejected"
        session.commit()

        with pytest.raises(FileNotFoundError, match="valid parse artifact"):
            publish_active_artifact(session, settings, source_id)
        assert session.query(MarkdownExport).count() == 0
