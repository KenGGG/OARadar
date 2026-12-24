import pytest
from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.source_library import _corporate_evidence
from test_archive_classification import specification


def test_group_finance_notice_accepts_dated_short_name_with_enterprise_audience():
    spec = specification()
    spec['mappings']['group_organizations'][0]['issuer_name_pattern'] = '合成开发投资集团有限公司'
    rules = ArchiveRules(spec)
    body = '# 关于做好2025年度预算编制工作的通知\n## 各企业：\n现就预算编制工作通知如下：\n合成开发投资\n2025年7月'
    assert _corporate_evidence(rules, '', [body])[0][0] == 'GROUP'
    assert not _corporate_evidence(rules, '', [body.replace('各企业', '参会单位')])
    risk = '关于报送2025年财务风险预警指标的通知\n各部门、各企业：\n请按要求反馈。\n合成开发投资\n2025年7月\n合成开发投资集团有限公司'
    assert _corporate_evidence(rules, '', [risk])[0][0] == 'GROUP'
    assert not _corporate_evidence(rules, '', [risk.rsplit('\n', 1)[0]])
    training = risk.replace('财务风险预警指标', '企业培训计划')
    assert _corporate_evidence(rules, '', [training])[0][0] == 'GROUP'
    assert not _corporate_evidence(rules, '', [training.replace('合成开发投资集团有限公司', '合成租赁')])


def test_company_meeting_notice_requires_company_in_heading():
    assert evidence('# 合成租赁 会议通知\n合成会议正文')[0][0] == 'SELF'
    assert not evidence('# 会议通知\n参会单位：合成租赁')


def test_subsidiary_assessment_notice_requires_matching_group_and_audience():
    spec = specification()
    spec['mappings']['group_organizations'][0]['issuer_name_pattern'] = '合成集团有限公司'
    rules = ArchiveRules(spec)
    title = '关于合成集团有限公司下属企业2025年度考核办法的通知'
    body = title + '\n各企业：\n合成集团有限公司下属企业2025年度考核工作按以下办法实施。'
    assert _corporate_evidence(rules, title, [body])[0][0] == 'GROUP'
    assert not _corporate_evidence(rules, title, [body.replace('各企业', '参阅单位')])


def test_registered_discipline_committee_letterhead_identifies_group():
    body = '# 中共合成集团纪律检查委员会文件\n## 关于合成纪律要求的通知'
    assert evidence(body)[0][0] == 'GROUP'
    assert not evidence('参考附件\n' + body)


def test_special_meeting_minutes_heading_identifies_own_company():
    assert evidence('# 合成租赁专题会会议纪要\n合租〔2025〕1号')[0][0] == 'SELF'
    assert not evidence('# 合成项目专题会会议纪要\n参会单位：合成租赁')
    assert evidence('# 合成集团风控联席会议纪要\n〔2025〕1号')[0][0] == 'GROUP'
    assert evidence('# 合成租赁 周例会会议纪要\n合租〔2025〕1号')[0][0] == 'SELF'


def test_group_policy_consultation_requires_draft_and_signed_request():
    spec = specification()
    spec['mappings']['group_organizations'][0]['issuer_name_pattern'] = '澄川合成集团有限公司|合成集团'
    rules = ArchiveRules(spec)
    policy = '澄川合成集团有限公司合成项目准入机制实施方案'
    title = '关于' + policy + '征求意见的协同'
    draft = '**澄川合成集团有限公司合成项目**\n**准入机制实施方案**'
    request = '现向各企业征求意见。请通过OA提交反馈意见至企划部。\n合成集团张合成'
    assert _corporate_evidence(rules, title, [request, draft])[0][0] == 'GROUP'
    assert not _corporate_evidence(rules, title, [draft])
    assert not _corporate_evidence(rules, title, [request, draft.replace('合成集团', '外部集团')])


def test_group_personnel_dispatch_requires_each_notice_to_match_its_issuer():
    from oa_knowledge.source_library import _group_personnel_dispatch
    spec = specification()
    spec['source_priority'] = {'primary_group_document_code': True}
    spec['mappings']['group_organizations'].append({
        'id': 'G2', 'name': '合成成员', 'issuer_name_pattern': '合成成员', 'document_code_pattern': '合员',
    })
    rules = ArchiveRules(spec)
    title = '关于合成人员职务任免的通知'
    first = '# 合成集团文件\n合集〔2025〕1号\n## 关于合成人员免职的通知'
    second = '# 合成成员文件\n合员〔2025〕2号\n## 关于合成人员兼任职务的通知'
    assert _group_personnel_dispatch(rules, title, [first, second]) == ['合成集团', '合成成员']
    assert not _group_personnel_dispatch(rules, title, [first, second.replace('合成成员文件', '合成集团文件')])


def evidence(body):
    return _corporate_evidence(ArchiveRules(specification()), '合成事项', [body])


def test_undated_registered_company_closing_identifies_a_notice_issuer():
    found = evidence('关于开展合成交流活动的通知\n各部门：\n合成正文\n特此通知。\n附件：合成报名表\n合成集团\n（联系人：合成人）')
    assert [(category, record['name']) for category, record in found] == [('GROUP', '合成集团')]
    joined = evidence('关于开展合成交流活动的通知\n各部门：\n请提前签到。特此通知。\n2025年7月\n合成集团')
    assert [(category, record['name']) for category, record in joined] == [('GROUP', '合成集团')]


@pytest.mark.parametrize('body', [
    '关于合成事项的通知\n合作对象为合成集团\n特此通知。',
    '关于合成事项的通知\n根据通知办理\n合成集团\n（联系人：合成人）',
    '参考材料\n关于合成事项的通知\n特此通知。\n合成集团',
    '关于签订合成合同的说明\n特此通知。\n合成集团',
    '关于合成事项的通知\n合成集团\n特此通知。',
    '关于合成事项的通知\n正文提及“特此通知。”\n合成集团',
])
def test_mentions_contacts_templates_and_wrong_document_shapes_do_not_prove_issuer(body):
    assert not evidence(body)


def test_short_legal_name_requires_a_formal_dated_closing():
    spec = specification()
    record = spec['mappings']['group_organizations'][0]
    record['issuer_name_pattern'] = '合成开发投资集团有限公司'
    rules = ArchiveRules(spec)
    notice = '关于合成工作的通知\n各单位：\n特此通知。\n合成开发投资'
    assert _corporate_evidence(rules, '合成事项', [notice + '\n2025年7月'])[0][0] == 'GROUP'
    assert not _corporate_evidence(rules, '合成事项', [notice])
    assert _corporate_evidence(rules, '合成事项', [notice.replace('合成开发投资', '2025年7月1日\n合成开发投资')])[0][0] == 'GROUP'
    assert not _corporate_evidence(rules, '合成事项', [notice.replace('特此通知。', '合作单位如下：') + '\n2025年7月'])


def test_numbered_departmental_mail_identifies_the_own_company():
    document = '# 合成租赁业务条线电子邮件\n〔2025〕1 号\n## 关于印发《合成管理制度》的通知'
    assert evidence(document)[0][0] == 'SELF'
    assert not evidence(document.replace('〔2025〕1 号\n', ''))
    assert not evidence('参考资料\n' + document)
