import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.db.models import OAManifestItem
from oa_knowledge.source_library import _internal_minutes, classify_library_item
from test_archive_classification import specification
from test_source_library import setup_case
from test_library_review_evidence import add_preview

TITLE='业务工作会议纪要（〔2026〕12号）'
HEADER='业务工作会议纪要\n〔2026〕12号\n会议时间：2026年11月5日下午\n会议地点：公司大会议室\n主 持：合成人\n出 席：业务一部全体成员\n记 录：合成人\n'
CLOSING='\n抄送：公司总经理\n内部发送：业务条线全体人员\n2026年11月5日印发'


def test_matching_authored_record_and_internal_dispatch_resolve_source(tmp_path):
    settings,engine=setup_case(tmp_path,TITLE,HEADER+'合成正文'+CLOSING)
    with Session(engine) as db:
        row=db.scalar(select(OAManifestItem));add_preview(db,row,HEADER+'正文详见附件。')
        result=classify_library_item(db,settings,row)
        assert result['archive_category_id']=='SELF' and not result['needs_review']


@pytest.mark.parametrize('title,narrative,document', [
    ('【文件传阅】'+TITLE,HEADER,HEADER+CLOSING),
    (TITLE+'(由合成人原发)',HEADER,HEADER),
    (TITLE,HEADER.replace('公司大会议室','外部会场'),HEADER+CLOSING),
    (TITLE,HEADER.replace('业务一部','业务二部'),HEADER+CLOSING),
    (TITLE,HEADER,HEADER+CLOSING.replace('内部发送：业务条线全体人员','')),
    (TITLE,HEADER,HEADER.replace('12号','13号')+CLOSING),
    (TITLE,HEADER,'模板\n'+HEADER+CLOSING),
    (TITLE,HEADER,HEADER+CLOSING+'\n合成集团\n2026年11月5日'),
    (TITLE,HEADER,'外部合成有限公司\n'+HEADER+CLOSING),
])
def test_insufficient_or_foreign_minutes_do_not_become_our_workflow(title,narrative,document):
    assert not _internal_minutes(ArchiveRules(specification()),title,[narrative],[document])


def test_original_sender_marker_alone_does_not_change_a_proven_internal_document():
    assert _internal_minutes(ArchiveRules(specification()),TITLE+'(由合成人原发)',[HEADER],[HEADER+CLOSING])
