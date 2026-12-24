"""Precompiled external issuer patterns and optional private issuer loading."""
from __future__ import annotations

import functools
import re
from dataclasses import dataclass


from oa_knowledge.classification.regional import RegionalTerms

OWN_FORM_CAPTION = r'(?:内部事项呈批表|发文呈批表|采购申请表|印鉴使用申请表|印章使用申请表|原始凭证借出申请表|立项申请书|董事会议题申请书|出差申请表|租后检查及资产分类|业务方案变更|项目评审)'
OWN_POLICY_CAPTION = r'.{0,40}(?:管理办法|工作指引|实施方案|补充细则|完成情况的报告)(?:[（(][^()（）\n]{1,25}[）)])*'

EXPLICIT_EXTERNAL_NAMES: frozenset[str] = frozenset({
    '中国人民银行',
    '财政部',
    '国家金融监督管理总局',
    '中共中央',
    '国务院',
    '中国人民银行征信中心',
})

DATE_PATTERN = r'(?:(?:19|20)\d{2}\s*(?:年|[-/.])\s*\d{1,2}\s*(?:月|[-/.])|[二〇零一三四五六七八九]{4}\s*年)'


@dataclass(frozen=True)
class CompiledExternalPatterns:
    explicit_names: frozenset[str]
    explicit_pattern: str
    region: str
    long_office: str
    national: str
    organization: re.Pattern[str]
    issuer_start: str
    joint_signature: re.Pattern[str]
    heading_org: re.Pattern[str]
    date_pattern: str


    def valid(self, name: str) -> bool:
        if name in self.explicit_names:
            return True
        if name.endswith("党组") and not re.search(r"(?:局|厅|委|委员会|管委会|办公室|联合会|总工会|政协)党组$", name):
            return False
        return not re.search(r"公司|集团|股份|文件", name) and (
            re.fullmatch(self.national, name) is not None or len(re.findall(self.region, name)) == 1
        )


@functools.lru_cache(maxsize=8)
def compile_external_patterns(extra_names: tuple[str, ...] = (), prefixes: tuple[str, ...] = (),
                              terms: RegionalTerms | None = None) -> CompiledExternalPatterns:
    """Compile the public/external agency regex bundle once per distinct issuer set."""
    scopes = [re.escape(name) for name in sorted(set(prefixes), key=lambda n: (-len(n), n))]
    national_branches = []
    if terms:
        scopes.append(re.escape(terms.cooperation) + "经济特别合作区")
        zone = re.escape(terms.city) + "开发区"
        district = "(?:" + re.escape(terms.city) + "市)?" + re.escape(terms.district) + "区"
        scopes[:0] = [zone + "[、，,]?" + district, district + "[、，,]?" + zone]
        national_branches.append("中共" + zone + "工委(?:中共)?" + district + r"委[一-龥]{1,40}领导小组办公室")
    region = "(?:" + "|".join(scopes) + ")" if scopes else "(?!)"
    long_office = r"(?:中共|中国共产党)?" + region + r"[一-龥]{31,100}?(?:工作领导小组办公室|领导小组办公室)"
    national_branches.extend((
        "中国国际贸易促进委员会" + region + "委员会", "国家税务总局" + region + "税务局",
        r"中华人民共和国[一-龥]{1,15}出入境边防检查站",
        r"(?:中共中央|国务院|国家)[一-龥]{0,25}?(?:委员会|办公室|办公厅|总局|局|部|厅|署|委)",
        r"中国人民银行[一-龥]{1,25}(?:中心支行|分行)",
    ))
    national = "(?:" + "|".join(national_branches) + ")"
    explicit_names = EXPLICIT_EXTERNAL_NAMES | frozenset(n for n in extra_names if n)
    explicit_pattern = '|'.join(
        re.escape(name) for name in sorted(explicit_names, key=lambda name: (-len(name), name))
    )
    organization = re.compile(
        r'(?:' + explicit_pattern + r')|'
        + national
        + '|'
        + long_office
        + r'|(?:中共|中国共产党|共青团)?'
        + region
        + r'委|(?:中共|中国共产党|共青团)?'
        + region
        + r'[\u4e00-\u9fff]{0,30}?(?:工作领导小组办公室|领导小组办公室|协调小组办公室'
        r'|指挥部办公室疫情防控组|委员会办公室|街道办事处|工作领导小组|领导小组|协调小组'
        r'|工作专班|委员会|办公室|组织部|宣传部|统战部|社会工作部|科学技术协会|联合会'
        r'|协会|学会|联盟|档案馆|图书馆|博物馆|总工会|人民政府|研究室|红十字会(?:机关)?'
        r'|国资委|党廉办|党工委|管委会|工委|党组|中心|局|厅)'
    )
    issuer_start = r'(?:' + explicit_pattern + '|' + national + r'|(?:中共|中国共产党|共青团)?' + region + ')'
    joint_signature = re.compile('(?:' + organization.pattern + ')(?=' + issuer_start + '|$)')
    heading_org = re.compile(
        '(?:' + organization.pattern + r')(?=\s*(?:关于|转发|印发|文件|通知|公告|函|[、与和及]|$))'
    )
    return CompiledExternalPatterns(
        explicit_names=explicit_names,
        explicit_pattern=explicit_pattern,
        region=region,
        long_office=long_office,
        national=national,
        organization=organization,
        issuer_start=issuer_start,
        joint_signature=joint_signature,
        heading_org=heading_org,
        date_pattern=DATE_PATTERN,
    )
