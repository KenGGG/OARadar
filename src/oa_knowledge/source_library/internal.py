"""Internal workflow, minutes, and linked-document classification helpers."""
from __future__ import annotations

from oa_knowledge.source_library.internal_records import internal_records_workflow as _internal_records_workflow  # noqa: F401 (compatibility export)

import json
import re
import sys
import unicodedata
from datetime import datetime

from sqlalchemy import select

from oa_knowledge.archive.integrity import sha256_file
from oa_knowledge.db.models import ArchivedFile, OAItem, TitleReviewEvidence
from oa_knowledge.runtime_paths import resolve_cache_path
from oa_knowledge.title_screening import title_hash
from oa_knowledge.source_library.corporate import _corporate_evidence, _unknown_body_owner
from oa_knowledge.source_library.external import _external_evidence
from oa_knowledge.source_library.issuer_patterns import OWN_FORM_CAPTION
from oa_knowledge.source_library.text_helpers import (
    _document_header_lines,
    _without_markdown_emphasis,
)


def _resolve_cache_path(settings, relpath):
    pkg = sys.modules.get("oa_knowledge.source_library")
    fn = getattr(pkg, "resolve_cache_path", resolve_cache_path) if pkg is not None else resolve_cache_path
    return fn(settings, relpath)


def _call_verified_linked_text(session, settings, file, **kwargs):
    pkg = sys.modules.get("oa_knowledge.source_library")
    fn = getattr(pkg, "_verified_linked_text", _verified_linked_text) if pkg is not None else _verified_linked_text
    return fn(session, settings, file, **kwargs)


def _self_form_body(rules, title, bodies):
    if re.search(r'文件传阅|转发|传阅|由[^()（）]+原发|关于(?:印发|发布|实施)', title):
        return False
    form = OWN_FORM_CAPTION
    for body in bodies:
        lines = [re.sub(r'\s+', '', re.sub(r'^[#*\s]+', '', _without_markdown_emphasis(line)))
                 for line in _document_header_lines(body)]
        for n, line in enumerate(lines):
            if re.search(r'引用|参考|模板', ''.join(lines[:n])):
                continue
            caption = re.search(form + '$', line)
            if caption and caption.start():
                issuer = line[:caption.start()]
            elif n + 1 < len(lines) and re.fullmatch(form, lines[n+1]):
                issuer = line
            else:
                continue
            candidates = [issuer]
            for suffix in re.finditer(r'(?=(?:党委|党支部|工会委员会|工会|办公室)+$)', issuer):
                if suffix.start():
                    candidates.append(issuer[:suffix.start()])
            matches = rules.issuer_matches(candidates)
            if len(matches) == 1 and matches[0][0] == 'SELF':
                return True
    return False



def _project_application_body(title, bodies):
    if re.search(r'文件传阅|转发|传阅|由[^()（）]+原发', title) or not re.search(r'(?:直接租赁|直租|售后回租)项目$', title.strip()):
        return False
    return any(not re.match(r'\s*(?:引用|参考|附件|模板|转发)', body) and all(re.search(pattern, body[:3000]) for pattern in (
        r'项目名称\s*[:：]', r'(?:主办|经办)项目经理\s*[:：]', r'承租人\s*[:：]', r'授信(?:金额|额度)\s*[:：]')) for body in bodies)



def _department_brief(rules, title, documents):
    match = re.fullmatch(r'工作简报\s*[-—–_：:]\s*([\u4e00-\u9fff0-9]{1,24}(?:部|中心))'
                         r'(?:[-_\s]*(\d{8}|\d{6}|\d{4}))?(?:[-_\s]*[vV]\d{1,3})?', title)
    if not match:
        return False
    if match[2]:
        date = match[2]
        try:
            datetime.strptime('2000' + date if len(date) == 4 else date,
                              '%y%m%d' if len(date) == 6 else '%Y%m%d')
        except ValueError:
            return False
    canonical = match[1] + '工作简报'
    if not any(pattern.search(canonical) for pattern in rules.workflow):
        return False
    return any(lines and re.sub(r'[\s#*]', '', _without_markdown_emphasis(lines[0])) == canonical
               for text in documents if (lines := _document_header_lines(text)))



def _self_reporting_form(rules, title, documents):
    if re.search(r'文件传阅|转发|传阅|原发|模板|样表|填写说明', title):
        return False
    if not re.search(r'工作简报|情况清单|清算情况表|汇总表|情况报告', title):
        return False
    def is_self(name):
        matches = rules.issuer_matches([name.strip()])
        return len(matches) == 1 and matches[0][0] == 'SELF'

    own = rules.spec['mappings']['self_organization']['issuer_name_pattern']
    suffix = re.search(r'[-—–_：:]\s*(?P<unit>' + own + r')\s*$', title)
    if not suffix or not is_self(suffix['unit']):
        return False
    for document in documents:
        text = _without_markdown_emphasis(document)
        if re.search(r'参考|模板|样表|填写说明', '\n'.join(_document_header_lines(text)[:3])):
            continue
        explicit = r'(?:^|\|)\s*(?:填报单位|填报企业|单位名称|企业名称)(?:[（(][^()（）\n]{1,12}[）)])?\s*[:：]\s*([^|\n]+?)(?=\s*(?:\||$))'
        declared = set()
        in_unit_table = False
        for line in text.splitlines():
            declared.update(unit.strip() for unit in re.findall(explicit, line) if unit.strip())
            if not line.lstrip().startswith('|'):
                in_unit_table = False
                continue
            unit = line.strip().strip('|').split('|', 1)[0].strip()
            if unit == '单位':
                in_unit_table = True
            elif (in_unit_table and unit and unit not in {'NaN', 'nan', '合计', '总计'}
                  and not re.fullmatch(r'[:\- ]+', unit) and not re.match(r'(?:备注|注)\s*[:：]', unit)):
                declared.add(unit)
        if declared and all(is_self(unit) for unit in declared):
            return True
    return False



def _monthly_disclosure_forms(rules, title, verified_names, documents):
    month = re.fullmatch(r'(1[0-2]|[1-9])月重大信息披露工作', rules.normalize(title))
    if not month:
        return False
    own = '(?:' + rules.spec['mappings']['self_organization']['issuer_name_pattern'] + ')'
    paired = {}
    for name in verified_names:
        match = re.fullmatch(
            r'(20\d{2})年0?' + month[1] + r'月(重大信息披露表|债务合同限制性?重大事项?填报表?)[-—–_]\s*'
            + own + r'\.(?:pdf|xlsx?)', name, re.I)
        if match:
            paired.setdefault(match[1], set()).add(match[2] == '重大信息披露表')
    return any(kinds == {True, False} for kinds in paired.values()) and any(
        '外部机构对我司重大事项限制条款明细' in re.sub(r'\s+', '', ''.join(_document_header_lines(document)))
        for document in documents)



