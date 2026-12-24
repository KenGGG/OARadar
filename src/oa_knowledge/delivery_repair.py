"""Repair only missing local derivatives, preserving originals and review gates."""
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from contextlib import closing
from uuid import uuid4

from sqlalchemy import select, or_
from sqlalchemy.orm import Session

from oa_knowledge.archive.integrity import sha256_file
from oa_knowledge.db.models import ArchivedFile, MarkdownExport, OAItem, OAManifestItem, ParseJob, PipelineTask
from oa_knowledge.parsers.eligibility import evaluate_eligibility
from oa_knowledge.pipeline import ParsePipeline
from oa_knowledge.runtime_paths import resolve_original_path, resolve_cache_path
from oa_knowledge.source_markdown.service import _active_artifact, publish_active_artifact, published_images_present
from oa_knowledge.source_roles import MARKDOWN_SOURCE_ROLES
from oa_knowledge.delivery_facts import delivery_facts_map
from oa_knowledge.delivery_integrity import delivery_integrity
from oa_knowledge.web.markdown_paths import resolve_markdown_export_path


def repair_local_delivery(settings, engine):
    root = settings.runtime_root / "delivery-repairs" / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid4().hex)
    root.mkdir(parents=True, exist_ok=False)
    backup = root / 'before.db'
    with closing(sqlite3.connect(settings.database_path.as_uri() + "?mode=ro", uri=True)) as source, closing(sqlite3.connect(backup)) as target:
        source.backup(target)
        if target.execute("PRAGMA quick_check").fetchall() != [("ok",)] or target.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("Delivery repair backup did not pass verification")
    _, issues = delivery_integrity(settings, engine)
    counts = Counter()
    pipeline = ParsePipeline(settings, engine)
    with Session(engine) as db:
        facts = delivery_facts_map(db)
        ids = {key for key, value in facts.items() if value['status'] in {'partial', 'pending', 'needs_review', 'failed'}}
        if issues:
            ids.update(db.scalars(select(ArchivedFile.oa_item_id).where(ArchivedFile.id.in_(list(issues)))))
        item_keys = dict(db.execute(select(OAItem.id, OAItem.oa_item_key)).all())
        ready_keys = set(db.scalars(select(OAManifestItem.oa_item_key).where(
            OAManifestItem.processing_status.in_(['downloaded', 'no_attachment']),
            or_(OAManifestItem.matched_exclusion_keyword.is_(None), OAManifestItem.matched_exclusion_keyword == ''))))
        sources = list(db.scalars(select(ArchivedFile).where(ArchivedFile.oa_item_id.in_(ids),
            ArchivedFile.download_status == 'verified', ArchivedFile.file_role.in_(MARKDOWN_SOURCE_ROLES))))
        source_ids = [source.id for source in sources]
    queued = {}
    for source_id in source_ids:
        required_engine = None
        with Session(engine) as db:
            source = db.get(ArchivedFile, source_id)
            key = item_keys[source.oa_item_id]
            if key not in ready_keys:
                counts['archive_not_ready'] += 1
                continue
            exported = db.scalar(select(MarkdownExport).where(MarkdownExport.source_file_id == source.id,
                MarkdownExport.status != 'retired').order_by(MarkdownExport.updated_at.desc(), MarkdownExport.id.desc()))
            if issues.get(source.id) in {"unreadable", "source_mismatch", "mismatch"}:
                counts["manual_review"] += 1
                continue
            if exported and exported.status == 'success' and exported.source_sha256 == source.sha256:
                target = resolve_markdown_export_path(settings, exported.markdown_relpath)
                digest = sha256_file(target) if target.is_file() else None
                if digest is not None and digest != exported.markdown_sha256:
                    counts["manual_review"] += 1
                    continue
                if (digest is not None and digest == exported.markdown_sha256
                        and published_images_present(target, target.read_text(encoding="utf8"))):
                    if issues.get(source.id) == "unindexed":
                        from oa_knowledge.web.knowledge_search import upsert_markdown_search_index
                        from oa_knowledge.title_screening import assert_attachment_eligible
                        assert_attachment_eligible(db, db.get(OAItem, source.oa_item_id))
                        if upsert_markdown_search_index(db, settings, exported.id, exported.markdown_relpath):
                            db.commit()
                            counts["reindexed"] += 1
                    continue
            artifact = _active_artifact(db, source)
            if artifact:
                product = resolve_cache_path(settings, artifact.output_relpath)
                if product.is_file() and sha256_file(product) == artifact.product_sha256:
                    try:
                        recovered = publish_active_artifact(db, settings, source.id)
                        db.commit()
                        if recovered.status == 'success':
                            counts['published_cached'] += 1
                            continue
                        counts['cached_parse_incomplete'] += 1
                        from oa_knowledge.parsers.format_router import detect_format
                        from oa_knowledge.parsers.libreoffice_parser import office_executable
                        original = resolve_original_path(settings, source.local_relpath)
                        if detect_format(original).actual_file_type in {'doc', 'docx'} and office_executable():
                            required_engine = 'libreoffice'
                    except (OSError, ValueError):
                        db.rollback()
                        counts['publish_requires_review'] += 1
                        continue
            try:
                original = resolve_original_path(settings, source.local_relpath)
                if not original.is_file() or sha256_file(original) != source.sha256:
                    counts['original_integrity_issue'] += 1
                    continue
                gate = evaluate_eligibility(original)
            except (OSError, ValueError):
                counts['original_integrity_issue'] += 1
                continue
            if not gate.eligible:
                # Explicitly record the unsupported format; never invent a
                # successful export or silently remove it from the denominator.
                previous = db.scalar(select(ParseJob).where(ParseJob.file_id == source.id,
                    ParseJob.engine == 'format_gate').order_by(ParseJob.id.desc()))
                if previous is None:
                    db.add(ParseJob(file_id=source.id, engine='format_gate', engine_version='v1',
                        config_hash='', status='unsupported', error_code=gate.reason_code))
                    db.commit()
                counts['unsupported_original'] += 1
                continue
        job_id = pipeline.enqueue(source_id, engine=required_engine)
        if job_id is not None:
            with Session(engine) as db:
                job = db.get(ParseJob, job_id)
                if job.status == 'failed':
                    counts['failed_requires_specific_repair'] += 1
                    continue
                if job.status == 'queued':
                    queued.setdefault(key, []).append(source_id)
    with Session(engine) as db:
        for key, files in queued.items():
            active = db.scalar(select(PipelineTask.id).where(PipelineTask.logical_item_key == key,
                PipelineTask.queue_name == 'markdown_delivery', PipelineTask.status.in_(['queued', 'local_queued', 'running'])))
            if active:
                counts['already_active'] += 1
                continue
            identity = 'delivery-repair-v1:' + hashlib.sha256(json.dumps([key, sorted(files), 'parser-repair-2']).encode()).hexdigest()
            if db.scalar(select(PipelineTask.id).where(PipelineTask.idempotency_key == identity)):
                continue
            db.add(PipelineTask(queue_name='markdown_delivery', stage='parse', status='local_queued',
                logical_item_key=key, priority=50, idempotency_key=identity,
                payload_json=json.dumps({'local_delivery': True, 'repair_file_ids': files})))
            counts['items_queued'] += 1
            counts['files_queued'] += len(files)
        db.commit()
    report = {'updated_at': datetime.now(timezone.utc).isoformat(), 'counts': dict(counts)}
    (root / 'repair-plan.json').write_text(json.dumps(report, ensure_ascii=False), encoding='utf8')
    return report
