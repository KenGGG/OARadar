import hashlib
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock
from openpyxl import Workbook
from openpyxl.styles import PatternFill

from test_archive_classification import specification
from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge import runtime_paths, source_library
from oa_knowledge.source_library import _linked_enterprise_roster_notice, _linked_group_reporting_notice


def test_group_notice_requires_identical_workbook_and_explicit_dated_response(tmp_path, monkeypatch):
    template = tmp_path / 'notice.xlsx'
    response = tmp_path / 'response.xlsx'
    template.write_bytes(b'synthetic workbook')
    response.write_bytes(template.read_bytes())
    monkeypatch.setattr(runtime_paths, 'resolve_original_path', lambda settings, path: path)
    file = SimpleNamespace(
        file_role='official_attachment', download_status='verified',
        sha256=hashlib.sha256(template.read_bytes()).hexdigest(), size_bytes=template.stat().st_size,
        original_name='附件:XX监管企业其他有关经济指标2025年预计情况.xlsx', local_relpath=template,
    )
    row = SimpleNamespace(
        title='(7.20)关于报送区属国企2025年上半年其他有关经济指标完成及预计情况的通知(由测试人员原发)',
        oa_item_key='synthetic:notice',
    )
    linked = SimpleNamespace(oa_item_key='synthetic:response', initiated_at=datetime(2025, 7, 20))
    mapping = {'name': '星达金服', 'id': 'synthetic-group'}
    rules = SimpleNamespace(regional=ArchiveRules(specification()).regional, normalize=lambda title: title.removesuffix('(由测试人员原发)'),
                            issuer_matches=lambda names: [('GROUP', mapping)])
    session = Mock()
    session.execute.return_value = [(linked, SimpleNamespace(local_relpath=response))]
    payload = {'source': 'oa_body_preview', 'body_truncated': False,
               'body': '根据金服通知，我司按要求填报相关报表，并反馈至金服综合部。\n组织人事部\n2025年7月20日'}
    preview = SimpleNamespace(payload_json=json.dumps(payload))
    session.scalar.return_value = preview

    assert _linked_group_reporting_notice(session, None, rules, row, [file])[0] == mapping

    preview.payload_json = json.dumps({**payload, 'body_truncated': True})
    assert _linked_group_reporting_notice(session, None, rules, row, [file]) is None

    preview.payload_json = json.dumps(payload)
    response.write_bytes(b'unrelated workbook')
    assert _linked_group_reporting_notice(session, None, rules, row, [file]) is None


def test_enterprise_roster_rejects_changed_or_nonunique_row(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_paths, 'resolve_original_path', lambda settings, path: path)
    filename = '合成企业名单版本（测试单位）.xlsx'
    title = '关于填报《合成企业名单》的通知'
    row = SimpleNamespace(title=title, initiated_at=datetime(2025, 7, 20, 12), oa_item_key='synthetic:notice')
    linked = SimpleNamespace(title=f'【7月20日】{title}(由测试人员原发)',
                             initiated_at=datetime(2025, 7, 20, 10), oa_item_key='synthetic:upstream')
    enterprise = ['synthetic enterprise'] * 22
    unrelated = ['another enterprise'] * 22

    def workbook(path, rows):
        book = Workbook()
        book.active.title = '测试单位'
        for values in [['header'] * 22, ['columns'] * 22, *rows]:
            book.active.append(values)
        book.save(path)
        book.close()
        return SimpleNamespace(
            file_role='direct_attachment', download_status='verified',
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(), size_bytes=path.stat().st_size,
            original_name=filename, local_relpath=path,
        )

    subset = workbook(tmp_path / 'subset.xlsx', [enterprise])
    session = Mock()
    session.scalar.return_value = SimpleNamespace(payload_json=json.dumps({
        'source': 'oa_body_preview', 'body_truncated': False,
        'body': '【区国资局通过合政通发来通知】请对照《合成企业名单填报核对说明》《报送分类填写说明》核实，通过合政通报送至产权处。',
    }))

    original = workbook(tmp_path / 'original.xlsx', [unrelated, enterprise])
    session.execute.return_value = [(linked, original)]
    assert _linked_enterprise_roster_notice(session, None, row, [subset], ArchiveRules(specification()))

    changed = workbook(tmp_path / 'changed.xlsx', [unrelated, [*enterprise[:-1], 'changed']])
    session.execute.return_value = [(linked, changed)]
    assert _linked_enterprise_roster_notice(session, None, row, [subset], ArchiveRules(specification())) is None

    duplicate = workbook(tmp_path / 'duplicate.xlsx', [enterprise, enterprise])
    session.execute.return_value = [(linked, duplicate)]
    assert _linked_enterprise_roster_notice(session, None, row, [subset], ArchiveRules(specification())) is None


