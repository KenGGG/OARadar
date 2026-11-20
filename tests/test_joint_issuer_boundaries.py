import pytest
from oa_knowledge.archive_classification import ArchiveRules
from test_archive_classification import specification, row


@pytest.mark.parametrize('text', [
    '合成集团、合成监管局，由派驻办事处负责监督。',
    '合成集团、合成监管局：请根据通知报送资料。',
    '合成集团、其他企业由合成监管局关于监督工作另行安排。',
    '合成集团与未知公司关于合成事项的通知',
])
def test_body_lists_and_incomplete_coissuer_heads_are_not_known_sources(text):
    rules = ArchiveRules(specification())
    assert not rules._prefix_matches(text)
    assert rules.classify(row(text), 'download')['archive_category_id'] == 'UNKNOWN'


def test_complete_joint_issuer_heading_still_matches_both_institutions():
    rules = ArchiveRules(specification())
    matches = rules._prefix_matches('合成集团、合成监管局关于合成事项的通知')
    assert {record['id'] for _, record in matches} == {'G', 'E'}
