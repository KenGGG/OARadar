"""Five-source library decisions enriched only from verified local artifacts."""
from __future__ import annotations

from oa_knowledge.code_revision import classifier_fingerprint
from oa_knowledge.runtime_paths import resolve_cache_path as resolve_cache_path

CLASSIFIER_IMPLEMENTATION_SHA256 = classifier_fingerprint()

from oa_knowledge.source_library.classifier import classify_library_item  # noqa: E402
from oa_knowledge.source_library.corporate import (  # noqa: E402
    _corporate_evidence as _corporate_evidence,
    _group_personnel_dispatch as _group_personnel_dispatch,
    _own_request_body as _own_request_body,
    _unknown_body_owner as _unknown_body_owner,
)
from oa_knowledge.source_library.external import (  # noqa: E402
    _district_inspection_request_issuer as _district_inspection_request_issuer,
    _district_workbook_request_contact as _district_workbook_request_contact,
    _exchange_notice_drafting_agency as _exchange_notice_drafting_agency,
    _external_evidence as _external_evidence,
    _external_location as _external_location,
    _external_reporting_category as _external_reporting_category,
    _government_circulation_category as _government_circulation_category,
    _joint_district_cover_issuers as _joint_district_cover_issuers,
    _linked_district_edoc_issuers as _linked_district_edoc_issuers,
    _linked_district_workbook_sender as _linked_district_workbook_sender,
    _municipal_approval_cover_issuer as _municipal_approval_cover_issuer,
    _signed_primary_issuer as _signed_primary_issuer,
    _unparsed_forwarded_word_issuer as _unparsed_forwarded_word_issuer,
)
from oa_knowledge.source_library.internal import (  # noqa: E402
    _department_brief as _department_brief,
    _internal_body_context as _internal_body_context,
    _internal_contract_consultation as _internal_contract_consultation,
    _internal_minutes as _internal_minutes,
    _internal_records_workflow as _internal_records_workflow,
    _linked_enterprise_roster_notice as _linked_enterprise_roster_notice,
    _linked_group_coinvestment as _linked_group_coinvestment,
    _linked_group_reporting_notice as _linked_group_reporting_notice,
    _linked_ip_worksheet_evidence as _linked_ip_worksheet_evidence,
    _linked_performance_assessment_evidence as _linked_performance_assessment_evidence,
    _linked_policy_meeting_evidence as _linked_policy_meeting_evidence,
    _linked_rent_notice_evidence as _linked_rent_notice_evidence,
    _linked_service_workbook_evidence as _linked_service_workbook_evidence,
    _linked_team_meeting_evidence as _linked_team_meeting_evidence,
    _linked_trademark_training_evidence as _linked_trademark_training_evidence,
    _monthly_disclosure_forms as _monthly_disclosure_forms,
    _own_completed_roster as _own_completed_roster,
    _project_application_body as _project_application_body,
    _review_primary_file_ids as _review_primary_file_ids,
    _self_form_body as _self_form_body,
    _self_reporting_form as _self_reporting_form,
    _self_service_reporting as _self_service_reporting,
    _title_primary_file_ids as _title_primary_file_ids,
    _verified_linked_text as _verified_linked_text,
)
from oa_knowledge.classification.regional import load_private_external_issuers  # noqa: E402
from oa_knowledge.source_library.issuer_patterns import (  # noqa: E402
    OWN_FORM_CAPTION,
    OWN_POLICY_CAPTION,
    compile_external_patterns,
)
from oa_knowledge.source_library.naming import (  # noqa: E402
    _readable_leaf as _readable_leaf,
    attachment_only_library,
    directory_names,
    item_directory_name,
    publish_library_index,
    source_directory,
)
from oa_knowledge.source_library.text_helpers import (  # noqa: E402
    _document_header_lines as _document_header_lines,
    _is_relay_form as _is_relay_form,
    _local_group_assignments as _local_group_assignments,
    _without_markdown_emphasis as _without_markdown_emphasis,
)

__all__ = [
    "CLASSIFIER_IMPLEMENTATION_SHA256",
    "OWN_FORM_CAPTION",
    "OWN_POLICY_CAPTION",
    "attachment_only_library",
    "classify_library_item",
    "compile_external_patterns",
    "directory_names",
    "item_directory_name",
    "load_private_external_issuers",
    "publish_library_index",
    "source_directory",
]
