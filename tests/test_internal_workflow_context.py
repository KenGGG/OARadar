import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.db.models import OAManifestItem
from oa_knowledge.source_library import classify_library_item, _self_form_body, _project_application_body, _internal_body_context
from oa_knowledge.archive_classification import ArchiveRules
from test_archive_classification import specification
from test_source_library import setup_case
from test_library_review_evidence import add_preview
from oa_knowledge.source_library.internal_records import internal_records_workflow


def test_audit_rectification_requires_assignment_and_numbered_evidence():
    from oa_knowledge.source_library.internal_records import _audit_and_procurement

    rules = ArchiveRules(specification())
    title = "审计整改任务分工"
    body = "根据审计取证单反馈，要求如下：请测试部牵头，各部门配合。将正式回复意见报送至合成办公室。"
    documents = ["审计取证单17—制度建设"]
    assert _audit_and_procurement(rules, title, [body], documents)
    assert not _audit_and_procurement(rules, title, [body], [])
    assert not _audit_and_procurement(rules, title, [body.replace("牵头", "知悉")], documents)


def test_audit_materials_require_company_roster_and_governance_records():
    rules = ArchiveRules(specification())
    roster = '## 员工信息维护\n| 员工编码 | 姓名 | 所属公司 | 所属部门 |\n| 1 | 合成员工 | 合成租赁 | 合成部门 |'
    agenda = '## 股东会目录\n关于审议合成公司章程的议案'
    body = ['请提供本次审计所需资料。']
    title = '第二批合成资料收集'
    assert internal_records_workflow(rules, title, body, [roster, agenda])
    assert not internal_records_workflow(rules, title, body, [roster])
    assert not internal_records_workflow(rules, title, body, [roster.replace('合成租赁', '外部机构'), agenda])
    assert not internal_records_workflow(rules, '转发' + title, body, [roster, agenda])


@pytest.mark.parametrize('title,body', [
    ('关于提供示例融资租赁业务流程的事项', '运营管理部：\n根据工作要求，我司需提供业务流程，请协助提供。'),
    ('关于提交审计示例材料的事项', '各位领导：\n根据审计要求，我司需提供项目材料。'),
    ('关于营销奖励申诉的确认', '公司于本月发布营销奖励结果，人力条线收到企划部门的申诉，申请补发奖金。'),
    ('采购管理办法修订稿征求意见', '各部门：\n公司近期拟对采购管理办法进行修订，请各部门反馈修改意见。'),
    ('关于业绩预测报送的通知', '合成领导：\n请通过OA经公司领导审批后，报送合成联系人。'),
    ('请协助提供风险金返还佐证材料', '请将经领导审核的材料通过OA发至组织人事部，谢谢。'),
    ('关于合成客户项目注销登记的申请', '各位领导：\n合成客户项目已正常结束，现申请注销登记，请审批！'),
    ('报送合成业务情况报告', '根据集团要求，需提供业务情况并汇总报送。妥否，呈领导批示。'),
    ('关于确认我司合成项目评级结果的回复', '各位领导：\n需我司确认跟踪评级结果，现拟邮件回复无异议，妥否，呈领导批示。'),
    ('业务一部廉政模拟风险排查防控清单', '业务一部廉政模拟风险排查防控清单\n妥否，呈领导批示。'),
    ('关于提供融资材料协同', '因办理合成客户业务，现请会计核算部协助提供材料，后续将按流程申请用印再外发。'),
])
def test_own_department_and_management_actions_resolve_source(tmp_path, title, body):
    settings, engine = setup_case(tmp_path, title, '普通参考资料')
    with Session(engine) as db:
        row=db.scalar(select(OAManifestItem));add_preview(db,row,body)
        result=classify_library_item(db,settings,row)
        assert result['archive_category_id']=='SELF' and not result['needs_review']
        assert result['matched_mapping_id']=='S'


def test_explicit_own_approval_form_has_priority_over_reference_code(tmp_path):
    settings, engine = setup_case(tmp_path, '关于合成事项的办理', '合集〔2026〕1号\n合成参考政策')
    with Session(engine) as db:
        row=db.scalar(select(OAManifestItem))
        add_preview(db,row,'合成租赁发文呈批表\n文件标题\n合成事项\n审批意见')
        result=classify_library_item(db,settings,row)
        assert result['archive_category_id']=='SELF' and result['classification_source']=='internal_form_owner'
        assert result['source_organization_verified'] and result['matched_mapping_id']=='S'


def test_project_registration_requires_all_fields_and_is_not_a_template(tmp_path):
    title='合成客户直接租赁项目'
    body='项目名称：合成项目\n主办项目经理：合成经办\n承租人：合成客户\n授信金额：合成金额'
    assert _project_application_body(title,[body])
    assert not _project_application_body(title,[body.replace('主办项目经理','联系人员')])
    assert not _project_application_body(title,["参考模板\n"+body])
    assert not _project_application_body(title+'培训模板',[body])
    settings, engine = setup_case(tmp_path,title,'普通附件')
    with Session(engine)as db:
        row=db.scalar(select(OAManifestItem));add_preview(db,row,body)
        assert classify_library_item(db,settings,row)['archive_category_id']=='SELF'


def test_other_company_forms_and_group_wide_instructions_do_not_identify_self():
    rules=ArchiveRules(specification())
    assert not _self_form_body(rules,'合成事项',['合成集团发文呈批表\n合成事项'])
    assert not _self_form_body(rules,'【文件传阅】合成事项',['合成租赁发文呈批表\n合成事项'])
    assert not _self_form_body(rules,'合成项目',['参考模板\n合成租赁\n立项申请书'])
    spec = specification()
    spec['mappings']['group_organizations'][0]['issuer_name_pattern'] = '合成租赁办公室'
    for heading in ('合成租赁办公室采购申请表', '合成租赁办公室\n采购申请表'):
        assert _self_form_body(rules, '合成事项', [heading])
        assert not _self_form_body(ArchiveRules(spec), '合成事项', [heading])
    assert not _internal_body_context('关于报送材料的通知',['各企业：\n我司要求各企业提供材料，经公司领导审核后报送。'])
    assert not _internal_body_context('关于提供材料协同', ['现请会计核算部协助提供材料。'])
    assert not _internal_body_context('关于提供材料协同', ['现请合成监管局协助提供材料，按流程申请用印再外发。'])
    assert not _internal_body_context('【文件传阅】关于提供材料协同', ['现请会计核算部协助提供材料，按流程申请用印再外发。'])


@pytest.mark.parametrize('title,prefix', [
    ('【文件传阅】关于合成项目的申请', ''),
    ('关于合成项目的申请', '参考模板\n'),
    ('关于合成项目的申请', '发文单位：合成集团\n'),
])
def test_explicit_approval_wording_does_not_override_forwarding_or_other_owner(tmp_path, title, prefix):
    settings, engine = setup_case(tmp_path, title, '普通参考资料')
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem))
        add_preview(db, row, prefix + '各位领导：\n现申请注销合成项目登记，请审批！')
        result = classify_library_item(db, settings, row)
        assert result['archive_category_id'] != 'SELF'