def _self_service_reporting(rules, title, documents):
    """A filled provider column identifies the owner, not its customers."""
    if re.search(r'文件传阅|转发|传阅|原发|模板|样表|填写说明', title):
        return False
    if not re.search(r'(?:走访|拜访).{0,30}(?:服务|企业)|服务(?:区内)?企业.{0,10}(?:汇总|清单|情况)|月度情况表|服务情况', title):
        return False
    own = '(?:' + rules.spec['mappings']['self_organization']['issuer_name_pattern'] + ')'
    department = re.match(r'^(?:更新)?(?:报送)?(业务[一二三四五六七八九十0-9]+部)', title)
    title_owned = (re.match(own+r'(?:走访|拜访)', title)
        or re.search(r'[（(]\s*'+own+r'(?:\s*[，,、]\s*业务[一二三四五六七八九十0-9]+部)?\s*[）)]', title)
        or department and any(pattern.search(department[1]+'工作简报') for pattern in rules.workflow))
    if not title_owned:
        return False
    for document in documents:
        if re.search(r'参考|模板|样表|填写说明', '\n'.join(_document_header_lines(document)[:3])):
            continue
        lines = _without_markdown_emphasis(document).splitlines()
        providers = []
        for n, line in enumerate(lines):
            if not line.lstrip().startswith('|'):
                continue
            cells = [cell.strip() for cell in line.strip().strip('|').split('|')]
            columns = [i for i, cell in enumerate(cells) if re.fullmatch(r'(?:服务主体|主办单位)(?:[（(][^()（）]{1,20}[）)])?[:：]?', cell)]
            for column in columns:
                for following in lines[n+1:]:
                    if not following.lstrip().startswith('|'):
                        break
                    values = [cell.strip() for cell in following.strip().strip('|').split('|')]
                    if len(values) <= column:
                        return False
                    value = values[column]
                    if not value or value in {'NaN','nan','NaT','合计','总计'} or re.fullmatch(r'[:\- ]+',value):
                        continue
                    providers.append(value)
        if providers and all(re.fullmatch(own, value) for value in providers):
            return True
    return False



def _internal_contract_consultation(rules, title, narratives, documents):
    """A signed internal consultation plus a verified self-party contract."""
    if re.search(r'文件传阅|转发|传阅|由[^()（）]+原发', title):
        return False
    if not re.search(r'合同.{0,15}(?:征求|征集)|合同意见征集', title):
        return False
    signed_request = False
    for narrative in narratives:
        opening = narrative.split('<', 1)[0][:1800]
        if re.match(r'\s*(?:参考|引用|模板)', opening):
            continue
        if (re.search(r'各位领导\s*[:：]', opening) and re.search(r'意见征集|征求意见', opening)
                and re.search(r'请.{0,60}(?:回复|反馈|修改意见)', opening)
                and re.search(r'(?:^|\n)\s*组织人事部\s*\n\s*(?:19|20)\d{2}年\d{1,2}月\d{1,2}日', opening)):
            signed_request = True
    if not signed_request:
        return False
    own = '(?:' + rules.spec['mappings']['self_organization']['issuer_name_pattern'] + ')'
    party = r'(?:甲方|乙方|采购方|委托方)\s*[:：]\s*' + own
    described_party = own + r'[^。；;]{0,200}(?:以下简称|简称)[“"（(\s]*甲方'
    return any(re.search(party + '|' + described_party, _without_markdown_emphasis(text)[:2500]) for text in documents)



def _internal_minutes(rules, title, narratives, documents):
    """Match an authored meeting record to its verified internal attachment."""
    if re.search(r'文件传阅|转发|传阅|参考|模板', title):
        return False
    def compact(text):
        return re.sub(r'[\s#*()（）〔〕【】\[\]{}]', '', _without_markdown_emphasis(text.split('<p',1)[0])).replace('：', ':')
    key = compact(rules.normalize(title))
    if not re.fullmatch(r'业务(?:条线)?工作会议纪要(?:19|20)\d{2}\d{1,4}号', key):
        return False
    def matching_header(text):
        return compact(text[:400]).startswith(key)
    matching_documents = [text for text in documents if matching_header(text)]
    if not matching_documents or _unknown_body_owner(rules, matching_documents):
        return False
    if (any(category != 'SELF' for category, _ in _corporate_evidence(rules, '', matching_documents))
            or _external_evidence(rules, '', [], matching_documents)):
        return False
    for narrative in narratives:
        if not matching_header(narrative):
            continue
        opening = compact(narrative[:1200])
        attendance = re.search(r'出席:((?:业务[一二三四五六七八九十0-9]+部[、,，]?)+)全体成员', opening)
        if not attendance:
            continue
        departments = re.findall(r'业务[一二三四五六七八九十0-9]+部', attendance[1])
        if not all(any(pattern.search(department+'工作简报') for pattern in rules.workflow) for department in departments):
            continue
        if not all(re.search(pattern, opening) for pattern in (
                r'会议时间:(?:19|20)\d{2}年\d{1,2}月\d{1,2}日',
                r'会议地点:公司(?:大)?会议室', r'主持:[\u4e00-\u9fff]{2,12}', r'记录:[\u4e00-\u9fff]{2,12}')):
            continue
        for record in [narrative, *matching_documents]:
            closing = compact(record)[-1800:]
            if (re.search(r'抄送:公司总经理', closing)
                    and re.search(r'内部发送:业务(?:条线|[一二三四五六七八九十0-9]+部)全体人员', closing)
                    and re.search(r'(?:19|20)\d{2}年\d{1,2}月\d{1,2}日印发', closing)):
                return True
    return False






def _internal_body_context(title, bodies, self_codes=()):
    """Recognize a company's own request or staff instruction, not a relay."""
    if re.search(r'文件传阅|转发|传阅|由[^()（）]+原发|关于(?:印发|发布|实施)', title):
        return False
    audience = re.compile(r'(?:^|\n)\s*(?:各部门(?:经办)?|全体员工|各位领导(?:[、，]?同事)?|各位同事|各位组员|[\u4e00-\u9fff]{2,12}(?:部|中心|室|组))\s*[:：，,]')
    for body in bodies:
        # Exclude quoted copies and embedded HTML duplicates from the opening.
        opening = body.split('<p', 1)[0][:1200]
        if re.match(r'\s*(?:引用|参考|附件|模板|转发)', opening):
            continue
        if re.search(r'(?:^|\n)\s*(?:各企业|各单位|各子公司|各下属企业)\s*[:：，,]', opening):
            continue
        own_voice = re.search(r'我司|本公司|公司(?:各|目前|拟|将|大会议室|人力|章程|治理|发展|近期|于)|本部门|员工须', opening)
        request = re.search(r'申请|请示|报送|提供|提交|支付|复核|召开|参会|考核|休假|更换|拟于|将于|拟修订|修改|公示|反馈', opening)
        internal_delivery = re.search(r'(?:通过|经)OA.{0,40}(?:反馈|报送|发至|发送|提交)|(?:报送|反馈|发送|提交).{0,25}(?:组织人事部|综合部|人力资源部)', opening)
        if (re.search(r'公司内部征求意见', title) and audience.search(opening[:400])
                and re.search(r'提出.{0,15}(?:建议|意见).{0,20}反馈|统一.{0,10}反馈', opening)
                and re.search(r'(?:^|\n)\s*[\u4e00-\u9fff]{2,12}部\s*\n\s*20\d{2}年\d{1,2}月\d{1,2}日', opening)):
            return True
        if (re.search(r'协同|提供.{0,10}(?:材料|资料)', title)
                and re.search(r'(?:现请|请)[\u4e00-\u9fff]{2,12}(?:部|中心|室)(?:协助|配合)(?:提供|报送|提交|复核)', opening)
                and re.search(r'按(?:公司)?流程申请用印.{0,12}(?:再|后)(?:外发|报送)', opening)):
            return True
        if (re.match(r'业务[一二三四五六七八九十\d]+部.*佐证材料', title)
                and audience.search(opening[:400]) and '报送' in opening
                and any(re.search(r'(?:' + code + r')\s*[〔【\[(]\s*(?:19|20)\d{2}\s*[〕】\])]\s*\d+\s*号', opening) for code in self_codes)):
            return True
        if audience.search(opening[:400]) and internal_delivery and request:
            return True
        if own_voice and request and (audience.search(opening[:400]) or re.search(r'申请|请示|汇报|说明|工资|经营数据|材料|资料|事项|协同|情况|台账|项目|申诉|确认', title)):
            return True
    return False