def test_coinvestment_requires_same_day_policy_with_matching_lead(monkeypatch):
    project = '合成项目'
    meeting = SimpleNamespace(title=f'关于召开{project}项目跟投宣讲会的通知',
                              initiated_at=datetime(2025, 7, 14), oa_item_key='synthetic:meeting')
    collection = SimpleNamespace(title=f'关于{project}项目跟投意愿收集的通知',
                                 initiated_at=datetime(2025, 7, 20), oa_item_key='synthetic:collection', id=1)
    mapping = {'name': '星达金服', 'id': 'synthetic-group'}
    rules = SimpleNamespace(regional=ArchiveRules(specification()).regional, normalize=lambda title: title, issuer_matches=lambda names: [('GROUP', mapping)])
    audience = '星达金服（含示例子公司）在编在职员工'
    followup = {'source': 'oa_body_preview', 'body': f'业务二部已根据跟投制度要求，召开了项目跟投宣讲会。{audience}'}
    invitation = {'source': 'oa_body_preview', 'body': f'我部近期开展了“{project}”项目的尽职调查。{audience}'}
    scheme = SimpleNamespace(original_name='附件2:跟投方案.docx', oa_item_id=1)
    policy = SimpleNamespace()
    common = '澄川澄星同行投资有限责任公司 2.5% 17.5%'
    valid_policy = ('# 澄川星达金融服务集团有限公司文件\n澄星金服〔2025〕99号\n'
                    '向公司业务二部反映。\n澄川星达金融服务集团有限公司\n2025年7月20日\n'
                    f'联系人:张示例；\n{common}')
    documents = {id(scheme): (f'{project}\n{common}\n| 1 | 林示例 | 二部负责人 |\n| 2 | 张示例 | 二部负责人 |', ('scheme',)),
                 id(policy): (valid_policy, ('policy',))}
    monkeypatch.setattr(source_library, '_verified_linked_text',
                        lambda session, settings, file, **kwargs: documents[id(file)])
    session = Mock()
    session.scalar.return_value = SimpleNamespace(payload_json=json.dumps(followup))
    session.scalars.side_effect = [[policy], [collection], [scheme], [policy], [policy], [policy], [policy], [policy]]

    assert source_library._linked_group_coinvestment(session, None, rules, collection, [scheme], followup)[0] == mapping
    assert source_library._linked_group_coinvestment(session, None, rules, meeting, [], invitation)[0] == mapping
    documents[id(policy)] = (valid_policy + '\n联系人:林示例；', ('policy',))
    assert source_library._linked_group_coinvestment(session, None, rules, collection, [scheme], followup) is None
    documents[id(policy)] = (valid_policy.replace('业务二部', '业务三部'), ('policy',))
    assert source_library._linked_group_coinvestment(session, None, rules, collection, [scheme], followup) is None
    documents[id(policy)] = (valid_policy.replace('17.5%', '27.5%'), ('policy',))
    assert source_library._linked_group_coinvestment(session, None, rules, collection, [scheme], followup) is None
    documents[id(policy)] = (valid_policy.replace('联系人:张示例', '联系人:李示例'), ('policy',))
    assert source_library._linked_group_coinvestment(session, None, rules, collection, [scheme], followup) is None


def test_completed_roster_requires_changes_only_in_own_highlighted_row(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_paths, 'resolve_original_path', lambda settings, path: path)
    title = '集团控股企业基本情况表'
    own = {'issuer_name_pattern': '示例公司'}
    rules = SimpleNamespace(regional=ArchiveRules(specification()).regional, normalize=lambda title: title, spec={'mappings': {'self_organization': own}})
    row = SimpleNamespace(title=title)
    payload = {'source': 'oa_body_preview', 'body': '拟会计核算部填写标黄部分并于7月20日下班前提交综合部。'}

    def workbook(name, fill_values, change_other=False):
        path = tmp_path / name
        book = Workbook()
        book.active.title = '企业基本情况表'
        book.create_sheet('Sheet1')['A1'] = 'unchanged'
        book.active.append([1, '示例公司', '', ''])
        book.active.append([2, '其他公司'])
        for column in range(3, 8):
            cell = book.active.cell(1, column)
            cell.fill = PatternFill(fill_type='solid', fgColor='FFFFFF00')
            if fill_values:
                cell.value = 100
        if change_other:
            book.active['C2'] = 100
        book.save(path)
        book.close()
        return SimpleNamespace(
            file_role='direct_attachment', download_status='verified',
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(), size_bytes=path.stat().st_size,
            original_name=name, local_relpath=path,
        )

    template = workbook(f'{title}v1.0.xlsx', False)
    completed = workbook(f'{title}v1.0-示例公司.xlsx', True)
    assert source_library._own_completed_roster(None, rules, row, [template, completed], payload)
    unrelated = workbook(f'{title}v1.0-示例公司.xlsx', True, change_other=True)
    assert not source_library._own_completed_roster(None, rules, row, [template, unrelated], payload)
