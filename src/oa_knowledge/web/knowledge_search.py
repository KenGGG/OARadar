"""Search the local attachment exports without changing the OA or its archive."""
from __future__ import annotations

import json
import math
import os
import re

import yaml
from sqlalchemy import Integer, Float, column, func, or_, select, table, text
from sqlalchemy.orm import Session, aliased

from oa_knowledge.db.engine import begin_immediate, managed_session
from oa_knowledge.db.models import ArchivedFile, ItemDeliveryProjection, MarkdownExport, OAItem, OAManifestItem
from oa_knowledge.source_roles import MARKDOWN_SOURCE_ROLES
from oa_knowledge.web.delivery_facts import classification_facts, screening_actions, search_policy, search_visible
from oa_knowledge.web.markdown_paths import resolve_markdown_export_path

SCAN_LIMIT = 250
PAGE_LIMIT = 25
MAX_DOCUMENT_BYTES = 64 * 1024 * 1024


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


def _snippet_from_text(body_text: str, pattern: re.Pattern[str] | None) -> str | None:
    if pattern is None:
        return ""
    match = pattern.search(body_text)
    if match is None:
        return None
    start = max(body_text.rfind("\n", 0, match.start()) + 1, match.start() - 80)
    newline = body_text.find("\n", match.end())
    end = min(newline if newline >= 0 else len(body_text), match.end() + 100)
    return body_text[start:end].strip()


def upsert_markdown_search_index(
    session: Session,
    settings,
    export_id: int,
    markdown_relpath: str,
) -> dict | None:
    """Index frontmatter metadata and body-only text for one published Markdown file."""
    path = resolve_markdown_export_path(settings, markdown_relpath)
    if path.suffix.lower() != ".md" or not path.is_file():
        session.execute(text("DELETE FROM markdown_search_index WHERE export_id=:id"), {"id": export_id})
        return None
    with path.open(encoding="utf-8-sig", errors="replace") as stream:
        stat = os.fstat(stream.fileno())
        if stat.st_size > MAX_DOCUMENT_BYTES:
            session.execute(text("DELETE FROM markdown_search_index WHERE export_id=:id"), {"id": export_id})
            return None
        metadata = _metadata(stream)
        body_text = stream.read()

    raw_tags = metadata.get("tags")
    tags = [entry for entry in raw_tags if isinstance(entry, str)] if isinstance(raw_tags, list) else []
    raw_cat = metadata.get("archive_category_id")
    category = raw_cat if isinstance(raw_cat, str) else None

    title, filename = session.execute(
        select(OAItem.title, ArchivedFile.original_name)
        .select_from(MarkdownExport)
        .join(ArchivedFile, ArchivedFile.id == MarkdownExport.source_file_id)
        .join(OAItem, OAItem.id == ArchivedFile.oa_item_id)
        .where(MarkdownExport.id == export_id)
    ).one()
    orgs = metadata.get("source_organizations", [])
    organization = " ".join(value for value in orgs if isinstance(value, str)) if isinstance(orgs, list) else ""
    session.execute(text("""
        INSERT INTO markdown_search_index
        (export_id, markdown_relpath, file_mtime_ns, file_size, category, tags_json,
         oa_title, attachment_filename, source_organization, tags_text, body_text)
        VALUES (:id, :path, :mtime, :size, :category, :tags, :title, :filename, :organization, :tags_text, :body)
        ON CONFLICT(export_id) DO UPDATE SET
            markdown_relpath=excluded.markdown_relpath, file_mtime_ns=excluded.file_mtime_ns,
            file_size=excluded.file_size, category=excluded.category, tags_json=excluded.tags_json,
            oa_title=excluded.oa_title, attachment_filename=excluded.attachment_filename,
            source_organization=excluded.source_organization, tags_text=excluded.tags_text, body_text=excluded.body_text
    """), {"id": export_id, "path": markdown_relpath, "mtime": stat.st_mtime_ns, "size": stat.st_size,
           "category": category, "tags": json.dumps(tags, ensure_ascii=False), "title": title or "",
           "filename": filename or "", "organization": organization, "tags_text": " ".join(tags), "body": body_text})
    return {
        "export_id": export_id,
        "file_size": stat.st_size,
        "category": category,
        "tags": tags,
        "body_text": body_text,
    }


def validate_search_cursor(value: str | int | None) -> str | int | None:
    if value is None:
        return None
    token = str(value)
    if len(token) > 64:
        raise ValueError("Invalid search cursor")
    if token.isascii() and token.isdecimal():
        export_id = int(token)
    else:
        match = re.fullmatch(r"r(-?[0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?):([1-9][0-9]{0,18})", token)
        if not match or not math.isfinite(float(match[1])):
            raise ValueError("Invalid ranked search cursor")
        export_id = int(match[2])
    if not 1 <= export_id <= (1 << 63) - 1:
        raise ValueError("Export ID outside the SQLite integer range")
    return value


