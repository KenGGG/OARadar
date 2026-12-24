"""Corroborate issuers from notice bodies, administrative documents and relayed correspondence."""
import re
import unicodedata

from oa_knowledge.source_library.text_helpers import _without_markdown_emphasis


def clean_line(value):
    value = _without_markdown_emphasis(value)
    value = re.sub(r'^[#*\s]+', '', value).strip()
    # OCR inserts spaces between Chinese glyphs in letterheads. Normalize
    # within one line only; separate paragraphs remain separate evidence.
    return re.sub(r'(?<=[\u4e00-\u9fff])[^\S\r\n]+(?=[\u4e00-\u9fff])', '', value)


def notice_issuers(rules, title, lines, body, patterns):
    area = rules.regional.terms
    region, date_pattern = patterns.region, patterns.date_pattern
    found = []
    poster = re.fullmatch(r'(20\d{2})年([\u4e00-\u9fff]{2,32}日)宣传海报', rules.normalize(title))
    if poster:
        sections = re.split(r'^##[ \t]+([^\r\n]+)\r?$', body, flags=re.M)
        imprints = {}
        confirmed = set()
        for name, content in zip(sections[1::2], sections[2::2]):
            folder = re.fullmatch(rf'{poster[1]}年(\d{{2,4}})海报/[^/]+\.jpe?g', name.strip(), re.I)
            if not folder:
                continue
            names = re.findall(r'^([\u4e00-\u9fff]{2,16}工作室)[ \t]*\r?$', content, re.M)
            for imprint in names:
                key = (folder[1], imprint)
                imprints.setdefault(key, set()).add(name.strip().casefold())
                dates = re.findall(rf'(\d{{1,2}})[·・.](\d{{1,2}})\s*{poster[2]}', content)
                if any(month + day == folder[1] for month, day in dates):
                    confirmed.add(key)
        if len(imprints) == 1:
            key, images = next(iter(imprints.items()))
            if len(images) >= 2 and key in confirmed:
                found.append((key[1], True))
    if len(lines) >= 4:
        reminder = re.match(r'^【([^】]+提示)】接市委([\u4e00-\u9fff]{1,8}办)通知[，,]', lines[0])
        if (reminder and rules.normalize(title) == reminder[1]
                and any('报送我办' in line for line in lines[1:4])):
            local_office = '区委' + reminder[2]
            if any(re.match(r'^如有疑问[，,]请咨询' + local_office + r'\S', line) for line in lines[-5:]):
                found.append((local_office, True))
    if lines:
        relayed = re.match(r'^收([\u4e00-\u9fff]{0,20}(?:联盟|协会))通知[，,]我司20\d{2}年度', lines[0])
        if relayed and title.strip().endswith(f'反馈给{relayed[1]}秘书处'):
            subject = re.match(r'^([\u4e00-\u9fff]{2,20})(初评结果)[，,]', title.strip())
            if (subject and lines[0][relayed.end():].startswith(subject[1]) and subject[2] in lines[0]
                    and any('主要扣分项如下' in line for line in lines[1:4])):
                found.append((relayed[1], True))
    for notice in rules.regional.signed_notices:
        if notice.matches(rules.normalize(title), lines):
            found.append((notice.issuer, True))
    if area and '批示' in title and len(lines) >= 3 and lines[0] == '领导批示办理表':
        routing_table = re.match(r'\s*(<table>.*?)</table>', body, re.S)
        if routing_table:
            table = routing_table[1]
            routing_title = re.search(r'<td>标题</td><td[^>]*>([^<]+)</td>', table)
            if (routing_title and rules.normalize(routing_title[1]) == rules.normalize(title)
                    and re.search(r'<td>编号</td><td[^>]*>[^<]{2,8}批〔20\d{2}〕\s*\d+号</td>', table)
                    and '批示内容:' in table and '拟办意见:' in table
                    and lines[2] == f'中共{area.city}市委办公厅文电处'):
                found.append((lines[2], True))
    if area and len(lines) >= 5 and title.strip().endswith('的函'):
        caption = rules.normalize(title)
        if (caption == lines[0] and re.fullmatch(r'区属各单位、街镇、(?:园区、)?企事业单位[:：]', lines[1])
                and lines[3] == '专此函达。'):
            seal = re.search(fr'<summary>seal</summary>\s*((?:{re.escape(area.city)}开发区|{re.escape(area.city)}市{re.escape(area.district)}区)商务)(?:局|号)?'
                             r'(?:\s+\d{8,16})?\s*</details>\s*(?:请勿复阅\s*)?'
                             + date_pattern, body)
            if seal:
                found.append((seal[1] + '局', True))
    if len(lines) >= 5 and lines[1].startswith('各') and lines[1].endswith((':', '：')):
        caption = re.sub(r'^(?:【文件传阅】|[（(]转发[）)]\s*)+|[（(]由[^()（）]+原发[）)]$', '', title).strip()
        if unicodedata.normalize('NFKC', caption) == unicodedata.normalize('NFKC', lines[0]):
            closing = lines[-14:]
            for index, (first, second) in enumerate(zip(closing, closing[1:])):
                if not any(re.match(date_pattern, following) for following in closing[index+2:index+6]):
                    continue
                if area and (re.fullmatch(r'各成员单位[:：]', lines[1])
                        and re.fullmatch(fr'中共{re.escape(area.city)}市{re.escape(area.district)}区委[\u4e00-\u9fff]{{2,20}}建设', first)
                        and re.fullmatch(r'领导小组办公室[（(]代章[）)]', second)):
                    found.append((first + '领导小组办公室', True))
                if (re.fullmatch(r'各区委[、，,]区政府[，,]市直局以上单位[:：]', lines[1])
                        and re.fullmatch(r'市层面[\u4e00-\u9fff]{2,16}', first)
                        and re.fullmatch(r'[\u4e00-\u9fff]{2,16}专项工作机制', second)):
                    found.append((first + second, True))
    group = None
    if area and len(lines) >= 6:
        group = re.fullmatch(fr'{re.escape(area.district)}区(“[^“”]{{2,48}}”)([\u4e00-\u9fff]{{2,20}}专班)', lines[0])
    if group:
        caption = rules.normalize(title)
        caption = re.sub(r'^【文件传阅】|\s*\(无涉及我司情况\)$', '', caption).strip()
        prefix = re.match(r'^区“([^“”]{2,48})”' + re.escape(group[2]), caption)
        if prefix:
            project_chars = iter(group[1][1:-1])
            if all(char in project_chars for char in prefix[1]):
                caption = caption[prefix.end():]
        if (caption == lines[1]
                and caption.startswith('关于') and caption.endswith(('通知', '通报'))
                and re.fullmatch(r'区委[^:：]{2,40}成员单位[，,]各(?:镇街|街镇)[，,]各区属国企[:：]', lines[2])):
            for index, line in enumerate(lines[3:], 3):
                project = line.removeprefix(area.district + '区')
                if (project in (group[1], group[1].replace('千镇', '手镇'))
                        and index + 1 < len(lines)
                        and re.fullmatch(re.escape(group[2]) + r'(?:办公室)?[（(]代章[）)]', lines[index+1])
                        and any(re.match(date_pattern, following) for following in lines[index+2:index+7])):
                    found.append((lines[0], True))
    obituary = re.search(r'讣告[（(]([\u4e00-\u9fff]{2,5})[）)]', title)
    if area and obituary and len(lines) >= 5 and lines[0] == '讣告':
        person = re.escape(obituary[1])
        if (re.search(person + r'同志.{0,55}逝世', lines[1])
                and re.search(person + r'同志遗体告别仪式', lines[2])
                and lines[3] == '谨此讣告。'):
            district = f'中共{area.city}市{area.district}区委'
            development_zone = f'中共{area.city}开发区工委'
            signature = (re.escape(district) + r'(?P<office>[\u4e00-\u9fff]{1,12}(?:局|部|办公室))'
                         + re.escape(development_zone) + r'(?P=office)')
            for line in lines[4:10]:
                joint = re.fullmatch(signature, line)
                if joint:
                    found.extend((prefix + joint['office'], True) for prefix in (district, development_zone))
                    break
    event = re.fullmatch(r'“([^“”]{2,90})”邀请函', rules.normalize(title))
    if (event and len(lines) >= 5 and lines[0] == '邀请函'
            and re.fullmatch(r'区属各单位[:：]', lines[1])):
        seal = re.search(r'<summary>seal</summary>\s*([\u4e00-\u9fff]{2,30}(?:馆|中心|协会))\s+\d{8,16}\s*</details>', body)
        if seal:
            quoted_event = re.escape(f'“{event[1]}”')
            other_host = r'[\u4e00-\u9fff]{2,30}(?:馆|中心|协会)'
            host = rf'(?:{other_host}、)*{re.escape(seal[1])}(?:、{other_host})*(?:共同|联合)?主办'
            relation = re.compile(rf'(?:由|^|[，,]){host}的?{quoted_event}|{quoted_event}(?:活动)?由{host}')
            if any(relation.search(line) for line in lines[2:7]):
                found.append((seal[1], True))
    if area and lines and lines[0].endswith('倡议书'):
        caption = re.sub(r'^【文件传阅】|[（(]由[^()（）]+原发[）)]$', '', title).strip()
        if re.sub(r'\s+', '', caption) == re.sub(r'\s+', '', lines[0]):
            closing = lines[-9:]
            for index, line in enumerate(closing[:-1]):
                if (re.fullmatch(fr'{re.escape(area.district)}区[\u4e00-\u9fff]{{2,24}}', line)
                        and re.fullmatch(r'联席会议办公室(?:[（(]代章[）)])?', closing[index+1])
                        and any(re.match(date_pattern, following) for following in closing[index+2:index+6])):
                    found.append((line + '联席会议办公室', True))
    if len(lines) >= 5 and re.fullmatch(r'关于.{2,90}的通知', lines[0]):
        caption = clean_line(re.sub(r'^【文件传阅】|[（(]由[^()（）]+原发[）)]$', '', title))
        if re.sub(r'\s+', '', caption) == re.sub(r'\s+', '', lines[0]) and re.fullmatch(r'区属各单位[:：]', lines[1]):
            closing = lines[-9:]
            for first, second, seal in zip(closing, closing[1:], closing[2:]):
                if (first == second and re.fullmatch(region + r'委[\u4e00-\u9fff]{1,12}部', re.sub(r'^中共', '', first))
                        and re.fullmatch(r'\d{8,16}', seal)):
                    found.append((first, True))
    if (lines and re.fullmatch(r'[\u4e00-\u9fff]{2,60}告知函', lines[0])
            and re.sub(r'^[（(]转发[）)]\s*', '', rules.normalize(title)) == lines[0]):
        for line in lines[1:]:
            receipt = re.fullmatch(r'我单位已收到([\u4e00-\u9fff]{4,45}有限公司)《' + re.escape(lines[0]) + r'》[。.]?', line)
            if receipt and not rules.issuer_matches([receipt[1]]):
                found.append((receipt[1], True))
    return found


