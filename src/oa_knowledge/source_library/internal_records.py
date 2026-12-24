"""Verified internal record workflows, evaluated in established precedence order."""
import re
import unicodedata

from oa_knowledge.classification.document_layout import extract_document_layout
from oa_knowledge.source_library.text_helpers import _document_header_lines, _without_markdown_emphasis


def _has_meeting_assignments(opening):
    assignments = re.findall(r'由\s*([\u4e00-\u9fff]{1,12}部)\s*(提供|补充)上述内容', opening)
    providers = {department for department, action in assignments if action == '提供'}
    contributors = {department for department, action in assignments if action == '补充'}
    return any(len(contributors - {provider}) >= 2 for provider in providers)


def _audit_inventory_for_year(document, year):
    inventory_column = None
    required = {'科目名称', '资料清单', '是否提供'}
    period = re.compile(year + r'年\d{1,2}[-–—至]\d{1,2}月银行对账单(?:以及|及|和)余额调节表')
    for line in document.splitlines():
        line = line.strip()
        if not line.startswith('|'):
            inventory_column = None
            continue
        cells = [cell.strip() for cell in line.strip('|').split('|')]
        if required.issubset(cells):
            inventory_column = cells.index('资料清单')
        elif inventory_column is not None and inventory_column < len(cells) and period.search(cells[inventory_column]):
            return True
    return False