def _review_primary_file_ids(files, payload):
    if payload.get('source') != 'oa_body_preview' or payload.get('attachment_label_scope') != 'visible_form_fields':
        return set()
    from oa_knowledge.collector.detail import CollaborationDetailAdapter
    def name(value):
        return CollaborationDetailAdapter._cap4_filename(value)[0] if isinstance(value, str) else ''
    roles = {}
    labels = payload.get('attachment_labels', [])
    if not isinstance(labels, list):
        return set()
    for label in labels:
        if not isinstance(label, dict) or label.get('role') not in {'official_body', 'official_attachment'}:
            continue
        key, filename = label.get('attachment_key'), name(label.get('filename'))
        if not filename or (key is not None and not isinstance(key, str)):
            continue
        matches = [f for f in files if name(f.original_name) == filename and (not key or f.attachment_key == key)]
        if len(matches) == 1 and matches[0].download_status == 'verified':
            roles.setdefault(matches[0].id, set()).add(label['role'])
    return {identity for identity, values in roles.items() if values == {'official_body'}}



def _title_primary_file_ids(files, title):
    """Match one document exactly to the displayed OA title; never use themes."""
    if re.search(r'合办|[；;]', title):
        return set()
    from oa_knowledge.collector.detail import CollaborationDetailAdapter
    from oa_knowledge.source_roles import MARKDOWN_SOURCE_ROLES
    def identity(value):
        value = unicodedata.normalize('NFKC', value or '').strip()
        value = CollaborationDetailAdapter._cap4_filename(value)[0]
        value = re.sub(r'^(?:(?:【(?:公告|通知|文件传阅|传阅)】|\[(?:公告|通知|文件传阅|传阅)\])\s*)+', '', value)
        value = re.sub(r'^\((?:以此为准|盖章后|盖章)\)\s*', '', value)
        value = re.sub(r'^[\[【]\s*\d{1,2}\s*月\s*\d{1,2}\s*日\s*[\]】]\s*', '', value)
        value = re.sub(r'^[\u4e00-\u9fff]{2,18}[\[〔]20\d{2}[\]〕]\s*\d+\s*号\s*[-—]{2,}\s*', '', value)
        value = re.sub(r'(?:\(由[^()\n]{1,60}原发\)\s*)+$', '', value).strip()
        value = re.sub(r'\([^()\n]{0,60}\d{4}-\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?\)\s*$', '', value)
        value = re.sub(r'\.(?:pdf|ofd|docx?|xlsx?|pptx?|txt|md)$', '', value, flags=re.I)
        value = re.sub(r'\(盖章版\)$', '', value)
        return re.sub(r'\s+', '', value).casefold()
    target = identity(title)
    submission = re.fullmatch(r'关于向[^报]{2,30}报送我司(.{5,85}完成情况的报告)', target)
    if submission:
        target = submission[1]
    def notice_identity(value):
        return re.sub(r'^(.*国资局关于报送区属国企.{2,35}资产盘活)(?:工作方案|计划)的通知$',
                      r'\1计划的通知', value)
    target = notice_identity(target)
    matches = [f for f in files if f.download_status == 'verified' and f.file_role in MARKDOWN_SOURCE_ROLES
               and target and (re.sub(r'报告v\d+$', '报告', identity(f.original_name))
                               if submission else notice_identity(identity(f.original_name))) == target]
    return {matches[0].id} if len(matches) == 1 else set()



def _linked_rent_notice_evidence(session, settings, rules, title, report, text):
    """Confirm an internal tracking report against both locally archived rent notices."""
    from decimal import Decimal, ROUND_HALF_UP
    from oa_knowledge.runtime_paths import resolve_original_path
    from oa_knowledge.source_markdown.service import _active_artifact

    project = re.fullmatch(r'([\u4e00-\u9fff]{2})项目跟踪反馈', title.strip())
    if not project or report.file_role != 'direct_attachment':
        return ()
    lines = _document_header_lines(_without_markdown_emphasis(text))
    if (len(lines) < 3 or lines[0].strip('# ') != project[1] + '项目反馈'
            or '我司给两个企业寄出租赁费用支付通知书原件' not in ''.join(lines[2:5])):
        return ()
    city = re.escape(project[1])
    report_terms = re.fullmatch(
        rf'(20\d{{2}})年(\d{{1,2}})月(\d{{1,2}})日为({city}[\u4e00-\u9fff]{{2,8}})集团项目第(\d+)期租金支付日和'
        rf'({city}[\u4e00-\u9fff]{{2,8}})集团项目第(\d+)期租金支付日[，,]到期租金分别为'
        r'(\d{1,8}\.\d{2})万元和(\d{1,8}\.\d{2})万元。', lines[1].strip())
    if not report_terms:
        return ()
    year, month, day, first, first_period, second, second_period, first_amount, second_amount = report_terms.groups()
    if first == second:
        return ()
    payment_day = f'{year}年{int(month)}月{int(day)}日'
    company = rules.spec['mappings']['self_organization']['issuer_name_pattern']

    def valid_original(file):
        if not file.local_relpath or not file.sha256 or not 0 < (file.size_bytes or 0) <= 8 * 1024**2:
            return False
        try:
            path = resolve_original_path(settings, file.local_relpath)
            return path.is_file() and path.stat().st_size == file.size_bytes and sha256_file(path) == file.sha256
        except (OSError, ValueError):
            return False

    if not valid_original(report):
        return ()
    confirmed = []
    for alias, period, amount in ((first, first_period, first_amount), (second, second_period, second_amount)):
        names = [f'{alias}{suffix}{year}年{int(month)}月租金支付通知书.docx' for suffix in ('', '集团')]
        notices = list(session.scalars(select(ArchivedFile).where(
            ArchivedFile.original_name.in_(names), ArchivedFile.download_status == 'verified',
            ArchivedFile.oa_item_id != report.oa_item_id, ArchivedFile.file_role == 'direct_attachment',
        ).limit(9)))
        if len(notices) >= 9:
            return ()
        matches = {}
        for notice in notices:
            artifact = _active_artifact(session, notice)
            if artifact is None or artifact.source_sha256 != notice.sha256 or not valid_original(notice):
                continue
            try:
                path = _resolve_cache_path(settings, artifact.output_relpath)
                if not path.is_file() or path.stat().st_size > 256 * 1024 or sha256_file(path) != artifact.product_sha256:
                    continue
                document = _without_markdown_emphasis(path.read_text(encoding='utf8'))
            except (OSError, ValueError):
                continue
            recipient = re.search(r'^致[:：]\s*【([^】\n]+)】', document, re.M)
            recipient_alias = re.escape(alias[2:]).replace('城建', r'城(?:市)?建')
            if (not recipient or not re.search(city + r'市?' + recipient_alias, recipient[1])
                    or not re.search(r'^户名[:：]\s*【(?:' + company + r')】\s*$', document, re.M)
                    or not re.search(r'^(?:' + company + r')\s*[（(]盖章[）)]\s*$', document, re.M)):
                continue
            payment = re.search(rf'^\|\s*【第{period}期】\s*\|\s*【(\d{{1,12}}(?:,\d{{3}}){{0,4}}\.\d{{2}})元】[^|\n]*\|\s*'
                                + rf'【{payment_day}】\s*\|', document, re.M)
            if payment and (Decimal(payment[1].replace(',', '')) / 10000).quantize(
                    Decimal('0.01'), rounding=ROUND_HALF_UP) == Decimal(amount):
                matches[(notice.sha256, artifact.product_sha256)] = notice.oa_item_id
        if len(matches) != 1:
            return ()
        fingerprints, item_id = next(iter(matches.items()))
        confirmed.append((item_id, *fingerprints))
    return tuple(confirmed) if confirmed[0][0] == confirmed[1][0] else ()



