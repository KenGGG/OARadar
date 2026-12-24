import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.db.models import ArchivedFile, OAManifestItem
from oa_knowledge.source_library import classify_library_item, _internal_body_context
from test_source_library import setup_case, enable_external_routing
from test_library_review_evidence import add_preview


@pytest.mark.parametrize('title,body,attachment', [
    (
        '合同修订征求意见稿',
        '各位领导：风险合规部于3月6日将业务合同征求意见稿发至各位主要领导群，烦请各位领导于4月7日前尽快反馈，集中讨论后确定合同版本。',
        '## 合成合同修订稿\n甲方：合成租赁\n乙方：外部企业',
    ),
    (
        '关于合成采购合同修订征求意见的通知',
        '各位领导：合成采购部于5月6日将业务合同征求意见稿发至各位主要领导群，烦请各位领导于5月9日前尽快反馈，集中讨论后确定合同版本。',
        '## 合成采购合同\n采购方：合成租赁\n乙方：合成供应商',
    ),
    (
        '原始权益人-合成专项计划跟踪评级反馈事项',
        '我部协同合成行政部收集资料，现重新上传提供至合成行政部同事。\n合成项目部：合成人',
        '# 合成租赁 信用评级资料清单\n## 致:合成租赁\n答:有，详见我司提供的附件。',
    ),
    (
        '2025年年度审计资料',
        '2025年年度审计事务所已开始现场审计，请各部门按资料要求本周内提供所需资料。',
        '| 序号 | 科目名称 | 资料清单 | 备注 | 是否提供 |\n| 1 | 货币资金 | 2025年11-12月银行对账单以及余额调节表 |',
    ),
    (
        '合成项目售后回租项目转入款项用途说明1228',
        '2025年12月28日，合成集团转入5万元，其中一部分用于支付第7期租金，剩余用于补足风险金。',
        '合成集团 12 月 28 日，分 2 笔转入 5 万元。\n<table><tr><td>收款人</td><td>户名</td><td>合成租赁</td></tr></table>',
    ),
    (
        '关于2096年预算的编制工作',
        '为做好2096年全面预算编制工作，请各部门认真填写各项预算数据并发合成预算部统一汇总，各部门预算需经分管领导审批后再上报。',
        '| 预算资产负债表 |\n| 编制单位：合成租赁 |',
    ),
    (
        '预算目标及财会风险防控专题会提供资料',
        '会议名称：预算目标及财会风险防控专题会。由企划部提供上述内容，由金融市场部补充上述内容，由组织人事部补充上述内容。',
        '**业务措施**\n我司将全力配合集团战略定位。\n重点布局分布式光伏。',
    ),
    (
        '关于公司开展资料自查各部门工作内容清单',
        '根据《关于成立公司资料自查工作小组的通知》要求，运营管理部针对公司资料自查内容按各部门细化。\n运营管理部\n2024年3月5日',
        '各部门资料自查内容清单\n公司业务台账由运营管理部核对。',
    ),
    (
        '关于自查员工是否存在漏填示例编号或未校对演示表格的情况',
        '现自查本企业员工是否存在漏填示例编号或未校对演示表格的情况。经核查，我司员工无相关情况。',
        '## 自查表\n| 是否存在漏填示例编号的情况 |\n| 是否存在未校对演示表格的情况 |',
    ),
])
@pytest.mark.parametrize('matching_attachment', [True, False])
def test_internal_self_inspection_requires_matching_attachment(tmp_path, title, body, attachment, matching_attachment):
    settings, engine = setup_case(tmp_path, title, attachment if matching_attachment else '普通参考附件')
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem))
        add_preview(db, row, body)
        result = classify_library_item(db, settings, row)
        assert result['archive_category_id'] == ('SELF' if matching_attachment else 'UNKNOWN')


