"""Command-line entry points for local Wiki operations."""

from __future__ import annotations

import json
from pathlib import Path

import typer

from oa_knowledge.config import load_settings
from oa_knowledge.ops.cli import require_engine

wiki_app = typer.Typer(help="Stage 6 LLM Wiki ingestion and lint")


@wiki_app.command("trial-publish")
def wiki_trial_publish(
    limit: int = typer.Option(10, "--limit", min=1, max=100, help="Maximum OA items"),
    clear: bool = typer.Option(False, "--clear", help="Rebuild the generated Vault projection"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Publish an attachment-first, model-classified Vault trial."""
    settings = load_settings(config)
    from oa_knowledge.knowledge_trial import (
        prepare_trial_parses, run_item_first_trial, select_trial_item_ids,
    )

    engine_obj = require_engine(settings)
    try:
        item_ids = select_trial_item_ids(engine_obj, limit)
        parse_summary = prepare_trial_parses(settings, engine_obj, item_ids)
        result = run_item_first_trial(settings, engine_obj, item_ids=item_ids, clear=clear)
        result["parse_summary"] = parse_summary
    finally:
        engine_obj.dispose()
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@wiki_app.command("ingest")
def wiki_ingest(
    pending: bool = typer.Option(False, "--pending", help="Ingest all stale/unprocessed source notes"),
    limit: int = typer.Option(20, "--limit", min=1, max=500, help="Max notes to ingest"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Incrementally ingest source notes into the LLM Wiki."""
    settings = load_settings(config)
    vault_root = settings.data_root / "vault"
    from oa_knowledge.wiki.ingest import WikiIngestor

    ingestor = WikiIngestor(vault_root)
    if pending:
        summary = ingestor.ingest_stale(limit=limit)
    else:
        # Ingest all source notes
        summary = {"ingested": 0, "skipped": 0, "failed": 0, "errors": []}
        if ingestor.raw_sources.is_dir():
            for source_md in ingestor.raw_sources.rglob("source.md"):
                result = ingestor.ingest_single(source_md)
                if result:
                    summary["ingested"] += 1
                else:
                    summary["skipped"] += 1
    typer.echo(json.dumps(summary, ensure_ascii=False))


@wiki_app.command("lint")
def wiki_lint(
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Run lint checks on Wiki and source notes."""
    settings = load_settings(config)
    vault_root = settings.data_root / "vault"
    from oa_knowledge.wiki.lint import WikiLinter

    linter = WikiLinter(vault_root)
    issues = linter.lint()

    errors = [i for i in issues if i.severity == "error"]
    warnings = [i for i in issues if i.severity == "warning"]
    infos = [i for i in issues if i.severity == "info"]

    typer.echo(json.dumps({
        "total": len(issues),
        "errors": len(errors),
        "warnings": len(warnings),
        "infos": len(infos),
        "issues": [
            {"severity": i.severity, "file": i.file, "message": i.message}
            for i in issues
        ],
    }, ensure_ascii=False))

    if errors:
        raise typer.Exit(1)
