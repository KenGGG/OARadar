"""Local CLI for searches over published attachment Markdown."""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import typer
from sqlalchemy.exc import DatabaseError

from oa_knowledge.db.engine import create_readonly_engine
from oa_knowledge.config import load_settings
from oa_knowledge.web.knowledge_search import (
    published_document_body, recent_policy_documents, search_knowledge, validate_search_cursor,
)


@contextmanager
def _readonly_engine(settings):
    if not settings.database_path.is_file():
        typer.echo("Local archive database is missing.", err=True)
        raise typer.Exit(1)
    engine = create_readonly_engine(settings.database_path)
    try:
        yield engine
    except DatabaseError as exc:
        typer.echo("Could not read the local search index. Check database access and migration status.", err=True)
        raise typer.Exit(1) from exc
    finally:
        engine.dispose()


def recent_policies(
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
    limit: int = typer.Option(25, "--limit", min=1, max=100),
) -> None:
    """List published documents tagged 制度 by latest export update, as JSON."""
    settings = load_settings(config)
    with _readonly_engine(settings) as engine:
        typer.echo(json.dumps(recent_policy_documents(settings, limit, engine), ensure_ascii=False))


def read_document(
    export_id: int = typer.Argument(..., min=1, max=(1 << 63) - 1),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Print the indexed Markdown body of an eligible published attachment."""
    settings = load_settings(config)
    with _readonly_engine(settings) as engine:
        body = published_document_body(settings, export_id, engine)
        if body is None:
            typer.echo("Published document unavailable.", err=True)
            raise typer.Exit(1)
        typer.echo(body, nl=False)


def search(
    query: str = typer.Argument(..., help="Text to find in published documents"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
    tag: str = typer.Option("", "--tag"),
    category: str = typer.Option("", "--category"),
    before: str | None = typer.Option(None, "--before"),
    as_json: bool = typer.Option(False, "--json", help="Emit a machine-readable result page"),
) -> None:
    """Search the local archive using a read-only SQLite connection."""
    settings = load_settings(config)
    try:
        validate_search_cursor(before)
    except (ValueError, OverflowError) as exc:
        raise typer.BadParameter("Use the next_cursor from a search result.", param_hint="--before") from exc
    with _readonly_engine(settings) as engine:
        page = search_knowledge(settings, query=query, tag=tag, category=category, before=before, engine=engine)
    if as_json:
        typer.echo(json.dumps(page, ensure_ascii=False))
        return
    for item in page["items"]:
        typer.echo(f'{item["title"]} — {item["filename"]}')
        if item["snippet"]:
            typer.echo(item["snippet"])
    if not page["items"]:
        typer.echo("没有匹配的附件。")
    if page["next_cursor"] is not None:
        typer.echo(f'下一页使用 --before {page["next_cursor"]}')
