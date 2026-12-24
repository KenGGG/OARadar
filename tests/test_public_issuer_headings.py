import pytest
from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.source_library import _external_evidence
from test_archive_classification import specification


@pytest.mark.parametrize("invalid", ["synthetic", None, [" "], ["synthetic", 7]])
@pytest.mark.parametrize("field", ["training_recipient_departments", "department_code_suffixes", "internal_departments", "finance_departments"])
def test_private_name_lists_reject_invalid_config(field, invalid):
    with pytest.raises(ValueError, match=field):
        ArchiveRules(specification(), regional_config={field: invalid})


@pytest.mark.parametrize("field", ["feedback_signers", "handoff_recipients"])
@pytest.mark.parametrize("invalid", [None, [], {"": "合成甲部"}, {"合成甲部": 3}, {"合成甲部": " 合成乙部"}])
def test_department_mapping_requires_literal_pairs(field, invalid):
    with pytest.raises(ValueError, match=field):
        ArchiveRules(specification(), regional_config={field: invalid})


def test_private_literal_notice_requires_request_and_signed_issuer():
    spec = specification()
    title = '合成复核通知'
    issuer = '合成复核单位'
    spec['regional_profile']['signed_notices'] = [
        dict(title=title, heading=title, issuer=issuer, addressee='各部门：', request='请提交复核清单')
    ]
    rules = ArchiveRules(spec)
    body = f'# 合成复核\n通知\n各部门：\n本次复核安排如下。\n请提交复核清单。\n附件一\n{issuer}\n2026年5月1日'
    def signed(document):
        return (issuer, True) in _external_evidence(rules, title, [], [document])
    assert signed(body)
    assert signed(body.replace('合成复核\n通知', title))
    assert not signed(body.replace('请提交复核清单。', issuer).replace(f'附件一\n{issuer}', '附件一\n请提交复核清单。'))
    assert not signed(body.replace(issuer, '另一合成单位'))
    assert not signed(body.replace('请提交复核清单', '供参阅'))
    assert not signed(body.replace('各部门：', '各成员单位：'))


def test_explicit_received_document_attribution_identifies_public_sender():
    rules = ArchiveRules(specification())
    assert ('澄南省合成协会', True) in _external_evidence(rules, '', [], [
        '各位领导、同事：\n现收到澄南省合成协会发来的最新一期的《合成资料》，请参阅。'])


@pytest.mark.parametrize('prefix', ['未收到', '如收到', '根据', '集团收到', '转发：收到'])
def test_mentions_hypotheticals_and_intermediaries_do_not_identify_sender(prefix):
    assert not _external_evidence(ArchiveRules(specification()), '', [], [
        prefix + '澄南省合成协会发来的文件。'])


@pytest.mark.parametrize('names', [
    ['澄川市星浦区合成执法局党组'],
    ['星浦区委合成工作领导小组'],
    ['澄川市星浦区红十字会'],
    ['澄川市合成工作领导小组办公室'],
    ['澄原经济特别合作区合成产业园工作委员会'],
    ['澄南省国资委', '澄南省合成厅'],
    ['澄川开发区党廉办', '星浦区党廉办'],
    ['国家税务总局澄川市星浦区税务局', '国家税务总局澄川开发区税务局'],
    ['中华人民共和国合成出入境边防检查站'],
    ['中共澄川开发区工委', '中共澄川市星浦区委', '澄川开发区管委会', '澄川市星浦区人民政府'],
    ['澄川开发区、星浦区合成工作领导小组办公室'],
    ['中共澄川市星浦区委合成协调小组'],
    ['中共澄川市星浦区合成园管理委员会党组'],
    ['中共澄川开发区合成园管委会党组'],
    ['中共中央合成办公室', '国务院合成办公室'],
    ['国家合成监管总局'],
    ['中国人民银行合成省分行'],
    ['澄川市星浦区合成档案馆'],
    ['澄南省合成协会'],
    ['澄川市合成联合会'],
    ['共青团澄南省委员会'],
    ['澄川开发区星浦区合成产业发展办公室'],
    ['澄川开发区澄川市星浦区合成协作工作领导小组办公室'],
    ['中国国际贸易促进委员会澄川市星浦区委员会'],
])
def test_complete_public_issuer_heading(names):
    rules = ArchiveRules(specification())
    title = ' '.join(names) + '关于合成事项的通知'
    found = [name for name, signed in _external_evidence(rules,title,[],[])]
    assert found == names