def _page_cursor(query, score, export_id):
    # JSON numbers outside this range lose precision in browser clients.
    if len(query) >= 3 or export_id > (1 << 53) - 1:
        return f"r{score}:{export_id}"
    return export_id


def _ranked_statement(session, query, before):
    params = {}
    if len(query) >= 3:
        statement = (
            "SELECT rowid AS export_id, rank AS score FROM markdown_search_fts "
            "WHERE markdown_search_fts MATCH :term AND rank MATCH 'bm25(8,5,3,2,1)'"
        )
        params["term"] = '"' + query.replace('"', '""') + '"'
    else:
        statement = "SELECT export_id, 0 AS score FROM markdown_search_index"
        if query:
            fields = ("oa_title", "attachment_filename", "source_organization", "tags_text", "body_text")
            statement += " WHERE " + " OR ".join(f"instr(lower({field}), lower(:term)) > 0" for field in fields)
            params["term"] = query
    ranked = f"SELECT export_id, score FROM ({statement})"
    if before is not None:
        token = str(before)
        if token.isdecimal():
            # Numeric cursors issued by older clients only carry the export id.
            params["id"] = int(token)
            # All short-query matches have the same score, so their boundary
            # is fully described by the id even if the previous row vanished.
            boundary = session.execute(text(ranked + " WHERE export_id = :id"), params).first() if len(query) >= 3 else None
            if boundary is None:
                ranked += " WHERE export_id < :id"
            else:
                params["score"] = boundary.score
                ranked += " WHERE score > :score OR (score = :score AND export_id < :id)"
        else:
            score, export_id = token.removeprefix("r").split(":", 1)
            params.update(score=float(score), id=int(export_id))
            ranked += " WHERE score > :score OR (score = :score AND export_id < :id)"
    return text(ranked).bindparams(**{k: v for k, v in params.items() if ":" + k in ranked}).columns(export_id=Integer, score=Float).subquery()


def _candidate_statement():
    latest = select(
        MarkdownExport.id,
        func.row_number().over(
            partition_by=MarkdownExport.source_file_id,
            order_by=(MarkdownExport.updated_at.desc(), MarkdownExport.id.desc()),
        ).label("revision"),
    ).where(MarkdownExport.document_kind == "attachment").subquery()
    return (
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
        )
        .order_by(MarkdownExport.id.desc())
    )


def _eligible_exports(session, *, export_id=None, recent_policies=False):
    policy, rules = search_policy(session)
    from oa_knowledge.source_library import attachment_only_library
    attachments_only = attachment_only_library(session)
    statement = _candidate_statement()
    if export_id is not None:
        statement = statement.where(MarkdownExport.id == export_id)
    if recent_policies:
        index = table("markdown_search_index", *(column(name) for name in (
            "export_id", "markdown_relpath", "file_size", "tags_json",
        )))
        tags = func.json_each(index.c.tags_json).table_valued("value")
        statement = (statement.join(index, index.c.export_id == MarkdownExport.id)
                     .where(index.c.markdown_relpath == MarkdownExport.markdown_relpath,
                            index.c.file_size <= MAX_DOCUMENT_BYTES,
                            select(tags.c.value).where(tags.c.value == "制度").exists())
                     .order_by(None).order_by(MarkdownExport.updated_at.desc(), MarkdownExport.id.desc()))
    batches = session.execute(statement.execution_options(yield_per=SCAN_LIMIT)).partitions(SCAN_LIMIT)
    for batch in batches:
        keys = {item.oa_item_key for _, item, _, _ in batch}
        projected = {
            key: (json.loads(payload), visible) for key, payload, visible in session.execute(
                select(ItemDeliveryProjection.oa_item_key, ItemDeliveryProjection.facts_json, ItemDeliveryProjection.search_visible)
                .where(ItemDeliveryProjection.oa_item_key.in_(keys), ItemDeliveryProjection.search_policy == policy)
            )
        }
        missing = keys - projected.keys()
        actions = screening_actions(session, missing)
        classifications = classification_facts(session, missing, attachments_only=attachments_only) if missing else {}
        for export, item, filename, manifest in batch:
            if item.oa_item_key in projected:
                decision, visible = projected[item.oa_item_key]
            else:
                status, decision = classifications[item.oa_item_key]
                visible = search_visible(status, manifest, rules, actions.get(item.oa_item_key))
            if not visible:
                continue
            yield export, item, filename, decision.get("archive_category_id")