def _finance_and_compliance(rules, clean_title, narratives, documents):
    if re.fullmatch(r'.{0,60}合同.{0,30}征求意见(?:稿|的通知)?', clean_title):
        company = rules.spec['mappings']['self_organization']['issuer_name_pattern']
        return (
            any(re.match(r'\s*各位领导[:：]\s*[\u4e00-\u9fff]{1,12}部于\d{1,2}月\d{1,2}日将业务合同征求意见稿发至各位主要领导群', opening)
                and re.search(r'烦请各位领导于[^。]{2,35}前尽快反馈', opening)
                and '集中讨论后确定合同版本' in opening
                for body in narratives if (opening := body.split('<', 1)[0]))
            and any(re.search(r'(?:甲方|乙方|采购方|委托方)\s*[:：]\s*(?:' + company + r')(?=\s|[，。,；;（(]|$)',
                              _without_markdown_emphasis(document)) for document in documents))
    if re.fullmatch(r'原始权益人-.{2,70}专项计划跟踪评级反馈事项', clean_title):
        company = rules.spec['mappings']['self_organization']['issuer_name_pattern']
        return (
            any((recipient := re.search(r'现重新上传提供至([\u4e00-\u9fff]{1,12}部)同事', opening))
                and re.search(r'我部协同' + re.escape(recipient[1]) + r'(?=收集|整理|准备|汇总|[，。,:：\s]|$)', opening)
                and re.search(r'\n\s*[\u4e00-\u9fff]{1,12}部\s*[:：]', opening)
                for body in narratives if (opening := body.split('<', 1)[0]))
            and any(re.search(r'^#+\s*(?:' + company + r')\s*信用评级资料清单\s*$', document, re.M)
                    and re.search(r'^#+\s*致[:：]\s*(?:' + company + r')\s*$', document, re.M)
                    and re.search(r'^答[:：][^\n]{0,50}我司提供的', document, re.M)
                    for document in documents))
    if audit := re.fullmatch(r'(20\d{2})年(?:年)?度审计资料', clean_title):
        request = re.compile(
            audit[1] + r'年(?:年)?度审计[，,：:]?\s*(?:会计师)?事务所已(?:开始|启动)现场审计'
            r'[，,。]\s*请各部门(?:按|根据)\s*(?:资料要求|附件清单)'
            r'(?:(?:于|在)?(?:本周|本月|今日|明日|\d{1,2}月\d{1,2}日)(?:内|前)?)?\s*'
            r'(?:提供|提交)(?:所需资料|审计资料)'
        )
        return (
            any(request.search(body.split('<', 1)[0]) for body in narratives)
            and any(_audit_inventory_for_year(document, audit[1]) for document in documents))
    if re.fullmatch(r'.{2,40}售后回租项目转入款项用途说明\d{4}', clean_title):
        company = rules.spec['mappings']['self_organization']['issuer_name_pattern']
        for body in narratives:
            opening = body.split('<', 1)[0]
            transfer = re.match(r'20\d{2}年(\d{1,2})月(\d{1,2})日[，,][^，,。]{2,30}转入(\d+(?:\.\d+)?)万元', opening)
            if not (transfer and re.search(r'用于支付第\d+期租金', opening) and '用于补足风险金' in opening):
                continue
            caption = rf'{transfer[1]}月{transfer[2]}日[，,]分\d+笔转入{re.escape(transfer[3])}万元'
            if any(re.search(caption, re.sub(r'\s+', '', document))
                   and re.search(r'收款人</td>\s*<td[^>]*>户名</td>\s*<td[^>]*>\s*(?:'
                                 + company + r')\s*</td>', document) for document in documents):
                return True
        return False
    if re.fullmatch(r'集团重大事项备案表[-—]{2,}.{2,70}项目', clean_title):
        company = rules.spec['mappings']['self_organization']['issuer_name_pattern']
        filings = [lines for document in documents if len(lines := _document_header_lines(document)) >= 3
                   and lines[1].strip('#* ') == '备案表' and re.fullmatch(r'申报备案单位[:：]', lines[2].strip())]
        filing_numbers = set()
        for lines in filings:
            if len(lines) < 5 or not re.fullmatch(company, lines[3].strip()):
                return False
            number = re.fullmatch(r'编号[:：]\s*(BA[0-9A-Z]{5,20})', lines[4].strip())
            if not number:
                return False
            filing_numbers.add(number[1])
        return len(filing_numbers) >= 2
    if meeting := re.fullmatch(r'(.{2,80}会(?:议)?)(?:提供|报送|提交)(?:资料|材料)', clean_title):
        return (
            any(re.search(r'会议名称\s*[:：]\s*' + re.escape(meeting[1]) + r'(?=[\s。，,；;]|$)', opening)
                and _has_meeting_assignments(opening)
                for body in narratives if (opening := body.split('<', 1)[0]))
            and any(lines[0].strip('#* ') == '业务措施'
                    and any(re.search(r'(?:我司|本公司)将[^。；\n]{2,60}(?:战略|规划)', line)
                            and any(re.match(r'\s*(?:(?:[-*+]\s+|\d{1,3}[.)、]\s*|[（(][一二三四五六七八九十\d]+[）)]\s*))?'
                                             r'重点(?:布局|推进|实施)[^。；\n]{2,80}', _without_markdown_emphasis(action))
                                    for action in lines[position + 1:])
                            for position, line in enumerate(lines[1:3], start=1))
                    for document in documents if (lines := _document_header_lines(document))))
    if budget := re.fullmatch(r'关于(20\d{2})年预算的编制工作', clean_title):
        company = rules.spec['mappings']['self_organization']['issuer_name_pattern']
        return (
            any(budget[1] + '年全面预算编制工作' in opening
                and '请各部门认真填写各项预算数据' in opening
                and re.search(r'[\u4e00-\u9fff]{1,12}部(?:门)?(?:负责|统一|集中|牵头|进行)*汇总', opening)
                and '各部门预算需经分管领导审批后再上报' in opening
                for body in narratives if (opening := body.split('<', 1)[0]))
            and any('预算资产负债表' in document
                    and re.search(r'\|\s*编制单位[:：]\s*(?:' + company + r')\s*\|', document)
                    for document in documents))
    if checklist := re.fullmatch(r'关于公司开展([\u4e00-\u9fff]{2,20}自查)各部门工作内容清单', clean_title):
        topic = checklist[1]
        for body in narratives:
            opening = body.split('<', 1)[0].strip()
            signer = re.search(r'\n\s*([\u4e00-\u9fff]{1,16}部)\s*\n\s*20\d{2}年\d{1,2}月\d{1,2}日$', opening)
            if not signer or f'《关于成立公司{topic}工作小组的通知》' not in opening:
                continue
            if f'{signer[1]}针对公司{topic}内容按各部门细化' not in opening:
                continue
            for document in documents:
                lines = _document_header_lines(document)
                if lines and lines[0].strip('#* ') == f'各部门{topic}内容清单':
                    reviewer = rf'公司业务台账\s*由\s*{re.escape(signer[1])}\s*(?:负责\s*)?核对'
                    if any(re.search(reviewer, line) for line in lines[1:]):
                        return True
        return False
    if inspection := re.fullmatch(r'关于自查员工是否存在([^或。\n]{2,60})或([^或。\n]{2,60})的情况', clean_title):
        first, second = inspection.groups()
        if first == second:
            return False
        return (
            any(f'现自查本企业员工是否存在{first}或{second}的情况' in re.sub(r'\s+', '', opening)
                and '经核查，我司员工无相关情况' in opening
                for body in narratives if (opening := body.split('<', 1)[0]))
            and any(lines[0].strip('#* ') == '自查表'
                    and all(any(f'是否存在{topic}的情况' in re.sub(r'\s+', '', line) for line in lines[1:])
                            for topic in (first, second))
                    for document in documents if (lines := _document_header_lines(document))))
    if clean_title.endswith('讨论会') and any(
            re.match(r'\s*各位组员[:：]', opening)
            and clean_title + '，会议议程如下' in opening
            and '业务条线介绍租前阶段工作方法' in opening
            and '风险条线介绍租中阶段、租后阶段工作方法' in opening
            and '请各位组员准时参会' in opening
            for body in narratives if (opening := body.split('<', 1)[0])):
        return True
    if re.fullmatch(r'关于(?:对征求|征求对)公司风控制度修改意见的通知', clean_title):
        finance = set(rules.regional.finance_departments)
        internal = set(rules.regional.internal_departments) - finance
        return any(
            len(lines) >= 6
            and re.fullmatch(r'关于征求对公司风控制度修改意见的通知', lines[0].strip('#* '))
            and lines[1].rstrip().endswith(('：', ':'))
            and len(recipients := {name.strip() for name in re.split('[、，,]', lines[1].rstrip()[:-1])}) == 2
            and recipients & finance and recipients & internal
            and any('我司' in line and '风险管理制度' in line for line in lines[2:5])
            and any(signer in lines[-6:] and any(
                re.search(r'以部为单位.{0,90}反馈.{0,30}至' + re.escape(department) + r'(?=[，,。；;\s]|$)', line)
                for line in lines) for department, signer in rules.regional.feedback_signers)
            for document in documents if (lines := _document_header_lines(document)))

    return None


