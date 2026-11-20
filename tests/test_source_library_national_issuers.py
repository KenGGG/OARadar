import pytest
from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.source_library import _external_evidence
from test_archive_classification import specification


def test_registered_company_union_form_identifies_its_owner():
    from oa_knowledge.source_library import _corporate_evidence
    rules = ArchiveRules(specification())
    own = rules.spec['mappings']['self_organization']['name']
    matches = _corporate_evidence(rules, own + '工会事项呈批表合成缴费申请', [])
    assert len(matches) == 1 and matches[0][0] == 'SELF'
    assert not _corporate_evidence(rules, '关于向' + own + '工会事项呈批表提供参考的通知', [])


def test_ocr_spaces_in_issuer_heading_and_signature():
    rules = ArchiveRules(specification())
    assert ('财政部', False) in _external_evidence(rules, '', [], ['财 政 部 关于合成事项的通知'])
    assert ('财政部', True) in _external_evidence(rules, '', [], ['合成正文\n财 政 部\n2026年11月4日'])
    assert not _external_evidence(rules, '', [], ['根据 财 政 部 关于合成事项的通知办理'])
    assert not _external_evidence(rules, '', [], ['财\n政\n部 关于合成事项的通知'])


@pytest.mark.parametrize('name', ['澄川市星浦区人民政府办公室', '澄川市财政局办公室', '澄南省人民政府办公厅'])
def test_complete_office_name_is_not_truncated_at_parent_agency(name):
    rules = ArchiveRules(specification())
    assert (name, False) in _external_evidence(rules, name + '关于合成事项的通知', [], [])
    assert not _external_evidence(rules, '根据' + name + '关于合成事项的通知办理', [], [])
    assert not _external_evidence(rules, name + '合成公司关于合成事项的通知', [], [])


def test_forwarding_agency_is_not_concatenated_with_cited_agency():
    rules = ArchiveRules(specification())
    result = _external_evidence(rules, '澄川市应急管理局转发财政部关于合成事项的通知', [], [])
    assert result == [('澄川市应急管理局', False)]


@pytest.mark.parametrize('suffix', ['关于合成事项的通知', '中层管理人员岗位竞聘公告', '招聘公告'])
def test_announcement_marker_does_not_hide_explicit_company_owner(suffix):
    from oa_knowledge.source_library import _corporate_evidence
    rules = ArchiveRules(specification())
    own = rules.spec['mappings']['self_organization']['name']
    matches = _corporate_evidence(rules, '【公告】' + own + suffix, [])
    assert len(matches) == 1 and matches[0][0] == 'SELF'
    assert not _corporate_evidence(rules, '【公告】关于' + own + suffix, [])


@pytest.mark.parametrize('name', ['中共澄川市星浦区委宣传部', '中共澄川市星浦区委统战部',
                                 '中国共产党澄川市星浦区应急管理局', '中国人民银行征信中心'])
def test_precise_party_department_and_central_bank_center(name):
    rules = ArchiveRules(specification())
    assert (name, True) in _external_evidence(rules, '', [], ['合成正文\n' + name + '\n2026年11月4日'])
    result = _external_evidence(rules, name + '关于合成事项的通知', [], [])
    assert result == [(name, False)]
    assert not _external_evidence(rules, '根据' + name + '关于合成事项的通知办理', [], [])


@pytest.mark.parametrize('name', ['中国共产党澄川经济技术开发区工委员会',
    '中共澄川市星浦区科学技术协会', '新合澄川知识城开发建设办公室',
    '新合澄川知识城管理委员会办公室'])
def test_full_district_and_office_names_are_preserved(name):
    rules = ArchiveRules(specification())
    assert (name, True) in _external_evidence(rules, '', [], [name + '\n2026年11月4日'])
    assert not _external_evidence(rules, '根据' + name + '关于合成事项的通知办理', [], [])


def test_ocr_concatenated_joint_signature_requires_complete_line_and_date():
    rules = ArchiveRules(specification())
    names = ['中共澄川市星浦区委办公室', '中共澄川开发区工委办公室']
    line = ''.join(names)
    assert set(_external_evidence(rules, '', [], [line + '\n2026年11月4日'])) == {
        (name, True) for name in names}
    assert not _external_evidence(rules, '', [], [line])
    assert not _external_evidence(rules, '', [], ['根据' + line + '\n2026年11月4日'])
    assert not _external_evidence(rules, '', [], [line + '有关通知\n2026年11月4日'])


@pytest.mark.parametrize('name', ['中国人民银行', '财政部', '国家金融监督管理总局',
                                 '共青团澄川市星浦区委员会', '新合澄川知识城管委会办公室'])
def test_national_issuer_requires_heading_or_dated_signature(name):
    rules = ArchiveRules(specification())
    assert (name, False) in _external_evidence(rules, name + '关于合成事项的通知', [], [])
    assert (name, True) in _external_evidence(rules, '', [], ['合成正文\n' + name + '\n2026年11月4日'])
    assert not _external_evidence(rules, '', [], ['根据' + name + '关于合成事项的通知办理'])
    assert not _external_evidence(rules, '致：' + name, [], [])
    assert not _external_evidence(rules, name + '合成公司关于合成事项的通知', [], [])