def test_rating_feedback_rejects_department_name_prefix(tmp_path):
    title = '原始权益人-合成专项计划跟踪评级反馈事项'
    attachment = '# 合成租赁 信用评级资料清单\n## 致:合成租赁\n答:有，详见我司提供的附件。'
    settings, engine = setup_case(tmp_path, title, attachment)
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem))
        add_preview(db, row, '我部协同合成项目部二部收集资料，现重新上传提供至合成项目部同事。\n合成企划部：合成人')
        assert classify_library_item(db, settings, row)['archive_category_id'] == 'UNKNOWN'


@pytest.mark.parametrize('unit,year,expected', [
    ('合成租赁', '2096', 'SELF'),
    ('合成外部机构', '2096', 'UNKNOWN'),
    ('合成租赁', '2024', 'UNKNOWN'),
])
def test_budget_checks_preparing_unit_and_year(tmp_path, unit, year, expected):
    settings, engine = setup_case(tmp_path, '关于2096年预算的编制工作',
                                  f'| 预算资产负债表 |\n| 编制单位：{unit} |')
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem))
        add_preview(db, row, f'为做好{year}年全面预算编制工作，请各部门认真填写各项预算数据并发会计核算部汇总，各部门预算需经分管领导审批后再上报。')
        assert classify_library_item(db, settings, row)['archive_category_id'] == expected


def test_group_filing_forms_use_submitting_company_not_template_header():
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_library import _internal_records_workflow
    from test_archive_classification import specification

    rules = ArchiveRules(specification())
    title = '集团重大事项备案表---甲、乙项目'
    form = '# 合成集团\n备案表\n申报备案单位:\n合成租赁\n编号:BA20990101'
    other = form.replace('BA20990101', 'BA20990102')
    assert _internal_records_workflow(rules, title, [], [form, other])
    assert not _internal_records_workflow(rules, title, [], [form])
    assert not _internal_records_workflow(rules, title, [], [form, form.replace('编号:', '编号： ')])
    assert not _internal_records_workflow(rules, title, [], [form, other.replace('合成租赁', '外部企业')])


@pytest.mark.parametrize('changed', ['', 'original', 'product', 'amount', 'package'])
def test_tracking_report_requires_two_integrity_checked_payment_notices(tmp_path, monkeypatch, changed):
    from hashlib import sha256
    from types import SimpleNamespace
    from oa_knowledge import runtime_paths, source_library
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_markdown import service
    from test_archive_classification import specification

    def fixture(name, item_id):
        path = tmp_path / name
        raw = name.encode()
        path.write_bytes(raw)
        return SimpleNamespace(local_relpath=name, sha256=sha256(raw).hexdigest(), size_bytes=len(raw),
                               oa_item_id=item_id, file_role='direct_attachment')

    report = fixture('report.docx', 1)
    first = fixture('notice-1.docx', 2)
    second = fixture('notice-2.docx', 3 if changed == 'package' else 2)
    artifacts = {}
    for file, alias, period, amount in (
        (first, '合成市东港', 6, '50,000.00'),
        (second, '合成市城市建设', 4, '30,000.00' if changed == 'amount' else '40,000.00'),
    ):
        text = (
            f'致：【{alias}有限公司】\n'
            f'| 【第{period}期】 | 【{amount}元】 | 【2025年3月5日】 |\n'
            '户名：【合成租赁】\n合成租赁 （盖章）'
        )
        path = tmp_path / (file.local_relpath + '.md')
        path.write_text(text, encoding='utf8')
        artifacts[file.local_relpath] = SimpleNamespace(
            output_relpath=path.name, product_sha256=sha256(path.read_bytes()).hexdigest(), source_sha256=file.sha256)
    if changed == 'original':
        (tmp_path / second.local_relpath).write_bytes(b'tampered')
    if changed == 'product':
        (tmp_path / artifacts[second.local_relpath].output_relpath).write_bytes(b'tampered')
    monkeypatch.setattr(runtime_paths, 'resolve_original_path', lambda settings, path: tmp_path / path)
    monkeypatch.setattr(source_library, 'resolve_cache_path', lambda settings, path: tmp_path / path)
    monkeypatch.setattr(service, '_active_artifact', lambda session, file: artifacts[file.local_relpath])
    candidates = iter(([first], [second]))
    session = SimpleNamespace(scalars=lambda _: next(candidates))
    text = (
        '# 合成项目反馈\n2025年3月5日为合成东港集团项目第6期租金支付日和合成城建集团项目第4期租金支付日，'
        '到期租金分别为5.00万元和4.00万元。\n我司给两个企业寄出租赁费用支付通知书原件。'
    )
    assert bool(source_library._linked_rent_notice_evidence(
        session, None, ArchiveRules(specification()), '合成项目跟踪反馈', report, text)) == (not changed)


