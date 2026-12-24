from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.source_library import _internal_records_workflow
from test_archive_classification import specification


def test_position_risk_report_requires_same_department_and_checklist_subject():
    rules = ArchiveRules(specification())
    title = '岗位操作风险排查防控工作的情况汇报'
    body = '业务三部展开部门风险点自查，并组织部门内部互查。'
    checklist = '| 合成租赁业务三部岗位操作风险排查防控责任清单 |'
    assert _internal_records_workflow(rules, title, [body], [checklist])
    for original, replacement in [('操作', '廉政'), ('三部', '二部'), ('合成租赁', '外部企业')]:
        assert not _internal_records_workflow(rules, title, [body], [checklist.replace(original, replacement)])


def test_audit_supplement_requires_matching_ledger_year_when_specified():
    rules = ArchiveRules(specification())
    title = '关于2025年度审计需补充材料的事项'
    body = '根据审计要求，请合成财务部提供附件材料。'
    ledger = '| 核算账簿 | 01-合成租赁-2025会计准则账簿 |\n| 核算账簿名称 | 凭证号 | 分录号 |'
    assert _internal_records_workflow(rules, title, [body], [ledger])
    assert not _internal_records_workflow(rules, title, [body.replace('合成财务部', '合成财务部二组')], [ledger])
    assert _internal_records_workflow(rules, '关于审计需补充材料的事项', [body], [ledger])
    assert not _internal_records_workflow(rules, title, [body], [ledger.replace('2025', '2024')])
    assert not _internal_records_workflow(rules, title, [body], [ledger.replace('合成租赁', '外部企业')])


def test_payroll_accrual_requires_configured_finance_department_period_and_approval():
    title = '2026年工资总额3月底新增计提数报送'
    body = '根据合成核算部通知，人力条线拟报2026年工资总额3月底新增计提数。妥否，请批示。'
    rules = ArchiveRules(specification(), regional_config={'finance_departments': ['合成核算部']})
    assert _internal_records_workflow(rules, title, [body], [])
    for old, new in [('合成核算部', '合成核算部二组'), ('2026', '2025'), ('3月底', '4月底'), ('请批示', '供参考')]:
        assert not _internal_records_workflow(rules, title, [body.replace(old, new)], [])
    disabled = ArchiveRules(specification(), regional_config={'finance_departments': []})
    assert not _internal_records_workflow(disabled, title, [body], [])


def test_risk_consultation_requires_finance_and_another_internal_recipient():
    rules = ArchiveRules(specification())
    title = '关于征求对公司风控制度修改意见的通知'
    def matches(recipients, destination='合成反馈部', signer='合成签发部'):
        notice = f'# {title}\n{recipients}：\n我司拟修订风险管理制度。\n请审阅。\n以部为单位反馈至{destination}。\n{signer}'
        return _internal_records_workflow(rules, title, [], [notice])
    assert matches('合成甲部、合成财务部')
    assert not matches('合成甲部、合成财务部', signer='合成审核部')
    assert not matches('合成甲部、合成财务部', destination='合成反馈部二组')
    assert matches('合成财务部、合成乙部')
    assert not matches('外部机构、合成财务部')
    assert not matches('合成甲部、合成乙部')
    assert not matches('合成甲部、合成财务部、外部机构')


def test_project_admission_standard_matches_both_business_and_heading():
    rules = ArchiveRules(specification(), regional_config={'internal_departments': ['合成甲部', '合成乙部']})
    title = '合成采购项目准入标准'
    body = '针对我司重点发展的合成采购业务，合成甲部协同合成乙部讨论并拟定了准入标准。'
    document = '# 合成采购项目\n## 准入标准'
    assert _internal_records_workflow(rules, title, [body], [document])
    assert not _internal_records_workflow(rules, title, [body.replace('合成采购', '其他')], [document])
    assert not _internal_records_workflow(rules, title, [body], [document.replace('采购', '库存')])
    for partner in ('合成甲部', '外部机构', '合成乙部二组'):
        assert not _internal_records_workflow(rules, title, [body.replace('合成乙部', partner)], [document])