def administrative_issuers(rules, title, lines, patterns):
    area = rules.regional.terms
    region, date_pattern = patterns.region, patterns.date_pattern
    organization, valid = patterns.organization, patterns.valid
    found = []
    decree = list(lines[:6])
    if len(decree) >= 2 and decree[0] == '中华人民共和国国务院令' and re.fullmatch(r'第\s*\d+\s*号', decree[1]):
        decree[:2] = [''.join(decree[:2])]
    if len(decree) >= 5 and re.fullmatch(r'中华人民共和国国务院令第\s*\d+\s*号', decree[0]):
        caption = rules.normalize(title)
        if (caption == decree[4] and '《' + caption + '》' in decree[1]
                and '国务院' in decree[1] and '现予公布' in decree[1]
                and re.match(r'总理\s*\S', decree[2]) and re.match(date_pattern, decree[3])):
            found.append(('国务院', True))
    if area and len(lines) >= 6:
        caption = re.sub(r'^【文件传阅】|[（(]由[^()（）]+原发[）)]$', '', title).strip()
        caption = re.sub(r'^(?:此件为准|[（(]此件为准[）)])\s*', '', caption)
        heading_name = re.fullmatch(
            fr'({area.city}开发区{area.city}市{area.district}区[\u4e00-\u9fff]{{4,28}}防控领导小组)[（(]指挥部[）)]关于印发《[^》]+》的通知',
            re.sub(r'\s+', '', lines[0]))
        if (heading_name and re.sub(r'\s+', '', caption) == re.sub(r'\s+', '', lines[0])
                and re.fullmatch(r'区属各单位[:：]', lines[1])
                and re.match(date_pattern, lines[5])):
            closing = re.sub(r'\s+', '', ''.join(lines[3:5]))
            if re.fullmatch(re.escape(heading_name[1]) + r'[（(]指挥部[）)]办公室[（(]代章[）)]', closing):
                found.append((heading_name[1].replace(f'{area.city}开发区{area.city}市{area.district}区', f'{area.city}开发区、{area.city}市{area.district}区', 1)
                              + '（指挥部）', True))
    wire = None
    if len(lines) >= 3:
        wire = re.fullmatch(r'20\d{2}-\d{2}-\d{2}\s+\d{2}:\d{2}\s+来源[:：]\s*([\u4e00-\u9fff]{2,18}社)', lines[1])
    if wire:
        caption = re.sub(r'^【文件传阅】|[（(]由[^()（）]+原发[）)]$', '', title).strip()
        if (re.sub(r'[\s:：，,]+', '', caption) == re.sub(r'[\s:：，,]+', '', lines[0])
                and any(re.match(re.escape(wire[1]) + r'[\u4e00-\u9fff]{2,12}\d{1,2}月\d{1,2}日电', line) for line in lines[2:5])):
            found.append((wire[1], True))
    bulletin = re.search(r'(20\d{2})(\d{2})(\d{2})([\u4e00-\u9fff]{2,24})[（(]第(\d+)期[）)]', title)
    if area and bulletin and len(lines) >= 3 and lines[0] == f'{area.city}开发区{area.district}区{bulletin[4]}':
        year, month, day, _, issue = bulletin.groups()
        byline = re.fullmatch(fr'({re.escape(area.district)}区委[\u4e00-\u9fff]{{1,12}}部[（(]区委[\u4e00-\u9fff]{{1,12}}办[）)])\s*'
                              + year + rf'年0?{int(month)}月0?{int(day)}日', lines[2])
        if byline and re.match(year + rf'年第{issue}期(?:[（(]|$)', lines[1]):
            found.append((byline[1], True))
    if len(lines) >= 5 and re.fullmatch(r'20\d{2}年度.{2,60}案例征集通知', lines[0]):
        caption = re.sub(r'^【文件传阅】|^[（(]转发[）)]\s*|[（(]由[^()（）]+原发[）)]$', '', title).strip()
        if rules.normalize(caption) == rules.normalize(lines[0]) and re.fullmatch(r'各会员单位[:：]', lines[1]):
            for index, line in enumerate(lines[2:9], 2):
                if line == '一、主办单位' and index + 1 < len(lines):
                    host = lines[index+1]
                    if (re.fullmatch(r'[\u4e00-\u9fff]{3,25}协会', host)
                            and any(re.search(r'(?:^|[，,。；;])' + re.escape(host) + '将组织开展', paragraph)
                                    for paragraph in lines[2:index])):
                        found.append((host, True))
    if len(lines) >= 4 and lines[1].endswith('领导小组办公室文件'):
        office = lines[0] + lines[1].removesuffix('文件')
        caption = re.sub(r'^【文件传阅】|[（(]由[^()（）]+原发[）)]$', '', title).strip()
        if (organization.fullmatch(office) and valid(office)
                and re.fullmatch(r'[\u4e00-\u9fff]{2,18}发〔20\d{2}〕\s*\d+\s*号', lines[2])
                and lines[3] == caption and caption.startswith('关于印发')):
            found.append((office, True))
    if area and len(lines) >= 6 and lines[0] == '会议纪要' and lines[2] == f'{area.city}开发区':
        caption = clean_line(re.sub(r'^【文件传阅】|[（(]由[^()（）]+原发[）)]$', '', title))
        compact_caption = re.sub(r'\s+', '', caption)
        convenor = re.fullmatch(fr'({area.city}开发区{area.district}区([\u4e00-\u9fff]{{4,35}}领导小组))'
                                r'(20\d{2})年第[一二三四五六七八九十0-9]+次全体会议纪要', compact_caption)
        if (convenor and re.sub(r'\s+', '', lines[4]) == compact_caption
                and re.fullmatch(r'[\u4e00-\u9fff]{2,18}会纪〔' + convenor[3] + r'〕\s*\d+\s*号', lines[1])
                and lines[3].startswith(f'{area.city}市{area.district}区' + convenor[2] + '办公')
                and f'主持召开{area.city}开发区、{area.district}区' + convenor[2] in lines[5]):
            found.append((f'{area.city}开发区、{area.district}区' + convenor[2], True))
    if area and (len(lines) >= 4 and '倡议书' in title and lines[0] in rules.normalize(title)
            and re.fullmatch(r'各基层工会[:：]', lines[1])):
        unions = (f'{area.city}开发区总工会', f'{area.city}市{area.district}区总工会')
        if all(name in lines[-8:] for name in unions):
            found.extend((name, True) for name in unions)
    if len(lines) >= 3:
        dual_name = re.fullmatch(r'(中共(' + region + r'[\u4e00-\u9fff]{2,24}局)[（(]('
                                 + region + r'[\u4e00-\u9fff]{2,24}局)[）)]党组)关于.{2,75}的通知', lines[2])
        if (dual_name and lines[2] in title and dual_name[2] in lines[0] and dual_name[3] in lines[0]
                and re.fullmatch(r'[\u4e00-\u9fff]{2,18}党组〔20\d{2}〕\s*\d+\s*号', lines[1])):
            found.append((dual_name[1], True))
        corporate_heading = re.fullmatch(r'([\u4e00-\u9fff（）()]{5,55}集团有限公司)文件', lines[0])
        external_company = corporate_heading and not rules.issuer_matches([corporate_heading[1]])
        if (external_company and re.search(r'关于.{0,35}(?:章|印鉴).{0,25}的函$', lines[1])
                and rules.normalize(lines[1]) in rules.normalize(title)
                and any('中国共产党' + corporate_heading[1] + '委员会' in line and '印章' in line
                        for line in lines[2:7])):
            found.append((corporate_heading[1], True))
        health = re.fullmatch(r'([\u4e00-\u9fff]{2,18}疾病预防控制中心)[（(]([\u4e00-\u9fff]{2,18}卫生监督所)[）)]文件', lines[0])
        if (health and re.fullmatch(r'[\u4e00-\u9fff]{1,12}疾控报〔20\d{2}〕\s*\d+\s*号', lines[1])
                and re.match(r'签发人[:：]', lines[2])
                and rules.normalize(lines[0][:-2]) in rules.normalize(title)):
            found.append((health[1] + '（' + health[2] + '）', True))
        if (external_company
                and re.fullmatch(r'[\u4e00-\u9fff]{2,12}〔20\d{2}〕\s*\d+\s*号', lines[1])
                and re.fullmatch(r'[\u4e00-\u9fff]{3,25}集团关于印发《[^》]{4,100}》的通知', lines[2])
                and lines[2] in rules.normalize(title)):
            short_name = lines[2].split('集团关于', 1)[0]
            company_chars = iter(corporate_heading[1].removesuffix('集团有限公司'))
            if all(char in company_chars for char in short_name):
                found.append((corporate_heading[1], True))
        order = re.fullmatch(r'([\u4e00-\u9fff]{2,20}(?:市|省|区)人民政府)令', lines[0])
        order_number = re.fullmatch(r'第\s*([0-9]{1,6})\s*号', lines[1])
        if (order and order_number and re.search(r'^《[^》]+》已经.{4,100}通过[，,]现予公布', lines[2])
                and re.sub(r'\s+', '', lines[0] + lines[1]) in re.sub(r'\s+', '', title)):
            found.append((order[1], True))
    caption = clean_line(re.sub(r'^【文件传阅】|[（(]由[^()（）]+原发[）)]$', '', title))
    if caption.endswith(('周报', '调整的通知')) and any(
            ''.join(lines[:end]) == caption for end in range(1, min(3, len(lines)) + 1)):
        for index in range(max(1, len(lines) - 8), len(lines)):
            office = lines[index]
            if (re.fullmatch(r'区[\u4e00-\u9fff]{2,24}领导小组办公室', office)
                    and any(re.match(date_pattern, nearby) for nearby in lines[index-1:index+4])):
                found.append((office, True))
                break
    if lines:
        park = re.match(r'^([\u4e00-\u9fff]{2,12}[（(][\u4e00-\u9fff]{2,12}[）)]产业园)管委会关于', lines[0])
        if park and re.sub(r'\s+', '', lines[0]) in re.sub(r'\s+', '', title):
            signature = park[1] + '管理委员会'
            if any(line == signature and re.match(date_pattern, following)
                   for line, following in zip(lines, lines[1:])):
                found.append((signature, True))
    if area and (len(lines) >= 3 and '党校' in title
            and re.fullmatch(fr'{re.escape(area.school_code)}校〔20\d{{2}}〕\s*\d+\s*号', lines[0])
            and f'{area.district}区委党校办公室' in lines[-5:]):
        schools = (f'中共{area.city}开发区工委党校', f'中共{area.city}市{area.district}区委党校')
        subject = lines[1].removeprefix(''.join(schools))
        if (subject != lines[1] and re.fullmatch(r'关于.{2,70}的通知', subject)
                and subject.replace('干部工作分工', '干部分工') in rules.normalize(title).replace('干部工作分工', '干部分工')):
            found.extend((name, True) for name in schools)
    if area and len(lines) >= 4 and lines[1] in rules.normalize(title):
        command = re.fullmatch(fr'({area.city}市{area.district}区{area.city}开发区)(“[^”]{{2,30}}”指挥部办公室)', re.sub(r'\s+', '', lines[0]))
        closing = lines[-8:]
        if command and any(
                line == f'{area.district}区' + command[2] and re.match(date_pattern, following)
                for line, following in zip(closing, closing[1:])):
            found.append((f'{area.city}市{area.district}区、{area.city}开发区' + command[2], True))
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
    return found


