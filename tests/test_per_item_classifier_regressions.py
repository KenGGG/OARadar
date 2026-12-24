from dataclasses import replace

import pytest

from oa_knowledge.classification.evidence_dossier import OAEvidenceDossier
from oa_knowledge.classification.per_item_classifier import (
    classify_dossier,
    normalize_canonical_issuer,
)
from oa_knowledge.classification.schemas import PrivateClassificationConfig


def _rules() -> PrivateClassificationConfig:
    return PrivateClassificationConfig.model_validate(
        {
            "initiators": {"internal": {"role": "internal", "aliases": ["内部经办人"]}},
            "document_number_issuers": [
                {
                    "pattern": r"甲集团〔2026〕\d+号",
                    "canonical_issuer": "甲金融服务集团有限公司",
                    "document_type": "通知",
                }
            ],
            "self_issuer": "澄川星达融资租赁有限公司",
            "issuer_aliases": {"甲集团": "甲金融服务集团有限公司", "星达租赁": "澄川星达融资租赁有限公司",
                               "星达融资租赁": "澄川星达融资租赁有限公司"},
            "title_templates": [{"pattern": r"^不会匹配$", "content_origin": "internal", "flow_type": "approval"}],
        }
    )


def _dossier(title: str, *, document_number: str | None = None) -> OAEvidenceDossier:
    return OAEvidenceDossier(
        oa_item_key="done:synthetic-1",
        current_decision_id=1,
        title=title,
        normalized_title=title,
        initiator="内部经办人",
        initiator_profile="internal",
        relay_from=None,
        workflow_name=None,
        form_name=None,
        document_number=document_number,
        no_attachment_confirmed=True,
        attachments=(),
        primary_attachment=None,
        primary_attachment_reason="no_attachment_confirmed",
        primary_attachment_conflict=False,
    )


def test_classification_signature_tracks_product_and_relay_evidence():
    from oa_knowledge.classification.evidence_dossier import AttachmentEvidence, dossier_material_signature

    initial = _dossier("合成分类复核样本")
    fingerprint = dossier_material_signature(initial)
    assert dossier_material_signature(replace(initial, current_decision_id=2)) == fingerprint
    assert dossier_material_signature(replace(initial, relay_from="合成来源")) != fingerprint
    assert dossier_material_signature(replace(initial, primary_product_sha256="a" * 64)) != fingerprint
    first = AttachmentEvidence(1, "first.pdf", "official_attachment", "a" * 64, None, None, None, None)
    second = replace(first, file_id=2, name="second.pdf")
    paired = replace(initial, attachments=(first, second), primary_attachment=first, no_attachment_confirmed=False)
    assert dossier_material_signature(paired) != dossier_material_signature(replace(paired, primary_attachment=second))


def test_document_layout_keeps_routing_and_relay_separate_from_signed_evidence():
    from oa_knowledge.classification.document_layout import extract_document_layout

    layout = extract_document_layout(
        "版头：合成文件\n文号：合成〔2026〕7号\n印章主体：合成甲\n"
        "| 拟文单位 | 合成乙 | 转发单位 | 合成戊 |\n"
        "| 拟文单位 | 来文单位 | 原发单位 | 转发单位 |\n原发单位：合成丙\n正文引用合成丁。\n"
        "**合成甲**\n2026年3月2日"
    )
    assert layout.red_header == ("合成文件",)
    assert layout.doc_code == ("合成〔2026〕7号",)
    assert layout.seals == ("合成甲",)
    assert layout.routing_slots == (("拟文单位", "合成乙"),)
    assert layout.relay_chain == (("转发单位", "合成戊"), ("原发单位", "合成丙"))
    assert layout.dated_signatures == (("合成甲", "2026年3月2日"),)


def test_signature_date_must_exist_on_the_calendar():
    from oa_knowledge.classification.document_layout import extract_document_layout

    layout = extract_document_layout("合成甲\n2025年2月29日\n合成乙\n2024年2月29日\n合成丙\n2026年13月1日")
    assert layout.dated_signatures == (("合成乙", "2024年2月29日"),)


def test_empty_edge_cells_preserve_routing_pairs():
    from oa_knowledge.classification.document_layout import extract_document_layout

    layout = extract_document_layout("||空栏说明|拟文单位|合成甲|\n|来文单位|合成乙|填报单位||")
    assert layout.routing_slots == (("拟文单位", "合成甲"), ("来文单位", "合成乙"))


