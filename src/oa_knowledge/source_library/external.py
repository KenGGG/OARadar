"""External and government/public-institution issuer evidence helpers."""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

from sqlalchemy import select

from oa_knowledge.archive.integrity import sha256_file
from oa_knowledge.db.models import ArchivedFile, OAItem, TitleReviewEvidence
from oa_knowledge.runtime_paths import resolve_cache_path
from oa_knowledge.source_evidence import (
    abbreviated_party_signatures,
    dated_issuer_line,
    prefer_signed_office,
    split_dated_issuers,
)
from oa_knowledge.title_screening import title_hash
from oa_knowledge.source_library.issuer_documents import (
    administrative_issuers, clean_line, company_notice_issuers, notice_issuers, relayed_issuers,
)
from oa_knowledge.source_library.issuer_patterns import (
    compile_external_patterns,
)
from oa_knowledge.source_library.text_helpers import (
    _document_header_lines,
    single_form_fields,
)


def _external_evidence(rules, title, filenames, bodies, *, extra_explicit_names: tuple[str, ...] = ()):
    """Recognize explicit government headings/signatures, never body mentions."""
    area = rules.regional.terms
    profile = rules.regional
    meeting_prefix = '|'.join(map(re.escape, profile.meeting_code_prefixes)) or '(?!)'
    prefixes = tuple(p for region in profile.regions for p in region.prefixes)
    patterns = compile_external_patterns(tuple(sorted(set(profile.issuers) | set(extra_explicit_names))), prefixes, profile.terms)
    explicit_names = patterns.explicit_names
    region = patterns.region
    long_office = patterns.long_office
    organization = patterns.organization
    joint_signature = patterns.joint_signature
    date_pattern = patterns.date_pattern
    found = []
    configured = [(record, re.compile(record['issuer_name_pattern'])) for category, record in rules.records
                  if category == 'EXTERNAL' and record.get('issuer_name_pattern')]
    def registered(value, *, signature=False):
        for record, pattern in configured:
            match = pattern.match(value)
            if match and (match.end() == len(value) or (not signature and re.match(r'\s*(?:关于|文件|通知|公告|函)', value[match.end():]))):
                found.append((record['name'], signature))
    valid = patterns.valid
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
        match = patterns.heading_org.match(value)
        if match and valid(match.group()) and re.match(r'\s*(?:关于|转发|印发|文件|通知|公告|函|[、与和及]|$)',value[match.end():]):
            found.append((match.group(),False))
    display_caption = re.sub(r'^【\d{1,2}月\d{1,2}日】\s*', '', rules.normalize(title))
    command_group = area and re.fullmatch(
        fr'({re.escape(area.city)}市[\u4e00-\u9fff]{{2,30}}指挥部办公室[\u4e00-\u9fff]{{2,16}}组)关于.{{4,75}}的通知', display_caption)
    if command_group and any(
            re.fullmatch(r'\(正文\)\s*' + re.escape(display_caption) + r'\s*\.ceb', rules.normalize(name), re.I)
            for name in filenames):
        found.append((command_group[1], False))
    heading(rules.normalize(title), display_title=True)
    for name in filenames:heading(rules.normalize(name), display_title=True)
    for body in bodies:
        body_start = len(found)
        inline_imprints = []
        lines=[clean_line(line) for line in body.splitlines()
               if line.strip() and not re.match(r'\s*(?:!\[|<|https?://)',line)]
        found.extend(notice_issuers(rules, title, lines, body, patterns))
        found.extend(administrative_issuers(rules, title, lines, patterns))
        found.extend(company_notice_issuers(rules, title, lines, patterns))
        for n, line in enumerate(lines[:16]):
            misplaced = re.fullmatch(r'((?:中共|中国共产党|共青团)?' + region + r')文件([\u4e00-\u9fff]{1,30}(?:办公室|委员会|局|厅))', line)
            if misplaced:
                corrected = misplaced[1] + misplaced[2]
                if corrected in lines[-16:] and organization.fullmatch(corrected) and valid(corrected):
                    # Correct a red-heading layout marker only when the
                    # independently extracted closing signature confirms it.
                    lines[n] = corrected
        found.extend(relayed_issuers(rules, title, lines, patterns))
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
        for name, imprint in split_dated_issuers(lines, organization, valid, date_pattern, region, area):
            if imprint:
                inline_imprints.append((name, True))
            else:
                found.append((name, True))
        meeting_code = re.search(r'((?:' + meeting_prefix + r')\s*[〔\[]20\d{2}[〕\]]\s*\d+\s*号)', title)
        for n,line in enumerate(lines):
            if n >= len(lines) - 8:
                office = re.fullmatch(r'(' + region + r'审计局派驻区管企业)\s*(审计专员办事处)',
                                      ''.join(lines[n:n+2]))
                if office and n + 2 < len(lines) and re.match(date_pattern, lines[n+2]):
                    found.append((''.join(office.groups()), True))
            filing = re.fullmatch(r'(区政府办)会务科\s*办文编号[:：]\s*((?:' + meeting_prefix + r')\s*[〔\[]20\d{2}[〕\]]\s*\d+\s*号)', line)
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
            museum_invitation = (area is not None and
                '邀请函' in title and lines[0] == '邀请函'
                and re.fullmatch(fr'{area.city}[\u4e00-\u9fff]{{2,18}}博物馆', name)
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
        found[body_start:] = prefer_signed_office(found[body_start:], lines, region, date_pattern, profile.terms)
        found.extend(abbreviated_party_signatures(lines, date_pattern, include_imprints=not found[body_start:], terms=area))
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
        if area and (not found[body_start:] and re.search(fr'【{area.district}督查〔20\d{{2}}〕第\d+期】', title)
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
        if area and f'{area.city}开发区' in scope and f'{area.district}区' in scope:
            scope = f'{area.city}开发区{area.district}区'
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
        normalized.append((profile.aliases.get(name, name), signed))
    return normalized



_ADMIN_PREFIX = re.compile(r"[一-龥]{2,10}?(?:开发区|省|市|区)")


def _issuer_location(name, configured_regions):
    body = name.removeprefix("中共")
    # A local profile can map alternative jurisdictions to one archive directory.
    compact = re.sub(r"[、，,]", "", body)
    for region in configured_regions:
        if any(marker in name for marker in region.markers):
            prefix = max((p for p in region.prefixes if compact.startswith(p)), key=len, default="")
            label = compact[len(prefix):] if prefix else name
            if label.startswith("委"):
                label = region.name[-1] + label
            return region.name, label

    # For an explicit administrative heading, preserve the most specific named
    # jurisdiction. Prefer a civil district to a co-signing development zone.
    divisions = []
    while match := _ADMIN_PREFIX.match(body):
        divisions.append(match.group())
        body = body[match.end():].lstrip("、，,")
    if not divisions:
        return "其他机构", name
    order = {"区": 0, "市": 2, "省": 3}
    division = min(divisions, key=lambda value: 1 if value.endswith("开发区") else order[value[-1]])
    label = division[-1] + body if body.startswith("委") else body
    return division, label or name


def _external_location(result, spec, configured_regions=()):
    names = dict.fromkeys(filter(None, [result.get("archive_organization"), *result.get("source_organizations", [])]))
    aliases = spec.get("external_routing", {}).get("agency_labels", {})
    regions, labels = set(), set()
    for name in names:
        region, label = _issuer_location(name, configured_regions)
        regions.add(region)
        labels.add(aliases.get(name) or label)
    region = next(iter(regions)) if len(regions) == 1 else "其他机构"
    agency = next(iter(labels)) if len(labels) == 1 else "联合发文" if labels else "机构待确认"
    return region, agency


def _joint_district_cover_issuers(settings, rules, title, source):
    from markdownify import markdownify
    from oa_knowledge.runtime_paths import resolve_original_path

    area = rules.regional.terms
    if area is None:
        return ()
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
    return (f'中共{area.city}市{area.district}区委', f'中共{area.city}开发区工委', f'{area.city}开发区管委会')



def _linked_district_edoc_issuers(rules, title, payload):
    from oa_knowledge.collector.review import district_exchange_fields, forwarded_edoc_caption

    area = rules.regional.terms
    if area is None:
        return ()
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
    return (f'中共{area.city}市{area.district}区委', f'中共{area.city}开发区工委', f'{area.city}开发区管委会')



def _municipal_approval_cover_issuer(rules, title, filename, body, *, dispatch_code=None):
    area = rules.regional.terms
    if area is None:
        return None
    caption = re.sub(r'^【文件传阅】\s*', '', rules.normalize(title))
    if (not re.fullmatch(r'[^\n]{2,130}(?:上所作批示|上的批示)', caption)
            or rules.normalize(filename or '') != caption + ' - 文件呈批表.pdf'):
        return None
    opening = _document_header_lines(body)
    if not opening or opening[0].lstrip('# ').strip() != '文件呈批表':
        return None
    table = re.search(r'<table\b[^>]*>.*?</table\s*>', body, re.I | re.S)
    if not table:
        return None
    fields = single_form_fields(table[0], ('文件标题', '来文单位', '来文文号'))
    quotes = str.maketrans('“”', '""')
    if (rules.normalize(fields.get('文件标题', '')).translate(quotes) != caption.translate(quotes)
            or not re.fullmatch(r'[\u4e00-\u9fff]{2,12}批[\[〔]20\d{2}[\]〕]\s*\d+号', fields.get('来文文号', ''))):
        return None
    if fields.get('来文单位') in {'市委办公厅', f'中共{area.city}市委办公厅'}:
        return f'中共{area.city}市委办公厅'
    brackets = str.maketrans('〔〕', '[]')
    summary = re.search(fr'<td(?:\s+[^>]*)?>\s*【内容摘要】(?:中共{area.city}市委办公厅|市委办公厅)转来([^。<]+)', table[0])
    if (dispatch_code and fields['来文文号'].translate(brackets) == dispatch_code.translate(brackets)
            and re.fullmatch(r'[\u4e00-\u9fff]{2,12}同志处', fields.get('来文单位', '')) and summary
            and rules.normalize(summary[1]).translate(quotes) == caption.replace('上所作批示', '上的批示').translate(quotes)):
        return f'中共{area.city}市委办公厅'
    return None



def _external_reporting_category(rules, title, bodies, request):
    area = rules.regional.terms
    caption = rules.normalize(title)
    if not re.search(r'[（(]由[^()（）\n]+原发[）)]\s*$', title):
        return False
    if area and re.fullmatch(r'关于明确区属国企(?:规范化)?简称的通知', caption):
        return any(re.search(r'<td>文件标题</td>\s*<td(?:\s+[^>]*)?>\s*' + re.escape(caption) + r'\s*</td>', body)
                   and all(label in body for label in ('发文呈批表', f'{area.city}开发区、{area.district}区', '现就区属国企规范化简称明确', '文电法规科'))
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
    area = rules.regional.terms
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
        if area and (caption.startswith(f'{area.district}区') and caption.endswith('疫情防控三级督查工作指引')
                and any(rules.normalize(line.lstrip('# ')) == caption for line in _document_header_lines(body)[:3])
                and all(label in body for label in ('挂点区领导', '镇街', '村社干部'))):
            return True
        if (re.fullmatch(r'关于[^\n]{0,8}规范会议纪要及议定事项代拟稿的报送工作的通知', caption)
                and '为进一步规范会议纪要及议定事项代拟稿的报送工作' in body
                and all(label in body for label in ('区主要领导', '区委办', '开发区党政办', '区政府办'))):
            return True
    return False



def _workbook_caption(rules, filename):
    match = re.fullmatch(
        r'附件\d+\s*:\s*(?:每[日周月季年])?([\u4e00-\u9fff]{2,40}表)(?:\(非涉密\))?\.xlsx',
        rules.normalize(filename or ''), re.I,
    )
    return match[1] if match else None


def _district_workbook_request_contact(rules, body, *, caption, explicit_sender=False):
    area = rules.regional.terms
    if area is None:
        return None
    request = rules.normalize(body.split('<', 1)[0])
    messenger = re.escape(area.messenger)
    opening = fr'国资局{messenger}转来通知[,:]+\s*称[,:]?' if explicit_sender else r'来文称:'
    if (not re.match(opening + r'\s*(?:接|收到)省国资委通知[,。:]', request)
            or not re.search(fr'通过OA及{messenger}(?:报给|报送至)区国资局经办人员', request)
            or caption not in request):
        return None
    contact = re.search(r'\(联系人\s*:\s*([\u4e00-\u9fff]{2,5})\s*;\s*联系电话\s*:\s*(\d{8})\)', request)
    return contact.groups() if contact else None



def _linked_district_workbook_sender(session, settings, rules, row, source, artifact, request):
    from oa_knowledge.db.models import ContentObject, ParseArtifact

    caption = _workbook_caption(rules, source.original_name)
    if not row.initiated_at or not caption:
        return None
    contact = _district_workbook_request_contact(rules, request, caption=caption)
    if not contact or not artifact.product_sha256:
        return None
    matches = set()
    candidates = session.execute(select(OAItem, ArchivedFile, ParseArtifact)
        .join(ArchivedFile, ArchivedFile.oa_item_id == OAItem.id)
        .join(ContentObject, ContentObject.id == ArchivedFile.content_object_id)
        .join(ParseArtifact, ParseArtifact.id == ContentObject.active_parse_artifact_id)
        .where(ParseArtifact.product_sha256 == artifact.product_sha256,
               ParseArtifact.source_sha256 == ArchivedFile.sha256, ArchivedFile.download_status == 'verified',
               ParseArtifact.lifecycle_status == 'valid', OAItem.oa_item_key != row.oa_item_key))
    for item, file, sibling in candidates:
        if not item.initiated_at or not 1 <= (item.initiated_at.date() - row.initiated_at.date()).days <= 65:
            continue
        if _workbook_caption(rules, file.original_name) != caption:
            continue
        preview = session.scalar(select(TitleReviewEvidence).where(
            TitleReviewEvidence.oa_item_key == item.oa_item_key, TitleReviewEvidence.title_sha256 == title_hash(item.title),
        ).order_by(TitleReviewEvidence.id.desc()).limit(1))
        if not preview:
            continue
        payload = json.loads(preview.payload_json)
        body = payload.get('body')
        if (payload.get('source') not in {'oa_body_preview', 'verified_local_body'} or payload.get('body_truncated')
                or not isinstance(body, str)
                or _district_workbook_request_contact(rules, body, caption=caption, explicit_sender=True) != contact):
            continue
        try:
            pkg = sys.modules.get("oa_knowledge.source_library")
            resolver = getattr(pkg, "resolve_cache_path", resolve_cache_path) if pkg is not None else resolve_cache_path
            path = resolver(settings, sibling.output_relpath)
            if path.is_file() and sha256_file(path) == sibling.product_sha256:
                matches.add((item.oa_item_key, sibling.product_sha256, title_hash(body), title_hash(request)))
        except (OSError, ValueError):
            continue
    return next(iter(matches)) if len(matches) == 1 else None



def _district_inspection_request_issuer(rules, title, filename, body, request):
    area = rules.regional.terms
    if area is None:
        return None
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
    return f'{area.city}开发区国资局'



def _exchange_notice_drafting_agency(rules, title, filename, companion, body):
    if rules.normalize(filename or '') != '公文交换表.png':
        return None
    caption = re.fullmatch(r'【(\d{1,2})月(\d{1,2})日】\s*(关于[^\n]{6,120}的通知)', rules.normalize(title))
    if not caption or not body.lstrip().startswith('## 基础信息'):
        return None
    expected = f'文件分送表({caption[3]})'
    if rules.normalize(companion or '') != expected + '.ofd':
        return None
    fields = single_form_fields(body, ('文件标题', '拟文单位', '来文单位', '交换类型', '内容摘要'))
    if (not fields or rules.normalize(fields['文件标题']) != '(转发)' + expected
            or fields.get('来文单位') != ''
            or fields.get('交换类型') != '外部文'):
        return None
    summary = re.sub(r'\s+', '', fields.get('内容摘要', ''))
    deadline = rf'请于(?:20\d{{2}}年)?0?{int(caption[1])}月0?{int(caption[2])}日[^。；;]{{0,80}}书面报告我局'
    if not re.search(deadline, summary):
        return None
    agency = fields.get('拟文单位', '')
    matches = rules.issuer_matches([agency])
    if matches:
        return matches[0][1]['name'] if len(matches) == 1 and matches[0][0] == 'EXTERNAL' else None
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



def _signed_primary_issuer(filename, text):
    """Read a dated report byline or corroborate a notice signature with its seal."""
    title = re.sub(r'\s+', '', Path(filename).stem)
    lines = [line.strip().lstrip('#').strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 3 or re.sub(r'\s+', '', lines[0]) != title:
        return None
    agency = r'[\u4e00-\u9fff]{2,12}[省市区县][\u4e00-\u9fff]{0,16}(?:人民法院|人民检察院|局|委员会)'
    if (title.endswith('报告') and re.fullmatch(agency, lines[1])
            and re.fullmatch(r'[（(]20\d{2}年\d{1,2}月[）)]', lines[2])):
        return None if re.search(r'公司|集团|企业', lines[1]) else lines[1]
    if title.endswith('通知') and text.count('<summary>seal</summary>') == 1:
        seal = re.search(r'<summary>seal</summary>\s*(' + agency + r')\s+[\d()（） -]+\s*</details>', text)
        if seal and not re.search(r'公司|集团|企业', seal[1]):
            before = [line.strip() for line in text[:seal.start()].splitlines()[-12:] if line.strip()]
            for signature, date in zip(before, before[1:]):
                if (len(signature) >= 7 and seal[1].startswith(signature)
                        and re.fullmatch(r'20\d{2}年\d{1,2}月\d{1,2}日', date)):
                    return seal[1]
    return None
