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


@pytest.mark.parametrize('closing', [
    '澄川开发区合成促进工作\n领导小组办公室\n2026年11月5日',
    '澄川开发区合成促进工作\n领导小组\n办公室\n2026年11月5日',
])
def test_split_dated_signature_keeps_the_longest_complete_name(closing):
    hints=_external_evidence(ArchiveRules(specification()), '', [], ['关于合成事项的函\n合成正文\n'+closing])
    assert {n for n,_ in hints}=={'澄川开发区合成促进工作领导小组办公室'}


def test_two_complete_institutions_are_not_concatenated():
    body='澄川市合成局\n澄川市另一个合成局\n2026年11月5日'
    hints=_external_evidence(ArchiveRules(specification()), '', [], [body])
    assert {n for n,_ in hints}=={'澄川市合成局','澄川市另一个合成局'}


def test_separate_office_fragment_does_not_change_a_complete_signature():
    hints=_external_evidence(ArchiveRules(specification()), '', [], ['澄川市合成局\n办公室\n2026年11月5日'])
    assert {n for n,_ in hints}=={'澄川市合成局'}


def test_split_printing_office_does_not_become_another_issuer():
    body='澄川市合成局关于合成事项的通知\n澄川市合成局\n2026年11月5日\n澄川开发区合成促进工作\n领导小组办公室\n2026年11月5日印发'
    assert {n for n,_ in _external_evidence(ArchiveRules(specification()), '', [], [body])}=={'澄川市合成局'}


def test_undated_fragments_do_not_identify_an_institution():
    assert not _external_evidence(ArchiveRules(specification()), '', [], ['澄川开发区合成促进工作\n领导小组办公室'])


@pytest.mark.parametrize('first,second', [
    ('中共澄川市星浦区委合成办','澄川合成安全工作办公室'),
    ('澄川市合成防控工作组','澄川合成委员会'),
    ('澄川市合成促进工作','澄川另一个合成局'),
])
def test_abbreviated_or_unrecognized_issuers_are_not_concatenated(first,second):
    hints=_external_evidence(ArchiveRules(specification()), '', [], [first+'\n'+second+'\n2026年11月5日'])
    assert first+second not in {n for n,_ in hints}


def test_a_complete_second_line_is_not_duplicated_by_a_partial_jurisdiction():
    body='澄川市星浦区\n澄川开发区合成促进工作领导小组办公室\n2026年11月5日'
    hints=_external_evidence(ArchiveRules(specification()), '', [], [body])
    assert {name for name,_ in hints}=={'澄川开发区合成促进工作领导小组办公室'}


def test_three_incomplete_coscopec_fragments_can_form_one_complete_office():
    body='澄川市星浦区\n澄川开发区\n合成促进工作领导小组办公室\n2026年11月5日'
    hints=_external_evidence(ArchiveRules(specification()), '', [], [body])
    assert {name for name,_ in hints}=={'澄川市星浦区澄川开发区合成促进工作领导小组办公室'}


def test_an_unnamed_continuation_in_a_participant_list_is_not_a_second_issuer():
    body='\n'.join(['澄川市合成局', '关于合成活动的通知', '区属各单位：', '合成正文',
        '一、组织机构', '主办单位：澄川市合成局', '承办单位：澄川市合成文化馆', '澄川市合成图书馆',
        '二、报名方式', '合成报名说明', '合成活动安排', '合成注意事项',
        '附件：合成报名二维码', '澄川市合成局', '2026年11月5日'])
    assert {name for name,_ in _external_evidence(ArchiveRules(specification()),'',[],[body])}=={'澄川市合成局'}


def test_true_letterhead_without_a_separate_caption_still_identifies_its_institution():
    body='澄川市合成局\n合成正文'
    assert {name for name,_ in _external_evidence(ArchiveRules(specification()),'',[],[body])}=={'澄川市合成局'}


def test_a_dated_closing_coissuer_is_preserved_outside_the_letterhead():
    body='澄川市合成局\n关于合成事项的通知\n合成正文\n澄川市另一合成局\n2026年11月5日'
    assert {name for name,_ in _external_evidence(ArchiveRules(specification()),'',[],[body])}=={'澄川市合成局','澄川市另一合成局'}


def test_a_closing_name_is_not_lost_when_seal_text_separates_its_date():
    body='关于合成事项的通知\n合成正文\n合成办理说明\n澄川市合成局\n合成印章说明\n12345\n合成标记\n另一个标记\n2026年11月5日'
    assert {name for name,_ in _external_evidence(ArchiveRules(specification()),'',[],[body])}=={'澄川市合成局'}