def test_table_cells_do_not_form_standalone_dated_signatures():
    from oa_knowledge.classification.document_layout import extract_document_layout

    layout = extract_document_layout(
        "| 合成甲 |\n| 2026年3月2日 |\n合成乙\n| 2026年3月3日 |\n"
        "| 合成丙 |\n2026年3月4日\n合成丁\n2026年3月5日"
    )
    assert layout.dated_signatures == (("合成丁", "2026年3月5日"),)


def test_configured_header_alias_requires_matching_drafter():
    from oa_knowledge.classification.document_layout import extract_document_layout

    base = _dossier("合成通知")
    def issuer(fields):
        return classify_dossier(replace(base, layout=extract_document_layout(fields)), _rules()).canonical_issuer

    assert issuer("版头：甲集团\n拟文单位：甲集团") == "甲金融服务集团有限公司"
    for evidence in ("来文单位：甲集团", "拟文单位：星达租赁", "转发单位：甲集团",
                     "拟文单位：甲集团\n拟文单位：待核"):
        assert issuer("版头：甲集团\n" + evidence) is None


def test_document_number_beats_original_sender_marker() -> None:
    result = classify_dossier(
        _dossier("【传阅】甲集团通知（由经办人原发）", document_number="甲集团〔2026〕8号"),
        _rules(),
    )

    assert result.classification_status == "classified"
    assert result.content_origin == "external"
    assert result.canonical_issuer == "甲金融服务集团有限公司"


def test_quoted_project_regulation_does_not_lock_internal():
    result = classify_dossier(_dossier("甲集团〔2026〕8号关于印发《项目立项议事规则》的通知"), _rules())
    assert result.content_origin == "external"


def test_longer_issuer_is_not_truncated_to_alias():
    assert normalize_canonical_issuer("甲集团子公司", _rules()) == "甲集团子公司"


def test_multiple_numbers_and_citations_do_not_select_first_rule():
    from oa_knowledge.classification.metadata_rules import resolve_configured_document_issuer
    assert resolve_configured_document_issuer("甲集团〔2026〕1号；甲集团〔2026〕2号", _rules()) is None
    assert resolve_configured_document_issuer("根据甲集团〔2026〕1号办理", _rules()) is None


def test_internal_form_keeps_origin_with_external_reference():
    result = classify_dossier(_dossier("业务合同审批表—甲项目保密协议（根据甲集团〔2026〕1号）"), _rules())
    assert result.content_origin == "internal"


def test_six_groups_require_evidence_for_legacy_ambiguous_categories():
    from oa_knowledge.classification.internal_classification import internal_display_group
    assert internal_display_group("03_风险合规审计法务", "财务报表审计") == "财务资金"
    assert internal_display_group("99_其他内部", "未识别材料") is None
    assert internal_display_group("06_人力资源") == "人事行政与党群"


def test_original_sender_marker_does_not_alone_make_an_item_external() -> None:
    result = classify_dossier(_dossier("业务一部工作会议纪要（由经办人原发）"), _rules())

    assert result.classification_status == "classified"
    assert result.content_origin == "internal"
    assert result.business_category == "05_经营计划与绩效考核"


def test_topic_beats_generic_contract_and_seal_forms() -> None:
    project = classify_dossier(_dossier("业务合同审批表—甲项目保密协议"), _rules())
    archive = classify_dossier(_dossier("用印申请—档案整理"), _rules())

    assert (project.content_origin, project.business_category) == (
        "internal", "02_业务项目与投放租后"
    )
    assert (archive.content_origin, archive.business_category) == (
        "internal", "08_行政采购与信息化"
    )


def test_bare_original_sender_marker_stays_unresolved() -> None:
    result = classify_dossier(_dossier("请阅材料（由经办人原发）"), _rules())

    assert result.classification_status == "needs_review"
    assert result.content_origin is None
    assert result.review_reason == "origin_unresolved"


@pytest.mark.parametrize("title", [
    "## 甲市财政局关于资金管理的通知",
    "**甲市财政局**关于资金管理的通知",
])
def test_markdown_formatting_does_not_hide_explicit_issuer(title):
    result = classify_dossier(_dossier(title), _rules())
    assert result.classification_status == "classified"
    assert result.canonical_issuer == "甲市财政局"


def test_current_outer_issuer_is_kept_without_inventing_an_alias() -> None:
    result = classify_dossier(
        _dossier("甲区财政局转发乙市财政局转发国务院关于资金管理的通知"),
        _rules(),
    )

    assert result.classification_status == "classified"
    assert result.content_origin == "external"
    assert result.raw_issuer == "甲区财政局"
    assert result.canonical_issuer == "甲区财政局"


def test_internal_department_is_not_treated_as_external_issuer() -> None:
    result = classify_dossier(_dossier("业务一部工作简报"), _rules())

    assert result.content_origin != "external"


