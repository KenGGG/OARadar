from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.db.models import OAManifestItem
from oa_knowledge.source_library import _external_evidence, classify_library_item
from test_archive_classification import specification
from test_source_library import setup_case


def test_bold_formal_signature_is_still_an_exact_agency():
    rules = ArchiveRules(specification())
    assert ('财政部', True) in _external_evidence(rules, '', [], ['**财政部**\n2026年11月4日'])
    assert not _external_evidence(rules, '', [], ['根据**财政部**关于合成事项的通知办理'])


def test_bold_explicit_issuer_label_is_classification_evidence(tmp_path):
    settings, engine = setup_case(tmp_path, '合成材料', '**发文单位：****合成集团**')
    with Session(engine) as db:
        result = classify_library_item(db, settings, db.scalar(select(OAManifestItem)))
        assert result['archive_category_id'] == 'GROUP'
        assert not result['needs_review']
    engine.dispose()
