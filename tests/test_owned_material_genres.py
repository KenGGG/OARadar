import pytest
from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.source_library import _corporate_evidence, _internal_body_context
from test_archive_classification import specification


@pytest.mark.parametrize('title', ['合成租赁通讯录（更新至2026年11月）',
    '合成租赁工会委员会消费帮扶数据统计', '《合成租赁工会在职会员合成救助实施办法》征求意见稿'])
def test_explicit_registered_owner_and_document_genre_establish_source(title):
    found = _corporate_evidence(ArchiveRules(specification()), title, [])
    assert [(category, record['name']) for category, record in found] == [('SELF', '合成租赁')]


@pytest.mark.parametrize('title', ['关于获取合成租赁通讯录的通知', '参考《合成租赁合成救助实施办法》征求意见稿',
    '《合成租赁合成救助实施办法》的外部评议', '陌生企业工会委员会消费帮扶数据统计'])
def test_mentions_quoted_references_and_unregistered_owners_are_not_sources(title):
    assert not _corporate_evidence(ArchiveRules(specification()), title, [])


def test_explicit_internal_consultation_requires_signed_department_and_date():
    title = '关于合成监管细则公司内部征求意见事项的通知'
    body = '各位领导：\n烦请结合业务实际提出相关建议反馈，以便统一进行反馈。\n运营管理部\n2026年11月5日'
    assert _internal_body_context(title, [body])
    assert not _internal_body_context('关于外部征求意见的通知', [body])
    assert not _internal_body_context(title, [body.replace('运营管理部\n2026年11月5日', '')])
    assert not _internal_body_context(title, ['转发\n'+body])
