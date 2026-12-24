from __future__ import annotations

import json
from pathlib import Path

import typer

from oa_knowledge.config import load_settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.migrate import upgrade_database

app = typer.Typer(help="Local-only OA Package to curated knowledge documents")


@app.command("plan")
def curate_plan(
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
    limit: int | None = typer.Option(None, "--limit", min=1, max=100),
    oa_item_key: str | None = typer.Option(None, "--oa-item-key"),
) -> None:
    """Read-only package/rule inventory. Does not call the model or write Curated state."""
    from oa_knowledge.curation.service import plan_curation
    settings = load_settings(config)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    try:
        typer.echo(json.dumps(plan_curation(settings, engine, limit=limit, oa_item_key=oa_item_key).model_dump(), ensure_ascii=False))
    finally:
        engine.dispose()


@app.command("run")
def curate_run(
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
    limit: int | None = typer.Option(None, "--limit", min=1, max=100),
    oa_item_key: str | None = typer.Option(None, "--oa-item-key"),
) -> None:
    """Run a bounded local-model curation batch."""
    from oa_knowledge.curation.service import run_curation
    settings = load_settings(config)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    try:
        result = run_curation(settings, engine, limit=limit, oa_item_key=oa_item_key)
        typer.echo(json.dumps(result.model_dump(), ensure_ascii=False))
        if result.failed:
            raise typer.Exit(1)
    finally:
        engine.dispose()


@app.command("retry")
def curate_retry(
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
    limit: int = typer.Option(10, "--limit", min=1, max=100),
) -> None:
    """Retry a bounded batch; completed signatures remain skipped."""
    curate_run(config=config, limit=limit, oa_item_key=None)


@app.command("validate")
def curate_validate(
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    from oa_knowledge.curation.service import validate_curation
    settings = load_settings(config)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    try:
        result = validate_curation(settings, engine)
        typer.echo(json.dumps(result, ensure_ascii=False))
        if not result["ok"]:
            raise typer.Exit(1)
    finally:
        engine.dispose()


@app.command("report")
def curate_report(
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    from oa_knowledge.curation.service import curation_report
    settings = load_settings(config)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    try:
        typer.echo(json.dumps(curation_report(engine), ensure_ascii=False))
    finally:
        engine.dispose()