@pytest.mark.parametrize('changed', ['', 'row', 'package', 'owner', 'product'])
def test_department_worksheet_requires_two_verified_company_reports(tmp_path, monkeypatch, changed):
    from hashlib import sha256
    from types import SimpleNamespace
    from oa_knowledge import runtime_paths, source_library
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_markdown import service
    from test_archive_classification import specification

    title = '业务九部服务区内企业汇总'
    header = '## 企业名单\n| 企业名称 | 提供服务的时间 | 服务内容 | 行业 | 成立年 | 注册办公地 | 注册资本 | 股东结构 | 投资机构 | 法人 | 实控人背景 | 重要资质 | 公开信息 | 分类 |\n'
    row = '| 合成企业 | 2023-05-04 | 合成服务 | 合成行业 | 2010 | 合成区域 | 100 | 合成股东 | 合成基金 | 合成人 | 简介甲 | 资格 | 信息 | 类别 |\n'
    own = row.replace('合成基金', '合成租赁')
    reference = header + row.replace('简介甲', '简介乙') + own.replace('合成企业', '企业乙') + own.replace('合成企业', '企业丙')

    def file(name, item_id):
        data = name.encode()
        (tmp_path / name).write_bytes(data)
        return SimpleNamespace(original_name=name, local_relpath=name, sha256=sha256(data).hexdigest(),
                               size_bytes=len(data), oa_item_id=item_id, file_role='direct_attachment')

    source = file(title + '.xlsx', 1)
    first = file('服务区内企业汇总-合成租赁.xlsx', 2)
    second = file('服务区内企业汇总-合成租赁2023年5月.xlsx', 2 if changed == 'package' else 3)
    artifacts = {}
    for candidate in (first, second):
        path = tmp_path / (candidate.local_relpath + '.md')
        document = reference
        if candidate is second:
            if changed == 'row':
                document = document.replace('2023-05-04', '2023-05-05')
            if changed == 'owner':
                document = document.replace('合成租赁', '外部企业')
        path.write_text(document, encoding='utf8')
        artifacts[candidate.local_relpath] = SimpleNamespace(
            output_relpath=path.name, product_sha256=sha256(path.read_bytes()).hexdigest(), source_sha256=candidate.sha256)
        if candidate is second and changed == 'product':
            path.write_bytes(b'tampered')
    monkeypatch.setattr(runtime_paths, 'resolve_original_path', lambda settings, path: tmp_path / path)
    monkeypatch.setattr(source_library, 'resolve_cache_path', lambda settings, path: tmp_path / path)
    monkeypatch.setattr(service, '_active_artifact', lambda session, candidate: artifacts[candidate.local_relpath])
    session = SimpleNamespace(scalars=lambda _: [first, second])
    assert bool(source_library._linked_service_workbook_evidence(
        session, None, ArchiveRules(specification()), title, source, header + row)) == (not changed)