def _audit_and_procurement(rules, clean_title, narratives, documents):
    area = rules.regional.terms
    inquiry = re.fullmatch(r'(20\d{2})年审计询证往来核对与联系方式', clean_title)
    if inquiry:
        own = rules.spec['mappings']['self_organization']['issuer_name_pattern']
        return (
            any(re.search(r'因' + inquiry[1] + r'年审计需要[，,]请企划部核对函证信息与提供联系方式',
                          unicodedata.normalize('NFKC', body.split('<', 1)[0])) for body in narratives)
            and any(len(lines) >= 2 and re.fullmatch(own, lines[0].lstrip('# ').strip())
                    and re.search(r'\|\s*发函单位\s*\|\s*联系人\s*\|\s*联系方式\s*\|', lines[1])
                    for document in documents if (lines := _document_header_lines(document))))
    procurement = re.fullmatch(r'关于报送(20\d{2}年\d{1,2}月\d{1,2}日)-截止至今招投标项目的事项', clean_title)
    if area and procurement:
        return (
            any(re.match(r'\s*接集团产权通知[，,]需填报', opening)
                and procurement[1] in opening
                and re.search(r'请各部门阅处.{0,65}报送给我[，,]没有也请反馈无', opening)
                for body in narratives if (opening := body.split('<', 1)[0]))
            and any(re.search(fr'\|\s*{area.province}省国企采购项目清单\s*\|', line)
                    for document in documents for line in _document_header_lines(document)[:4]))
    handled_projects = re.fullmatch(
        r'(?:[（(]第\d+次重复发起[）)])?([\u4e00-\u9fff]{2,4})同志经办项目情况汇总如下表', clean_title)
    if handled_projects:
        return (
            any('以上是我经办项目情况汇总' in opening and '请各位领导审批' in opening
                for body in narratives if (opening := body.split('<', 1)[0]))
            and any('经企划部确认' + handled_projects[1] + '同志经办项目情况补充资料如下表' in line
                    for document in documents for line in _document_header_lines(document)[:3]))
    draft = re.fullmatch(r'《([^》]{2,65}标准化产品管理办法)》征求意见稿', clean_title)
    if draft:
        return (
            any('企划部关于《' + draft[1] + '》的修订稿' in opening
                and '现向各位征求意见' in opening
                and re.search(r'\n\s*企划部\s*\n\s*20\d{2}年\d{1,2}月\d{1,2}日\s*$', opening)
                for body in narratives if (opening := body.split('<', 1)[0].strip()))
            and any(lines[0].lstrip('# ').strip() == draft[1]
                    for document in documents if (lines := _document_header_lines(document))))
    if re.fullmatch(r'(?:关于)?审计整改(?:的)?(?:相关问题|工作安排|任务分工)', clean_title):
        department = r'[\u4e00-\u9fff]{2,12}(?:部|处|办公室)'
        return (
            any(re.match(r'\s*根据审计取证单反馈[，,]要求如下', opening)
                and re.search(r'请' + department + r'牵头[，,](?:企划部门|各部门)配合', opening)
                and re.search(r'将正式回复意见报送至' + department + r'(?=[。；，,;\s]|$)', opening)
                for body in narratives if (opening := body.split('<', 1)[0]))
            and any(re.search(r'审计取证单\d+[-—]\s*制度建设', line)
                    for document in documents for line in _document_header_lines(document)[:4]))
    system_meeting = re.fullmatch(r'(.{2,50})系统讨论会', clean_title)
    group_meeting = re.fullmatch(r'(.{2,50}工作小组)讨论会预通知', clean_title)
    if system_meeting or group_meeting:
        own_name = rules.spec['mappings']['self_organization']['issuer_name_pattern']
        if system_meeting:
            subject = re.escape(system_meeting[1])
            return (
                any(re.search(r'根据领导要求[^。]{0,80}召开' + subject + r'系统需求讨论会议', body.split('<', 1)[0])
                    for body in narratives)
                and any(len(lines) >= 2 and re.search(subject + r'(?:管理)?系统招标需求[（(]讨论稿[）)]', lines[0])
                        and re.fullmatch(own_name, lines[1].strip())
                        for document in documents if (lines := _document_header_lines(document))))
        return (
            any(f'各位{group_meeting[1]}成员' in body.split('<', 1)[0]
                and '拟召开产品标准化评分及工作方法讨论会' in body.split('<', 1)[0]
                for body in narratives)
            and any(re.search(r'\|\s*(?:' + own_name + r')光伏EPC产品客户信用评级表\s*\|', line)
                    for document in documents for line in _document_header_lines(document)[:4]))
    if standard := re.fullmatch(r'(.{2,60})项目准入标准', clean_title):
        departments = rules.regional.internal_departments
        return (
            any(f'我司重点发展的{standard[1]}业务' in opening
                and any(lead in departments and partner in departments and lead != partner
                        for lead, partner in re.findall(
                            r'(?:^|[，,。；;\s])([\w·（）()]{2,40})协同([\w·（）()]{2,40})讨论并拟定了', opening))
                for body in narratives if (opening := body.split('<', 1)[0]))
            and any(re.sub(r'[\s#*]+', '', ''.join(_document_header_lines(document)[:2])) == clean_title
                    for document in documents))
    if re.fullmatch(r'.{2,30}问题自查工作汇报', clean_title):
        return (
            any('根据单位安排，业务条线对所负责管理项目' in body.split('<', 1)[0]
                and re.search(r'妥否[，,]\s*请领导批示', body.split('<', 1)[0]) for body in narratives)
            and any(re.sub(r'[\s#*]+', '', lines[0]) == '业务条线自查报告'
                    and clean_title.removesuffix('自查工作汇报') in ''.join(lines[1:4])
                    for document in documents if (lines := _document_header_lines(document))))
    if re.fullmatch(r'20\d{2}年工资总额\d{1,2}月底新增计提数报送', clean_title):
        return any(
            any(re.search(r'根据' + re.escape(finance) + r'通知[，,]\s*人力条线拟报', opening)
                for finance in rules.regional.finance_departments)
            and clean_title.removesuffix('报送') in opening
            and re.search(r'妥否[，,]\s*请批示', opening)
            for body in narratives if (opening := body.split('<', 1)[0]))
    if re.fullmatch(r'关于\d{1,2}月\d{1,2}日市金融局现场检查准备的通知', clean_title):
        return any(
            re.match(r'\s*各部门[:：]', opening)
            and re.search(r'请各部门在检查期间安排员工在公司留待检查', opening)
            and re.search(r'经办人员及部门负责人在检查期间不要安排外勤工作', opening)
            for body in narratives if (opening := body.split('<', 1)[0]))
    for addressee, department in rules.regional.handoff_recipients:
        if re.fullmatch(r'关于向' + re.escape(addressee) + r'提供.{2,75}项目电子版资料的请示', clean_title):
            destination = r'无法上传至附件[，,]故用U盘移交至' + re.escape(department) + r'(?=[，,。；;\s]|$)'
            return any(re.search(destination, opening, re.I)
                       and all(kind in opening for kind in ('基础资料', '授信资料', '放款资料', '租后资料'))
                       for body in narratives if (opening := body.split('<', 1)[0]))

    return None


