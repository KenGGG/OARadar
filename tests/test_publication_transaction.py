"""Only synthetic archives are used for filesystem and SQLite failure injection."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from oa_knowledge import archive_classification
from oa_knowledge.db.models import ArchivedFile, MarkdownExport, ParseArtifact
from oa_knowledge.markdown_export.publisher import PublicationError, publish_markdown
from oa_knowledge.markdown_relocation import library_path
from oa_knowledge.source_markdown import publication
from oa_knowledge.source_markdown.publication import recover_publications
from oa_knowledge.source_markdown.service import publish_active_artifact
from oa_knowledge.web import delivery_facts, knowledge_search
from test_source_markdown_service import _seed


def _files(settings):
    return {p.relative_to(settings.markdown_root): p.read_bytes()
            for p in settings.markdown_root.rglob("*") if p.is_file()}


def _ledger(engine):
    with Session(engine) as session:
        return session.execute(text(
            "SELECT e.markdown_relpath,e.markdown_sha256,e.status,i.markdown_relpath,i.body_text "
            "FROM markdown_exports e LEFT JOIN markdown_search_index i ON i.export_id=e.id ORDER BY e.id"
        )).all()


def _journal(settings):
    return list((settings.runtime_root / "markdown-publications").glob("*.json"))


def test_invalid_later_source_and_retry_roll_back_the_whole_batch(tmp_path):
    settings, engine, fid, _ = _seed(tmp_path)
    with Session(engine) as db:
        publish_active_artifact(db, settings, fid)
        with pytest.raises(FileNotFoundError):
            publish_active_artifact(db, settings, fid + 1)
        db.commit()
        assert not _files(settings) and not _ledger(engine) and not _journal(settings)
        publish_active_artifact(db, settings, fid)
        db.commit()
    assert len(_files(settings)) == len(_ledger(engine)) == 1
    engine.dispose()


def test_pending_savepoint_failure_preserves_outer_work(tmp_path, monkeypatch):
    settings, engine, fid, _ = _seed(tmp_path)
    with Session(engine) as db:
        db.get(ArchivedFile, fid).original_name = "outer-change.docx"
        db.flush()
        monkeypatch.setattr(knowledge_search, "upsert_markdown_search_index", lambda *args: None)
        with pytest.raises(PublicationError, match="missing from the search index"), db.begin_nested():
            publish_active_artifact(db, settings, fid)
        db.commit()
        assert db.get(ArchivedFile, fid).original_name == "outer-change.docx"
    assert not _files(settings) and not _ledger(engine) and not _journal(settings)
    engine.dispose()


def test_first_sqlite_write_in_savepoint_obeys_outer_rollback(tmp_path):
    settings, engine, fid, _ = _seed(tmp_path)
    with Session(engine) as db:
        with db.begin_nested():
            publish_active_artifact(db, settings, fid)
        assert _files(settings) and _journal(settings)
        assert not _ledger(engine)
        db.rollback()
    assert not _files(settings) and not _ledger(engine) and not _journal(settings)
    engine.dispose()


def test_contention_retries_only_the_publication_lock(tmp_path, monkeypatch):
    settings, engine, fid, _ = _seed(tmp_path)
    calls = 0
    lock = publication.lock_exclusive

    def busy_once(descriptor):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise BlockingIOError("synthetic commit cleanup")
        return lock(descriptor)

    monkeypatch.setattr(publication, "lock_exclusive", busy_once)
    with Session(engine) as db:
        record = publish_active_artifact(db, settings, fid)
        db.commit()
        assert calls == 2 and record.attempts == 1
    assert len(_files(settings)) == len(_ledger(engine)) == 1
    engine.dispose()


def test_commit_cleanup_retries_after_temporary_backup_error(tmp_path, monkeypatch):
    settings, engine, fid, _ = _seed(tmp_path)
    with Session(engine) as db:
        previous = publish_active_artifact(db, settings, fid)
        old_path = settings.workspace_root / previous.markdown_relpath
        original = old_path.read_bytes()
        db.commit()

        def busy(*args):
            raise PermissionError("synthetic archive in use")

        with monkeypatch.context() as patch:
            patch.setattr(publication, "backup_rendered_output", busy)
            patch.setattr(archive_classification, "CLASSIFIER_REVISION", "synthetic-v2")
            publish_active_artifact(db, settings, fid)
            db.commit()
        assert len(_journal(settings)) == 1
        assert recover_publications(settings, engine) == 1
        assert recover_publications(settings, engine) == 0
        backup, = (settings.runtime_root / "markdown-relocation-backups").glob("*.zip")
        with zipfile.ZipFile(backup) as saved:
            assert saved.read("document.md") == original
    assert old_path.read_bytes() != original
    engine.dispose()


@pytest.mark.parametrize("move", [False, True])
def test_changed_bytes_require_reviewed_digest_and_recovery_zip(tmp_path, move):
    settings, engine, fid, _ = _seed(tmp_path)
    with Session(engine) as db:
        record = publish_active_artifact(db, settings, fid)
        path = settings.workspace_root / record.markdown_relpath
        db.commit()
        if move:
            db.get(ArchivedFile, fid).original_name = "new-name.docx"
            db.commit()
        previous = _ledger(engine)
        edited = b"synthetic local edits"
        path.write_bytes(edited)
        for digest in [None, "0" * 64]:
            with pytest.raises(PublicationError, match="expected digest"):
                publish_active_artifact(db, settings, fid, expected_existing_sha256=digest)
            assert path.read_bytes() == edited and _ledger(engine) == previous
            assert not _journal(settings)
        result = publish_active_artifact(db, settings, fid, expected_existing_sha256=hashlib.sha256(edited).hexdigest())
        db.commit()
        current = settings.workspace_root / result.markdown_relpath
        assert current.is_file() and (path != current) == move
        assert hashlib.sha256(current.read_bytes()).hexdigest() == result.markdown_sha256
        backup, = (settings.runtime_root / "markdown-relocation-backups").glob("*.zip")
        with zipfile.ZipFile(backup) as saved:
            assert saved.testzip() is None and saved.read("document.md") == edited
    engine.dispose()


def test_relocation_never_replaces_an_unmanaged_target(tmp_path, monkeypatch):
    settings, engine, fid, _ = _seed(tmp_path)
    with Session(engine) as db:
        record = publish_active_artifact(db, settings, fid)
        path = settings.workspace_root / record.markdown_relpath
        db.commit()
        target = path.with_name("already-here.md")
        target.write_bytes(b"synthetic unmanaged file")
        files, rows = _files(settings), _ledger(engine)
        monkeypatch.setattr("oa_knowledge.source_markdown.service._destination", lambda *a, **kw: target)
        with pytest.raises(PublicationError, match="untracked"):
            publish_active_artifact(db, settings, fid)
    assert _files(settings) == files and _ledger(engine) == rows
    assert not _journal(settings)
    engine.dispose()


@pytest.mark.parametrize("relative", ["../elsewhere.md", r"a\..\file.md", "a/C:/file.md", "a/../file.md"])
def test_recovery_rejects_paths_outside_library_on_all_platforms(tmp_path, relative):
    from types import SimpleNamespace
    settings = SimpleNamespace(workspace_root=tmp_path, markdown_root=tmp_path)
    with pytest.raises(ValueError):
        library_path(settings, relative)


@pytest.mark.parametrize("link", ["..%5cother.png", "C%3a/escaped.png", "%2f%2fshare/file.png"])
def test_reject_decoded_unsafe_image_path(tmp_path, link):
    destination = tmp_path / "synthetic.md"
    expected = "a" * 64
    content = f"---\nsource_sha256: {expected}\n---\n![]({link})\n"
    with pytest.raises(PublicationError, match="unsafe image link"):
        publish_markdown(destination, content, expected)
    assert not destination.exists()


@pytest.mark.parametrize("relocate", [False, True])
@pytest.mark.parametrize("failure", ["projection", "index"])
def test_failure_restores_committed_export(tmp_path, monkeypatch, failure, relocate):
    settings, engine, fid, _ = _seed(tmp_path)
    with Session(engine) as db:
        publish_active_artifact(db, settings, fid)
        db.commit()
        files, rows = _files(settings), _ledger(engine)
        if relocate:
            db.get(ArchivedFile, fid).original_name = "moved.pdf"
        monkeypatch.setattr(archive_classification, "CLASSIFIER_REVISION", "synthetic-v2")

        def fail(*args, **kwargs):
            raise RuntimeError("synthetic failure")

        if failure == "projection":
            monkeypatch.setattr(delivery_facts, "materialize_delivery_facts", fail)
        else:
            monkeypatch.setattr(knowledge_search, "upsert_markdown_search_index", fail)
        with pytest.raises(RuntimeError, match="synthetic failure"):
            publish_active_artifact(db, settings, fid)
        db.rollback()
    assert _files(settings) == files
    assert _ledger(engine) == rows
    assert not _journal(settings)
    engine.dispose()


def test_second_attachment_aborts_the_whole_batch_with_images(tmp_path, monkeypatch):
    settings, engine, fid, parsed = _seed(tmp_path)
    parsed.write_bytes(b"Synthetic ![first](image.png)")
    image = parsed.parent / "image.png"
    image.write_bytes(b"original synthetic image")
    with Session(engine) as db:
        db.query(ParseArtifact).one().product_sha256 = hashlib.sha256(parsed.read_bytes()).hexdigest()
        first = db.get(ArchivedFile, fid)
        second = ArchivedFile(oa_item_id=first.oa_item_id, attachment_key="second",
                              file_role=first.file_role, source_container_key="root",
                              original_name="second.docx", local_relpath=first.local_relpath,
                              download_status="verified", sha256=first.sha256,
                              content_object_id=first.content_object_id)
        db.add(second)
        db.flush()
        second_id = second.id
        for file_id in [fid, second_id]:
            publish_active_artifact(db, settings, file_id)
        db.commit()
        files, rows = _files(settings), _ledger(engine)
        image.write_bytes(b"replacement image")
        monkeypatch.setattr(archive_classification, "CLASSIFIER_REVISION", "synthetic-v2")
        publish_active_artifact(db, settings, fid)
        assert _files(settings) != files
        assert recover_publications(settings, engine) == 0  # must not recover an active writer
        monkeypatch.setattr(knowledge_search, "upsert_markdown_search_index", lambda *args: None)
        with pytest.raises(ValueError, match="missing from the search index"):
            publish_active_artifact(db, settings, second_id)
    assert _files(settings) == files
    assert _ledger(engine) == rows
    assert not _journal(settings)
    engine.dispose()


def test_relocation_only_retires_after_root_commit_and_keeps_zip(tmp_path):
    settings, engine, fid, _ = _seed(tmp_path)
    with Session(engine) as db:
        first = publish_active_artifact(db, settings, fid)
        old = settings.workspace_root / first.markdown_relpath
        old_bytes = old.read_bytes()
        db.commit()
        db.get(ArchivedFile, fid).original_name = "relocated.docx"
        db.flush()
        with db.begin_nested():
            moved = publish_active_artifact(db, settings, fid)
        new = settings.workspace_root / moved.markdown_relpath
        assert old != new and new.exists() and old.exists()
        db.commit()
        assert new.is_file() and not old.exists()
    assert not _journal(settings)
    backup, = (settings.runtime_root / "markdown-relocation-backups").glob("*.zip")
    with zipfile.ZipFile(backup) as saved:
        assert saved.testzip() is None and saved.read("document.md") == old_bytes
    engine.dispose()


def test_missing_index_repaired_without_republishing(tmp_path):
    settings, engine, fid, _ = _seed(tmp_path)
    with Session(engine) as db:
        record = publish_active_artifact(db, settings, fid)
        db.commit()
        rows = _ledger(engine)
        db.execute(text("DELETE FROM markdown_search_index"))
        db.commit()
        attempts = record.attempts
        assert publish_active_artifact(db, settings, fid).attempts == attempts
        db.commit()
    assert _ledger(engine) == rows
    engine.dispose()


@pytest.mark.parametrize("commit", [False, True])
def test_process_exit_recovered_from_committed_generation(tmp_path, commit):
    settings, engine, fid, _ = _seed(tmp_path)
    with Session(engine) as db:
        publish_active_artifact(db, settings, fid)
        db.commit()
    original = _files(settings)
    program = """
