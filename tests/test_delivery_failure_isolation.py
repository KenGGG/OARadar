"""Synthetic multi-attachment rounds, with the real queue and export ledger."""

import hashlib

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.config import load_settings
from oa_knowledge.db.migrate import upgrade_database
from oa_knowledge.db.models import (
    ArchivedFile, ContentObject, MarkdownExport, OAItem, OAManifestItem,
    ParseArtifact, ParseJob, PipelineTask, ReviewEntry,
)
from oa_knowledge.web.worker import OperationWorker


@pytest.fixture
def delivery(config_file, monkeypatch):
    settings = load_settings(config_file)
    upgrade_database(settings.database_path)
    worker = OperationWorker(settings, config_file)
    with Session(worker.engine) as db:
        item = OAItem(oa_item_key="done:synthetic", source_channel="done", title="Synthetic")
        db.add_all([item, OAManifestItem(oa_item_key=item.oa_item_key, title=item.title,
                                       processing_status="downloaded", list_page=1)])
        for number in (1, 2):
            content = ContentObject(sha256=str(number) * 64)
            db.add(content)
            db.flush()
            source = ArchivedFile(
                oa_item_id=item.id, original_name=f"{number}.docx", attachment_key=f"synthetic-{number}",
                file_role="direct_attachment", source_container_key="root", depth=1,
                local_relpath=f"originals/synthetic/{number}.docx", download_status="verified",
                sha256=content.sha256, content_object_id=content.id,
            )
            db.add(source)
            db.flush()
            db.add(ParseJob(file_id=source.id, engine="synthetic", engine_version="1", config_hash="c" * 64))
        db.commit()
    worker.production_queue.enqueue("markdown_delivery", "done:synthetic", "parse", "synthetic")

    def publish(db, settings, source_id, **kwargs):
        if db.scalar(select(MarkdownExport).where(MarkdownExport.source_file_id == source_id)):
            return
        source = db.get(ArchivedFile, source_id)
        relative = settings.markdown_export.source_markdown_dir / f"{source_id}.md"
        dest = settings.workspace_root / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"synthetic")
        db.add(MarkdownExport(
            source_file_id=source_id, oa_item_id=source.oa_item_id, document_kind="attachment",
            source_sha256=source.sha256, source_relpath=source.local_relpath, markdown_relpath=relative.as_posix(),
            markdown_sha256=hashlib.sha256(dest.read_bytes()).hexdigest(), parse_engine="synthetic",
            parse_engine_version="1", parse_config_hash="c" * 64, schema_version="1", status="success",
        ))

    monkeypatch.setattr(worker, "_classify_archived_item", lambda key: "classified")
    monkeypatch.setattr("oa_knowledge.markdown_delivery.require_current_classified_decision", lambda *args: None)
    monkeypatch.setattr("oa_knowledge.source_markdown.service.publish_active_artifact", publish)
    monkeypatch.setattr("oa_knowledge.source_library.attachment_only_library", lambda db: True)
    monkeypatch.setattr("oa_knowledge.markdown_delivery.publish_item_index", lambda *args: None)
    try:
        yield worker
    finally:
        worker.close()


def _parse_success(worker, job_id):
    with Session(worker.engine) as db:
        job = db.get(ParseJob, job_id)
        job.status = "completed"
        job.attempts += 1
        db.add(ParseArtifact(
            parse_job_id=job.id, content_object_id=job.file.content_object_id, engine=job.engine,
            engine_version="1", output_relpath=f"synthetic/{job_id}.md", source_sha256=job.file.sha256,
            config_hash=job.config_hash, lifecycle_status="valid",
        ))
        db.commit()


def _drain_round(worker):
    for _ in range(12):
        task = worker.production_queue.claim(worker.owner)
        if task is None:
            return
        getattr(worker, f"_pipeline_{task.stage}")(task)
    pytest.fail("delivery failed to settle or enter backoff")


def test_transient_error_does_not_block_sibling_and_retries_only_failed_file(delivery, monkeypatch):
    attempts = []

    def parse(self, job_id):
        attempts.append(job_id)
        if attempts == [2]:
            raise RuntimeError("synthetic confidential parser output")
        _parse_success(delivery, job_id)

    monkeypatch.setattr("oa_knowledge.pipeline.ParsePipeline.run", parse)
    _drain_round(delivery)
    with Session(delivery.engine) as db:
        task = db.scalar(select(PipelineTask))
        assert (task.status, task.stage, task.error_code) == ("queued", "parse", "PARSE_FAILED")
        assert task.next_retry_at and "confidential" not in task.last_error
        assert list(db.scalars(select(MarkdownExport.source_file_id))) == [1]
        task.next_retry_at = None
        db.commit()
    _drain_round(delivery)
    assert attempts == [2, 1, 2]
    with Session(delivery.engine) as db:
        assert set(db.scalars(select(MarkdownExport.source_file_id))) == {1, 2}
        assert db.scalar(select(PipelineTask.status)) == "completed"


def test_retries_are_bounded_across_stage_advances_and_manual_retry_remains(delivery, monkeypatch):
    def parse(self, job_id):
        if job_id == 2:
            raise TimeoutError("synthetic timeout")
        _parse_success(delivery, job_id)

    monkeypatch.setattr("oa_knowledge.pipeline.ParsePipeline.run", parse)
    for attempt in range(1, 4):
        _drain_round(delivery)
        with Session(delivery.engine) as db:
            task = db.scalar(select(PipelineTask))
            assert db.get(ParseJob, 2).attempts == attempt
            assert db.get(ParseJob, 1).attempts == 1
            if attempt < 3:
                assert task.status == "queued" and task.next_retry_at
                task.next_retry_at = None
                db.commit()
            else:
                assert task.status == "failed" and task.recoverable and not task.next_retry_at
    assert delivery.production_queue.retry_failed() == 1
    with Session(delivery.engine) as db:
        assert (db.get(ParseJob, 2).status, db.get(ParseJob, 2).attempts) == ("queued", 0)
        assert db.get(ParseJob, 1).status == "completed"


def test_depth_limit_review_survives_and_complete_is_blocked(delivery, monkeypatch):
    def parse(self, job_id):
        if job_id == 2:
            with Session(delivery.engine) as db:
                job = db.get(ParseJob, job_id)
                job.status, job.error_code = "failed", "depth_limit_reached"
                db.add(ReviewEntry(kind=job.error_code, file_id=job.file_id, item_id=job.file.oa_item_id,
                                   depth=10, status="pending"))
                db.commit()
            raise RuntimeError("depth_limit_reached")
        _parse_success(delivery, job_id)

    monkeypatch.setattr("oa_knowledge.pipeline.ParsePipeline.run", parse)
    _drain_round(delivery)
    with Session(delivery.engine) as db:
        task = db.scalar(select(PipelineTask))
        assert (task.status, task.error_code, task.recoverable) == ("failed", "DEPTH_LIMIT_REACHED", False)
        assert db.scalar(select(ReviewEntry.status)) == "pending"
        assert list(db.scalars(select(MarkdownExport.source_file_id))) == [1]
    assert delivery.production_queue.retry_failed() == 0
