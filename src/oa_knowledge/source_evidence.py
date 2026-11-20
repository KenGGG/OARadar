"""Bounded interpretation of already validated public issuer evidence."""
import re


def _public_issuer_aliases():
    aliases = {}
    bio = '中共澄川国际生物岛（中以合作区）委员会'
    trade = '星浦区贸促会（澄川开发区贸促会）'
    groups = {
        '澄川开发区工委办公室': ['澄川开发区工委办公室', '中共澄川开发区工作委员会办公室'],
        '星浦区委办公室': ['星浦区委办公室', '中共澄川市星浦区委员会办公室'],
        '星浦区委乡村振兴办': ['星浦区委乡村振兴办'],
        '中共新合澄川知识城开发建设办公室党组': ['中共新合澄川知识城开发建设办公室党组'],
        '中共澄川市星浦区委、中共澄川开发区工委人才工作领导小组办公室': [
            '中共澄川市星浦区委、中共澄川开发区工委人才工作领导小组办公室',
        ],
        '澄川市星浦区、澄川开发区对口支援协作和帮扶合作工作领导小组办公室': [
            '澄川市星浦区、澄川开发区对口支援协作和帮扶合作工作领导小组办公室',
        ],
        '星浦区委网信办': ['星浦区委网信办', '中共澄川市星浦区委网信办'],
        bio: [bio, '中国共产党澄川国际生物岛（中以合作区）委员会', '澄川国际生物岛（中以合作区）党委'],
        trade: [trade, '澄川开发区贸促会星浦区贸促会', '澄川开发区贸促会澄川市星浦区贸促会', '星浦区贸促会澄川开发区贸促会'],
        '中共'+trade+'党组': ['中共'+trade+'党组', trade+'党组', '中共星浦区贸促会澄川开发区贸促会党组'],
        '中共澄川市星浦区委国家安全委员会办公室': ['中共澄川市星浦区委国家安全委员会办公室'],
        '澄川市星浦区国家安全人民防线建设工作小组办公室': ['澄川市星浦区国家安全人民防线建设工作小组办公室'],
    }
    for canonical, variants in groups.items():
        for variant in variants:
            aliases[variant] = canonical
            aliases[variant.replace('（', '(').replace('）', ')')] = canonical
    return aliases


PUBLIC_ISSUER_ALIASES = _public_issuer_aliases()


def split_dated_issuers(lines, organization, valid, date_pattern):
    """Join bounded closing fragments, never two complete institutions."""
    found = []
    consumed = set()
    for n in range(max(0, len(lines)-16), len(lines)):
        if n in consumed:
            continue
        if (organization.fullmatch(lines[n]) and valid(lines[n])) or re.search(r'(?:办|组|局|厅|会|委|处|院|部|中心)$', lines[n]):
            continue
        candidates = []
        for size in (2, 3):
            pieces = lines[n:n+size]
            if len(pieces)!=size or not all(re.fullmatch(r'[\u4e00-\u9fff、，,]{2,100}', p) for p in pieces):
                continue
            if any(organization.fullmatch(piece) and valid(piece) for piece in pieces[1:]):
                continue
            co_scope = ((re.fullmatch(r'(?:澄川市)?星浦区',pieces[0]) and pieces[1].startswith('澄川开发区'))
                        or (pieces[0]=='澄川开发区' and re.match(r'(?:澄川市)?星浦区',pieces[1])))
            if re.match(r'中共|中国|中澄川|澄川|澄南|星浦区|[省市区]委|国务院|国家',pieces[1]) and not co_scope:
                continue
            name = ''.join(pieces)
            following = lines[n+size:n+size+3]
            if (organization.fullmatch(name) and valid(name)
                    and re.search(date_pattern, ''.join(following))):
                imprint = bool(following and re.search(date_pattern, following[0]) and following[0].endswith('印发'))
                candidates.append((size, name, imprint))
        if candidates:
            size, name, imprint = max(candidates)
            found.append((name, imprint))
            consumed.update(range(n,n+size))
    return found


def dated_issuer_line(line, organization_pattern):
    """Read an institution and its date printed on the same closing line."""
    date = (r'(?:(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?'
            r'|[一二三四五六七八九〇零]{4}年[一二三四五六七八九十]{1,3}月'
            r'(?:[一二三四五六七八九十]{1,3}日)?)')
    match = re.fullmatch(r'(' + organization_pattern + r')\s*' + date + r'\s*(?:印发)?', line)
    return match[1] if match else None


def notice_closing_signature(lines, index):
    """Recognize a formal notice's sign-off even if its date was not parsed."""
    if index < max(0, len(lines)-16):
        return False
    cleaned = [re.sub(r'^[#*\s]+', '', line).strip() for line in lines]
    if any(re.match(r'^(?:模板|样表|参考|引用)', line) for line in cleaned[:3]):
        return False
    heading = re.sub(r'\s+', '', cleaned[0]) if cleaned else ''
    if not re.fullmatch(r'关于.{1,160}(?:的通知|的公告|的函)(?:[（(][^()（）]{1,30}[）)])?', heading):
        return False
    return any(re.search(r'(?:^|[。.!！])\s*特此(?:通知|函告|公告)[。.!！]?$', line)
               for line in cleaned[max(0,index-8):index])


