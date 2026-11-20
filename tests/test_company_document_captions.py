import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.db.models import OAManifestItem
from oa_knowledge.source_library import classify_library_item, _corporate_evidence
from oa_knowledge.archive_classification import ArchiveRules
from test_archive_classification import specification
from test_source_library import setup_case, enable_external_routing


@pytest.mark.parametrize('joined', [False, True])
@pytest.mark.parametrize('caption', ['立项申请书', '董事会议题申请书', '出差申请表', '租后检查及资产分类', '业务方案变更', '项目评审', '经营租赁业务工作指引（试行）',
    '租赁物余值管理办法（试行）', '《超额利润奖方案》补充细则', '职业经理人实施方案', '本月财务风险指标任务完成情况的报告'])
def test_known_company_letterhead_and_document_caption_identify_self(tmp_path, caption, joined):
    separator = '' if joined else '\n\n'
    settings, engine = setup_case(tmp_path, '合成事项', '**合成租赁**' + separator + '**' + caption + '**\n\n合成正文')
    with Session(engine) as db:
        enable_external_routing(db)
        result = classify_library_item(db, settings, db.scalar(select(OAManifestItem)))
        assert result['archive_category_id'] == 'SELF'
        assert result['archive_organization'] == '合成租赁'
        assert not result['needs_review']


@pytest.mark.parametrize('body', ['参考模板\n合成租赁\n经营租赁工作指引',
    '甲方：合成租赁\n合成业务管理办法', '合成租赁\n法定代表人：合成人\n合成合同', '合成租赁\n风险管理部'])
def test_reference_and_contract_parties_do_not_establish_company_letterhead(body):
    assert not _corporate_evidence(ArchiveRules(specification()), '', [body])
