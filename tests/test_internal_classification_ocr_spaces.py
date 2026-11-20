import pytest
from oa_knowledge.classification.internal_classification import classify_by_content


@pytest.mark.parametrize('body,category', [
    ('合成客户 租 后 检 查 报 告', '02_业务项目与投放租后'),
    ('本次为 财 务 报 表 审 计', '04_财务资金与融资'),
    ('申请 员  工  培  训', '06_人力资源'),
])
def test_ocr_subject_matching_retains_exact_original_quote(body, category):
    result = classify_by_content('合成事项', (body,))
    assert result.business_category == category
    assert result.evidence in body
    assert ' ' in result.evidence


def test_ocr_subject_matching_does_not_join_separate_lines():
    assert classify_by_content('合成事项', ('租\n后检查',)) is None