def test_private_regional_issuer_and_routing_are_isolated(tmp_path):
    import json
    from oa_knowledge.config import Settings
    from oa_knowledge.source_library import _external_location
    from oa_knowledge.classification.regional import private_routing_config

    private = tmp_path / "private"
    private.mkdir()
    name = "甲地合成署"
    (private / "regional_issuers.json").write_text(json.dumps({
        "issuers": [name],
        "regions": [{"name": "合成区", "markers": ["甲地"], "prefixes": ["甲地"]}],
    }), encoding="utf-8")
    settings = Settings(app={"data_root": str(tmp_path)}, classification_private_dir=private)
    rules = ArchiveRules(specification())
    local_rules = ArchiveRules(specification(), regional_config=private_routing_config(settings))
    title = name + "关于合成事项的通知"
    assert not _external_evidence(rules, title, [], [])
    assert _external_evidence(local_rules, title, [], []) == [(name, False)]
    assert _external_location({"source_organizations": [name]}, {}, local_rules.regional.regions) == ("合成区", "合成署")


def test_default_private_profile_is_optional_and_rejects_malformed_json(tmp_path):
    from oa_knowledge.classification.regional import private_routing_config
    from oa_knowledge.config import Settings

    settings = Settings(app={"data_root": tmp_path})
    assert private_routing_config(settings) == {}
    profile = tmp_path / "classification" / "regional_issuers.json"
    profile.parent.mkdir()
    profile.write_text('{"issuers": ["synthetic-office"]}', encoding="utf-8")
    assert private_routing_config(settings)["issuers"] == ["synthetic-office"]
    profile.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError, match="Cannot read regional issuer configuration") as failure:
        private_routing_config(settings)
    assert failure.value.__cause__ is None
    assert failure.value.__context__ is None


def test_separate_joint_letterhead_requires_a_following_formal_document_title():
    rules = ArchiveRules(specification())
    names = ['中国国际贸易促进委员会澄川市星浦区委员会', '中国国际贸易促进委员会澄川开发区委员会']
    header = ''.join(names)
    assert {name for name, _ in _external_evidence(rules, '', [], [header+'\n合成〔2026〕1号\n关于合成事项的通知'])} == set(names)
    assert not _external_evidence(rules, '', [], [header+'\n合成活动参与机构名单'])


def test_shared_party_office_is_one_named_institution_not_two_unrelated_issuers():
    rules = ArchiveRules(specification())
    name = '中共澄川开发区工委中共澄川市星浦区委合成主题教育领导小组办公室'
    assert [name for name, _ in _external_evidence(rules, '', [], [name+'\n关于合成事项的通知'])] == [name]


def test_shared_administrative_scope_is_removed_from_agency_label_once():
    from oa_knowledge.source_library import _external_location
    assert _external_location({'source_organizations':['澄川开发区澄川市星浦区合成发展办公室']}, {}) == ('星浦区', '合成发展办公室')


@pytest.mark.parametrize('title', [
    '根据澄南省合成厅关于合成事项的通知办理',
    '关于报送澄南省合成厅所需材料的通知',
    '澄川合成集团领导小组办公室关于合成事项的通知',
    '澄川市合成公司党组关于合成事项的通知',
    '澄川毒合成委员会关于合成事项的通知',
    '澄川开美区合成委员会关于合成事项的通知',
    '中共澄川市星浦区妇女联鑫会党组关于合成事项的通知',
    '根据国务院合成办公室关于合成事项的通知办理',
    '国家合成公司委员会关于合成事项的通知',
])
def test_citations_and_company_headings_are_not_public_issuers(title):
    assert not _external_evidence(ArchiveRules(specification()), title, [], [])


def test_committee_minutes_heading_and_street_office_signature():
    rules = ArchiveRules(specification())
    committee = '中共澄川市合成委员会'
    assert (committee, False) in _external_evidence(rules, '', [], ['# ' + committee + '会 议 纪 要\n〔2026〕1号'])
    office = '澄川市星浦区人民政府合成街道办事处'
    assert (office, True) in _external_evidence(rules, '', [], ['合成正文\n' + office + '\n2026年11月5日'])
    assert not _external_evidence(rules, '', [], ['根据' + committee + '会议纪要办理相关事项。'])
