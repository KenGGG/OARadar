"""Deterministic classification of one OA from that OA's own evidence only."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .evidence_dossier import OAEvidenceDossier
from .internal_classification import BusinessCategory, classify_by_content
from .metadata_rules import configured_document_candidates, normalize_issuer
from .schemas import PrivateClassificationConfig

CLASSIFIER_VERSION = "per-item-v10"
_FILE_TRANSFER = re.compile(r"文件传阅|传阅件|【传阅】")
_STRONG_INTERNAL = re.compile(
    r"内部事项呈批|印鉴(?:使用)?申请|印章使用申请|用印申请|部门章使用申请|"
    r"(?:业务|采购)?合同审批|(?:办公会|董事会)议题申请|业务出账申请|"
    r"项目(?:立项|预审|评审|投放).*?(?:申请|决议)?|出账申请|租后检查|"
    r"资产分类|采购(?:过程)?文件审核|项目[^。\n]{0,40}尽职调查的?内部请示"
)
_SELF_DOCUMENT_KIND = re.compile(
    r"^.{0,40}(?:制度|办法|通知|决议|通讯录|董事会会议材料|发展定位|发展目标|经营规划)"
)
_OUTBOUND = re.compile(r"(?:报送|回复|反馈|填报).*(?:集团|监管|政府|主管部门)")
_BUSINESS_DISBURSEMENT = re.compile(r"业务出账|项目出账|租金支付")
_DOCUMENT_NUMBER = re.compile(
    r"[A-Za-z\u4e00-\u9fff]{1,24}\s*[〔［【\[]\s*\d{4}\s*[〕］】\]]\s*\d{1,6}\s*号"
)
_ISSUER_END = r"(?:国务院|委员会|委员会办公室|人民政府(?:办公室)?|人民法院|人民检察院|工作领导小组办公室|联席会议办公室|管理委员会(?:办公室)?|(?:[\u4e00-\u9fff]{2,12})(?:局|厅|部|办|中心|集团(?:有限公司)?|公司|纪委|党委|工会))"
_FORMAL_ISSUER_TITLE = re.compile(
    r"(?:^|\n|【[^】]+】)\s*(?P<issuer>[^\n]{2,100}?)\s*(?:关于|(?:纪检监察|工作)?(?:简报|专刊|信息|动态))"
)
_HEADER_ISSUER = re.compile(
    r"(?:^|\n)\s*(?P<issuer>[^\n]{2,100})\s*\n[^\n]{0,100}(?:通知|函|决定|通报|批复|意见|办法|公告|简报|专刊|信息|动态)"
)
_EXPLICIT_ISSUER = re.compile(
    rf"(?:发文机关|发文单位|落款)\s*[:：]\s*(?P<issuer>[\u4e00-\u9fff、，,（）()\s]{{2,80}}?{_ISSUER_END})(?:\s|$)"
)
_SIGNATURE_ISSUER = re.compile(
    rf"(?:^|\n)\s*(?P<issuer>[\u4e00-\u9fff、，,（）()\s]{{2,80}}?{_ISSUER_END})\s*(?:\n|$)"
)
_INTERNAL_DEPARTMENT = re.compile(
    r"(?:业务|综合(?:管理)?|财务(?:资金)?|人力资源|风险合规|行政|编研)[一二三四五六七八九十\d]*(?:部|中心)$"
)
_ISSUER_WRAPPER = re.compile(
    r"^(?:【(?:以此为准|请再次以此为准|文件传阅|传阅)】|[（(](?:以此为准|请再次以此为准|盖章(?:后|版)?|正文|明电|文件处理表)[）)])\s*"
)
_NOT_AN_ISSUER = re.compile(
    r"(?:会议(?:听取|传达)|传达学习|为落实|根据.{0,40}文件|贯彻.{0,40}通知|或省级监管部门)"
)


@dataclass(frozen=True, slots=True)
class ProposedClassification:
    classification_status: Literal["classified", "needs_review"]
    content_origin: Literal["internal", "external"] | None
    business_category: BusinessCategory | None
    raw_issuer: str | None
    canonical_issuer: str | None
    document_number: str | None
    document_type: str | None
    decision_source: str
    confidence: float
    origin_evidence_source: str
    origin_evidence_quote: str
    classification_evidence_source: str
    classification_evidence_quote: str
    review_reason: str | None
    origin_conflict: str | None = None


def classify_dossier(
    dossier: OAEvidenceDossier,
    config: PrivateClassificationConfig,
) -> ProposedClassification:
    """Classify one dossier without consulting another OA decision."""
    texts = _dossier_texts(dossier)
    document_match = _direct_document_match(dossier, config)
    issuer_evidence = _strong_external_issuer(dossier, config)
    issuer = issuer_evidence[0] if issuer_evidence is not None else None
    internal_lock = _strong_internal_lock(dossier, document_match, issuer_evidence, config)
    if internal_lock is None and document_match is None and issuer_evidence is None:
        templates = [t for t in config.title_templates if re.search(t.pattern, dossier.normalized_title)]
        if templates and all(t.content_origin == "internal" for t in templates):
            internal_lock = ("title_template", dossier.normalized_title)
    conflict = None
    title_numbers = configured_document_candidates(dossier.title, config)
    if internal_lock is None and (len(title_numbers) > 1 or dossier.primary_attachment_conflict):
        return _review(None, "main_evidence_conflict", dossier)

    if internal_lock is not None:
        origin, origin_source, origin_quote = "internal", internal_lock[0], internal_lock[1]
        if dossier.primary_attachment_conflict:
            conflict = "internal_process_vs_supporting_attachment_conflict"
        elif (
            (document_match is not None and document_match[1] != config.self_issuer)
            or (issuer_evidence is not None and issuer_evidence[0] != config.self_issuer)
        ):
            conflict = "internal_process_vs_external_supporting_document"
    elif document_match is not None:
        origin, origin_source, origin_quote = "external", document_match[3], document_match[0]
        issuer = document_match[1]
    elif _FILE_TRANSFER.search(dossier.title) and issuer_evidence is None:
        match = _FILE_TRANSFER.search(dossier.title)
        origin, origin_source, origin_quote = "external", "title_rule", match.group(0)  # type: ignore[union-attr]
    elif issuer_evidence is not None:
        if issuer_evidence[0] == config.self_issuer:
            origin, origin_source, origin_quote = "internal", issuer_evidence[1], issuer_evidence[2]
        else:
            origin, origin_source, origin_quote = "external", issuer_evidence[1], issuer_evidence[2]
    else:
        return _review(None, "origin_unresolved", dossier)

    if origin == "external":
        if issuer is None:
            return _review("external", "issuer_missing", dossier, origin_source, origin_quote)
        document_type = document_match[2] if document_match else None
        return ProposedClassification(
            "classified", "external", None, issuer_evidence[2] if issuer_evidence and issuer_evidence[0] == issuer else issuer, issuer,
            document_match[0] if document_match else dossier.document_number,
            document_type, origin_source, 0.99, origin_source, origin_quote,
            origin_source, issuer, None, conflict,
        )

    internal = classify_by_content(dossier.title, texts)
    if internal is not None:
        category, evidence = internal.business_category, internal.evidence
    else:
        matched = _special_internal_match(dossier.title)
        if matched is None:
            return _review("internal", "business_category_missing", dossier, origin_source, origin_quote)
        category, evidence = matched
    return ProposedClassification(
        "classified", "internal", category, None, None, dossier.document_number,
        internal.document_type if internal else None,
        "content_rule", 0.96, origin_source, origin_quote,
        "title_rule" if evidence and evidence in dossier.title else "content_rule",
        evidence, None, conflict,
    )


def _strong_internal_lock(
    dossier: OAEvidenceDossier,
    document_match: tuple[str, str, str | None, str] | None,
    issuer_evidence: tuple[str, str, str] | None,
    config: PrivateClassificationConfig,
) -> tuple[str, str] | None:
    form_title = re.sub(r"《[^》]*》|〈[^〉]*〉", "", dossier.normalized_title)
    match = _STRONG_INTERNAL.search(form_title)
    if match is not None and re.search(r"关于.*(?:印发|转发)|管理办法|管理制度|议事规则", form_title):
        match = None
    if match is not None:
        return "title_rule", match.group(0)
    if config.self_issuer:
        names = {config.self_issuer, *(alias for alias, canonical in config.issuer_aliases.items()
                                       if canonical == config.self_issuer)}
        for name in sorted(names, key=len, reverse=True):
            if dossier.title.startswith(name) and (match := _SELF_DOCUMENT_KIND.match(dossier.title[len(name):])):
                return "title_rule", (name + match.group(0))[:80]
    if document_match is not None and document_match[1] == config.self_issuer:
        return document_match[3], document_match[0]
    if issuer_evidence is not None and issuer_evidence[0] == config.self_issuer:
        return issuer_evidence[1], issuer_evidence[2]
    # An initiator is only weak context; it cannot reverse the direct issuer
    # shown by this OA's own title/header/signature.
    if issuer_evidence is not None or document_match is not None:
        return None
    if dossier.initiator_profile == "internal" and not _FILE_TRANSFER.search(dossier.title):
        subject = classify_by_content(dossier.title, ())
        if subject is not None:
            return "title_and_initiator", subject.evidence
    return None


def _strong_external_issuer(
    dossier: OAEvidenceDossier,
    config: PrivateClassificationConfig,
) -> tuple[str, str, str] | None:
    """Require issuer context, not merely an organization name anywhere."""
    if dossier.verified_header_issuers:
        normalized = [config.issuer_aliases.get(name) or normalize_canonical_issuer(name, config)
                      for name in dossier.verified_header_issuers]
        if all(normalized):
            source = {"visual_seal": "visual_seal", "visual_imprint": "visual_imprint"}.get(
                dossier.verified_issuer_method, "document_header")
            return "、".join(dict.fromkeys(normalized)), source, "、".join(dossier.verified_header_issuers)
    if dossier.layout:
        signed = {name: config.issuer_aliases[name] for name, _ in dossier.layout.dated_signatures
                  if name in config.issuer_aliases}
        if signed and len(set(signed.values())) == 1:
            name = next(iter(signed))
            return signed[name], "signature", name
        if not signed:
            headers = {config.issuer_aliases.get(name) for name in dossier.layout.red_header}
            drafters = {config.issuer_aliases.get(name) for label, name in dossier.layout.routing_slots
                        if label == "拟文单位"}
            if len(headers) == 1 and None not in headers and headers == drafters:
                return next(iter(headers)), "document_header", dossier.layout.red_header[0]
    attachment = dossier.primary_attachment
    sources = (
        ("title_rule", dossier.title),
        ("attachment_filename", attachment.name if attachment else None),
        ("document_header", attachment.header_excerpt if attachment else None),
        ("signature", attachment.signature_excerpt if attachment else None),
    )
    for source, value in sources:
        if not value:
            continue
        candidate = _issuer_from_source(source, value)
        if candidate is None:
            continue
        canonical = _canonical_issuer(candidate, config)
        if canonical is not None:
            return canonical, source, candidate
    return None


def _issuer_from_source(source: str, value: str) -> str | None:
    """Extract only a direct issuer position, never an organization merely cited."""
    # Parser products are Markdown. Formatting is not part of an issuer name.
    value = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", value)
    value = value.replace("**", "").replace("__", "")
    patterns = (_EXPLICIT_ISSUER, _FORMAL_ISSUER_TITLE)
    if source == "document_header":
        patterns += (_HEADER_ISSUER,)
    if source == "signature":
        patterns += (_SIGNATURE_ISSUER,)
    for pattern in patterns:
        if match := pattern.search(value):
            candidate = _outer_issuer(_clean_issuer(match.group("issuer")))
            if _is_formal_issuer(candidate):
                return candidate
    return None


def _clean_issuer(value: str) -> str:
    value = value.strip()
    while True:
        cleaned = re.sub(r"^(?:【[^】]+】|[（(](?:新增|[一二三四五\d]+次办理)[^）)]*[）)]|[（(](?:盖章版|扫描件|原件|复印件|定稿|正式稿|最终版)[）)])\s*", "", value)
        cleaned = _ISSUER_WRAPPER.sub("", cleaned)
        if cleaned == value:
            break
        value = cleaned
    value = re.sub(r"^(?:新增[^：:。\n]{1,20}批示|[一二三四五\d]+次办理)\s*[:：、，,\-—]*\s*", "", value)
    return re.sub(r"[\s，,、]+", "、", value).strip("、")


def _outer_issuer(value: str) -> str:
    """Keep the current forwarding issuer; upstream issuers remain evidence only."""
    return value.split("转发", 1)[0].strip("、，,")


def _is_formal_issuer(value: str) -> bool:
    if (len(value) < 4 and value != "国务院") or _NOT_AN_ISSUER.search(value):
        return False
    if "、" in value:
        return all(_is_formal_issuer(part) for part in value.split("、"))
    if re.search(r"批示|办理|收件|路演厅|会议室", value):
        return False
    if value.startswith(("根据", "贯彻", "转发", "落实", "参照", "按照")):
        return False
    if _INTERNAL_DEPARTMENT.fullmatch(value):
        return False
    if value in {"团有限公司", "化广电旅游局"}:
        return False
    return re.fullmatch(
        rf"(?:{_ISSUER_END}|[\u4e00-\u9fff、，,（）()]+{_ISSUER_END})", value
    ) is not None


def _canonical_issuer(
    raw_issuer: str, config: PrivateClassificationConfig
) -> str | None:
    """Aliases normalize spelling; a formal name is self-canonical evidence."""
    if "、" in raw_issuer:
        parts = [_canonical_issuer(part, config) for part in raw_issuer.split("、")]
        return "、".join(sorted(set(parts), reverse=True)) if all(parts) else None
    if raw_issuer == config.self_issuer:
        return config.self_issuer
    resolved = normalize_issuer(raw_issuer, config.issuer_aliases)
    if resolved.canonical_issuer is not None:
        return resolved.canonical_issuer
    if _is_formal_issuer(raw_issuer):
        return raw_issuer
    return None


def normalize_canonical_issuer(
    raw_issuer: str | None, config: PrivateClassificationConfig
) -> str | None:
    """Normalize only a direct, formal issuer; never turn prose into one."""
    if not raw_issuer:
        return None
    candidate = _outer_issuer(_clean_issuer(raw_issuer))
    return _canonical_issuer(candidate, config) if _is_formal_issuer(candidate) else None


def _direct_document_match(
    dossier: OAEvidenceDossier, config: PrivateClassificationConfig
) -> tuple[str, str, str | None, str] | None:
    attachment = dossier.primary_attachment
    for source, value in (
        ("document_number", dossier.document_number),
        ("document_number", dossier.title),
        ("document_header", attachment.header_excerpt if attachment else None),
    ):
        if value and (match := _configured_document_match(value, config)) is not None:
            return (*match, source)
    return None


def _configured_document_match(
    text: str, config: PrivateClassificationConfig
) -> tuple[str, str, str | None] | None:
    candidates = configured_document_candidates(text, config)
    return _clean_document_match(candidates[0]) if len(candidates) == 1 else None


def _clean_document_match(
    match: tuple[str, str, str | None]
) -> tuple[str, str, str | None]:
    raw, issuer, document_type = match
    token = _DOCUMENT_NUMBER.search(raw)
    quote = token.group(0) if token is not None else " ".join(raw.split())[:80]
    return quote[:80], issuer, document_type


def _dossier_texts(dossier: OAEvidenceDossier) -> tuple[str, ...]:
    attachment = dossier.primary_attachment
    if attachment is None:
        return ()
    ordered = (
        attachment.header_excerpt,
        attachment.body_excerpt,
        attachment.signature_excerpt,
    )
    return tuple(dict.fromkeys(value.strip() for value in ordered if value and value.strip()))


def _special_internal_match(title: str) -> tuple[BusinessCategory, str] | None:
    if match := _BUSINESS_DISBURSEMENT.search(title):
        return "02_业务项目与投放租后", match.group(0)
    if match := _OUTBOUND.search(title):
        return "09_对外报送与监管反馈", match.group(0)
    return None


def _review(
    origin: Literal["internal", "external"] | None,
    reason: str,
    dossier: OAEvidenceDossier,
    source: str = "none",
    quote: str = "",
) -> ProposedClassification:
    return ProposedClassification(
        "needs_review", origin, None, None, None, dossier.document_number, None,
        "deterministic", 0.0, source, quote, "none", "", reason,
    )
