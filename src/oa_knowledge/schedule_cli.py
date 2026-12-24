"""Entry points for scheduled OA scans and durable timer jobs."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import typer
from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.config import load_settings
from oa_knowledge.db.engine import create_readonly_engine, managed_engine
from oa_knowledge.db.migrate import upgrade_database
from oa_knowledge.db.models import Run
from oa_knowledge.scheduled_sync import (
    run_bootstrap_scan,
    run_hourly_scan,
    run_nightly_scan,
)

app = typer.Typer(help="Durable scheduled Pending/Done sync orchestration")


@app.command("bootstrap")
def schedule_bootstrap(
    headed: bool = typer.Option(False, "--headed"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """First-deploy seeding: discover Pending without notifying and sync the full Done manifest.

    Run this once before enabling the hourly/nightly timers so the existing
    backlog is archived and summarized but NOT pushed to Feishu (plan-0805-02 §1.2).
    """
    settings = load_settings(config)
    upgrade_database(settings.database_path)
    with managed_engine(settings) as engine:
        result = run_bootstrap_scan(engine, settings, headed=headed)
    typer.echo(json.dumps(result, ensure_ascii=False))


@app.command("hourly")
def schedule_hourly(
    headed: bool = typer.Option(False, "--headed"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Hourly working-hours scan: full Pending snapshot (notify) + Done known-boundary incremental."""
    settings = load_settings(config)
    upgrade_database(settings.database_path)
    with managed_engine(settings) as engine:
        result = run_hourly_scan(engine, settings, headed=headed)
    typer.echo(json.dumps(result, ensure_ascii=False))


@app.command("nightly")
def schedule_nightly(
    headed: bool = typer.Option(False, "--headed"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Nightly full sync: complete Done manifest, enqueue all pending downloads, recover stuck tasks."""
    settings = load_settings(config)
    upgrade_database(settings.database_path)
    with managed_engine(settings) as engine:
        result = run_nightly_scan(engine, settings, headed=headed)
    typer.echo(json.dumps(result, ensure_ascii=False))


@app.command("enqueue")
def schedule_enqueue(
    stage: str = typer.Argument(..., help="hourly 或 nightly"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
    timer: bool = typer.Option(False, "--timer", help="Deduplicate a scheduled slot across process restarts."),
) -> None:
    """只创建持久调度任务，由唯一 OA Worker 串行使用浏览器登录态。"""
    settings = load_settings(config)
    upgrade_database(settings.database_path)
    from oa_knowledge.web.schedule_views import trigger_schedule_run
    try:
        from oa_knowledge.supervisor import schedule_slot
        slot = schedule_slot(stage, datetime.now(ZoneInfo(settings.app.timezone))) if timer else None
        result = trigger_schedule_run(settings, stage, config_path=config, slot=slot)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="stage") from exc
    typer.echo(json.dumps(result, ensure_ascii=False))


@app.command("status")
def schedule_status(
    limit: int = typer.Option(10, "--limit", min=1, max=100),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Show recent scheduled run records from the ``runs`` table."""
    settings = load_settings(config)
    if not settings.database_path.exists():
        typer.echo("[]")
        return
    engine = create_readonly_engine(settings.database_path)
    try:
        with Session(engine) as session:
            rows = session.scalars(
                select(Run).where(Run.stage.in_(("scheduled_bootstrap", "scheduled_hourly", "scheduled_nightly")))
                .order_by(Run.id.desc()).limit(limit)
            ).all()
            typer.echo(json.dumps([{
                "run_key": r.run_key, "stage": r.stage, "status": r.status,
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "finished_at": r.finished_at.isoformat() if r.finished_at else None,
                "summary": json.loads(r.summary_json or "{}"),
            } for r in rows], ensure_ascii=False))
    finally:
        engine.dispose()
