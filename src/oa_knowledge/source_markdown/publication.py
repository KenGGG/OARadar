"""Coordinate generated files with the transaction that owns their export row.

The human-readable destination stays stable. Before changing it, persist an
undo record and keep the previous generation on the destination volume.
Only the outer commit may retire another path. After a process exit the
committed export row tells recovery which generation won.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.orm import Session

from oa_knowledge.archive.integrity import sha256_file, sha256_text
from oa_knowledge.archive.writer import atomic_write_bytes
from oa_knowledge.db.models import MarkdownExport
from oa_knowledge.markdown_export.publisher import PublicationError, stage_markdown
from oa_knowledge.markdown_relocation import backup_rendered_output, library_path, rendered_assets, retire_rendered_output
from oa_knowledge.platform_lock import lock_exclusive

_KEY = "oa_markdown_publications"
_LOG = logging.getLogger(__name__)


def _tree_hash(root: Path) -> str | None:
    if root.is_symlink() or root.is_junction():
        raise PublicationError("linked publication directory")
    if not root.exists():
        return None
    if not root.is_dir():
        raise PublicationError("invalid publication directory")
    digest = hashlib.sha256()
    for child in rendered_assets(root):
        digest.update(child.relative_to(root).as_posix().encode() + b"\0")
        digest.update(sha256_file(child).encode())
    return digest.hexdigest()


def _lock(settings, *, timeout=0):
    root = settings.runtime_root / "markdown-publications"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle = (root / "writer.lock").open("a+b")
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                lock_exclusive(handle.fileno())
                return handle
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.05, remaining))
    except BaseException:
        handle.close()
        raise


def _stamp(record):
    return record.generated_at.replace(tzinfo=None).isoformat() if record.generated_at else None


def _finish(settings, path, entry, committed):
    target = library_path(settings, entry["path"])
    assets = target.with_suffix(".assets")
    if not re.fullmatch(r"\.md-[a-z0-9_]{8}", entry["stage"]):
        raise PublicationError("invalid staging directory")
    stage = target.parent / entry["stage"]
    if stage.is_symlink() or stage.is_junction() or not stage.is_dir():
        raise PublicationError("unavailable staging directory")
    current = sha256_file(target) if target.is_file() else None
    current_assets = _tree_hash(assets)
    previous = stage / "o"
    previous_assets = stage / "b"
    if committed:
        if current != entry["sha"] or current_assets != entry["images"]:
            raise PublicationError("committed publication changed before cleanup")
        if (not entry.get("archived") and previous.is_file()
                and (current != entry["before"] or current_assets != entry["before_images"])):
            backup_rendered_output(settings, previous, previous_assets, entry["path"], entry["before"],
                                   entry["path"], entry["sha"])
        if entry["retire"] and entry["old_sha"]:
            retire_rendered_output(settings, entry["retire"], entry["old_sha"], entry["path"], entry["sha"])
    else:
        # Never discard unrelated edits made during downtime. Preserve the
        # journal for inspection if either side has changed unexpectedly.
        if current not in (entry["sha"], entry["before"]):
            raise PublicationError("unrecognized destination during recovery")
        if current_assets != entry["before_images"]:
            if current_assets not in (None, entry["images"]) or _tree_hash(previous_assets) != entry["before_images"]:
                raise PublicationError("unrecognized assets during recovery")
            if assets.exists():
                assets.rename(stage / "discard")
            if previous_assets.exists():
                previous_assets.rename(assets)
        if current != entry["before"]:
            if entry["before"] is None:
                target.unlink()
            elif not previous.is_symlink() and sha256_file(previous) == entry["before"]:
                os.replace(previous, target)
            else:
                raise PublicationError("invalid publication backup")
    path.unlink()
    shutil.rmtree(stage)


def recover_publications(settings, engine) -> int:
    """Resolve abandoned publications. An active publisher owns its own journal."""
    root = settings.runtime_root / "markdown-publications"
    if not root.is_dir() or not any(root.glob("*.json")):
        return 0
    try:
        lock = _lock(settings)
    except BlockingIOError:
        return 0
    count = 0
    with lock, Session(engine) as session:
        for path in sorted(root.glob("*.json")):
            entry = json.loads(path.read_text(encoding="utf8"))
            record = session.get(MarkdownExport, entry["id"])
            committed = (record is not None and record.markdown_relpath == entry["path"]
                         and record.markdown_sha256 == entry["sha"] and _stamp(record) == entry["generation"])
            _finish(settings, path, entry, committed)
            count += 1
    return count


def _committed(session):
    state = session.info.get(_KEY)
    if state:
        state["commits"].add(session.get_nested_transaction() or session.get_transaction())


def _transaction_ended(session, transaction):
    state = session.info.get(_KEY)
    if not state or (transaction.parent is not None and not transaction.nested):
        return
    entries = state["entries"].pop(transaction, [])
    committed = transaction in state["commits"]
    state["commits"].discard(transaction)
    if committed and transaction.nested:
        state["entries"].setdefault(transaction.parent, []).extend(entries)
        return
    try:
        for path, entry in reversed(entries):
            try:
                _finish(state["settings"], path, entry, committed)
            except Exception as exc:
                # Database outcome is final. Keep the recovery record and
                # refuse another publication until it has been reconciled.
                _LOG.error("Markdown recovery pending (%s)", type(exc).__name__)
    finally:
        if transaction.parent is None:
            state["lock"].close()
            del session.info[_KEY]


def _batch(session, settings):
    if not event.contains(session, "after_commit", _committed):
        event.listen(session, "after_commit", _committed)
        event.listen(session, "after_transaction_end", _transaction_ended)
    if _KEY not in session.info:
        # Another process can still be finalizing its ZIP after releasing
        # the SQLite writer. Retry only lock acquisition, never the writes.
        lock = _lock(settings, timeout=3)
        if any(Path(lock.name).parent.glob("*.json")):
            lock.close()
            raise PublicationError("pending Markdown publication requires recovery")
        session.info[_KEY] = {"settings": settings, "lock": lock, "entries": {}, "commits": set()}
    state = session.info[_KEY]
    if state["settings"].workspace_root != settings.workspace_root:
        raise PublicationError("cannot mix libraries in one publication transaction")
    return state


def _verify_previous(settings, target, old_relpath, old_sha256, expected_existing_sha256):
    """Only replace the ledger's own bytes or an explicitly reviewed generation."""
    old = library_path(settings, old_relpath) if old_relpath else None
    if old != target and (target.exists() or target.with_suffix(".assets").exists()):
        raise PublicationError("untracked Markdown destination is occupied")
    if old is None or not old.exists():
        if expected_existing_sha256 is not None:
            raise PublicationError("reviewed Markdown is missing")
        return old_sha256
    if not old.is_file():
        raise PublicationError("invalid previous Markdown")
    actual = sha256_file(old)
    expected = old_sha256 if expected_existing_sha256 is None else expected_existing_sha256
    if actual != expected:
        raise PublicationError("existing Markdown differs from the expected digest")
    return actual