def company_notice_issuers(rules, title, lines, patterns):
    organization, valid, date_pattern = patterns.organization, patterns.valid, patterns.date_pattern
    found = []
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
    report_heading = re.sub(r'\s+', '', lines[0]) if lines else ''
    if len(lines) >= 3 and (district_report := re.fullmatch(
            r'(?:关于)?(?:20\d{2}年)?\d{1,2}月份?([\u4e00-\u9fff]{2,12}?区).{1,40}工作情况的通报',
            report_heading)):
        caption = re.sub(r'\s+', '', rules.normalize(title))
        opening = re.fullmatch(r'(区[\u4e00-\u9fff]{2,20}局)对全区[^。]{4,200}[，,]现将本月[^。]{2,80}情况通报如下[:：]', lines[2])
        if opening and (not caption or report_heading in caption) and re.fullmatch(r'(?:区属|示例区|全区)各[一-龥、]{0,6}单位[:：]', lines[1]):
            name = district_report[1] + opening[1][1:]
            if organization.fullmatch(name) and valid(name):
                found.append((name, True))
    return found


def relayed_issuers(rules, title, lines, patterns):
    area = rules.regional.terms
    organization, valid = patterns.organization, patterns.valid
    found = []
    relay_lines = lines[:1]
    if lines and re.fullmatch(r'【[\d\s月日-]{2,20}】\s*关于.{2,100}的通知', lines[0]):
        relay_lines = lines[1:2]
    if relay_lines:
        messenger = re.escape(area.messenger) if area else "(?!)"
        relay = re.match(
            r'^【([^】]{2,40}?)(?:通过(?:' + messenger + r'|微信)(?:转发来|发来)(?:附表|附件|材料|访谈提纲|工作要求|要求|通知|文)(?:并要求)?'
            r'|通过' + messenger + r'通知|来文并要求)】\s*\S', relay_lines[0])
        if relay and not re.search(r'(?:转发|发来)[^。]{0,20}】\s*(?:接|收到)[^。]{2,30}(?:通知|来文)', relay_lines[0]):
            matches = rules.issuer_matches([relay[1]])
            if len(matches) == 1 and matches[0][0] == 'EXTERNAL':
                found.append((matches[0][1]['name'], True))
    for line in lines[:6]:
        if area and re.fullmatch(r'关于填报[\u4e00-\u9fff]{2,30}反馈表的事项', title.strip()):
            request = re.search(r'(?:^|[，,。；;])\s*([\u4e00-\u9fff]{0,16}(?:联盟|协会))秘书处现向各单位征集', line)
            if (request and re.search(r'《' + re.escape(area.city) + r'[^《》]{2,32}工作机制》', line)
                    and any(request[1] + '将统一梳理汇总' in paragraph for paragraph in lines[:8])):
                found.append((request[1] + '秘书处', True))
        if re.search(r'审计.{0,16}(?:资料|材料).{0,8}清单', title):
            audit_office = r'(?:[\u4e00-\u9fff]{0,12}(?:省|市|区|县))审计(?:厅|局)'
            audit_sender = re.match(r'^【([^【】]{2,30})转发来附表称】\s*接' + audit_office + r'专项审计通知'
                                    r'|^\s*(?:[（(]二次办理[）)]\s*)?(' + audit_office + r')紧急通知[，,]\s*要求补充提交相关材料', line)
            if audit_sender:
                matches = rules.issuer_matches([audit_sender[1] or audit_sender[2]])
                if len(matches) == 1 and matches[0][0] == 'EXTERNAL':
                    found.append((matches[0][1]['name'], True))
                elif audit_sender[2] and not matches:
                    found.append((audit_sender[2], True))
        if re.search(r'征集|报送|摸查', title):
            agency_name = r'([\u4e00-\u9fff]{2,20}(?:局|委|办))'
            superior = r'接(?:市|省)[\u4e00-\u9fff]{1,12}(?:局|委|厅|办)通知'
            relay_agency = re.match(
                r'(?:集团最近收到了' + agency_name + r'发来的关于征集'
                r'|(?:您好[。！!]\s*)?' + agency_name + r'来文称[，,]\s*' + superior
                + r'|' + agency_name + (re.escape(area.messenger) if area else '(?!)')
                + r'转来通知.{0,35}' + superior + r')', line)
            if relay_agency:
                agency = next(name for name in relay_agency.groups() if name)
                if relay_agency[3] and not agency.startswith('区') and '报给区' + agency in line:
                    agency = '区' + agency
                matches = rules.issuer_matches([agency])
                if len(matches) == 1 and matches[0][0] == 'EXTERNAL':
                    found.append((matches[0][1]['name'], True))
        if '统计年报' in title and re.search(r'报送|上报', title):
            annual = re.match(r'^接([\u4e00-\u9fff]{0,16}统计局)通知[，,]\s*将进行(20\d{2})年年报资料上报', line)
            years = re.findall(r'20\d{2}(?=年)', title)
            if (annual and all(year == annual[2] for year in years)
                    and any('数据采集系统' in paragraph for paragraph in lines)
                    and any('调查单位基本情况' in paragraph for paragraph in lines)):
                found.append((annual[1], True))
        incoming = re.match(r'^(?:现|近日)?收到(.{2,70}?)(?:发来|发送|发出)的', line)
        if incoming:
            name = incoming.group(1)
            if organization.fullmatch(name) and valid(name):
                matches = rules.issuer_matches([name])
                if not matches:
                    found.append((name, True))
                elif len(matches) == 1 and matches[0][0] == 'EXTERNAL':
                    found.append((matches[0][1]['name'], True))
    return found