def test_staff_inspection_requires_both_named_checks_in_the_form():
    rules = ArchiveRules(specification())
    title = '关于自查员工是否存在重复登记或漏填报表的情况'
    body = '现自查本企业员工是否存在重复登记或漏填报表的情况。经核查，我司员工无相关情况。'
    form = '# 自查表\n| 是否存在重复登记的情况 |\n| 是否存在漏填报表的情况 |'
    assert _internal_records_workflow(rules, title, [body], [form])
    assert not _internal_records_workflow(rules, title, [body], [form.replace('漏填报表', '重复登记')])
    assert not _internal_records_workflow(rules, title, [body.replace('重复登记', '其他事项')], [form])


def test_system_discussion_requires_matching_subject_and_own_draft():
    rules = ArchiveRules(specification())
    title = '合成采购系统讨论会'
    body = '根据领导要求，召开合成采购系统需求讨论会议。'
    draft = '# 合成采购管理系统招标需求（讨论稿）\n合成租赁'
    assert _internal_records_workflow(rules, title, [body], [draft])
    assert not _internal_records_workflow(rules, title, [body], [draft.replace('采购', '库存')])
    assert not _internal_records_workflow(rules, title, [body], [draft.replace('合成租赁', '外部企业')])


def test_group_discussion_requires_addressed_group_and_company_rating_sheet():
    rules = ArchiveRules(specification())
    title = '合成评审工作小组讨论会预通知'
    body = '各位合成评审工作小组成员：拟召开产品标准化评分及工作方法讨论会。'
    sheet = '| 合成租赁光伏EPC产品客户信用评级表 |'
    assert _internal_records_workflow(rules, title, [body], [sheet])
    assert not _internal_records_workflow(rules, title, [body.replace('合成评审', '其他')], [sheet])
    assert not _internal_records_workflow(rules, title, [body], [sheet.replace('合成租赁', '外部企业')])


def test_audit_inventory_requires_matching_year_in_the_inventory_column():
    rules = ArchiveRules(specification())
    title = '2025年年度审计资料'
    body = '2025年年度审计事务所已开始现场审计，请各部门按资料要求本周提供所需资料。'
    heading = '| 是否提供 | 资料清单 | 科目名称 |'
    entry = '2025年1至3月银行对账单及余额调节表'
    def matches(table):
        return _internal_records_workflow(rules, title, [body], [heading + '\n' + table])
    assert matches(f'| 是 | {entry} | 合成科目 |')
    assert not matches(f'| 是 | {entry.replace("2025", "2024")} | 合成科目 |')
    assert not matches(f'| 是 | 空 | {entry} |')
    assert not matches(f'\n| 是 | {entry} | 合成科目 |')
    revised = '2025年度审计，会计师事务所已启动现场审计。请各部门根据附件清单提交审计资料。'
    table = heading + f'\n| 是 | {entry} | 合成科目 |'
    for narrative, expected in [(revised, True), (revised.replace('2025', '2024'), False),
                                (revised.replace('已启动', '尚未启动'), False),
                                (revised.replace('提交', '暂缓提交'), False)]:
        assert bool(_internal_records_workflow(rules, '2025年度审计资料', [narrative], [table])) == expected


def test_department_checklist_requires_matching_topic_and_signer():
    rules = ArchiveRules(specification())
    title = '关于公司开展流程自查各部门工作内容清单'
    body = '根据《关于成立公司流程自查工作小组的通知》，运营部针对公司流程自查内容按各部门细化。\n运营部\n2025年6月9日'
    document = '# 各部门流程自查内容清单\n公司业务台账由运营部核对。'
    assert _internal_records_workflow(rules, title, [body], [document])
    assert not _internal_records_workflow(rules, title, [body], [document.replace('运营部', '计划部')])
    assert not _internal_records_workflow(rules, title, [body], [document.replace('运营部', '运营部二部')])
    assert not _internal_records_workflow(rules, title, [body], [document.replace('运营部核对', '计划部核对，运营部收件')])
    assert not _internal_records_workflow(rules, title, [body], [document.replace('流程自查', '财务自查')])


