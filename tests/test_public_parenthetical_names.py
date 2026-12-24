import pytest
from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.source_library import _external_evidence, _external_location
from test_archive_classification import specification


def test_parenthetical_party_alias_and_formal_header_are_one_institution():
    formal = '中共澄川国际生态岛（合创合作区）委员会'
    title = '澄川国际生态岛（合创合作区）党委关于合成事项的通知'
    body = formal+'文件\n'+title+'\n合成正文\n'+formal+'\n2026年11月5日'
    assert {n for n, _ in _external_evidence(ArchiveRules(specification()), title, [], [body])} == {formal}


def test_a_known_local_security_office_is_not_split_into_party_and_national_institutions():
    name='中共澄川市星浦区委国家安全委员会办公室'
    assert {n for n,_ in _external_evidence(ArchiveRules(specification()),name+'关于合成事项的倡议书',[],[])}=={name}


def test_trade_council_dual_label_and_parenthetical_party_title_are_one_institution():
    title = '星浦区贸促会（澄川开发区贸促会）党组关于合成事项的通知'
    body = '中共星浦区贸促会 澄川开发区贸促会 党组文件\n'+title
    assert {n for n, _ in _external_evidence(ArchiveRules(specification()), title, [], [body])} == {'中共星浦区贸促会（澄川开发区贸促会）党组'}


def test_trade_council_administrative_dual_label_is_separate_from_party_source():
    title = '澄川开发区贸促会 星浦区贸促会关于合成事项的通知'
    assert {n for n, _ in _external_evidence(ArchiveRules(specification()), title, [], [])} == {'星浦区贸促会（澄川开发区贸促会）'}


def test_dated_printing_office_is_a_fallback_not_an_additional_issuer():
    office = '甲地合成办公厅二处'
    body = '合成讲话\n合成正文\n'+office+'2026年11月5日印发'
    assert {n for n, _ in _external_evidence(ArchiveRules(specification()), '', [], [body], extra_explicit_names=(office,))} == {office}
    primary = '澄川市合成局关于合成事项的通知\n合成正文\n澄川市合成局\n2026年11月5日\n'+office+'2026年11月5日印发'
    assert {n for n, _ in _external_evidence(ArchiveRules(specification()), '', [], [primary], extra_explicit_names=(office,))} == {'澄川市合成局'}


@pytest.mark.parametrize('title', ['根据澄川国际生态岛（合创合作区）党委关于合成事项的通知办理',
    '关于报送《星浦区贸促会（澄川开发区贸促会）党组关于合成事项的通知》反馈的请示'])
def test_citations_are_not_institution_headings(title):
    assert not _external_evidence(ArchiveRules(specification()), title, [], [])


@pytest.mark.parametrize('name,label', [('中共澄川市委合成办公室','市委合成办公室'),
    ('中共澄南省委合成办公室','省委合成办公室'), ('中共澄川市星浦区委合成办公室','区委合成办公室')])
def test_party_office_directory_preserves_the_explicit_administrative_level(name, label):
    assert _external_location({'source_organizations':[name]}, {})[1] == label
