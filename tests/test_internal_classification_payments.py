import pytest

from oa_knowledge.classification.internal_classification import classify_by_content


@pytest.mark.parametrize('title,body,category', [
    ('内部事项呈批表（关于合成客户第三期租前息支付的申请）', '', '02_业务项目与投放租后'),
    ('内部事项呈批表', '申请支付合成客户本期租金。', '02_业务项目与投放租后'),
    ('合成客户逾期租金催收申请', '', '02_业务项目与投放租后'),
    ('支付合成办公场所租金申请', '', '08_行政采购与信息化'),
    ('合成项目全部提前还款的申请', '', '02_业务项目与投放租后'),
    ('内部事项呈批表', '关于借调 1 名工作人员到合成单位工作的函', '06_人力资源'),
    ('内部事项呈批表（营销评奖结果的请示）', '', '06_人力资源'),
    ('内部事项呈批表（关于向合成村捐赠的请示）', '', '08_行政采购与信息化'),
    ('内部事项呈批表（关于缴纳合成融资租赁协会会费的事宜）', '', '08_行政采购与信息化'),
])
def test_specific_payment_subject(title, body, category):
    result = classify_by_content(title, (body,))
    assert result is not None
    assert result.business_category == category
    assert result.evidence in title + body


@pytest.mark.parametrize('body', [
    '开户银行：合成银行；支付方式：转账。',
    '合成融资租赁协会会员名单',
    '合成付款申请，支付内容未说明。',
])
def test_bank_fields_and_association_mentions_do_not_determine_subject(body):
    assert classify_by_content('内部事项呈批表', (body,)) is None