def published_document_body(settings, export_id, engine):
    with managed_session(settings, engine) as session:
        session.connection().exec_driver_sql("BEGIN")
        for export, _, _, _ in _eligible_exports(session, export_id=export_id):
            return session.scalar(text("""
                SELECT body_text FROM markdown_search_index
                WHERE export_id = :id AND markdown_relpath = :path AND file_size <= :size
            """), {"id": export.id, "path": export.markdown_relpath, "size": MAX_DOCUMENT_BYTES})
    return None


def recent_policy_documents(settings, limit, engine):
    from itertools import islice

    with managed_session(settings, engine) as session:
        session.connection().exec_driver_sql("BEGIN")
        policies = _eligible_exports(session, recent_policies=True)
        return [{"id": export.id, "oa_item_key": item.oa_item_key, "title": item.title, "filename": filename,
                 "updated_at": export.updated_at.isoformat()}
                for export, item, filename, _ in islice(policies, limit)]


def rebuild_search_index(settings, engine=None, *, refresh_projections=False):
    """Replace the derived index atomically from currently eligible local deliveries."""
    indexed = unavailable = 0
    with managed_session(settings, engine) as session:
        begin_immediate(session)
        if refresh_projections:
            from oa_knowledge.web.delivery_facts import refresh_missing_delivery_facts

            while refresh_missing_delivery_facts(session, limit=250):
                pass
        session.execute(text("DELETE FROM markdown_search_index"))
        for export, _, _, _ in _eligible_exports(session):
            try:
                result = upsert_markdown_search_index(session, settings, export.id, export.markdown_relpath)
            except (OSError, ValueError):
                result = None
            if result is None:
                unavailable += 1
            else:
                indexed += 1
        session.commit()
    return {"indexed": indexed, "unavailable": unavailable}


def _fill_snippets(session, items, pattern):
    if not items or pattern is None:
        return
    by_id = {item["id"]: item for item in items}
    index = table("markdown_search_index", column("export_id"), column("body_text"))
    # Keep only one full document in the callback at a time. The result set
    # returned to SQLAlchemy contains bounded excerpts even for large files.
    connection = session.connection().connection.driver_connection
    connection.create_function("oa_search_excerpt", 1, lambda body: _snippet_from_text(body, pattern) or "")
    try:
        statement = select(index.c.export_id, func.oa_search_excerpt(index.c.body_text)).where(index.c.export_id.in_(by_id))
        for export_id, excerpt in session.execute(statement):
            by_id[export_id]["snippet"] = excerpt
    finally:
        connection.create_function("oa_search_excerpt", 1, None)


def _visible_search_items(session, policy):
    projection = ItemDeliveryProjection
    current = select(projection.oa_item_key).where(
        projection.oa_item_key == OAItem.oa_item_key, projection.search_policy == policy,
    )
    visible = select(
        projection.oa_item_key.label("item_key"),
        func.json_extract(projection.facts_json, "$.archive_category_id").label("category"),
    ).where(projection.search_policy == policy, projection.search_visible.is_(True))
    missing = select(OAItem.oa_item_key, OAManifestItem).outerjoin(
        OAManifestItem, OAManifestItem.oa_item_key == OAItem.oa_item_key,
    ).where(OAItem.source_channel == "done", ~current.exists())
    historical = {}
    rules_loaded = False
    for batch in session.execute(missing.execution_options(yield_per=SCAN_LIMIT)).partitions(SCAN_LIMIT):
        if not rules_loaded:
            from oa_knowledge.source_library import attachment_only_library
            attachments_only = attachment_only_library(session)
            _, rules = search_policy(session)
            rules_loaded = True
        facts = classification_facts(session, [key for key, _ in batch], attachments_only=attachments_only)
        actions = screening_actions(session, facts.keys())
        for key, manifest in batch:
            status, decision = facts[key]
            if search_visible(status, manifest, rules, actions.get(key)):
                historical[key] = decision.get("archive_category_id")
    if historical:
        rows = func.json_each(json.dumps(historical)).table_valued("key", "value")
        visible = visible.union_all(select(rows.c.key, rows.c.value))
    return visible.subquery()


