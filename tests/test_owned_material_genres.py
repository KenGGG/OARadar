import pytest
from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.source_library import _corporate_evidence, _internal_body_context
from test_archive_classification import specification


def test_relay_names_configured_group_as_source_of_submission_request():
    rules = ArchiveRules(specification())
    owner = rules.spec['mappings']['group_organizations'][0]
    body = '附件为合成集团发来的资料提交要求，需在周五前汇总。'
    assert _corporate_evidence(rules, '第二批资料', [body]) == [('GROUP', owner)]
    assert not _corporate_evidence(rules, '第二批资料', [body.replace('合成集团', '未知单位')])
    assert not _corporate_evidence(rules, '第二批资料', [body.replace('合成集团', '合成集团合作企业')])
    spec = specification()
    spec['mappings']['external_organizations'][0]['issuer_name_pattern'] = '合成集团办公室'
    assert not _corporate_evidence(ArchiveRules(spec), '第二批资料', [body.replace('合成集团', '合成集团办公室')])
    assert not _corporate_evidence(rules, '第二批资料', [body.replace('发来的', '所需的')])


def test_group_evidence_request_matches_topics_and_consolidated_sheet():
    spec = specification()
    area = ArchiveRules(spec).regional.terms
    owner = spec['mappings']['group_organizations'][0]
    owner['issuer_name_pattern'] = f'{area.group_brand}金服'
    rules = ArchiveRules(spec)
    title = '关于项目跟踪、协助企业申报材料提供的事宜'
    body = '根据金服通知，金服拟制定项目跟踪、协助企业申报方案。请收集2025年项目跟踪、协助企业申报材料。'
    sheet = f'| {area.group_brand}金服及下属企业项目跟踪区内企业佐证材料汇总表 |'
    assert _corporate_evidence(rules, title, [body, sheet]) == [('GROUP', owner)]
    assert not _corporate_evidence(rules, title, [body.replace('企业申报', '其他事项'), sheet])
    assert not _corporate_evidence(rules, title, [body, sheet.replace('项目跟踪', '其他事项')])


def test_company_caption_recognizes_full_name_after_short_alias():
    spec = specification()
    owner = spec['mappings']['self_organization']
    owner['issuer_name_pattern'] = '合成|合成租赁'
    rules = ArchiveRules(spec)
    assert _corporate_evidence(rules, '合成租赁通讯录', []) == [('SELF', owner)]
    assert not _corporate_evidence(rules, '合成租赁供应商通讯录', [])


def test_group_form_update_requires_matching_caption_and_signature_year():
    spec = specification()
    owner = spec['mappings']['group_organizations'][0]
    owner['issuer_name_pattern'] = '合成控股|合成控股有限公司'
    rules = ArchiveRules(spec)
    title = '集团风控中心关于更新《合成业务呈批表》的通知'
    text = ('附：合成控股有限公司风控中心通知原文：各企业：风控中心更新了项目报备呈批表模板。\n'
            '附件：合成业务呈批表（2025年版）\n集团风险控制中心\n2025年8月1日')
    assert _corporate_evidence(rules, title, [text]) == [('GROUP', owner)]
    assert not _corporate_evidence(rules, title, [text.replace('合成业务', '其他业务')])
    assert not _corporate_evidence(rules, title, [text.replace('2025年版', '2024年版')])
    groups = spec['mappings']['group_organizations']
    groups.append({**owner, 'id': 'G2', 'name': '另一合成集团'})
    for order in (groups, list(reversed(groups))):
        spec['mappings']['group_organizations'] = order
        assert not _corporate_evidence(ArchiveRules(spec), title, [text])


@pytest.mark.parametrize('version', ['2.0', '3.1.4'])
def test_group_product_brief_requires_same_version_in_request_and_heading(version):
    spec = specification()
    area = ArchiveRules(spec).regional.terms
    owner = spec['mappings']['group_organizations'][0]
    owner['issuer_name_pattern'] = f'{area.city}开发区控股集团有限公司'
    rules = ArchiveRules(spec)
    title = f'知识产权证券化{version}产品运营情况'
    request = f'根据集团纪检要求，请提供{title}。'
    brief = (f'# 关于{title}\n的简介\n公司于2097年6月推出试点产品。\n'
             f'试点方案由项目组统一管理。项目组委托{area.broker}证券负责承销，'
             f'由{area.city}{area.group_brand}融资租赁公司参与试点。')
    assert _corporate_evidence(rules, title, [request, brief]) == [('GROUP', owner)]
    assert not _corporate_evidence(rules, title, [request.replace(version, '9.9'), brief])
    assert not _corporate_evidence(rules, title, [request, brief.replace(version, '9.9')])


@pytest.mark.parametrize('title', ['合成租赁通讯录（更新至2026年11月）',
    '合成租赁工会委员会消费帮扶数据统计', '《合成租赁工会在职会员合成救助实施办法》征求意见稿'])
def test_explicit_registered_owner_and_document_genre_establish_source(title):
    found = _corporate_evidence(ArchiveRules(specification()), title, [])
    assert [(category, record['name']) for category, record in found] == [('SELF', '合成租赁')]


@pytest.mark.parametrize('title', ['关于获取合成租赁通讯录的通知', '参考《合成租赁合成救助实施办法》征求意见稿',
    '《合成租赁合成救助实施办法》的外部评议', '陌生企业工会委员会消费帮扶数据统计'])
def test_mentions_quoted_references_and_unregistered_owners_are_not_sources(title):
    assert not _corporate_evidence(ArchiveRules(specification()), title, [])


def test_explicit_internal_consultation_requires_signed_department_and_date():
    title = '关于合成监管细则公司内部征求意见事项的通知'
    body = '各位领导：\n烦请结合业务实际提出相关建议反馈，以便统一进行反馈。\n运营管理部\n2026年11月5日'
    assert _internal_body_context(title, [body])
    assert not _internal_body_context('关于外部征求意见的通知', [body])
    assert not _internal_body_context(title, [body.replace('运营管理部\n2026年11月5日', '')])
    assert not _internal_body_context(title, ['转发\n'+body])
