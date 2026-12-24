from __future__ import annotations

import json
from pathlib import Path

import typer

from oa_knowledge.config import load_settings
from datetime import datetime
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from oa_knowledge.ops.cli import require_engine

app = typer.Typer(help="Stage 3 document parsing pipeline")


@app.command("file")
def parse_file_cmd(
    file_id: int = typer.Argument(..., help="File ID to parse"),
    engine: str | None = typer.Option(None, "--engine", help="Force parser engine (markitdown/mineru)"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Parse a single verified file."""
    settings = load_settings(config)
    engine_obj = require_engine(settings)
    try:
        from oa_knowledge.pipeline import ParsePipeline

        pipeline = ParsePipeline(settings, engine_obj)
        job_id = pipeline.enqueue(file_id, engine=engine)
        if job_id is None:
            typer.echo(f"file_id={file_id}: no verified file or enqueue failed", err=True)
            raise typer.Exit(1)
        result = pipeline.run(job_id)
        typer.echo(json.dumps({
            "job_id": job_id,
            "engine": result.engine,
            "output": str(result.output_path),
            "quality_score": result.quality_score,
            "warnings": result.warnings,
            "text_length": result.text_length,
        }, ensure_ascii=False))
    finally:
        engine_obj.dispose()


@app.command("pending")
def parse_pending(
    limit: int = typer.Option(50, "--limit", min=1, max=500, help="Max jobs to process"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Process all queued parse jobs."""
    settings = load_settings(config)
    engine_obj = require_engine(settings)
    try:
        from oa_knowledge.pipeline import ParsePipeline

        pipeline = ParsePipeline(settings, engine_obj)
        summary = pipeline.run_all_pending(limit=limit)
        typer.echo(json.dumps(summary, ensure_ascii=False))
        if summary["failed"] > 0:
            raise typer.Exit(1)
    finally:
        engine_obj.dispose()


@app.command("tasks")
def parse_tasks(
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Extract tasks from classified items."""
    settings = load_settings(config)
    engine_obj = require_engine(settings)
    try:
        from oa_knowledge.digest.tasks import TaskExtractor

        extractor = TaskExtractor(settings, engine_obj)
        summary = extractor.extract_all_pending(limit=50)
        typer.echo(json.dumps(summary, ensure_ascii=False))
    finally:
        engine_obj.dispose()


@app.command("digest")
def parse_digest(
    date_str: str = typer.Option("today", "--date", help="Date for digest (YYYY-MM-DD or 'today')"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Generate a local daily digest preview."""
    settings = load_settings(config)
    engine_obj = require_engine(settings)
    try:
        if date_str == "today":
            date_str = datetime.now().strftime("%Y-%m-%d")

        with Session(engine_obj) as session:
            from oa_knowledge.db.models import Task as TaskModel

            total = session.scalar(select(func.count()).select_from(TaskModel)) or 0
            candidates = session.scalar(
                select(func.count()).select_from(TaskModel).where(TaskModel.status == "candidate")
            ) or 0
            confirmed = session.scalar(
                select(func.count()).select_from(TaskModel).where(TaskModel.status == "confirmed")
            ) or 0

        typer.echo(json.dumps({
            "date": date_str,
            "total_tasks": total,
            "candidates": candidates,
            "confirmed": confirmed,
            "preview": f"OA 每日摘要｜{date_str}\n总计 {total} 项任务，{candidates} 候选，{confirmed} 已确认",
        }, ensure_ascii=False))
    finally:
        engine_obj.dispose()