def test_offline_project_handoff_requires_internal_destination_and_inventory():
    rules = ArchiveRules(specification())
    title = '关于向运营中心提供合成项目电子版资料的请示'
    body = '文件无法上传至附件，故用U盘移交至运营管理部，包含基础资料、授信资料、放款资料、租后资料。'
    assert _internal_records_workflow(rules, title, [body], [])
    assert not _internal_records_workflow(rules, title, [body.replace('运营管理部', '外部单位')], [])
    mapped = ArchiveRules(specification(), regional_config={'handoff_recipients': {'合成中心': '甲部'}})
    mapped_title = title.replace('运营中心', '合成中心')
    assert _internal_records_workflow(mapped, mapped_title, [body.replace('运营管理部', '甲部')], [])
    assert not _internal_records_workflow(mapped, mapped_title, [body.replace('运营管理部', '甲部二组')], [])
    assert not _internal_records_workflow(mapped, title, [body], [])


def test_roster_submission_requires_two_own_roster_headings():
    rules = ArchiveRules(specification())
    title = '关于报送2022-2025年业务记录、员工名册及岗位清单等归档事项'
    body = '现需报送以下材料：'
    forms = ['| 合成租赁2022年员工名册 |', '| 合成租赁2022年中层及以上离职人员名册 |']
    assert _internal_records_workflow(rules, title, [body], forms)
    assert not _internal_records_workflow(rules, title, [body], forms[:1])


def test_department_activity_report_requires_matching_filled_budget_row():
    rules = ArchiveRules(specification())
    title = '合成节约活动主题活动推进情况表-业务二部'
    form = '合成节约活动主题活动推进情况表\n| 序号 | 部门/企业 | 预算数 | 实际发生数 |\n| 1 | 业务二部 | 1,000 | 100 |'
    assert _internal_records_workflow(rules, title, [], [form])
    assert not _internal_records_workflow(rules, title, [], [form.replace('业务二部', '业务一部')])


def test_operating_plan_requires_both_department_plans_and_internal_minutes():
    rules = ArchiveRules(specification())
    title = '关于企划部门制定下半年经营计划的通知'
    body = '企划部门负责人须关注指标完成情况，制定下半年示例项目经营计划，并提交给条线负责人。\n2025年7月1日'
    docs = ['# 业务一部2025年下半年业务投放计划', '# 业务二部2025年下半年业务投放计划',
            '# 业务条线工作会议纪要\n内部发送：业务条线全体人员']
    assert _internal_records_workflow(rules, title, [body], docs)
    assert not _internal_records_workflow(rules, title, [body], docs[1:])
    revised = [d.replace('下半年', '上半年').replace('一部', '三部') for d in docs]
    first_half = title.replace('下半年', '上半年')
    assert _internal_records_workflow(rules, first_half, [body.replace('下半年', '上半年')], revised)
    assert not _internal_records_workflow(rules, first_half, [body], revised)
    assert not _internal_records_workflow(rules, title, [body], [docs[0], docs[0], docs[2]])


def test_operating_data_request_requires_finance_assignment_and_matching_sheet():
    rules = ArchiveRules(specification())
    title = '金融局需企业提供经营数据，请于次月中午前报送（营业收入由财务部填写）'
    form = '## 1月\n| 地方金融机构数据统计表(融资租赁) | 合成列 |'
    assert _internal_records_workflow(rules, title, [], [form])
    assert not _internal_records_workflow(rules, title, [], [])
    assert not _internal_records_workflow(rules, title.replace('财务部', '各企业'), [], [form])


def test_regulator_survey_requires_internal_fill_and_return_instruction():
    rules = ArchiveRules(specification())
    title = '金融局调查2020-2025年期间支持合成企业融资情况'
    body = '金融局需调查2020-2025年期间公司支持合成企业融资情况，请安排填写该表，明天反馈给我以便准时上报金融局。'
    assert _internal_records_workflow(rules, title, [body], [])
    assert not _internal_records_workflow(rules, title, [body.replace('反馈给我', '发送至金融局')], [])


def test_exchange_supplement_requires_own_answer_and_internal_assignment():
    rules = ArchiveRules(specification())
    title = '深交所需补充资料'
    body = '深交所需补充下列资料，请于明天前提交（最后一列由财务部填写）。'
    document = '融资租赁业务\n**回复：2025年，合成租赁主要围绕合成业务开展工作。**'
    assert _internal_records_workflow(rules, title, [body], [document])
    assert not _internal_records_workflow(rules, title, [body], [document.replace('合成租赁', '合成集团')])