def _linked_service_workbook_evidence(session, settings, rules, title, source, text):
    """Corroborate a department worksheet with independent, company-owned reports."""
    from oa_knowledge.runtime_paths import resolve_original_path
    from oa_knowledge.source_markdown.service import _active_artifact

    if (not re.fullmatch(r'业务[一二三四五六七八九十]部服务区内企业汇总', title)
            or source.file_role != 'direct_attachment' or source.original_name != title + '.xlsx'):
        return ()

    def table(document):
        lines = document.splitlines()
        if not lines or lines[0] != '## 企业名单':
            return (), []
        rows = [tuple(cell.strip() for cell in line.strip().strip('|').split('|'))
                for line in lines if line.strip().startswith('|')]
        for index, cells in enumerate(rows[:5]):
            if (len(cells) == 14 and cells[:3] == ('企业名称', '提供服务的时间', '服务内容')
                    and cells[8:11] == ('投资机构', '法人', '实控人背景')):
                return cells, [row for row in rows[index+1:] if len(row) == 14 and re.match(r'20\d{2}-\d{2}-\d{2}', row[1])]
        return (), []

    def valid_original(file):
        try:
            path = resolve_original_path(settings, file.local_relpath)
            return 0 < (file.size_bytes or 0) <= 8 * 1024**2 and path.stat().st_size == file.size_bytes and sha256_file(path) == file.sha256
        except (OSError, TypeError, ValueError):
            return False

    header, rows = table(text)
    if len(rows) != 1 or not valid_original(source):
        return ()
    company = rules.spec['mappings']['self_organization']['issuer_name_pattern']
    target = rows[0]
    matching_fields = target[:10] + target[11:]
    if sum(value not in {'', 'NaN', '-'} for value in matching_fields) < 10:
        return ()
    candidates = list(session.scalars(select(ArchivedFile).where(
        ArchivedFile.original_name.startswith('服务区内企业汇总-', autoescape=True),
        ArchivedFile.download_status == 'verified', ArchivedFile.file_role == 'direct_attachment',
        ArchivedFile.oa_item_id != source.oa_item_id,
    ).limit(13)))
    if len(candidates) >= 13:
        return ()
    matched = {}
    for file in candidates:
        if not re.fullmatch(r'服务区内企业汇总-(?:' + company + r')(?:20\d{2}年\d{1,2}月)?\.xlsx', file.original_name):
            continue
        artifact = _active_artifact(session, file)
        if not artifact or artifact.source_sha256 != file.sha256 or not valid_original(file):
            continue
        try:
            path = _resolve_cache_path(settings, artifact.output_relpath)
            if path.stat().st_size > 512 * 1024 or sha256_file(path) != artifact.product_sha256:
                continue
            reference_header, reference_rows = table(path.read_text(encoding='utf8'))
        except (OSError, ValueError):
            continue
        if (header == reference_header
                and any(row[:10] + row[11:] == matching_fields for row in reference_rows)
                and sum(bool(re.fullmatch(company, row[8])) for row in reference_rows) >= 2):
            matched[file.oa_item_id] = (file.sha256, artifact.product_sha256)
    if len(matched) < 2 or len({source_hash for source_hash, _ in matched.values()}) < 2:
        return ()
    return tuple(sorted(matched.items()))



def _verified_linked_text(session, settings, file, *, max_source_bytes=8 * 1024**2):
    from oa_knowledge.runtime_paths import resolve_original_path
    from oa_knowledge.source_markdown.service import _active_artifact

    if file.download_status != 'verified' or not 0 < (file.size_bytes or 0) <= max_source_bytes:
        return None, None
    artifact = _active_artifact(session, file)
    if not artifact or artifact.source_sha256 != file.sha256:
        return None, None
    try:
        original = resolve_original_path(settings, file.local_relpath)
        product = _resolve_cache_path(settings, artifact.output_relpath)
        if (original.stat().st_size == file.size_bytes and sha256_file(original) == file.sha256
                and product.stat().st_size <= 512 * 1024 and sha256_file(product) == artifact.product_sha256):
            return product.read_text(encoding='utf8'), (file.sha256, artifact.product_sha256)
    except (OSError, TypeError, ValueError):
        pass
    return None, None



def _own_completed_roster(settings, rules, row, files, payload):
    from oa_knowledge.runtime_paths import resolve_original_path
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException
    from zipfile import BadZipFile

    title = '集团控股企业基本情况表'
    body = payload.get('body')
    if (rules.normalize(row.title) != title or len(files) != 2
            or payload.get('source') not in {'oa_body_preview', 'verified_local_body'}
            or payload.get('body_truncated') or not isinstance(body, str)
            or not re.match(r'拟(?:请)?会计核算部填写标黄部分并于\d{1,2}月\d{1,2}日下班前提交综合部。', body)):
        return ()
    own = rules.spec['mappings']['self_organization']
    pair = sorted(files, key=lambda file: file.original_name)
    completed, template = pair
    names = re.fullmatch(title + r'(v\d+\.\d+)-([^\n]+)\.xlsx', completed.original_name)
    if (not names or not re.fullmatch(own['issuer_name_pattern'], names[2])
            or template.original_name != title + names[1] + '.xlsx'):
        return ()

    sheets = []
    for file in pair:
        if (file.file_role != 'direct_attachment' or file.download_status != 'verified' or not file.sha256
                or not 0 < (file.size_bytes or 0) <= 1024**2):
            return ()
        try:
            path = resolve_original_path(settings, file.local_relpath)
            if path.stat().st_size != file.size_bytes or sha256_file(path) != file.sha256:
                return ()
            book = load_workbook(path, read_only=True)
            try:
                if book.sheetnames != ['企业基本情况表', 'Sheet1']:
                    return ()
                if any(not 1 <= (sheet.max_row or 0) <= 50 or not 1 <= (sheet.max_column or 0) <= 50 for sheet in book):
                    return ()
                primary, secondary = book.worksheets
                sheets.append((tuple(tuple(line) for line in primary.rows), tuple(secondary.values)))
            finally:
                book.close()
        except (OSError, TypeError, ValueError, BadZipFile, InvalidFileException):
            return ()

    (filled, filled_extra), (blank, blank_extra) = sheets
    if filled_extra != blank_extra or len(filled) != len(blank):
        return ()
    filled_cells = 0
    for target_row, template_row in zip(filled, blank):
        if len(target_row) != len(template_row):
            return ()
        differences = [(target, source) for target, source in zip(target_row, template_row) if target.value != source.value]
        if not differences:
            continue
        if len(target_row) < 2 or not all(
            re.fullmatch(own['issuer_name_pattern'], str(line[1].value)) for line in (target_row, template_row)
        ):
            return ()
        for target, source in differences:
            fill = getattr(source, 'fill', None)
            if source.value is None and target.value is not None and fill and fill.fgColor.rgb == 'FFFFFF00':
                filled_cells += 1
                continue
            amount = re.fullmatch(r'(\d+)亿元', str(source.value))
            if not amount or getattr(target, 'column', None) != 5 or target.value != int(amount[1]) * 10000:
                return ()
    if filled_cells >= 5:
        return (completed.sha256, template.sha256)
    return ()



