import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.db.models import OAManifestItem
from oa_knowledge.source_library import _corporate_evidence, classify_library_item
from test_archive_classification import specification
from test_source_library import setup_case, enable_external_routing


@pytest.mark.parametrize('title', [
    '【征求意见】合成集团对外捐赠管理办法(由甲原发)(由乙原发)',
    '征求《合成集团基金业务监督管理办法(试行)》意见（第二次）',
    '【意见征求】征求《合成集团董事管理办法（征求意见稿）》意见',
    '关于征求《合成集团董事管理办法（征求意见稿）》意见的通知',
    '关于征求安全制度及《《合成集团建设工程质量抽检、巡检管理办法》》修订稿的意见',
    '合成集团项目跟投管理办法（试行）（征求意见稿）',
])
def test_explicit_policy_owner_resolves_group_source(tmp_path, title):
    settings, engine = setup_case(tmp_path, title, '普通附件')
    with Session(engine) as db:
        enable_external_routing(db)
        result = classify_library_item(db, settings, db.scalar(select(OAManifestItem)))
        assert result['archive_category_id'] == 'GROUP'
        assert result['archive_organization'] == '合成集团'
        assert not result['needs_review']


@pytest.mark.parametrize('title', [
    '关于报送《合成集团基金业务管理办法》反馈材料的申请',
    '关于学习合成集团基金业务管理办法的通知',
    '合成集团基金业务管理办法学习测试',
    '关于向合成集团征求材料的申请',
])
def test_reference_or_training_title_does_not_establish_policy_source(title):
    assert not _corporate_evidence(ArchiveRules(specification()), title, [])
