"""Bounded, incremental historical classification upgrades; never fetch OA."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.archive.writer import atomic_write_bytes
from oa_knowledge.archive_classification import CLASSIFIER_REVISION, library_result_priority
from oa_knowledge.db.models import (
    ArchiveClassificationPlan, ArchiveClassificationResult, ArchivedFile,
    ClassificationDecision, ContentObject, OAManifestItem, ParseArtifact, PipelineTask,
    TitleScreeningOverride, TitleReviewEvidence,
)
from oa_knowledge.source_library import classify_library_item
from oa_knowledge.source_header_evidence import header_cache_signature


def improves(previous: dict, candidate: dict) -> bool:
    """Do not silently replace a resolved source with a conflicting source."""
    if candidate.get('archive_category_id') in {None, 'EXCLUDED', 'UNKNOWN'}:
        return False
    if not previous:
        return not candidate.get('needs_review', True)
    if previous.get('needs_review', True) and not candidate.get('needs_review', True):
        return True
    if candidate.get('needs_review', True):
        return False
    if (previous.get('archive_category_id') == candidate.get('archive_category_id') == 'EXTERNAL'
            and (previous.get('classification_source') in {'external_heading_or_signature','body_issuer_label'}
                 or (previous.get('classification_source') == 'body_joint_issuers'
                     and set(previous.get('source_organizations', [])) == set(candidate.get('source_organizations', []))))
            and candidate.get('classification_source') == 'verified_primary_header'
            and candidate.get('library_primary_basis') == 'verified_header'
            and candidate.get('library_primary_file_ids') and candidate.get('library_header_evidence')
            and candidate.get('source_organizations')):
        return True
    names = candidate.get('source_organizations', [])
    if (previous.get('archive_category_id') == candidate.get('archive_category_id') == 'EXTERNAL'
            and len(names) == 1 and previous.get('source_organizations') == names
            and previous.get('archive_organization') == candidate.get('archive_organization')
            and previous.get('archive_region') == candidate.get('archive_region')):
        explicit_level = re.fullmatch(r'(?:中共)?(澄川市|澄南省)(委.+)', names[0])
        if explicit_level:
            level = '市' if explicit_level[1] == '澄川市' else '省'
            if (previous.get('archive_agency') == '区' + explicit_level[2]
                    and candidate.get('archive_agency') == level + explicit_level[2]):
                # Correct the historical directory-label bug without changing
                # the institution or inferring an omitted administrative level.
                return True
    if (previous.get('archive_category_id') == 'EXTERNAL'
            and previous.get('classification_source') == 'external_heading_or_signature'
            and candidate.get('archive_category_id') == 'PUBLICATION'
            and candidate.get('classification_source') == 'learning_title_and_body'
            and candidate.get('matched_rule_id') == 'C01'
            and candidate.get('library_study_compilation_confirmed') is True
            and candidate.get('archive_series')):
        # A verified compilation cover establishes the document genre. Agency
        # names within its study texts are not the source of an incoming notice.
        return True
    exact_main = (candidate.get('library_primary_basis') == 'exact_title_filename'
                  and bool(candidate.get('library_primary_file_ids')))
    if exact_main:
        if (previous.get('archive_category_id') == 'EXTERNAL'
                and candidate.get('archive_category_id') == 'GROUP'
                and candidate.get('archive_organization')
                and candidate.get('classification_source') in {
                    'title_rule', 'corporate_issuer', 'body_issuer_label', 'attachment_heading_or_code'}):
            # A unique title-linked primary product establishes the registered
            # group issuer; reference material's external issuer is secondary.
            return True
        if (previous.get('archive_category_id') == 'GROUP'
                and previous.get('classification_source') == 'primary_group_document_code'
                and candidate.get('archive_category_id') == 'SELF'
                and candidate.get('classification_source') == 'internal_body_context'
                and re.search(r'申请|请示', candidate.get('original_title', ''))):
            return True
    if (candidate.get('archive_category_id') == 'SELF'
            and candidate.get('classification_source') == 'internal_body_context'
            and candidate.get('source_evidence_level') == 'body_context'
            and re.search(r'申请|请示|汇报|说明', candidate.get('original_title', ''))
            and previous.get('archive_category_id') in {'GROUP', 'EXTERNAL'}
            and previous.get('classification_source') in {
                'external_heading_or_signature', 'attachment_heading_or_code', 'attachment_joint_codes'}):
        # The item's own request is primary; a policy supplied as a reference
        # attachment must not turn the company's response into incoming mail.
        return True
    fields = ('archive_category_id', 'archive_organization', 'archive_series')
    if any(previous.get(key) and previous.get(key) != candidate.get(key) for key in fields):
        return False
    return any(not previous.get(key) and candidate.get(key)
               for key in ('archive_organization', 'archive_series', 'archive_agency'))


def refresh_classification(settings, engine, *, limit=25, target_keys=None):
    """Re-evaluate changed inputs once, enqueue only improvements, retain audit counts.

    A checkpoint is saved only after the DB transaction. A crash before saving is
    safe: the next pass reuses the result and in-flight queue identity.
    """
    path = settings.runtime_root / 'classification-refresh.json'
    try:
        state = json.loads(path.read_text(encoding='utf8'))
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    checked = state.get('checked', {})
    if not isinstance(checked, dict):
        checked = {}
    counts = {key: 0 for key in ('evaluated', 'improved', 'unchanged', 'conflict', 'manual', 'failed')}
    changes = []
    with engine.connect() as connection, Session(bind=connection, expire_on_commit=False) as db:
        # Keep the same connection for data_version: unrelated writers may run
        # during evidence gathering, but stale candidates must never be saved.
        version = db.connection().exec_driver_sql('PRAGMA data_version').scalar()
        plan = db.scalar(select(ArchiveClassificationPlan).where(ArchiveClassificationPlan.active.is_(True)))
        if plan is None:
            return counts
        plan_id = plan.id
        manual = set(db.scalars(select(TitleScreeningOverride.oa_item_key)))
        manual.update(db.scalars(select(ClassificationDecision.oa_item_key).where(
            ClassificationDecision.is_current.is_(True), ClassificationDecision.manual_locked.is_(True))))
        # Batch the inexpensive evidence signature; do not read originals here.
        evidence = {}
        content_items = {}
        available_headers={path.parent.name for path in (settings.data_root/'verified-header-evidence').glob('*/header.json')}
        header_signatures={}
        for source in db.scalars(select(ArchivedFile).order_by(ArchivedFile.id)):
            evidence.setdefault(source.oa_item_id, []).append((source.id, source.sha256, source.download_status, source.original_name, source.file_role))
            if source.sha256 in available_headers and source.sha256 not in header_signatures:
                header_signatures[source.sha256]=header_cache_signature(settings,source.sha256)
            header_signature=header_signatures.get(source.sha256)
            if header_signature:
                evidence[source.oa_item_id].append(('verified_header_cache',source.id,header_signature))
            if source.content_object_id is not None:
                content_items.setdefault(source.content_object_id, set()).add(source.oa_item_id)
        for artifact in db.scalars(select(ParseArtifact).order_by(ParseArtifact.id)):
            for item_id in content_items.get(artifact.content_object_id, set()):
                evidence.setdefault(item_id, []).append((artifact.id, artifact.product_sha256, artifact.lifecycle_status))
        for content in db.scalars(select(ContentObject)):
            for item_id in content_items.get(content.id, set()):
                evidence.setdefault(item_id, []).append(('active', content.id, content.active_parse_artifact_id))
        reviews = {}
        for review in db.scalars(select(TitleReviewEvidence).order_by(TitleReviewEvidence.id)):
            reviews[(review.oa_item_key, review.title_sha256)] = hashlib.sha256(review.payload_json.encode()).hexdigest()
        from oa_knowledge.db.models import OAItem
        item_ids = dict(db.execute(select(OAItem.oa_item_key, OAItem.id)).all())
        rows = list(db.scalars(select(OAManifestItem).order_by(OAManifestItem.id)))
        from oa_knowledge.source_library import directory_names, CLASSIFIER_IMPLEMENTATION_SHA256
        names = directory_names(rows)
        for row in rows:
            if target_keys is not None and row.oa_item_key not in target_keys:
                continue
            if row.oa_item_key in manual:
                counts['manual'] += 1
                continue
            if row.processing_status not in {'downloaded', 'no_attachment'} or row.matched_exclusion_keyword:
                continue
            signature = hashlib.sha256(json.dumps([
                CLASSIFIER_REVISION, CLASSIFIER_IMPLEMENTATION_SHA256, plan.source_sha256, plan.spec_json, row.title, str(row.initiated_at), str(row.completed_at),
                evidence.get(item_ids.get(row.oa_item_key), []), names[row.oa_item_key],
                reviews.get((row.oa_item_key, hashlib.sha256(row.title.encode()).hexdigest())),
            ], ensure_ascii=False).encode()).hexdigest()
            if checked.get(row.oa_item_key) == signature:
                continue
            if counts['evaluated'] >= limit:
                break
            active = db.scalar(select(PipelineTask.id).where(
                PipelineTask.logical_item_key == row.oa_item_key,
                PipelineTask.queue_name == 'markdown_delivery',
                PipelineTask.status.in_(['queued', 'local_queued', 'running'])))
            if active is not None:
                continue  # Revisit after its current delivery has finished.
            counts['evaluated'] += 1
            prior_records = list(db.scalars(select(ArchiveClassificationResult).where(
                ArchiveClassificationResult.oa_item_key == row.oa_item_key,
                ArchiveClassificationResult.plan_id == plan.id,
            ).order_by(ArchiveClassificationResult.id.desc())))
            prior = [json.loads(record.result_json) for record in prior_records]
            previous = max(prior, key=library_result_priority) if prior else {}
            try:
                candidate = classify_library_item(db, settings, row, plan=plan, names=names, persist=False)
                db.commit()  # End the read snapshot before acquiring the writer.
                from oa_knowledge.db.engine import begin_immediate
                begin_immediate(db)
                if connection.exec_driver_sql('PRAGMA data_version').scalar() != version:
                    db.rollback()
                    break  # Inputs changed; recompute next poll, without checkpointing.
                if improves(previous, candidate):
                    identity = f'classification-refresh:{row.oa_item_key}:{signature}'
                    existing = db.scalar(select(PipelineTask.id).where(PipelineTask.idempotency_key == identity))
                    if existing is None:
                        db.add(ArchiveClassificationResult(plan_id=plan.id, oa_item_key=row.oa_item_key,
                            input_sha256=signature, result_json=json.dumps(candidate, ensure_ascii=False)))
                        db.add(PipelineTask(queue_name='markdown_delivery', priority=50,
                            logical_item_key=row.oa_item_key, stage='classify', status='local_queued',
                            idempotency_key=identity, payload_json=json.dumps({'local_delivery': True})))
                    counts['improved'] += 1
                    outcome = 'improved'
                else:
                    conflict = not previous.get('needs_review', True) and any(
                        previous.get(key) and candidate.get(key) != previous.get(key)
                        for key in ('archive_category_id', 'archive_organization', 'archive_series'))
                    counts['conflict' if conflict else 'unchanged'] += 1
                    outcome = 'conflict' if conflict else 'unchanged'
                db.commit()  # No writer is held during the next item's file reads.
                changes.append({'oa_item_key': str(row.oa_item_key), 'outcome': outcome,
                                'previous': previous, 'candidate': candidate, 'input_sha256': signature})
                checked[row.oa_item_key] = signature
            except (OSError, ValueError):
                counts['failed'] += 1
        db.commit()
    if changes:
        from uuid import uuid4
        report_name = f'classification-refresh-reports/{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{uuid4().hex}.json'
        atomic_write_bytes(json.dumps({'revision': CLASSIFIER_REVISION, 'plan_id': plan_id,
                                      'counts': counts, 'items': changes}, ensure_ascii=False).encode(),
                           settings.runtime_root, report_name)
    state = {'revision': CLASSIFIER_REVISION, 'plan_id': plan_id, 'checked': checked,
             'updated_at': datetime.now(timezone.utc).isoformat(), 'last_batch': counts,
             'totals': {key: state.get('totals', {}).get(key, 0) + value for key, value in counts.items()}}
    atomic_write_bytes(json.dumps(state, ensure_ascii=False).encode(), settings.runtime_root, path.name)
    return counts