@pytest.mark.parametrize('changed', ['', 'role', 'signature', 'same_item', 'product'])
def test_performance_assessment_requires_independent_appointments(tmp_path, monkeypatch, changed):
    from hashlib import sha256
    from types import SimpleNamespace
    from oa_knowledge import runtime_paths, source_library
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.source_markdown import service
    from test_archive_classification import specification

    artifacts = {}

    def fixture(name, item_id, text):
        raw = name.encode()
        (tmp_path / name).write_bytes(raw)
        product = tmp_path / (name + '.md')
        product.write_text(text, encoding='utf8')
        source_hash = sha256(raw).hexdigest()
        artifacts[name] = SimpleNamespace(output_relpath=product.name, source_sha256=source_hash,
                                          product_sha256=sha256(product.read_bytes()).hexdigest())
        return SimpleNamespace(original_name=name, local_relpath=name, sha256=source_hash,
                               size_bytes=len(raw), oa_item_id=item_id, file_role='direct_attachment',
                               download_status='verified')

    workbooks = [fixture(f'2098年度绩效考核评分表-{department}（样例）.xlsx', 1,
                         f'## {sheet}\n| 被考核对象：{name} | NaN |\n| 序号 | 考核指标 | 目标值 |')
                 for department, sheet, name in [('企划部', '测试甲', '测试甲'),
                                                  ('会计核算部', '总监', '财务总监'),
                                                  ('组织人事部', '测试乙', '测试乙')]]
    appointments = []
    for index, (name, role) in enumerate([('测试甲', '总经理助理'), ('测试乙', '组织人事部总监')]):
        if index and changed == 'role':
            role = '组织人事部经理'
        signature = '外部企业' if index and changed == 'signature' else '合成租赁'
        appointments.append(fixture(f'关于{name}同志职务任职的通知.pdf',
                                    2 if changed == 'same_item' else index + 2,
                                    f'# 合成租赁文件\n合租〔2098〕{index + 1}号\n'
                                    f'## 关于{name}同志职务任职的通知\n'
                                    f'{name}同志任合成租赁{role}。\n{signature}\n2098年2月1日'))
    if changed == 'product':
        (tmp_path / artifacts[appointments[-1].local_relpath].output_relpath).write_bytes(b'tampered')
    monkeypatch.setattr(runtime_paths, 'resolve_original_path', lambda settings, path: tmp_path / path)
    monkeypatch.setattr(source_library, 'resolve_cache_path', lambda settings, path: tmp_path / path)
    monkeypatch.setattr(service, '_active_artifact', lambda session, file: artifacts[file.local_relpath])
    choices = iter([[appointment] for appointment in appointments])
    session = SimpleNamespace(scalars=lambda _: next(choices))
    assert bool(source_library._linked_performance_assessment_evidence(
        session, None, ArchiveRules(specification()),
        '2098年绩效考核指标（总助、业务二部、计财部、综合部）', workbooks)) == (not changed)


@pytest.mark.parametrize('changed', ['', 'department', 'recipient', 'same_item', 'unverified'])
def test_ip_worksheet_requires_department_approval_and_two_exact_counterparties(monkeypatch, changed):
    from types import SimpleNamespace
    from oa_knowledge import source_library
    from oa_knowledge.archive_classification import ArchiveRules
    from test_archive_classification import specification

    worksheet = SimpleNamespace(oa_item_id=1, file_role='direct_attachment',
                                original_name='重点任务工作情况表-业务五部.xlsx')
    approval = SimpleNamespace(oa_item_id=2)
    first = SimpleNamespace(oa_item_id=2 if changed == 'same_item' else 3)
    second = SimpleNamespace(oa_item_id=first.oa_item_id)
    department = '业务一部' if changed == 'department' else '业务五部'
    documents = {
        id(worksheet): '| 序号 | 内容 | 工作分工 | 工作进展 | 下一步工作计划 |\n'
                       '| 1 | 深入开展知识产权质押融资 | NaN | 目前已经上报甲方测试科技有限公司项目。'
                       '已营销并在整理材料的项目有乙方测试科技有限公司等项目；'
                       '已联系准备拜访营销的项目有丙方测试科技有限公司等项目。 | 推进知识产权融资 |',
        id(approval): '# 合成租赁 项目预审委员会会议决议\n'
                      f'会议听取了{department}经办人员有关“甲方测试科技有限公司知识产权许可项目”的汇报。\n合成租赁',
    }
    for candidate, recipient in [(first, '乙方测试科技有限公司'),
                                 (second, '其他测试科技有限公司' if changed == 'recipient' else '丙方测试科技有限公司')]:
        documents[id(candidate)] = (f'## 许可使用费支付通知书\n致:【{recipient}】\n'
                                    '《专利独占许可协议》\n户名:合成租赁\n合成租赁（公章）:')
    if changed == 'unverified':
        documents[id(second)] = None
    monkeypatch.setattr(source_library, '_verified_linked_text',
                        lambda session, settings, file: (documents[id(file)], (str(id(file)), 'product')))
    session = SimpleNamespace(scalars=lambda _: [approval, first, second])
    assert bool(source_library._linked_ip_worksheet_evidence(
        session, None, ArchiveRules(specification()),
        '2022年上半年知识产权工作情况和工作计划情况表', worksheet)) == (not changed)


