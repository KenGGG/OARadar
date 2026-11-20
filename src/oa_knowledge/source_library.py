"""Five-source library decisions enriched only from verified local artifacts."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import datetime
from pathlib import Path

from sqlalchemy import select, func
from oa_knowledge.archive.integrity import sha256_file
from oa_knowledge.archive_classification import ArchiveRules, CATEGORIES, CLASSIFIER_REVISION, validate_group_assignments
from oa_knowledge.db.models import ArchiveClassificationPlan, ArchiveClassificationResult, ArchivedFile, OAItem, TitleReviewEvidence
from oa_knowledge.runtime_paths import resolve_cache_path
from oa_knowledge.title_screening import safe_segment, title_hash
from oa_knowledge.code_revision import classifier_fingerprint
from oa_knowledge.source_evidence import prefer_signed_office, confirmed_study_compilation, abbreviated_party_signatures, notice_closing_signature, dated_issuer_line, PUBLIC_ISSUER_ALIASES, split_dated_issuers

CLASSIFIER_IMPLEMENTATION_SHA256 = classifier_fingerprint()
OWN_FORM_CAPTION = r'(?:内部事项呈批表|发文呈批表|采购申请表|印鉴使用申请表|印章使用申请表|原始凭证借出申请表|立项申请书|董事会议题申请书|出差申请表|租后检查及资产分类|业务方案变更|项目评审)'
OWN_POLICY_CAPTION = r'.{0,40}(?:管理办法|工作指引|实施方案|补充细则|完成情况的报告)(?:[（(][^()（）\n]{1,25}[）)])*'


def _local_group_assignments(settings, rules, title, verified_body=None):
    if verified_body is None and not re.search(r'[（(]由[^()（）\r\n]{1,60}原发[）)]\s*$', title):
        return (), None
    root = Path(settings.data_root).resolve()
    try:
        path = (root / 'source-policy' / 'group-assignment-rules.json').resolve()
        if not path.is_relative_to(root):
            return (), None
        with path.open('rb') as policy:
            raw = policy.read(65537)
        if len(raw) > 65536:
            return (), None
        assignments = json.loads(raw)
        validate_group_assignments(assignments, {record['id'] for category, record in rules.records if category == 'GROUP'})
    except (OSError, RuntimeError, ValueError, re.error):
        return (), None
    return assignments, hashlib.sha256(raw).hexdigest()


def _document_header_lines(text):
    """Count readable header lines, not blank or image-only parser output."""
    return [line for line in text.splitlines()
            if line.strip() and not re.match(r'\s*(?:!\[|https?://|<img\b)', line, re.I)][:12]


def _without_markdown_emphasis(text):
    return re.sub(r'\*\*([^*\r\n]+)\*\*', r'\1', text)


def _is_relay_form(text):
    lines = _document_header_lines(_without_markdown_emphasis(text))
    return any(re.fullmatch(r'.{0,60}(?:文件|公文)传阅[单表](?:[（(][^（）()\n]*[）)])?(?:\.(?:pdf|docx?|xlsx?|html?|ofd))?',
                            re.sub(r'^[#*\s]+', '', line).strip(), re.I) for line in lines)


def attachment_only_library(session):
    plan = session.scalar(select(ArchiveClassificationPlan).where(ArchiveClassificationPlan.active.is_(True)))
    return bool(plan and json.loads(plan.spec_json).get('delivery', {}).get('attachments_only'))


def _readable_leaf(row):
    date = row.initiated_at.strftime('%Y-%m-%d') if row.initiated_at else '日期待确认'
    # Retain punctuation and the original wording; replace Windows-invalid
    # characters only. Full titles and textual OA IDs remain in metadata.
    return date + '_' + safe_segment(row.title, 100)


def directory_names(rows):
    """Resolve all date/title collisions once for a batch."""
    used_by_day, names = {}, {}
    for row in rows:
        day = row.initiated_at.date() if row.initiated_at else None
        used = used_by_day.setdefault(day, set())
        base = _readable_leaf(row)
        leaf, number = base, 1
        while leaf.casefold() in used:
            number += 1
            leaf = f'{base}_{number}'
        used.add(leaf.casefold())
        names[row.oa_item_key] = leaf
    return names


def item_directory_name(session, row):
    from oa_knowledge.db.models import OAManifestItem
    day = row.initiated_at.strftime('%Y-%m-%d') if row.initiated_at else None
    condition = func.date(OAManifestItem.initiated_at) == day if day else OAManifestItem.initiated_at.is_(None)
    peers = session.scalars(select(OAManifestItem).where(condition).order_by(OAManifestItem.id)).all()
    used = set()
    for peer in peers:
        base = _readable_leaf(peer)
        leaf, number = base, 1
        while leaf.casefold() in used:
            number += 1
            leaf = f'{base}_{number}'
        used.add(leaf.casefold())
        if peer.oa_item_key == row.oa_item_key:
            return leaf
    return _readable_leaf(row)


def _external_evidence(rules, title, filenames, bodies):
    """Recognize explicit government headings/signatures, never body mentions."""
    explicit_names = {'中国人民银行', '财政部', '国家金融监督管理总局', '中共中央', '国务院',
                      '共青团澄川市星浦区委员会', '新合澄川知识城管委会办公室',
                      '中国人民银行征信中心', '新合澄川知识城开发建设办公室',
                      '新合澄川知识城管理委员会办公室',
                      '澄川人工智能产业高质量发展领导小组办公室',
                      '澄川对口支援协作和帮扶合作工作领导小组办公室',
                      '澄川高新技术产业开发区管理委员会办公室',
                      '澄川高新技术产业开发区管委会办公室', '澄南证监局',
                      '中共澄川市委办公厅综合二处', *PUBLIC_ISSUER_ALIASES}
    explicit_pattern = '|'.join(re.escape(name) for name in sorted(explicit_names, key=lambda name: (-len(name), name)))
    region = r'(?:澄川开发区[、，,]?(?:澄川市)?星浦区|(?:澄川市)?星浦区[、，,]?澄川开发区|澄川市星浦区|澄川经济技术开发区|澄川开发区|星浦区|澄川市|澄南省|澄原经济特别合作区)'
    long_office = r'(?:中共|中国共产党)?' + region + r'[\u4e00-\u9fff]{31,100}?(?:工作领导小组办公室|领导小组办公室)'
    national = (r'(?:中共澄川开发区工委(?:中共)?澄川市星浦区委[\u4e00-\u9fff]{1,40}领导小组办公室|中国国际贸易促进委员会' + region + r'委员会|国家税务总局' + region + r'税务局|中华人民共和国[\u4e00-\u9fff]{1,15}出入境边防检查站'
                r'|(?:中共中央|国务院|国家)[\u4e00-\u9fff]{0,25}?(?:委员会|办公室|办公厅|总局|局|部|厅|署|委)'
                r'|中国人民银行[\u4e00-\u9fff]{1,25}(?:中心支行|分行))')
    organization = re.compile(r'(?:' + explicit_pattern + r')|' + national + '|' + long_office + r'|(?:中共|中国共产党|共青团)?' + region + r'委|(?:中共|中国共产党|共青团)?' + region + r'[\u4e00-\u9fff]{0,30}?(?:工作领导小组办公室|领导小组办公室|协调小组办公室|指挥部办公室疫情防控组|委员会办公室|街道办事处|工作领导小组|领导小组|协调小组|工作专班|委员会|办公室|组织部|宣传部|统战部|社会工作部|科学技术协会|联合会|协会|学会|联盟|档案馆|图书馆|博物馆|总工会|人民政府|研究室|红十字会(?:机关)?|国资委|党廉办|党工委|管委会|工委|党组|中心|局|厅)')
    issuer_start = r'(?:' + explicit_pattern + '|' + national + r'|(?:中共|中国共产党|共青团)?' + region + ')'
    joint_signature = re.compile('(?:' + organization.pattern + ')(?=' + issuer_start + '|$)')
    found = []
    configured = [(record, re.compile(record['issuer_name_pattern'])) for category, record in rules.records
                  if category == 'EXTERNAL' and record.get('issuer_name_pattern')]
    date_pattern = r'(?:(?:19|20)\d{2}\s*(?:年|[-/.])\s*\d{1,2}\s*(?:月|[-/.])|[二〇零一三四五六七八九]{4}\s*年)'
    def registered(value, *, signature=False):
        for record, pattern in configured:
            match = pattern.match(value)
            if match and (match.end() == len(value) or (not signature and re.match(r'\s*(?:关于|文件|通知|公告|函)', value[match.end():]))):
                found.append((record['name'], signature))
    def valid(name):
        if name in explicit_names:
            return True
        if name.endswith('党组') and not re.search(r'(?:局|厅|委|委员会|管委会|办公室|联合会|总工会|政协)党组$',name):
            return False
        return name in explicit_names or (not re.search(r'公司|集团|股份|文件',name) and (bool(re.fullmatch(national,name)) or len(re.findall(region,name))==1))
    def clean_line(value):
        value = _without_markdown_emphasis(value)
        value = re.sub(r'^[#*\s]+', '', value).strip()
        # OCR inserts spaces between Chinese glyphs in letterheads. Normalize
        # within one line only; separate paragraphs remain separate evidence.
        return re.sub(r'(?<=[\u4e00-\u9fff])[^\S\r\n]+(?=[\u4e00-\u9fff])', '', value)
    def heading(value, *, standalone_joint=False, display_title=False, allow_bare=True):
        value = clean_line(value)
        if display_title:
            value = re.sub(r'^(?:[（(](?:转发|以此为准)[）)]\s*|此件为准\s+)+', '', value)
        if re.match(r'根据|按照|依据|引用|参照|抄送|主送|致[:：]',value):return
        head = re.split(r'关于|转发|印发|文件|通知|通告|公告|函|倡议书|会议纪要|工作简报', value, maxsplit=1)[0]
        if not allow_bare and (head == value or organization.fullmatch(value)):
            return
        if head in explicit_names:
            found.append((head,False))
            return
        parts = list(joint_signature.finditer(head))
        end = 0
        complete = bool(parts)
        for part in parts:
            if head[end:part.start()].strip(' 、，,与和及') or not valid(part.group()):
                complete = False
            end = part.end()
        if head[end:].strip(' 、，,与和及'):
            complete = False
        if complete and (head != value or standalone_joint and len(parts) > 1):
            found.extend((part.group(),False) for part in parts)
            return
        registered(value)
        # Keep the boundary inside the regex so lazy suffix matching can
        # backtrack from e.g. 人民政府 to the full 人民政府办公室.
        match = re.match('(?:' + organization.pattern + r')(?=\s*(?:关于|转发|印发|文件|通知|公告|函|[、与和及]|$))', value)
        if match and valid(match.group()) and re.match(r'\s*(?:关于|转发|印发|文件|通知|公告|函|[、与和及]|$)',value[match.end():]):
            found.append((match.group(),False))
    display_caption = re.sub(r'^【\d{1,2}月\d{1,2}日】\s*', '', rules.normalize(title))
    foreign_affairs = re.fullmatch(
        r'(澄川市新型冠状病毒肺炎疫情防控指挥部办公室外事港澳台组)关于.{4,75}的通知', display_caption)
    if foreign_affairs and any(
            re.fullmatch(r'\(正文\)\s*' + re.escape(display_caption) + r'\s*\.ceb', rules.normalize(name), re.I)
            for name in filenames):
        found.append((foreign_affairs[1], False))
    heading(rules.normalize(title), display_title=True)
    for name in filenames:heading(rules.normalize(name), display_title=True)
    for body in bodies:
        body_start = len(found)
        inline_imprints = []
        lines=[clean_line(line) for line in body.splitlines()
               if line.strip() and not re.match(r'\s*(?:!\[|<|https?://)',line)]
        poster = re.fullmatch(r'(20\d{2})年全民国家安全教育日宣传海报', rules.normalize(title))
        if poster:
            member_pattern = rf'^##\s+{poster[1]}年415海报/[^\r\n]+\.jpe?g\s*$'
            members = re.split(member_pattern, body, flags=re.M | re.I)[1:]
            if sum(bool(re.search(r'^国安宣工作室\s*$', member, re.M)) for member in members) >= 2 and any(
                    re.search(r'4[·・.]15\s*全民国家安全教育日', member) for member in members):
                found.append(('国安宣工作室', True))
        if len(lines) >= 4 and rules.normalize(title) == '温馨提示':
            if (re.match(r'^【温馨提示】接市委外办通知[，,]按照中央港澳办要求', lines[0])
                    and '新版港澳系统' in lines[0]
                    and any('出访材料报送我办' in line for line in lines[1:4])
                    and any(re.match(r'^如有疑问[，,]请咨询区委外办\S', line) for line in lines[-5:])):
                found.append(('区委外办', True))
        if lines and re.match(r'^监管评级初评结果[，,].{5,70}反馈给联盟秘书处$', title.strip()):
            if (re.match(r'^收联盟通知[，,]我司20\d{2}年度监管评级省局初评结果', lines[0])
                    and any(line.startswith('省局主要扣分项如下') for line in lines[1:4])):
                found.append(('联盟', True))
        audit_notice = re.fullmatch(r'关于开展(20\d{2})年度内部审计工作情况统计的通知', rules.normalize(title))
        if audit_notice and len(lines) >= 8:
            year = audit_notice[1]
            if (re.sub(r'\s+', '', ''.join(lines[:2])) == f'关于开展{year}年度合成样表校对的通知'
                    and re.fullmatch(r'区属各有关单位[:：]', lines[2])
                    and any(f'请核验{year}年合成样表' in line for line in lines[3:])
                    and '澄川市星浦区审计局' in lines[-8:]):
                found.append(('澄川市星浦区审计局', True))
        if '批示' in title and len(lines) >= 3 and lines[0] == '领导批示办理表':
            routing_table = re.match(r'\s*(<table>.*?)</table>', body, re.S)
            if routing_table:
                table = routing_table[1]
                routing_title = re.search(r'<td>标题</td><td[^>]*>([^<]+)</td>', table)
                if (routing_title and rules.normalize(routing_title[1]) == rules.normalize(title)
                        and re.search(r'<td>编号</td><td[^>]*>[^<]{2,8}批〔20\d{2}〕\s*\d+号</td>', table)
                        and '批示内容:' in table and '拟办意见:' in table
                        and lines[2] == '中共澄川市委办公厅文电处'):
                    found.append((lines[2], True))
        if len(lines) >= 5 and re.search(r'家电(?:焕新)?补贴.{0,8}活动的函', title):
            caption = rules.normalize(title)
            if (caption == lines[0] and re.fullmatch(r'区属各单位、街镇、(?:园区、)?企事业单位[:：]', lines[1])
                    and lines[3] == '专此函达。'):
                seal = re.search(r'<summary>seal</summary>\s*(澄川开发区商务|澄川市星浦区商务号)'
                                 r'(?:\s+\d{8,16})?\s*</details>\s*(?:请勿复阅\s*)?'
                                 + date_pattern, body)
                if seal:
                    issuer = {'澄川开发区商务': '澄川开发区商务局', '澄川市星浦区商务号': '澄川市星浦区商务局'}
                    found.append((issuer[seal[1]], True))
        if len(lines) >= 5 and ('反有组织犯罪法' in title or '为基层减负工作机制' in title):
            caption = re.sub(r'^(?:【文件传阅】|[（(]转发[）)]\s*)+|[（(]由[^()（）]+原发[）)]$', '', title).strip()
            if unicodedata.normalize('NFKC', caption) == unicodedata.normalize('NFKC', lines[0]):
                closing = lines[-14:]
                for index, (first, second) in enumerate(zip(closing, closing[1:])):
                    if not any(re.match(date_pattern, following) for following in closing[index+2:index+6]):
                        continue
                    if (re.fullmatch(r'各成员单位[:：]', lines[1])
                            and first == '中共澄川市星浦区委平安星浦建设'
                            and re.fullmatch(r'领导小组办公室[（(]代章[）)]', second)):
                        found.append((first + '领导小组办公室', True))
                    if (re.fullmatch(r'各区委[、，,]区政府[，,]市直局以上单位[:：]', lines[1])
                            and first == '市层面整治形式主义' and second == '为基层减负专项工作机制'):
                        found.append((first + second, True))
        rural_group = '星浦区“百县千镇万村高质量发展工程”乡村振兴专班'
        if len(lines) >= 6 and lines[0] == rural_group:
            caption = rules.normalize(title)
            caption = re.sub(r'^【文件传阅】|\s*\(无涉及我司情况\)$', '', caption).strip()
            caption = caption.removeprefix('区“百千万工程”乡村振兴专班')
            if (caption == lines[1]
                    and re.fullmatch(r'关于(?:调整.+乡村振兴专班总召集人的通知|乡村振兴.+推进情况的通报)', caption)
                    and re.fullmatch(r'区委示例工作组成员单位[，,]各(?:镇街|街镇)[，,]各区属国企[:：]', lines[2])):
                for index, line in enumerate(lines[3:], 3):
                    if (re.fullmatch(r'(?:星浦区)?“百县[千手]镇万村高质量发展工程”', line)
                            and index + 1 < len(lines)
                            and re.fullmatch(r'乡村振兴专班(?:办公室)?[（(]代章[）)]', lines[index+1])
                            and any(re.match(date_pattern, following) for following in lines[index+2:index+7])):
                        found.append((rural_group, True))
        obituary = re.search(r'讣告[（(]([\u4e00-\u9fff]{2,5})[）)]', title)
        if obituary and len(lines) >= 5 and lines[0] == '讣告':
            person = re.escape(obituary[1])
            joint_obituary = '中共澄川市星浦区委老干部局中共澄川开发区工委老干部局'
            if (re.search(person + r'同志.{0,55}逝世', lines[1])
                    and re.search(person + r'同志遗体告别仪式', lines[2])
                    and lines[3] == '谨此讣告。' and joint_obituary in lines[4:10]):
                found.extend((name, True) for name in ('中共澄川市星浦区委老干部局', '中共澄川开发区工委老干部局'))
        exhibition = re.fullmatch(r'“([^”]{5,90}特展)”邀请函', rules.normalize(title))
        if exhibition and len(lines) >= 5 and lines[0] == '邀请函' and lines[1] == '区属各单位:':
            if (any(exhibition[1] in line and '主办' in line for line in lines[2:7])
                    and any(line == '恭请拨冗光临！' for line in lines[:25])):
                seal = re.search(r'<summary>seal</summary>\s*([\u4e00-\u9fff]{4,25}博物馆)\s+\d{8,16}\s*</details>', body)
                if seal and any(seal[1] in line and '主办' in line for line in lines[2:7]):
                    found.append((seal[1], True))
        if lines and re.search(r'示例单位安全生产协调会', title):
            caption = re.sub(r'^【文件传阅】|[（(]由[^()（）]+原发[）)]$', '', title).strip()
            if re.sub(r'\s+', '', caption) == re.sub(r'\s+', '', lines[0]):
                closing = lines[-9:]
                for index, line in enumerate(closing[:-1]):
                    if (re.fullmatch(r'星浦区(?:预防道路交通事故|道路交通安全工作)', line)
                            and re.fullmatch(r'联席会议办公室(?:[（(]代章[）)])?', closing[index+1])
                            and any(re.match(date_pattern, following) for following in closing[index+2:index+6])):
                        found.append((line + '联席会议办公室', True))
        if len(lines) >= 5 and re.fullmatch(r'关于开展.{2,70}讲座活动的通知', lines[0]):
            caption = clean_line(re.sub(r'^【文件传阅】|[（(]由[^()（）]+原发[）)]$', '', title))
            if re.sub(r'\s+', '', caption) == re.sub(r'\s+', '', lines[0]) and re.fullmatch(r'区属各单位[:：]', lines[1]):
                closing = lines[-9:]
                for first, second, seal in zip(closing, closing[1:], closing[2:]):
                    if (first == second and re.fullmatch(region + r'委社会工作部', re.sub(r'^中共', '', first))
                            and re.fullmatch(r'\d{8,16}', seal)):
                        found.append((first, True))
        if (lines and lines[0] == '示例事项告知函'
                and re.fullmatch(r'(?:[（(]转发[）)]\s*)?示例事项告知函', rules.normalize(title))):
            for line in lines[1:]:
                receipt = re.fullmatch(r'我单位已收到([\u4e00-\u9fff]{4,45}有限公司)《示例事项告知函》[。.]?', line)
                if receipt and not rules.issuer_matches([receipt[1]]):
                    found.append((receipt[1], True))
        decree = list(lines[:6])
        if len(decree) >= 2 and decree[0] == '中华人民共和国国务院令' and re.fullmatch(r'第\s*\d+\s*号', decree[1]):
            decree[:2] = [''.join(decree[:2])]
        if len(decree) >= 5 and re.fullmatch(r'中华人民共和国国务院令第\s*\d+\s*号', decree[0]):
            caption = rules.normalize(title)
            if (caption == decree[4] and '《' + caption + '》' in decree[1]
                    and '国务院' in decree[1] and '现予公布' in decree[1]
                    and re.match(r'总理\s*\S', decree[2]) and re.match(date_pattern, decree[3])):
                found.append(('国务院', True))
        if len(lines) >= 6:
            caption = re.sub(r'^【文件传阅】|[（(]由[^()（）]+原发[）)]$', '', title).strip()
            caption = re.sub(r'^(?:此件为准|[（(]此件为准[）)])\s*', '', caption)
            heading_name = re.fullmatch(
                r'(澄川开发区澄川市星浦区[\u4e00-\u9fff]{4,28}防控领导小组)[（(]指挥部[）)]关于印发《[^》]+》的通知',
                re.sub(r'\s+', '', lines[0]))
            if (heading_name and re.sub(r'\s+', '', caption) == re.sub(r'\s+', '', lines[0])
                    and re.fullmatch(r'区属各单位[:：]', lines[1])
                    and re.match(date_pattern, lines[5])):
                closing = re.sub(r'\s+', '', ''.join(lines[3:5]))
                if re.fullmatch(re.escape(heading_name[1]) + r'[（(]指挥部[）)]办公室[（(]代章[）)]', closing):
                    found.append((heading_name[1].replace('澄川开发区澄川市星浦区', '澄川开发区、澄川市星浦区', 1)
                                  + '（指挥部）', True))
        if len(lines) >= 4 and re.fullmatch(r'20\d{2}-\d{2}-\d{2}\s+\d{2}:\d{2}\s+来源[:：]\s*新华社', lines[1]):
            caption = re.sub(r'^【文件传阅】|[（(]由[^()（）]+原发[）)]$', '', title).strip()
            if (re.sub(r'[\s:：，,]+', '', caption) == re.sub(r'[\s:：，,]+', '', lines[0])
                    and any(re.match(r'新华社[\u4e00-\u9fff]{2,12}\d{1,2}月\d{1,2}日电', line) for line in lines[2:5])):
                found.append(('新华社', True))
        bulletin = re.search(r'(20\d{2})(\d{2})(\d{2})每日舆情[（(]第(\d+)期[）)]', title)
        if bulletin and len(lines) >= 3 and lines[0] == '澄川开发区星浦区每日舆情':
            year, month, day, issue = bulletin.groups()
            byline = re.match(r'(星浦区委宣传部[（(]区委网信办[）)])\s*'
                              + year + rf'年0?{int(month)}月0?{int(day)}日', lines[2])
            if byline and re.match(year + rf'年第{issue}期(?:[（(]|$)', lines[1]):
                found.append((byline[1], True))
        if len(lines) >= 6 and re.search(r'国有资本.{0,18}优秀.{0,6}案例征集通知', title):
            call = re.fullmatch(r'(20\d{2})年度国有资本.{0,12}优秀案例征集通知', lines[0])
            if call and call[1] + '年度' in title and re.fullmatch(r'各会员单位[:：]', lines[1]):
                for index, line in enumerate(lines[2:9], 2):
                    if line == '一、主办单位' and index + 1 < len(lines):
                        host = lines[index+1]
                        if (re.fullmatch(r'[\u4e00-\u9fff]{3,25}协会', host)
                                and any(host in paragraph and '将组织开展' in paragraph for paragraph in lines[2:index])):
                            found.append((host, True))
        if len(lines) >= 4 and lines[1].endswith('领导小组办公室文件'):
            office = lines[0] + lines[1].removesuffix('文件')
            caption = re.sub(r'^【文件传阅】|[（(]由[^()（）]+原发[）)]$', '', title).strip()
            if (organization.fullmatch(office) and valid(office)
                    and re.fullmatch(r'[\u4e00-\u9fff]{2,18}发〔20\d{2}〕\s*\d+\s*号', lines[2])
                    and lines[3] == caption and caption.startswith('关于印发')):
                found.append((office, True))
        if len(lines) >= 6 and lines[0] == '会议纪要' and lines[2] == '澄川开发区':
            caption = clean_line(re.sub(r'^【文件传阅】|[（(]由[^()（）]+原发[）)]$', '', title))
            compact_caption = re.sub(r'\s+', '', caption)
            convenor = re.fullmatch(r'(澄川开发区星浦区([\u4e00-\u9fff]{4,35}领导小组))'
                                    r'(20\d{2})年第[一二三四五六七八九十0-9]+次全体会议纪要', compact_caption)
            if (convenor and re.sub(r'\s+', '', lines[4]) == compact_caption
                    and re.fullmatch(r'[\u4e00-\u9fff]{2,18}会纪〔' + convenor[3] + r'〕\s*\d+\s*号', lines[1])
                    and lines[3].startswith('澄川市星浦区' + convenor[2] + '办公')
                    and '主持召开澄川开发区、星浦区' + convenor[2] in lines[5]):
                found.append(('澄川开发区、星浦区' + convenor[2], True))
        if (len(lines) >= 4 and '倡议书' in title and lines[0] in rules.normalize(title)
                and re.fullmatch(r'各基层工会[:：]', lines[1])):
            unions = ('澄川开发区总工会', '澄川市星浦区总工会')
            if all(name in lines[-8:] for name in unions):
                found.extend((name, True) for name in unions)
        if len(lines) >= 3:
            dual_name = re.fullmatch(r'(中共(' + region + r'[\u4e00-\u9fff]{2,24}局)[（(]('
                                     + region + r'[\u4e00-\u9fff]{2,24}局)[）)]党组)关于.{2,75}的通知', lines[2])
            if (dual_name and lines[2] in title and dual_name[2] in lines[0] and dual_name[3] in lines[0]
                    and re.fullmatch(r'[\u4e00-\u9fff]{2,18}党组〔20\d{2}〕\s*\d+\s*号', lines[1])):
                found.append((dual_name[1], True))
            seal_notice = re.fullmatch(r'([\u4e00-\u9fff（）()]{5,55}集团有限公司)文件', lines[0])
            if (seal_notice and not rules.issuer_matches([seal_notice[1]])
                    and lines[1].endswith('关于党委章启用及废止的函')
                    and rules.normalize(lines[1]) in rules.normalize(title)
                    and any('中国共产党' + seal_notice[1] + '委员会' in line and '印章' in line
                            for line in lines[2:7])):
                found.append((seal_notice[1], True))
            health = re.fullmatch(r'([\u4e00-\u9fff]{2,18}疾病预防控制中心)[（(]([\u4e00-\u9fff]{2,18}卫生监督所)[）)]文件', lines[0])
            if (health and re.fullmatch(r'[\u4e00-\u9fff]{1,12}疾控报〔20\d{2}〕\s*\d+\s*号', lines[1])
                    and re.match(r'签发人[:：]', lines[2])
                    and rules.normalize(lines[0][:-2]) in rules.normalize(title)):
                found.append((health[1] + '（' + health[2] + '）', True))
            corporate_heading = re.fullmatch(r'([\u4e00-\u9fff]{5,55}集团有限公司)文件', lines[0])
            if (corporate_heading and not rules.issuer_matches([corporate_heading[1]])
                    and re.fullmatch(r'[\u4e00-\u9fff]{2,12}〔20\d{2}〕\s*\d+\s*号', lines[1])
                    and re.fullmatch(r'[\u4e00-\u9fff]{3,25}集团关于印发《[^》]{4,100}》的通知', lines[2])
                    and lines[2] in rules.normalize(title)):
                found.append((corporate_heading[1], True))
            order = re.fullmatch(r'([\u4e00-\u9fff]{2,20}(?:市|省|区)人民政府)令', lines[0])
            order_number = re.fullmatch(r'第\s*([0-9]{1,6})\s*号', lines[1])
            if (order and order_number and re.search(r'^《[^》]+》已经.{4,100}通过[，,]现予公布', lines[2])
                    and re.sub(r'\s+', '', lines[0] + lines[1]) in re.sub(r'\s+', '', title)):
                found.append((order[1], True))
        rectification_office = '区整改工作领导小组办公室'
        if re.search(r'涉整改工单情况周报|整改工作领导小组办公室.{2,35}人员调整的通知', title):
            heading_text = re.sub(r'\s+', '', ''.join(lines[:3]))
            if re.search(r'涉整改工单情况周报|整改工作领导小组办公室.{2,35}人员调整的通知', heading_text):
                for n in range(max(0, len(lines)-8), len(lines)):
                    if lines[n] == rectification_office and any(
                            re.match(date_pattern, nearby) for nearby in lines[max(0,n-1):n+4]):
                        found.append((rectification_office, True))
                        break
        if lines:
            park = re.match(r'^([\u4e00-\u9fff]{2,12}[（(][\u4e00-\u9fff]{2,12}[）)]产业园)管委会关于', lines[0])
            if park and re.sub(r'\s+', '', lines[0]) in re.sub(r'\s+', '', title):
                signature = park[1] + '管理委员会'
                if any(line == signature and re.match(date_pattern, following)
                       for line, following in zip(lines, lines[1:])):
                    found.append((signature, True))
        if (len(lines) >= 3 and '党校' in title and '工作分工' in title.replace('干部分工', '干部工作分工')
                and re.fullmatch(r'澄浦校〔20\d{2}〕\s*\d+\s*号', lines[0])
                and re.fullmatch(r'中共澄川开发区工委党校中共澄川市星浦区委党校关于调整.{2,45}工作分工的通知', lines[1])
                and '星浦区委党校办公室' in lines[-5:]):
            found.extend((name, True) for name in ('中共澄川开发区工委党校', '中共澄川市星浦区委党校'))
        if len(lines) >= 4 and lines[1] in rules.normalize(title):
            command = re.fullmatch(r'(澄川市星浦区澄川开发区)(“[^”]{2,30}”指挥部办公室)', re.sub(r'\s+', '', lines[0]))
            closing = lines[-8:]
            if command and any(
                    line == '星浦区' + command[2] and re.match(date_pattern, following)
                    for line, following in zip(closing, closing[1:])):
                found.append(('澄川市星浦区、澄川开发区' + command[2], True))
        if len(lines) >= 4 and re.search(r'任职|职务聘任|任免', title):
            bank = re.fullmatch(r'(中共)?(中国[\u4e00-\u9fff]{2,12}银行[\u4e00-\u9fff]{2,8}省分行)(委员会)?任免通知', lines[0])
            if (bank and bool(bank[1]) == bool(bank[3])
                    and re.fullmatch(r'[\u4e00-\u9fff]{2,8}任〔20\d{2}〕\s*\d+\s*号', lines[1])
                    and re.search(r'任职|职务聘任|任免', lines[2])):
                signed_name = ('中国共产党' + bank[2] + '委员会') if bank[1] else bank[2]
                if any(line == signed_name and re.match(date_pattern, next_line)
                       for line, next_line in zip(lines, lines[1:])):
                    found.append((signed_name, True))
                elif not bank[1]:
                    legal_name = bank[2].replace('银行', '银行股份有限公司', 1)
                    if (bank[2] + '办公室' in lines[-6:]
                            and any(line == legal_name and any(re.match(date_pattern, following)
                                                               for following in lines[n+1:n+3])
                                    for n, line in enumerate(lines))):
                        found.append((legal_name, True))
        rename_title = re.sub(r'^(?:【[^】]+】)+|[（(]由[^()（）]+原发[）)]$', '', title).strip()
        rename_title = re.sub(r'[（(][^()（）]{1,25}〔20\d{2}〕\d+号[）)]$', '', rename_title)
        rename_title = re.sub(r'\s+', '', rename_title).replace('（', '(').replace('）', ')')
        company = r'[\u4e00-\u9fff()]{4,55}有限公司'
        rename = re.fullmatch(r'(?:关于(' + company + r')|(' + company + r')关于)更名为'
                              + company + r'(?:并启用公章)?的(?:公告|函)', rename_title)
        company_notice = re.fullmatch(r'(' + company + r')(?:更名公告|关于启用公章的函)', rename_title)
        if (rename or company_notice) and any(re.sub(r'\s+', '', line).replace('（', '(').replace('）', ')') == rename_title
                          for line in lines[:4]):
            previous_name = company_notice[1] if company_notice else rename[1] or rename[2]
            signed = any(line == previous_name and n + 1 < len(lines) and re.match(date_pattern, lines[n+1])
                         for n, line in enumerate(lines))
            if not rules.issuer_matches([previous_name]) and (signed or (rename and rename[2])):
                found.append((previous_name, True))
        if len(lines) >= 3 and (district_report := re.fullmatch(
                r'(?:关于)?(?:20\d{2}年)?\d{1,2}月份?([\u4e00-\u9fff]{2,12}?区).{1,40}工作情况的通报',
                re.sub(r'\s+', '', lines[0]))):
            opening = re.fullmatch(r'(区[\u4e00-\u9fff]{2,20}局)对全区[^。]{4,200}[，,]现将本月[^。]{2,80}情况通报如下[:：]', lines[2])
            if opening and re.fullmatch(r'区属各有关单位[:：]', lines[1]):
                name = district_report[1] + opening[1][1:]
                if organization.fullmatch(name) and valid(name):
                    found.append((name, True))
        for n, line in enumerate(lines[:16]):
            misplaced = re.fullmatch(r'((?:中共|中国共产党|共青团)?' + region + r')文件([\u4e00-\u9fff]{1,30}(?:办公室|委员会|局|厅))', line)
            if misplaced:
                corrected = misplaced[1] + misplaced[2]
                if corrected in lines[-16:] and organization.fullmatch(corrected) and valid(corrected):
                    # Correct a red-heading layout marker only when the
                    # independently extracted closing signature confirms it.
                    lines[n] = corrected
        relay_lines = lines[:1]
        if lines and re.fullmatch(r'【[\d\s月日-]{2,20}】\s*关于.{2,100}的通知', lines[0]):
            relay_lines = lines[1:2]
        if relay_lines:
            relay = re.match(
                r'^【([^】]{2,40}?)(?:通过(?:合政通|微信)(?:转发来|发来)(?:附表|附件|材料|访谈提纲|工作要求|要求|通知|文)(?:并要求)?'
                r'|通过合政通通知|来文并要求)】\s*\S', relay_lines[0])
            if relay and not re.search(r'(?:转发|发来)[^。]{0,20}】\s*(?:接|收到)[^。]{2,30}(?:通知|来文)', relay_lines[0]):
                matches = rules.issuer_matches([relay[1]])
                if len(matches) == 1 and matches[0][0] == 'EXTERNAL':
                    found.append((matches[0][1]['name'], True))
        for line in lines[:6]:
            if (title.strip() == '示例企业事项反馈表'
                    and '《澄川融资租赁协同工作机制》' in line
                    and '联盟秘书处现向各单位征集' in line
                    and any('联盟将统一梳理汇总相关诉求议题' in paragraph for paragraph in lines[:8])):
                found.append(('联盟秘书处', True))
            if '审计资料需求清单' in title:
                audit_sender = re.match(r'^【(区国资局)转发来附表称】\s*接省审计厅专项审计通知'
                                        r'|^\s*(?:[（(]二次办理[）)]\s*)?(省审计厅)紧急通知[，,]\s*要求补充提交相关材料', line)
                if audit_sender:
                    matches = rules.issuer_matches([audit_sender[1] or audit_sender[2]])
                    if len(matches) == 1 and matches[0][0] == 'EXTERNAL':
                        found.append((matches[0][1]['name'], True))
                    elif audit_sender[2] and not matches:
                        found.append((audit_sender[2], True))
            if re.search(r'征集.{0,35}发展简讯、要闻|报送审计相关材料|摸查全省国有企业', title):
                relay_agency = re.search(r'^(?:集团最近收到了(区国资局)发来的关于征集'
                                         r'|(?:您好[。！!]\s*)?(区国资局)来文称[，,]\s*接市国资委通知'
                                         r'|(国资局)合政通转来通知.{0,35}接省国资委通知)', line)
                if relay_agency:
                    agency = next(name for name in relay_agency.groups() if name)
                    if agency == '国资局' and '报给区国资局' in line:
                        agency = '区国资局'
                    matches = rules.issuer_matches([agency])
                    if len(matches) == 1 and matches[0][0] == 'EXTERNAL':
                        found.append((matches[0][1]['name'], True))
            if (title.strip() == '示例年报资料报送'
                    and re.match(r'^接统计局通知[，,]\s*将进行20\d{2}年年报资料上报', line)
                    and all(any(form in paragraph for paragraph in lines)
                            for form in ('调查单位基本情况', '从业人员及工资总额', '第五次全国经济普查数据采集系统'))):
                found.append(('统计局', True))
            incoming = re.match(r'^(?:现|近日)?收到(.{2,70}?)(?:发来|发送|发出)的', line)
            if incoming:
                name = incoming.group(1)
                if organization.fullmatch(name) and valid(name):
                    matches = rules.issuer_matches([name])
                    found.append((matches[0][1]['name'] if len(matches) == 1 else name, True))
        for n, line in enumerate(lines[:16]):
            following_title = any(re.match(r'^(?:关于|通知|通告|公告|函|会议纪要|工作简报|倡议书|感谢信$)', following)
                                  for following in lines[n+1:n+5])
            participant = False
            for previous in reversed(lines[max(0,n-8):n]):
                if re.match(r'^(?:主办|承办|协办|指导|支持|参会|出席)(?:单位|机构)\s*[:：]', previous):
                    participant = True
                    break
                if not organization.fullmatch(previous):
                    break
            heading(line, standalone_joint=following_title, allow_bare=not participant)
        for name, imprint in split_dated_issuers(lines, organization, valid, date_pattern):
            if imprint:
                inline_imprints.append((name, True))
            else:
                found.append((name, True))
        meeting_code = re.search(r'(示例会议纪要\s*[〔\[]20\d{2}[〕\]]\s*\d+\s*号)', title)
        for n,line in enumerate(lines):
            if n >= len(lines) - 8:
                office = re.fullmatch(r'(' + region + r'审计局派驻区管企业)\s*(审计专员办事处)',
                                      ''.join(lines[n:n+2]))
                if office and n + 2 < len(lines) and re.match(date_pattern, lines[n+2]):
                    found.append((''.join(office.groups()), True))
            filing = re.fullmatch(r'(区政府办)会务科\s*办文编号[:：]\s*(示例会议纪要\s*[〔\[]20\d{2}[〕\]]\s*\d+\s*号)', line)
            if (meeting_code and filing and rules.normalize(re.sub(r'\s+', '', meeting_code[1]))
                    == rules.normalize(re.sub(r'\s+', '', filing[2]))):
                registered('区政府办公室', signature=True)
            secretariat = re.fullmatch(
                r'([\u4e00-\u9fff]{4,45}人民政府办公室)秘书科\s*20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日印发', line)
            if secretariat and re.search(r'会议纪要|会的纪要|会纪〔', title):
                registered(secretariat[1], signature=True)
            inline_issuer = dated_issuer_line(line, organization.pattern)
            if inline_issuer and valid(inline_issuer):
                if line.endswith('印发'):
                    inline_imprints.append((inline_issuer, True))
                else:
                    registered(inline_issuer, signature=True)
                    found.append((inline_issuer, True))
            explicit=re.match(r'(?:发文单位|发文机关|文件落款|落款单位)\s*[:：]\s*(.+)',line)
            name=explicit.group(1) if explicit else line
            signed = explicit or re.search(date_pattern, ''.join(lines[n+1:n+5]))
            if signed:
                registered(name, signature=True)
            museum_invitation = (
                '邀请函' in title and lines[0] == '邀请函'
                and re.fullmatch(r'澄川[\u4e00-\u9fff]{2,18}博物馆', name)
                and n >= len(lines) - 8 and n + 1 < len(lines)
                and re.match(date_pattern, lines[n+1])
                and any(re.search(r'现诚邀|诚挚邀请', paragraph) for paragraph in lines[1:n]))
            inspection_notice = (
                lines[0] == '巡察公告' and n == len(lines) - 2
                and re.fullmatch(region + r'委机动巡察第[一二三四五六七八九十0-9]+组', name)
                and re.match(date_pattern, lines[n+1]))
            if museum_invitation or inspection_notice or (organization.fullmatch(name) and valid(name) and signed):
                found.append((name,True))
            elif signed:
                parts = [match.group() for match in joint_signature.finditer(name)]
                if len(parts) > 1 and ''.join(parts) == name and all(valid(part) for part in parts):
                    found.extend((part, True) for part in parts)
        found[body_start:] = prefer_signed_office(found[body_start:], lines, region, date_pattern)
        found.extend(abbreviated_party_signatures(lines, date_pattern, include_imprints=not found[body_start:]))
        if (not found[body_start:] and '专题研讨' in title and len(lines) >= 3
                and re.sub(r'\s+', '', lines[0]) == re.sub(r'\s+', '', re.sub(r'^【公告】', '', title))
                and re.match(r'编者按[:：]', lines[1])):
            for line in lines[-5:]:
                imprint = re.fullmatch(r'([\u4e00-\u9fff]{4,45}联盟)秘书处\s*20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日印发', line)
                if imprint and imprint[1] in lines[1]:
                    found.append((imprint[1], True))
        if (not found[body_start:] and re.search(r'[【（(]工作通报\d{0,3}[】）)].*会议(?:上)?的讲话|[【（(]工作通报\d{0,3}[】）)].*上的讲话', title)
                and any(re.match(r'分送[:：]', line) for line in lines[-5:-1])):
            imprint = re.fullmatch(r'((?:中共)?[\u4e00-\u9fff]{4,45}(?:委|工委)办公室)综合[处科]印发', lines[-1])
            if imprint:
                registered(imprint[1], signature=True)
                if not found[body_start:] and organization.fullmatch(imprint[1]) and valid(imprint[1]):
                    found.append((imprint[1], True))
        if (not found[body_start:] and '会议纪要' in title and len(lines) >= 3
                and re.match(r'分送[:：]', lines[-3])
                and re.fullmatch(r'20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日印发', lines[-1])):
            imprint = re.fullmatch(r'((?:中共)?[\u4e00-\u9fff]{4,45}委办公室)文电法规[处科]', lines[-2])
            if imprint:
                registered(imprint[1], signature=True)
        if (not found[body_start:] and re.search(r'【星浦督查〔20\d{2}〕第\d+期】', title)
                and lines and '工作要点进展情况专报' in lines[0]
                and any(re.search(r'开发区党政办对.{5,150}进行跟踪督办', line) for line in lines[1:4])):
            for n in range(max(0, len(lines)-8), len(lines)-1):
                if (lines[n] == '开发区党政办、区委办督查督办科'
                        and re.fullmatch(r'20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日印发', lines[n+1])):
                    found.append((lines[n], True))
        if not found[body_start:]:
            found.extend(inline_imprints)
    # A long special-task office may use its short imprint on later pages.
    # Collapse only the same jurisdiction's uniquely identified full office;
    # multiple complete offices must retain their separate identities.
    def scope_and_core(name):
        match = re.fullmatch(r'(中共|中国共产党)?(' + region + r')(.+)', name)
        if not match:
            return None
        scope = match[2]
        if '澄川开发区' in scope and '星浦区' in scope:
            scope = '澄川开发区星浦区'
        return (match[1] or '', scope), match[3]
    full_offices = {}
    for name, _ in found:
        parts = scope_and_core(name)
        if parts and re.fullmatch(long_office, name) and parts[1].endswith('整改工作领导小组办公室'):
            full_offices.setdefault(parts[0], {}).setdefault(parts[1], name)
    normalized = []
    for name, signed in found:
        parts = scope_and_core(name)
        choices = full_offices.get(parts[0], {}) if parts else {}
        if len(choices) == 1 and (parts[1] == '整改工作领导小组办公室' or parts[1] in choices):
            name = next(iter(choices.values()))
        normalized.append((PUBLIC_ISSUER_ALIASES.get(name, name), signed))
    return normalized


def _corporate_evidence(rules,title,bodies):
    found={}
    def match_name(name):
        name=_without_markdown_emphasis(name)
        name=re.sub(r'^[#*\s]+','',name).strip()
        name=re.sub(r'(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])','',name)
        name=re.sub(r'^中共','',name)
        for category,record in rules.records:
            if category not in {'SELF','GROUP'}:continue
            match=re.match(record['issuer_name_pattern'],name)
            if match and re.fullmatch(r'(?:党委|党支部|纪委|纪律检查委员会|工会委员会|工会|委员会|办公室)*',name[match.end():]):
                return category,record
    clean=rules.normalize(_without_markdown_emphasis(title))
    clean=re.sub(r'^(?:【(?:公告|通知|传阅|征求意见|意见征求)】\s*)+', '', clean)
    title_head=re.split(r'关于|文件|通知|公告',clean,maxsplit=1)[0]
    if title_head!=clean:
        hit=match_name(title_head)
        if hit:found[hit[1]['id']]=hit
    # A company named as the owner of a board resolution or management
    # document is the source; a company merely mentioned as a counterparty is not.
    document_suffix=r'(?:第[一二三四五六七八九十百0-9]+届)?(?:第[一二三四五六七八九十百0-9]+次)?(?:董事会|监事会|办公会|发文呈批表|专题会(?:会议|议)?纪要|风控联席会议纪要|周例会会议纪要|业务情况报告|工作报告|工会费用支出单|工会事项呈批表|(?:工会委员会)?消费帮扶数据统计|通讯录|(?:中层管理人员)?岗位竞聘公告|招聘公告)'
    def document_heading(line):
        line=_without_markdown_emphasis(line)
        line=re.sub(r'^[#*\s]+','',line).strip()
        for category,record in rules.records:
            if category not in {'SELF','GROUP'}:continue
            match=re.match(record['issuer_name_pattern'],line)
            if match and (re.match(document_suffix,line[match.end():].lstrip())
                          or re.fullmatch(r'会议通知', line[match.end():].strip())
                          or re.fullmatch(OWN_FORM_CAPTION, line[match.end():].strip())
                          or re.fullmatch(OWN_POLICY_CAPTION, line[match.end():].strip())):
                found[record['id']]=(category,record)
    document_heading(clean)
    policy_title = re.sub(r'(?:[（(]由[^()（）\n]{1,60}原发[）)]\s*)+$', '', clean).strip()
    policies = [policy_title]
    if policy_title == '示例年度任务清单':
        owner = match_name('示例乙集团有限公司')
        if (owner and owner[0] == 'GROUP'
                and any(re.match(r'\s*根据集团纪检要求[，,][^。\n]{0,60}提供知识产权证券化2\.0产品运营情况', body)
                        for body in bodies)):
            for document in bodies:
                heading = re.sub(r'[\s#*]+', '', ''.join(_document_header_lines(document)[:2]))
                if (heading == '示例年度业务统计安排'
                        and re.search(r'公司于20\d{2}年\d{1,2}示例发行项目的申请材料', document)
                        and '示例单位业务登记安排' in document
                        and re.search(r'公司发行的生物医药知识产权资产证券化产品由控股券商澄开证券作为主承销商[，,]'
                                      r'下属全资企业澄川星达融资租赁公司作为发行主体', document)):
                    found[owner[1]['id']] = owner
    if re.fullmatch(r'(?:【\d{1,2}月\d{1,2}日】\s*)?关于配合提供XC调阅资料的通知', policy_title, re.I):
        owner = match_name('示例乙集团有限公司')
        if owner and owner[0] == 'GROUP' and any(
                re.match(r'\s*各企业[:：]\s*接XC通知[，,]\s*我司需提供20\d{2}年以来集团及下属单位[（(]含澄开[）)]', body, re.I)
                and re.search(r'请各企业认真梳理[，,]\s*如实反馈[^。\n]{0,100}反馈至集团战略发展中心', body)
                for body in bodies):
            found[owner[1]['id']] = owner
    if policy_title == '集团风控中心关于更新《业务类项目风险管控呈批表》的通知':
        for body in bodies:
            opening = body.split('<', 1)[0]
            quotation = re.search(r'(?:^|\n)\s*附[:：]\s*([\u4e00-\u9fff]{4,45}有限公司)风控中心通知原文[:：]', opening)
            if not quotation:
                continue
            owner = match_name(quotation[1])
            quoted_body = opening[quotation.end():]
            if (owner and owner[0] == 'GROUP'
                    and re.match(r'\s*各企业[:：]', quoted_body)
                    and '风控中心更新了项目报备呈批表模板' in quoted_body
                    and re.search(r'附件[:：]\s*业务类项目风险管控呈批表[（(](20\d{2})年版[）)]'
                                  r'\s*集团风险控制中心\s*\1年\d{1,2}月\d{1,2}日', quoted_body)):
                found[owner[1]['id']] = owner
    party_plan = re.fullmatch(r'关于征求《([^》]{8,100}行动计划\(征求意见稿\))》意见的函', policy_title)
    if party_plan:
        expected_caption = re.sub(r'\s+', '', policy_title)
        for body in bodies:
            lines = [unicodedata.normalize('NFKC', line.strip('#* ')) for line in body.splitlines()
                     if line.strip() and not re.match(r'\s*(?:!\[|<|https?://)', line)]
            if (len(lines) < 5 or re.sub(r'\s+', '', lines[0]) != expected_caption
                    or not re.fullmatch(r'各党\(总\)支部、各部门、各企业[:：]', lines[1])
                    or not any('起草了《' in line and '现征求贵单位意见' in line and '通过OA反馈我部' in line
                               for line in lines[2:5])):
                continue
            for index, line in enumerate(lines[-8:], max(0, len(lines)-8)):
                if not line.endswith('党群工作部'):
                    continue
                owner_name = line.removesuffix('党群工作部')
                owner = match_name(owner_name)
                if (owner and owner[0] == 'GROUP' and party_plan[1].startswith(owner_name)
                        and any(re.fullmatch(r'20\d{2}年\d{1,2}月\d{1,2}日', tail) for tail in lines[index+1:index+5])):
                    found[owner[1]['id']] = owner
    if re.fullmatch(r'(?:[【\[]\d{1,2}月\d{1,2}日[】\]]\s*)?关于收集示例部门业务材料的通知'
                    r'(?:\s*\(由[^()]{1,30}\([^()]{1,20}\)原发\))?', policy_title):
        owner = match_name('示例乙集团有限公司')
        if owner and owner[0] == 'GROUP':
            for body in bodies:
                request = body.split('<', 1)[0]
                meeting = re.search(r'根据(20\d{2}年\d{1,2}月\d{1,2}日)第(\d{1,2})届金交会筹备部署会议的指示', request)
                if (meeting and re.match(r'\s*各相关部门和企业[:：]', request)
                        and '现向大家征集最新宣传材料' in request
                        and '报送有关材料至集团办公室' in request
                        and any(re.search(r'^##\s*第\s*' + meeting[2] + r'\s*届金交会\s*筹备部署会议\s*$', document, re.M)
                                and re.search(r'^' + meeting[1] + r'\s*$', document, re.M)
                                and 'contact@example.invalid' in document.splitlines()[-12:]
                                and 'www.example.invalid' in document.splitlines()[:8] for document in bodies)):
                    found[owner[1]['id']] = owner
    if policy_title == '示例企业服务材料':
        owner = match_name('星达金服')
        if (owner and owner[0] == 'GROUP'
                and any(re.match(r'\s*根据金服通知[，,]', body)
                        and '金服拟制定走访服务、促成企业融资' in body
                        and re.search(r'请收集20\d{2}年走访服务、促成企业融资', body)
                        for body in bodies)
                and any(re.search(r'^\|\s*星达金服及下属企业走访服务区内企业佐证材料汇总表\s*\|', body, re.M)
                        for body in bodies)):
            found[owner[1]['id']] = owner
    responsibility_draft = re.fullmatch(r'([\u4e00-\u9fff]{4,45}有限公司)权责清单\s*[-—]\s*征求意见', policy_title)
    if responsibility_draft:
        owner = match_name(responsibility_draft[1])
        if owner and owner[0] == 'GROUP':
            short_name = re.escape(owner[1]['name'])
            draft_title = '《' + responsibility_draft[1] + '权责清单'
            for body in bodies:
                opening = body.split('<', 1)[0]
                if (re.match(r'\s*各企业[:：]', opening) and draft_title in opening
                        and '现征求各企业意见' in opening
                        and re.search(short_name + r'(?:集团)?修订了' + short_name + r'(?:集团)?权责清单', opening)
                        and re.search(r'通过\s*OA\s*反馈至' + short_name, opening)):
                    found[owner[1]['id']] = owner
    if policy_title == '关于提交材料的通知':
        owner = match_name('星达金服')
        if (owner and owner[0] == 'GROUP'
                and any(re.match(r'\s*附件有金服发来的材料提交要求[，,]需在今天下午', body) for body in bodies)
                and any(re.search(r'融资担保[、，,]融资租赁[、，,]小额贷款台账', body) for body in bodies)):
            found[owner[1]['id']] = owner
    investment = re.fullmatch(r'关于就《(关于.{2,70}投资的指引)》征求意见的通知(?:\([^()]{2,45}\))?', policy_title)
    if investment:
        owner = match_name('示例乙集团有限公司')
        if (owner and owner[0] == 'GROUP'
                and any('投资与资本运营部会同风险控制中心研究修订了《' + investment[1] + '》'
                        in unicodedata.normalize('NFKC', body) and '征求各企业意见' in body for body in bodies)
                and any(unicodedata.normalize('NFKC', lines[0].strip('#* ')) == investment[1]
                        and '投资与资本运营部、风险控制中心' in body.splitlines()[-10:]
                        and any('示例国资监管工作资料' in line for line in lines)
                        for body in bodies if (lines := _document_header_lines(body)))):
            found[owner[1]['id']] = owner
    revision_notice = re.fullmatch(r'修订《([^》]{2,40}管理制度)》征求意见', policy_title)
    if revision_notice:
        for body in bodies:
            request = body.split('<', 1)[0]
            revision = re.search(r'我部对《([^》]+)' + re.escape(revision_notice[1]) + r'》进行了修订', request)
            if not revision or '现征求各部门、各企业意见' not in request:
                continue
            owner = match_name(revision[1])
            if owner and owner[0] == 'GROUP' and any(
                    re.sub(r'[\s#*]+', '', ''.join(_document_header_lines(document)[:2]))
                    == revision[1] + revision_notice[1] for document in bodies):
                found[owner[1]['id']] = owner
    quoted_draft = re.fullmatch(r'《([^《》]+)》(?:[（(]征求意见稿[）)]|征求意见稿)', policy_title)
    if quoted_draft:
        policies.append(quoted_draft[1])
    if re.match(r'^(?:关于)?征求', policy_title):
        policies.extend(re.findall(r'《+([^《》]+)》+', policy_title))
    if re.search(r'征求意见的协同', policy_title):
        drafts = [re.sub(r'[\s#*《》]+', '', ''.join(_document_header_lines(body)[:2])) for body in bodies]
        for category, record in rules.records:
            if category != 'GROUP':
                continue
            owner = r'(?:' + record['issuer_name_pattern'] + r'|澄川' + re.escape(record['name']) + r'集团有限公司)'
            policy = owner + r'[^。\n]{2,45}项目准入(?:机制实施方案|管理机制)'
            if not re.search(policy, policy_title) or not any(re.match(policy, draft) for draft in drafts):
                continue
            if any(re.search(r'现(?:向[^。\n]{2,20})?征求[^。\n]{0,25}意见', body)
                   and re.search(r'通过\s*OA[^。\n]{0,30}(?:反馈|提交)[^。\n]{0,30}至', body)
                   and re.search(r'(?:^|[\s。])' + re.escape(record['name']) + r'[\u4e00-\u9fff]{2,4}\s*$', body.split('<', 1)[0])
                   for body in bodies):
                found[record['id']] = (category, record)
    for policy in policies:
        for category, record in rules.records:
            if category not in {'SELF', 'GROUP'}:
                continue
            owner = re.match(record['issuer_name_pattern'], policy)
            if owner and re.fullmatch(
                    r'[\u4e00-\u9fff、]{0,35}(?:管理办法|管理制度|管理规定|实施办法|实施细则|操作规程|工作指引)(?:[（(][^()（）\n]{1,30}[）)])*',
                    policy[owner.end():].strip()):
                found[record['id']] = (category, record)
    for body in bodies:
        body=_without_markdown_emphasis(body)
        lines=[line.strip()for line in body.splitlines()if line.strip() and not re.match(r'\s*(?:!\[|<|https?://)',line)]
        historical_group = '中共澄川开发区金融控股集团有限公司'
        if (len(lines) >= 6 and lines[0].lstrip('# ') == historical_group + '纪律检查委员会文件'
                and re.sub(r'\s+', '', lines[1].lstrip('# ')) == re.sub(r'\s+', '', policy_title)
                and re.fullmatch(r'关于.{2,65}的通知', policy_title)
                and re.fullmatch(r'各企业[:：]', lines[2])):
            closing = lines[-8:]
            if (any(first == historical_group and second == '纪律检查委员会'
                    and re.fullmatch(r'20\d{2}年\d{1,2}月\d{1,2}日', date)
                    for first, second, date in zip(closing, closing[1:], closing[2:]))
                    and (owner := match_name('示例乙集团有限公司')) and owner[0] == 'GROUP'):
                found[owner[1]['id']] = owner
        assessment = re.fullmatch(r'关于(.{4,70}有限公司)下属企业(20\d{2})年度考核办法的通知',
                                  re.sub(r'\s+', '', policy_title))
        if assessment and (owner := match_name(assessment[1])) and owner[0] == 'GROUP':
            opening = re.sub(r'\s+', '', ''.join(lines[:6]))
            if (opening.startswith(re.sub(r'\s+', '', policy_title) + '各企业')
                    and re.search(re.escape(assessment[1]) + r'(?:[（(]以下简称[^()（）]{2,35}[）)])?下属企业'
                                  + assessment[2] + r'年度考核工作按以下办法实施', opening)):
                found[owner[1]['id']] = owner
        for line in lines[:12]:document_heading(line)
        # A standalone registered company letterhead immediately followed by
        # a formal heading identifies the issuing body. Contract counterparties,
        # quoted institutions and OA forwarding names do not meet this shape.
        if lines and (meeting := re.fullmatch(
                r'一、会议名称[:：]\s*(财务资金中心20\d{2}年[1-4]季度工作研讨会)', lines[0])):
            if (meeting[1] in clean and any('地点' in line and '集团公司' in line for line in lines[:6])
                    and any('示例财务部报送集团统计材料' in line for line in lines[:12])):
                for line in lines[-6:]:
                    owner = match_name(line)
                    if owner and owner[0] == 'GROUP':
                        found[owner[1]['id']] = owner
        for n, line in enumerate(lines[:12]):
            hit = match_name(line)
            if not hit and n == 0:
                party_letterhead = re.fullmatch(r'#*\s*(中共.+纪律检查委员会)文件', line)
                if party_letterhead:
                    hit = match_name(party_letterhead[1])
            following = re.sub(r'^[#*\s]+', '', ''.join(lines[n+1:n+3]))
            first_following = re.sub(r'^[#*\s]+', '', lines[n+1]) if n+1 < len(lines) else ''
            policy_caption = bool(re.fullmatch(OWN_POLICY_CAPTION, first_following))
            preceding = ''.join(lines[max(0,n-2):n])
            if hit and (policy_caption or re.fullmatch(OWN_FORM_CAPTION, first_following) or re.match(r'关于|通知|通告|公告|函|文件|发文呈批表|内部事项呈批表|采购申请表|印鉴使用申请表|营业执照借用申请表|立项申请书|董事会议题申请书', following)) and not re.search(r'引用|参考|附件|模板|抄送|收文', preceding):
                found[hit[1]['id']] = hit
        if len(lines) >= 3:
            header, number, caption = (re.sub(r'^[#*\s]+', '', line) for line in lines[:3])
            historical_board = re.fullmatch(r'开发区金控董事会决议\s*(\[20\d{2}\]\d+号)(?:\s*[-—].+)?', clean)
            historical_name = '澄川开发区金融控股集团有限公司'
            if (historical_board and header == historical_name + '董事会决议'
                    and historical_board[1] == re.sub(r'\s+', '', number)
                    and caption.startswith(historical_name)
                    and (owner := match_name('示例乙集团有限公司')) and owner[0] == 'GROUP'):
                found[owner[1]['id']] = owner
            meeting = re.fullmatch(r'总经理办公会纪要(〔20\d{2}〕\d+号)', re.sub(r'\s+', '', clean))
            meeting_header = re.fullmatch(r'(.{4,50})总经理办公会会议纪要', re.sub(r'\s+', '', header))
            if (meeting and meeting_header and meeting[1] == re.sub(r'\s+', '', number)
                    and (owner := match_name(meeting_header[1])) and owner[0] == 'SELF'
                    and re.search(r'总经理在公司主持召开总经理办公会', caption)):
                found[owner[1]['id']] = owner
            own_pattern = rules.spec['mappings']['self_organization']['issuer_name_pattern']
            departmental_mail = re.fullmatch(r'(' + own_pattern + r')[\u4e00-\u9fff]{2,12}条线电子邮件', header)
            if (departmental_mail and (hit := match_name(departmental_mail[1]))
                    and hit[0] == 'SELF'
                    and re.fullmatch(r'〔20\d{2}〕\s*\d+\s*号', number)
                    and re.fullmatch(r'关于(?:印发|发布)《[^》]{2,80}》的通知', caption)):
                found[hit[1]['id']] = hit
        for n,line in enumerate(lines):
            explicit=re.match(r'(?:发文单位|发文机关|文件落款|落款单位)\s*[:：]\s*(.+)',line)
            hit=match_name(explicit.group(1) if explicit else line)
            formal_closing = notice_closing_signature(lines, n)
            group_finance_notice = (n >= max(0, len(lines)-8) and len(lines) >= 4
                and re.fullmatch(r'关于.{2,100}(?:预算|财务风险|财务资金中心|财务决算).{2,80}的通知',
                                 re.sub(r'[#\s]+', '', lines[0]))
                and re.fullmatch(r'(?:各部门[、，,])?各企业[:：]', lines[1].lstrip('# '))
                and (re.search(r'现就.{4,100}通知如下', ''.join(lines[2:6]))
                     or ('财务风险预警指标' in lines[0] and n + 2 < len(lines)
                         and match_name(lines[n+2]))))
            date_after = re.match(r'^(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月', ''.join(lines[n+1:n+3]))
            consultation = re.fullmatch(r'《([^》]+)》征求意见(?:[（(]由[^()（）]+原发[）)])*', clean)
            if (hit and hit[0] == 'GROUP' and consultation and n == len(lines) - 2
                    and re.fullmatch(r'20\d{2}\s*年\s*[Xx]\s*月\s*[Xx]\s*日', lines[n+1])
                    and any(re.sub(r'[\s#*“”"]', '', ''.join(lines[:count]))
                            == re.sub(r'[\s“”"]', '', consultation[1]) for count in (1, 2))
                    and any('报送至集团' in paragraph for paragraph in lines[2:n])):
                found[hit[1]['id']] = hit
            date_before = (formal_closing and n > 0 and re.fullmatch(
                r'(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?', lines[n-1]))
            if not hit and ((formal_closing or group_finance_notice) and date_after or date_before):
                # A dated formal sign-off can omit the registered legal suffix.
                short_name = re.sub(r'^[#*\s]+', '', line).strip()
                candidates = {
                    candidate[1]['id']: candidate
                    for suffix in ('集团有限公司', '有限公司')
                    if len(short_name) >= 6 and (candidate := match_name(short_name + suffix))
                }
                if len(candidates) == 1:
                    hit = next(iter(candidates.values()))
            if hit and (explicit or formal_closing or re.search(r'(?:(?:19|20)\d{2}\s*(?:年|[-/.])\s*\d{1,2}\s*(?:月|[-/.])|[二〇零一三四五六七八九]{4}\s*年)',''.join(lines[n+1:n+5]))):
                found[hit[1]['id']]=hit
    return list(found.values())


def _group_personnel_dispatch(rules, title, documents):
    if not re.search(r'职务任免|任免通知', title) or len(documents) < 2:
        return []
    names = []
    for document in documents:
        lines = [re.sub(r'^[#*\s]+', '', line) for line in _document_header_lines(document)[:3]]
        if len(lines) != 3:
            return []
        header, number, caption = lines
        hit = rules.primary_group_code(number)
        if (not hit or not re.fullmatch(r'(?:' + hit[1]['issuer_name_pattern'] + r')文件', header)
                or not re.fullmatch(r'关于.{2,60}(?:任免|任职|免职|兼任职务)的通知', caption)):
            return []
        names.append(hit[1]['name'])
    return list(dict.fromkeys(names))


def _own_request_body(title, bodies):
    if re.search(r'文件传阅|转发|传阅|由[^()（）]+原发|关于(?:印发|发布|实施)', title):
        return False
    for body in bodies:
        opening = body.split('<p', 1)[0][:1600]
        if re.match(r'\s*(?:引用|参考|附件|模板|转发)', opening):
            continue
        if re.search(r'(?:^|\n)\s*(?:各企业|各单位|各子公司|各下属企业)\s*[:：，,]', opening):
            continue
        if (re.search(r'妥否\s*[，,。]?\s*(?:请|呈)(?:领导)?(?:批示|审批)|请领导(?:审核|审批|批示|审阅)|经(?:公司|分管)?领导(?:审核|审批).{0,60}(?:报送|提交|通过OA|发至)', opening)
                and (re.search(r'报送|上报|提供|申请|支付|提交|返还|审批|发至|发送|回复|确认', opening)
                     or (re.fullmatch(r'业务[一二三四五六七八九十\d]+部.{0,30}(?:风险排查|防控|检查|工作).{0,20}(?:清单|报告|台账)', title)
                         and title in opening))):
            return True
        if (re.search(r'申请|请示', title)
                and re.search(r'(?:^|\n)\s*各位领导\s*[:：]', opening)
                and re.search(r'现申请[^。\n]{0,160}请(?:领导)?审批', opening)):
            return True
    return False


def _unknown_body_owner(rules, bodies):
    """An unfamiliar formal letterhead cannot be assumed to be this company."""
    owner = re.compile(r'(?:[\u4e00-\u9fff]{2,60}(?:有限公司|集团|公司)|(?:国务院|国家|(?:中共)?[\u4e00-\u9fff]{2,14}(?:省|市|自治区|自治州|县|区))[\u4e00-\u9fff]{0,35}(?:人民政府|委员会|办公室|局|厅))')
    for body in bodies:
        lines = [re.sub(r'^[#*\s]+', '', _without_markdown_emphasis(line)).strip()
                 for line in _document_header_lines(body)]
        for n, line in enumerate(lines):
            line = re.sub(r'(?<=[\u4e00-\u9fff])[^\S\r\n]+(?=[\u4e00-\u9fff])', '', line)
            if n and re.fullmatch(r'(?:客户名称|客户|承租人|借款人|担保人|合作企业|交易对手|甲方|乙方)\s*[:：]?', lines[n-1]):
                continue
            if re.match(r'根据|按照|依据|引用|参考|附件|模板|转发|我司|本公司|因|拟|请|报送|提供', line):
                continue
            if not owner.fullmatch(line):
                continue
            if any(category == 'SELF' for category, _ in rules.issuer_matches([line])):
                continue
            following = ''.join(lines[n+1:n+3])
            if n <= 2 or re.match(r'关于|.*(?:申请表|呈批表|请示|报告)$', following):
                return True
    return False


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
            for category, record in rules.records:
                if category != 'SELF':
                    continue
                issuer = '(?:' + record['issuer_name_pattern'] + r')(?:党委|党支部|工会委员会|工会|办公室)*'
                if (re.fullmatch(issuer + form, line)
                        or (re.fullmatch(issuer, line) and n+1 < len(lines) and re.fullmatch(form, lines[n+1]))):
                    return True
    return False


def _project_application_body(title, bodies):
    if re.search(r'文件传阅|转发|传阅|由[^()（）]+原发', title) or not re.search(r'(?:直接租赁|直租|售后回租)项目$', title.strip()):
        return False
    return any(not re.match(r'\s*(?:引用|参考|附件|模板|转发)', body) and all(re.search(pattern, body[:3000]) for pattern in (
        r'项目名称\s*[:：]', r'(?:主办|经办)项目经理\s*[:：]', r'承租人\s*[:：]', r'授信(?:金额|额度)\s*[:：]')) for body in bodies)


def _department_brief(rules, title, documents):
    match = re.fullmatch(r'工作简报\s*[-—–_：:]\s*(业务[一二三四五六七八九十0-9]+部)(?:[-_\s]*(\d{8}|\d{6}|\d{4}))?(?:[-_\s]*[vV]\d{1,3})?', title)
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
    own = '(?:' + rules.spec['mappings']['self_organization']['issuer_name_pattern'] + ')'
    if not re.search(r'[-—–_：:]\s*' + own + r'\s*$', title):
        return False
    for document in documents:
        text = _without_markdown_emphasis(document)
        lines = text.splitlines()[:200]
        if re.search(r'参考|模板|样表|填写说明', '\n'.join(_document_header_lines(text)[:3])):
            continue
        explicit = r'(?:^|\|)\s*(?:填报单位|填报企业|单位名称|企业名称)(?:[（(][^()（）\n]{1,12}[）)])?\s*[:：]\s*' + own + r'\s*(?:\||$)'
        if any(re.search(explicit, line) for line in lines):
            return True
        for n, line in enumerate(lines):
            cells = [cell.strip() for cell in line.strip().strip('|').split('|')]
            if not line.lstrip().startswith('|') or not cells or cells[0] != '单位':
                continue
            units = []
            for following in lines[n+1:]:
                if not following.lstrip().startswith('|'):
                    break
                unit = following.strip().strip('|').split('|')[0].strip()
                if not unit or unit in {'NaN', 'nan', '合计', '总计'} or re.fullmatch(r'[:\- ]+', unit):
                    continue
                if re.match(r'(?:备注|注)\s*[:：]', unit):
                    continue
                units.append(unit)
            if units and all(re.fullmatch(own, unit) for unit in units):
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


def _internal_records_workflow(rules, title, narratives, documents):
    if re.search(r'传阅|转发|原发|模板|样表', title):
        return False
    clean_title = rules.normalize(title)
    if clean_title == '合同修订征求意见稿':
        company = rules.spec['mappings']['self_organization']['issuer_name_pattern']
        return (
            any(re.match(r'\s*各位领导[:：]\s*风险合规部于\d{1,2}月\d{1,2}日将业务合同征求意见稿发至各位主要领导群', opening)
                and re.search(r'烦请各位领导于[^。]{2,35}前尽快反馈', opening)
                and '集中讨论后确定合同版本' in opening
                for body in narratives if (opening := body.split('<', 1)[0]))
            and any(re.search(r'(?:甲方|乙方|采购方|委托方)\s*[:：]\s*(?:' + company + r')(?=\s|[，。,；;（(]|$)',
                              _without_markdown_emphasis(document)) for document in documents))
    if re.fullmatch(r'原始权益人-.{2,70}专项计划跟踪评级反馈事项', clean_title):
        company = rules.spec['mappings']['self_organization']['issuer_name_pattern']
        return (
            any('我部协同运营管理部' in opening
                and '现重新上传提供至运营管理部同事' in opening
                and re.search(r'\n\s*业务[一二三四五六七八九十]部\s*[:：]', opening)
                for body in narratives if (opening := body.split('<', 1)[0]))
            and any(re.search(r'^#+\s*(?:' + company + r')\s*信用评级资料清单\s*$', document, re.M)
                    and re.search(r'^#+\s*致[:：]\s*(?:' + company + r')\s*$', document, re.M)
                    and re.search(r'^答[:：][^\n]{0,50}我司提供的', document, re.M)
                    for document in documents))
    if audit := re.fullmatch(r'(20\d{2})年年度审计资料', clean_title):
        return (
            any(re.search(audit[1] + r'年年度审计事务所已开始现场审计[，,]请各部门按\s*资料要求.{0,30}提供所需资料',
                          body.split('<', 1)[0]) for body in narratives)
            and any(re.search(r'\|\s*序号\s*\|\s*科目名称\s*\|\s*资料清单\s*\|\s*备注\s*\|\s*是否提供\s*\|', document)
                    and re.search(audit[1] + r'年\d{1,2}[-–—]\d{1,2}月银行对账单以及余额调节表', document)
                    for document in documents))
    if re.fullmatch(r'.{2,40}售后回租项目转入资金用途说明\d{4}', clean_title):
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
        return len(filings) >= 2 and all(
            len(lines) >= 5
            and re.fullmatch(company, lines[3].strip())
            and re.fullmatch(r'编号[:：]\s*BA[0-9A-Z]{5,20}', lines[4].strip())
            for lines in filings)
    if clean_title == '示例财务风险分析会材料':
        return (
            any(re.search(r'会议名称\s*[:：]\s*预算目标及财务风险防控专题会', opening)
                and re.search(r'由\s*合成乙部\s*提供上述内容', opening)
                and re.search(r'由\s*金融市场部\s*补充上述内容', opening)
                and re.search(r'由\s*组织人事部\s*补充上述内容', opening)
                for body in narratives if (opening := body.split('<', 1)[0]))
            and any(lines[0].strip('#* ') == '业务措施'
                    and '我司将全力配合集团战略定位' in ''.join(lines[1:3])
                    and any('重点布局分布式光伏' in line for line in lines[1:])
                    for document in documents if (lines := _document_header_lines(document))))
    if budget := re.fullmatch(r'关于(20\d{2})年预算的编制工作', clean_title):
        company = rules.spec['mappings']['self_organization']['issuer_name_pattern']
        return (
            any(budget[1] + '年全面预算编制工作' in opening
                and '请各部门认真填写各项预算数据' in opening
                and re.search(r'合成财务部.{0,12}汇总', opening)
                and '各部门预算需经分管领导审批后再上报' in opening
                for body in narratives if (opening := body.split('<', 1)[0]))
            and any('预算资产负债表' in document
                    and re.search(r'\|\s*编制单位[:：]\s*(?:' + company + r')\s*\|', document)
                    for document in documents))
    if clean_title == '关于开展示例工作复核的通知':
        return (
            any('《关于开展示例单位经营统计的通知》' in opening
                and '运营管理部针对公司经营自查内容按各部门细化' in opening
                and re.search(r'\n\s*运营管理部\s*\n\s*20\d{2}年\d{1,2}月\d{1,2}日\s*$', opening)
                for body in narratives if (opening := body.split('<', 1)[0].strip()))
            and any(lines[0].strip('#* ') == '各部门经营自查内容清单'
                    and any('公司业务台账' in line and '运营管理部' in line for line in lines[1:])
                    for document in documents if (lines := _document_header_lines(document))))
    if clean_title == '关于示例企业信息核对事项的说明':
        return (
            any('现自查本企业示例职工登记表的相关说明、社团等兼职的情况' in opening
                and '经核查，我司员工无相关情况' in opening
                for body in narratives if (opening := body.split('<', 1)[0]))
            and any(lines[0].strip('#* ') == '自查表'
                    and any('是否存在违规经商办企业的情况' in line for line in lines[1:])
                    and any('是否存在违规在企业、社团等兼职的情况' in line for line in lines[1:])
                    for document in documents if (lines := _document_header_lines(document))))
    if clean_title == '示例项目例会':
        return any(
            re.match(r'\s*各位组员[:：]', opening)
            and clean_title + '，会议议程如下' in opening
            and '业务条线介绍租前阶段工作方法' in opening
            and '风险条线介绍租中阶段、租后阶段工作方法' in opening
            and '请各位组员准时参会' in opening
            for body in narratives if (opening := body.split('<', 1)[0]))
    if re.fullmatch(r'关于(?:对征求|征求对)公司风险制度修改意见的通知', clean_title):
        return any(
            len(lines) >= 6
            and re.fullmatch(r'关于征求示例制度修订意见的通知', lines[0].strip('#* '))
            and re.fullmatch(r'合成财务部、合成乙部[:：]', lines[1])
            and any('我司' in line and '风险管理制度' in line for line in lines[2:5])
            and any(re.search(r'以部为单位.{0,90}反馈.{0,30}至合成反馈部', line) for line in lines)
            and '合成签发部' in lines[-6:]
            for document in documents if (lines := _document_header_lines(document)))
    inquiry = re.fullmatch(r'(20\d{2})年审计询证往来核对与联系方式', clean_title)
    if inquiry:
        own = rules.spec['mappings']['self_organization']['issuer_name_pattern']
        return (
            any(re.search(r'因' + inquiry[1] + r'年审计需要[，,]请合成乙部核对函证信息与提供联系方式',
                          unicodedata.normalize('NFKC', body.split('<', 1)[0])) for body in narratives)
            and any(len(lines) >= 2 and re.fullmatch(own, lines[0].lstrip('# ').strip())
                    and re.search(r'\|\s*发函单位\s*\|\s*联系人\s*\|\s*联系方式\s*\|', lines[1])
                    for document in documents if (lines := _document_header_lines(document))))
    procurement = re.fullmatch(r'关于报送(20\d{2}年\d{1,2}月\d{1,2}日)-截止至今招投标项目的事项', clean_title)
    if procurement:
        return (
            any(re.match(r'\s*接集团产权通知[，,]需填报', opening)
                and procurement[1] in opening
                and re.search(r'请各部门阅处.{0,65}报送给我[，,]没有也请反馈无', opening)
                for body in narratives if (opening := body.split('<', 1)[0]))
            and any(re.search(r'\|\s*澄南省国企采购项目清单\s*\|', line)
                    for document in documents for line in _document_header_lines(document)[:4]))
    handled_projects = re.fullmatch(
        r'(?:[（(]第\d+次重复发起[）)])?([\u4e00-\u9fff]{2,4})同志经办项目情况汇总如下表', clean_title)
    if handled_projects:
        return (
            any('以上是我经办项目情况汇总' in opening and '请各位领导审批' in opening
                for body in narratives if (opening := body.split('<', 1)[0]))
            and any('经合成乙部确认' + handled_projects[1] + '同志经办项目情况补充资料如下表' in line
                    for document in documents for line in _document_header_lines(document)[:3]))
    draft = re.fullmatch(r'《([^》]{2,65}标准化产品管理办法)》征求意见稿', clean_title)
    if draft:
        return (
            any('合成乙部关于《' + draft[1] + '》的修订稿' in opening
                and '现向各位征求意见' in opening
                and re.search(r'\n\s*合成乙部\s*\n\s*20\d{2}年\d{1,2}月\d{1,2}日\s*$', opening)
                for body in narratives if (opening := body.split('<', 1)[0].strip()))
            and any(lines[0].lstrip('# ').strip() == draft[1]
                    for document in documents if (lines := _document_header_lines(document))))
    if re.fullmatch(r'关于示例审计安排', clean_title):
        return (
            any(re.match(r'\s*根据审计取证单反馈[，,]要求如下', opening)
                and '请运营管理部牵头，合成乙部门配合' in opening
                and '将正式回复意见报送至组织人事部' in opening
                for body in narratives if (opening := body.split('<', 1)[0]))
            and any(re.search(r'审计取证单\d+[-—]\s*制度建设', line)
                    for document in documents for line in _document_header_lines(document)[:4]))
    if clean_title in {'示例租赁业务交流会', '关于召开示例工作会的通知'}:
        own_name = rules.spec['mappings']['self_organization']['issuer_name_pattern']
        if clean_title == '示例租赁业务交流会':
            return (
                any(re.search(r'根据领导要求[^。]{0,80}召开融资租赁业务系统需求讨论会议', body.split('<', 1)[0])
                    for body in narratives)
                and any(len(lines) >= 2 and re.search(r'融资租赁业务管理系统招标需求[（(]讨论稿[）)]', lines[0])
                        and re.fullmatch(own_name, lines[1].strip())
                        for document in documents if (lines := _document_header_lines(document))))
        return (
            any('各位标准化产品建设工作小组成员' in body.split('<', 1)[0]
                and '拟召开产品标准化评分及工作方法讨论会' in body.split('<', 1)[0]
                for body in narratives)
            and any(re.search(r'\|\s*(?:' + own_name + r')光伏EPC产品客户信用评级表\s*\|', line)
                    for document in documents for line in _document_header_lines(document)[:4]))
    if clean_title == '示例项目说明材料':
        return (
            any('我司重点发展的知识产权证券化业务' in body.split('<', 1)[0]
                and '示例风控岗会同业务岗共同办理' in body.split('<', 1)[0]
                for body in narratives)
            and any(re.sub(r'[\s#*]+', '', ''.join(_document_header_lines(document)[:2])) == clean_title
                    for document in documents))
    if re.fullmatch(r'.{2,30}问题自查工作汇报', clean_title):
        return (
            any('根据公司要求，业务条线对所负责管理项目' in body.split('<', 1)[0]
                and re.search(r'妥否[，,]\s*请领导批示', body.split('<', 1)[0]) for body in narratives)
            and any(re.sub(r'[\s#*]+', '', lines[0]) == '业务条线自查报告'
                    and clean_title.removesuffix('自查工作汇报') in ''.join(lines[1:4])
                    for document in documents if (lines := _document_header_lines(document))))
    if re.fullmatch(r'20\d{2}年工资总额\d{1,2}月底新增计提数报送', clean_title):
        return any(
            re.search(r'根据合成财务部通知[，,]\s*人力条线拟报', opening)
            and clean_title.removesuffix('报送') in opening
            and re.search(r'妥否[，,]\s*请批示', opening)
            for body in narratives if (opening := body.split('<', 1)[0]))
    if re.fullmatch(r'关于\d{1,2}月\d{1,2}日市金融局现场检查准备的通知', clean_title):
        return any(
            re.match(r'\s*各部门[:：]', opening)
            and re.search(r'请各部门在检查期间安排员工在公司留待检查', opening)
            and re.search(r'经办人员及部门负责人在检查期间不要安排外勤工作', opening)
            for body in narratives if (opening := body.split('<', 1)[0]))
    if re.fullmatch(r'关于向运营中心提供.{2,75}项目电子版资料的请示', clean_title):
        return any(re.search(r'无法上传至附件[，,]故用U盘移交至运营管理部', opening, re.I)
                   and all(kind in opening for kind in ('基础资料', '授信资料', '放款资料', '租后资料'))
                   for body in narratives if (opening := body.split('<', 1)[0]))
    if (roster := re.fullmatch(r'关于报送(20\d{2})-20\d{2}年业务接待台账、员工名册、中层以上离职人员名册、干审表等材料的事项', clean_title)):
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
    if clean_title == '关于示例业务安排的通知':
        for body in narratives:
            opening = body.split('<', 1)[0]
            date = re.search(r'(?:^|\n)\s*(20\d{2})年\s*\d{1,2}月\s*\d{1,2}日', opening)
            if not date or not re.search(r'合成乙部门负责人须[^。]{5,130}制定下半年[^。]{2,60}经营计划[^。]{0,65}提交给条线负责人', opening):
                continue
            headings = {re.sub(r'[\s#*]+', '', lines[0]) for doc in documents
                        if (lines := _document_header_lines(doc))}
            if ({f'业务{number}部{date[1]}年下半年业务投放计划' for number in ('一', '二')} <= headings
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
    if (report := re.fullmatch(r'关于发布《([^》]{5,90}资产检查报告整理及归档工作报告)》的通知', clean_title)):
        return (
            any(re.search(r'运营管理部对.{5,90}进行了梳理总结', opening)
                and re.search(r'现将上述报告发送至各位领导同事处传阅', opening)
                and re.search(r'(?:^|\n)\s*运营管理部\s*\n\s*20\d{2}年\s*\d{1,2}月', opening)
                for body in narratives if (opening := body.split('<', 1)[0][:1600]))
            and any(re.sub(r'[#\s]+', '', ''.join(lines[:2])) == re.sub(r'\s+', '', report[1])
                    and re.search(r'我司运营管理部', document)
                    for document in documents if (lines := _document_header_lines(document))))
    if (project := re.fullmatch(r'([\u4e00-\u9fff]{2,20})项目专项报告', clean_title)):
        for body in narratives:
            opening = re.sub(r'\s+', '', body.split('<', 1)[0])
            reference = re.match(
                r'根据(20\d{2}年\d{1,2}月\d{1,2}日)的(' + re.escape(project[1])
                + r'[\u4e00-\u9fff]{0,20}项目风险自查专题会议)[，,]整理成'
                + re.escape(clean_title), opening)
            if not reference:
                continue
            minutes, reports = set(), set()
            for document in documents:
                lines = _document_header_lines(document)
                if not lines:
                    continue
                heading = re.sub(r'[#\s]+', '', lines[0])
                header = re.sub(r'\s+', '', ''.join(lines[:8]))
                if (heading == reference[2] and '会议时间:' + reference[1] in header.replace('：', ':')
                        and '会议地点:公司' in header.replace('：', ':') and '运营管理部' in header):
                    minutes.add(document)
                if (heading in {project[1] + suffix for suffix in ('项目汇报', '项目报告', '项目专项报告')}
                        and reference[2] in document and '我司' in header and '运营管理部' in document):
                    reports.add(document)
            if minutes and reports:
                return True
        return False
    if clean_title == '原始凭证借出申请':
        return any(re.search(r'原始凭证.{0,40}申请借出财务档案室.{0,30}(?:扫描|留档)', body.split('<', 1)[0])
                   for body in narratives)
    if clean_title == '授信业务交接表':
        return bool(narratives) and any(
            '授信业务交接表' in ''.join(_document_header_lines(document)[:3])
            and all(field in document for field in ('交接人意见', '承接人意见', '合成乙部分管领导意见'))
            and re.search(r'本人已整理[^|\n]{1,120}档案[^|\n]{0,40}移交给承接人', document)
            and re.search(r'管理责任由本人自愿承接', document)
            for document in documents)
    own = rules.spec['mappings']['self_organization']['issuer_name_pattern']
    if clean_title == '关于提交审计示例材料的事项':
        return (
            any(re.search(r'^##\s*员工信息维护\s*$', document, re.M)
                and re.search(r'^\|\s*员工编码\s*\|\s*姓名\s*\|\s*所属公司\s*\|\s*所属部门\s*\|', document, re.M)
                and re.search(r'^\|\s*\d+\s*\|[^|\n]+\|\s*(?:' + own + r')\s*\|', document, re.M)
                for document in documents)
            and any(re.search(r'^##\s*股东会目录\s*$', document, re.M)
                    and re.search(r'关于审议.{0,15}公司章程的议案', document)
                    for document in documents))
    if clean_title == '关于审计需补充材料的事项':
        return (
            any(re.search(r'根据审计要求[，,]请合成财务部[^。]{0,35}提供附件材料', body.split('<', 1)[0])
                for body in narratives)
            and any(re.search(r'\|\s*核算账簿\s*\|\s*[0-9-]{2,20}(?:' + own
                              + r')-\d{4}会计准则账簿\s*\|', document)
                    and re.search(r'\|\s*核算账簿名称\s*\|\s*凭证号\s*\|\s*分录号\s*\|', document)
                    for document in documents))
    payroll = re.fullmatch(r'区属国企本部及子企业(20\d{2})年度工资总额清算情况表-(?:' + own + r')', clean_title)
    if payroll:
        return any(
            re.search(r'\|\s*区属国企本部及(?:二级|子)企业' + payroll[1] + r'年度工资总额清算情况表\s*\|', document)
            and re.search(r'^\|\s*\d+\s*\|\s*(?:' + own + r')\s*\|\s*(?:任期激励|业务风险金)\s*\|', document, re.M)
            for document in documents)
    if clean_title == '示例风险防范工作汇报':
        for body in narratives:
            opening = body.split('<', 1)[0]
            department = re.search(r'(业务[一二三四五六七八九十]部)展开部门风险点自查', opening)
            if (department and '部门内部互查' in opening
                    and any(re.search(r'\|\s*(?:' + own + r')' + department[1]
                                      + r'岗位廉政风险排查防控责任清单\s*\|', line)
                            for document in documents for line in _document_header_lines(document)[:8])):
                return True
        return False
    if project := re.fullmatch(r'([\u4e00-\u9fff]{2,12})项目跟踪反馈', clean_title):
        contract_brand = r'(?:' + own + r')'
        if re.fullmatch(own, '澄川星达融资租赁有限公司'):
            contract_brand = r'(?:' + own + r'|星达)'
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
    ledger_workflows = (
        (r'(?:更新|维护|补充)(?:公司)?业务台账',
         r'更新附件中的台账.{0,50}(?:提交|反馈)给我'),
        (r'关于提供存量项目电子版(?:材料|资料)(?:的?事项|的请示)',
         r'根据审计要求[^。]{0,45}提交附件中存量项目电子版(?:材料|资料)给集团[^。]{0,65}哪个部门负责'),
    )
    for title_pattern, request_pattern in ledger_workflows:
        if re.fullmatch(title_pattern, clean_title):
            return (
                any(re.search(request_pattern, body.split('<', 1)[0], re.S) for body in narratives)
                and any(re.search(r'(?:^|[|#])\s*(?:' + own + r')业务台账(?=\s*(?:[（(|]|$))', line)
                        for document in documents for line in _document_header_lines(document)[:4]))
    if re.fullmatch(r'关于征求20\d{2}年度各部门培训需求计划的通知', clean_title):
        return (
            any(re.search(r'(?:^|\n)\s*各部门\s*[:：]', opening)
                and re.search(r'我司员工', opening)
                and re.search(r'以部门为单位\s*将培训需求表[^。\n]{0,60}交至组织人事部', opening)
                for body in narratives if (opening := body.split('<', 1)[0][:1600]))
            and any(re.search(r'(?:部门|20\d{2}年度)培训需求(?:表)?(?=\s*(?:[|]|$))', line)
                    for document in documents for line in _document_header_lines(document)[:4]))
    if re.fullmatch(r'关于开展20\d{2}年度法律专题培训之《[^》]{2,80}》的通知', clean_title):
        return any(
            re.search(r'(?:^|\n)\s*各位领导[、，,]同事\s*[:：]', opening)
            and re.search(r'公司特邀[^。\n]{2,100}开展专题法律讲座', opening)
            and re.search(r'参会人员\s*[:：]\s*公司领导[、，,]各合成乙部门', opening)
            and re.search(r'特此通知。\s*\n\s*运营管理部\s*\n\s*20\d{2}\s*年\s*\d{1,2}月\s*\d{1,2}日\s*$', opening)
            for body in narratives if (opening := body.split('<', 1)[0].strip()))
    if re.fullmatch(r'关于向.{1,25}报送我司.{1,80}的报告', clean_title):
        return any(
            re.search(r'我司拟.{0,70}(?:提交|上报|报送)', opening)
            and re.search(r'盼领导审批|请领导审批', opening)
            for body in narratives if (opening := body.split('<', 1)[0][:1600]))
    if re.fullmatch(r'.{2,50}示例项目租金抵扣情况', clean_title):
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
    code = re.search(r'\(((?:' + own + r')合规〔(?:19|20)\d{2}〕\d+号)\)$', clean_title)
    if not code:
        return False
    caption = clean_title[:code.start()].strip()
    return any(
        len(lines) >= 2 and rules.normalize(lines[0].lstrip('# ')) == caption
        and rules.normalize(lines[1]) == code[1]
        for document in documents if (lines := _document_header_lines(document)))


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


def _external_location(result, spec):
    names=list(dict.fromkeys([name for name in [result.get('archive_organization'),*result.get('source_organizations',[])] if name]))
    regions=set();labels=[]
    aliases=spec.get('external_routing',{}).get('agency_labels',{})
    for name in names:
        if re.search(r'星浦|澄川开发区',name):regions.add('星浦区')
        elif re.search(r'澄川市|澄川',name):regions.add('澄川市')
        elif '澄南省' in name:regions.add('澄南省')
        else:regions.add('其他机构')
        label=aliases.get(name)
        if not label:
            label=re.sub(r'^(?:中共)?(?:澄川开发区[、，,]?(?:澄川市)?星浦区|(?:澄川市)?星浦区[、，,]?澄川开发区|澄川市星浦区|澄川经济技术开发区|澄川开发区|星浦区|澄川市|澄南省)','',name)
            if label.startswith('委'):
                level = '市' if re.match(r'^(?:中共)?澄川市(?!星浦区)', name) else '省' if re.match(r'^(?:中共)?澄南省', name) else '区'
                label = level + label
        labels.append(label)
    region=next(iter(regions)) if len(regions)==1 else '其他机构'
    labels=list(dict.fromkeys(labels))
    agency=labels[0] if len(labels)==1 else '联合发文' if labels else '机构待确认'
    return region,agency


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
            or '示例企业租金管理通知' not in ''.join(lines[2:5])):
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
                path = resolve_cache_path(settings, artifact.output_relpath)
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
            path = resolve_cache_path(settings, artifact.output_relpath)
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
        product = resolve_cache_path(settings, artifact.output_relpath)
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
            or not re.match(r'拟(?:请)?合成财务部填写标黄部分并于\d{1,2}月\d{1,2}日下班前提交综合部。', body)):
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
    clean = rules.normalize(row.title)
    meeting = re.fullmatch(r'关于召开([^\s]{2,24})项目跟投宣讲会的通知', clean)
    collection = re.fullmatch(r'关于([^\s]{2,24})项目跟投意愿收集的通知', clean)
    body = payload.get('body')
    if (not (meeting or collection) or not row.initiated_at
            or payload.get('source') not in {'oa_body_preview', 'verified_local_body'}
            or payload.get('body_truncated') or not isinstance(body, str)
            or not re.search(r'星达金服[（(]含[^）)\n]{2,100}子公司[）)]在编在职', body)):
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
        if not re.search(r'业务一部已根据跟投制度要求[，,]召开了项目跟投宣讲会', followup):
            continue
        if not re.search(r'星达金服[（(]含[^）)\n]{2,100}子公司[）)]在编在职', followup):
            continue
        for source in sources:
            if not re.fullmatch(r'附件\d+:跟投方案\.docx', rules.normalize(source.original_name)):
                continue
            scheme, scheme_hashes = _verified_linked_text(session, settings, source)
            if not scheme or not all(token in scheme for token in (project, '澄川澄星同行投资有限责任公司', '0.5%', '19.5%')):
                continue
            lead = re.search(r'^\|\s*\d+\s*\|\s*([\u4e00-\u9fff]{2,4})\s*\|\s*一部负责人\s*\|', scheme, re.M)
            if not lead:
                continue
            notices = session.scalars(select(ArchivedFile).where(
                ArchivedFile.original_name.contains(f'澄星金服〔{issued.year}〕', autoescape=True),
                ArchivedFile.original_name.endswith('项目跟投实施细则》的通知.pdf', autoescape=True),
                ArchivedFile.file_role.in_(('official_attachment', 'official_body', 'direct_attachment')),
            ))
            for notice in notices:
                policy, policy_hashes = _verified_linked_text(session, settings, notice, max_source_bytes=16 * 1024**2)
                if not policy:
                    continue
                date = f'{issued.year}年{issued.month}月{issued.day}日'
                if (policy.startswith('# 示例甲集团有限公司文件\n')
                        and re.search(r'^澄星金服〔' + str(issued.year) + r'〕\d+号$', policy, re.M)
                        and re.search(r'^示例甲集团有限公司\s*\n\s*' + date + r'\s*$', policy, re.M)
                        and '向公司业务一部反映' in policy
                        and re.search(r'联系人\s*[:：]\s*' + lead[1] + r'[；;]', policy)
                        and all(token in policy for token in ('澄川澄星同行投资有限责任公司', '0.5%', '19.5%'))):
                    proofs.append((source.oa_item_id, scheme_hashes, policy_hashes, title_hash(followup)))
    matches = rules.issuer_matches(['星达金服'])
    unique = set(proofs)
    if len(unique) == 1 and len(matches) == 1 and matches[0][0] == 'GROUP':
        return matches[0][1], next(iter(unique))
    return None


def _linked_enterprise_roster_notice(session, settings, row, files):
    """Match a same-day roster forwarded with exactly one unchanged enterprise row."""
    from oa_knowledge.runtime_paths import resolve_original_path
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException
    from zipfile import BadZipFile

    title = '关于发布示例名单的通知'
    if row.title != title or not row.initiated_at or len(files) != 1:
        return None
    file = files[0]
    filename = '示例参与名单.xlsx'
    if file.original_name != filename or file.file_role != 'direct_attachment':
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
                if book.sheetnames == ['开发区控股']:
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
                or not isinstance(body, str) or not body.startswith('【区国资局通过合政通发来通知】')
                or not all(word in body for word in ('《合成报名名单》', '《报送分类填写说明》', '通过合政通报送至产权处'))):
            continue
        original = verified_rows(linked_file, 512)
        if len(original) > 3 and original[:2] == subset[:2] and original[2:].count(subset[2]) == 1:
            proofs.append((item.oa_item_key, file.sha256, linked_file.sha256, title_hash(body)))
    return proofs[0] if len(proofs) == 1 else None


def _linked_group_reporting_notice(session, settings, rules, row, files):
    from oa_knowledge.runtime_paths import resolve_original_path

    caption = re.fullmatch(
        r'\((\d{1,2})\.(\d{1,2})\)(关于报送区属国企(20\d{2})年上半年其他相关经济指标完成及预计情况)的通知',
        rules.normalize(row.title),
    )
    if not caption or len(files) != 1 or not re.search(r'[（(]由[^()（）\n]{2,20}原发[）)]\s*$', row.title):
        return None
    template = files[0]
    matches = rules.issuer_matches(['星达金服'])
    if len(matches) != 1 or matches[0][0] != 'GROUP':
        return None
    if (template.file_role != 'official_attachment' or template.download_status != 'verified'
            or not template.sha256 or not 0 < (template.size_bytes or 0) <= 8 * 1024**2
            or rules.normalize(template.original_name) != f'附件:XX监管企业其他相关经济指标{caption[4]}年预计情况.xlsx'):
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
        name = re.fullmatch(year + r'年度(?:绩效考核|业绩考核|业务指标考核)评分表-(合成乙部|合成财务部|组织人事部)[（(][^）)]+[）)]\.xlsx', file.original_name or '')
        if not name or name[1] in subjects:
            return ()
        document, fingerprints = _verified_linked_text(session, settings, file)
        if not document or not re.search(r'^\|\s*序号\s*\|\s*考核指标\s*\|', document, re.M):
            return ()
        subject = re.search(r'^\|\s*被考核对象[：:]\s*([\u4e00-\u9fff]{2,4})\s*\|', document, re.M)
        if not subject or not document.startswith('## ' + ('总监' if name[1] == '合成财务部' else subject[1]) + '\n'):
            return ()
        subjects[name[1]] = subject[1]
        workbook_hashes.append(fingerprints)
    if subjects['合成财务部'] != '财务总监' or subjects['合成乙部'] == subjects['组织人事部']:
        return ()

    confirmed = []
    for department, role in (('合成乙部', '总经理助理'), ('组织人事部', '组织人事部总监')):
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
            document, fingerprints = _verified_linked_text(session, settings, candidate)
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


def _joint_district_cover_issuers(settings, rules, title, source):
    from markdownify import markdownify
    from oa_knowledge.runtime_paths import resolve_original_path

    label = '区委、党工委、管委会(文电法规处承办)'
    if (source.download_status != 'verified' or source.file_role != 'official_attachment'
            or not source.sha256 or not source.local_relpath
            or rules.normalize(source.original_name or '') != label + '-文件呈批表.htm'):
        return ()
    try:
        path = resolve_original_path(settings, source.local_relpath)
        if not path.is_file() or path.stat().st_size > 1024 * 1024 or sha256_file(path) != source.sha256:
            return ()
        body = markdownify(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return ()
    caption = re.sub(r'^【特提件】\s*', '', rules.normalize(title))
    fields = dict(re.findall(r'\|\s*(文件标题|来文单位|拟文单位)\s*\|\s*([^|\n]+?)\s*\|', body))
    if (not caption.startswith('关于配合') or '巡视' not in caption or '| 公文交换表 |' not in body
            or rules.normalize(fields.get('文件标题', '')) != caption
            or rules.normalize(fields.get('来文单位', '')) != label or fields.get('拟文单位') != '文电法规处'):
        return ()
    return ('中共澄川市星浦区委', '中共澄川开发区工委', '澄川开发区管委会')


def _linked_district_edoc_issuers(rules, title, payload):
    from oa_knowledge.collector.review import district_exchange_fields, forwarded_edoc_caption

    record = payload.get('forwarded_edoc_evidence')
    if (payload.get('source') != 'oa_body_preview' or not isinstance(record, dict)
            or record.get('kind') != 'oa_linked_district_exchange_form'
            or not re.fullmatch(r'[a-f0-9]{64}', str(record.get('target_sha256', '')))):
        return ()
    caption = forwarded_edoc_caption(title)
    text = record.get('text')
    if (caption == title.strip() or record.get('caption') != caption or not isinstance(text, str)
            or len(text) > 8192 or hashlib.sha256(text.encode('utf8')).hexdigest() != record.get('text_sha256')):
        return ()
    fields = district_exchange_fields(text, caption)
    if not fields:
        return ()
    issuer, drafting_unit = map(rules.normalize, fields)
    if (drafting_unit not in {'文电法规科', '文电法规处'}
            or issuer != f'区委、党工委、管委会({drafting_unit}承办)'):
        return ()
    return ('中共澄川市星浦区委', '中共澄川开发区工委', '澄川开发区管委会')


def _municipal_approval_cover_issuer(rules, title, filename, body, *, dispatch_code=None):
    caption = re.sub(r'^【文件传阅】\s*', '', rules.normalize(title))
    if (not re.fullmatch(r'[^\n]{2,130}(?:上所作批示|上的批示)', caption)
            or rules.normalize(filename or '') != caption + ' - 文件呈批表.pdf'):
        return None
    opening = _document_header_lines(body)
    if not opening or opening[0].lstrip('# ').strip() != '文件呈批表':
        return None
    table = re.search(r'<table\b[^>]*>.*?</table>', body, re.S)
    if not table:
        return None
    fields = dict(re.findall(r'<td>(文件标题|来文单位|来文文号)</td>\s*<td(?:\s+[^>]*)?>\s*([^<]*?)\s*</td>', table[0]))
    quotes = str.maketrans('“”', '""')
    if (rules.normalize(fields.get('文件标题', '')).translate(quotes) != caption.translate(quotes)
            or not re.fullmatch(r'[\u4e00-\u9fff]{2,12}批[\[〔]20\d{2}[\]〕]\s*\d+号', fields.get('来文文号', ''))):
        return None
    if fields.get('来文单位') in {'市委办公厅', '中共澄川市委办公厅'}:
        return '中共澄川市委办公厅'
    brackets = str.maketrans('〔〕', '[]')
    summary = re.search(r'<td(?:\s+[^>]*)?>\s*【内容摘要】(?:中共澄川市委办公厅|市委办公厅)转来([^。<]+)', table[0])
    if (dispatch_code and fields['来文文号'].translate(brackets) == dispatch_code.translate(brackets)
            and re.fullmatch(r'[\u4e00-\u9fff]{2,12}同志处', fields.get('来文单位', '')) and summary
            and rules.normalize(summary[1]).translate(quotes) == caption.replace('上所作批示', '上的批示').translate(quotes)):
        return '中共澄川市委办公厅'
    return None


def _linked_ip_worksheet_evidence(session, settings, rules, title, file):
    """Connect department progress to company-owned IP records in the report year."""
    from sqlalchemy import or_

    scope = re.fullmatch(r'(20\d{2})年度示例业务核验工作', title)
    department = re.fullmatch(r'重点任务工作情况表-(业务[一二三四五六七八九十]部)\.xlsx', file.original_name or '')
    if not scope or not department or file.file_role != 'direct_attachment':
        return ()
    text, worksheet_hashes = _verified_linked_text(session, settings, file)
    if not text or '| 序号 | 内容 | 工作分工 | 工作进展 | 下一步工作计划 |' not in text:
        return ()
    progress = re.search(
        r'^\|\s*\d+\s*\|\s*深入开展知识产权质押融资\s*\|\s*(?:NaN)?\s*\|\s*'
        r'目前已经上报([^。|]+)项目。已营销并在收集资料的项目有([^。|]+)等项目；'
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
        document, fingerprints = _verified_linked_text(session, settings, candidate)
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


def _external_reporting_category(rules, title, bodies, request):
    caption = rules.normalize(title)
    if not re.search(r'[（(]由[^()（）\n]+原发[）)]\s*$', title):
        return False
    if re.fullmatch(r'关于明确区属国企(?:规范化)?简称的通知', caption):
        return any(re.search(r'<td>文件标题</td>\s*<td(?:\s+[^>]*)?>\s*' + re.escape(caption) + r'\s*</td>', body)
                   and all(label in body for label in ('发文呈批表', '澄川开发区、星浦区', '现就区属国企规范化简称明确', '文电法规科'))
                   for body in bodies)
    if re.fullmatch(r'关于(?:填报|报送)区属国企(?:虚假贸易业务专项审计情况台账|涉税务问题清单)的通知', caption):
        if '虚假贸易' in caption:
            return any(all(label in body for label in ('虚假贸易业务专项审计情况台账', '填报单位', '整改措施')) for body in bodies)
        return any(all(label in body for label in ('区属国企涉税务问题清单', '涉及的税种')) for body in bodies)
    if not re.fullmatch(r'(?:\(急\)\s*)?梳理提供审计相关材料', caption) or not request:
        return False
    opening = rules.normalize(request.split('<', 1)[0])
    return bool(re.match(r'请各企业梳理提供.{0,50}上级部门专项审计\(外单位\)、国资局及其他监管单位', opening)
                and '整改报告和佐证材料' in opening and re.search(r'\d{1,2}月\d{1,2}日前提交', opening))


def _government_circulation_category(rules, title, bodies):
    transmitted = title.startswith('【文件传阅】')
    caption = re.sub(r'^【文件传阅】\s*', '', rules.normalize(title))
    for body in bodies:
        cover_titles = re.findall(r'<td>文件标题</td>\s*<td(?:\s+[^>]*)?>\s*([^<]+)', body)
        matched_cover = any(rules.normalize(value) == caption for value in cover_titles)
        if matched_cover and re.search(r'文件呈批表|发文呈批表', body):
            district_decision = re.search(r'经(?:开发区党工委、区委|区委、开发区党工委)[^。<]{0,80}(?:同意|研究同意)', body)
            personnel = re.fullmatch(r'关于(?:明确|调整)[^\n]{2,55}(?:同志(?:负责|协助)工作|区领导挂点联系[^\n]{3,45}工作)的通知', caption)
            if personnel and district_decision and (re.search(r'文电法规[科处]', body)
                                                    or re.search(r'开发区管委会、区政府', district_decision[0])):
                return True
            if not transmitted:
                continue
            if (caption.endswith('会议议定事项') and re.search(r'埔委议定事项\s*[\[〔]20\d{2}[\]〕]\s*\d+号', body)
                    and re.search(r'此议定事项业经[^。<]{2,40}同意[，,]现予以印发', body)):
                return True
            if (caption.endswith('上的批示') and '议事协调机构' in caption
                    and re.search(r'<td>办文编号</td>\s*<td>[\u4e00-\u9fff]{2,12}批[\[〔]20\d{2}[\]〕]\s*\d+号', body)
                    and '我区' in body and '文电法规科' in body):
                return True
            if ('议事协调机构' in caption and '审批层级' in caption and '开发区党工委书记、区委书记' in body
                    and '文电法规科' in body):
                return True
        if not transmitted:
            continue
        if (caption.startswith('星浦区') and caption.endswith('疫情防控三级督查工作指引')
                and any(rules.normalize(line.lstrip('# ')) == caption for line in _document_header_lines(body)[:3])
                and all(label in body for label in ('挂点区领导', '镇街', '村社干部'))):
            return True
        if (re.fullmatch(r'关于[^\n]{0,8}关于示例会议议定事项的工作通知', caption)
                and '示例会议纪要议定事项清单' in body
                and all(label in body for label in ('区主要领导', '区委办', '开发区党政办', '区政府办'))):
            return True
    return False


def _district_workbook_request_contact(rules, body, *, explicit_sender=False):
    request = rules.normalize(body.split('<', 1)[0])
    opening = r'国资局合政通转来通知[,:]+\s*称[,:]?' if explicit_sender else r'来文称[:]'
    if (not re.match(opening + r'\s*接省国资委通知,\s*根据国务院国资委、省政府专项工作要求', request)
            or not re.search(r'通过OA及合政通报给区国资局经办人员', request)
            or '工作进度表' not in request):
        return None
    contact = re.search(r'\(联系人\s*:\s*([\u4e00-\u9fff]{2,5})\s*;\s*联系电话\s*:\s*(\d{8})\)', request)
    return contact.groups() if contact else None


def _linked_district_workbook_sender(session, settings, rules, row, source, artifact, request):
    from oa_knowledge.db.models import ContentObject, ParseArtifact

    if ('关于配合开展假冒国企摸查的通知' not in row.title or not row.initiated_at
            or not re.fullmatch(r'附件\d+:每月工作进度表\(非涉密\)\.xlsx', rules.normalize(source.original_name or ''))):
        return None
    contact = _district_workbook_request_contact(rules, request)
    if not contact or not artifact.product_sha256:
        return None
    matches = set()
    candidates = session.execute(select(OAItem, ArchivedFile, ParseArtifact)
        .join(ArchivedFile, ArchivedFile.oa_item_id == OAItem.id)
        .join(ContentObject, ContentObject.id == ArchivedFile.content_object_id)
        .join(ParseArtifact, ParseArtifact.id == ContentObject.active_parse_artifact_id)
        .where(ParseArtifact.product_sha256 == artifact.product_sha256,
               ParseArtifact.source_sha256 == ArchivedFile.sha256, ArchivedFile.download_status == 'verified',
               ParseArtifact.lifecycle_status == 'valid', OAItem.oa_item_key != row.oa_item_key,
               OAItem.title.contains('关于摸查全省国有企业')))
    for item, file, sibling in candidates:
        if not item.initiated_at or not 1 <= (item.initiated_at.date() - row.initiated_at.date()).days <= 65:
            continue
        if not re.fullmatch(r'附件\d+:每月工作进度表\(非涉密\)\.xlsx', rules.normalize(file.original_name or '')):
            continue
        preview = session.scalar(select(TitleReviewEvidence).where(
            TitleReviewEvidence.oa_item_key == item.oa_item_key, TitleReviewEvidence.title_sha256 == title_hash(item.title),
        ).order_by(TitleReviewEvidence.id.desc()).limit(1))
        if not preview:
            continue
        payload = json.loads(preview.payload_json)
        body = payload.get('body')
        if (payload.get('source') not in {'oa_body_preview', 'verified_local_body'} or payload.get('body_truncated')
                or not isinstance(body, str) or _district_workbook_request_contact(rules, body, explicit_sender=True) != contact):
            continue
        try:
            path = resolve_cache_path(settings, sibling.output_relpath)
            if path.is_file() and sha256_file(path) == sibling.product_sha256:
                matches.add((item.oa_item_key, sibling.product_sha256, title_hash(body), title_hash(request)))
        except (OSError, ValueError):
            continue
    return next(iter(matches)) if len(matches) == 1 else None


def _district_inspection_request_issuer(rules, title, filename, body, request):
    caption = re.fullmatch(r'【巡视-(\d{1,2})月(\d{1,2})日】关于填报《([^》\n]{5,50})》的通知', rules.normalize(title))
    if not caption or not request:
        return None
    request = request.lstrip()
    batch = re.match(r'接省委巡视组第[一二三四五六七八九十百]+批调阅材料通知[：:]', request)
    if not batch or not re.fullmatch(r'\d{1,2}-\d{1,2}\s+' + re.escape(caption[3]) + r'\.jpe?g',
                                     rules.normalize(filename or ''), re.I):
        return None
    date = rf'0?{int(caption[1])}月0?{int(caption[2])}日'
    instruction, separator, items = request[batch.end():].partition('资料清单如下')
    if not separator or not re.search(date + r'[^。\n]{0,45}通过OA报送我局[^。\n]{0,40}统评考核科', instruction):
        return None
    item = r'\d{1,2}\.\s*' + re.escape(caption[3]) + r'\(填报附件\d{1,2}\)\s*;\s*\(区国资局\)'
    if (not any(re.fullmatch(r'\|\s*' + item + r'\s*\|', rules.normalize(line)) for line in body.splitlines())
            or not re.search(item, rules.normalize(items.split('<', 1)[0]))):
        return None
    return '澄川开发区国资局'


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
        document, fingerprints = _verified_linked_text(session, settings, candidate)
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

    if (row.title != '业务制度修改讨论' or payload.get('source') != 'oa_body_preview'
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
    candidates = list(session.scalars(select(ArchivedFile).join(OAItem, OAItem.id == ArchivedFile.oa_item_id).where(
        OAItem.initiated_at >= scheduled - timedelta(days=45), OAItem.initiated_at <= scheduled + timedelta(days=240),
        or_(OAItem.title == '专题会会议纪要',
            OAItem.title.contains('推进协调会', autoescape=True),
            OAItem.title.contains('资产证券化工作推进会', autoescape=True)),
        ArchivedFile.download_status == 'verified',
        ArchivedFile.file_role.in_(('direct_attachment', 'official_attachment', 'official_body')),
        OAItem.oa_item_key != row.oa_item_key,
    ).order_by(ArchivedFile.id).limit(25)))
    if len(candidates) >= 25:
        return ()
    own = rules.spec['mappings']['self_organization']['issuer_name_pattern']
    expected = set(roster) | {host}
    corroborated, lead = {}, set()
    for candidate in candidates:
        document, fingerprints = _verified_linked_text(session, settings, candidate)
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
        if (caption == '专题会会议纪要' and re.search(r'^签发人[:：]\s*[\u4e00-\u9fff]{2,4}', document, re.M)
                and re.search(r'由总经理助理' + host + r'同志牵头完善公司各项规章制度', document)):
            role_date = re.fullmatch(r'(20\d{2})年(\d{1,2})月(\d{1,2})日', lines[3])
            try:
                if not role_date or abs((datetime(*map(int, role_date.groups())) - scheduled).days) > 45:
                    continue
            except ValueError:
                continue
            attendees += re.findall(r'([\u4e00-\u9fff]{2,4}(?:、[\u4e00-\u9fff]{2,4}){3,20})出席了会议', document)
            lead.add(candidate.oa_item_id)
        elif caption != '工作会议纪要' or not re.search(r'^(?:' + own + r')组织人事部印发', document, re.M):
            continue
        matched = expected.intersection(name for line in attendees for name in line.split('、'))
        if host in matched and len(matched) >= 3:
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
        document, fingerprints = _verified_linked_text(session, settings, candidate)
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


def _exchange_notice_drafting_agency(rules, title, filename, companion, body):
    if rules.normalize(filename or '') != '公文交换表.png':
        return None
    caption = re.fullmatch(r'【(\d{1,2})月(\d{1,2})日】\s*(关于[^\n]{6,120}的通知)', rules.normalize(title))
    if not caption or not body.lstrip().startswith('## 基础信息'):
        return None
    expected = f'文件分送表({caption[3]})'
    if rules.normalize(companion or '') != expected + '.ofd':
        return None
    pairs = re.findall(r'<td>(文件标题|拟文单位|来文单位|交换类型|内容摘要)</td>'
                       r'\s*<td(?:\s+[^>]*)?>\s*([^<]*?)\s*</td>', body)
    fields = dict(pairs)
    if (len(pairs) != 5 or len(fields) != 5 or rules.normalize(fields.get('文件标题', '')) != '(转发)' + expected
            or fields.get('来文单位') != ''
            or fields.get('交换类型') != '外部文'):
        return None
    summary = re.sub(r'\s+', '', fields.get('内容摘要', ''))
    deadline = rf'请于(?:20\d{{2}}年)?0?{int(caption[1])}月0?{int(caption[2])}日[^。；;]{{0,80}}书面报告我局'
    if not re.search(deadline, summary):
        return None
    agency = fields.get('拟文单位', '')
    matches = rules.issuer_matches([agency])
    if len(matches) == 1 and matches[0][0] == 'EXTERNAL':
        return matches[0][1]['name']
    return agency if _external_evidence(rules, agency, [], []) else None


def _unparsed_forwarded_word_issuer(settings, rules, title, source):
    from xml.etree import ElementTree
    from zipfile import BadZipFile, ZipFile
    from oa_knowledge.runtime_paths import resolve_original_path

    letter = re.fullmatch(r'[（(]转发[）)]\s*(关于[^\r\n]{4,90}的函)[（(]由[^()（）\r\n]{1,60}原发[）)]', title)
    if (not letter or source.download_status != 'verified' or not source.sha256 or not source.local_relpath
            or source.file_role not in {'official_body', 'official_attachment', 'direct_attachment'}
            or rules.normalize(source.original_name or '') != rules.normalize(letter[1] + '.docx')):
        return None
    try:
        path = resolve_original_path(settings, source.local_relpath)
        if not path.is_file() or path.stat().st_size > 10 * 1024 * 1024 or sha256_file(path) != source.sha256:
            return None
        with ZipFile(path) as package:
            part = package.getinfo('word/document.xml')
            if part.file_size > 1024 * 1024:
                return None
            document = ElementTree.fromstring(package.read(part))
    except (OSError, BadZipFile, KeyError, RuntimeError, ValueError, ElementTree.ParseError):
        return None

    word = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
    paragraphs = [''.join(run.text or '' for run in paragraph.iter(word + 't')).strip()
                  for paragraph in document.findall(word + 'body/' + word + 'p')]
    lines = [paragraph for paragraph in paragraphs if paragraph]
    caption = rules.normalize(letter[1])
    if not lines or caption not in {rules.normalize(lines[0]), rules.normalize(''.join(lines[:2]))}:
        return None
    for index, line in enumerate(lines[3:24], start=3):
        if re.match(r'^附件\s*[1一][：:]?$', line):
            break
        if index + 1 < len(lines) and re.fullmatch(r'20\d{2}年\s*\d{1,2}月\s*\d{1,2}日', lines[index + 1]):
            matches = rules.issuer_matches([line])
            if len(matches) == 1 and matches[0][0] == 'EXTERNAL':
                return matches[0][1]['name']
            hints = {name for name, signed in _external_evidence(rules, '', [], [line + '\n' + lines[index + 1]])
                     if signed}
            if len(hints) == 1:
                return next(iter(hints))
    return None


def classify_library_item(session, settings, row, action="download", *, plan=None, names=None, _use_title_primary=True, persist=True):
    plan = plan or session.scalar(select(ArchiveClassificationPlan).where(ArchiveClassificationPlan.active.is_(True)))
    if plan is None:
        raise ValueError("active five-source classification plan is required")
    rules = ArchiveRules(json.loads(plan.spec_json))
    if row.processing_status == 'skipped' or row.matched_exclusion_keyword:
        action = 'skip'
    if action != 'download':
        # Screening ends the pipeline before reading filenames or bodies.
        return {**rules.classify(row,action), 'library_revision':CLASSIFIER_REVISION}
    item = session.scalar(select(OAItem).where(OAItem.oa_item_key == row.oa_item_key))
    files = list(session.scalars(select(ArchivedFile).where(ArchivedFile.oa_item_id == item.id).order_by(ArchivedFile.id))) if item else []
    preview = session.scalar(select(TitleReviewEvidence).where(
        TitleReviewEvidence.oa_item_key == row.oa_item_key,
        TitleReviewEvidence.title_sha256 == title_hash(row.title),
    ).order_by(TitleReviewEvidence.id.desc()).limit(1))
    payload = json.loads(preview.payload_json) if preview else {}
    labeled_primary = _review_primary_file_ids(files, payload)
    title_primary = (_title_primary_file_ids(files, row.title)
                     if _use_title_primary and not labeled_primary and not any(f.file_role == 'official_body' for f in files) else set())
    evidence, signatures, filenames, verified_names = [], [], [], []
    assignment_body = payload.get('body')
    if (payload.get('source') not in {'oa_body_preview', 'verified_local_body'}
            or payload.get('body_truncated') or not isinstance(assignment_body, str)):
        assignment_body = None
    local_assignments, assignment_policy_sha256 = _local_group_assignments(settings, rules, row.title, assignment_body)
    group_assignment = rules.group_assignment(row.title, getattr(row, 'sender', None), local_assignments,
                                              verified_body=assignment_body)
    if group_assignment:
        signatures.append(('configured_group_assignment', group_assignment['id'], assignment_policy_sha256))
    linked_edoc_issuers = _linked_district_edoc_issuers(rules, row.title, payload)
    if linked_edoc_issuers:
        signatures.append(('linked_edoc', payload['forwarded_edoc_evidence']['target_sha256'],
                           payload['forwarded_edoc_evidence']['text_sha256']))
    approval_cover_issuers = set()
    district_inspection_issuer = None
    linked_district_workbook_sender = None
    joint_district_issuers = ()
    exchange_drafting_agency = None
    audit_ledger = False
    linked_rent_notices = ()
    linked_service_workbooks = ()
    linked_ip_worksheet = ()
    linked_team_meeting = _linked_team_meeting_evidence(session, settings, rules, row, payload) if not files else ()
    if linked_team_meeting:
        signatures.append(('linked_team_meeting_evidence', linked_team_meeting))
    linked_policy_meeting = _linked_policy_meeting_evidence(session, settings, rules, row, payload) if not files else ()
    if linked_policy_meeting:
        signatures.append(('linked_policy_meeting_evidence', linked_policy_meeting))
    linked_trademark_training = _linked_trademark_training_evidence(session, settings, rules, row) if not files else ()
    if linked_trademark_training:
        signatures.append(('linked_trademark_training_evidence', linked_trademark_training))
    linked_performance_assessments = _linked_performance_assessment_evidence(session, settings, rules, row.title, files)
    if linked_performance_assessments:
        signatures.append(('linked_performance_assessment_evidence', linked_performance_assessments))
    linked_group_report = _linked_group_reporting_notice(session, settings, rules, row, files)
    if linked_group_report:
        signatures.append(('linked_group_reporting_notice', linked_group_report[1]))
    linked_coinvestment = _linked_group_coinvestment(session, settings, rules, row, files, payload)
    if linked_coinvestment:
        signatures.append(('linked_group_coinvestment', linked_coinvestment[1]))
    completed_roster = _own_completed_roster(settings, rules, row, files, payload)
    if completed_roster:
        signatures.append(('own_completed_roster', completed_roster))
    linked_enterprise_roster = _linked_enterprise_roster_notice(session, settings, row, files)
    if linked_enterprise_roster:
        signatures.append(('linked_enterprise_roster_notice', linked_enterprise_roster))
    resource_submission = False
    ocr_documents = set()
    from oa_knowledge.source_header_evidence import verified_primary_headers
    preferred = {f.id for f in files if f.file_role=='official_body'} or labeled_primary or title_primary
    def normalize_header_issuer(name):
        configured=rules.issuer_matches([name])
        if configured:
            return configured[0][1]['name'] if len(configured)==1 and configured[0][0]=='EXTERNAL' else None
        recognized=list(dict.fromkeys(n for n,_ in _external_evidence(rules,name,[],[])))
        return recognized[0] if len(recognized)==1 else None
    header=verified_primary_headers(settings,files,payload,preferred,normalize_header_issuer)
    dispatch_footer = (verified_primary_headers(settings, files, {}, preferred, normalize_header_issuer,
                                                method='visual_dispatch_footer')
                       if len(preferred) == 1 and '批示' in row.title else None)
    if dispatch_footer and (dispatch_footer['names'] != ['中共澄川市委办公厅']
                            or dispatch_footer['proofs'][0]['page'] != 1):
        dispatch_footer = None
    dispatch_code = None
    municipal_covers = []
    if not header:
        official = {f.id for f in files if f.file_role == 'official_attachment'}
        seal_targets = preferred or (official if len(files) == 1 else set())
        header = (verified_primary_headers(settings, files, {}, seal_targets, normalize_header_issuer, method='visual_seal')
                  or verified_primary_headers(settings, files, {}, seal_targets, normalize_header_issuer, method='visual_imprint')
                  or (verified_primary_headers(settings, files, {}, official, normalize_header_issuer)
                      if not preferred and len(files) == 1 else None))
    signatures.append(('verified_primary_header_binding',header['fingerprint'] if header else None))
    policy_seals = None
    if re.fullmatch(r'.{2,55}项目准入标准[（(]试行[）)]', row.title.strip()):
        sealed = {f.id for f in files if f.file_role in {'official_attachment', 'direct_attachment'}
                  and re.search(r'准入标准.*盖章版.*\.pdf$', f.original_name or '', re.I)}
        own_record = rules.spec['mappings']['self_organization']
        def normalize_own_seal(name):
            return own_record['name'] if re.fullmatch(own_record['issuer_name_pattern'], name) else None
        if len(sealed) >= 2:
            policy_seals = verified_primary_headers(settings, files, {}, sealed, normalize_own_seal, method='visual_seal')
            signatures.append(('verified_policy_seals', policy_seals['fingerprint'] if policy_seals else None))
    if payload.get('verified_attachment_headers'):
        signatures.append(('verified_attachment_headers', title_hash(json.dumps(payload['verified_attachment_headers'],ensure_ascii=False,sort_keys=True)),bool(header)))
    if payload.get('attachment_label_scope') == 'visible_form_fields':
        signatures.append(('review_attachment_labels', title_hash(json.dumps(payload.get('attachment_labels', []), ensure_ascii=False, sort_keys=True))))
    primary_evidence, primary_filenames = [], []
    selected_title_primary = set()
    from oa_knowledge.source_markdown.service import _active_artifact
    for source in files:
        if not _is_relay_form(source.original_name or ""):
            filenames.append(source.original_name or "")
            if source.download_status == 'verified' and source.sha256:
                verified_names.append(source.original_name or "")
        artifact = _active_artifact(session, source)
        signatures.append((source.id, source.sha256, source.download_status,
                           artifact.id if artifact else None, artifact.product_sha256 if artifact else None,
                           source.file_role, source.original_name))
        if not joint_district_issuers and '巡视' in row.title:
            joint_district_issuers = _joint_district_cover_issuers(settings, rules, row.title, source)
            if joint_district_issuers:
                signatures.append(('joint_district_cover', joint_district_issuers))
        if artifact is None and len(files) == 1:
            native_issuer = _unparsed_forwarded_word_issuer(settings, rules, row.title, source)
            if native_issuer:
                approval_cover_issuers.add(native_issuer)
                signatures.append(('unparsed_forwarded_word_issuer', native_issuer))
        if artifact is None or source.download_status != "verified" or artifact.source_sha256 != source.sha256:
            continue
        path = resolve_cache_path(settings, artifact.output_relpath)
        if path.is_file() and sha256_file(path) == artifact.product_sha256:
            text = path.read_text(encoding="utf-8")
            if (not linked_district_workbook_sender and payload.get('source') in {'oa_body_preview', 'verified_local_body'}
                    and not payload.get('body_truncated') and isinstance(payload.get('body'), str)):
                linked_district_workbook_sender = _linked_district_workbook_sender(
                    session, settings, rules, row, source, artifact, payload['body'])
                if linked_district_workbook_sender:
                    signatures.append(('linked_district_workbook_sender', linked_district_workbook_sender))
            if (not district_inspection_issuer and row.title.startswith('【巡视-')
                    and payload.get('source') in {'oa_body_preview', 'verified_local_body'}
                    and not payload.get('body_truncated') and isinstance(payload.get('body'), str)):
                district_inspection_issuer = _district_inspection_request_issuer(
                    rules, row.title, source.original_name, text, payload['body'])
                if district_inspection_issuer:
                    signatures.append(('district_inspection_request', title_hash(payload['body'])))
            if len(files) == 2:
                companion = next(file for file in files if file.id != source.id)
                agency = (_exchange_notice_drafting_agency(rules, row.title, source.original_name,
                                                            companion.original_name, text)
                          if companion.download_status == 'verified' else None)
                if agency:
                    exchange_drafting_agency = agency
            if len(files) == 1:
                linked_ip_worksheet = _linked_ip_worksheet_evidence(session, settings, rules, row.title, source)
                if linked_ip_worksheet:
                    signatures.append(('linked_ip_worksheet_evidence', linked_ip_worksheet))
                linked_rent_notices = _linked_rent_notice_evidence(session, settings, rules, row.title, source, text)
                if linked_rent_notices:
                    signatures.append(('linked_rent_notice_evidence', linked_rent_notices))
                linked_service_workbooks = _linked_service_workbook_evidence(session, settings, rules, row.title, source, text)
                if linked_service_workbooks:
                    signatures.append(('linked_service_workbook_evidence', linked_service_workbooks))
            if row.title == '关于提交示例审计材料的事项':
                own = rules.spec['mappings']['self_organization']['issuer_name_pattern']
                audit_ledger |= bool(
                    re.fullmatch(r'(?:' + own + r')20\d{2}年-20\d{2}年\d{1,2}月项目台账\.xlsx',
                                 source.original_name or '', re.I)
                    and re.search(r'^\|\s*序号\s*\|[^\n]*业务模式[^\n]*放款金额[^\n]*项目状态', text, re.M)
                    and re.search(r'^\|\s*\d+\s*\|[^\n]*售后回租', text, re.M))
            if re.fullmatch(r'关于报送.{3,45}资源梳理表的事项', row.title):
                own = rules.spec['mappings']['self_organization']['issuer_name_pattern']
                if (re.search(r'资源梳理表[（(](?:' + own + r')[）)]\.xlsx?$', source.original_name or '', re.I)
                        and re.search(r'^\|\s*[^|\n]{3,60}资源梳理表\s*\|', text, re.M)
                        and re.search(r'^\|\s*\d+\s*\|[^|\n]+\|[^|\n]*融资租赁[^|\n]*\|\s*金融服务\s*\|', text, re.M)):
                    resource_submission = True
            if '批示' in row.title and source.file_role in {'official_attachment', 'direct_attachment'}:
                municipal_covers.append((source.original_name, text))
                if dispatch_footer and str(source.id) in dispatch_footer['file_ids']:
                    table = re.match(r'\s*<table\b[^>]*>.*?</table>', text, re.S)
                    number = re.search(r'<td>编号</td><td>\s*([^<]+?)\s*</td>', table[0]) if table else None
                    if number and '领导批示办理表' in text[:2400]:
                        dispatch_code = number[1]
                cover = re.fullmatch(r'[（(]([^()（）]{3,45}办公室)[）)]文电法规[科处][_-]文件呈批表\.pdf',
                                     source.original_name or '', re.I)
                opening = re.sub(r'\s+', '', ''.join(_document_header_lines(text)[:2])).translate(
                    str.maketrans('⽂⽰', '文示'))
                if opening.startswith('文件呈批表') and re.fullmatch(r'[^_]{3,45}办公室_文件呈批表\.pdf', source.original_name or ''):
                    cover_title = re.search(r'<td>文件标题</td><td[^>]*>([^<]+)</td>', text)
                    sender = re.search(r'<td>来文单位</td><td[^>]*>\s*([^<]+?)\s*</td>', text)
                    if cover_title and sender and rules.normalize(cover_title[1]) == rules.normalize(row.title):
                        matches = rules.issuer_matches([sender[1]])
                        if len(matches) == 1 and matches[0][0] == 'EXTERNAL':
                            approval_cover_issuers.add(matches[0][1]['name'])
                if cover and opening.startswith('文件呈批表'):
                    matches = rules.issuer_matches([cover[1]])
                    if len(matches) == 1 and matches[0][0] == 'EXTERNAL':
                        approval_cover_issuers.add(matches[0][1]['name'])
            if text.startswith('<!-- source-text: local-windows-ocr -->'):
                ocr_documents.add(text)
                if source.id in title_primary and rules.normalize(row.title) == '提醒函':
                    opening = [re.sub(r'\s+', '', line) for line in _document_header_lines(text.split('\n', 1)[1])]
                    if opening[:4] == ['##第1页', '澄川地区公文交换站', '提醒函', '各公文交换单位：'] and any(
                            line.startswith('我站近期发现') for line in opening[4:7]):
                        approval_cover_issuers.add('澄川地区公文交换站')
            if _is_relay_form(text):
                continue
            if re.search(r'人大.{2,35}代表建议答复的函', row.title):
                caption = re.sub(r'^【文件传阅】|[（(]由[^()（）]+原发[）)]$', '', row.title).strip()
                opening = _document_header_lines(text)[:4]
                if len(opening) == 4:
                    issuer, label, number, heading = (line.lstrip('# ').strip() for line in opening)
                    matches = rules.issuer_matches([issuer])
                    if (len(matches) == 1 and matches[0][0] == 'EXTERNAL'
                            and label in {'A类', 'B类', 'C类'}
                            and re.fullmatch(r'[\u4e00-\u9fff]{2,18}函〔20\d{2}〕\s*\d+号', number)
                            and heading == caption and heading.startswith(issuer + '关于')):
                        text = '\n'.join(opening)
                        selected_title_primary.add(source.id)
            evidence.append(text)
            if (source.file_role == 'official_body' or source.id in labeled_primary or source.id in title_primary
                    or source.id in selected_title_primary) and text.strip():
                primary_evidence.append(text)
                primary_filenames.append(source.original_name or '')
                if source.id in title_primary:
                    selected_title_primary.add(source.id)
    for filename, text in municipal_covers:
        municipal_issuer = _municipal_approval_cover_issuer(rules, row.title, filename, text, dispatch_code=dispatch_code)
        if municipal_issuer:
            approval_cover_issuers.add(municipal_issuer)
    if dispatch_footer:
        signatures.append(('verified_dispatch_footer', dispatch_footer['fingerprint']))
    # A merged dispatch explicitly contains several primary documents. The
    # collector's single "body" designation must not hide the other documents.
    combined_dispatch = bool(re.search(r'[（(][一二三四五六七八九十两0-9]+文合办[）)]', row.title))
    if primary_evidence and not combined_dispatch:
        evidence, filenames = primary_evidence, primary_filenames
    body_context = list(primary_evidence)
    asset_report_notice = bool(re.fullmatch(r'关于发布《[^》]{5,90}资产检查报告整理及归档工作报告》的通知', row.title))
    if not primary_evidence or asset_report_notice:
        if preview:
            body = payload.get('body')
            if (payload.get('source') in {'oa_body_preview', 'verified_local_body'}
                    and isinstance(body, str) and body.strip() and not payload.get('body_truncated')):
                # The preview selects the effective body frame, not the OA shell.
                # Apply the same explicit-label/heading/signature rules as files;
                # generic organization mentions still cannot establish an issuer.
                signatures.append(('review_body', preview.id, title_hash(body)))
                if not _is_relay_form(body):
                    if not primary_evidence:
                        evidence.append(body)
                    body_context.append(body)
    metadata = title_hash(json.dumps([row.title, str(row.initiated_at), str(row.completed_at), action], ensure_ascii=False))
    folder_leaf = names[row.oa_item_key] if names is not None else item_directory_name(session,row)
    digest = title_hash(json.dumps([CLASSIFIER_REVISION, CLASSIFIER_IMPLEMENTATION_SHA256, metadata, signatures, plan.source_sha256, folder_leaf, sorted(title_primary)], ensure_ascii=False))
    cached = session.scalar(select(ArchiveClassificationResult).where(
        ArchiveClassificationResult.plan_id == plan.id, ArchiveClassificationResult.oa_item_key == row.oa_item_key,
        ArchiveClassificationResult.input_sha256 == digest))
    if cached:
        return json.loads(cached.result_json)

    issuers = []
    for body in evidence:
        body = _without_markdown_emphasis(body)
        issuers.extend(rules.body_issuers(body))
        # A known organization alone on a closing line, followed by a date,
        # is a signature. Mentions in paragraphs and OA senders are not.
        # Annexes may follow the signature. Ignore image/seal markup, and
        # inspect standalone known issuer lines throughout the main product.
        lines = [line for line in body.splitlines() if line.strip() and not re.match(r'\s*(?:!\[|<|https?://)',line)]
        for position, line in enumerate(lines):
            name = re.sub(r"[\s#*]", "", line).rstrip('：:')
            if rules.issuer_matches([name]) and re.search(r"(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月", "".join(lines[position+1:position+5])):
                issuers.append(name)
    result = rules.classify(row, action, issuer_names=list(dict.fromkeys(issuers)))
    if (action == 'download' and result['archive_category_id'] == 'UNKNOWN' and policy_seals
            and any(re.search(r'现我部正式对[^。]{5,120}准入标准发文。[^。]{0,30}即日起试行', body)
                    for body in body_context)):
        name = policy_seals['names'][0]
        result.update(archive_category_id='SELF', archive_organization=name, archive_series=None,
                      source_organizations=[name], source_organization_verified=True,
                      classification_status='classified', needs_review=False, matched_rule_id='C02',
                      classification_source='verified_policy_seals',
                      classification_reason='OA正文明确发布试行标准，配套原件印章均核实为本公司',
                      library_header_evidence=policy_seals['proofs'])
    clean_title = re.sub(r'[（(][^（）()\n]{0,100}\d{4}-\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?\s*[）)]\s*$', '', row.title).strip()
    internal_form = bool(re.fullmatch(r'立项申请书|内部事项呈批表(?:\s*[-—–_:：]\s*.+|\s*[（(][^（）()\n]+[）)])?', clean_title))
    primary_form = _self_form_body(rules, row.title, body_context)
    service_reporting = _self_service_reporting(rules, clean_title, evidence)
    reporting_form = (_self_reporting_form(rules, clean_title, evidence) or service_reporting or resource_submission
                      or _monthly_disclosure_forms(rules, clean_title, verified_names, evidence))
    department_brief = _department_brief(rules, clean_title, evidence)
    own = internal_form or primary_form or reporting_form or department_brief or any(pattern.search(rules.normalize(row.title)) for pattern in rules.workflow)
    if (result['archive_category_id']=='UNKNOWN' and not own
            and not _corporate_evidence(rules,row.title,[])
            and not re.search(r'董事会|监事会|办公会|内部事项|业务交接|我司',row.title)):
        headings=list(filenames)
        for text in evidence:
            headings.extend(re.sub(r'^[#*\s]+','',line).strip()for line in _document_header_lines(text))
        primary=[hit for heading in headings if (hit:=rules.primary_group_code(heading))]
        identities={record['id']for _,record in primary}
        dispatch_names = _group_personnel_dispatch(rules, row.title, evidence) if len(identities) > 1 else []
        if len(dispatch_names) > 1:
            result.update(archive_category_id='GROUP', archive_organization=None, archive_series=None,
                matched_rule_id='C03', source_organizations=dispatch_names, source_relationship='multiple_documents',
                source_organization_verified=True, classification_status='classified', needs_review=False,
                classification_source='group_personnel_dispatch',
                classification_reason='多份集团任免通知的抬头与各自文号一致')
        elif len(identities)==1:
            _,record=primary[0]
            result.update(archive_category_id='GROUP',archive_organization=record['name'],archive_series=None,
                matched_mapping_id=record['id'],matched_rule_id='C03',source_organizations=[record['name']],
                source_organization_verified=False,classification_status='classified',needs_review=False,
                classification_source='primary_group_document_code',
                classification_reason='附件自身标题或主文页首具有唯一集团正式文号；参考文件不改变来源')
    # Several verified external co-issuers remain external; their individual
    # names are metadata, not a new project/theme directory.
    if action == "download" and issuers and result['archive_category_id']!='PUBLICATION' and result.get('classification_source')not in {'primary_group_document_code','primary_external_document_code','group_personnel_dispatch'}:
        matches = [rules.issuer_matches([name]) for name in set(issuers)]
        flattened = [match for group in matches for match in group]
        if all(matches) and len({mapping['id'] for _,mapping in flattened}) > 1 and all(category=='EXTERNAL' for category,_ in flattened):
            result.update(archive_category_id='EXTERNAL',archive_organization=None,archive_bucket='联合来文',
                source_organizations=list(dict.fromkeys(mapping['name'] for _,mapping in flattened)),
                classification_source='body_joint_issuers',classification_status='classified',needs_review=False,
                source_organization_verified=True,
                classification_reason='多个已核实的外部联合发文单位')
    transmitted = bool(re.search(r"文件传阅|转发|传阅|关于(?:印发|发布|实施)", row.title))
    context_owners = _corporate_evidence(rules, row.title, body_context) if body_context else []
    foreign_context = (_unknown_body_owner(rules, body_context)
                       or any(category != 'SELF' for category, _ in context_owners)
                       or bool(_external_evidence(rules, '', [], body_context))
                       or any(not rules.issuer_matches([name]) or any(category != 'SELF' for category, _ in rules.issuer_matches([name]))
                              for body in body_context for name in rules.body_issuers(body)))
    primary_request = not foreign_context and _own_request_body(row.title, body_context)
    internal_minutes = not foreign_context and _internal_minutes(rules, row.title, body_context, evidence)
    audit_ledger_request = audit_ledger and any(
        re.search(r'根据审计要求[^。]{0,100}补充.{0,20}租赁台账[^。]{0,100}经分管领导审批后[^。]{0,45}报给我', body)
        for body in body_context)
    internal_records = (not foreign_context and result['archive_category_id'] == 'UNKNOWN' and not issuers
                        and (audit_ledger_request or linked_rent_notices or linked_service_workbooks or linked_performance_assessments
                             or linked_ip_worksheet or linked_team_meeting or linked_policy_meeting or linked_trademark_training
                             or _internal_records_workflow(rules, row.title, body_context, evidence)))
    self_codes = [record['document_code_pattern'] for category, record in rules.records if category == 'SELF' and record.get('document_code_pattern')]
    body_internal = primary_form or (not foreign_context and (primary_request or (result['archive_category_id'] == 'UNKNOWN' and not issuers
        and (_internal_body_context(row.title, body_context, self_codes) or _project_application_body(clean_title, body_context)
             or _internal_contract_consultation(rules, row.title, body_context, evidence) or internal_minutes
             or internal_records))))
    if body_internal:
        own = True
    if action == "download" and own and (internal_form or not transmitted or (asset_report_notice and internal_records)) and result["archive_category_id"] != "PUBLICATION" and result.get('classification_source')not in {'primary_group_document_code','primary_external_document_code'}:
        organization = rules.spec["mappings"]["self_organization"]
        result.update(archive_category_id="SELF", archive_organization=organization["name"],
            archive_series=None, matched_rule_id="C02", matched_mapping_id=organization['id'],
            classification_source="self_reporting_form" if reporting_form else "department_brief_header" if department_brief else "internal_form_owner" if primary_form else "internal_body_context" if body_internal else "self_workflow",
            source_organizations=[organization['name']],source_organization_verified=bool(primary_form or reporting_form),source_evidence_level='body_form' if primary_form or reporting_form else 'document_header' if department_brief else 'body_context' if body_internal else 'workflow',
            classification_reason="表格服务主体或主办单位与事项标题明确为本公司" if service_reporting else "填报单位与事项标题明确为本公司" if reporting_form else "部门简报标题与附件抬头一致，命中本公司流程规则" if department_brief else "正文有本公司抬头及明确审批表单" if primary_form else "正文明确为本公司办理申请、报送或内部员工安排" if body_internal else "本公司办理的业务或经营管理事项", classification_status="classified", needs_review=False)
    elif action == "download" and result["archive_category_id"] == "UNKNOWN" and not issuers:
        # Supplement metadata with each attachment's own heading/document code.
        candidates = []
        for heading in [row.title,*filenames]:
            matched=rules._prefix_matches(rules.normalize(heading))
            if len(matched)>1 and all(category=='EXTERNAL' for category,_ in matched):
                for _,mapping in matched:
                    candidates.append({**result,'archive_category_id':'EXTERNAL','archive_organization':mapping['name'],
                        'archive_series':None,'classification_status':'classified','needs_review':False})
        from types import SimpleNamespace
        body_headings = []
        for text in evidence:
            for line in _document_header_lines(text):
                heading = re.sub(r"^[#*\s]+", "", line).strip()
                if re.match(r"(?:根据|按照|依据|引用|参照)", heading):
                    continue
                has_code = any(mapping.get("document_code_pattern") and re.match(
                    r"(?:" + mapping["document_code_pattern"] + r")\s*[\[〔【(]", heading)
                    for _, mapping in rules.records)
                if has_code or rules._prefix_matches(heading):
                    body_headings.append(heading)
        for heading in filenames + body_headings:
            proxy = SimpleNamespace(title=heading, initiated_at=row.initiated_at, completed_at=row.completed_at,
                workitem_id_text=row.workitem_id_text, oa_item_key=row.oa_item_key)
            candidate = rules.classify(proxy, "download")
            if candidate["archive_category_id"] != "UNKNOWN":
                candidates.append(candidate)
        identities = {(x["archive_category_id"], x.get("archive_organization"), x.get("archive_series")) for x in candidates}
        if len(identities) == 1:
            result = {**candidates[0], "original_title": row.title, "classification_source": "attachment_heading_or_code"}
        elif identities and all(identity[0]=='EXTERNAL' for identity in identities):
            result.update(archive_category_id='EXTERNAL',archive_organization=None,archive_bucket='联合来文',
                source_organizations=sorted({identity[1] for identity in identities if identity[1]}),
                classification_source='attachment_joint_codes',classification_status='classified',needs_review=False,
                classification_reason='多个正式外部文号或明确发文标题')
        elif len(identities)>1:
            result.update(classification_reason='多个附件来源冲突',needs_review=True)

    learning=rules.spec.get('learning_materials',{})
    party_study = re.search(r'(?:党工委|党委|(?:市委|区委)?常委会).{0,40}学习(?:材料|资料)', row.title)
    study_compilation = confirmed_study_compilation(row.title, evidence, learning.get('body_pattern', r'(?!)'))
    if result['archive_category_id']=='UNKNOWN' and learning.get('title_pattern') and (re.search(learning['title_pattern'],row.title) or party_study or study_compilation):
        # Meeting arrangements and blank sign-in sheets are not study texts.
        confirmed=[text for text in evidence if len(text)>300 and re.search(learning.get('body_pattern',r'(?!)'),text)]
        if confirmed and '冲突' not in result.get('classification_reason',''):
            result.update(archive_category_id='PUBLICATION',archive_organization=None,
                archive_series=learning['series'],source_organizations=[],classification_status='classified',needs_review=False,
                classification_source='learning_title_and_body',classification_reason='明确学习材料标题且附件包含理论学习正文',matched_rule_id='C01')
            if study_compilation:
                result['library_study_compilation_confirmed'] = True
    routing=rules.spec.get('external_routing',{})
    if completed_roster and result['archive_category_id'] == 'UNKNOWN' and not issuers and '冲突' not in result.get('classification_reason', ''):
        mapping = rules.spec['mappings']['self_organization']
        result.update(archive_category_id='SELF', archive_organization=mapping['name'], archive_series=None,
            source_organizations=[mapping['name']], source_organization_verified=True, classification_status='classified',
            needs_review=False, classification_source='own_completed_roster', matched_rule_id='C02',
            matched_mapping_id=mapping['id'], classification_reason='正文要求本公司部门填报，核验原表与提交版仅本公司一行按要求填写')
    if (linked_group_report or linked_coinvestment) and result['archive_category_id'] == 'UNKNOWN' and not issuers and '冲突' not in result.get('classification_reason', ''):
        mapping = (linked_group_report or linked_coinvestment)[0]
        result.update(archive_category_id='GROUP', archive_organization=mapping['name'], archive_series=None,
            source_organizations=[mapping['name']], source_organization_verified=True, classification_status='classified',
            needs_review=False, classification_source='linked_group_reporting_notice' if linked_group_report else 'linked_group_coinvestment',
            matched_rule_id='C03', matched_mapping_id=mapping['id'],
            classification_reason=('同主题同日请示明确按金服通知报送，双方核验原表哈希一致' if linked_group_report
                                   else '项目方案负责人、跟投额度和执行主体与星达金服当日正式跟投细则相互印证'))
    if result['archive_category_id']=='UNKNOWN' and routing.get('enabled'):
        corporate=_corporate_evidence(rules,row.title,evidence)
        if (result.get('classification_reason') == '多个附件来源冲突'
                and re.fullmatch(r'关于提供.{2,35}项目电子档案或复印件的通知', row.title)):
            for body in body_context:
                notice = body.split('<', 1)[0].strip()
                signature = re.search(r'\n\s*([\u4e00-\u9fff]{2,25})合成反馈部\s*$', notice)
                if (signature and '提交风控中心作为检查底稿' in notice
                        and re.search(r'向' + re.escape(signature[1]) + r'合成反馈部提交相关电子档案或复印件', notice)):
                    matches = rules.issuer_matches([signature[1]])
                    if len(matches) == 1 and matches[0][0] == 'GROUP':
                        corporate = matches
                        result['classification_reason'] = '正文签署部门与材料接收部门一致'
        # An explicit company board/document heading can resolve conflicts
        # caused by ancillary reference attachments in the same OA package.
        title_corporate=_corporate_evidence(rules,row.title,[])
        if len(title_corporate)==1:
            corporate=title_corporate
        if len(corporate)==1 and (title_corporate or '冲突' not in result.get('classification_reason','')):
            category,record=corporate[0]
            result.update(archive_category_id=category,archive_organization=record['name'],archive_series=None,
                source_organizations=[record['name']],classification_status='classified',needs_review=False,
                classification_source='corporate_issuer',classification_reason='明确的本公司或集团机构及其党群组织发文',
                matched_rule_id='C02' if category=='SELF' else 'C03')
        elif len(corporate)>1:
            result.update(classification_reason='多个企业发文主体来源冲突',needs_review=True)
    if result['archive_category_id']=='UNKNOWN' and routing.get('enabled'):
        hints=_external_evidence(rules,row.title,filenames,[text for text in evidence if text not in ocr_documents])
        used_linked_edoc = linked_edoc_issuers and not hints
        if used_linked_edoc:
            hints = [(agency, True) for agency in linked_edoc_issuers]
        used_joint_district_cover = joint_district_issuers and not hints
        if used_joint_district_cover:
            hints = [(agency, True) for agency in joint_district_issuers]
        used_exchange_drafting_agency = exchange_drafting_agency and not hints
        if used_exchange_drafting_agency:
            hints = [(exchange_drafting_agency, True)]
        used_district_inspection = district_inspection_issuer and not hints
        if used_district_inspection:
            hints = [(district_inspection_issuer, True)]
        used_linked_district_workbook = linked_district_workbook_sender and not hints
        if used_linked_district_workbook:
            hints = [('澄川开发区国资局', True)]
        used_linked_enterprise_roster = linked_enterprise_roster and not hints
        if used_linked_enterprise_roster:
            hints = [('澄川开发区国资局', True)]
        if not hints and len(approval_cover_issuers) == 1:
            hints = [(next(iter(approval_cover_issuers)), True)]
        native_names = {name for name, _ in hints}
        for name, verified in _external_evidence(rules, '', [], [text for text in evidence if text in ocr_documents]):
            matches = rules.issuer_matches([name])
            if name in native_names:
                hints.append((name, verified))
            elif len(matches) == 1 and matches[0][0] == 'EXTERNAL':
                hints.append((matches[0][1]['name'], verified))
        corporate_issuer=any(re.search(r'公司|集团',name)for name in issuers)
        conflict=bool(re.search(r'冲突|多个独立|多个.*系列',result.get('classification_reason','')))
        if hints and not corporate_issuer and not conflict:
            names=list(dict.fromkeys(name for name,_ in hints))
            result.update(archive_category_id='EXTERNAL',archive_organization=names[0] if len(names)==1 else None,
                archive_series=None,source_organizations=names,classification_status='classified',needs_review=False,
                source_organization_verified=any(verified for _,verified in hints),classification_source='external_heading_or_signature',
                classification_reason=('OA原协同公文交换表标题一致，来文单位明确列明三家区级机构'
                                       if used_linked_edoc else '原件公文交换表标题一致，来文单位明确列明三家区级机构'
                                       if used_joint_district_cover else '正文明确要求报送我局，截止日期与附件所列牵头单位一致'
                                       if used_district_inspection else '公文交换表拟文单位、分送文件标题与报送截止日期相互印证'
                                       if used_exchange_drafting_agency else '同一专项工作的后续通知明确来文单位，联系人及报送表内容一致'
                                       if used_linked_district_workbook else '同日同题通知明确由区国资局发出，单行名册与来文附表完全一致'
                                       if used_linked_enterprise_roster else '正式机构标题或正文落款识别到外部发文机关'),matched_rule_id='C04')
        elif ((routing.get('transmission_fallback') and '【文件传阅】' in row.title)
              or (routing.get('original_sender_fallback') and re.search(r'[（(]由[^()（）\r\n]{1,60}原发[）)]\s*$',row.title))) and not corporate_issuer and not conflict:
            result.update(archive_category_id='EXTERNAL',archive_organization=None,archive_series=None,
                source_organizations=[],classification_status='source_pending',needs_review=True,
                source_organization_verified=False,classification_source='transmission_title' if '【文件传阅】'in row.title else'original_sender_title',matched_rule_id='C04',
                classification_reason='文件传阅或原发标记事项优先归外部来文；具体发文机构仍待正文核实')

    if routing.get('enabled') and not combined_dispatch and result['archive_category_id'] in {'UNKNOWN','EXTERNAL'}:
        if header:
            declared=header['names']
            proof_method = header['proofs'][0]['method']
            reason = {'visual_seal': '已核验主文原图印章和落款',
                      'visual_imprint': '已核验主文原图落款或印发栏及日期'}.get(proof_method, '已核验主文原图红头，使用完整发文机构名称')
            result.update(archive_category_id='EXTERNAL',archive_organization=declared[0] if len(declared)==1 else None,
                archive_series=None,source_organizations=declared,classification_status='classified',needs_review=False,
                source_organization_verified=True,classification_source='verified_primary_header',matched_rule_id='C04',
                classification_reason=reason,
                library_primary_basis='verified_header',library_primary_file_ids=header['file_ids'],
                library_header_evidence=header['proofs'])

    if (group_assignment and not issuers and not combined_dispatch
            and (result['archive_category_id'] == 'UNKNOWN'
                 or result.get('classification_source') in {'transmission_title', 'original_sender_title'})
            and not re.search(r'冲突|多个独立|多个.*系列', result.get('classification_reason', ''))):
        result.update(archive_category_id='GROUP', archive_organization=group_assignment['name'], archive_series=None,
            source_organizations=[group_assignment['name']] if group_assignment['name'] else [], source_organization_verified=False,
            classification_status='classified', needs_review=False, classification_source='configured_group_assignment',
            source_evidence_level='configured_assignment', matched_rule_id='C03', matched_mapping_id=group_assignment['id'],
            classification_reason='OA转办人、事项标题与原发人或核验正文同时命中用户确认的集团交办规则')

    if combined_dispatch and result['archive_category_id'] == 'EXTERNAL':
        # A configured issuer found first must not mask a second formal issuer
        # absent from the mapping table. Use the same heading/signature evidence
        # rules already used for ordinary external incoming documents.
        # Limit additions to the document opening. Closing imprint offices and
        # institutions mentioned in a short report are not additional issuers.
        openings = ['\n'.join(_document_header_lines(text)[:3]) for text in evidence]
        hints = _external_evidence(rules, '', filenames, openings)
        def canonical_issuer(name):
            matches = rules.issuer_matches([name])
            return matches[0][1]['name'] if len(matches) == 1 else name
        def named_in_dispatch(name):
            if name in row.title:
                return True
            local = re.sub(r'^(?:中共|中国共产党)?(?:澄川开发区|澄川市星浦区|星浦区)', '', name)
            if local != name and len(local) > 2 and ('区' + local) in row.title:
                return True
            return any(re.search(record['issuer_name_pattern'], row.title)
                       for _, record in rules.issuer_matches([name]))
        joint_names = list(dict.fromkeys(canonical_issuer(name) for name in
            [*result.get('source_organizations', []), *(name for name, _ in hints if named_in_dispatch(name))]))
        if len(joint_names) > 1:
            result.update(archive_organization=None, archive_bucket='联合来文',
                source_organizations=joint_names, classification_source='combined_dispatch_issuers',
                source_organization_verified=any(verified for _, verified in hints),
                classification_reason='合办事项各文件具有明确发文抬头或落款',
                classification_status='classified', needs_review=False)

    category = result["archive_category_id"]
    if category != "EXCLUDED":
        parts = [CATEGORIES[category]]
        if category == "GROUP":
            parts.append(safe_segment(result.get("archive_organization") or result.get("archive_bucket") or "其他机构"))
        elif category == "EXTERNAL":
            region,agency=_external_location(result,rules.spec)
            result['archive_region']=region
            parts.append(region)
            if routing.get('enabled'):
                result['archive_agency']=agency
                parts.append(safe_segment(agency))
        elif category == "PUBLICATION":
            parts.append(safe_segment(result.get("archive_series") or "学习参考"))
        parts.extend([safe_segment(result["archive_year"]), folder_leaf])
        result["virtual_archive_path"] = "/".join(parts)
    if selected_title_primary and result.get('needs_review', True):
        fallback = classify_library_item(session, settings, row, action, plan=plan, names=names, _use_title_primary=False, persist=persist)
        if not fallback.get('needs_review', True):
            result = {**fallback, 'library_title_match_fallback_file_ids':
                      [str(identity) for identity in sorted(selected_title_primary)]}
            selected_title_primary.clear()
    if result.get('classification_status') == 'source_pending' and result['archive_category_id'] == 'EXTERNAL':
        request = payload.get('body')
        if (payload.get('source') not in {'oa_body_preview', 'verified_local_body'} or payload.get('body_truncated')
                or not isinstance(request, str)):
            request = None
        if _government_circulation_category(rules, row.title, evidence):
            result.update(classification_status='classified', needs_review=False,
                          classification_source='government_circulation_category',
                          classification_reason='标题与附件相互印证，确定为政府工作安排、议定事项或批示')
        elif _external_reporting_category(rules, row.title, evidence, request):
            result.update(classification_status='classified', needs_review=False,
                          classification_source='external_reporting_category',
                          classification_reason='转办标题与政府通知、监管报送表或审计材料要求相互印证')
    result.update(library_revision=CLASSIFIER_REVISION, library_implementation_sha256=CLASSIFIER_IMPLEMENTATION_SHA256, library_metadata=metadata)
    if selected_title_primary and not combined_dispatch and result.get('library_primary_basis')!='verified_header':
        result.update(library_primary_basis='exact_title_filename',
                      library_primary_file_ids=[str(identity) for identity in sorted(selected_title_primary)])
    record = ArchiveClassificationResult(plan_id=plan.id, oa_item_key=row.oa_item_key, input_sha256=digest,
        result_json=json.dumps(result,ensure_ascii=False))
    if persist:
        session.add(record); session.flush()
    return result


def source_directory(decision: dict) -> Path:
    """A source directory ends in initiation date and original OA title."""
    if not decision.get("virtual_archive_path"):
        raise ValueError("excluded items have no active library directory")
    return Path(decision["virtual_archive_path"])


def publish_library_index(session, settings, item, manifest, decision):
    import os
    import yaml
    from datetime import datetime, timezone
    from urllib.parse import quote
    from oa_knowledge.archive.writer import atomic_write_bytes
    from oa_knowledge.db.models import MarkdownExport
    from oa_knowledge.markdown_export.render import SCHEMA_VERSION
    from oa_knowledge.markdown_relocation import retire_rendered_output
    from oa_knowledge.source_roles import MARKDOWN_SOURCE_ROLES
    files=list(session.scalars(select(ArchivedFile).where(ArchivedFile.oa_item_id==item.id,
        ArchivedFile.file_role.in_(MARKDOWN_SOURCE_ROLES)).order_by(ArchivedFile.id)))
    exports={record.source_file_id:record for record in session.scalars(select(MarkdownExport).where(
        MarkdownExport.oa_item_id==item.id,MarkdownExport.document_kind=='attachment'))}
    if attachment_only_library(session):
        # Completion is a database fact, independent of a generated index.
        remaining = sum(not (exports.get(source.id) and exports[source.id].status == 'success'
            and (settings.workspace_root / exports[source.id].markdown_relpath).is_file()
            and sha256_file(settings.workspace_root / exports[source.id].markdown_relpath) == exports[source.id].markdown_sha256)
            for source in files)
        if not files and not manifest.no_attachment_confirmed:
            remaining += 1
        if manifest.processing_status not in {'downloaded','no_attachment'}:
            remaining += 1
        return settings.markdown_root / source_directory(decision), remaining
    destination=settings.markdown_root/source_directory(decision)/'_index.md'
    from oa_knowledge.markdown_classification import classify_document
    heading_type=classify_document(item.title)
    tags=set()if heading_type.needs_review else {heading_type.document_type}
    lines=[]; remaining=0
    for source in files:
        exported=exports.get(source.id)
        display=(source.original_name or '').replace('\\','\\\\').replace('[',r'\[').replace(']',r'\]')
        original=settings.data_root/source.local_relpath if source.local_relpath else None
        original_link=quote(os.path.relpath(original,destination.parent).replace(os.sep,'/'),safe='/') if original else None
        if exported and exported.status=='success':
            target=settings.workspace_root/exported.markdown_relpath
            if target.is_file() and sha256_file(target)==exported.markdown_sha256:
                metadata=yaml.safe_load(target.read_text(encoding='utf8')[4:].split('\n---\n',1)[0])
                tags.update(metadata.get('tags',[]))
                link=quote(os.path.relpath(target,destination.parent).replace(os.sep,'/'),safe='/')
                lines.append(f'- [{display}]({link})'+(f' · [原件]({original_link})'if original_link else ''))
                continue
        remaining+=1
        status=exported.status if exported else '待转换'
        lines.append(f'- {display}：{status}'+(f' · [原件]({original_link})'if original_link else ''))
    if not files:
        lines.append('- 无附件（已确认）。'if manifest.no_attachment_confirmed else '- 附件清单尚未确认。')
        remaining+=not manifest.no_attachment_confirmed
    complete=remaining==0 and manifest.processing_status in {'downloaded','no_attachment'}
    metadata={key:decision.get(key)for key in ('archive_category_id','archive_organization','archive_series',
        'archive_region','archive_year','source_organizations','classification_version','classification_source',
        'classification_reason','classification_status','needs_review','virtual_archive_path','library_revision')}
    metadata.update(title=item.title,oa_item_key=str(item.oa_item_key),source_channel='done',managed_by='oaradar',
        tags=sorted(tags),archive_status=manifest.processing_status,delivery_status='complete'if complete else'incomplete',
        initiated_at=item.initiated_at.isoformat()if item.initiated_at else None)
    text='---\n'+yaml.safe_dump(metadata,allow_unicode=True,sort_keys=False).rstrip()+'\n---\n\n# '+item.title+'\n\n## 附件\n\n'+'\n'.join(lines)+'\n'
    relative=destination.relative_to(settings.workspace_root).as_posix()
    record=session.scalar(select(MarkdownExport).where(MarkdownExport.oa_item_id==item.id,
        MarkdownExport.document_kind=='item_index',MarkdownExport.schema_version==SCHEMA_VERSION))
    old_relpath=record.markdown_relpath if record else None
    old_sha256=record.markdown_sha256 if record else None
    if record is None:
        record=MarkdownExport(oa_item_id=item.id,document_kind='item_index',schema_version=SCHEMA_VERSION,
            source_relpath=item.archive_relpath or '',source_sha256=title_hash(item.oa_item_key),
            markdown_relpath=relative,parse_engine='item_index',parse_engine_version=CLASSIFIER_REVISION,
            parse_config_hash=decision['classification_version'])
        session.add(record)
    atomic_write_bytes(text.encode('utf8'),settings.workspace_root,relative)
    record.markdown_relpath=relative;record.markdown_sha256=title_hash(text);record.status='success'
    record.generated_at=datetime.now(timezone.utc)
    if old_relpath and old_sha256:retire_rendered_output(settings,old_relpath,old_sha256,relative,record.markdown_sha256)
    session.flush()
    return destination,remaining
