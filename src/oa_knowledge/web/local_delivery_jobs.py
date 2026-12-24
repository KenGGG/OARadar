from __future__ import annotations

import json
import hashlib
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from oa_knowledge.db.engine import begin_immediate
from oa_knowledge.db.models import ArchivedFile, OAItem, OAManifestItem, ParseArtifact, ParseJob, PipelineTask
from oa_knowledge.resources import PipelineResourceBusyError
from oa_knowledge.source_roles import MARKDOWN_SOURCE_ROLES


def _latest_jobs(session, item_id, payload, *, repair_scope=False):
    statement = select(ParseJob).join(ArchivedFile, ArchivedFile.id == ParseJob.file_id).where(
        ArchivedFile.oa_item_id == item_id, ArchivedFile.file_role.in_(MARKDOWN_SOURCE_ROLES),
    )
    requested = payload.get("repair_file_ids")
    if repair_scope and isinstance(requested, list) and all(type(value) is int for value in requested):
        statement = statement.where(ParseJob.file_id.in_(requested))
    required = payload.get("requested_engines", {})
    latest = {}
    for job in session.scalars(statement.order_by(ParseJob.id.desc())):
        if required.get(str(job.file_id), job.engine) == job.engine:
            latest.setdefault(job.file_id, job)
    return latest


def _publishable_files(session, item_id, payload):
    jobs = _latest_jobs(session, item_id, payload)
    blocked = [key for key, job in jobs.items() if job.status != "completed"]
    return session.scalars(select(ArchivedFile).where(
        ArchivedFile.oa_item_id == item_id,
        ArchivedFile.file_role.in_(MARKDOWN_SOURCE_ROLES),
        ArchivedFile.download_status == "verified",
        ArchivedFile.local_relpath.is_not(None),
        ArchivedFile.id.not_in(blocked),
        ArchivedFile.content_object_id.in_(
            select(ParseArtifact.content_object_id).where(ParseArtifact.lifecycle_status == "valid")
        ),
    ).order_by(ArchivedFile.id)).all()


