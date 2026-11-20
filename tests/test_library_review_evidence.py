import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.db.models import ArchivedFile, OAManifestItem, TitleReviewEvidence
from oa_knowledge.source_library import classify_library_item
from oa_knowledge.title_screening import title_hash
from test_source_library import setup_case


def add_preview(db, row, body, **overrides):
    payload = {'source': 'oa_body_preview', 'body': body, 'body_truncated': False, **overrides}
    db.add(TitleReviewEvidence(oa_item_key=row.oa_item_key, title_sha256=title_hash(row.title),
                              payload_json=json.dumps(payload, ensure_ascii=False)))
    db.flush()


def test_explicit_preview_issuer_resolves_source_and_invalidates_cache(tmp_path):
    settings, engine = setup_case(tmp_path, '合成材料', '普通附件内容')
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem))
        before = classify_library_item(db, settings, row)
        assert before['archive_category_id'] == 'UNKNOWN'
        add_preview(db, row, '发文单位：合成监管局\n合成正文')
        resolved = classify_library_item(db, settings, row)
        assert resolved['archive_category_id'] == 'EXTERNAL'
        assert not resolved['needs_review']
        add_preview(db, row, '发文单位：合成集团\n合成正文')
        assert classify_library_item(db, settings, row)['archive_category_id'] == 'GROUP'


def test_preview_mentions_truncation_and_stale_title_do_not_resolve_source(tmp_path):
    settings, engine = setup_case(tmp_path, '合成材料', '普通附件内容')
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem))
        for body, overrides in [
            ('发起人：合成监管局\n根据合成监管局要求办理', {}),
            ('发文单位：合成监管局', {'body_truncated': True}),
            ('发文单位：合成监管局', {'source': 'unverified'}),
        ]:
            add_preview(db, row, body, **overrides)
            assert classify_library_item(db, settings, row)['archive_category_id'] == 'UNKNOWN'
        add_preview(db, row, '发文单位：合成监管局')
        row.title = '修改后的合成材料'
        assert classify_library_item(db, settings, row)['archive_category_id'] == 'UNKNOWN'


def test_verified_official_body_retains_priority_over_preview(tmp_path):
    settings, engine = setup_case(tmp_path, '合成材料', '发文单位：合成集团')
    with Session(engine) as db:
        db.scalar(select(ArchivedFile)).file_role = 'official_body'
        row = db.scalar(select(OAManifestItem))
        add_preview(db, row, '发文单位：合成监管局')
        assert classify_library_item(db, settings, row)['archive_category_id'] == 'GROUP'


def test_preview_standalone_signature_with_date_resolves_source(tmp_path):
    settings, engine = setup_case(tmp_path, '合成材料', '普通附件内容')
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem))
        add_preview(db, row, '合成正文\n合成监管局\n2026年10月1日')
        assert classify_library_item(db, settings, row)['archive_category_id'] == 'EXTERNAL'


def test_relay_cover_does_not_identify_original_issuer(tmp_path):
    settings, engine = setup_case(tmp_path, '【文件传阅】关于合成事项的通知(由合成人原发)', '普通附件内容')
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem))
        add_preview(db, row, 'cap4\n合成集团文件传阅单（含二级企业）\n基础信息\n经办人\n合成集团\n2026年10月1日')
        result = classify_library_item(db, settings, row)
        assert result['archive_category_id'] != 'GROUP'
        assert result['needs_review']


def test_relay_cover_cannot_override_verified_original_attachment(tmp_path):
    settings, engine = setup_case(tmp_path, '【文件传阅】关于合成事项的通知', '发文单位：合成监管局\n原文内容')
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem))
        add_preview(db, row, '合成集团文件传阅单\n合成集团\n2026年10月1日')
        result = classify_library_item(db, settings, row)
        assert result['archive_category_id'] == 'EXTERNAL'
        assert not result['needs_review']


def test_archived_relay_cover_is_not_source_evidence(tmp_path):
    settings, engine = setup_case(tmp_path, '【文件传阅】关于合成事项的通知', '合成集团文件传阅单\n合成集团\n2026年10月1日')
    with Session(engine) as db:
        db.scalar(select(ArchivedFile)).original_name = '合成集团文件传阅单.pdf'
        row = db.scalar(select(OAManifestItem))
        assert classify_library_item(db, settings, row)['needs_review']