def test_asset_archive_report_requires_dated_internal_dispatch_and_matching_attachment():
    rules = ArchiveRules(specification())
    title = '关于发布《2025年资产检查报告整理和归档工作报告》的通知'
    body = '运营管理部对资产检查过程中发现的问题进行了梳理总结。现将上述报告发送至各位领导同事处传阅。\n运营管理部\n2025年7月'
    report = '# 2025 年资产检查报告\n# 整理和归档工作报告\n我司运营管理部负责整理。'
    assert _internal_records_workflow(rules, title, [body], [report])
    assert not _internal_records_workflow(rules, title, [body], [report.replace('2025', '2024')])
    assert not _internal_records_workflow(rules, title, [body.split('\n')[0]], [report])
    alternate = body.replace('运营管理部', '合成资产部')
    assert _internal_records_workflow(rules, title, [alternate], [report.replace('运营管理部', '合成资产部')])
    assert not _internal_records_workflow(rules, title, [alternate], [report])


def test_monthly_disclosure_requires_same_year_own_forms_and_document_text():
    from oa_knowledge.source_library import _monthly_disclosure_forms
    rules = ArchiveRules(specification())
    names = ['2025年7月重大信息披露表-合成租赁.pdf', '2025年7月债务合同限制性重大事项填报表-合成租赁.xlsx']
    document = '# 外部机构对我司重大事项限制条款明细（担保合同）'
    assert _monthly_disclosure_forms(rules, '7月重大信息披露工作', names, [document])
    assert not _monthly_disclosure_forms(rules, '7月重大信息披露工作', [names[0].replace('2025', '2024'), names[1]], [document])
    assert not _monthly_disclosure_forms(rules, '7月重大信息披露工作', names, [])


def test_audit_response_requires_internal_reply_and_own_policy():
    rules = ArchiveRules(specification())
    title = '关于合成监管局审计专项整改工作的回复'
    caption = '业务一部关于对《合成审计报告》第一项问题的整改回复'
    body = caption + '在附件中发送，请查收。'
    document = '## ' + caption + '\n我司将执行《合成租赁资产管理办法（试行）》。'
    assert _internal_records_workflow(rules, title, [body], [document])
    assert not _internal_records_workflow(rules, title, [body], [document.replace('合成租赁', '合成集团')])
    assert not _internal_records_workflow(rules, title, ['转发' + body], [document])


def test_training_notice_requires_local_department_and_valid_signature():
    rules = ArchiveRules(specification(), regional_config={'internal_departments': ['合成培训部']})
    title = '关于开展2026年度法律专题培训之《合成主题》的通知'
    body = '各位领导、同事：\n公司特邀合成讲师开展专题法律讲座。\n参会人员：公司领导、各企划部门\n特此通知。\n合成培训部\n2026年3月1日'
    assert _internal_records_workflow(rules, title, [body], [])
    assert not _internal_records_workflow(rules, title, [body.replace('合成培训部', '外部培训部')], [])
    assert not _internal_records_workflow(rules, title, [body.replace('3月1日', '2月30日')], [])


def test_project_report_requires_matching_minutes_and_internal_report():
    rules = ArchiveRules(specification())
    title = '合成项目专项报告'
    body = '根据2025年7月1日的合成项目风险自查专题会议，整理成合成项目专项报告如下。'
    minutes = '# 合成项目风险自查专题会议\n会议时间：2025 年 7 月 1 日\n会议地点：公司会议室\n出席：运营管理部'
    report = '# 合成项目汇报\n我司开展检查，召开合成项目风险自查专题会议，由运营管理部落实。'
    assert _internal_records_workflow(rules, title, [body], [minutes, report])
    assert not _internal_records_workflow(rules, title, [body], [report])
    assert not _internal_records_workflow(rules, title, [body], [minutes.replace('1 日', '2 日'), report])
    alternate = minutes.replace('运营管理部', '合成甲部、合成乙部')
    assert _internal_records_workflow(rules, title, [body], [alternate, report.replace('运营管理部', '合成乙部')])
    assert not _internal_records_workflow(rules, title, [body], [alternate, report])