def _linked_group_coinvestment(session, settings, rules, row, files, payload):
    area = rules.regional.terms
    if area is None:
        return None
    clean = rules.normalize(row.title)
    meeting = re.fullmatch(r'关于召开([^\s]{2,24})项目跟投宣讲会的通知', clean)
    collection = re.fullmatch(r'关于([^\s]{2,24})项目跟投意愿收集的通知', clean)
    body = payload.get('body')
    if (not (meeting or collection) or not row.initiated_at
            or payload.get('source') not in {'oa_body_preview', 'verified_local_body'}
            or payload.get('body_truncated') or not isinstance(body, str)
            or not re.search(fr'{area.group_brand}金服[（(]含[^）)\n]{{2,100}}子公司[）)]在编在职', body)):
        return None
    project = (meeting or collection)[1]
    evidence_date = row.initiated_at.date()
    if meeting:
        if not re.search(r'我部近期开展了[“"]' + re.escape(project) + r'[”"]项目的尽职调查', body):
            return None
        linked_title = f'关于{project}项目跟投意愿收集的通知'
        candidates = list(session.scalars(select(OAItem).where(
            OAItem.title.startswith(linked_title, autoescape=True),
            OAItem.oa_item_key != row.oa_item_key,
        )))
    else:
        candidates = [None]
    proofs = []
    for linked in candidates:
        if linked:
            if (rules.normalize(linked.title) != linked_title or not linked.initiated_at
                    or not 1 <= (linked.initiated_at.date() - evidence_date).days <= 30):
                continue
            preview = session.scalar(select(TitleReviewEvidence).where(
                TitleReviewEvidence.oa_item_key == linked.oa_item_key,
                TitleReviewEvidence.title_sha256 == title_hash(linked.title),
            ).order_by(TitleReviewEvidence.id.desc()).limit(1))
            linked_payload = json.loads(preview.payload_json) if preview else {}
            followup = linked_payload.get('body')
            if (linked_payload.get('source') not in {'oa_body_preview', 'verified_local_body'}
                    or linked_payload.get('body_truncated') or not isinstance(followup, str)):
                continue
            sources = session.scalars(select(ArchivedFile).where(ArchivedFile.oa_item_id == linked.id))
            issued = linked.initiated_at.date()
        else:
            followup, sources, issued = body, files, evidence_date
        meeting = re.search(r'(?:业务)?([一二三四五六七八九十]+部)已根据跟投制度要求[，,]召开了项目跟投宣讲会', followup)
        if not meeting:
            continue
        if not re.search(fr'{area.group_brand}金服[（(]含[^）)\n]{{2,100}}子公司[）)]在编在职', followup):
            continue
        for source in sources:
            if not re.fullmatch(r'附件\d+:跟投方案\.docx', rules.normalize(source.original_name)):
                continue
            scheme, scheme_hashes = _call_verified_linked_text(session, settings, source)
            investor = f'{area.city}{area.investment_brand}同行投资有限责任公司'
            if not scheme or project not in scheme or investor not in scheme:
                continue
            leads = set(re.findall(r'^\|\s*\d+\s*\|\s*([\u4e00-\u9fff]{2,4})\s*\|\s*(?:业务)?'
                                   + re.escape(meeting[1]) + r'负责人\s*\|', scheme, re.M))
            if not leads:
                continue
            notices = session.scalars(select(ArchivedFile).where(
                ArchivedFile.original_name.contains(f'{area.finance_code}金服〔{issued.year}〕', autoescape=True),
                ArchivedFile.original_name.endswith('项目跟投实施细则》的通知.pdf', autoescape=True),
                ArchivedFile.file_role.in_(('official_attachment', 'official_body', 'direct_attachment')),
            ))
            for notice in notices:
                policy, policy_hashes = _call_verified_linked_text(session, settings, notice, max_source_bytes=16 * 1024**2)
                if not policy:
                    continue
                date = f'{issued.year}年{issued.month}月{issued.day}日'
                if (policy.startswith(f'# {area.city}{area.group_brand}金融服务集团有限公司文件\n')
                        and re.search(fr'^{area.finance_code}金服〔' + str(issued.year) + r'〕\d+号$', policy, re.M)
                        and re.search(fr'^{area.city}{area.group_brand}金融服务集团有限公司\s*\n\s*' + date + r'\s*$', policy, re.M)
                        and re.search(r'向公司(?:业务)?' + re.escape(meeting[1]) + r'反映', policy)
                        and len(leads.intersection(re.findall(r'联系人\s*[:：]\s*([\u4e00-\u9fff]{2,4})[；;]', policy))) == 1
                        and investor in policy):
                    rate = r'(?<![\d.])\d+(?:\.\d+)?[%％]'
                    scheme_rates = set(re.findall(rate, scheme))
                    if len(scheme_rates.intersection(re.findall(rate, policy))) < 2:
                        continue
                    proofs.append((source.oa_item_id, scheme_hashes, policy_hashes, title_hash(followup)))
    matches = rules.issuer_matches([f'{area.group_brand}金服'])
    unique = set(proofs)
    if len(unique) == 1 and len(matches) == 1 and matches[0][0] == 'GROUP':
        return matches[0][1], next(iter(unique))
    return None



def _linked_enterprise_roster_notice(session, settings, row, files, rules):
    """Match a same-day roster forwarded with exactly one unchanged enterprise row."""
    from oa_knowledge.runtime_paths import resolve_original_path
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException
    from zipfile import BadZipFile

    area = rules.regional.terms
    if area is None:
        return None
    title = row.title or ''
    caption = re.fullmatch(r'关于填报《([^《》\r\n]{2,60}名单)》的通知', title)
    if not caption or not row.initiated_at or len(files) != 1:
        return None
    file = files[0]
    filename = file.original_name or ''
    template = re.fullmatch(re.escape(caption[1]) + r'版本（([^（）\r\n]{2,31})）\.xlsx', filename)
    if not template or file.file_role != 'direct_attachment':
        return None

    def verified_rows(workbook, maximum_rows):
        if (workbook.download_status != 'verified' or not workbook.sha256
                or not 0 < (workbook.size_bytes or 0) <= 1024**2):
            return ()
        try:
            path = resolve_original_path(settings, workbook.local_relpath)
            if path.stat().st_size != workbook.size_bytes or sha256_file(path) != workbook.sha256:
                return ()
            book = load_workbook(path, read_only=True)
            try:
                if book.sheetnames == [template[1]]:
                    sheet = book.active
                    if sheet.max_column == 22 and 3 <= (sheet.max_row or 0) <= maximum_rows:
                        return tuple(sheet.values)
            finally:
                book.close()
        except (OSError, TypeError, ValueError, BadZipFile, InvalidFileException):
            return ()
        return ()

    subset = verified_rows(file, 3)
    if not subset:
        return None
    started = row.initiated_at
    prefix = f'【{started.month}月{started.day}日】{title}'
    candidates = session.execute(select(OAItem, ArchivedFile)
        .join(ArchivedFile, ArchivedFile.oa_item_id == OAItem.id)
        .where(OAItem.title.startswith(prefix, autoescape=True), OAItem.oa_item_key != row.oa_item_key,
               ArchivedFile.original_name == filename, ArchivedFile.file_role == 'direct_attachment'))
    proofs = []
    for item, linked_file in candidates:
        if (not item.initiated_at or item.initiated_at.date() != started.date()
                or item.initiated_at >= started
                or not re.fullmatch(re.escape(prefix) + r'[（(]由[^()（）\n]{2,20}原发[）)]', item.title)):
            continue
        preview = session.scalar(select(TitleReviewEvidence).where(
            TitleReviewEvidence.oa_item_key == item.oa_item_key,
            TitleReviewEvidence.title_sha256 == title_hash(item.title),
        ).order_by(TitleReviewEvidence.id.desc()).limit(1))
        payload = json.loads(preview.payload_json) if preview else {}
        body = payload.get('body')
        if (payload.get('source') not in {'oa_body_preview', 'verified_local_body'} or payload.get('body_truncated')
                or not isinstance(body, str) or not body.startswith(f'【区国资局通过{area.messenger}发来通知】')
                or not all(word in body for word in (f'《{caption[1]}填报核对说明》', '《报送分类填写说明》', f'通过{area.messenger}报送至产权处'))):
            continue
        original = verified_rows(linked_file, 512)
        if len(original) > 3 and original[:2] == subset[:2] and original[2:].count(subset[2]) == 1:
            proofs.append((item.oa_item_key, file.sha256, linked_file.sha256, title_hash(body)))
    return proofs[0] if len(proofs) == 1 else None



