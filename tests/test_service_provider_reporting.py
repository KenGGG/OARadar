import pytest
from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.source_library import _self_service_reporting
from test_archive_classification import specification


@pytest.mark.parametrize('title,body', [
    ('合成租赁走访及服务区内企业汇总', '| 服务主体 | 企业名称 |\n| --- | --- |\n| 合成租赁 | 合成客户 |'),
    ('月度情况表—合成金服服务情况（合成租赁）', '| 序号 | 主办单位 | 项目名称 |\n| 1 | 合成租赁 | 合成客户 |\n| NaN | NaN | 合计 |'),
    ('（合成租赁，业务一部）月度情况表—服务情况', '| 主办单位 | 项目名称 |\n| 合成租赁 | 合成项目 |'),
    ('更新报送业务一部本年度拜访和服务过的企业情况清单', '| 服务主体 | 企业名称 |\n| 合成租赁 | 合成客户 |'),
])
def test_filled_provider_role_and_owned_title_establish_source(title,body):
    assert _self_service_reporting(ArchiveRules(specification()),title,[body])


@pytest.mark.parametrize('title,body', [
    ('合成租赁走访及服务区内企业汇总', '| 服务主体 | 企业名称 |\n| 合成集团 | 合成租赁 |'),
    ('合成租赁走访及服务区内企业汇总', '| 服务主体 | 企业名称 |\n| NaN | 合成租赁 |'),
    ('合成租赁走访及服务区内企业汇总', '| 服务主体 | 企业名称 |\n| 合成租赁 | 一 |\n| 合成集团 | 二 |'),
    ('合成租赁走访及服务区内企业汇总', '模板\n| 服务主体 | 企业名称 |\n| 合成租赁 | 一 |'),
    ('【文件传阅】合成租赁走访及服务区内企业汇总', '| 服务主体 | 企业名称 |\n| 合成租赁 | 一 |'),
    ('业务九部服务区内企业汇总', '| 服务主体 | 企业名称 |\n| 合成租赁 | 一 |'),
    ('业务一部服务区内企业汇总', '| 企业名称 | 内容 |\n| 合成租赁 | 一 |'),
])
def test_customer_mentions_blank_roles_foreign_rows_and_unregistered_departments_do_not_identify_owner(title,body):
    assert not _self_service_reporting(ArchiveRules(specification()),title,[body])


def test_a_foreign_provider_after_two_hundred_rows_is_not_ignored():
    body='| 服务主体 | 企业名称 |\n'+'| 合成租赁 | 合成客户 |\n'*250+'| 合成集团 | 另一个客户 |'
    assert not _self_service_reporting(ArchiveRules(specification()),'合成租赁走访及服务区内企业汇总',[body])