def test_ledger_update_requires_own_workbook_and_internal_request():
    rules = ArchiveRules(specification())
    body = '请更新附件中的台账，并于明天提交给我。'
    workbook = '## 合成工作表\n| 合成租赁业务台账（2025年） |'
    assert _internal_records_workflow(rules, '更新业务台账', [body], [workbook])
    assert _internal_records_workflow(rules, '下季度台账核对安排', [body], [workbook])
    assert not _internal_records_workflow(rules, '合成会议通知', [body], [workbook])
    assert not _internal_records_workflow(rules, '转发下季度台账核对安排', [body], [workbook])
    assert not _internal_records_workflow(rules, '更新业务台账', [body], [workbook.replace('合成租赁', '合成集团')])
    assert not _internal_records_workflow(rules, '更新业务台账', ['请查收。'], [workbook])


def test_project_material_request_uses_the_own_ledger_as_corroboration():
    rules = ArchiveRules(specification())
    title = '关于合成提供存量项目电子版材料事项'
    body = '根据审计要求，明天下午提交附件中存量项目电子版材料给集团，请问哪个部门负责？'
    ledger = '| 合成租赁业务台账（2025年） |'
    assert _internal_records_workflow(rules, title, [body], [ledger])
    assert not _internal_records_workflow(rules, title, ['请转发附件。'], [ledger])
    assert not _internal_records_workflow(rules, title, [body], [ledger.replace('合成租赁', '合成集团')])


def test_staff_training_collection_requires_internal_delivery_and_form():
    rules = ArchiveRules(specification())
    title = '关于征求2025年度各部门培训需求计划的通知'
    body = '各部门：\n为提高我司员工技能，请以部门为单位将培训需求表交至组织人事部。'
    form = '| 部门培训需求表 |'
    assert _internal_records_workflow(rules, title, [body], [form])
    assert not _internal_records_workflow(rules, title, [body.replace('各部门', '各企业')], [form])
    alternate = '下季度培训需求汇总'
    configured = ArchiveRules(specification(), regional_config={'training_recipient_departments': ['合成人事部']})
    assert _internal_records_workflow(configured, alternate, [body.replace('组织人事部', '合成人事部办理')], [form])
    assert not _internal_records_workflow(configured, alternate, [body], [form])
    empty = ArchiveRules(specification(), regional_config={'training_recipient_departments': []})
    assert not _internal_records_workflow(empty, alternate, [body], [form])
    assert _internal_records_workflow(empty, alternate, [body.replace('组织人事部', '本公司人力部')], [form])
    assert _internal_records_workflow(rules, title, [body.replace('组织人事部', '组织人事部办理')], [form])
    assert _internal_records_workflow(rules, alternate, [body.replace('组织人事部', '本公司人力部')], [form])
    assert not _internal_records_workflow(rules, alternate, [body.replace('组织人事部', '外部机构人力部')], [form])
    assert not _internal_records_workflow(rules, title, [body], [])


def test_records_loan_requires_the_internal_request():
    rules = ArchiveRules(specification())
    title = '原始凭证借出申请'
    body = '原始凭证，申请借出财务档案室扫描留档。'
    assert _internal_records_workflow(rules, title, [body], [])
    assert not _internal_records_workflow(rules, title, [], [])
    assert not _internal_records_workflow(rules, '【文件传阅】' + title, [body], [])
    revised = '会计账簿借出申请'
    assert _internal_records_workflow(rules, revised, [body.replace('原始凭证', '会计账簿')], [])
    assert not _internal_records_workflow(rules, revised, [body], [])


def test_credit_handoff_requires_completed_transfer_and_acceptance_text():
    rules = ArchiveRules(specification())
    title = '授信业务交接表'
    document = ('| 授信业务交接表 |\n| 交接人意见 | 本人已整理合成项目电子档案，并移交给承接人。 |\n'
                '| 承接人意见 | 管理责任由本人自愿承接 |\n| 企划部分管领导意见 |')
    assert _internal_records_workflow(rules, title, [title], [document])
    assert not _internal_records_workflow(rules, title, [title], [document.replace('管理责任由本人自愿承接', '')])
    revised = '合成项目档案交接表'
    assert _internal_records_workflow(rules, revised, [revised], [document.replace(title, revised)])
    assert not _internal_records_workflow(rules, revised, [revised], [document])
    form = (f'| {revised} |\n| 交接人意见 | 已移交合成材料 |\n'
            '| 承接人意见 | 已接收材料 |\n| 分管领导意见 |')
    assert _internal_records_workflow(rules, revised, [revised], [form])
    assert not _internal_records_workflow(rules, revised, [revised], [form.replace('已接收', '尚未接收')])
    for separator in ('：', '\r\n'):
        plain = f'{revised}\r\n交接人意见{separator}已移交材料\r\n承接人意见{separator}已接收材料\r\n分管领导意见'
        assert _internal_records_workflow(rules, revised, [revised], [plain])
        assert not _internal_records_workflow(rules, revised, [revised], [plain.replace('已接收', '待接收')])


