from oa_knowledge.source_evidence import prefer_signed_office

PARENT = '澄川市星浦区应急总指挥部办公室'
CHILD = '澄川市星浦区应急总指挥部合成专项委员会办公室'
REGION = r'(?:澄川市星浦区|澄川市)'
DATE = r'20\d{2}年\d{1,2}月\d{1,2}日'


def test_a_split_dated_signature_and_matching_title_identify_the_committee_office():
    lines = [PARENT+'文件', CHILD+'关于合成事项的通知', '合成正文',
             '澄川市星浦区应急总指挥部', '合成专项委员会办公室', '2026年11月5日']
    assert prefer_signed_office([(PARENT, False), (CHILD, False)], lines, REGION, DATE) == [(CHILD, True)]


def test_true_joint_signature_preserves_both_institutions():
    lines = [PARENT+'、'+CHILD+'关于合成事项的通知', PARENT, CHILD, '2026年11月5日']
    assert {n for n, _ in prefer_signed_office([(PARENT,False),(CHILD,False)], lines, REGION, DATE)} == {PARENT, CHILD}


def test_missing_signature_or_unrelated_heading_cannot_discard_the_parent():
    hints = [(PARENT,False),(CHILD,False)]
    assert prefer_signed_office(hints, [PARENT+'关于合成事项的通知', CHILD, '2026年11月5日'], REGION, DATE) == [(PARENT,False),(CHILD,True)]
    assert prefer_signed_office(hints, [CHILD+'关于合成事项的通知'], REGION, DATE) == hints


def test_signature_fragments_cannot_create_an_unlisted_institution():
    assert prefer_signed_office([(PARENT,False)], ['澄川市星浦区应急总指挥部', '合成专项委员会办公室', '2026年11月5日'], REGION, DATE) == [(PARENT,False)]


def test_document_evidence_prefers_dated_split_signature_but_preserves_another_document():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _external_evidence
    from test_archive_classification import specification
    rules = ArchiveRules(specification())
    body = '\n'.join([PARENT+'文件', CHILD+'关于合成事项的通知', '合成正文',
                      '澄川市星浦区应急总指挥部', '合成专项委员会办公室', '2026年11月5日',
                      PARENT+'2026年11月5日印发'])
    assert {n for n, _ in _external_evidence(rules, '', [], [body])} == {CHILD}
    other = '\n'.join([PARENT+'关于另一个合成事项的通知', PARENT, '2026年11月5日'])
    assert {n for n, _ in _external_evidence(rules, '', [], [body, other])} == {PARENT, CHILD}