def publish_in_transaction(session, settings, record, content, assets_dir=None, *,
                           old_relpath=None, old_sha256=None, expected_existing_sha256=None):
    """Publish one export and retain enough information to undo an outer rollback."""
    target = library_path(settings, record.markdown_relpath)
    assets = target.with_suffix(".assets")
    record.markdown_sha256 = sha256_text(content)
    record.generated_at = datetime.now(UTC)
    session.flush()
    state = _batch(session, settings)
    previous_sha = _verify_previous(settings, target, old_relpath, old_sha256, expected_existing_sha256)
    if any(entry["id"] == record.id or entry["path"] == record.markdown_relpath
           for group in state["entries"].values() for _, entry in group):
        raise PublicationError("duplicate publication in the same transaction")
    stage = stage_markdown(target, content, None if record.document_kind == "item_index" else record.source_sha256,
                           assets_dir)
    try:
        before = None
        if target.exists():
            previous = stage / "o"
            shutil.copy2(target, previous)
            with previous.open("r+b") as handle:
                os.fsync(handle.fileno())
            before = sha256_file(previous)
            if before != previous_sha or sha256_file(target) != before:
                raise PublicationError("previous Markdown changed during staging")
        archived = before is not None and before != old_sha256
        if archived:
            # A reviewed repair must have a verified archive before replacement.
            backup_rendered_output(settings, previous, assets, old_relpath, before,
                                   record.markdown_relpath, record.markdown_sha256)
        before_images, images = _tree_hash(assets), _tree_hash(stage / "a")
        if before is None and before_images is not None and before_images != images:
            raise PublicationError("untracked publication assets would be lost")
        entry = {
            "id": record.id, "path": record.markdown_relpath, "sha": record.markdown_sha256,
            "stage": stage.name, "generation": _stamp(record), "images": images,
            "before": before, "before_images": before_images,
            "retire": old_relpath if record.status == "success" else None, "old_sha": previous_sha,
            "archived": archived,
        }
        journal = atomic_write_bytes(json.dumps(entry).encode(), Path(state["lock"].name).parent, stage.name + ".json")
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    transaction = session.get_nested_transaction() or session.get_transaction()
    entries = state["entries"].setdefault(transaction, [])
    entries.append((journal, entry))
    try:
        if assets.exists():
            assets.rename(stage / "b")
        if (stage / "a").exists():
            (stage / "a").rename(assets)
        os.replace(stage / "m", target)
        if sha256_file(target) != record.markdown_sha256:
            raise PublicationError("published Markdown failed verification")
    except BaseException:
        _finish(settings, journal, entry, False)
        entries.pop()
        raise