class LocalDeliveryHandlers:
    """Local attachment inventory, parsing, classification, and publication."""

    def _pipeline_attachment_inventory(self, task: PipelineTask) -> None:
        from oa_knowledge.pipeline import ParsePipeline
        with Session(self.engine) as session:
            manifest = session.scalar(select(OAManifestItem).where(
                OAManifestItem.oa_item_key == task.logical_item_key,
            ))
            if manifest is not None and (
                manifest.processing_status == "skipped"
                or (manifest.matched_exclusion_keyword or "").strip()
            ):
                self.production_queue.complete(task.id, self.owner)
                return
            item = session.scalar(select(OAItem).where(OAItem.oa_item_key == task.logical_item_key))
            if item is None:
                raise FileNotFoundError("archived item is missing")
            files = session.scalars(select(ArchivedFile).where(
                ArchivedFile.oa_item_id == item.id,
                ArchivedFile.download_status == "verified",
                ArchivedFile.local_relpath.is_not(None),
            ).order_by(ArchivedFile.id)).all()
            files = self._historical_source_files(files)
            pipeline = ParsePipeline(self.settings, self.engine)
            required = json.loads(task.payload_json or "{}").get("requested_engines", {})
            enqueued = 0
            for file in files:
                engine = required.get(str(file.id))
                job_id = (pipeline.enqueue(file.id, engine=engine, session=session) if engine
                          else pipeline.enqueue(file.id, session=session))
                if engine and job_id is None:
                    raise ValueError("requested parse engine could not enqueue verified source")
                enqueued += int(job_id is not None)
        if not files:
            self.production_queue.advance(task.id, self.owner, "classify")
            return
        self.production_queue.advance(task.id, self.owner, "parse", progress_current=0, progress_total=enqueued)

    @staticmethod
    def _historical_source_files(files):
        return [
            file for file in files
            if file.file_role in MARKDOWN_SOURCE_ROLES
        ]

    def _record_parse_failure(self, task, queued: ParseJob) -> None:
        # The parser has already committed permanent failures and review
        # entries. Do not overwrite those, or another worker's completed job.
        with Session(self.engine) as session:
            begin_immediate(session)
            self.production_queue._owned(session, task.id, self.owner)
            job = session.get(ParseJob, queued.id)
            if job and job.status == "queued" and job.attempts <= queued.attempts + 1:
                job.status = "failed"
                job.error_code = "parse_retryable"
                job.attempts = max(job.attempts, queued.attempts + 1)
                session.commit()

    def _pipeline_parse(self, task: PipelineTask) -> None:
        from oa_knowledge.pipeline import ParsePipeline
        with Session(self.engine) as session:
            item = session.scalar(select(OAItem).where(OAItem.oa_item_key == task.logical_item_key))
            if item is None:
                raise FileNotFoundError("archived item is missing")
            payload = json.loads(task.payload_json or '{}')
            jobs = _latest_jobs(session, item.id, payload, repair_scope=True).values()
            queued = next((job for job in jobs if job.status == "queued"), None)
            processed = sum(job.status not in {"queued", "running"} for job in jobs)
        if queued is not None:
            try:
                ParsePipeline(self.settings, self.engine).run(queued.id)
            except (SQLAlchemyError, PipelineResourceBusyError, MemoryError, ImportError):
                raise
            except Exception as exc:
                if isinstance(exc, RuntimeError) and str(exc) == "parse_job_busy":
                    raise PipelineResourceBusyError("parse_job_busy") from exc
                if not self._handle_nonfatal_parse_error(queued.id, exc):
                    self._record_parse_failure(task, queued)
            self.production_queue.advance(task.id, self.owner, "parse", progress_current=processed + 1, progress_total=len(jobs))
            return
        if processed != len(jobs):
            self.production_queue.fail(task.id, self.owner, "PIPELINE_RESOURCE_BUSY", "parser still active")
            return
        self.production_queue.advance(task.id, self.owner, "source_publish", progress_current=processed, progress_total=len(jobs))

    def _incomplete_delivery(self, task, jobs, *, rejected=False):
        failed = [job for job in jobs.values() if job.status == "failed"]
        requested = json.loads(task.payload_json or "{}").get("repair_file_ids")
        retryable = tuple(job.id for job in failed if job.error_code == "parse_retryable"
                          and (not isinstance(requested, list) or job.file_id in requested))
        depth_limit = any(job.error_code == "depth_limit_reached" for job in failed)
        if retryable and (not depth_limit or any(job.id in retryable and job.attempts < task.max_attempts for job in failed)):
            self.production_queue.fail(task.id, self.owner, "PARSE_FAILED", f"{len(failed)} parse jobs failed",
                                       recoverable=True, retry_parse_ids=retryable)
            return
        if depth_limit:
            code = "DEPTH_LIMIT_REACHED"
        elif rejected:
            code = "PARSE_QUALITY_REJECTED"
        elif failed:
            code = "PARSE_FAILED"
        else:
            code = "DELIVERY_INCOMPLETE"
        self.production_queue.fail(task.id, self.owner, code, "Attachment delivery requires review", recoverable=False)

    def _pipeline_source_publish(self, task: PipelineTask) -> None:
        from oa_knowledge.parsers.eligibility import evaluate_eligibility
        from oa_knowledge.source_markdown.service import _active_artifact
        from oa_knowledge.storage_paths import resolve_data_path

        with Session(self.engine) as session:
            item = session.scalar(select(OAItem).where(OAItem.oa_item_key == task.logical_item_key))
            if item is None:
                self.production_queue.fail(
                    task.id, self.owner, "ARCHIVED_ITEM_MISSING", "archived item is missing", recoverable=False,
                )
                return
            files = self._historical_source_files(session.scalars(select(ArchivedFile).where(
                ArchivedFile.oa_item_id == item.id,
                ArchivedFile.download_status == "verified",
                ArchivedFile.local_relpath.is_not(None),
            ).order_by(ArchivedFile.id)).all())
            publishable = False
            retry_required = False
            payload = json.loads(task.payload_json or "{}")
            required = payload.get("requested_engines", {})
            jobs = _latest_jobs(session, item.id, payload)
            rejected = set(session.scalars(select(ParseJob.file_id)
                .join(ParseArtifact, ParseArtifact.parse_job_id == ParseJob.id)
                .where(ParseJob.id.in_([job.id for job in jobs.values()]),
                       ParseArtifact.lifecycle_status == "rejected")))
            valid = set(session.scalars(select(ParseArtifact.content_object_id).where(
                ParseArtifact.content_object_id.in_([source.content_object_id for source in files]),
                ParseArtifact.lifecycle_status == "valid",
            )))
            if set(required) - {str(source.id) for source in files}:
                raise ValueError("requested parse source unavailable")
            for source in files:
                job = jobs.get(source.id)
                if job and job.status in {"failed", "skipped", "unsupported"}:
                    # Keep the file in the final delivery denominator. Its
                    # siblings can be published before the next retry round.
                    continue
                if str(source.id) in required:
                    artifact = _active_artifact(session, source)
                    if artifact is None or artifact.engine != required[str(source.id)]:
                        raise ValueError("requested parse engine did not produce an active artifact")
                try:
                    source_path = resolve_data_path(
                        self.settings.data_root,
                        source.local_relpath,
                        allowed_prefixes=("originals",),
                    )
                except ValueError:
                    self.production_queue.fail(
                        task.id, self.owner, "UNSAFE_SOURCE_PATH", "source path is unsafe", recoverable=False,
                    )
                    return
                if source.content_object_id in valid:
                    publishable = True
                    continue
                if source.id in rejected:
                    continue
                eligibility = evaluate_eligibility(source_path)
                if not eligibility.eligible and eligibility.routing_hint == "review":
                    # Unsupported is a terminal per-file conversion outcome;
                    # it is rendered in the item index, not sent to Review.
                    continue
                retry_required = True
            if not publishable and (rejected or any(job.status == "failed" for job in jobs.values())):
                self._incomplete_delivery(task, jobs, rejected=bool(rejected))
                return
            if retry_required:
                self.production_queue.advance(
                    task.id, self.owner, "attachment_inventory",
                    progress_current=0, progress_total=len(files),
                )
                return
            # Classification chooses the final directory.  Do not publish a
            # transient unclassified copy and move it later.
        self.production_queue.advance(
            task.id, self.owner, "classify", progress_current=0, progress_total=len(files),
        )

    def _pipeline_classify(self, task: PipelineTask) -> None:
        from oa_knowledge.markdown_delivery import require_current_classified_decision
        from oa_knowledge.source_markdown.service import MissingParseProduct, publish_active_artifact

        from oa_knowledge.db.models import ArchiveClassificationPlan, OAManifestItem
        payload = json.loads(task.payload_json or "{}")
        required = payload.get("requested_engines", {})
        with Session(self.engine) as session:
            plan=session.scalar(select(ArchiveClassificationPlan).where(ArchiveClassificationPlan.active.is_(True)))
            if plan is not None:
                from oa_knowledge.source_library import classify_library_item
                manifest=session.scalar(select(OAManifestItem).where(OAManifestItem.oa_item_key==task.logical_item_key))
                item=session.scalar(select(OAItem).where(OAItem.oa_item_key==task.logical_item_key))
                if manifest is not None and item is not None:
                    excluded=manifest.processing_status=='skipped' or bool(manifest.matched_exclusion_keyword)
                    decision=classify_library_item(session,self.settings,manifest,'skip' if excluded else 'download',plan=plan)
                    if not excluded:
                        for source in _publishable_files(session, item.id, payload):
                            try:
                                publish_active_artifact(session,self.settings,source.id,library_decision=decision,
                                                        required_engine=required.get(str(source.id)))
                            except MissingParseProduct:
                                session.rollback()
                                self.production_queue.advance(task.id, self.owner, "attachment_inventory")
                                return
                    session.commit()
                    if excluded:self.production_queue.complete(task.id,self.owner)
                    else:self.production_queue.advance(task.id,self.owner,'index_publish')
                    return

        status = self._classify_archived_item(task.logical_item_key)
        if status == "excluded":
            self.production_queue.complete(task.id, self.owner)
            return
        if status == "needs_review":
            self.production_queue.fail(
                task.id, self.owner, "CLASSIFICATION_NEEDS_REVIEW",
                "classification requires confirmation before Markdown publication",
                recoverable=False,
            )
            return
        with Session(self.engine) as session:
            try:
                require_current_classified_decision(session, task.logical_item_key)
            except ValueError:
                self.production_queue.fail(
                    task.id, self.owner, "CLASSIFICATION_BLOCKED",
                    "current classification does not permit Markdown delivery", recoverable=False,
                )
                return
            item = session.scalar(select(OAItem).where(OAItem.oa_item_key == task.logical_item_key))
            files = [] if item is None else _publishable_files(session, item.id, payload)
            try:
                for source in files:
                    publish_active_artifact(session, self.settings, source.id,
                                            required_engine=required.get(str(source.id)))
                session.commit()
            except (FileNotFoundError, ValueError):
                session.rollback()
                self.production_queue.advance(task.id, self.owner, "attachment_inventory")
                return
        self.production_queue.advance(task.id, self.owner, "index_publish")

    def _classify_archived_item(self, oa_item_key: str) -> str:
        """Use the durable classifier for a newly archived Done item once."""
        from oa_knowledge.classification.private_config import (
            load_private_classification_config,
            PrivateConfigError,
        )
        from oa_knowledge.classification.service import (
            ClassificationService,
            CreateClassificationRun,
        )
        from oa_knowledge.db.models import ClassificationDecision
        from oa_knowledge.classification.per_item_classifier import CLASSIFIER_VERSION
        from oa_knowledge.classification.evidence_dossier import DatabaseEvidenceDossierLoader, dossier_material_signature

        with Session(self.engine) as session:
            manifest = session.scalar(select(OAManifestItem).where(
                OAManifestItem.oa_item_key == oa_item_key,
            ))
            if manifest is None:
                raise FileNotFoundError("archived item is missing its manifest")
            if manifest.processing_status == "skipped" or (manifest.matched_exclusion_keyword or "").strip():
                return "excluded"
            current = session.scalar(select(ClassificationDecision).where(
                ClassificationDecision.oa_item_key == oa_item_key,
                ClassificationDecision.is_current.is_(True),
            ))
        if self.settings.classification_private_dir is None:
            raise PrivateConfigError("classification private configuration is unavailable")
        loaded = load_private_classification_config(self.settings.classification_private_dir)
        if current is not None and current.manual_locked:
            return current.classification_status
        factory = sessionmaker(self.engine, expire_on_commit=False)
        service = ClassificationService(factory, loaded.config)
        material_signature = (
            dossier_material_signature(DatabaseEvidenceDossierLoader(factory, self.settings, loaded.config)(oa_item_key, load_text=False))
            if current is not None else "initial"
        )
        reason = json.loads(current.classification_reason_json or "{}") if current is not None else {}
        if current is not None and current.classification_status == "classified" and (
            current.private_config_sha256 == loaded.config_sha256 and current.rule_version == CLASSIFIER_VERSION
            and reason.get("material_signature") == material_signature
        ):
            return current.classification_status
        if current is None or current.private_config_sha256 != loaded.config_sha256 or current.rule_version != CLASSIFIER_VERSION or reason.get("material_signature") != material_signature:
            run_key = hashlib.sha256(
                f"{oa_item_key}:{loaded.config_sha256}:{CLASSIFIER_VERSION}:{material_signature}".encode("utf-8")
            ).hexdigest()[:48]
            request = CreateClassificationRun(
                run_id=f"pipeline-{run_key}",
                run_kind="incremental",
                manifest_sha256=hashlib.sha256(oa_item_key.encode("utf-8")).hexdigest(),
                exclusion_policy_sha256=hashlib.sha256(b"pipeline-exclusion-v1").hexdigest(),
                rule_version=CLASSIFIER_VERSION,
                schema_version="classification-v1",
                prompt_version="internal-business-v1",
                model_name=self.settings.llm.model,
                private_config_sha256=loaded.config_sha256,
                target_keys=(oa_item_key,),
            )
            ref = service.create_run(request)
            service.process_next(ref.run_id, limit=1)
        decision = service.refine_current_dossier(oa_item_key, self.settings)
        return decision.classification_status

    def _pipeline_index_publish(self, task: PipelineTask) -> None:
        from oa_knowledge.markdown_delivery import publish_item_index
        from oa_knowledge.web.delivery_facts import delivery_facts_map
        from oa_knowledge.web.markdown_paths import resolve_markdown_export_path

        def present(path):
            try:
                return resolve_markdown_export_path(self.settings, path).is_file()
            except (OSError, ValueError, TypeError):
                return False

        with Session(self.engine) as session:
            publish_item_index(session, self.settings, task.logical_item_key)
            session.commit()
            item = session.scalar(select(OAItem).where(OAItem.oa_item_key == task.logical_item_key))
            facts = delivery_facts_map(session, [item], file_exists=present)[item.id]
            jobs = _latest_jobs(session, item.id, json.loads(task.payload_json or "{}"))
            if (facts["status"] != "complete" or facts["expected"] != facts["successful"]
                    or any(job.status == "failed" for job in jobs.values())):
                self._incomplete_delivery(task, jobs)
                return
        self.production_queue.complete(task.id, self.owner)

    def _pipeline_curation(self, task: PipelineTask) -> None:
        from oa_knowledge.curation.service import run_curation

        result = run_curation(
            self.settings, self.engine, limit=1, oa_item_key=task.logical_item_key,
        )
        if result.failed:
            self.production_queue.fail(
                task.id, self.owner, "CURATION_FAILED", "local curation failed", recoverable=True,
            )
            return
        self.production_queue.complete(task.id, self.owner)

    @staticmethod
    def _nonfatal_parse_error(exc: Exception) -> bool:
        return type(exc).__name__ in {"UnsupportedFormatException", "FileConversionException"}

    def _handle_nonfatal_parse_error(self, job_id: int, exc: Exception) -> bool:
        needs_review = isinstance(exc, RuntimeError) and str(exc) == 'word_scan_layout_requires_review'
        unsupported = isinstance(exc, RuntimeError) and str(exc).startswith((
            'archive_entry_unsupported:', 'ofd_page_requires_ocr',
            'ofd_composite_objects_need_review', 'ofd_annotation_images_need_review',
            'ofd_annotation_requires_ocr', 'ofd_annotation_page_missing',
            'ofd_member_size_limit',
        ))
        if not self._nonfatal_parse_error(exc) and not unsupported and not needs_review:
            return False
        with Session(self.engine) as session:
            job = session.get(ParseJob, job_id)
            if job is not None and job.status == "queued":
                job.status = "skipped"
                job.error_code = str(exc).split(':', 1)[0] if unsupported or needs_review else "unsupported_format"
                if needs_review:
                    from oa_knowledge.db.models import ReviewEntry
                    if session.scalar(select(ReviewEntry.id).where(
                        ReviewEntry.file_id == job.file_id, ReviewEntry.kind == job.error_code,
                        ReviewEntry.status == 'pending',
                    )) is None:
                        source = session.get(ArchivedFile, job.file_id)
                        session.add(ReviewEntry(kind=job.error_code, file_id=job.file_id,
                            item_id=source.oa_item_id if source else None,
                            details_json=json.dumps({'source': 'libreoffice_parser', 'conversion_incomplete': True})))
                session.commit()
        return True
