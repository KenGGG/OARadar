"""Search the local attachment exports without changing the OA or its archive."""
from __future__ import annotations

import json
import os
import re

import yaml
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.models import ArchivedFile, MarkdownExport, OAItem, OAManifestItem, TitleScreeningPlan
from oa_knowledge.source_roles import MARKDOWN_SOURCE_ROLES
from oa_knowledge.title_screening import TitleRules
from oa_knowledge.web.delivery_facts import delivery_facts_map
from oa_knowledge.web.markdown_paths import resolve_markdown_export_path

SCAN_LIMIT = 250
PAGE_LIMIT = 25
MAX_DOCUMENT_BYTES = 16 * 1024 * 1024
SCAN_BYTE_BUDGET = 64 * 1024 * 1024


def _metadata(stream):
    """Read only the frontmatter, leaving the stream at the start of the body."""
    if stream.readline(65_537).strip() != "---":
        stream.seek(0)
        return {}
    lines = []
    remaining = 65_536
    while remaining > 0:
        line = stream.readline(remaining)
        if not line:
            break
        remaining -= len(line)
        if line.strip() == "---":
            try:
                value = yaml.load("".join(lines), Loader=yaml.BaseLoader)
            except (yaml.YAMLError, RecursionError):
                return {}
            return value if isinstance(value, dict) else {}
        lines.append(line)
    stream.seek(0)
    return {}


def _snippet(stream, pattern):
    if pattern is None:
        return ""
    for line in stream:
        match = pattern.search(line)
        if match:
            start, end = max(0, match.start() - 80), min(len(line), match.end() + 100)
            return ("…" if start else "") + line[start:end].strip() + ("…" if end < len(line) else "")
    return None


def search_knowledge(settings, *, query: str, tag: str, category: str, before: int | None) -> dict:
    pattern = re.compile(re.escape(query), re.IGNORECASE) if query else None
    items = []
    unavailable = 0
    scanned = 0
    latest = select(
        MarkdownExport.id,
        func.row_number().over(
            partition_by=MarkdownExport.source_file_id,
            order_by=(MarkdownExport.updated_at.desc(), MarkdownExport.id.desc()),
        ).label("revision"),
    ).where(MarkdownExport.document_kind == "attachment").subquery()
    statement = (
        select(MarkdownExport, OAItem, ArchivedFile.original_name, OAManifestItem)
        .join(latest, latest.c.id == MarkdownExport.id)
        .join(ArchivedFile, ArchivedFile.id == MarkdownExport.source_file_id)
        .join(OAItem, OAItem.id == ArchivedFile.oa_item_id)
        .outerjoin(OAManifestItem, OAManifestItem.oa_item_key == OAItem.oa_item_key)
        .where(
            latest.c.revision == 1,
            MarkdownExport.status == "success",
            OAItem.source_channel == "done",
            ArchivedFile.file_role.in_((*MARKDOWN_SOURCE_ROLES, "primary")),
            or_(ArchivedFile.sha256.is_(None), ArchivedFile.sha256 == MarkdownExport.source_sha256),
            or_(OAManifestItem.id.is_(None), OAManifestItem.processing_status != "skipped"),
            OAManifestItem.matched_exclusion_keyword.is_(None) | (OAManifestItem.matched_exclusion_keyword == ""),
        )
        .order_by(MarkdownExport.id.desc())
        .limit(SCAN_LIMIT + 1)
    )
    if before is not None:
        statement = statement.where(MarkdownExport.id < before)
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            plan = session.scalar(select(TitleScreeningPlan).where(TitleScreeningPlan.active.is_(True)))
            rules = TitleRules(json.loads(plan.spec_json)) if plan else None
            rows = session.execute(statement).all()
            candidates = rows[:SCAN_LIMIT]
            facts = delivery_facts_map(session, list({item.id: item for _, item, _, _ in candidates}.values()))
            processed = 0
            bytes_scanned = 0
            for export, item, filename, manifest in candidates:
                if bytes_scanned >= SCAN_BYTE_BUDGET:
                    break
                processed += 1
                current = facts[item.id]
                if current["classification_status"] == "excluded" or (
                    rules and manifest is not None and rules.evaluate(manifest)["action"] == "skip"
                ):
                    continue
                scanned += 1
                try:
                    path = resolve_markdown_export_path(settings, export.markdown_relpath)
                    if path.suffix.lower() != ".md" or not path.is_file():
                        unavailable += 1
                        continue
                    with path.open(encoding="utf-8-sig", errors="replace") as stream:
                        file_size = os.fstat(stream.fileno()).st_size
                        if file_size > MAX_DOCUMENT_BYTES:
                            unavailable += 1
                            continue
                        bytes_scanned += file_size
                        metadata = _metadata(stream)
                        value = metadata.get("tags")
                        tags = [entry for entry in value if isinstance(entry, str)] if isinstance(value, list) else []
                        source = current["archive_category_id"] or metadata.get("archive_category_id")
                        if (category and source != category) or (tag and tag.casefold() not in {entry.casefold() for entry in tags}):
                            continue
                        snippet = _snippet(stream, pattern)
                except (OSError, ValueError):
                    unavailable += 1
                    continue
                if snippet is not None:
                    items.append({"id": export.id, "item_id": item.id, "title": item.title,
                        "filename": filename, "category": source if isinstance(source, str) else None,
                        "tags": tags, "snippet": snippet})
                    if len(items) == PAGE_LIMIT:
                        break
            next_cursor = rows[processed - 1][0].id if processed < len(rows) else None
            return {"items": items, "next_cursor": next_cursor, "scanned": scanned, "unavailable": unavailable}
    finally:
        engine.dispose()
