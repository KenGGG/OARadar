"""Commands for local notification status, connectivity checks and retries."""
from __future__ import annotations

import json
from pathlib import Path

import typer
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from oa_knowledge.config import load_settings, validate_feishu_runtime_config
from oa_knowledge.db.engine import create_db_engine, create_readonly_engine
from oa_knowledge.db.migrate import upgrade_database

app = typer.Typer(help="Feishu delivery lifecycle and operational controls")


@app.command("test-feishu")
def notifications_test_feishu(
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Send the synthetic connectivity-test card (no real OA data).

    Exits non-zero when Feishu is not ready or the send fails.
    """
    settings = load_settings(config)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    try:
        state = validate_feishu_runtime_config(settings)
        if state != "ready":
            typer.echo(f"feishu not ready: {state}", err=True)
            raise typer.Exit(1)
        from oa_knowledge.notifications.feishu_service import FeishuService
        result = FeishuService(settings).send_test()
        typer.echo(json.dumps({
            "status": result.status,
            "retryable": result.retryable,
            "error_code": result.error_code,
        }, ensure_ascii=False))
        if result.status != "sent":
            raise typer.Exit(1)
    finally:
        engine.dispose()


@app.command("status")
def notifications_status(
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Show Feishu delivery health: recent send/fail times, status counts, latest error."""
    from oa_knowledge.db.models import NotificationDelivery

    settings = load_settings(config)
    latest_sent = latest_error = None
    counts = {}
    if settings.database_path.exists():
        engine = create_readonly_engine(settings.database_path)
        try:
            with Session(engine) as session:
                latest_sent = session.scalar(
                    select(NotificationDelivery.sent_at)
                    .where(NotificationDelivery.status == "sent")
                    .order_by(NotificationDelivery.sent_at.desc()).limit(1)
                )
                latest_error = session.scalar(
                    select(NotificationDelivery)
                    .where(NotificationDelivery.error_code.is_not(None))
                    .order_by(NotificationDelivery.updated_at.desc()).limit(1)
                )
                counts = dict(session.execute(
                    select(NotificationDelivery.status, func.count())
                    .group_by(NotificationDelivery.status)
                ).all())
        finally:
            engine.dispose()
    state = validate_feishu_runtime_config(settings)
    typer.echo(json.dumps({
        "feishu_state": state,
        "last_success_at": latest_sent.isoformat() if latest_sent else None,
        "last_error_code": latest_error.error_code if latest_error else None,
        "last_error_at": latest_error.updated_at.isoformat() if latest_error else None,
        "counts": counts,
    }, ensure_ascii=False))


@app.command("retry")
def notifications_retry(
    delivery_id: int = typer.Argument(..., help="NotificationDelivery id to re-send"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Re-send a parked pending_summary delivery by id (manual retry)."""
    settings = load_settings(config)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    try:
        from oa_knowledge.notifications.feishu_service import retry_pending_summary_delivery
        result = retry_pending_summary_delivery(engine, settings, delivery_id)
        typer.echo(json.dumps({
            "status": result.status,
            "retryable": result.retryable,
            "error_code": result.error_code,
        }, ensure_ascii=False))
        if result.status != "sent":
            raise typer.Exit(1)
    finally:
        engine.dispose()