@pytest.mark.parametrize('changed', ['', 'roster', 'host', 'foreign', 'future', 'truncated'])
def test_team_meeting_requires_exact_charter_and_invitees(monkeypatch, changed):
    from types import SimpleNamespace
    from oa_knowledge import source_library
    from oa_knowledge.archive_classification import ArchiveRules
    from test_archive_classification import specification

    row = SimpleNamespace(title='测试规划专项小组研讨会', oa_item_key='done:1')
    host = '测试辛' if changed == 'host' else '测试甲'
    last = '测试壬' if changed == 'roster' else '测试己'
    body = (f'会议详情 {row.title}\n会议时间: 2023-03-09 15:00 - 16:30\n会议地点: 公司大会议室\n'
            f'与会人员 邀请 测试乙 测试丙 测试丁 测试戊 {last}\n主持人 {host}')
    owner = '外部企业' if changed == 'foreign' else '合成租赁'
    date = '2023年3月10日' if changed == 'future' else '2023年2月20日'
    document = ('**关于成立测试规划专项小组的通知**\n'
                '1、组长：测试庚 总经理\n2、副组长（执行组长）：测试甲 执行负责人\n'
                '3、副组长：测试乙 助理\n4、成员：测试丙、测试丁、测试戊、测试己\n'
                f'{owner}\n\n{date}')
    monkeypatch.setattr(source_library, '_verified_linked_text',
                        lambda *args: (document, ('original', 'product')))
    session = SimpleNamespace(scalars=lambda _: [SimpleNamespace(oa_item_id=2)])
    payload = dict(source='oa_body_preview', content_available=True, body=body,
                   body_truncated=changed == 'truncated')
    assert bool(source_library._linked_team_meeting_evidence(
        session, None, ArchiveRules(specification()), row, payload)) == (not changed)


@pytest.mark.parametrize('changed', ['', 'sender', 'deadline', 'issuer', 'assignment', 'unverified'])
def test_trademark_training_requires_verified_company_assignment(monkeypatch, changed):
    from datetime import datetime
    from types import SimpleNamespace
    from oa_knowledge import source_library
    from oa_knowledge.archive_classification import ArchiveRules
    from test_archive_classification import specification

    row = SimpleNamespace(title='商标证券化评估培训-合成评估', oa_item_key='done:1',
                          sender='测试乙' if changed == 'sender' else '测试甲',
                          initiated_at=datetime(2021, 6, 10))
    issuer = '外部企业' if changed == 'issuer' else '合成租赁'
    deadline = '6月9日' if changed == 'deadline' else '7月6日'
    assignment = '商标销售培训' if changed == 'assignment' else '商标选择与价值评估的培训'
    document = (f'**{issuer}**\n\n**工作会议纪要**\n\n2021年6月8日\n\n'
                '商标证券化工作执行小组组长主持召开商标证券化工作小组会议。\n'
                '运营管理部测试甲汇报项目进度。\n'
                f'{assignment}。运营管理部在{deadline}前开展不少于1场的商标知识培训，聘请专业机构培训。\n'
                f'{issuer}组织人事部印发 2021年6月8日')
    monkeypatch.setattr(source_library, '_verified_linked_text',
                        lambda *args: (None, None) if changed == 'unverified' else (document, ('original', 'product')))
    session = SimpleNamespace(scalars=lambda _: [SimpleNamespace(oa_item_id=2)])
    assert bool(source_library._linked_trademark_training_evidence(
        session, None, ArchiveRules(specification()), row)) == (not changed)


