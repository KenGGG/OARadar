import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.db.models import OAManifestItem
from oa_knowledge.source_library import classify_library_item
from test_source_library import setup_case


@pytest.mark.parametrize('prefix', ['\n' * 30, '![](synthetic.png)\n\n' * 20])
def test_blank_and_image_lines_do_not_hide_primary_document_number(tmp_path, prefix):
    settings, engine = setup_case(tmp_path, '合成材料', prefix + '合监〔2026〕1号\n关于合成事项的通知')
    with Session(engine) as db:
        result = classify_library_item(db, settings, db.scalar(select(OAManifestItem)))
        assert result['archive_category_id'] == 'EXTERNAL'
        assert not result['needs_review']
    engine.dispose()


def test_blank_lines_do_not_turn_citation_into_primary_code(tmp_path):
    settings, engine = setup_case(tmp_path, '合成材料', '\n' * 30 + '根据合监〔2026〕1号办理。')
    with Session(engine) as db:
        result = classify_library_item(db, settings, db.scalar(select(OAManifestItem)))
        assert result['archive_category_id'] == 'UNKNOWN'
    engine.dispose()
