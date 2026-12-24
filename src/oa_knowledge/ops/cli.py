from __future__ import annotations

import json
from pathlib import Path

import typer
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from oa_knowledge.config import Settings, load_settings
from oa_knowledge.db.engine import create_db_engine, create_readonly_engine
from oa_knowledge.db.models import ArchivedFile, CollectionBatch, OAItem, ReviewEntry, Run
from oa_knowledge.ops.audit import audit_database
from oa_knowledge.ops.capacity import capacity_report, scale_capacity_report
from oa_knowledge.ops.doctor import run_doctor

app = typer.Typer(help="Local operational checks and reports")


def require_engine(settings: Settings, *, readonly: bool = False):
    if not settings.database_path.exists():
        typer.echo("database not initialized; run 'oa init' first", err=True)
        raise typer.Exit(1)
    if readonly:
        return create_readonly_engine(settings.database_path)
    return create_db_engine(settings.database_path)


@app.command("check-delivery")
def check_delivery(config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False)) -> None:
    """Verify delivered attachments and write an aggregate local health snapshot."""
    from oa_knowledge.delivery_integrity import delivery_integrity
    settings = load_settings(config)
    engine = require_engine(settings, readonly=True)
    try:
        report, issues = delivery_integrity(settings, engine, save=True)
        typer.echo(json.dumps(report))
        if issues:
            raise typer.Exit(1)
    finally:
        engine.dispose()


@app.command("repair-delivery")
def repair_delivery(
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
    apply: bool = typer.Option(False, "--apply", help="Back up and repair eligible local derivatives."),
) -> None:
    """Inspect published files or explicitly repair missing derivatives during maintenance."""
    from oa_knowledge.db.models import PipelineTask
    from oa_knowledge.db.readiness import require_ready
    from oa_knowledge.delivery_integrity import delivery_integrity
    from oa_knowledge.delivery_repair import repair_local_delivery
    from oa_knowledge.platform_lock import lock_exclusive
    from oa_knowledge.source_markdown.publication import recover_publications

    settings = load_settings(config)
    engine = require_engine(settings, readonly=not apply)
    try:
        require_ready(engine)
        if not apply:
            report, _ = delivery_integrity(settings, engine)
            typer.echo(json.dumps({"applied": False, "published": report}))
            return
        if not (settings.runtime_root / "delivery.maintenance").is_file():
            raise typer.BadParameter("Pause delivery with delivery.maintenance before --apply")
        with (settings.runtime_root / "delivery-repair.lock").open("a+") as lock:
            try:
                lock_exclusive(lock.fileno())
            except BlockingIOError:
                raise typer.BadParameter("A delivery repair is already running") from None
            with Session(engine) as db:
                if db.scalar(select(PipelineTask.id).where(
                    PipelineTask.queue_name == "markdown_delivery", PipelineTask.status == "running"
                ).limit(1)) is not None:
                    raise typer.BadParameter("Wait for the active delivery task to finish")
            recover_publications(settings, engine)
            report = repair_local_delivery(settings, engine)
            typer.echo(json.dumps({"applied": True, **report}))
    finally:
        engine.dispose()


@app.command("rebuild-search-index")
def rebuild_search(
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
    require_complete: bool = typer.Option(False, "--require-complete", help="Exit 1 if eligible files remain unindexed."),
) -> None:
    """Reindex eligible published Markdown from local disk."""
    from oa_knowledge.web.knowledge_search import rebuild_search_index

    settings = load_settings(config)
    engine = require_engine(settings)
    try:
        report = rebuild_search_index(settings, engine, refresh_projections=True)
        typer.echo(json.dumps(report))
        if require_complete and report["unavailable"]:
            raise typer.Exit(1)
    finally:
        engine.dispose()


@app.command("rebuild-delivery-projection")
def rebuild_delivery(config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False)) -> None:
    """Recompute derived delivery status for historical Done items."""
    from oa_knowledge.db.engine import begin_immediate
    from oa_knowledge.delivery_facts import materialize_delivery_facts

    settings = load_settings(config)
    engine = require_engine(settings)
    try:
        with Session(engine) as session:
            begin_immediate(session)
            total = 0
            items = session.scalars(select(OAItem).where(OAItem.source_channel == "done")
                                    .order_by(OAItem.id).execution_options(yield_per=250))
            for batch in items.partitions(250):
                materialize_delivery_facts(session, batch)
                total += len(batch)
            session.commit()
            typer.echo(json.dumps({"items": total}))
    finally:
        engine.dispose()