@pytest.mark.parametrize('changed', ['', 'lead', 'roster', 'same_item', 'unverified', 'unrelated_title', 'split_lead',
                                     'before_window', 'after_window'])
@pytest.mark.parametrize('title', ['业务制度修改讨论', '修订合成管理制度研讨会'])
def test_policy_meeting_requires_verified_policy_lead_and_full_roster(monkeypatch, changed, title):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from sqlalchemy import create_engine
    from oa_knowledge.db.models import Base, OAItem
    from oa_knowledge import source_library
    from oa_knowledge.archive_classification import ArchiveRules
    from test_archive_classification import specification

    row = SimpleNamespace(title=title, oa_item_key='done:1', sender='测试甲',
                          initiated_at=datetime(2020, 11, 4, 11, tzinfo=timezone(timedelta(hours=8))))
    payload = dict(source='oa_body_preview', content_available=True,
                   body=f'会议详情 {title}\n发起人: 测试甲 (2020-11-04 11:00:00)\n'
                        '会议时间: 2020-11-04 16:00\n会议地点: 大会议室\n'
                        '与会人员 邀请 测试乙 测试丙 测试丁 测试戊 测试己 测试庚\n'
                        '主持人 测试甲\n记录人 测试甲')
    documents = [
        '# 合成租赁\n# 专题会会议纪要\n合租[2020]1号\n2020年11月26日\n'
        '签发人:测试乙\n测试甲、测试乙、测试丙、测试丁出席了会议。\n'
        f"由总经理助理{'测试乙' if changed == 'lead' else '测试甲'}同志牵头完善公司各项规章制度。",
        '合成租赁\n工作会议纪要\n2021年6月8日\n参会人员:测试甲、测试戊、测试己\n合成租赁组织人事部印发',
        '# 合 成 租 赁工作会议纪要\n2021年6月17日\n合成议题\n'
        f"参会人员:测试甲、测试乙、{'测试辛' if changed == 'roster' else '测试庚'}\n合成租赁组织人事部印发",
    ]
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        items = []
        texts = {}
        noise = OAItem(oa_item_key='done:other-minutes', source_channel='done', initiated_at=row.initiated_at,
                       title='其他议题会议纪要')
        for i in range(25):
            key = f'other-{i}'
            session.add(ArchivedFile(item=noise, original_name=f'{key}.pdf', attachment_key=key,
                                     source_container_key='synthetic', file_role='official_attachment', download_status='verified'))
            texts[key] = '其他议题'
        session.flush()
        midnight = row.initiated_at.replace(hour=0)
        first = midnight - timedelta(days=45)
        stop = midnight + timedelta(days=241)
        dates = (first - timedelta(microseconds=1) if changed == 'before_window' else first,
                 row.initiated_at, stop if changed == 'after_window' else stop - timedelta(microseconds=1))
        for i, (caption, archived_at) in enumerate(zip(('合成专题会议纪要', '合成工作推进会', '合成推进协调会'), dates, strict=True)):
            item = OAItem(oa_item_key=f'done:minutes-{i}', source_channel='done', initiated_at=archived_at,
                          title='合成资料' if i == 2 and changed == 'unrelated_title' else caption)
            items.append(item)
            source = ArchivedFile(item=items[0] if changed == 'same_item' else item,
                                  original_name=f'{i}.pdf', attachment_key=str(i), source_container_key='synthetic',
                                  file_role='official_body', download_status='pending' if i == 2 and changed == 'unverified' else 'verified')
            session.add(source)
            texts[source.attachment_key] = documents[i]
        if changed == 'split_lead':
            texts['0'] = documents[0].replace('测试甲、测试乙、测试丙、测试丁出席了会议', '测试辛出席了会议')
            session.add(ArchivedFile(item=items[0], original_name='alternate.pdf', attachment_key='alternate',
                                     source_container_key='synthetic', file_role='official_attachment', download_status='verified'))
            texts['alternate'] = '合成租赁\n工作会议纪要\n合成议题\n参会人员:测试甲、测试乙、测试丙、测试丁\n合成租赁组织人事部印发'
        session.flush()
        monkeypatch.setattr(source_library, '_verified_linked_text',
                            lambda session, settings, file: (texts[file.attachment_key], ('source', 'product')))
        assert bool(source_library._linked_policy_meeting_evidence(
            session, None, ArchiveRules(specification()), row, payload)) == (not changed)
    engine.dispose()


