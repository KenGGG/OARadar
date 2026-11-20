import hashlib
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.db.models import ArchivedFile, OAManifestItem
from oa_knowledge.source_library import classify_library_item
from test_source_library import setup_case


def test_verified_formal_body_beats_reference_attachment(tmp_path, monkeypatch):
    settings, engine = setup_case(tmp_path, '合成通知', '发文单位：合成集团')
    from oa_knowledge.source_markdown import service
    original_active = service._active_artifact
    body = '发文单位：合成监管局\n合成参考文件'
    path = settings.cache_root / 'synthetic-reference.md'
    path.write_text(body, encoding='utf8')
    reference = SimpleNamespace(source_sha256='b' * 64, output_relpath=path.name,
        product_sha256=hashlib.sha256(path.read_bytes()).hexdigest(), id=999)
    with Session(engine) as db:
        primary = db.scalar(select(ArchivedFile))
        primary.file_role = 'official_body'
        extra = ArchivedFile(oa_item_id=primary.oa_item_id, attachment_key='synthetic-ref',
            source_container_key='root',
            file_role='official_attachment', original_name='合成监管局关于参考事项的通知.pdf',
            download_status='verified', sha256='b' * 64)
        db.add(extra)
        db.flush()
        reference_id = extra.id
        monkeypatch.setattr(service, '_active_artifact', lambda session, source:
            reference if source.id == reference_id else original_active(session, source))
        result = classify_library_item(db, settings, db.scalar(select(OAManifestItem)))
        assert result['archive_category_id'] == 'GROUP'
        assert not result['needs_review']
        primary.file_role = 'direct_attachment'
        db.flush()
        changed = classify_library_item(db, settings, db.scalar(select(OAManifestItem)))
        assert changed['archive_category_id'] == 'UNKNOWN'
        assert changed['needs_review']
    engine.dispose()
