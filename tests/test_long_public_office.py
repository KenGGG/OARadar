import pytest
from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.source_library import _external_evidence, _external_location
from test_archive_classification import specification

PURPOSE = '合成整改提升工作' * 6


@pytest.mark.parametrize('region', ['澄川开发区星浦区', '星浦区、澄川开发区'])
def test_long_complete_office_name_is_preserved_for_a_brief(region):
    name = region + PURPOSE + '整改工作领导小组办公室'
    found = _external_evidence(ArchiveRules(specification()), name+'工作简报（第101期）', [], [name+'\n工作简报\n第101期\n2026年11月5日'])
    assert set(n for n, _ in found) == {name}
    assert any(signed for _, signed in found)


@pytest.mark.parametrize('title', ['根据澄川开发区星浦区'+PURPOSE+'整改工作领导小组办公室工作简报办理',
    '关于报送《澄川开发区星浦区'+PURPOSE+'整改工作领导小组办公室工作简报》有关材料的请示',
    '澄川开发区星浦区合成公司'+PURPOSE+'整改工作领导小组办公室工作简报', '领导小组办公室工作简报'])
def test_citations_company_names_and_incomplete_names_are_not_public_sources(title):
    assert not _external_evidence(ArchiveRules(specification()), title, [], [])


def test_scope_order_does_not_create_different_agency_directories():
    a = _external_location({'source_organizations':['澄川开发区星浦区'+PURPOSE+'整改工作领导小组办公室']}, {})
    b = _external_location({'source_organizations':['星浦区、澄川开发区'+PURPOSE+'整改工作领导小组办公室']}, {})
    assert a == b


def test_parenthesized_forward_marker_does_not_hide_the_explicit_publisher():
    name = '星浦区、澄川开发区'+PURPOSE+'整改工作领导小组办公室'
    found = _external_evidence(ArchiveRules(specification()), '【文件传阅】（转发）'+name+'工作简报（第101期）(由甲原发)', [], [])
    assert {n for n, _ in found} == {name}
    assert not _external_evidence(ArchiveRules(specification()), '【文件传阅】（转发）工作简报（第101期）', [], [])


def test_a_unique_long_office_and_its_short_imprint_are_one_source():
    full = '澄川开发区星浦区'+PURPOSE+'整改工作领导小组办公室'
    short = '星浦区、澄川开发区整改工作领导小组办公室'
    found = _external_evidence(ArchiveRules(specification()), '', [], [full+'\n工作简报\n第1期\n2026年11月5日\n'+short+'\n2026年11月5日'])
    assert {n for n, _ in found} == {full}


def test_an_ambiguous_short_office_is_not_merged_with_either_full_office():
    first = '澄川开发区星浦区'+PURPOSE+'整改工作领导小组办公室'
    second = '澄川开发区星浦区'+PURPOSE+'另一合成事项整改工作领导小组办公室'
    short = '澄川开发区星浦区整改工作领导小组办公室'
    found = _external_evidence(ArchiveRules(specification()), '', [], [first+'\n工作简报\n'+second+'\n工作简报\n'+short+'\n2026年11月5日'])
    assert short in {n for n, _ in found}