def _candidate_counts(session, candidates, index, policy, *, cacheable):
    """Reuse only global counts on the same SQLite connection and read revision."""
    connection = session.connection()
    if cacheable:
        # data_version covers commits from other connections, total_changes
        # covers writes through this pooled connection (including rollbacks).
        stamp = (connection.exec_driver_sql("PRAGMA data_version").scalar_one(),
                 connection.connection.driver_connection.total_changes, policy, MAX_DOCUMENT_BYTES)
        cached = connection.info.get("oa_search_counts")
        if cached and cached[0] == stamp:
            return cached[1]
    counts = candidates.with_only_columns(func.count(), func.count(index.c.export_id))
    result = tuple(session.execute(counts).one())
    if cacheable:
        connection.info["oa_search_counts"] = (stamp, result)
    return result


def _projected_search(session, policy, query, tag, category, before, pattern, *, cacheable=False):
    index = table("markdown_search_index", *(column(name) for name in (
        "export_id", "markdown_relpath", "file_size", "category", "tags_json", "body_text",
    )))
    visible = _visible_search_items(session, policy)
    source = func.coalesce(func.nullif(visible.c.category, ""), index.c.category)
    revision = aliased(MarkdownExport)
    latest_id = (select(revision.id)
        .where(revision.source_file_id == MarkdownExport.source_file_id, revision.document_kind == "attachment")
        .order_by(revision.updated_at.desc(), revision.id.desc()).limit(1)
        .correlate(MarkdownExport).scalar_subquery())
    candidates = (select(MarkdownExport.id).select_from(MarkdownExport)
        .join(ArchivedFile, ArchivedFile.id == MarkdownExport.source_file_id)
        .join(OAItem, OAItem.id == ArchivedFile.oa_item_id)
        .where(OAItem.source_channel == "done", MarkdownExport.id == latest_id,
               MarkdownExport.status == "success", MarkdownExport.document_kind == "attachment",
               ArchivedFile.file_role.in_((*MARKDOWN_SOURCE_ROLES, "primary")),
               or_(ArchivedFile.sha256.is_(None), ArchivedFile.sha256 == MarkdownExport.source_sha256))
        .join(visible, visible.c.item_key == OAItem.oa_item_key)
        .outerjoin(index, (index.c.export_id == MarkdownExport.id)
                   & (index.c.markdown_relpath == MarkdownExport.markdown_relpath)
                   & (index.c.file_size <= MAX_DOCUMENT_BYTES)))
    scanned, available = _candidate_counts(session, candidates, index, policy, cacheable=cacheable)
    ranked = _ranked_statement(session, query, before)
    if len(query) >= 3:
        # Evaluate MATCH once. Without this boundary SQLite may reopen FTS for every export.
        ranked = select(ranked).cte("ranked_matches").prefix_with("MATERIALIZED")
    matches = (candidates.join(ranked, ranked.c.export_id == index.c.export_id)
        .with_only_columns(MarkdownExport.id, OAItem.id.label("item_id"), OAItem.oa_item_key, OAItem.title,
                           ArchivedFile.original_name.label("filename"), source.label("category"),
                           index.c.tags_json, ranked.c.score))
    if len(query) >= 3:
        matches = matches.order_by(ranked.c.score)
    matches = matches.order_by(MarkdownExport.id.desc())
    if category:
        matches = matches.where(source == category)
    if tag:
        connection = session.connection().connection.driver_connection
        connection.create_function("oa_tag_casefold", 1, str.casefold, deterministic=True)
        tag_values = func.json_each(index.c.tags_json).table_valued("value")
        matches = matches.where(select(1).select_from(tag_values)
            .where(func.oa_tag_casefold(tag_values.c.value) == tag.casefold()).correlate(index).exists())
    matches = matches.limit(PAGE_LIMIT + 1)
    items = []
    cursor = next_cursor = None
    for row in session.execute(matches):
        tags = json.loads(row.tags_json)
        if len(items) == PAGE_LIMIT:
            next_cursor = cursor
            break
        items.append({"id": row.id, "item_id": row.item_id, "oa_item_key": row.oa_item_key, "title": row.title, "filename": row.filename,
                      "category": row.category, "tags": tags, "snippet": ""})
        cursor = _page_cursor(query, row.score, row.id)
    _fill_snippets(session, items, pattern)
    return {"items": items, "next_cursor": next_cursor, "scanned": scanned, "unavailable": scanned - available}


def search_knowledge(settings, *, query: str, tag: str, category: str, before: str | int | None, engine=None) -> dict:
    validate_search_cursor(before)
    pattern = re.compile(re.escape(query), re.IGNORECASE) if query else None
    with managed_session(settings, engine) as session:
        connection = session.connection()
        own_snapshot = not connection.connection.driver_connection.in_transaction
        if own_snapshot:
            connection.exec_driver_sql("BEGIN")
        policy, _ = search_policy(session, load_rules=False)
        return _projected_search(session, policy, query, tag, category, before, pattern, cacheable=own_snapshot)