def _linked_group_reporting_notice(session, settings, rules, row, files):
    from oa_knowledge.runtime_paths import resolve_original_path

    area = rules.regional.terms
    if area is None:
        return None
    caption = re.fullmatch(
        r'\((\d{1,2})\.(\d{1,2})\)(关于报送区属国企(20\d{2})年上半年其他有关经济指标完成及预计情况)的通知',
        rules.normalize(row.title),
    )
    if not caption or len(files) != 1 or not re.search(r'[（(]由[^()（）\n]{2,20}原发[）)]\s*$', row.title):
        return None
    template = files[0]
    matches = rules.issuer_matches([f'{area.group_brand}金服'])
    if len(matches) != 1 or matches[0][0] != 'GROUP':
        return None
    if (template.file_role != 'official_attachment' or template.download_status != 'verified'
            or not template.sha256 or not 0 < (template.size_bytes or 0) <= 8 * 1024**2
            or rules.normalize(template.original_name) != f'附件:XX监管企业其他有关经济指标{caption[4]}年预计情况.xlsx'):
        return None

    response_title = caption[3] + '的请示'
    candidates = session.execute(select(OAItem, ArchivedFile)
        .join(ArchivedFile, ArchivedFile.oa_item_id == OAItem.id)
        .where(OAItem.title == response_title, OAItem.oa_item_key != row.oa_item_key,
               ArchivedFile.file_role == 'official_attachment', ArchivedFile.download_status == 'verified',
               ArchivedFile.original_name == template.original_name, ArchivedFile.sha256 == template.sha256,
               ArchivedFile.size_bytes == template.size_bytes))
    date = f'{caption[4]}年{int(caption[1])}月{int(caption[2])}日'
    proofs = []
    for item, sibling in candidates:
        if not item.initiated_at or f'{item.initiated_at.year}年{item.initiated_at.month}月{item.initiated_at.day}日' != date:
            continue
        preview = session.scalar(select(TitleReviewEvidence).where(
            TitleReviewEvidence.oa_item_key == item.oa_item_key,
            TitleReviewEvidence.title_sha256 == title_hash(response_title),
        ).order_by(TitleReviewEvidence.id.desc()).limit(1))
        payload = json.loads(preview.payload_json) if preview else {}
        body = payload.get('body')
        if (payload.get('source') not in {'oa_body_preview', 'verified_local_body'} or payload.get('body_truncated')
                or not isinstance(body, str)
                or not re.search(r'^根据金服通知[，,][^。\n]{0,110}我司按要求填报[^。\n]{0,80}反馈至金服综合部。', body, re.M)
                or not re.search(r'^组织人事部[ \t]*\n' + date + r'[ \t]*$', body, re.M)):
            continue
        try:
            if all(sha256_file(resolve_original_path(settings, file.local_relpath)) == template.sha256
                   for file in (template, sibling)):
                proofs.append((item.oa_item_key, template.sha256, title_hash(body)))
        except (OSError, TypeError, ValueError):
            continue
    return (matches[0][1], proofs[0]) if len(proofs) == 1 else None



def _linked_performance_assessment_evidence(session, settings, rules, title, files):
    """Require role-specific appointments for both named annual assessment subjects."""
    scope = re.fullmatch(r'(20\d{2})年绩效考核指标[（(]总助[、，,]业务[一二三四五六七八九十]部[、，,]计财部[、，,]综合部[）)]', title)
    if not scope or len(files) != 3 or any(file.file_role != 'direct_attachment' for file in files):
        return ()
    year = scope[1]
    own = rules.spec['mappings']['self_organization']['issuer_name_pattern']
    own_code = rules.spec['mappings']['self_organization']['document_code_pattern']

    subjects, workbook_hashes = {}, []
    for file in files:
        name = re.fullmatch(year + r'年度(?:绩效考核|业绩考核|业务指标考核)评分表-(企划部|会计核算部|组织人事部)[（(][^）)]+[）)]\.xlsx', file.original_name or '')
        if not name or name[1] in subjects:
            return ()
        document, fingerprints = _call_verified_linked_text(session, settings, file)
        if not document or not re.search(r'^\|\s*序号\s*\|\s*考核指标\s*\|', document, re.M):
            return ()
        subject = re.search(r'^\|\s*被考核对象[：:]\s*([\u4e00-\u9fff]{2,4})\s*\|', document, re.M)
        if not subject or not document.startswith('## ' + ('总监' if name[1] == '会计核算部' else subject[1]) + '\n'):
            return ()
        subjects[name[1]] = subject[1]
        workbook_hashes.append(fingerprints)
    if subjects['会计核算部'] != '财务总监' or subjects['企划部'] == subjects['组织人事部']:
        return ()

    confirmed = []
    for department, role in (('企划部', '总经理助理'), ('组织人事部', '组织人事部总监')):
        name = subjects[department]
        candidates = list(session.scalars(select(ArchivedFile).where(
            ArchivedFile.original_name.contains(f'关于{name}', autoescape=True),
            ArchivedFile.original_name.endswith('.pdf'),
            ArchivedFile.oa_item_id != files[0].oa_item_id,
            ArchivedFile.file_role.in_(('direct_attachment', 'official_attachment', 'official_body')),
            ArchivedFile.download_status == 'verified',
        ).order_by(ArchivedFile.id).limit(17)))
        if len(candidates) >= 17:
            return ()
        matches = []
        for candidate in candidates:
            document, fingerprints = _call_verified_linked_text(session, settings, candidate)
            if not document:
                continue
            lines = [line.strip('# \t') for line in _document_header_lines(document)]
            if (len(lines) < 3 or not re.fullmatch(r'(?:' + own + r')文件', lines[0])
                    or not re.search(own_code, lines[1])
                    or not re.fullmatch(r'关于' + name + r'(?:等)?同志职务任(?:免|职)的通知', lines[2])
                    or not re.search(r'^' + name + r'同志(?:挂)?任(?:' + own + r')' + role + r'[，,。]', document, re.M)
                    or not re.search(r'^(?:' + own + r')\s*$', document, re.M)):
                continue
            date = re.search(r'^(20\d{2})\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日\s*$', document, re.M)
            if date and 0 <= int(year) - int(date[1]) <= 2:
                matches.append((candidate.oa_item_id, *fingerprints))
        if not matches:
            return ()
        confirmed.append(tuple(matches))
    if not any(a[0] != b[0] and a[1] != b[1] for a in confirmed[0] for b in confirmed[1]):
        return ()
    return tuple(sorted(workbook_hashes)), tuple(confirmed)