def confirmed_study_compilation(title, bodies, body_pattern):
    """Recognize study genres from both the OA title and document heading."""
    speech_caption = re.search(r'习近平总书记对[\u4e00-\u9fff]{2,12}系列重要讲话和重要指示精神摘编', title)
    if speech_caption:
        for body in bodies:
            lines = [line.strip() for line in body.splitlines() if line.strip()
                     and not re.match(r'\s*(?:!\[|<|https?://)', line)]
            cover = [re.sub(r'[\s#*]+', '', line) for line in lines[:8]]
            if (speech_caption[0] in cover[:3] and '目录' in cover
                    and sum(len(line) >= 80 and not line.startswith(('#', '-', '|')) for line in lines[8:]) >= 2
                    and any(re.search(body_pattern, line) for line in lines[8:])):
                return True
    genres = (
        (r'(?:党工委|党委|常委会|干部大会).{0,70}传达提纲(?:汇编)?', r'传达提纲(?:汇编)?'),
        (r'(?:党工委|党委|常委).{0,70}(?:集中)?学习的?(?:材料|资料)', r'(?:集中)?学习的?(?:材料|资料)|重要论述摘编'),
        (r'主题教育.{0,25}典型案例汇编', r'主题教育.{0,25}典型案例汇编'),
        (r'集中考试学习资料', r'学习资料'),
    )
    for title_pattern, heading_pattern in genres:
        if not re.search(title_pattern, title):
            continue
        for body in bodies:
            lines = [line for line in body.splitlines() if line.strip()
                     and not re.match(r'\s*(?:!\[|<|https?://)', line)]
            header = re.sub(r'[\s#*]+', '', ''.join(lines[:12]))
            if (len(body) > 300 and re.search(body_pattern, body)
                    and re.search(heading_pattern, header)
                    and not re.search(r'会议纪要|签到表|报名表|参会回执|关于.{0,100}(?:的通知|的函)', header)):
                return True
    return False


def abbreviated_party_signatures(lines, date_pattern, *, include_imprints=True):
    """Preserve literal abbreviated issuers only with a dated signature.

    No city or district is inferred from the OA account or the meeting subject.
    """
    name_pattern = (r'(?:(?:市委|区委|(?:澄川)?开发区党工委[、，,](?:星浦)?区委)'
                    r'[\u4e00-\u9fff]{1,50}?(?:工作专班|领导小组办公室)'
                    r'|(?:市|区)[\u4e00-\u9fff“”]{1,45}?(?:工作机制办公室|指挥部办公室|工作领导小组办公室))')
    found = []
    for n in range(len(lines)):
        for size in (1, 2):
            pieces = lines[n:n+size]
            if len(pieces) != size:
                continue
            line = re.sub(r'\s*([“”])\s*', r'\1', ''.join(pieces))
            match = re.fullmatch(r'(' + name_pattern + r')(.*)', line)
            if not match or re.search(r'公司|集团|股份', match[1]):
                continue
            tail = match[2].strip()
            # A bare heading is not enough: the date must follow it directly,
            # or the line must be an explicitly dated publishing imprint.
            if not tail and re.search(date_pattern, ''.join(lines[n+size:n+size+3])):
                found.append((match[1], True))
            elif include_imprints and re.match(date_pattern, tail) and tail.endswith('印发'):
                found.append((match[1], True))
    return found


def prefer_signed_office(hints, lines, region, date_pattern):
    """Prefer a uniquely signed committee office over its parent's letterhead.

    This operates on one document only. It never creates an institution absent
    from the validated headings, or removes independently signed co-issuers.
    """
    known = {name for name, _ in hints}
    closings = set()
    for n in range(max(0, len(lines)-16), len(lines)):
        for size in (1, 2, 3):
            pieces = lines[n:n+size]
            if len(pieces) != size or not all(re.fullmatch(r'[\u4e00-\u9fff、，,]{2,120}', p) for p in pieces):
                continue
            name = ''.join(pieces)
            if name in known and re.search(date_pattern, ''.join(lines[n+size:n+size+4])):
                closings.add(name)
    def parts(name):
        match = re.fullmatch(r'(中共|中国共产党|共青团)?(' + region + r')(.+)', name)
        if not match:
            return None
        scope = match[2]
        if '澄川开发区' in scope and '星浦区' in scope:
            scope = '澄川开发区星浦区'
        return (match[1] or '', scope), match[3]
    headings = {parts(line.split('关于', 1)[0]) for line in lines[:16] if '关于' in line}
    qualified = {name for name in closings if parts(name) in headings}
    drop = set()
    for parent in known - closings:
        p = parts(parent)
        if not p or not p[1].endswith('办公室'):
            continue
        matches = []
        for child in qualified:
            c = parts(child)
            if not c or c[0] != p[0] or not c[1].startswith(p[1][:-3]) or not c[1].endswith('办公室'):
                continue
            qualifier = c[1][len(p[1])-3:-3]
            if 1 <= len(qualifier) <= 30 and '委员会' in qualifier:
                matches.append(child)
        if len(matches) == 1:
            drop.add(parent)
    result = [(name, signed or name in closings) for name, signed in hints if name not in drop]
    return result
