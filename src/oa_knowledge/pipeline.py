"""Parse job pipeline — enqueue, run, and manage document parsing jobs."""

from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from oa_knowledge.archive.integrity import sha256_file
from oa_knowledge.archive.naming import safe_filename
from oa_knowledge.config import Settings
from oa_knowledge.constants import PipelineStatus
from oa_knowledge.db.models import (
    ArchivedFile,
    ContentObject,
    KnowledgeDocument,
    OAItem,
    ParseArtifact,
    ParseJob,
)
from oa_knowledge.parsers.markitdown_parser import parse_with_markitdown
from oa_knowledge.parsers.mineru_parser import parse_with_mineru, mineru_available
from oa_knowledge.parsers.eligibility import evaluate_eligibility
from oa_knowledge.parsers.router import ParseResult, preflight
from oa_knowledge.runtime_paths import ensure_owned_directory, resolve_cache_path, resolve_original_path


class ParsePipeline:
    """Manages the lifecycle of parse jobs: enqueue, run, and batch processing."""

    def __init__(self, settings: Settings, engine=None) -> None:
        self.settings = settings
        self._engine = engine

    @property
    def engine(self):
        if self._engine is None:
            from oa_knowledge.db.engine import create_db_engine
            self._engine = create_db_engine(self.settings.database_path)
        return self._engine

    def _get_output_base(self) -> Path:
        """Return the private rebuildable parse-output directory."""
        return ensure_owned_directory(self.settings.parse_work_root / "parse")

    def _verified_original_path(self, file_rec: ArchivedFile) -> Path | None:
        """Return a protected original only if its recorded integrity still holds."""
        if not file_rec.local_relpath:
            return None
        try:
            path = resolve_original_path(self.settings, file_rec.local_relpath)
        except ValueError:
            return None
        if not path.is_file():
            return None
        if file_rec.size_bytes is not None and path.stat().st_size != file_rec.size_bytes:
            return None
        if file_rec.sha256 and sha256_file(path) != file_rec.sha256:
            return None
        return path

    def enqueue(
        self,
        file_id: int,
        engine: str | None = None,
        session: Session | None = None,
    ) -> int | None:
        """Create a parse job for a file, idempotent by (file_id, sha256, engine).

        Returns the job_id if created, or existing job_id if already queued/completed.
        Returns None if the file doesn't exist or can't be parsed.
        """
        if session is None:
            return self._enqueue_internal(file_id, engine, create_session=True)

        return self._enqueue_internal(file_id, engine, session=session, create_session=False)

    def _enqueue_internal(
        self,
        file_id: int,
        engine: str | None,
        *,
        session: Session | None = None,
        create_session: bool = False,
    ) -> int | None:
        owner_session: Session | None = None
        if create_session:
            owner_session = Session(self.engine)
            session = owner_session

        try:
            file_rec = session.get(ArchivedFile, file_id)
            if file_rec is None or file_rec.download_status != "verified":
                return None
            from oa_knowledge.title_screening import assert_attachment_eligible
            assert_attachment_eligible(session, session.get(OAItem, file_rec.oa_item_id))

            file_path = self._verified_original_path(file_rec)
            if file_path is None:
                return None

            # Default delivery consumes the verified active product, regardless
            # of which installed parser produced it. Explicit engine requests
            # still take the normal engine-specific path below.
            if engine is None and file_rec.content_object_id is not None:
                from oa_knowledge.source_markdown.service import _active_artifact

                content = session.get(ContentObject, file_rec.content_object_id)
                artifact = _active_artifact(session, file_rec)
                if (artifact is not None and artifact.lifecycle_status == "valid"
                    and artifact.content_object_id == content.id
                    and artifact.source_sha256 == content.sha256 == file_rec.sha256
                    and artifact.product_sha256):
                    product = resolve_cache_path(self.settings, artifact.output_relpath)
                    if product.is_file() and sha256_file(product) == artifact.product_sha256:
                        from oa_knowledge.parsers.format_router import detect_format
                        from oa_knowledge.parsers.libreoffice_parser import office_executable,needs_word_pdf_ocr
                        import zipfile
                        kind=detect_format(file_path).actual_file_type
                        incomplete_native=False
                        if artifact.engine=='markitdown' and office_executable():
                            if kind=='docx' and zipfile.is_zipfile(file_path):
                                incomplete_native=needs_word_pdf_ocr(file_path,artifact.engine,'')
                            elif kind in {'doc','ppt','pptx'}:
                                incomplete_native=True
                        old_archive_listing=kind in {'zip','rar','7z'} and artifact.engine!='archive'
                        old_ofd_layout = artifact.engine == 'ofd' and artifact.engine_version != self._engine_version('ofd')
                        if not incomplete_native and not old_archive_listing and not old_ofd_layout:
                            return artifact.parse_job_id

            eligibility = evaluate_eligibility(file_path)
            if not eligibility.eligible and not (engine=='archive' and eligibility.detected_type in {'zip','rar','7z'}):
                return None

            # Compute idempotency key from file_id + sha256 + engine
            file_sha = file_rec.sha256 or sha256_file(file_path)
            target_engine = engine or self.settings.parser.default_engine
            if engine is None and eligibility.routing_hint=='archive':
                target_engine='archive'
            elif engine is None and eligibility.routing_hint=='ofd':
                target_engine='ofd'
            elif engine is None and eligibility.routing_hint=='mineru' and self.settings.mineru.enabled:
                target_engine='mineru'
            elif engine is None and target_engine=='markitdown':
                from oa_knowledge.parsers.libreoffice_parser import office_executable,needs_word_pdf_ocr
                import zipfile
                office_format=eligibility.detected_type in {'doc','xls','ppt','pptx'}
                scan_word=eligibility.detected_type=='docx' and zipfile.is_zipfile(file_path) and needs_word_pdf_ocr(file_path,'markitdown','')
                if (office_format or scan_word) and office_executable():target_engine='libreoffice'

            content = session.execute(
                select(ContentObject).where(ContentObject.sha256 == file_sha)
            ).scalar_one_or_none()
            if content is None:
                content = ContentObject(
                    sha256=file_sha,
                    size_bytes=file_rec.size_bytes if file_rec.size_bytes is not None else file_path.stat().st_size,
                    detected_type=file_path.suffix.lower().lstrip(".") or "unknown",
                )
                session.add(content)
                session.flush()
            file_rec.content_object_id = content.id

            # Check for existing job with same idempotency key
            existing = session.execute(
                select(ParseJob).where(
                    ParseJob.file_id == file_id,
                    ParseJob.engine == target_engine,
                ).order_by(ParseJob.id.desc()).limit(1)
            ).scalar_one_or_none()

            if existing:
                if (target_engine == 'ofd'
                        and ((existing.status == 'skipped' and existing.error_code in {
                            'ofd_page_requires_ocr', 'ofd_annotation_images_need_review', 'ofd_local_ocr_failed'})
                             or (existing.status == 'unsupported' and existing.error_code == 'ofd_member_size_limit'))
                        and existing.engine_version != self._engine_version('ofd')):
                    # A new OFD implementation can now recognize an earlier
                    # scan. Retry once per version, retaining the durable job.
                    existing.engine_version = self._engine_version('ofd')
                    existing.status = 'queued'
                    existing.error_code = None
                    existing.output_relpath = None
                    session.commit()
                    return existing.id
                if existing.status in ("completed",):
                    artifact = session.scalar(
                        select(ParseArtifact)
                        .where(ParseArtifact.parse_job_id == existing.id)
                        .order_by(ParseArtifact.id.desc())
                        .limit(1)
                    )
                    product = resolve_cache_path(self.settings, artifact.output_relpath) if artifact is not None else None
                    product_is_current = bool(
                        artifact is not None
                        # An intact low-quality attempt is terminal for normal
                        # automatic scans. Explicit parser selection authorizes
                        # a targeted repair instead of endlessly reusing it.
                        and (artifact.lifecycle_status == 'valid' or
                             engine is None and artifact.lifecycle_status == 'rejected')
                        and artifact.source_sha256 == file_sha
                        and (target_engine != 'ofd' or artifact.engine_version == self._engine_version('ofd'))
                        and product is not None
                        and product.is_file()
                        and artifact.product_sha256
                        and sha256_file(product) == artifact.product_sha256
                    )
                    if product_is_current:
                        return existing.id
                    # A derivative was cleaned, lost, or changed. Reuse the
                    # durable job identity, but regenerate from the protected
                    # verified original on its next run.
                    existing.status = "queued"
                    existing.error_code = None
                    existing.output_relpath = None
                    if artifact is not None:
                        artifact.lifecycle_status = "superseded"
                        if content.active_parse_artifact_id == artifact.id:
                            content.active_parse_artifact_id = None
                    session.commit()
                    return existing.id
                # Return existing queued/running job
                return existing.id

            # Create parse job
            job = ParseJob(
                file_id=file_id,
                engine=target_engine,
                engine_version=self._engine_version(target_engine),
                config_hash="",  # filled in at completion
                status="queued",
            )
            session.add(job)
            session.flush()

            # Update parent OA item pipeline status
            item = session.execute(
                select(OAItem).join(ArchivedFile).where(ArchivedFile.id == file_id)
            ).scalar_one_or_none()
            if item and item.pipeline_status in (
                PipelineStatus.RAW_SAVED,
                PipelineStatus.FILES_VERIFIED,
            ):
                item.pipeline_status = PipelineStatus.PARSE_QUEUED

            session.commit()
            return job.id
        except Exception:
            if owner_session is None and session is not None:
                session.rollback()
            raise
        finally:
            if owner_session is not None:
                owner_session.close()

    def run(self, job_id: int) -> ParseResult:
        # A durable job can be observed by both a maintenance runner and the
        # daily queue. Serialize across processes before checking its status.
        import time
        from oa_knowledge.platform_lock import lock_exclusive
        directory = self.settings.runtime_root / 'parse-locks'
        directory.mkdir(parents=True, exist_ok=True)
        with Session(self.engine) as session:
            queued = session.get(ParseJob, job_id)
            source = session.get(ArchivedFile, queued.file_id) if queued else None
            content_id = source.content_object_id if source else None
        key = f'content-{int(content_id)}' if content_id else f'job-{int(job_id)}'
        with (directory / f'{key}.lock').open('a+') as lock:
            deadline = time.monotonic() + 1800
            while True:
                try:
                    lock_exclusive(lock.fileno())
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError('parse_job_busy')
                    time.sleep(0.25)
            return self._run_locked(job_id)

    def _run_locked(self, job_id: int) -> ParseResult:
        """Execute a single parse job by ID. Updates parse_jobs and creates parse_artifacts."""
        with Session(self.engine) as session:
            job = session.execute(
                select(ParseJob).where(ParseJob.id == job_id).options(joinedload(ParseJob.file))
            ).scalar_one_or_none()

            if job is None:
                raise ValueError(f"Parse job {job_id} not found")
            if job.status != "queued":
                raise ValueError(f"Parse job {job_id} is not queued (status={job.status})")

            file_rec = job.file
            if file_rec is None or file_rec.local_relpath is None:
                raise ValueError(f"File for job {job_id} not found")
            from oa_knowledge.title_screening import assert_attachment_eligible
            assert_attachment_eligible(session, session.get(OAItem, file_rec.oa_item_id))

            file_path = self._verified_original_path(file_rec)
            if file_path is None:
                job.status = "failed"
                job.error_code = "original_missing_or_changed"
                session.commit()
                raise FileNotFoundError("verified original file is missing or changed")

            # Increment attempts
            job.attempts += 1

            # Preflight
            pref = preflight(file_path)

            # Determine output directory
            output_base = self._get_output_base()
            item_id = file_rec.oa_item_id
            item = session.execute(
                select(OAItem).where(OAItem.id == item_id)
            ).scalar_one_or_none()
            content = session.get(ContentObject, file_rec.content_object_id) if file_rec.content_object_id else None
            if content is None:
                raise RuntimeError(f"File {file_rec.id} has no content object")
            shared = session.scalar(select(ParseArtifact).where(
                ParseArtifact.content_object_id == content.id,
                ParseArtifact.engine == job.engine,
                ParseArtifact.lifecycle_status == 'valid',
                ParseArtifact.source_sha256 == file_rec.sha256,
                ParseArtifact.engine_version == self._engine_version('ofd') if job.engine == 'ofd' else True,
            ).order_by(ParseArtifact.id.desc()).limit(1))
            if shared is not None:
                product = resolve_cache_path(self.settings, shared.output_relpath)
                if product.is_file() and shared.product_sha256 and sha256_file(product) == shared.product_sha256:
                    job.status = 'completed'; job.quality_score = shared.quality_score
                    job.engine_version = shared.engine_version
                    job.output_relpath = shared.output_relpath; job.config_hash = shared.config_hash
                    job.error_code = None
                    session.commit()
                    return ParseResult(product, shared.engine, shared.engine_version, shared.quality_score,
                        text_length=len(product.read_text(encoding='utf8')), profile_version=shared.profile_version)
            output_dir = output_base / str(content.id) / f"artifact-{job.id}"
            # Never hold the SQLite writer while Office/OCR runs. A conversion
            # may take minutes; persist the attempt before invoking it.
            engine_name = job.engine
            session.commit()

            # Execute parse
            try:
                from oa_knowledge.parsers.format_router import detect_format, validate_docx_container

                validate_docx_container(file_path, detect_format(file_path))
                if engine_name == "markitdown":
                    result = parse_with_markitdown(file_path, output_dir=output_dir)
                elif engine_name == "mineru":
                    if not mineru_available(self.settings):
                        raise RuntimeError("MinerU is unavailable; refusing to use a fallback parser")
                    result = parse_with_mineru(file_path, self.settings, output_dir=output_dir)
                elif engine_name == "libreoffice":
                    from oa_knowledge.parsers.libreoffice_parser import parse_with_libreoffice
                    result = parse_with_libreoffice(file_path, output_dir, settings=self.settings)
                elif engine_name == 'archive':
                    from oa_knowledge.parsers.archive_parser import parse_with_archive
                    result=parse_with_archive(file_path,output_dir,settings=self.settings)
                elif engine_name == 'ofd':
                    from oa_knowledge.parsers.ofd_parser import parse_with_ofd
                    from oa_knowledge.parsers.windows_ocr import image_text
                    result=parse_with_ofd(file_path,output_dir,ocr_image=image_text)
                else:
                    raise ValueError(f"Unsupported parser engine: {engine_name}")
            except RuntimeError as exc:
                if 'depth_limit_reached' in str(exc):
                    from oa_knowledge.db.models import ReviewEntry
                    job.status='failed';job.error_code='depth_limit_reached'
                    existing=session.scalar(select(ReviewEntry).where(ReviewEntry.kind=='depth_limit_reached',ReviewEntry.file_id==file_rec.id))
                    if existing is None:
                        session.add(ReviewEntry(kind='depth_limit_reached',item_id=item_id,file_id=file_rec.id,depth=10,
                            details_json=json.dumps({'source':'archive_parser','has_unvisited_children':True})))
                    session.commit();raise
                if "encrypted" in str(exc):
                    job.status = "failed"
                    job.error_code = "encrypted_document"
                    job.output_relpath = None
                    session.commit()
                    raise
                if "corrupted" in str(exc):
                    job.status = "failed"
                    job.error_code = "corrupted_file"
                    job.output_relpath = None
                    session.commit()
                    raise
                raise

            # Save quality info
            quality_json = output_dir / f"{safe_filename(file_path.stem)}_quality.json"
            quality_data = {
                "quality_score": result.quality_score,
                "warnings": result.warnings,
                "text_length": result.text_length,
                "chinese_char_ratio": result.chinese_char_ratio,
                "replacement_char_ratio": result.replacement_char_ratio,
                "table_count": result.table_count,
                "image_count": result.image_count,
                "preflight": {k: v for k, v in pref.items() if isinstance(v, (int, float, bool, str))},
            }
            quality_json.write_text(json.dumps(quality_data, ensure_ascii=False, indent=2), encoding="utf-8")

            # Update job
            job.status = "completed"
            job.engine_version = result.engine_version
            job.quality_score = result.quality_score
            job.output_relpath = str(result.output_path.relative_to(self.settings.cache_root))
            job.config_hash = result.config_hash

            # Update item pipeline status
            item = session.execute(
                select(OAItem).where(OAItem.id == item_id)
            ).scalar_one_or_none()
            if item and item.pipeline_status == PipelineStatus.PARSE_QUEUED:
                item.pipeline_status = PipelineStatus.PARSED

            # Create parse artifact record
            source_sha = file_rec.sha256 or sha256_file(file_path)
            product_sha = sha256_file(result.output_path) if result.output_path.is_file() else None

            output_relpath = str(result.output_path.relative_to(self.settings.cache_root))
            artifact = session.scalar(select(ParseArtifact).where(
                ParseArtifact.content_object_id == content.id,
                ParseArtifact.engine == result.engine,
                ParseArtifact.engine_version == result.engine_version,
                ParseArtifact.profile_version == result.profile_version,
                ParseArtifact.config_hash == result.config_hash,
            ))
            if artifact is None:
                artifact = ParseArtifact(
                    parse_job_id=job.id,
                    content_object_id=content.id,
                    engine=result.engine,
                    engine_version=result.engine_version,
                    output_relpath=output_relpath,
                    source_sha256=source_sha,
                    product_sha256=product_sha,
                    config_hash=result.config_hash,
                    page_map_json=json.dumps(pref, ensure_ascii=False),
                    quality_score=result.quality_score,
                    quality_status="low" if result.quality_score < 0.5 else "ok",
                    lifecycle_status="candidate",
                )
                session.add(artifact)
            else:
                # Data governance may remove a rebuildable parse product while
                # retaining its immutable ledger row. Restore that same product
                # identity instead of violating the artifact uniqueness key.
                artifact.content_object_id = content.id
                artifact.parse_job_id = job.id
                artifact.output_relpath = output_relpath
                artifact.source_sha256 = source_sha
                artifact.product_sha256 = product_sha
                artifact.config_hash = result.config_hash
                artifact.page_map_json = json.dumps(pref, ensure_ascii=False)
                artifact.quality_score = result.quality_score
                artifact.quality_status = "low" if result.quality_score < 0.5 else "ok"
                artifact.lifecycle_status = "candidate"
            session.flush()

            current = session.get(ParseArtifact, content.active_parse_artifact_id) if content.active_parse_artifact_id else None
            preferred_office = engine_name == 'libreoffice' and current is not None and current.engine == 'markitdown'
            if result.quality_score >= 0.5 and (current is None or preferred_office or (current.quality_score or 0) <= result.quality_score):
                if current is not None:
                    current.lifecycle_status = "superseded"
                artifact.lifecycle_status = "valid"
                content.active_parse_artifact_id = artifact.id
                documents = session.execute(
                    select(KnowledgeDocument).where(KnowledgeDocument.content_object_id == content.id)
                ).scalars()
                for document in documents:
                    document.active_parse_artifact_id = artifact.id
            else:
                artifact.lifecycle_status = "rejected"
            session.commit()

            return result

    def run_all_pending(self, limit: int = 50) -> dict:
        """Process all queued parse jobs up to limit.

        Returns summary dict with processed, succeeded, failed counts.
        """
        summary = {"processed": 0, "succeeded": 0, "failed": 0, "errors": []}

        with Session(self.engine) as session:
            jobs = (
                session.query(ParseJob)
                .where(ParseJob.status == "queued")
                .order_by(ParseJob.id)
                .limit(limit)
                .all()
            )

        for job in jobs:
            try:
                self.run(job.id)
                summary["succeeded"] += 1
            except Exception as exc:
                summary["failed"] += 1
                summary["errors"].append(f"job={job.id}: {type(exc).__name__}: {exc}")
            summary["processed"] += 1

        return summary

    def _engine_version(self, engine: str) -> str:
        if engine == 'ofd':
            from oa_knowledge.parsers.ofd_parser import VERSION
            return VERSION
        if engine == "markitdown":
            try:
                import markitdown as md
                return getattr(md, "__version__", "unknown")
            except ImportError:
                return "unknown"
        if engine == "mineru":
            return "0.1.0"
        return "unknown"