def _linked_ip_worksheet_evidence(session, settings, rules, title, file):
    """Connect department progress to company-owned IP records in the report year."""
    from sqlalchemy import or_

    scope = re.fullmatch(r'(20\d{2})年上半年知识产权工作情况和工作计划情况表', title)
    department = re.fullmatch(r'重点任务工作情况表-(业务[一二三四五六七八九十]部)\.xlsx', file.original_name or '')
    if not scope or not department or file.file_role != 'direct_attachment':
        return ()
    text, worksheet_hashes = _call_verified_linked_text(session, settings, file)
    if not text or '| 序号 | 内容 | 工作分工 | 工作进展 | 下一步工作计划 |' not in text:
        return ()
    progress = re.search(
        r'^\|\s*\d+\s*\|\s*深入开展知识产权质押融资\s*\|\s*(?:NaN)?\s*\|\s*'
        r'目前已经上报([^。|]+)项目。已营销并在整理材料的项目有([^。|]+)等项目；'
        r'已联系准备拜访营销的项目有([^。|]+)等项目。\s*\|[^|\n]*知识产权[^|\n]*\|', text, re.M)
    if not progress:
        return ()
    submitted = progress[1].split('、')
    prospects = set(progress[2].split('、') + progress[3].split('、'))
    if not all(re.fullmatch(r'[\u4e00-\u9fff（）()]{6,45}有限公司', name)
               for name in set(submitted) | prospects):
        return ()

    year = int(scope[1])
    candidates = list(session.scalars(select(ArchivedFile).join(OAItem, OAItem.id == ArchivedFile.oa_item_id).where(
        OAItem.initiated_at >= datetime(year, 1, 1), OAItem.initiated_at < datetime(year + 1, 1, 1),
        ArchivedFile.oa_item_id != file.oa_item_id,
        ArchivedFile.file_role.in_(('direct_attachment', 'official_attachment', 'official_body')),
        ArchivedFile.download_status == 'verified',
        or_(ArchivedFile.original_name.startswith('《ABS许可费支付通知书》', autoescape=True),
            or_(*(OAItem.title.contains(name + '知识产权', autoescape=True) for name in submitted))),
    ).order_by(ArchivedFile.id).limit(41)))
    if len(candidates) >= 41:
        return ()
    own = rules.spec['mappings']['self_organization']['issuer_name_pattern']
    approvals, notices = [], {}
    for candidate in candidates:
        document, fingerprints = _call_verified_linked_text(session, settings, candidate)
        if not document:
            continue
        header = _document_header_lines(document)
        if not header:
            continue
        if (re.fullmatch(r'(?:' + own + r')\s+项目预审委员会会议决议', header[0].strip('# '))
                and re.search(r'会议听取了' + department[1] + r'经办人员有关[“"](?:'
                              + '|'.join(map(re.escape, submitted)) + r')知识产权[^”"\n]+[”"]的汇报', document)
                and re.search(r'^(?:' + own + r')\s*$', document, re.M)):
            approvals.append((candidate.oa_item_id, *fingerprints))
        if header[0].strip('# ') != '许可使用费支付通知书':
            continue
        recipient = re.search(r'^致[：:]\s*【([^】\n]+)】', document, re.M)
        if (recipient and recipient[1] in prospects and '《专利独占许可协议》' in document
                and re.search(r'^户名[：:]\s*(?:' + own + r')\s*$', document, re.M)
                and re.search(r'^(?:' + own + r')[（(]公章[）)][：:]', document, re.M)):
            notices.setdefault(candidate.oa_item_id, {})[recipient[1]] = fingerprints
    for approval in approvals:
        for item_id, matches in notices.items():
            if item_id != approval[0] and len(matches) >= 2:
                return worksheet_hashes, approval, (item_id, tuple(sorted(matches.values())))
    return ()



def _linked_team_meeting_evidence(session, settings, rules, row, payload):
    """Match an internal meeting's host and complete invitation roster to its charter."""
    scope = re.fullmatch(r'([\u4e00-\u9fff]{2,12}专项小组)研讨会', row.title)
    if (not scope or payload.get('source') != 'oa_body_preview' or not payload.get('content_available')
            or payload.get('body_truncated')):
        return ()
    body = payload.get('body') or ''
    meeting = re.search(r'^会议时间[:：]\s*(20\d{2}-\d{2}-\d{2})\s+\d{2}:\d{2}', body, re.M)
    host = re.search(r'^主持人\s+([\u4e00-\u9fff]{2,4})[^\S\n]*$', body, re.M)
    roster = re.search(r'^与会人员\s+邀请\s+([^\n]+)', body, re.M)
    if (not meeting or not host or not roster or not body.startswith('会议详情 ' + row.title)
            or not re.search(r'^会议地点[:：]\s*公司大会议室[^\S\n]*$', body, re.M)):
        return ()
    names = roster[1].split()
    if not 5 <= len(names) <= 15 or len(set(names)) != len(names):
        return ()
    try:
        meeting_day = datetime.strptime(meeting[1], '%Y-%m-%d')
    except ValueError:
        return ()
    caption = f'关于成立{scope[1]}的通知'
    candidates = list(session.scalars(select(ArchivedFile).join(OAItem, OAItem.id == ArchivedFile.oa_item_id).where(
        ArchivedFile.original_name == caption + '.docx',
        ArchivedFile.download_status == 'verified',
        ArchivedFile.file_role.in_(('direct_attachment', 'official_attachment', 'official_body')),
        OAItem.oa_item_key != row.oa_item_key,
    ).order_by(ArchivedFile.id).limit(9)))
    if len(candidates) >= 9:
        return ()
    own = rules.spec['mappings']['self_organization']['issuer_name_pattern']
    confirmed = []
    for candidate in candidates:
        document, fingerprints = _call_verified_linked_text(session, settings, candidate)
        if not document:
            continue
        lines = _document_header_lines(_without_markdown_emphasis(document))
        if (not lines or lines[0].strip('# ') != caption
                or not re.search(r'^\d+、副组长[（(]执行组长[）)][：:]\s*' + host[1] + r'\s+\S+', document, re.M)):
            continue
        deputies = re.findall(r'^\d+、副组长[：:]\s*([\u4e00-\u9fff]{2,4})\s+\S+', document, re.M)
        members = re.search(r'^\d+、成员[：:]\s*([\u4e00-\u9fff、]+)[^\S\n]*$', document, re.M)
        signature = re.search(r'^(?:' + own + r')[^\S\n]*\n\s*(20\d{2})年(\d{1,2})月(\d{1,2})日\s*$', document, re.M)
        if not members or not signature or set(names) != set(deputies + members[1].split('、')):
            continue
        try:
            charter_day = datetime(*map(int, signature.groups()))
        except ValueError:
            continue
        if 0 <= (meeting_day - charter_day).days <= 90:
            confirmed.append((candidate.oa_item_id, *fingerprints))
    return tuple(confirmed)