def _operating_reports(rules, clean_title, narratives, documents):
    if (roster := re.fullmatch(r'关于报送(20\d{2})-20\d{2}年业务记录、员工名册及岗位清单等归档事项', clean_title)):
        own = rules.spec['mappings']['self_organization']['issuer_name_pattern']
        headings = '\n'.join(line for document in documents for line in _document_header_lines(document)[:4])
        return (any('现需报送以下材料' in body.split('<', 1)[0] for body in narratives)
                and all(re.search(r'^\|\s*(?:' + own + r')' + roster[1] + r'年' + kind + r'\s*\|', headings, re.M)
                        for kind in ('员工名册', '中层及以上离职人员名册')))
    if (activity := re.fullmatch(r'(.{4,60}主题活动推进情况表)\s*[-—]\s*(业务[一二三四五六七八九十]+部)', clean_title)):
        return any(
            any(rules.normalize(line.strip('#* ')) == activity[1] for line in _document_header_lines(document)[:4])
            and re.search(r'^\|\s*序号\s*\|\s*部门/企业\s*\|\s*预算数\s*\|\s*实际发生数\s*\|', document, re.M)
            and re.search(r'^\|\s*1\s*\|\s*' + re.escape(activity[2])
                          + r'\s*\|\s*[0-9,.]+\s*\|\s*[0-9,.]+\s*\|', document, re.M)
            for document in documents)
    if operating_plan := re.fullmatch(r'关于企划部门制定([上下]半年)经营计划的通知', clean_title):
        period = operating_plan[1]
        for body in narratives:
            opening = body.split('<', 1)[0]
            date = re.search(r'(?:^|\n)\s*(20\d{2})年\s*\d{1,2}月\s*\d{1,2}日', opening)
            if not date or not re.search(r'企划部门负责人须[^。]{5,130}制定' + period
                                         + r'[^。]{2,60}经营计划[^。]{0,65}提交给条线负责人', opening):
                continue
            headings = {re.sub(r'[\s#*]+', '', lines[0]) for doc in documents
                        if (lines := _document_header_lines(doc))}
            plans = {heading for heading in headings if re.fullmatch(
                r'业务[一二三四五六七八九十]+部' + date[1] + '年' + period + '业务投放计划', heading)}
            if (len(plans) >= 2
                    and any('业务条线工作会议纪要' in ''.join(_document_header_lines(doc)[:1])
                            and re.search(r'内部发送[:：]\s*业务条线全体人员', doc) for doc in documents)):
                return True
        return False
    if re.fullmatch(r'金融局需企业提供经营数据[,，]请于[^。]{1,20}前报送\(营业收入由财务部填写\)', clean_title):
        return any(re.search(r'^\|\s*地方金融机构数据统计表[（(]融资租赁[）)]\s*\|', document, re.M)
                   for document in documents)
    if (survey := re.fullmatch(r'金融局调查(20\d{2}-20\d{2}年期间)(支持.{2,40}融资情况)', clean_title)):
        return any(re.search(
            r'金融局需调查' + re.escape(survey[1]) + r'公司' + re.escape(survey[2])
            + r'[，,]请安排填写该表[，,][^。]{0,20}反馈给我以便准时上报金融局',
            re.sub(r'\s+', '', body.split('<', 1)[0])) for body in narratives)
    if (report := re.fullmatch(r'关于发布《([^》]{5,90}资产检查报告整理和归档工作报告)》的通知', clean_title)):
        heading = re.sub(r'\s+', '', report[1])
        for body in narratives:
            opening = body.split('<', 1)[0][:1600]
            signer = re.search(r'(?:^|\n)\s*([\u4e00-\u9fff]{1,16}部)\s*\n\s*20\d{2}年\s*(?:1[0-2]|0?[1-9])月', opening)
            if not signer or '现将上述报告发送至各位领导同事处传阅' not in opening:
                continue
            department = signer[1]
            if not re.search(re.escape(department) + r'对.{5,90}进行了梳理总结', opening):
                continue
            if any(re.sub(r'[#\s]+', '', ''.join(lines[:2])) == heading
                   and f'我司{department}' in document
                   for document in documents if (lines := _document_header_lines(document))):
                return True
        return False
    if (project := re.fullmatch(r'([\u4e00-\u9fff]{2,20})项目专项报告', clean_title)):
        for body in narratives:
            opening = re.sub(r'\s+', '', body.split('<', 1)[0])
            reference = re.match(
                r'根据(20\d{2}年\d{1,2}月\d{1,2}日)的(' + re.escape(project[1])
                + r'[\u4e00-\u9fff]{0,20}项目风险自查专题会议)[，,]整理成'
                + re.escape(clean_title), opening)
            if not reference:
                continue
            attending, responsible = set(), set()
            for document in documents:
                lines = _document_header_lines(document)
                if not lines:
                    continue
                heading = re.sub(r'[#\s]+', '', lines[0])
                header = re.sub(r'\s+', '', ''.join(lines[:8]))
                if (heading == reference[2] and '会议时间:' + reference[1] in header.replace('：', ':')
                        and '会议地点:公司' in header.replace('：', ':')):
                    for line in lines[1:8]:
                        if participants := re.fullmatch(r'\s*(?:出席|参会部门)\s*[:：]\s*(.+)', line):
                            attending.update(name.strip() for name in re.split('[、，,；;]', participants[1])
                                             if re.fullmatch(r'[\u4e00-\u9fff]{1,16}部', name.strip()))
                if (heading in {project[1] + suffix for suffix in ('项目汇报', '项目报告', '项目专项报告')}
                        and reference[2] in document and '我司' in header):
                    responsible.update(re.findall(r'由([\u4e00-\u9fff]{1,16}部)(?:负责|落实|牵头)', document))
            if attending & responsible:
                return True
        return False
    if loan := re.fullmatch(r'([\u4e00-\u9fff]{0,20}(?:凭证|档案|账簿))借出申请', clean_title):
        return any(re.search(re.escape(loan[1]) + r'[^。\n]{0,40}申请借出财务档案室[^。\n]{0,30}(?:扫描|留档)', body.split('<', 1)[0])
                   for body in narratives)
    if clean_title.endswith('交接表'):
        field_separator = r'[ \t]*(?:[|:：][ \t]*|\r?\n[ \t]*)'
        return bool(narratives) and any(
            any(rules.normalize(cell.strip(' #')) == clean_title
                for line in _document_header_lines(document)[:3] for cell in line.split('|'))
            and ((re.search(r'(?:^|\|)[ \t]*交接人意见' + field_separator
                          + r'(?:本人)?(?:已移交|已整理[^|\n]{1,160}移交给承接人)', document, re.M)
            and re.search(r'(?:^|\|)[ \t]*承接人意见' + field_separator
                          + r'(?:管理责任由本人自愿承接|(?:本人)?已接收)', document, re.M)
            and re.search(r'(?:^|\|)[^|\n]*分管领导意见[ \t]*(?:[|:：]|\r?$)', document, re.M))
            or (all(field in document for field in ('交接人意见', '承接人意见', '企划部分管领导意见'))
                and re.search(r'本人已整理[^|\n]{1,120}档案[^|\n]{0,40}移交给承接人', document)
                and '管理责任由本人自愿承接' in document))
            for document in documents)

    return None


