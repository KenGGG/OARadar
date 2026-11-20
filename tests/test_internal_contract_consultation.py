import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.db.models import OAManifestItem
from oa_knowledge.source_library import _internal_contract_consultation, classify_library_item
from test_archive_classification import specification
from test_source_library import setup_case
from test_library_review_evidence import add_preview

TITLE = '关于征求示例服务合同修订意见的通知'
BODY = '各位领导：\n现就业务系统服务合同展开意见征集，请各位领导于本周内回复同意或提出修改意见。\n组织人事部\n2026年11月5日'
CONTRACT = '合成服务合同\n甲方：合成租赁\n乙方：合成供应商'


def test_contract_party_and_signed_internal_consultation_resolve_self(tmp_path):
    settings, engine = setup_case(tmp_path, TITLE, CONTRACT)
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem)); add_preview(db, row, BODY)
        result = classify_library_item(db, settings, row)
        assert result['archive_category_id'] == 'SELF'
        assert not result['needs_review']


@pytest.mark.parametrize('title,body,contract', [
    ('【文件传阅】'+TITLE, BODY, CONTRACT),
    (TITLE, BODY.replace('组织人事部', '合成集团'), CONTRACT),
    (TITLE, BODY, CONTRACT.replace('甲方：合成租赁', '参考单位：合成租赁')),
    (TITLE, '参考模板\n'+BODY, CONTRACT),
])
def test_a_party_mention_or_forwarded_template_is_insufficient(title, body, contract):
    assert not _internal_contract_consultation(ArchiveRules(specification()), title, [body], [contract])
