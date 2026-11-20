from oa_knowledge.archive_classification import ArchiveRules
from oa_knowledge.source_library import _internal_records_workflow
from test_archive_classification import specification


def test_offline_project_handoff_requires_internal_destination_and_inventory():
    rules = ArchiveRules(specification())
    title = '关于向运营中心提供合成项目电子版资料的请示'
    body = '文件无法上传至附件，故用U盘移交至运营管理部，包含基础资料、授信资料、放款资料、租后资料。'
    assert _internal_records_workflow(rules, title, [body], [])
    assert not _internal_records_workflow(rules, title, [body.replace('运营管理部', '外部单位')], [])


def test_roster_submission_requires_two_own_roster_headings():
    rules = ArchiveRules(specification())
    title = '关于报送示例事项汇总表及说明材料的通知'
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
    title = '关于示例业务安排的通知'
    body = '合成乙部门负责人须关注指标完成情况，制定下半年示例项目经营计划，并提交给条线负责人。\n2025年7月1日'
    docs = ['# 业务一部2025年下半年业务投放计划', '# 业务二部2025年下半年业务投放计划',
            '# 业务条线工作会议纪要\n内部发送：业务条线全体人员']
    assert _internal_records_workflow(rules, title, [body], docs)
    assert not _internal_records_workflow(rules, title, [body], docs[1:])


def test_operating_data_request_requires_finance_assignment_and_matching_sheet():
    rules = ArchiveRules(specification())
    title = '关于报送示例企业财务统计表的通知'
    form = '## 1月\n| 合成租赁季度样表 | 合成列 |'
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
    title = '关于发布《2025年资产检查报告整理及归档工作报告》的通知'
    body = '运营管理部对资产检查过程中发现的问题进行了梳理总结。现将上述报告发送至各位领导同事处传阅。\n运营管理部\n2025年7月'
    report = '# 2025 年资产检查报告\n# 整理及归档工作报告\n我司运营管理部负责整理。'
    assert _internal_records_workflow(rules, title, [body], [report])
    assert not _internal_records_workflow(rules, title, [body], [report.replace('2025', '2024')])
    assert not _internal_records_workflow(rules, title, [body.split('\n')[0]], [report])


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


def test_project_report_requires_matching_minutes_and_internal_report():
    rules = ArchiveRules(specification())
    title = '合成项目专项报告'
    body = '根据2025年7月1日的合成项目风险自查专题会议，整理成合成项目专项报告如下。'
    minutes = '# 合成项目风险自查专题会议\n会议时间：2025 年 7 月 1 日\n会议地点：公司会议室\n出席：运营管理部'
    report = '# 合成项目汇报\n我司开展检查，召开合成项目风险自查专题会议，由运营管理部落实。'
    assert _internal_records_workflow(rules, title, [body], [minutes, report])
    assert not _internal_records_workflow(rules, title, [body], [report])
    assert not _internal_records_workflow(rules, title, [body], [minutes.replace('1 日', '2 日'), report])


def test_ledger_update_requires_own_workbook_and_internal_request():
    rules = ArchiveRules(specification())
    body = '请更新附件中的台账，并于明天提交给我。'
    workbook = '## 合成工作表\n| 合成租赁业务台账（2025年） |'
    assert _internal_records_workflow(rules, '更新业务台账', [body], [workbook])
    assert not _internal_records_workflow(rules, '更新业务台账', [body], [workbook.replace('合成租赁', '合成集团')])
    assert not _internal_records_workflow(rules, '更新业务台账', ['请查收。'], [workbook])


def test_project_material_request_uses_the_own_ledger_as_corroboration():
    rules = ArchiveRules(specification())
    title = '示例项目材料事项'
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
    assert not _internal_records_workflow(rules, title, [body], [])


def test_records_loan_requires_the_internal_request():
    rules = ArchiveRules(specification())
    title = '原始凭证借出申请'
    body = '原始凭证，申请借出财务档案室扫描留档。'
    assert _internal_records_workflow(rules, title, [body], [])
    assert not _internal_records_workflow(rules, title, [], [])
    assert not _internal_records_workflow(rules, '【文件传阅】' + title, [body], [])


def test_credit_handoff_requires_completed_transfer_and_acceptance_text():
    rules = ArchiveRules(specification())
    title = '授信业务交接表'
    document = ('| 授信业务交接表 |\n| 交接人意见 | 本人已整理合成项目电子档案，并移交给承接人。 |\n'
                '| 承接人意见 | 管理责任由本人自愿承接 |\n| 合成乙部分管领导意见 |')
    assert _internal_records_workflow(rules, title, [title], [document])
    assert not _internal_records_workflow(rules, title, [title], [document.replace('管理责任由本人自愿承接', '')])


def test_department_code_must_match_the_document_heading():
    rules = ArchiveRules(specification())
    title = '关于合成项目的通知（合成租赁合规〔2026〕1号）'
    body = '# 关于合成项目的通知\n合成租赁合规〔2026〕1号'
    assert _internal_records_workflow(rules, title, [], [body])
    assert not _internal_records_workflow(rules, title, [], [body.replace('1号', '2号')])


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
