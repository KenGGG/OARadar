import pytest
from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.source_library import _external_evidence
from test_archive_classification import specification


@pytest.mark.parametrize('closing', ['澄川市合成局二〇二六年十一月', '澄川市合成局 2026 年 11 月 5 日印发'])
def test_inline_month_or_date_signature_preserves_institution(closing):
    found = _external_evidence(ArchiveRules(specification()), '', [], ['关于合成事项的通知\n合成正文\n'+closing])
    assert {n for n, _ in found} == {'澄川市合成局'}
    assert all(signed for _, signed in found)


@pytest.mark.parametrize('closing', ['根据澄川市合成局二〇二六年十一月的通知办理',
    '抄送：澄川市合成局2026年11月5日', '澄川市合成公司办公室2026年11月5日'])
def test_inline_citations_recipients_and_company_names_are_not_public_signatures(closing):
    assert not _external_evidence(ArchiveRules(specification()), '', [], [closing])


@pytest.mark.parametrize('closing,name', [
    ('市合成工作专项工作机制办公室\n2026年11月5日', '市合成工作专项工作机制办公室'),
    ('市合成工作\n专项工作机制办公室\n2026年11月5日', '市合成工作专项工作机制办公室'),
    ('区 “合成工程” 指挥部办公室2026年11月5日印发', '区“合成工程”指挥部办公室'),
])
def test_dated_abbreviations_are_literal_and_never_expand_a_missing_city(closing, name):
    found = _external_evidence(ArchiveRules(specification()), '', [], ['关于合成事项的通知\n'+closing])
    assert {n for n, _ in found} == {name}


def test_imprint_office_is_not_a_coissuer_of_an_identified_document():
    issuer = '澄川市合成局'
    body = issuer+'关于合成事项的通知\n合成正文\n'+issuer+'\n2026年11月5日\n'+issuer+'办公室2026年11月5日印发'
    assert {n for n, _ in _external_evidence(ArchiveRules(specification()), '', [], [body])} == {issuer}


def test_imprint_only_evidence_in_an_independent_document_is_preserved():
    first = '澄川市合成局关于合成事项的通知\n澄川市合成局\n2026年11月5日'
    second = '关于另一个合成事项的通知\n合成正文\n澄川市另一合成局2026年11月5日印发'
    found = _external_evidence(ArchiveRules(specification()), '', [], [first, second])
    assert {n for n, _ in found} == {'澄川市合成局', '澄川市另一合成局'}
