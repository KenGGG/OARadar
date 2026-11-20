import pytest
from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.source_library import _external_evidence
from test_archive_classification import specification


@pytest.mark.parametrize('closing', [
    '开发区党工委、区委合成教育工作专班\n2026年11月5日',
    '开发区党工委、区委合成教育工作专班 2026 年 11 月 5 日印发',
])
def test_abbreviated_issuer_requires_a_dated_signature_and_preserves_literal_name(closing):
    body = '市委合成教育工作专班调研座谈会\n会议纪要\n合成正文\n'+closing
    assert {n for n, _ in _external_evidence(ArchiveRules(specification()), '', [], [body])} == {'开发区党工委、区委合成教育工作专班'}


@pytest.mark.parametrize('body', [
    '开发区党工委、区委合成教育工作专班第一次会议纪要\n2026年11月5日',
    '会议听取了开发区党工委、区委合成教育工作专班的汇报\n2026年11月5日',
    '抄送：开发区党工委、区委合成教育工作专班\n2026年11月5日',
    '开发区党工委、区委合成教育工作专班',
    '开发区党工委、区委合成公司工作专班\n2026年11月5日',
])
def test_meeting_subject_citations_and_undated_names_are_not_issuers(body):
    assert not _external_evidence(ArchiveRules(specification()), '', [], [body])
