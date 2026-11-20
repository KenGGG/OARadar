import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.db.models import OAManifestItem
from oa_knowledge.source_library import classify_library_item
from test_source_library import setup_case


@pytest.mark.parametrize('title', [
    '内部事项呈批表（采购合成纪念品）',
    '内部事项呈批表(转发合成培训材料)',
    '内部事项呈批表（采购合成纪念品）(合成人 2026-11-04 09:30)',
    '内部事项呈批表-转发合成培训材料',
])
def test_explicit_internal_form_keeps_supporting_external_document(tmp_path, title):
    settings, engine = setup_case(tmp_path, title, '发文单位：合成监管局\n外部参考材料')
    with Session(engine) as db:
        result = classify_library_item(db, settings, db.scalar(select(OAManifestItem)))
        assert result['archive_category_id'] == 'SELF'
        assert not result['needs_review']


def test_external_notice_quoting_internal_form_stays_external(tmp_path):
    settings, engine = setup_case(tmp_path, '关于印发《内部事项呈批表（合成事项）》的通知',
                                  '发文单位：合成监管局\n合成通知正文')
    with Session(engine) as db:
        result = classify_library_item(db, settings, db.scalar(select(OAManifestItem)))
        assert result['archive_category_id'] == 'EXTERNAL'
