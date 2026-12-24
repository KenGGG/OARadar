"""Verify published derivatives independently of the cached delivery status."""
from collections import Counter
from datetime import datetime, timedelta, timezone
import json

from sqlalchemy import text

from oa_knowledge.archive.integrity import sha256_file
from oa_knowledge.archive.writer import atomic_write_bytes
from oa_knowledge.source_markdown.service import published_images_present
from oa_knowledge.web.markdown_paths import resolve_markdown_export_path


def published_attachment_problem(settings, name, digest, expected, source, status) -> str | None:
    """Read one published attachment, using the same checks for reports and details."""
    if not source or expected != source or status != "verified":
        return "source_mismatch"
    try:
        path = resolve_markdown_export_path(settings, name)
        if not path.is_file():
            return "missing"
        if sha256_file(path) != digest:
            return "mismatch"
        if not published_images_present(path, path.read_text(encoding="utf8")):
            return "missing_assets"
    except (OSError, ValueError):
        return "unreadable"
    return None


def delivery_integrity(settings, engine, *, save=False):
    """Return only counts and local repair candidates. Never read from OA."""
    statement = text("""
        SELECT e.source_file_id, e.markdown_relpath, e.markdown_sha256,
               i.export_id, e.source_sha256, f.sha256, f.download_status
        FROM markdown_exports e
        LEFT JOIN files f ON f.id=e.source_file_id
        LEFT JOIN markdown_search_index i ON i.export_id=e.id AND i.markdown_relpath=e.markdown_relpath
        WHERE e.status='success' AND e.document_kind='attachment'
    """)
    with engine.connect() as connection:
        rows = connection.execute(statement).all()
    counts = Counter(checked=len(rows), missing=0, mismatch=0, unindexed=0, missing_assets=0,
                     source_mismatch=0, unreadable=0)
    issues = {}
    for fid, name, digest, indexed, expected, source, status in rows:
        if indexed is None:
            counts["unindexed"] += 1
        problem = published_attachment_problem(settings, name, digest, expected, source, status)
        if problem:
            counts[problem] += 1
            issues[fid] = problem
        elif indexed is None:
            issues[fid] = "unindexed"
    report = {**counts, "checked_at": datetime.now(timezone.utc).isoformat()}
    if save:
        atomic_write_bytes(json.dumps(report).encode(), settings.runtime_root, "delivery-integrity.json")
    return report, issues


def audit_if_due(settings, engine):
    path = settings.runtime_root / "delivery-integrity.json"
    try:
        previous = datetime.fromisoformat(json.loads(path.read_text(encoding="utf8"))["checked_at"])
        if timedelta(0) <= datetime.now(timezone.utc) - previous < timedelta(days=1):
            return
    except (OSError, ValueError, KeyError, TypeError):
        pass
    delivery_integrity(settings, engine, save=True)
