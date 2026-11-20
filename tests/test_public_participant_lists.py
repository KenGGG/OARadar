from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.source_library import _external_evidence
from test_archive_classification import specification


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