def test_flattened_handoff_requires_transfer_and_acceptance_in_one_document():
    rules = ArchiveRules(specification())
    title = '合成材料交接表'
    header = f'{title}\n交接人意见　承接人意见　企划部分管领导意见\n'
    transfer = '本人已整理合成档案，并移交给承接人。'
    acceptance = '管理责任由本人自愿承接。'
    assert _internal_records_workflow(rules, title, [title], [header + transfer + acceptance])
    assert not _internal_records_workflow(rules, title, [title], [header + transfer])
    assert not _internal_records_workflow(rules, title, [title], [header + transfer, header + acceptance])


def test_meeting_materials_require_the_same_named_meeting():
    rules = ArchiveRules(specification())
    title = '合成投资专题会提供资料'
    body = '会议名称：合成投资专题会。由计划部提供上述内容，由研发部补充上述内容，由运营部补充上述内容。'
    document = '**业务措施**\n本公司将落实年度规划。\n重点推进合成示范项目。'
    assert _internal_records_workflow(rules, title, [body], [document])
    assert not _internal_records_workflow(rules, title, [body], [document.rsplit('\n', 1)[0]])
    for marker in ('- ', '1. ', '（一）'):
        listed = document.replace('重点推进', marker + '**重点推进**')
        assert _internal_records_workflow(rules, title, [body], [listed])
    quoted = document.replace('重点推进', '附件引用其他单位重点推进')
    assert not _internal_records_workflow(rules, title, [body], [quoted])
    assert not _internal_records_workflow(rules, title, [body], ['**业务措施**'])
    assert not _internal_records_workflow(rules, title, [body.replace('专题会。', '专题会筹备会。')], [document])
    alternate = '合成协调会议'
    alternate_body = body.replace('合成投资专题会', alternate)
    assert _internal_records_workflow(rules, alternate + '报送材料', [alternate_body], [document])
    assert not _internal_records_workflow(rules, alternate + '报送材料', [body], [document])
    for duplicate in ('计划部', '研发部'):
        assert not _internal_records_workflow(rules, title, [body.replace('运营部', duplicate)], [document])


def test_department_code_must_match_the_document_heading():
    rules = ArchiveRules(specification())
    title = '关于合成项目的通知（合成租赁合规〔2026〕1号）'
    body = '# 关于合成项目的通知\n合成租赁合规〔2026〕1号'
    assert _internal_records_workflow(rules, title, [], [body])
    assert not _internal_records_workflow(rules, title, [], [body.replace('1号', '2号')])
    disabled = ArchiveRules(specification(), regional_config={'department_code_suffixes': []})
    assert not _internal_records_workflow(disabled, title, [], [body])


def test_own_submission_requires_an_internal_approval_request():
    rules = ArchiveRules(specification())
    title = '关于向合成集团报送我司合成指标的报告'
    assert _internal_records_workflow(rules, title, ['我司拟提交指标，盼领导审批！'], [])
    assert not _internal_records_workflow(rules, title, ['请各企业提交指标。'], [])


def test_risk_fund_explanation_requires_receipt_identifying_own_account():
    rules = ArchiveRules(specification())
    title = '合成售后回租项目转入资金使用说明'
    body = '转入100元，扣除罚息后补足风险金。'
    receipt = '贵司合成租赁1234****账号于当日存入人民币100元'
    assert _internal_records_workflow(rules, title, [body], [receipt])
    assert not _internal_records_workflow(rules, title, [body], [receipt.replace('合成租赁', '合成集团')])