@app.command("migrate-markdown-queue")
def migrate_markdown_queue(config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False)) -> None:
    """Transfer eligible legacy attachment jobs to the local delivery queue."""
    from oa_knowledge.markdown_queue import migrate_legacy_queue

    engine = require_engine(load_settings(config))
    try:
        typer.echo(json.dumps(migrate_legacy_queue(engine)))
    finally:
        engine.dispose()


@app.command("doctor")
def doctor(config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False)) -> None:
    checks = run_doctor(load_settings(config))
    for check in checks:
        typer.echo(f"{'OK' if check.ok else 'FAIL'} {check.name}: {check.detail}")
    if any(not c.ok and c.required for c in checks):
        raise typer.Exit(1)


@app.command("status")
def status(config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False)) -> None:
    settings = load_settings(config)
    engine = require_engine(settings, readonly=True)
    try:
        with Session(engine) as session:
            session.connection().exec_driver_sql("BEGIN")
            version = session.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            counts = {
                "items": session.scalar(select(func.count()).select_from(OAItem)),
                "files": session.scalar(select(func.count()).select_from(ArchivedFile)),
                "batches": session.scalar(select(func.count()).select_from(CollectionBatch)),
                "runs": session.scalar(select(func.count()).select_from(Run)),
                "reviews": session.scalar(select(func.count()).select_from(ReviewEntry).where(ReviewEntry.status == "pending")),
            }
    finally:
        engine.dispose()
    typer.echo(json.dumps({"schema": version, **counts}, ensure_ascii=False))


@app.command("capacity")
def capacity(
    target_items: int = typer.Option(500, "--target-items", min=1, max=100000),
    safety_factor: float = typer.Option(1.5, "--safety-factor", min=1, max=5),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    settings = load_settings(config)
    engine = require_engine(settings)
    engine.dispose()
    report = capacity_report(settings.database_path, settings.data_root, target_items, safety_factor)
    typer.echo(json.dumps(report.as_dict(), ensure_ascii=False))
    if not report.allowed:
        raise typer.Exit(1)


@app.command("scale-capacity")
def scale_capacity(
    target_items: int = typer.Option(500, "--target-items", min=1, max=100000),
    safety_factor: float = typer.Option(1.5, "--safety-factor", min=1, max=5),
    min_free_percent: float = typer.Option(10.0, "--min-free-percent", min=0, max=100),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Scale-500 gate: check disk capacity with percentage threshold and warnings."""
    settings = load_settings(config)
    engine = require_engine(settings)
    engine.dispose()
    report = scale_capacity_report(
        settings.database_path, settings.data_root, target_items, safety_factor, min_free_percent,
    )
    typer.echo(json.dumps(report.as_dict(), ensure_ascii=False))
    if not report.allowed:
        for w in report.warnings:
            typer.echo(f"WARNING: {w}", err=True)
        raise typer.Exit(1)


@app.command("audit")
def audit(config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False)) -> None:
    issues = audit_database(load_settings(config))
    if not issues:
        typer.echo("audit ok")
        return
    for issue in issues:
        typer.echo(f"{issue.code} id={issue.record_id}: {issue.detail}")
    raise typer.Exit(1)

@app.command("refresh-classification")
def refresh_classification(
    config: Path = typer.Option(Path("config.yaml"), "--config", exists=True, dir_okay=False),
    limit: int = typer.Option(25, min=1),
) -> None:
    """Process a bounded number of local classification refresh tasks."""
    from oa_knowledge.ops.classification_refresh import drain_classification_refresh

    drain_classification_refresh(config.resolve(), limit)


@app.command("audit-attachment-duplicates")
def audit_duplicates(config: Path = typer.Option(Path("config.yaml"), "--config", exists=True, dir_okay=False)) -> None:
    """Compare verified local attachment records and write a private report."""
    from oa_knowledge.ops.attachment_duplicates import audit_attachment_duplicates

    audit_attachment_duplicates(config)


@app.command("export-online-audit")
def export_audit(
    config: Path = typer.Option(Path("config.yaml"), "--config", exists=True, dir_okay=False),
    output_directory: Path | None = typer.Option(None, "--output-directory"),
) -> None:
    """Export previously collected audit evidence to local reports."""
    from oa_knowledge.ops.online_audit_report import export_online_audit_report

    export_online_audit_report(config, output_directory)
