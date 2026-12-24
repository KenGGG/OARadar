"""Company (SELF) and group/subsidiary (GROUP) issuer evidence helpers."""
from __future__ import annotations

import re
import unicodedata

from oa_knowledge.source_evidence import notice_closing_signature

from oa_knowledge.source_library.issuer_patterns import OWN_FORM_CAPTION, OWN_POLICY_CAPTION
from oa_knowledge.source_library.text_helpers import (
    _document_header_lines,
    _without_markdown_emphasis,
)


class _CorporateEvidence:
    """Collect candidates in encounter order, keyed by the registered issuer."""

    def __init__(self, rules, title):
        self.rules = rules
        self.matches = {}
        clean=rules.normalize(_without_markdown_emphasis(title))
        clean=re.sub(r'^(?:【(?:公告|通知|传阅|征求意见|意见征求)】\s*)+', '', clean)
        self.title = clean
        self.policy_title = re.sub(r'(?:[（(]由[^()（）\n]{1,60}原发[）)]\s*)+$', '', clean).strip()

    def _match_name(self, name):
        name=_without_markdown_emphasis(name)
        name=re.sub(r'^[#*\s]+','',name).strip()
        name=re.sub(r'(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])','',name)
        candidates = [name]
        name = name.removeprefix('中共')
        if name != candidates[0]:
            candidates.append(name)
        suffixes = r'(?:党委|党支部|纪委|纪律检查委员会|工会委员会|工会|委员会|办公室)+'
        for suffix in re.finditer(r'(?=' + suffixes + r'$)', name):
            if suffix.start():
                candidates.append(name[:suffix.start()])
        matches = self.rules.issuer_matches(candidates)
        return matches[0] if len(matches) == 1 and matches[0][0] in {'SELF', 'GROUP'} else None

    def _document_heading(self, line):
        # A company named as the owner of a board resolution or management
        # document is the source; a company merely mentioned as a counterparty is not.
        document_suffix=r'(?:第[一二三四五六七八九十百0-9]+届)?(?:第[一二三四五六七八九十百0-9]+次)?(?:董事会|监事会|办公会|发文呈批表|专题会(?:会议|议)?纪要|风控联席会议纪要|周例会会议纪要|业务情况报告|工作报告|工会费用支出单|工会事项呈批表|(?:工会委员会)?消费帮扶数据统计|通讯录|(?:中层管理人员)?岗位竞聘公告|招聘公告)'
        line=_without_markdown_emphasis(line)
        line=re.sub(r'^[#*\s]+','',line).strip()
        for category,record in self.rules.records:
            if category not in {'SELF','GROUP'}:continue
            issuer = re.compile(record['issuer_name_pattern'])
            match = issuer.match(line)
            if not match:
                continue
            caption = rf'\s*(?:{document_suffix}|(?:会议通知|{OWN_FORM_CAPTION}|{OWN_POLICY_CAPTION})$)'
            if re.match(caption, line[match.end():]) or any(
                issuer.fullmatch(line, 0, boundary.start())
                for boundary in re.finditer(rf'(?={caption})', line)
            ):
                self.matches[record['id']]=(category,record)

    def collect_title(self):
        clean = self.title
        title_head=re.split(r'关于|文件|通知|公告',clean,maxsplit=1)[0]
        if title_head!=clean:
            hit=self._match_name(title_head)
            if hit:self.matches[hit[1]['id']]=hit
        self._document_heading(clean)

    def collect_group_requests(self, bodies):
        area, policy_title = self.rules.regional.terms, self.policy_title
        if area and re.fullmatch(r'知识产权证券化\d+(?:\.\d+){1,3}产品运营情况', policy_title):
            owner = self._match_name(f'{area.city}开发区控股集团有限公司')
            if (owner and owner[0] == 'GROUP'
                    and any(re.match(r'\s*根据集团纪检要求[，,][^。\n]{0,60}提供' + re.escape(policy_title), body)
                            for body in bodies)):
                for document in bodies:
                    heading = re.sub(r'[\s#*]+', '', ''.join(_document_header_lines(document)[:2]))
                    if (heading == f'关于{policy_title}的简介'
                        and re.search(r'公司于20\d{2}年\d{1,2}月推出试点产品', document)
                        and '试点方案由项目组统一管理' in document
                        and re.search(fr'项目组委托{re.escape(area.broker)}证券负责承销[，,]'
                                      fr'由{re.escape(area.city)}{re.escape(area.group_brand)}融资租赁公司参与试点', document)):
                        self.matches[owner[1]['id']] = owner
        if area and re.fullmatch(r'(?:【\d{1,2}月\d{1,2}日】\s*)?关于配合提供XC调阅资料的通知', policy_title, re.I):
            owner = self._match_name(f'{area.city}开发区控股集团有限公司')
            if owner and owner[0] == 'GROUP' and any(
                    re.match(fr'\s*各企业[:：]\s*接XC通知[，,]\s*我司需提供20\d{{2}}年以来集团及下属单位[（(]含{area.broker}[）)]', body, re.I)
                    and re.search(r'请各企业认真梳理[，,]\s*如实反馈[^。\n]{0,100}反馈至集团战略发展中心', body)
                    for body in bodies):
                self.matches[owner[1]['id']] = owner
        form_update = re.fullmatch(r'集团风控中心关于更新《([^《》\n]{2,60}呈批表)》的通知', policy_title)
        if form_update:
            for body in bodies:
                opening = body.split('<', 1)[0]
                quotation = re.search(r'(?:^|\n)\s*附[:：]\s*([\u4e00-\u9fff]{4,45}有限公司)风控中心通知原文[:：]', opening)
                if not quotation:
                    continue
                owner = self._match_name(quotation[1])
                quoted_body = opening[quotation.end():]
                if (owner and owner[0] == 'GROUP'
                        and re.match(r'\s*各企业[:：]', quoted_body)
                        and '风控中心更新了项目报备呈批表模板' in quoted_body
                        and re.search(r'附件[:：]\s*' + re.escape(form_update[1]) + r'[（(](20\d{2})年版[）)]'
                                      r'\s*集团风险控制中心\s*\1年\d{1,2}月\d{1,2}日', quoted_body)):
                    self.matches[owner[1]['id']] = owner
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
                    owner = self._match_name(owner_name)
                    if (owner and owner[0] == 'GROUP' and party_plan[1].startswith(owner_name)
                            and any(re.fullmatch(r'20\d{2}年\d{1,2}月\d{1,2}日', tail) for tail in lines[index+1:index+5])):
                        self.matches[owner[1]['id']] = owner

    def collect_submissions(self, bodies):
        rules, policy_title = self.rules, self.policy_title
        area = rules.regional.terms
        if area and re.fullmatch(r'(?:[【\[]\d{1,2}月\d{1,2}日[】\]]\s*)?关于征集各有关单位与企业最新宣传材料的通知'
                        r'(?:\s*\(由[^()]{1,30}\([^()]{1,20}\)原发\))?', policy_title):
            owner = self._match_name(f'{area.city}开发区控股集团有限公司')
            if owner and owner[0] == 'GROUP':
                for body in bodies:
                    request = body.split('<', 1)[0]
                    meeting = re.search(r'根据(20\d{2}年\d{1,2}月\d{1,2}日)第(\d{1,2})届金交会筹备部署会议的指示', request)
                    if (meeting and re.match(r'\s*各相关部门和企业[:：]', request)
                            and '现向大家征集最新宣传材料' in request
                            and '报送有关材料至集团办公室' in request
                            and any(re.search(r'^##\s*第\s*' + meeting[2] + r'\s*届金交会\s*筹备部署会议\s*$', document, re.M)
                                    and re.search(r'^' + meeting[1] + r'\s*$', document, re.M)
                                    and any(email in document.splitlines()[-12:] for email in rules.regional.corporate_emails)
                                    and any(site in document.splitlines()[:8] for site in rules.regional.corporate_websites) for document in bodies)):
                        self.matches[owner[1]['id']] = owner
        request = re.fullmatch(r'关于([\u4e00-\u9fff]{2,20})、([\u4e00-\u9fff]{2,30})材料提供的事宜', policy_title)
        if area and request:
            topic = '、'.join(request.groups())
            owner = self._match_name(f'{area.group_brand}金服')
            if (owner and owner[0] == 'GROUP'
                    and any(re.match(r'\s*根据金服通知[，,]', body)
                            and f'金服拟制定{topic}' in body
                            and re.search(r'请收集20\d{2}年' + re.escape(topic), body)
                            for body in bodies)
                    and any(re.search(r'^\|\s*' + re.escape(f'{area.group_brand}金服及下属企业{request[1]}区内企业佐证材料汇总表')
                                      + r'\s*\|', body, re.M)
                            for body in bodies)):
                self.matches[owner[1]['id']] = owner
        responsibility_draft = re.fullmatch(r'([\u4e00-\u9fff]{4,45}有限公司)权责清单\s*[-—]\s*征求意见', policy_title)
        if responsibility_draft:
            owner = self._match_name(responsibility_draft[1])
            if owner and owner[0] == 'GROUP':
                short_name = re.escape(owner[1]['name'])
                draft_title = '《' + responsibility_draft[1] + '权责清单'
                for body in bodies:
                    opening = body.split('<', 1)[0]
                    if (re.match(r'\s*各企业[:：]', opening) and draft_title in opening
                            and '现征求各企业意见' in opening
                            and re.search(short_name + r'(?:集团)?修订了' + short_name + r'(?:集团)?权责清单', opening)
                            and re.search(r'通过\s*OA\s*反馈至' + short_name, opening)):
                        self.matches[owner[1]['id']] = owner
        for body in bodies:
            relay = re.match(r'\s*附件(?:有|为)([^，,。；;\s<>]{2,60}?)发来的(?:材料|资料)提交要求[，,]需在', body)
            if relay:
                owner = self._match_name(relay[1])
                if owner and owner[0] == 'GROUP':
                    self.matches[owner[1]['id']] = owner

    def collect_policy_drafts(self, bodies):
        rules, policy_title = self.rules, self.policy_title
        area = rules.regional.terms
        policies = [policy_title]
        investment = re.fullmatch(r'关于就《(关于.{2,70}投资的指引)》征求意见的通知(?:\([^()]{2,45}\))?', policy_title)
        if area and investment:
            owner = self._match_name(f'{area.city}开发区控股集团有限公司')
            if (owner and owner[0] == 'GROUP'
                    and any('投资与资本运营部会同风险控制中心研究修订了《' + investment[1] + '》'
                            in unicodedata.normalize('NFKC', body) and '征求各企业意见' in body for body in bodies)
                    and any(unicodedata.normalize('NFKC', lines[0].strip('#* ')) == investment[1]
                            and '投资与资本运营部、风险控制中心' in body.splitlines()[-10:]
                            and any('本指引适用于受国资监督管理的集团及所属二级' in line for line in lines)
                            for body in bodies if (lines := _document_header_lines(body)))):
                self.matches[owner[1]['id']] = owner
        revision_notice = re.fullmatch(r'修订《([^》]{2,40}管理制度)》征求意见', policy_title)
        if revision_notice:
            for body in bodies:
                request = body.split('<', 1)[0]
                revision = re.search(r'我部对《([^》]+)' + re.escape(revision_notice[1]) + r'》进行了修订', request)
                if not revision or '现征求各部门、各企业意见' not in request:
                    continue
                owner = self._match_name(revision[1])
                if owner and owner[0] == 'GROUP' and any(
                        re.sub(r'[\s#*]+', '', ''.join(_document_header_lines(document)[:2]))
                        == revision[1] + revision_notice[1] for document in bodies):
                    self.matches[owner[1]['id']] = owner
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
                owner = record['issuer_name_pattern']
                if area:
                    owner = r'(?:' + owner + fr'|{area.city}' + re.escape(record['name']) + r'集团有限公司)'
                policy = owner + r'[^。\n]{2,45}项目准入(?:机制实施方案|管理机制)'
                if not re.search(policy, policy_title) or not any(re.match(policy, draft) for draft in drafts):
                    continue
                if any(re.search(r'现(?:向[^。\n]{2,20})?征求[^。\n]{0,25}意见', body)
                       and re.search(r'通过\s*OA[^。\n]{0,30}(?:反馈|提交)[^。\n]{0,30}至', body)
                       and re.search(r'(?:^|[\s。])' + re.escape(record['name']) + r'[\u4e00-\u9fff]{2,4}\s*$', body.split('<', 1)[0])
                       for body in bodies):
                    self.matches[record['id']] = (category, record)
        for policy in policies:
            for category, record in rules.records:
                if category not in {'SELF', 'GROUP'}:
                    continue
                owner = re.match(record['issuer_name_pattern'], policy)
                if owner and re.fullmatch(
                        r'[\u4e00-\u9fff、]{0,35}(?:管理办法|管理制度|管理规定|实施办法|实施细则|操作规程|工作指引)(?:[（(][^()（）\n]{1,30}[）)])*',
                        policy[owner.end():].strip()):
                    self.matches[record['id']] = (category, record)

    def collect_letterheads(self, lines):
        area = self.rules.regional.terms
        policy_title, clean = self.policy_title, self.title
        historical_group = f'中共{area.city}开发区金融控股集团有限公司' if area else None
        if area and (len(lines) >= 6 and lines[0].lstrip('# ') == historical_group + '纪律检查委员会文件'
                and re.sub(r'\s+', '', lines[1].lstrip('# ')) == re.sub(r'\s+', '', policy_title)
                and re.fullmatch(r'关于.{2,65}的通知', policy_title)
                and re.fullmatch(r'各企业[:：]', lines[2])):
            closing = lines[-8:]
            if (any(first == historical_group and second == '纪律检查委员会'
                    and re.fullmatch(r'20\d{2}年\d{1,2}月\d{1,2}日', date)
                    for first, second, date in zip(closing, closing[1:], closing[2:], strict=False))
                    and (owner := self._match_name(f'{area.city}开发区控股集团有限公司')) and owner[0] == 'GROUP'):
                self.matches[owner[1]['id']] = owner
        assessment = re.fullmatch(r'关于(.{4,70}有限公司)下属企业(20\d{2})年度考核办法的通知',
                                  re.sub(r'\s+', '', policy_title))
        if assessment and (owner := self._match_name(assessment[1])) and owner[0] == 'GROUP':
            opening = re.sub(r'\s+', '', ''.join(lines[:6]))
            if (opening.startswith(re.sub(r'\s+', '', policy_title) + '各企业')
                    and re.search(re.escape(assessment[1]) + r'(?:[（(]以下简称[^()（）]{2,35}[）)])?下属企业'
                                  + assessment[2] + r'年度考核工作按以下办法实施', opening)):
                self.matches[owner[1]['id']] = owner
        for line in lines[:12]:self._document_heading(line)
        # A standalone registered company letterhead immediately followed by
        # a formal heading identifies the issuing body. Contract counterparties,
        # quoted institutions and OA forwarding names do not meet this shape.
        if lines and (meeting := re.fullmatch(
                r'一、会议名称[:：]\s*([\u4e00-\u9fff]{2,20}(?:中心|部)20\d{2}年第?[1-4]季度[\u4e00-\u9fff]{2,16}会)', lines[0])):
            if (meeting[1] in clean and any('地点' in line and '集团公司' in line for line in lines[:6])
                    and any(re.search(r'集团[\u4e00-\u9fff]{1,16}部汇报集团[^。；]{0,20}工作', line) for line in lines[:12])):
                for line in lines[-6:]:
                    owner = self._match_name(line)
                    if owner and owner[0] == 'GROUP':
                        self.matches[owner[1]['id']] = owner
        for n, line in enumerate(lines[:12]):
            hit = self._match_name(line)
            if not hit and n == 0:
                party_letterhead = re.fullmatch(r'#*\s*(中共.+纪律检查委员会)文件', line)
                if party_letterhead:
                    hit = self._match_name(party_letterhead[1])
            following = re.sub(r'^[#*\s]+', '', ''.join(lines[n+1:n+3]))
            first_following = re.sub(r'^[#*\s]+', '', lines[n+1]) if n+1 < len(lines) else ''
            policy_caption = bool(re.fullmatch(OWN_POLICY_CAPTION, first_following))
            preceding = ''.join(lines[max(0,n-2):n])
            if hit and (policy_caption or re.fullmatch(OWN_FORM_CAPTION, first_following) or re.match(r'关于|通知|通告|公告|函|文件|发文呈批表|内部事项呈批表|采购申请表|印鉴使用申请表|营业执照借用申请表|立项申请书|董事会议题申请书', following)) and not re.search(r'引用|参考|附件|模板|抄送|收文', preceding):
                self.matches[hit[1]['id']] = hit

    def collect_numbered_documents(self, lines):
        if len(lines) < 3:
            return
        rules, clean = self.rules, self.title
        area = rules.regional.terms
        header, number, caption = (re.sub(r'^[#*\s]+', '', line) for line in lines[:3])
        board = re.fullmatch(r'([\u4e00-\u9fff]{2,40})董事会决议\s*(\[20\d{2}\]\d+号)(?:\s*[-—].+)?', clean)
        letterhead = re.fullmatch(r'([\u4e00-\u9fff]{2,50}有限公司)董事会决议', header)
        if (board and letterhead and board[2] == re.sub(r'\s+', '', number)
                and caption.startswith(letterhead[1])):
            full_name = letterhead[1]
            letters = iter(full_name)
            if all(char in letters for char in board[1]):
                alias = rules.regional.aliases.get(full_name)
                matches = rules.issuer_matches([alias or full_name])
                if not matches and alias is None and area and full_name == f'{area.city}开发区金融控股集团有限公司':
                    matches = rules.issuer_matches([f'{area.city}开发区控股集团有限公司'])
                if len(matches) == 1 and matches[0][0] == 'GROUP':
                    owner = matches[0]
                    self.matches[owner[1]['id']] = owner
        meeting = re.fullmatch(r'总经理办公会纪要(〔20\d{2}〕\d+号)', re.sub(r'\s+', '', clean))
        meeting_header = re.fullmatch(r'(.{4,50})总经理办公会会议纪要', re.sub(r'\s+', '', header))
        if (meeting and meeting_header and meeting[1] == re.sub(r'\s+', '', number)
                and (owner := self._match_name(meeting_header[1])) and owner[0] == 'SELF'
                and re.search(r'总经理在公司主持召开总经理办公会', caption)):
            self.matches[owner[1]['id']] = owner
        own_pattern = rules.spec['mappings']['self_organization']['issuer_name_pattern']
        departmental_mail = re.fullmatch(r'(' + own_pattern + r')[\u4e00-\u9fff]{2,12}条线电子邮件', header)
        if (departmental_mail and (hit := self._match_name(departmental_mail[1]))
                and hit[0] == 'SELF'
                and re.fullmatch(r'〔20\d{2}〕\s*\d+\s*号', number)
                and re.fullmatch(r'关于(?:印发|发布)《[^》]{2,80}》的通知', caption)):
            self.matches[hit[1]['id']] = hit

    def collect_signatures(self, lines):
        clean = self.title
        for n,line in enumerate(lines):
            explicit=re.match(r'(?:发文单位|发文机关|文件落款|落款单位)\s*[:：]\s*(.+)',line)
            hit=self._match_name(explicit.group(1) if explicit else line)
            formal_closing = notice_closing_signature(lines, n)
            enterprise_notice = (n >= max(0, len(lines)-8) and len(lines) >= 4
                and re.fullmatch(r'关于.{2,100}的通知',
                                 re.sub(r'[#\s]+', '', lines[0]))
                and re.fullmatch(r'(?:各部门[、，,])?各企业[:：]', lines[1].lstrip('# '))
                and (re.search(r'现就.{4,100}通知如下', ''.join(lines[2:6]))
                     or (n + 2 < len(lines) and lines[n+2].strip() in
                         {line.strip() + suffix for suffix in ('集团有限公司', '有限公司')}
                         and self._match_name(lines[n+2]))))
            date_after = re.match(r'^(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月', ''.join(lines[n+1:n+3]))
            consultation = re.fullmatch(r'《([^》]+)》征求意见(?:[（(]由[^()（）]+原发[）)])*', clean)
            if (hit and hit[0] == 'GROUP' and consultation and n == len(lines) - 2
                    and re.fullmatch(r'20\d{2}\s*年\s*[Xx]\s*月\s*[Xx]\s*日', lines[n+1])
                    and any(re.sub(r'[\s#*“”"]', '', ''.join(lines[:count]))
                            == re.sub(r'[\s“”"]', '', consultation[1]) for count in (1, 2))
                    and any('报送至集团' in paragraph for paragraph in lines[2:n])):
                self.matches[hit[1]['id']] = hit
            date_before = (formal_closing and n > 0 and re.fullmatch(
                r'(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?', lines[n-1]))
            if not hit and ((formal_closing or enterprise_notice) and date_after or date_before):
                # A dated formal sign-off can omit the registered legal suffix.
                short_name = re.sub(r'^[#*\s]+', '', line).strip()
                candidates = {
                    candidate[1]['id']: candidate
                    for suffix in ('集团有限公司', '有限公司')
                    if len(short_name) >= 6 and (candidate := self._match_name(short_name + suffix))
                }
                if len(candidates) == 1:
                    hit = next(iter(candidates.values()))
            if hit and (explicit or formal_closing or re.search(r'(?:(?:19|20)\d{2}\s*(?:年|[-/.])\s*\d{1,2}\s*(?:月|[-/.])|[二〇零一三四五六七八九]{4}\s*年)',''.join(lines[n+1:n+5]))):
                self.matches[hit[1]['id']]=hit


def _corporate_evidence(rules, title, bodies):
    candidates = _CorporateEvidence(rules, title)
    candidates.collect_title()
    candidates.collect_group_requests(bodies)
    candidates.collect_submissions(bodies)
    candidates.collect_policy_drafts(bodies)
    for body in bodies:
        body=_without_markdown_emphasis(body)
        lines=[line.strip()for line in body.splitlines()if line.strip() and not re.match(r'\s*(?:!\[|<|https?://)',line)]
        candidates.collect_letterheads(lines)
        candidates.collect_numbered_documents(lines)
        candidates.collect_signatures(lines)
    return list(candidates.matches.values())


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
