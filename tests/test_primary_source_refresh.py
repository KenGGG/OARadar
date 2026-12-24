import pytest
from oa_knowledge.classification_refresh import improves


def candidate():
    return dict(archive_category_id='GROUP', archive_organization='合成集团', needs_review=False,
        classification_source='corporate_issuer', library_primary_basis='exact_title_filename',
        library_primary_file_ids=['1'])


def test_registered_group_main_document_supersedes_reference_source():
    assert improves(dict(archive_category_id='EXTERNAL', archive_organization='合成监管局', needs_review=False), candidate())


@pytest.mark.parametrize('changes', [dict(library_primary_basis=None), dict(library_primary_file_ids=[]),
    dict(needs_review=True), dict(archive_organization=None), dict(classification_source='transmission_title'),
    dict(library_primary_basis=None, library_title_match_fallback_file_ids=['1'])])
def test_fallback_or_insufficient_source_never_changes_resolved_category(changes):
    proposed = {**candidate(), **changes}
    assert not improves(dict(archive_category_id='EXTERNAL', archive_organization='合成监管局', needs_review=False), proposed)


def test_own_request_main_product_beats_a_reference_group_code():
    previous = dict(archive_category_id='GROUP', archive_organization='合成集团', needs_review=False,
        classification_source='primary_group_document_code')
    proposed = dict(archive_category_id='SELF', archive_organization='合成租赁', needs_review=False,
        classification_source='internal_body_context', original_title='关于合成事项的请示',
        library_primary_basis='exact_title_filename', library_primary_file_ids=['2'])
    assert improves(previous, proposed)
    proposed.pop('library_primary_basis')
    assert not improves(previous, proposed)


def test_verified_study_cover_corrects_a_cited_external_heading():
    previous = dict(archive_category_id='EXTERNAL', needs_review=False,
                    classification_source='external_heading_or_signature')
    proposed = dict(archive_category_id='PUBLICATION', needs_review=False,
                    archive_series='合成专题学习资料', matched_rule_id='C01',
                    classification_source='learning_title_and_body',
                    library_study_compilation_confirmed=True)
    assert improves(previous, proposed)
    assert not improves(previous, {**proposed, 'library_study_compilation_confirmed': False})
    assert not improves(previous, {**proposed, 'matched_rule_id': 'C02'})
    assert not improves({**previous, 'classification_source': 'primary_external_document_code'}, proposed)
    assert not improves({**previous, 'archive_category_id': 'SELF'}, proposed)


def test_verified_original_primary_header_can_correct_fragmented_external_names():
    previous=dict(archive_category_id='EXTERNAL',archive_organization='合成原片段',needs_review=False,
                  classification_source='external_heading_or_signature')
    proposed=dict(archive_category_id='EXTERNAL',archive_organization=None,needs_review=False,
                  classification_source='verified_primary_header',library_primary_basis='verified_header',
                  library_primary_file_ids=['1'],library_header_evidence=[{'file_id':'1'}],
                  source_organizations=['澄川市合成办公室','澄川市另一合成办公室'])
    assert improves(previous,proposed)
    assert not improves(previous,{**proposed,'library_header_evidence':[]})
    assert not improves(previous,{**proposed,'library_primary_file_ids':[]})
    assert not improves({**previous,'classification_source':'primary_external_document_code'},proposed)
def test_attachment_signature_alone_does_not_move_existing_archive():
    previous = dict(archive_category_id="UNKNOWN", needs_review=True, virtual_archive_path="pending")
    proposed = dict(archive_category_id="EXTERNAL", needs_review=False, virtual_archive_path="external",
                    classification_source="body_issuer_label", body_issuer_evidence=["dated_signature"],
                    body_issuer_sources=["other_file"])
    assert not improves(previous, proposed)
    assert improves(previous, {**proposed, "body_issuer_sources": ["other_file", "primary_file"]})
    assert improves({}, proposed)