def _linked_policy_meeting_evidence(session, settings, rules, row, payload):
    """Confirm a policy meeting from the policy lead and verified attendance records."""
    from datetime import timedelta
    from sqlalchemy import or_

    if (not re.search(r'制度.{0,12}(?:修改|修订|完善)|(?:修改|修订|完善).{0,12}制度', row.title or '')
            or payload.get('source') != 'oa_body_preview'
            or not payload.get('content_available') or payload.get('body_truncated')
            or not isinstance(row.initiated_at, datetime)):
        return ()
    body = payload.get('body') or ''
    host = row.sender or ''
    if (not re.fullmatch(r'[\u4e00-\u9fff]{2,4}', host)
            or not body.startswith('会议详情 ' + row.title)
            or not re.search(r'^发起人[:：][^\S\n]*' + host + r'[^\S\n]+\(', body, re.M)
            or not re.search(r'^主持人[^\S\n]+' + host + r'[^\S\n]*$', body, re.M)
            or not re.search(r'^记录人[^\S\n]+' + host + r'[^\S\n]*$', body, re.M)
            or not re.search(r'^会议地点[:：][^\S\n]*(?:公司)?大会议室[^\S\n]*$', body, re.M)):
        return ()
    meeting = re.search(r'^会议时间[:：][^\S\n]*(20\d{2}-\d{2}-\d{2})\s+\d{2}:\d{2}', body, re.M)
    invitees = re.search(r'^与会人员[^\S\n]+邀请[^\S\n]+([^\n]+)', body, re.M)
    if not meeting or meeting[1] != row.initiated_at.date().isoformat() or not invitees:
        return ()
    roster = [name.split('(')[0] for name in invitees[1].split()]
    if (not 6 <= len(roster) <= 12 or len(set(roster)) != len(roster) or host in roster
            or any(not re.fullmatch(r'[\u4e00-\u9fff]{2,4}', name) for name in roster)):
        return ()
    scheduled = row.initiated_at
    midnight = scheduled.replace(hour=0, minute=0, second=0, microsecond=0)
    candidates = session.scalars(select(ArchivedFile).join(OAItem, OAItem.id == ArchivedFile.oa_item_id).where(
        OAItem.initiated_at >= midnight - timedelta(days=45), OAItem.initiated_at < midnight + timedelta(days=241),
        or_(OAItem.title.contains('会议纪要', autoescape=True),
            OAItem.title.contains('推进协调会', autoescape=True),
            OAItem.title.contains('工作推进会', autoescape=True)),
        ArchivedFile.download_status == 'verified',
        ArchivedFile.file_role.in_(('direct_attachment', 'official_attachment', 'official_body')),
        OAItem.oa_item_key != row.oa_item_key,
    ).order_by(ArchivedFile.id).execution_options(yield_per=25))
    own = rules.spec['mappings']['self_organization']['issuer_name_pattern']
    expected = set(roster) | {host}
    corroborated, lead = {}, set()
    for candidate in candidates:
        document, fingerprints = _call_verified_linked_text(session, settings, candidate)
        if not document:
            continue
        document = _without_markdown_emphasis(document)
        lines = [line.strip('# ') for line in _document_header_lines(document)]
        if len(lines) < 4:
            continue
        header = re.sub(r'\s+', '', lines[0])
        if re.fullmatch(own, header):
            caption = lines[1]
        elif re.fullmatch(r'(?:' + own + r')工作会议纪要', header):
            caption = '工作会议纪要'
        else:
            continue
        attendees = re.findall(r'^(?:参会人员|请假人员)[:：][^\S\n]*([\u4e00-\u9fff、]+)[^\S\n]*$', document, re.M)
        is_lead = (caption == '专题会会议纪要' and re.search(r'^签发人[:：]\s*[\u4e00-\u9fff]{2,4}', document, re.M)
                   and re.search(r'由总经理助理' + host + r'同志牵头完善公司各项规章制度', document))
        if is_lead:
            role_date = re.fullmatch(r'(20\d{2})年(\d{1,2})月(\d{1,2})日', lines[3])
            try:
                if not role_date or abs((datetime(*map(int, role_date.groups())).date() - scheduled.date()).days) > 45:
                    continue
            except ValueError:
                continue
            attendees += re.findall(r'([\u4e00-\u9fff]{2,4}(?:、[\u4e00-\u9fff]{2,4}){3,20})出席了会议', document)
        elif caption != '工作会议纪要' or not re.search(r'^(?:' + own + r')组织人事部印发', document, re.M):
            continue
        matched = expected.intersection(name for line in attendees for name in line.split('、'))
        if host in matched and len(matched) >= 3:
            if is_lead:
                lead.add(candidate.oa_item_id)
            if is_lead or candidate.oa_item_id not in lead:
                corroborated[candidate.oa_item_id] = (matched, fingerprints)
    if (not lead.intersection(corroborated) or len(corroborated) < 3
            or set().union(*(names for names, _ in corroborated.values())) != expected):
        return ()
    return tuple(sorted((item_id, hashes) for item_id, (_, hashes) in corroborated.items()))



def _linked_trademark_training_evidence(session, settings, rules, row):
    """Match a company-led trademark valuation training to its documented assignment."""
    from datetime import timedelta

    if (not re.fullmatch(r'商标证券化评估培训[-－—][\u4e00-\u9fff]{2,18}评估', row.title)
            or not re.fullmatch(r'[\u4e00-\u9fff]{2,4}', row.sender or '') or not row.initiated_at):
        return ()
    scheduled = row.initiated_at
    if not isinstance(scheduled, datetime):
        return ()
    candidates = list(session.scalars(select(ArchivedFile).join(OAItem, OAItem.id == ArchivedFile.oa_item_id).where(
        OAItem.initiated_at >= scheduled - timedelta(days=30), OAItem.initiated_at < scheduled,
        OAItem.title.contains('资产证券化工作推进会', autoescape=True),
        ArchivedFile.original_name.contains('商标证券化专项小组', autoescape=True),
        ArchivedFile.original_name.endswith('.docx'),
        ArchivedFile.download_status == 'verified',
        ArchivedFile.file_role.in_(('direct_attachment', 'official_attachment', 'official_body')),
        OAItem.oa_item_key != row.oa_item_key,
    ).order_by(ArchivedFile.id).limit(9)))
    if len(candidates) >= 9:
        return ()
    own = rules.spec['mappings']['self_organization']['issuer_name_pattern']
    confirmed = []
    for candidate in candidates:
        document, fingerprints = _call_verified_linked_text(session, settings, candidate)
        if not document:
            continue
        document = _without_markdown_emphasis(document)
        lines = _document_header_lines(document)
        if (len(lines) < 4 or not re.fullmatch(own, lines[0].strip('# '))
                or lines[1].strip('# ') != '工作会议纪要'
                or not re.search(r'商标证券化工作执行小组[^。\n]{0,80}主持召开商标证券化工作小组会议', document)
                or not re.search(r'运营管理部' + row.sender + r'汇报', document)
                or not re.search(r'^(?:' + own + r')组织人事部印发\s+' + re.escape(lines[2]) + r'\s*$', document, re.M)):
            continue
        issued = re.fullmatch(r'(20\d{2})年(\d{1,2})月(\d{1,2})日', lines[2])
        assignment = re.search(
            r'商标选择与价值评估的培训。运营管理部在(\d{1,2})月(\d{1,2})日前开展'
            r'不少于\d+场的商标知识培训[，,]聘请专业机构培训', document)
        if not issued or not assignment:
            continue
        try:
            issued_day = datetime(*map(int, issued.groups())).date()
            deadline = datetime(issued_day.year, *map(int, assignment.groups())).date()
        except ValueError:
            continue
        if 0 < (scheduled.date() - issued_day).days <= 30 and scheduled.date() <= deadline:
            confirmed.append((candidate.oa_item_id, *fingerprints))
    return tuple(confirmed)