@pytest.mark.parametrize('year,company,expected', [
    ('2025', '合成租赁', 'SELF'),
    ('2024', '合成租赁', 'UNKNOWN'),
    ('2025', '外部企业', 'UNKNOWN'),
])
def test_payroll_settlement_requires_matching_year_and_company(tmp_path, year, company, expected):
    title = '区属国企本部及子企业2025年度工资总额清算情况表-合成租赁'
    sheet = (
        f'| 区属国企本部及二级企业{year}年度工资总额清算情况表 |\n'
        f'| 1 | {company} | 任期激励 | 10 |'
    )
    settings, engine = setup_case(tmp_path, title, sheet)
    with Session(engine) as db:
        result = classify_library_item(db, settings, db.scalar(select(OAManifestItem)))
        assert result['archive_category_id'] == expected
        assert result['needs_review'] == (expected == 'UNKNOWN')


@pytest.mark.parametrize('company,entry,expected', [
    ('合成租赁', '| 1 | 合成客户 | 售后回租 | 100 | 存续 |', 'SELF'),
    ('外部机构', '| 1 | 合成客户 | 售后回租 | 100 | 存续 |', 'UNKNOWN'),
    ('合成租赁', '', 'UNKNOWN'),
])
@pytest.mark.parametrize('title', ['关于核验要求补充业务台账材料的事项', '第二批合成资料收集'])
def test_audit_ledger_requires_company_filename_and_populated_sheet(tmp_path, company, entry, expected, title):
    sheet = '| 序号 | 企业名称 | 业务模式 | 放款金额 | 项目状态 |\n' + entry
    settings, engine = setup_case(tmp_path, title, sheet)
    with Session(engine) as db:
        source = db.scalar(select(ArchivedFile))
        source.original_name = f'{company}2023年-2025年4月项目台账.xlsx'
        row = db.scalar(select(OAManifestItem))
        add_preview(db, row, '根据审计要求，请补充融资租赁台账，经分管领导审批后于下周报给我。')
        result = classify_library_item(db, settings, row)
        assert result['archive_category_id'] == expected
        assert result['needs_review'] == (expected == 'UNKNOWN')


@pytest.mark.parametrize('title,body', [
    ('关于开展年度评分工作的通知', '全体员工：\n我司拟启动年度考核，请各部门提交评分表。'),
    ('关于电脑更换需求征集的通知', '各部门经办：\n针对公司目前使用多年的电脑，请提交更换申请。'),
    ('业务系统专题讨论会', '各位领导：\n公司将召开业务系统讨论会，请准时参会。'),
    ('关于监管账户支付租前息的申请', '根据我司与合成客户签订的合同，需复核支付本期租前息，妥否请批示。'),
    ('关于报送合成改革工作进展的说明', '根据监管要求，需我司报送工作进展，现将情况汇报如下。'),
    ('关于规范休假申请流程的通知', '各位领导、同事：\n为保障公司各项业务开展，员工须提交休假申请后办理休假。'),
    ('请协助提供合成报告书电子版', '我司需补充提供合成报告书，请协助提供。妥否，请批示。'),
    ('合成公司员工花名册', '根据上级要求，现提供员工名册并报送，妥否，请批示。'),
    ('关于公司章程征求意见', '各位领导：\n根据此前公司章程讨论会内容，现完成条款修改，请反馈意见。'),
    ('关于征求绩效办法意见的通知', '各位同事：\n公司人力条线拟修订绩效办法，请通过OA反馈修改意见。'),
])
def test_readonly_body_resolves_internal_source(tmp_path, title, body):
    settings, engine = setup_case(tmp_path, title, '普通参考附件')
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem))
        add_preview(db, row, body)
        result = classify_library_item(db, settings, row)
        assert result['archive_category_id'] == 'SELF'
        assert result['classification_source'] == 'internal_body_context'
        assert not result['needs_review']