def test_state_council_is_a_direct_external_issuer() -> None:
    result = classify_dossier(_dossier("国务院关于开展专项工作的意见（由经办人原发）"), _rules())

    assert result.classification_status == "classified"
    assert result.content_origin == "external"
    assert result.canonical_issuer == "国务院"


def test_complete_self_company_board_meeting_keeps_governance_category() -> None:
    result = classify_dossier(
        replace(
            _dossier("星达融资租赁关于召开合成董事会测试会议的通知（审议合成薪酬议案）"),
            initiator_profile="mixed",
        ),
        _rules(),
    )

    assert (result.content_origin, result.business_category) == (
        "internal", "01_公司治理与决策"
    )


@pytest.mark.parametrize(("title", "category"), [
    ("采购合同审批表（常年法律顾问协议书）", "03_风险合规审计法务"),
    ("采购合同审批表（员工福利服务协议）", "06_人力资源"),
    ("采购合同审批表（员工培训服务协议）", "06_人力资源"),
    ("采购合同审批表（年度审计服务）", "03_风险合规审计法务"),
    ("采购合同审批表（档案整理服务）", "08_行政采购与信息化"),
    ("采购合同审批表（软件许可服务）", "08_行政采购与信息化"),
    ("甲项目尽职调查的内部请示", "02_业务项目与投放租后"),
])
def test_specific_subject_before_form(title, category):
    result = classify_dossier(replace(_dossier(title), initiator_profile="mixed"), _rules())
    assert (result.content_origin, result.business_category) == ("internal", category)


@pytest.mark.parametrize("prefix", ["新增某同志批示：", "【新增某同志批示】", "二次办理：", "【文件传阅】（新增某同志批示）（二次办理，新增另一同志批示）"])
def test_processing_annotation_is_not_part_of_issuer(prefix):
    title = prefix + "国务院办公厅关于专项工作的通知"
    result = classify_dossier(_dossier(title), _rules())
    assert result.canonical_issuer == "国务院办公厅"
    assert _dossier(title).title == title


def test_joint_issuers_remain_separate():
    result = classify_dossier(_dossier("(盖章版)甲市财政局 乙市审计局关于联合检查的通知"), _rules())
    assert result.canonical_issuer == "甲市财政局、乙市审计局"


def test_issuer_normalization_removes_display_wrappers_and_stabilizes_joint_members():
    assert normalize_canonical_issuer(
        "（请再次以此为准）（盖章后）乙市审计局、甲市财政局",
        _rules(),
    ) == "甲市财政局、乙市审计局"


@pytest.mark.parametrize("value", [
    "会议听取了甲市财政局汇报",
    "传达学习了甲市财政局文件",
    "为落实甲市财政局通知",
    "团有限公司",
    "示范省地方金融监督管理局(或省级监管部门)",
])
def test_issuer_normalization_rejects_non_issuer_text(value: str):
    assert normalize_canonical_issuer(value, _rules()) is None


def test_board_procedure_does_not_override_subject():
    result = classify_dossier(_dossier("内部事项呈批表（经董事会审议的通知存款管理办法）"), _rules())
    assert result.business_category == "04_财务资金与融资"


@pytest.mark.parametrize(("title", "category"), [
    ("星达租赁合成测试董事会会议材料", "01_公司治理与决策"),
    ("澄川星达融资租赁有限公司合成测试发展定位与经营规划报告", "05_经营计划与绩效考核"),
])
def test_self_owned_materials_are_internal_even_with_unknown_initiator(title, category):
    result = classify_dossier(replace(_dossier(title), initiator_profile="unknown"), _rules())
    assert (result.content_origin, result.business_category) == ("internal", category)


def test_self_company_recipient_does_not_make_external_notice_internal():
    result = classify_dossier(
        _dossier("甲市财政局关于通知星达租赁报送统计数据的函"), _rules()
    )
    assert result.content_origin == "external"
    assert result.canonical_issuer == "甲市财政局"


def test_procurement_form_without_a_subject_requires_evidence():
    result = classify_dossier(_dossier("采购合同审批表（甲机构）"), _rules())
    assert result.content_origin == "internal"
    assert result.classification_status == "needs_review"
    assert result.review_reason == "business_category_missing"


def test_department_without_parent_organization_is_not_a_complete_issuer():
    result = classify_dossier(_dossier("【文件传阅】编研部关于资料整理的通知"), _rules())
    assert result.content_origin == "external"
    assert result.classification_status == "needs_review"
    assert result.canonical_issuer is None
