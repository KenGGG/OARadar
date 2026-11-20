from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.db.models import ArchivedFile, OAManifestItem
from oa_knowledge.source_library import classify_library_item
from test_source_library import setup_case
from test_internal_body_source import enable_external_routing


def test_ocr_typo_cannot_create_a_second_institution_against_an_explicit_filename(tmp_path):
    body='<!-- source-text: local-windows-ocr -->\n\n澄川市合成安仝局关于合成事项的通知\n合成正文'
    settings,engine=setup_case(tmp_path,'合成事项',body)
    with Session(engine) as db:
        enable_external_routing(db)
        db.scalar(select(ArchivedFile)).original_name='澄川市合成安全局关于合成事项的通知.ofd'
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert result['archive_category_id']=='EXTERNAL' and not result['needs_review']
        assert result['source_organizations']==['澄川市合成安全局']


def test_unknown_ocr_institution_alone_is_not_a_verified_source(tmp_path):
    body='<!-- source-text: local-windows-ocr -->\n\n澄川市合成安仝局关于合成事项的通知\n合成正文'
    settings,engine=setup_case(tmp_path,'合成事项',body)
    with Session(engine) as db:
        enable_external_routing(db)
        result=classify_library_item(db,settings,db.scalar(select(OAManifestItem)))
        assert result['needs_review']
        assert '澄川市合成安仝局' not in result.get('source_organizations',[])
