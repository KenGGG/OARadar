import pytest
from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.source_library import _department_brief, _self_reporting_form
from test_archive_classification import specification


@pytest.mark.parametrize('title,body,source', [
    ('工作简报-业务一部(合成人 2026-11-05 10:20)', '**业务一部工作简报**\n合成正文', 'department_brief_header'),
    ('年度自查情况清单-合成租赁', '| 企业名称（盖公章）：合成租赁 | NaN |', 'self_reporting_form'),
])
def test_library_adopts_verified_header_or_filled_unit_without_changing_title(tmp_path, title, body, source):
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from oa_knowledge.db.models import OAManifestItem
    from oa_knowledge.source_library import classify_library_item
    from test_source_library import setup_case
    settings, engine = setup_case(tmp_path, title, body)
    with Session(engine) as db:
        result = classify_library_item(db, settings, db.scalar(select(OAManifestItem)))
        assert result['archive_category_id'] == 'SELF'
        assert result['classification_source'] == source
        assert result['original_title'] == title
        assert not result['needs_review']


def test_department_title_order_requires_a_matching_header_and_existing_rule():
    rules = ArchiveRules(specification())
    assert _department_brief(rules, '工作简报-业务一部', ['**业 务 一 部 工 作 简 报**\n合成正文'])
    assert not _department_brief(rules, '工作简报-业务一部', ['业务二部工作简报'])
    assert not _department_brief(rules, '工作简报-业务九部', ['业务二部工作简报'])
    assert not _department_brief(rules, '工作简报-业务一部', ['参考模板\n业务一部工作简报'])
    title = '工作简报-公共服务中心20990304'
    body = ['公共服务中心工作简报']
    assert not _department_brief(rules, title, body)
    spec = specification()
    spec['classification']['self_workflow_title_patterns'].append('^公共服务中心工作简报$')
    assert _department_brief(ArchiveRules(spec), title, body)
    assert not _department_brief(ArchiveRules(spec), title, ['其他中心工作简报'])


def test_library_does_not_assign_a_mixed_long_report_to_self(tmp_path):
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from oa_knowledge.db.models import OAManifestItem
    from oa_knowledge.source_library import classify_library_item
    from test_source_library import setup_case

    title = '年度自查情况清单-合成租赁'
    body = '| 企业名称：合成租赁 |\n\n| 单位 | 内容 |\n' + '| 合成租赁 | 一 |\n' * 201 + '| 合成集团 | 二 |'
    settings, engine = setup_case(tmp_path, title, body)
    with Session(engine) as db:
        result = classify_library_item(db, settings, db.scalar(select(OAManifestItem)))
        assert result['archive_category_id'] != 'SELF'
        assert result['classification_source'] != 'self_reporting_form'


@pytest.mark.parametrize('suffix', ['1228', '230308V1', '20261105_V2', 'V1'])
def test_dates_and_versions_do_not_hide_a_verified_department_brief(suffix):
    assert _department_brief(ArchiveRules(specification()), '工作简报-业务一部'+suffix, ['业务一部工作简报'])


@pytest.mark.parametrize('suffix', ['0230', '230229', '20261301', '999999999', '转发参考'])
def test_invalid_dates_or_substantive_suffixes_do_not_match_department_briefs(suffix):
    assert not _department_brief(ArchiveRules(specification()), '工作简报-业务一部'+suffix, ['业务一部工作简报'])


@pytest.mark.parametrize('body', [
    '| 企业名称（盖公章）：合成租赁 | NaN |',
    '| 单位 | 重点工作 |\n| 合成租赁 | 合成工作 |\n| NaN | 合成事项 |',
    '| 单位 | 重点工作 |\n| 合成租赁 | 合成工作 |\n| 备注：合成集团另行填报。 | NaN |',
])
def test_title_and_explicit_filled_unit_establish_own_report(body):
    assert _self_reporting_form(ArchiveRules(specification()), '年度自查情况清单-合成租赁', [body])


@pytest.mark.parametrize('title,body', [
    ('年度自查情况清单-合成租赁', '| 单位 | 内容 |\n| 合成租赁 | 一 |\n| 合成集团 | 二 |'),
    ('年度自查情况清单-合成租赁', '| 填报企业： | NaN |\n| 1 | 合成租赁 |'),
    ('年度自查情况清单-合成租赁', '| 填报企业：合成租赁 | 填报企业：合成集团 |'),
    ('年度自查情况清单-合成租赁', '| 收件单位：合成租赁 |'),
    ('年度自查情况清单-合成租赁', '| 填报企业：合成租赁 |\n\n| 单位 | 内容 |\n| 合成集团 | 一 |'),
    ('年度自查情况清单-合成租赁', '| 单位 | 内容 |\n' + '| 合成租赁 | 一 |\n' * 201 + '| 合成集团 | 二 |'),
    ('年度自查情况清单-合成租赁', '参考模板\n| 企业名称：合成租赁 |'),
    ('年度自查情况清单-合成集团', '| 企业名称：合成租赁 |'),
    ('【文件传阅】年度自查情况清单-合成租赁', '| 企业名称：合成租赁 |'),
])
def test_company_mentions_blank_fields_and_multi_unit_tables_do_not_identify_owner(title, body):
    assert not _self_reporting_form(ArchiveRules(specification()), title, [body])