import os, sys
from pathlib import Path
from sqlalchemy.orm import Session
from oa_knowledge.config import Settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge import archive_classification
from oa_knowledge.source_markdown import publication, publish_active_artifact
settings = Settings(app={'data_root': Path(sys.argv[1])},
                    runtime={'state_root': Path(sys.argv[2]), 'cache_root': Path(sys.argv[3])})
assert settings.database_path == Path(sys.argv[4])
engine = create_db_engine(settings.database_path)
archive_classification.CLASSIFIER_REVISION = 'synthetic-v2'
publication._finish = lambda *args: os._exit(24)
with Session(engine) as db:
    publish_active_artifact(db, settings, int(sys.argv[5]))
    if sys.argv[6] == 'True':
        db.commit()
    os._exit(23)
"""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    run = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", program, str(settings.data_root),
                          str(settings.state_root), str(settings.cache_root), str(settings.database_path),
                          str(fid), str(commit)], env=env, timeout=60)
    assert run.returncode == (24 if commit else 23)
    assert len(_journal(settings)) == 1
    assert recover_publications(settings, engine) == 1
    assert recover_publications(settings, engine) == 0
    assert (_files(settings) != original) == commit
    with Session(engine) as db:
        record = db.query(MarkdownExport).one()
        data = (settings.workspace_root / record.markdown_relpath).read_bytes()
        assert hashlib.sha256(data).hexdigest() == record.markdown_sha256
    engine.dispose()