@pytest.mark.parametrize('title,body', [
    ('【文件传阅】年度评分通知', '全体员工：\n我司拟启动年度考核，请提交评分表。'),
    ('关于年度评分的通知(由合成人原发)', '全体员工：\n我司拟启动年度考核，请提交评分表。'),
    ('合成集团关于印发培训制度的通知', '全体员工：\n我司拟开展培训，请提交申请。'),
    ('关于合成事项的通知', '各单位：\n我司拟邀请贵司参加会议。'),
    ('关于合成事项的通知', '各位同事：\n参考合成公司的制度。'),
    ('关于合成事项的通知', '模板\n全体员工：\n我司拟开展考核，请提交评分。'),
])
def test_relay_and_unsupported_mentions_are_not_internal(title, body):
    assert not _internal_body_context(title, [body])


def test_declared_external_issuer_wins_over_internal_voice(tmp_path):
    settings, engine = setup_case(tmp_path, '关于年度评分的通知', '普通附件')
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem))
        add_preview(db, row, '发文单位：合成监管局\n全体员工：\n我司拟开展考核，请提交评分表。')
        assert classify_library_item(db, settings, row)['archive_category_id'] == 'EXTERNAL'


def test_company_letterhead_and_internal_form_identify_owner(tmp_path):
    settings, engine = setup_case(tmp_path, '关于合成项目风险金抵租的请示', '普通附件')
    with Session(engine) as db:
        enable_external_routing(db)
        row = db.scalar(select(OAManifestItem))
        add_preview(db, row, '合成租赁\n内部事项呈批表\n文件标题\n合成项目请示')
        assert classify_library_item(db, settings, row)['archive_category_id'] == 'SELF'


def test_primary_request_body_wins_over_reference_attachment_issuers(tmp_path):
    settings, engine = setup_case(tmp_path, '关于向审计组提供合成材料的请示', '发文单位：合成监管局\n发文单位：合成集团')
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem))
        add_preview(db, row, '各位领导：\n根据通知，拟向审计组提供资料，详见附件。\n妥否，请批示。')
        result = classify_library_item(db, settings, row)
        assert result['archive_category_id'] == 'SELF' and not result['needs_review']


def test_foreign_company_request_is_not_our_workflow(tmp_path):
    settings, engine = setup_case(tmp_path, '关于报送合成材料的请示', '普通参考附件')
    with Session(engine) as db:
        enable_external_routing(db)
        row = db.scalar(select(OAManifestItem))
        add_preview(db, row, '合成集团\n关于报送合成材料的请示\n各位领导：\n我司拟报送资料。妥否，请批示。')
        assert classify_library_item(db, settings, row)['archive_category_id'] == 'GROUP'


@pytest.mark.parametrize('letterhead', ['合成外部科技有限公司', '北京市合成监管局', '合 成 外 部 科 技 有 限 公 司'])
def test_unregistered_foreign_letterhead_does_not_become_our_request(tmp_path, letterhead):
    settings, engine = setup_case(tmp_path, '关于报送合成资料的请示', '普通参考附件')
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem))
        add_preview(db, row, letterhead + '\n关于报送合成资料的请示\n各位领导：\n我司拟报送资料。妥否，请批示。')
        assert classify_library_item(db, settings, row)['archive_category_id'] != 'SELF'


@pytest.mark.parametrize('code,expected', [('合租', 'SELF'), ('合监', 'UNKNOWN')])
def test_department_submission_uses_own_policy_reference(tmp_path, code, expected):
    settings, engine = setup_case(tmp_path, '业务二部6月有效拜访佐证材料', '普通附件')
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem))
        add_preview(db, row, f'各位领导，现根据{code}【2026】7号文件要求，报送业务二部6月有效拜访佐证材料，详见附件。')
        assert classify_library_item(db, settings, row)['archive_category_id'] == expected
