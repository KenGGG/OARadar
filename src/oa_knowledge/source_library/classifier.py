"""Main five-source archive classification entry point."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from types import SimpleNamespace

from sqlalchemy import select

import oa_knowledge.source_library as _source_library_pkg
from oa_knowledge.archive.integrity import sha256_file
from oa_knowledge.archive_classification import ArchiveRules, CATEGORIES, CLASSIFIER_REVISION, library_metadata_hash
from oa_knowledge.db.models import (
    ArchiveClassificationPlan,
    ArchiveClassificationResult,
    ArchivedFile,
    OAItem,
    TitleReviewEvidence,
)
from oa_knowledge.source_evidence import confirmed_study_compilation
from oa_knowledge.source_library.corporate import (
    _corporate_evidence,
    _group_personnel_dispatch,
    _own_request_body,
    _unknown_body_owner,
)
from oa_knowledge.source_library.external import (
    _district_inspection_request_issuer,
    _exchange_notice_drafting_agency,
    _external_evidence,
    _external_location,
    _external_reporting_category,
    _government_circulation_category,
    _joint_district_cover_issuers,
    _linked_district_edoc_issuers,
    _linked_district_workbook_sender,
    _municipal_approval_cover_issuer,
    _signed_primary_issuer,
    _unparsed_forwarded_word_issuer,
)
from oa_knowledge.source_library.internal import (
    _department_brief,
    _internal_body_context,
    _internal_contract_consultation,
    _internal_minutes,
    _internal_records_workflow,
    _linked_enterprise_roster_notice,
    _linked_group_coinvestment,
    _linked_group_reporting_notice,
    _linked_ip_worksheet_evidence,
    _linked_performance_assessment_evidence,
    _linked_policy_meeting_evidence,
    _linked_rent_notice_evidence,
    _linked_service_workbook_evidence,
    _linked_team_meeting_evidence,
    _linked_trademark_training_evidence,
    _monthly_disclosure_forms,
    _own_completed_roster,
    _project_application_body,
    _review_primary_file_ids,
    _self_form_body,
    _self_reporting_form,
    _self_service_reporting,
    _title_primary_file_ids,
)
from oa_knowledge.classification.regional import private_routing_config
from oa_knowledge.classification.document_layout import extract_document_layout, numbered_letter_issuer
from oa_knowledge.source_library.naming import item_directory_name
from oa_knowledge.source_library.text_helpers import (
    single_form_fields,
    _document_header_lines,
    _is_relay_form,
    _local_group_assignments,
    _without_markdown_emphasis,
)
from oa_knowledge.title_screening import safe_segment, title_hash


@dataclass(slots=True)
class _Sources:
    """One manifest item and its ordered evidence inputs."""
    files: list[ArchivedFile]
    preview: TitleReviewEvidence | None
    payload: dict
    labeled_primary: set[int]
    title_primary: set[int]
    preferred: set[int]
    use_title_primary: bool
    signatures: list[tuple] = field(default_factory=list)


@dataclass(slots=True)
class _Links:
    """Verified correlations with related records, in signature order."""
    edoc_issuers: tuple = ()
    team_meeting: tuple = ()
    policy_meeting: tuple = ()
    trademark_training: tuple = ()
    performance_assessments: tuple = ()
    group_report: tuple | None = None
    coinvestment: tuple | None = None
    completed_roster: tuple = ()
    enterprise_roster: tuple | None = None


@dataclass(slots=True)
class _Documents:
    """Attachment evidence retained across the ordered classification stages."""
    bodies: list[str] = field(default_factory=list)
    roles: list[str] = field(default_factory=list)
    filenames: list[str] = field(default_factory=list)
    verified_names: list[str] = field(default_factory=list)
    primary: list[str] = field(default_factory=list)
    selected_title_primary: set[int] = field(default_factory=set)
    ocr: set[str] = field(default_factory=set)
    approval_issuers: set[str] = field(default_factory=set)
    inspection_issuer: str | None = None
    district_workbook: tuple | None = None
    joint_issuers: tuple = ()
    drafting_agency: str | None = None
    audit_ledger: bool = False
    rent_notices: tuple = ()
    service_workbooks: tuple = ()
    ip_worksheet: tuple = ()
    resource_submission: bool = False
    dispatch_code: str | None = None
    municipal_covers: list[tuple[str | None, str]] = field(default_factory=list)
    combined_dispatch: bool = False
    asset_report_notice: bool = False


def _load_sources(session, row, use_title_primary):
    item = session.scalar(select(OAItem).where(OAItem.oa_item_key == row.oa_item_key))
    files = list(session.scalars(select(ArchivedFile).where(ArchivedFile.oa_item_id == item.id).order_by(ArchivedFile.id))) if item else []
    preview = session.scalar(select(TitleReviewEvidence).where(
        TitleReviewEvidence.oa_item_key == row.oa_item_key,
        TitleReviewEvidence.title_sha256 == title_hash(row.title),
    ).order_by(TitleReviewEvidence.id.desc()).limit(1))
    payload = json.loads(preview.payload_json) if preview else {}
    labeled_primary = _review_primary_file_ids(files, payload)
    official = {source.id for source in files if source.file_role == 'official_body'}
    title_primary = (_title_primary_file_ids(files, row.title)
                     if use_title_primary and not labeled_primary and not official else set())
    return item, _Sources(files, preview, payload, labeled_primary, title_primary,
                          official or labeled_primary or title_primary, use_title_primary)


def _collect_links(session, settings, rules, row, sources, assignment_policy):
    files, payload, signatures = sources.files, sources.payload, sources.signatures
    links = _Links()
    assignment_body = payload.get('body')
    if (payload.get('source') not in {'oa_body_preview', 'verified_local_body'}
            or payload.get('body_truncated') or not isinstance(assignment_body, str)):
        assignment_body = None
    local_assignments, assignment_policy_sha256 = _local_group_assignments(
        settings, rules, row.title, assignment_body, policy=assignment_policy)
    group_assignment = rules.group_assignment(row.title, getattr(row, 'sender', None), local_assignments,
                                              verified_body=assignment_body)
    if group_assignment:
        signatures.append(('configured_group_assignment', group_assignment['id'], assignment_policy_sha256))
    links.edoc_issuers = _linked_district_edoc_issuers(rules, row.title, payload)
    if links.edoc_issuers:
        signatures.append(('linked_edoc', payload['forwarded_edoc_evidence']['target_sha256'],
                           payload['forwarded_edoc_evidence']['text_sha256']))
    links.team_meeting = _linked_team_meeting_evidence(session, settings, rules, row, payload) if not files else ()
    if links.team_meeting:
        signatures.append(('linked_team_meeting_evidence', links.team_meeting))
    links.policy_meeting = _linked_policy_meeting_evidence(session, settings, rules, row, payload) if not files else ()
    if links.policy_meeting:
        signatures.append(('linked_policy_meeting_evidence', links.policy_meeting))
    links.trademark_training = _linked_trademark_training_evidence(session, settings, rules, row) if not files else ()
    if links.trademark_training:
        signatures.append(('linked_trademark_training_evidence', links.trademark_training))
    links.performance_assessments = _linked_performance_assessment_evidence(session, settings, rules, row.title, files)
    if links.performance_assessments:
        signatures.append(('linked_performance_assessment_evidence', links.performance_assessments))
    links.group_report = _linked_group_reporting_notice(session, settings, rules, row, files)
    if links.group_report:
        signatures.append(('linked_group_reporting_notice', links.group_report[1]))
    links.coinvestment = _linked_group_coinvestment(session, settings, rules, row, files, payload)
    if links.coinvestment:
        signatures.append(('linked_group_coinvestment', links.coinvestment[1]))
    links.completed_roster = _own_completed_roster(settings, rules, row, files, payload)
    if links.completed_roster:
        signatures.append(('own_completed_roster', links.completed_roster))
    links.enterprise_roster = _linked_enterprise_roster_notice(session, settings, row, files, rules)
    if links.enterprise_roster:
        signatures.append(('linked_enterprise_roster_notice', links.enterprise_roster))
    return links, group_assignment, (local_assignments, assignment_policy_sha256)


def _verified_headers(settings, rules, row, sources):
    from oa_knowledge.source_header_evidence import verified_primary_headers

    area = rules.regional.terms
    files, payload, signatures = sources.files, sources.payload, sources.signatures
    preferred = sources.preferred

    def normalize_header_issuer(name):
        configured=rules.issuer_matches([name])
        if configured:
            return configured[0][1]['name'] if len(configured)==1 and configured[0][0]=='EXTERNAL' else None
        recognized=list(dict.fromkeys(n for n,_ in _external_evidence(rules, name, [], [])))
        return recognized[0] if len(recognized)==1 else None
    header=verified_primary_headers(settings,files,payload,preferred,normalize_header_issuer)
    dispatch_footer = (verified_primary_headers(settings, files, {}, preferred, normalize_header_issuer,
                                                method='visual_dispatch_footer')
                       if len(preferred) == 1 and '批示' in row.title else None)
    if dispatch_footer and (not area or dispatch_footer['names'] != [f'中共{area.city}市委办公厅']
                            or dispatch_footer['proofs'][0]['page'] != 1):
        dispatch_footer = None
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
    return header, dispatch_footer, policy_seals


def _collect_file_links(session, settings, rules, row, sources, docs, source, artifact, text):
    files, payload, signatures = sources.files, sources.payload, sources.signatures
    preferred = sources.preferred
    if source.file_role == 'official_body' and preferred == {source.id}:
        signed = _signed_primary_issuer(source.original_name or '', text)
        if signed:
            matches = rules.issuer_matches([signed])
            if len(matches) == 1 and matches[0][0] == 'EXTERNAL':
                docs.approval_issuers.add(matches[0][1]['name'])
    if (not docs.district_workbook and payload.get('source') in {'oa_body_preview', 'verified_local_body'}
            and not payload.get('body_truncated') and isinstance(payload.get('body'), str)):
        docs.district_workbook = _linked_district_workbook_sender(
            session, settings, rules, row, source, artifact, payload['body'])
        if docs.district_workbook:
            signatures.append(('linked_district_workbook_sender', docs.district_workbook))
    if (not docs.inspection_issuer and row.title.startswith('【巡视-')
            and payload.get('source') in {'oa_body_preview', 'verified_local_body'}
            and not payload.get('body_truncated') and isinstance(payload.get('body'), str)):
        docs.inspection_issuer = _district_inspection_request_issuer(
            rules, row.title, source.original_name, text, payload['body'])
        if docs.inspection_issuer:
            signatures.append(('district_inspection_request', title_hash(payload['body'])))
    if len(files) == 2:
        companion = next(file for file in files if file.id != source.id)
        agency = (_exchange_notice_drafting_agency(rules, row.title, source.original_name,
                                                    companion.original_name, text)
                  if companion.download_status == 'verified' else None)
        if agency:
            docs.drafting_agency = agency
    if len(files) == 1:
        docs.ip_worksheet = _linked_ip_worksheet_evidence(session, settings, rules, row.title, source)
        if docs.ip_worksheet:
            signatures.append(('linked_ip_worksheet_evidence', docs.ip_worksheet))
        docs.rent_notices = _linked_rent_notice_evidence(session, settings, rules, row.title, source, text)
        if docs.rent_notices:
            signatures.append(('linked_rent_notice_evidence', docs.rent_notices))
        docs.service_workbooks = _linked_service_workbook_evidence(session, settings, rules, row.title, source, text)
        if docs.service_workbooks:
            signatures.append(('linked_service_workbook_evidence', docs.service_workbooks))


def _collect_document_markers(rules, row, sources, docs, source, text, dispatch_footer):
    area = rules.regional.terms
    title_primary = sources.title_primary
    if (source.original_name or '').lower().endswith('.xlsx'):
        own = rules.spec['mappings']['self_organization']['issuer_name_pattern']
        docs.audit_ledger |= bool(
            re.fullmatch(r'(?:' + own + r')20\d{2}年-20\d{2}年\d{1,2}月项目台账\.xlsx',
                         source.original_name or '', re.I)
            and re.search(r'^\|\s*序号\s*\|[^\n]*业务模式[^\n]*放款金额[^\n]*项目状态', text, re.M)
            and re.search(r'^\|\s*\d+\s*\|[^\n]*售后回租', text, re.M))
    if re.fullmatch(r'关于报送.{3,45}资源梳理表的事项', row.title):
        own = rules.spec['mappings']['self_organization']['issuer_name_pattern']
        if (re.search(r'资源梳理表[（(](?:' + own + r')[）)]\.xlsx?$', source.original_name or '', re.I)
                and re.search(r'^\|\s*[^|\n]{3,60}资源梳理表\s*\|', text, re.M)
                and re.search(r'^\|\s*\d+\s*\|[^|\n]+\|[^|\n]*融资租赁[^|\n]*\|\s*金融服务\s*\|', text, re.M)):
            docs.resource_submission = True
    if '批示' in row.title and source.file_role in {'official_attachment', 'direct_attachment'}:
        docs.municipal_covers.append((source.original_name, text))
        if dispatch_footer and str(source.id) in dispatch_footer['file_ids']:
            table = re.match(r'\s*<table\b[^>]*>.*?</table>', text, re.S)
            number = re.search(r'<td>编号</td><td>\s*([^<]+?)\s*</td>', table[0]) if table else None
            if number and '领导批示办理表' in text[:2400]:
                docs.dispatch_code = number[1]
        cover = re.fullmatch(r'[（(]([^()（）]{3,45}办公室)[）)]文电法规[科处][_-]文件呈批表\.pdf',
                             source.original_name or '', re.I)
        opening = re.sub(r'\s+', '', ''.join(_document_header_lines(text)[:2])).translate(
            str.maketrans('⽂⽰', '文示'))
        if opening.startswith('文件呈批表') and re.fullmatch(r'[^_]{3,45}办公室_文件呈批表\.pdf', source.original_name or ''):
            fields = single_form_fields(text, ('文件标题', '来文单位'))
            if fields.get('来文单位') and rules.normalize(fields['文件标题']) == rules.normalize(row.title):
                matches = rules.issuer_matches([fields['来文单位']])
                if len(matches) == 1 and matches[0][0] == 'EXTERNAL':
                    docs.approval_issuers.add(matches[0][1]['name'])
        if cover and opening.startswith('文件呈批表'):
            matches = rules.issuer_matches([cover[1]])
            if len(matches) == 1 and matches[0][0] == 'EXTERNAL':
                docs.approval_issuers.add(matches[0][1]['name'])
    if text.startswith('<!-- source-text: local-windows-ocr -->'):
        docs.ocr.add(text)
        if area and source.id in title_primary and rules.normalize(row.title) == '提醒函':
            opening = [re.sub(r'\s+', '', line) for line in _document_header_lines(text.split('\n', 1)[1])]
            if opening[:4] == ['##第1页', f'{area.city}地区公文交换站', '提醒函', '各公文交换单位：'] and any(
                    line.startswith('我站近期发现') for line in opening[4:7]):
                docs.approval_issuers.add(f'{area.city}地区公文交换站')


def _collect_documents(session, settings, rules, row, sources, dispatch_footer):
    from oa_knowledge.source_markdown.service import _active_artifact

    files, payload, signatures = sources.files, sources.payload, sources.signatures
    labeled_primary, title_primary = sources.labeled_primary, sources.title_primary
    docs = _Documents()
    primary_evidence, primary_filenames = [], []
    letter_caption = re.sub(r'^【文件传阅】|[（(]由[^()（）]+原发[）)]$', '', row.title or '').strip()
    for source in files:
        if not _is_relay_form(source.original_name or ""):
            docs.filenames.append(source.original_name or "")
            if source.download_status == 'verified' and source.sha256:
                docs.verified_names.append(source.original_name or "")
        artifact = _active_artifact(session, source)
        signatures.append((source.id, source.sha256, source.download_status,
                           artifact.id if artifact else None, artifact.product_sha256 if artifact else None,
                           source.file_role, source.original_name, source.content_object_id, source.local_relpath,
                           artifact.output_relpath if artifact else None))
        if not docs.joint_issuers and '巡视' in row.title:
            docs.joint_issuers = _joint_district_cover_issuers(settings, rules, row.title, source)
            if docs.joint_issuers:
                signatures.append(('joint_district_cover', docs.joint_issuers))
        if artifact is None and len(files) == 1:
            native_issuer = _unparsed_forwarded_word_issuer(settings, rules, row.title, source)
            if native_issuer:
                docs.approval_issuers.add(native_issuer)
                signatures.append(('unparsed_forwarded_word_issuer', native_issuer))
        if artifact is None or source.download_status != "verified" or artifact.source_sha256 != source.sha256:
            continue
        path = _source_library_pkg.resolve_cache_path(settings, artifact.output_relpath)
        if path.is_file() and sha256_file(path) == artifact.product_sha256:
            text = path.read_text(encoding="utf-8")
            _collect_file_links(session, settings, rules, row, sources, docs, source, artifact, text)
            _collect_document_markers(rules, row, sources, docs, source, text, dispatch_footer)
            if _is_relay_form(text):
                continue
            if sources.use_title_primary and letter_caption.endswith('函'):
                opening = _document_header_lines(text)[:4]
                issuer = numbered_letter_issuer(opening, letter_caption)
                if issuer:
                    matches = rules.issuer_matches([issuer])
                    if len(matches) == 1 and matches[0][0] == 'EXTERNAL':
                        text = '\n'.join(opening)
                        docs.selected_title_primary.add(source.id)
            docs.bodies.append(text)
            docs.roles.append('other_file')
            if (source.file_role == 'official_body' or source.id in labeled_primary or source.id in title_primary
                    or source.id in docs.selected_title_primary) and text.strip():
                primary_evidence.append(text)
                docs.roles[-1] = 'primary_file'
                primary_filenames.append(source.original_name or '')
                if source.id in title_primary:
                    docs.selected_title_primary.add(source.id)
    for filename, text in docs.municipal_covers:
        municipal_issuer = _municipal_approval_cover_issuer(rules, row.title, filename, text, dispatch_code=docs.dispatch_code)
        if municipal_issuer:
            docs.approval_issuers.add(municipal_issuer)
    if dispatch_footer:
        signatures.append(('verified_dispatch_footer', dispatch_footer['fingerprint']))
    # A merged dispatch explicitly contains several primary documents. The
    # collector's single "body" designation must not hide the other documents.
    docs.combined_dispatch = bool(re.search(r'[（(][一二三四五六七八九十两0-9]+文合办[）)]', row.title))
    if primary_evidence and not docs.combined_dispatch:
        docs.bodies, docs.filenames = primary_evidence, primary_filenames
        docs.roles = ['primary_file'] * len(primary_evidence)
    docs.primary = list(primary_evidence)
    docs.asset_report_notice = bool(re.fullmatch(r'关于发布《[^》]{5,90}资产检查报告整理和归档工作报告》的通知', row.title))
    if not primary_evidence or docs.asset_report_notice:
        preview = sources.preview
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
                        docs.bodies.append(body)
                        docs.roles.append(payload['source'])
                    docs.primary.append(body)
    return docs


def _body_issuers(rules, docs, review_rules, document_number):
    issuer_evidence = {}
    reviewed = {rule["canonical_issuer"]: {"document_prefix"} for rule in review_rules["rules"]
                if re.fullmatch(rule["pattern"], document_number)}
    issuer_sources = {}
    for body, role in zip(docs.bodies, docs.roles, strict=True):
        body = _without_markdown_emphasis(body)
        signature_text = '\n'.join(line for line in body.splitlines() if not re.match(r'\s*(?:!\[|<|https?://)', line))
        for signer, _ in extract_document_layout(signature_text).dated_signatures:
            if signer in review_rules["aliases"]:
                reviewed.setdefault(review_rules["aliases"][signer], set()).add("dated_signature_alias")
            name = re.sub(r"\s", "", signer)
            if rules.issuer_matches([name]):
                issuer_evidence.setdefault(name, set()).add("dated_signature")
                issuer_sources.setdefault(name, set()).add(role)
        for name in rules.body_issuers(body):
            issuer_evidence.setdefault(name, set()).add("explicit_issuer_field")
            issuer_sources.setdefault(name, set()).add(role)
    return issuer_evidence, issuer_sources, reviewed


def _apply_document_codes(result, rules, row, docs, issuers, own):
    if (result['archive_category_id']=='UNKNOWN' and not own
            and not _corporate_evidence(rules,row.title,[])
            and not re.search(r'董事会|监事会|办公会|内部事项|业务交接|我司',row.title)):
        headings=list(docs.filenames)
        for text in docs.bodies:
            headings.extend(re.sub(r'^[#*\s]+','',line).strip()for line in _document_header_lines(text))
        primary=[hit for heading in headings if (hit:=rules.primary_group_code(heading))]
        identities={record['id']for _,record in primary}
        dispatch_names = _group_personnel_dispatch(rules, row.title, docs.bodies) if len(identities) > 1 else []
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
    if issuers and result['archive_category_id']!='PUBLICATION' and result.get('classification_source')not in {'primary_group_document_code','primary_external_document_code','group_personnel_dispatch'}:
        matches = [rules.issuer_matches([name]) for name in set(issuers)]
        flattened = [match for group in matches for match in group]
        if all(matches) and len({mapping['id'] for _,mapping in flattened}) > 1 and all(category=='EXTERNAL' for category,_ in flattened):
            result.update(archive_category_id='EXTERNAL',archive_organization=None,archive_bucket='联合来文',
                source_organizations=list(dict.fromkeys(mapping['name'] for _,mapping in flattened)),
                classification_source='body_joint_issuers',classification_status='classified',needs_review=False,
                source_organization_verified=True,
                classification_reason='多个已核实的外部联合发文单位')


def _classify_attachment_headings(result, rules, row, docs):
    # Supplement metadata with each attachment's own heading/document code.
    candidates = []
    for heading in [row.title,*docs.filenames]:
        matched=rules._prefix_matches(rules.normalize(heading))
        if len(matched)>1 and all(category=='EXTERNAL' for category,_ in matched):
            for _,mapping in matched:
                candidates.append({**result,'archive_category_id':'EXTERNAL','archive_organization':mapping['name'],
                    'archive_series':None,'classification_status':'classified','needs_review':False})
    body_headings = []
    for text in docs.bodies:
        for line in _document_header_lines(text):
            heading = re.sub(r"^[#*\s]+", "", line).strip()
            if re.match(r"(?:根据|按照|依据|引用|参照)", heading):
                continue
            has_code = any(mapping.get("document_code_pattern") and re.match(
                r"(?:" + mapping["document_code_pattern"] + r")\s*[\[〔【(]", heading)
                for _, mapping in rules.records)
            if has_code or rules._prefix_matches(heading):
                body_headings.append(heading)
    for heading in docs.filenames + body_headings:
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
    return result


def _classify_internal(result, rules, row, docs, links, issuers, policy_seals):
    if (result['archive_category_id'] == 'UNKNOWN' and policy_seals
            and any(re.search(r'现我部正式对[^。]{5,120}准入标准发文。[^。]{0,30}即日起试行', body)
                    for body in docs.primary)):
        name = policy_seals['names'][0]
        result.update(archive_category_id='SELF', archive_organization=name, archive_series=None,
                      source_organizations=[name], source_organization_verified=True,
                      classification_status='classified', needs_review=False, matched_rule_id='C02',
                      classification_source='verified_policy_seals',
                      classification_reason='OA正文明确发布试行标准，配套原件印章均核实为本公司',
                      library_header_evidence=policy_seals['proofs'])
    clean_title = re.sub(r'[（(][^（）()\n]{0,100}\d{4}-\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?\s*[）)]\s*$', '', row.title).strip()
    internal_form = bool(re.fullmatch(r'立项申请书|内部事项呈批表(?:\s*[-—–_:：]\s*.+|\s*[（(][^（）()\n]+[）)])?', clean_title))
    primary_form = _self_form_body(rules, row.title, docs.primary)
    service_reporting = _self_service_reporting(rules, clean_title, docs.bodies)
    reporting_form = (_self_reporting_form(rules, clean_title, docs.bodies) or service_reporting or docs.resource_submission
                      or _monthly_disclosure_forms(rules, clean_title, docs.verified_names, docs.bodies))
    department_brief = _department_brief(rules, clean_title, docs.bodies)
    own = internal_form or primary_form or reporting_form or department_brief or any(pattern.search(rules.normalize(row.title)) for pattern in rules.workflow)
    _apply_document_codes(result, rules, row, docs, issuers, own)
    transmitted = bool(re.search(r"文件传阅|转发|传阅|关于(?:印发|发布|实施)", row.title))
    context_owners = _corporate_evidence(rules, row.title, docs.primary) if docs.primary else []
    foreign_context = (_unknown_body_owner(rules, docs.primary)
                       or any(category != 'SELF' for category, _ in context_owners)
                       or bool(_external_evidence(rules, '', [], docs.primary))
                       or any(not rules.issuer_matches([name]) or any(category != 'SELF' for category, _ in rules.issuer_matches([name]))
                              for body in docs.primary for name in rules.body_issuers(body)))
    primary_request = not foreign_context and _own_request_body(row.title, docs.primary)
    internal_minutes = not foreign_context and _internal_minutes(rules, row.title, docs.primary, docs.bodies)
    audit_ledger_request = docs.audit_ledger and any(
        re.search(r'根据审计要求[^。]{0,100}补充.{0,20}租赁台账[^。]{0,100}经分管领导审批后[^。]{0,45}报给我', body)
        for body in docs.primary)
    internal_records = (not foreign_context and result['archive_category_id'] == 'UNKNOWN' and not issuers
                        and (audit_ledger_request or docs.rent_notices or docs.service_workbooks or links.performance_assessments
                             or docs.ip_worksheet or links.team_meeting or links.policy_meeting or links.trademark_training
                             or _internal_records_workflow(rules, row.title, docs.primary, docs.bodies)))
    self_codes = [record['document_code_pattern'] for category, record in rules.records if category == 'SELF' and record.get('document_code_pattern')]
    body_internal = primary_form or (not foreign_context and (primary_request or (result['archive_category_id'] == 'UNKNOWN' and not issuers
        and (_internal_body_context(row.title, docs.primary, self_codes) or _project_application_body(clean_title, docs.primary)
             or _internal_contract_consultation(rules, row.title, docs.primary, docs.bodies) or internal_minutes
             or internal_records))))
    if body_internal:
        own = True
    if own and (internal_form or not transmitted or (docs.asset_report_notice and internal_records)) and result["archive_category_id"] != "PUBLICATION" and result.get('classification_source')not in {'primary_group_document_code','primary_external_document_code'}:
        organization = rules.spec["mappings"]["self_organization"]
        result.update(archive_category_id="SELF", archive_organization=organization["name"],
            archive_series=None, matched_rule_id="C02", matched_mapping_id=organization['id'],
            classification_source="self_reporting_form" if reporting_form else "department_brief_header" if department_brief else "internal_form_owner" if primary_form else "internal_body_context" if body_internal else "self_workflow",
            source_organizations=[organization['name']],source_organization_verified=bool(primary_form or reporting_form),source_evidence_level='body_form' if primary_form or reporting_form else 'document_header' if department_brief else 'body_context' if body_internal else 'workflow',
            classification_reason="表格服务主体或主办单位与事项标题明确为本公司" if service_reporting else "填报单位与事项标题明确为本公司" if reporting_form else "部门简报标题与附件抬头一致，命中本公司流程规则" if department_brief else "正文有本公司抬头及明确审批表单" if primary_form else "正文明确为本公司办理申请、报送或内部员工安排" if body_internal else "本公司办理的业务或经营管理事项", classification_status="classified", needs_review=False)
    elif result["archive_category_id"] == "UNKNOWN" and not issuers:
        return _classify_attachment_headings(result, rules, row, docs)
    return result


def _apply_learning_and_group_evidence(result, rules, row, docs, links, issuers):
    learning=rules.spec.get('learning_materials',{})
    party_study = re.search(r'(?:党工委|党委|(?:市委|区委)?常委会).{0,40}学习(?:材料|资料)', row.title)
    study_compilation = confirmed_study_compilation(row.title, docs.bodies, learning.get('body_pattern', r'(?!)'))
    if result['archive_category_id']=='UNKNOWN' and learning.get('title_pattern') and (re.search(learning['title_pattern'],row.title) or party_study or study_compilation):
        # Meeting arrangements and blank sign-in sheets are not study texts.
        confirmed=[text for text in docs.bodies if len(text)>300 and re.search(learning.get('body_pattern',r'(?!)'),text)]
        if confirmed and '冲突' not in result.get('classification_reason',''):
            result.update(archive_category_id='PUBLICATION',archive_organization=None,
                archive_series=learning['series'],source_organizations=[],classification_status='classified',needs_review=False,
                classification_source='learning_title_and_body',classification_reason='明确学习材料标题且附件包含理论学习正文',matched_rule_id='C01')
            if study_compilation:
                result['library_study_compilation_confirmed'] = True
    if links.completed_roster and result['archive_category_id'] == 'UNKNOWN' and not issuers and '冲突' not in result.get('classification_reason', ''):
        mapping = rules.spec['mappings']['self_organization']
        result.update(archive_category_id='SELF', archive_organization=mapping['name'], archive_series=None,
            source_organizations=[mapping['name']], source_organization_verified=True, classification_status='classified',
            needs_review=False, classification_source='own_completed_roster', matched_rule_id='C02',
            matched_mapping_id=mapping['id'], classification_reason='正文要求本公司部门填报，核验原表与提交版仅本公司一行按要求填写')
    if (links.group_report or links.coinvestment) and result['archive_category_id'] == 'UNKNOWN' and not issuers and '冲突' not in result.get('classification_reason', ''):
        mapping = (links.group_report or links.coinvestment)[0]
        result.update(archive_category_id='GROUP', archive_organization=mapping['name'], archive_series=None,
            source_organizations=[mapping['name']], source_organization_verified=True, classification_status='classified',
            needs_review=False, classification_source='linked_group_reporting_notice' if links.group_report else 'linked_group_coinvestment',
            matched_rule_id='C03', matched_mapping_id=mapping['id'],
            classification_reason=('同主题同日请示明确按金服通知报送，双方核验原表哈希一致' if links.group_report
                                   else '项目方案负责人、跟投额度和执行主体与集团当日正式跟投细则相互印证'))


def _resolve_corporate_issuer(result, rules, row, docs):
    corporate=_corporate_evidence(rules,row.title,docs.bodies)
    if (result.get('classification_reason') == '多个附件来源冲突'
            and re.fullmatch(r'关于提供.{2,35}项目电子档案或复印件的通知', row.title)):
        for body in docs.primary:
            notice = body.split('<', 1)[0].strip()
            signature = re.search(r'\n\s*([\u4e00-\u9fff]{2,25})行政部\s*$', notice)
            if (signature and '提交风控中心作为检查底稿' in notice
                    and re.search(r'向' + re.escape(signature[1]) + r'行政部提交相关电子档案或复印件', notice)):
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


def _native_external_hints(rules, title, docs, links):
    """Use the strongest non-OCR source and retain its explanation."""
    reason = '正式机构标题或正文落款识别到外部发文机关'
    native = [text for text in docs.bodies if text not in docs.ocr]
    hints = _external_evidence(rules, title, docs.filenames, native)
    if hints:
        return hints, reason
    if links.edoc_issuers:
        return [(name, True) for name in links.edoc_issuers], 'OA原协同公文交换表标题一致，来文单位明确列明三家区级机构'
    if docs.joint_issuers:
        return [(name, True) for name in docs.joint_issuers], '原件公文交换表标题一致，来文单位明确列明三家区级机构'
    if docs.drafting_agency:
        return [(docs.drafting_agency, True)], '公文交换表拟文单位、分送文件标题与报送截止日期相互印证'
    if docs.inspection_issuer:
        return [(docs.inspection_issuer, True)], '正文明确要求报送我局，截止日期与附件所列牵头单位一致'
    area = rules.regional.terms
    if docs.district_workbook or links.enterprise_roster:
        reason = ('同一专项工作的后续通知明确来文单位，联系人及报送表内容一致' if docs.district_workbook
                  else '同日同题通知明确由区国资局发出，单行名册与来文附表完全一致')
        if area:
            return [(f'{area.city}开发区国资局', True)], reason
    if len(docs.approval_issuers) == 1:
        return [(next(iter(docs.approval_issuers)), True)], reason
    return [], reason


def _resolve_external_issuer(result, rules, row, docs, links, issuers, routing):
    hints, reason = _native_external_hints(rules, row.title, docs, links)
    native_names = {name for name, _ in hints}
    for name, verified in _external_evidence(rules, '', [], [text for text in docs.bodies if text in docs.ocr]):
        matches = rules.issuer_matches([name])
        if name in native_names:
            hints.append((name, verified))
        elif len(matches) == 1 and matches[0][0] == 'EXTERNAL':
            hints.append((matches[0][1]['name'], verified))
    corporate_issuer=any(re.search(r'公司|集团',name)for name in issuers)
    conflict=bool(re.search(r'冲突|多个独立|多个.*系列',result.get('classification_reason','')))
    for candidate in {name for name, _ in hints}:
        mapped = rules.issuer_matches([candidate])
        if mapped and (len(mapped) != 1 or mapped[0][0] != 'EXTERNAL'):
            if not conflict:
                result.update(classification_reason='外部来源线索与本地机构分类配置冲突', needs_review=True)
            conflict = True
            break
    if hints and not corporate_issuer and not conflict:
        names=list(dict.fromkeys(name for name,_ in hints))
        result.update(archive_category_id='EXTERNAL',archive_organization=names[0] if len(names)==1 else None,
            archive_series=None,source_organizations=names,classification_status='classified',needs_review=False,
            source_organization_verified=set(names) == {name for name, verified in hints if verified},classification_source='external_heading_or_signature',
            classification_reason=reason, matched_rule_id='C04')
    elif ((routing.get('transmission_fallback') and '【文件传阅】' in row.title)
          or (routing.get('original_sender_fallback') and re.search(r'[（(]由[^()（）\r\n]{1,60}原发[）)]\s*$',row.title))) and not corporate_issuer and not conflict:
        result.update(archive_category_id='EXTERNAL',archive_organization=None,archive_series=None,
            source_organizations=[],classification_status='source_pending',needs_review=True,
            source_organization_verified=False,classification_source='transmission_title' if '【文件传阅】'in row.title else'original_sender_title',matched_rule_id='C04',
            classification_reason='文件传阅或原发标记事项优先归外部来文；具体发文机构仍待正文核实')


def _apply_verified_routing(result, rules, row, docs, issuers, header, group_assignment, routing):
    if routing.get('enabled') and not docs.combined_dispatch and result['archive_category_id'] in {'UNKNOWN','EXTERNAL'}:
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

    if (group_assignment and not issuers and not docs.combined_dispatch
            and (result['archive_category_id'] == 'UNKNOWN'
                 or result.get('classification_source') in {'transmission_title', 'original_sender_title'})
            and not re.search(r'冲突|多个独立|多个.*系列', result.get('classification_reason', ''))):
        result.update(archive_category_id='GROUP', archive_organization=group_assignment['name'], archive_series=None,
            source_organizations=[group_assignment['name']] if group_assignment['name'] else [], source_organization_verified=False,
            classification_status='classified', needs_review=False, classification_source='configured_group_assignment',
            source_evidence_level='configured_assignment', matched_rule_id='C03', matched_mapping_id=group_assignment['id'],
            classification_reason='OA转办人、事项标题与原发人或核验正文同时命中用户确认的集团交办规则')
    if docs.combined_dispatch and result['archive_category_id'] == 'EXTERNAL':
        _merge_dispatch_issuers(result, rules, row, docs)


def _merge_dispatch_issuers(result, rules, row, docs):
    area = rules.regional.terms
    # A configured issuer found first must not mask a second formal issuer
    # absent from the mapping table. Use the same heading/signature evidence
    # rules already used for ordinary external incoming documents.
    # Limit additions to the document opening. Closing imprint offices and
    # institutions mentioned in a short report are not additional issuers.
    openings = ['\n'.join(_document_header_lines(text)[:3]) for text in docs.bodies]
    hints = _external_evidence(rules, '', docs.filenames, openings)
    def named_in_dispatch(name):
        if name in row.title:
            return True
        local = re.sub(fr'^(?:中共|中国共产党)?(?:{area.city}开发区|{area.city}市{area.district}区|{area.district}区)', '', name) if area else name
        if local != name and len(local) > 2 and ('区' + local) in row.title:
            return True
        return any(re.search(record['issuer_name_pattern'], row.title)
                   for _, record in rules.issuer_matches([name]))
    previous_names = result.get('source_organizations', [])
    dispatch_hints = [(name, verified) for name, verified in hints if named_in_dispatch(name)]
    candidates = [*previous_names, *(name for name, _ in dispatch_hints)]
    mappings = {name: rules.issuer_matches([name]) for name in dict.fromkeys(candidates)}
    conflict = any(matches and (len(matches) != 1 or matches[0][0] != 'EXTERNAL') for matches in mappings.values())
    canonical = {name: matches[0][1]['name'] if len(matches) == 1 else name for name, matches in mappings.items()}
    joint_names = list(dict.fromkeys(canonical.values()))
    if conflict:
        result.update(archive_category_id='UNKNOWN', archive_organization=None, archive_series=None,
                      archive_bucket=None, source_organizations=joint_names, source_organization_verified=False,
                      classification_status='needs_review', needs_review=True,
                      classification_reason='合办文件发文机构的配置或归档类别冲突')
    elif len(joint_names) > 1:
        verified_names = {canonical[name] for name, verified in dispatch_hints if verified}
        if result.get('source_organization_verified'):
            verified_names.update(canonical[name] for name in previous_names)
        result.update(archive_organization=None, archive_bucket='联合来文',
            source_organizations=joint_names, classification_source='combined_dispatch_issuers',
            source_organization_verified=set(joint_names) == verified_names,
            classification_reason='合办事项各文件具有明确发文抬头或落款',
            classification_status='classified', needs_review=False)


def _apply_reviewed_issuer(result, rules, reviewed):
    if (len(reviewed) == 1 and result["archive_category_id"] == "UNKNOWN"
            and "冲突" not in result.get("classification_reason", "")):
        issuer = next(iter(reviewed))
        mapped = rules.issuer_matches([issuer])
        if len(mapped) <= 1:
            category, organization = (mapped[0][0], mapped[0][1]["name"]) if mapped else ("EXTERNAL", issuer)
            result.update(archive_category_id=category, archive_organization=organization, archive_series=None,
                          source_organizations=[organization], source_organization_verified=True,
                          review_rule_evidence=sorted(reviewed[issuer]),
                          classification_source="reviewed_issuer_rule", classification_reason="文号或带日期的落款命中人工确认的发文单位规则",
                          classification_status="classified", needs_review=False)


def _annotate_issuer_evidence(result, rules, issuer_evidence, issuer_sources):
    if result.get("classification_source") == "body_issuer_label" and "body_issuer_evidence" not in result:
        matched_names = [
            name for name in issuer_evidence
            if any(record["name"] == result.get("archive_organization") for _, record in rules.issuer_matches([name]))
        ]
        result["body_issuer_evidence"] = sorted({kind for name in matched_names for kind in issuer_evidence[name]})
        result["body_issuer_sources"] = sorted({role for name in matched_names for role in issuer_sources[name]})
        if result["body_issuer_evidence"] == ["dated_signature"]:
            result["classification_reason"] = "正文中带日期的落款匹配发文机构"


def classify_library_item(session, settings, row, action="download", *, plan=None, names=None,
                          _use_title_primary=True, persist=True, review_rules=None,
                          regional_config=None, assignment_policy=None):
    """Screen first, fingerprint the evidence, then resolve sources in policy order."""
    plan = plan or session.scalar(select(ArchiveClassificationPlan).where(ArchiveClassificationPlan.active.is_(True)))
    if plan is None:
        raise ValueError("active five-source classification plan is required")
    local_config = private_routing_config(settings) if regional_config is None else regional_config
    rules = ArchiveRules(json.loads(plan.spec_json), regional_config=local_config)
    if row.processing_status == 'skipped' or row.matched_exclusion_keyword:
        action = 'skip'
    if action != 'download':
        # Screening ends the pipeline before reading filenames or bodies.
        return {**rules.classify(row,action), 'library_revision':CLASSIFIER_REVISION}

    item, sources = _load_sources(session, row, _use_title_primary)
    links, group_assignment, policy = _collect_links(session, settings, rules, row, sources, assignment_policy)
    header, dispatch_footer, policy_seals = _verified_headers(settings, rules, row, sources)
    docs = _collect_documents(session, settings, rules, row, sources, dispatch_footer)
    signatures = sources.signatures
    title_primary = sources.title_primary
    from oa_knowledge.classification.private_config import archive_review_rules
    if review_rules is None:
        review_rules = archive_review_rules(settings)
    document_number = (item.document_number or "").strip() if item else ""
    signatures.append(("review_rules", title_hash(json.dumps(review_rules, sort_keys=True)), document_number))
    metadata = library_metadata_hash(row, action)
    folder_leaf = names[row.oa_item_key] if names is not None else item_directory_name(session,row)
    digest = title_hash(json.dumps([CLASSIFIER_REVISION, _source_library_pkg.CLASSIFIER_IMPLEMENTATION_SHA256, metadata, signatures, plan.source_sha256, title_hash(json.dumps(local_config, sort_keys=True)), folder_leaf, sorted(title_primary)], ensure_ascii=False))
    cached = session.scalar(select(ArchiveClassificationResult).where(
        ArchiveClassificationResult.plan_id == plan.id, ArchiveClassificationResult.oa_item_key == row.oa_item_key,
        ArchiveClassificationResult.input_sha256 == digest))
    if cached:
        return json.loads(cached.result_json)

    issuer_evidence, issuer_sources, reviewed = _body_issuers(rules, docs, review_rules, document_number)
    issuers = list(issuer_evidence)
    result = rules.classify(row, action, issuer_names=issuers)
    result = _classify_internal(result, rules, row, docs, links, issuers, policy_seals)
    _apply_learning_and_group_evidence(result, rules, row, docs, links, issuers)
    routing = rules.spec.get('external_routing', {})
    if routing.get('enabled') and result['archive_category_id'] == 'UNKNOWN':
        _resolve_corporate_issuer(result, rules, row, docs)
        if result['archive_category_id'] == 'UNKNOWN':
            _resolve_external_issuer(result, rules, row, docs, links, issuers, routing)
    _apply_verified_routing(result, rules, row, docs, issuers, header, group_assignment, routing)
    _apply_reviewed_issuer(result, rules, reviewed)
    selected_title_primary = docs.selected_title_primary
    _set_virtual_archive_path(result, rules, routing, folder_leaf)
    if selected_title_primary and result.get('needs_review', True):
        fallback = classify_library_item(session, settings, row, action, plan=plan, names=names, _use_title_primary=False,
                                         persist=persist, review_rules=review_rules, regional_config=local_config,
                                         assignment_policy=policy)
        if not fallback.get('needs_review', True):
            result = {**fallback, 'library_title_match_fallback_file_ids':
                      [str(identity) for identity in sorted(selected_title_primary)]}
            selected_title_primary.clear()
    _resolve_pending_external_category(result, rules, row.title, docs.bodies, sources.payload)
    _annotate_issuer_evidence(result, rules, issuer_evidence, issuer_sources)
    result.update(library_revision=CLASSIFIER_REVISION, library_implementation_sha256=_source_library_pkg.CLASSIFIER_IMPLEMENTATION_SHA256, library_metadata=metadata)
    if selected_title_primary and not docs.combined_dispatch and result.get('library_primary_basis')!='verified_header':
        basis = 'exact_title_filename' if selected_title_primary <= title_primary else 'numbered_letter_cover'
        result.update(library_primary_basis=basis,
                      library_primary_file_ids=[str(identity) for identity in sorted(selected_title_primary)])
    record = ArchiveClassificationResult(plan_id=plan.id, oa_item_key=row.oa_item_key, input_sha256=digest,
        result_json=json.dumps(result,ensure_ascii=False))
    if persist:
        session.add(record)
        session.flush()
    return result


def _set_virtual_archive_path(result, rules, routing, folder_leaf):
    category = result["archive_category_id"]
    if category != "EXCLUDED":
        parts = [CATEGORIES[category]]
        if category == "GROUP":
            parts.append(safe_segment(result.get("archive_organization") or result.get("archive_bucket") or "其他机构"))
        elif category == "EXTERNAL":
            region,agency=_external_location(result, rules.spec, rules.regional.regions)
            result['archive_region']=region
            parts.append(safe_segment(region))
            if routing.get('enabled'):
                result['archive_agency']=agency
                parts.append(safe_segment(agency))
        elif category == "PUBLICATION":
            parts.append(safe_segment(result.get("archive_series") or "学习参考"))
        parts.extend([safe_segment(result["archive_year"]), folder_leaf])
        result["virtual_archive_path"] = "/".join(parts)


def _resolve_pending_external_category(result, rules, title, evidence, payload):
    if result.get('classification_status') == 'source_pending' and result['archive_category_id'] == 'EXTERNAL':
        request = payload.get('body')
        if (payload.get('source') not in {'oa_body_preview', 'verified_local_body'} or payload.get('body_truncated')
                or not isinstance(request, str)):
            request = None
        if _government_circulation_category(rules, title, evidence):
            result.update(classification_status='classified', needs_review=False,
                          classification_source='government_circulation_category',
                          classification_reason='标题与附件相互印证，确定为政府工作安排、议定事项或批示')
        elif _external_reporting_category(rules, title, evidence, request):
            result.update(classification_status='classified', needs_review=False,
                          classification_source='external_reporting_category',
                          classification_reason='转办标题与政府通知、监管报送表或审计材料要求相互印证')
