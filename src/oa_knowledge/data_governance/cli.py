from __future__ import annotations

import json
from pathlib import Path

import typer

from oa_knowledge.config import load_settings
from dataclasses import asdict
from oa_knowledge.ops.cli import require_engine

app = typer.Typer(help="本地数据预检、隔离、恢复与清除")


@app.command("status")
def data_status(
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """查看清理运行汇总；不输出候选文件名或 OA 内容。"""
    from oa_knowledge.web.data_governance_views import data_governance_view
    settings = load_settings(config)
    engine = require_engine(settings)
    engine.dispose()
    typer.echo(json.dumps(data_governance_view(settings), ensure_ascii=False))


@app.command("plan")
def data_plan(
    categories: str = typer.Option(
        "browser_cache,runtime_reports,expired_backups,sent_pending_orphans",
        "--categories",
    ),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """只读扫描并持久化清理候选；不会移动或删除文件。"""
    from oa_knowledge.data_governance.service import build_cleanup_plan
    settings = load_settings(config)
    engine = require_engine(settings)
    try:
        selected = {value.strip() for value in categories.split(",") if value.strip()}
        result = build_cleanup_plan(settings, engine, categories=selected)
        typer.echo(json.dumps(asdict(result), ensure_ascii=False))
    finally:
        engine.dispose()


@app.command("quarantine")
def data_quarantine(
    run_id: int,
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """按预检清单把文件原子移动到同盘隔离区。"""
    from oa_knowledge.data_governance.quarantine import quarantine_run
    settings = load_settings(config)
    engine = require_engine(settings)
    try:
        typer.echo(json.dumps(asdict(quarantine_run(settings, engine, run_id)), ensure_ascii=False))
    finally:
        engine.dispose()


@app.command("restore")
def data_restore(
    run_id: int,
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """恢复一个隔离运行；绝不覆盖已重建的目标文件。"""
    from oa_knowledge.data_governance.quarantine import restore_run
    settings = load_settings(config)
    engine = require_engine(settings)
    try:
        typer.echo(json.dumps(asdict(restore_run(settings, engine, run_id)), ensure_ascii=False))
    finally:
        engine.dispose()


@app.command("purge")
def data_purge(
    run_id: int,
    confirmation: str = typer.Option(..., "--confirmation"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """隔离期满后以精确确认串永久清除隔离文件。"""
    from oa_knowledge.data_governance.quarantine import purge_run
    settings = load_settings(config)
    engine = require_engine(settings)
    try:
        result = purge_run(settings, engine, run_id, confirmation=confirmation)
        typer.echo(json.dumps(asdict(result), ensure_ascii=False))
    finally:
        engine.dispose()