def _company_records(rules, clean_title, narratives, documents):
    area = rules.regional.terms
    own = rules.spec['mappings']['self_organization']['issuer_name_pattern']
    if any('审计' in text and re.search(r'材料|资料', text) for text in (clean_title, *narratives)):
        if (
            any(re.search(r'^##\s*员工信息维护\s*$', document, re.M)
                and re.search(r'^\|\s*员工编码\s*\|\s*姓名\s*\|\s*所属公司\s*\|\s*所属部门\s*\|', document, re.M)
                and re.search(r'^\|\s*\d+\s*\|[^|\n]+\|\s*(?:' + own + r')\s*\|', document, re.M)
                for document in documents)
            and any(re.search(r'^##\s*股东会目录\s*$', document, re.M)
                    and re.search(r'关于审议.{0,15}公司章程的议案', document)
                    for document in documents)):
            return True
    if supplement := re.fullmatch(r'关于(?:(20\d{2})年度?)?审计需补充材料(?:的)?事项', clean_title):
        ledger_year = supplement[1] or r'\d{4}'
        return (
            any(re.search(r'根据审计要求[，,]请' + re.escape(finance) + r'(?:\s*|于[^。\n]{1,30}前)提供附件材料', body.split('<', 1)[0])
                for body in narratives for finance in rules.regional.finance_departments)
            and any(re.search(r'\|\s*核算账簿\s*\|\s*[0-9-]{2,20}(?:' + own
                              + r')-' + ledger_year + r'会计准则账簿\s*\|', document)
                    and re.search(r'\|\s*核算账簿名称\s*\|\s*凭证号\s*\|\s*分录号\s*\|', document)
                    for document in documents))
    payroll = re.fullmatch(r'区属国企本部及子企业(20\d{2})年度工资总额清算情况表-(?:' + own + r')', clean_title)
    if payroll:
        return any(
            re.search(r'\|\s*区属国企本部及(?:二级|子)企业' + payroll[1] + r'年度工资总额清算情况表\s*\|', document)
            and re.search(r'^\|\s*\d+\s*\|\s*(?:' + own + r')\s*\|\s*(?:任期激励|业务风险金)\s*\|', document, re.M)
            for document in documents)
    if risk_report := re.fullmatch(r'(岗位[\u4e00-\u9fff]{2,20}风险排查防控)工作的情况汇报', clean_title):
        for body in narratives:
            opening = body.split('<', 1)[0]
            department = re.search(r'(业务[一二三四五六七八九十]部)展开部门风险点自查', opening)
            if (department and '部门内部互查' in opening
                    and any(re.search(r'\|\s*(?:' + own + r')' + department[1]
                                      + re.escape(risk_report[1]) + r'责任清单\s*\|', line)
                            for document in documents for line in _document_header_lines(document)[:8])):
                return True
        return False
    if project := re.fullmatch(r'([\u4e00-\u9fff]{2,12})项目跟踪反馈', clean_title):
        contract_brand = r'(?:' + own + r')'
        if area and re.fullmatch(own, f'{area.city}{area.group_brand}融资租赁有限公司'):
            contract_brand = r'(?:' + own + fr'|{area.group_brand})'
        return any(
            lines[0].lstrip('# ').strip() == project[1] + '项目跟踪报告'
            and re.search(r'与我司[^。]{0,60}签署编号为【' + contract_brand + r'】融资租赁【回】租字第',
                          re.sub(r'\s+', '', document))
            and '我司后续继续加强项目租后管理' in re.sub(r'\s+', '', document)
            for document in documents if (lines := _document_header_lines(document)))
    if re.fullmatch(r'(?:深交所|上交所|北交所)需补充资料', clean_title):
        return (
            any(re.search(r'需补充下列资料[^。]{0,50}请于[^。]{1,30}前提交', body.split('<', 1)[0])
                and '由财务部填写' in body.split('<', 1)[0] for body in narratives)
            and any(re.search(r'回复[:：]\s*20\d{2}年[，,]\s*(?:' + own + r')主要围绕',
                              _without_markdown_emphasis(document))
                    and '融资租赁业务' in document for document in documents))
    if re.fullmatch(r'关于.{2,65}审计.{0,30}整改工作的回复', clean_title):
        for body in narratives:
            caption = re.match(r'([\u4e00-\u9fff]{2,12}部关于对《[^》]{2,40}》[^。\n]{2,60}的整改回复)在附件中发送',
                               body.split('<', 1)[0].strip())
            if caption and any(
                    rules.normalize(lines[0].lstrip('# ')).startswith(rules.normalize(caption[1]))
                    and '我司' in document
                    and re.search(r'《(?:' + own + r')[^》]{2,50}管理(?:办法|制度)（试行）》',
                                  re.sub(r'\s+', '', document))
                    for document in documents if (lines := _document_header_lines(document))):
                return True
        return False
    ledger_requests = (
        ('台账', r'更新附件中的台账.{0,50}(?:提交|反馈)给我'),
        ('存量项目', r'根据审计要求[^。]{0,45}提交附件中存量项目电子版(?:材料|资料)给集团[^。]{0,65}哪个部门负责'),
    )
    if any(topic in clean_title and re.search(request, body.split('<', 1)[0], re.S)
           for topic, request in ledger_requests for body in narratives):
        if any(re.search(r'(?:^|[|#])\s*(?:' + own + r')业务台账(?=\s*(?:[（(|]|$))', line)
               for document in documents for line in _document_header_lines(document)[:4]):
            return True
    if '培训需求' in clean_title:
        recipients = [re.escape(name) for name in rules.regional.training_recipient_departments]
        recipients.append(r'本公司[\u4e00-\u9fff]{1,12}部(?=[。；，、\s]|$)')
        delivery_request = r'以部门为单位\s*将培训需求表[^。\n]{0,60}交至(?:' + '|'.join(recipients) + ')'
        internal_request = any(
            re.search(r'(?:^|\n)\s*各部门\s*[:：]', opening)
            and re.search(r'(?:我司|本公司)员工', opening)
            and re.search(delivery_request, opening)
            for body in narratives if (opening := body.split('<', 1)[0][:1600]))
        if internal_request and any(
            re.search(r'(?:部门|20\d{2}年度)培训需求(?:表)?(?=\s*(?:[|]|$))', line)
            for document in documents for line in _document_header_lines(document)[:4]):
            return True
    if re.fullmatch(r'关于开展20\d{2}年度法律专题培训之《[^》]{2,80}》的通知', clean_title):
        return any(
            re.search(r'(?:^|\n)\s*各位领导[、，,]同事\s*[:：]', opening)
            and re.search(r'公司特邀[^。\n]{2,100}开展专题法律讲座', opening)
            and re.search(r'参会人员\s*[:：]\s*公司领导[、，,]各企划部门', opening)
            and (closing := re.search(r'特此通知。\s*\n([^\n]+\n\s*[^\n]+)$', opening))
            and any(department in rules.regional.internal_departments
                    for department, _ in extract_document_layout(closing[1]).dated_signatures)
            for body in narratives if (opening := body.split('<', 1)[0].strip()))
    if re.fullmatch(r'关于向.{1,25}报送我司.{1,80}的报告', clean_title):
        return any(
            re.search(r'我司拟.{0,70}(?:提交|上报|报送)', opening)
            and re.search(r'盼领导审批|请领导审批', opening)
            for body in narratives if (opening := body.split('<', 1)[0][:1600]))
    if re.fullmatch(r'.{2,50}售后回租项目操作风险金抵扣租金情况说明', clean_title):
        return (
            any(re.search(r'动用风险金[^。]{0,50}归还已逾期租金', body)
                and re.search(r'承租人[^。]{0,100}转入[^。]{0,90}未补足风险金', body)
                for body in narratives)
            and any('企业账户电子回单' in document
                    and re.search(r'收款方</td><td>户名[:：]</td><td>\s*(?:'
                                  + own + r')\s*</td>', document)
                    for document in documents))
    if re.search(r'售后回租项目转入资金(?:使用|用途)说明', clean_title):
        if (any(re.search(r'联合承租人[^。]{5,150}租金支付日', body.split('<', 1)[0])
                and re.search(r'转入[^。]{0,60}扣除违约金[^。]{0,100}用于支付第\d+期租金', body.split('<', 1)[0])
                for body in narratives)
                and any(re.search(r'^#{0,3}\s*客户回单\s+大额支付系统业务\s*$', document, re.M)
                        and re.search(r'^收款人名称\s*[:：]\s*(?:' + own + r')\s*$', document, re.M)
                        for document in documents)):
            return True
        return (
            any(re.search(r'转入.{0,60}扣除罚息.{0,100}补足风险金', body.split('<', 1)[0], re.S)
                for body in narratives)
            and any(re.search(r'贵司(?:' + own + r')[0-9*\\]{4,40}账号于[^\n]{0,60}存入人民币', document)
                    for document in documents))
    suffixes = rules.regional.department_code_suffixes
    if not suffixes:
        return False
    suffix_pattern = '|'.join(map(re.escape, suffixes))
    code = re.search(r'\(((?:' + own + r')(?:' + suffix_pattern + r')〔(?:19|20)\d{2}〕\d+号)\)$', clean_title)
    if not code:
        return False
    caption = clean_title[:code.start()].strip()
    return any(
        len(lines) >= 2 and rules.normalize(lines[0].lstrip('# ')) == caption
        and rules.normalize(lines[1]) == code[1]
        for document in documents if (lines := _document_header_lines(document)))


def internal_records_workflow(rules, title, narratives, documents):
    if re.search(r'传阅|转发|原发|模板|样表', title):
        return False
    clean_title = rules.normalize(title)
    for check in (_finance_and_compliance, _audit_and_procurement, _operating_reports, _company_records):
        decision = check(rules, clean_title, narratives, documents)
        if decision is not None:
            return decision
    return False
