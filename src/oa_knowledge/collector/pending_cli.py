from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import typer
from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.collector import BrowserSession, CollaborationDetailAdapter, LoginState
from oa_knowledge.collector.capture_support import _sanitize_operational_error, verified_attachment_resolver
from oa_knowledge.collector.pending import PENDING_LIST_PATH, PendingAdapter
from oa_knowledge.collector.pending_detail import extract_pending_detail_identifiers
from oa_knowledge.config import load_settings
from oa_knowledge.db.models import ItemOccurrence, OperationEvent, OperationJob, ReviewEntry
from oa_knowledge.ops.cli import require_engine
from oa_knowledge.pending_archive import persist_pending_capture
from oa_knowledge.pending_sync import apply_pending_identifiers, sync_pending_discovery
from oa_knowledge.resources import ResourceCoordinator

app = typer.Typer(help="Read-only Pending-list discovery")


@app.command("discover")
def pending_discover(
    limit: int = typer.Option(3, "--limit", min=1, max=500),
    max_pages: int = typer.Option(1, "--max-pages", min=1, max=50),
    headed: bool = typer.Option(False, "--headed"),
    notify_mode: str = typer.Option("normal", "--notify-mode", help="normal | baseline | disabled"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Read Pending-list titles and metadata; never opens item details."""
    settings = load_settings(config)
    engine = require_engine(settings)
    try:
        coordinator = ResourceCoordinator(engine)
        owner = f"pending-discovery:{uuid4().hex}"
        lease_id = coordinator.acquire("oa_browser", owner, ttl_seconds=180, uses_local_gpu=False)
        if lease_id is None:
            typer.echo("OA browser is busy", err=True)
            raise typer.Exit(2)
        try:
            with BrowserSession(settings, headed=headed) as browser:
                if browser.login_with_saved_credentials(30) != LoginState.AUTHENTICATED:
                    typer.echo("OA authentication required; rerun with --headed or run 'oa login'", err=True)
                    raise typer.Exit(3)
                assert browser.page
                adapter = PendingAdapter(browser.page, f"{browser.base_url}{PENDING_LIST_PATH}")
                discovery = adapter.discover_pages(
                    limit=limit,
                    max_pages=max_pages,
                    page_delay_seconds=settings.collector.list_page_delay_seconds,
                )
            with Session(engine) as session:
                complete_snapshot = (
                    discovery.source_total_count is not None
                    and len(discovery.items) >= discovery.source_total_count
                    and discovery.scanned_row_count >= discovery.source_total_count
                ) or (
                    discovery.source_total_pages is not None
                    and discovery.pages_scanned >= discovery.source_total_pages
                    and (
                        discovery.source_total_count is None
                        or len(discovery.items) >= discovery.source_total_count
                    )
                )
                result = sync_pending_discovery(
                    session,
                    list(discovery.items),
                    authoritative=complete_snapshot,
                    notification_mode=notify_mode,
                )
                session.commit()
            typer.echo(json.dumps({
                "created": result.created,
                "updated": result.updated,
                "unchanged": result.unchanged,
                "closed": result.closed,
                "reactivated": result.reactivated,
                "pages_scanned": discovery.pages_scanned,
                "query_count": discovery.query_count,
                "source_total_count": discovery.source_total_count,
            }, ensure_ascii=False))
        finally:
            coordinator.release(lease_id, owner)
    finally:
        engine.dispose()


@app.command("inspect-identities")
def pending_inspect_identities(
    limit: int = typer.Option(3, "--limit", min=1, max=500),
    headed: bool = typer.Option(False, "--headed"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Read identity metadata for discovered Pending rows; no body or attachments."""
    settings = load_settings(config)
    engine = require_engine(settings)
    try:
        with Session(engine) as session:
            targets = session.scalars(
                select(ItemOccurrence)
                .where(ItemOccurrence.channel == "pending")
                .order_by(ItemOccurrence.id)
                .limit(limit)
            ).all()
            target_rows = [(row.occurrence_key, row.affair_id_text) for row in targets if row.affair_id_text]

        coordinator = ResourceCoordinator(engine)
        owner = f"pending-identities:{uuid4().hex}"
        lease_id = coordinator.acquire("oa_browser", owner, ttl_seconds=300, uses_local_gpu=False)
        if lease_id is None:
            typer.echo("OA browser is busy", err=True)
            raise typer.Exit(2)
        inspected: list[tuple[str, object]] = []
        failed = 0
        try:
            with BrowserSession(settings, headed=headed) as browser:
                if browser.login_with_saved_credentials(30) != LoginState.AUTHENTICATED:
                    typer.echo("OA authentication required; rerun with --headed or run 'oa login'", err=True)
                    raise typer.Exit(3)
                assert browser.page
                for occurrence_key, affair_id in target_rows:
                    try:
                        browser.page.goto(
                            PendingAdapter.detail_url(browser.base_url, affair_id),
                            wait_until="domcontentloaded",
                        )
                        browser.page.wait_for_timeout(1500)
                        inspected.append((occurrence_key, extract_pending_detail_identifiers(browser.page)))
                    except Exception:
                        failed += 1
            with Session(engine) as session:
                for occurrence_key, identifiers in inspected:
                    apply_pending_identifiers(session, occurrence_key, identifiers)
                session.commit()
            typer.echo(json.dumps({"inspected": len(inspected), "failed": failed}, ensure_ascii=False))
        finally:
            coordinator.release(lease_id, owner)
    finally:
        engine.dispose()


@app.command("capture-all")
def pending_capture_all(
    limit: int = typer.Option(500, "--limit", min=1, max=500),
    headed: bool = typer.Option(False, "--headed"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Capture every current Pending item, including recipient-linked attachments."""
    settings = load_settings(config)
    engine = require_engine(settings)
    try:
        with Session(engine) as session:
            targets = session.scalars(
                select(ItemOccurrence).where(ItemOccurrence.channel == "pending")
                .order_by(ItemOccurrence.received_at.desc(), ItemOccurrence.id).limit(limit)
            ).all()
            target_rows = [(row.occurrence_key, row.affair_id_text, row.title) for row in targets if row.affair_id_text]
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
            job = OperationJob(
                job_key=f"pending-capture-{stamp}", job_type="pending_capture", status="running",
                idempotency_key=f"pending-capture-{stamp}",
                parameters_json=json.dumps({"limit": limit}, ensure_ascii=False),
                progress_total=len(target_rows), progress_current=0,
                lease_owner=f"pending-capture-cli:{stamp}",
                started_at=datetime.now(timezone.utc), heartbeat_at=datetime.now(timezone.utc),
            )
            session.add(job); session.commit(); job_id = job.id

        coordinator = ResourceCoordinator(engine)
        owner = f"pending-capture:{uuid4().hex}"
        lease_id = coordinator.acquire(
            "oa_browser", owner,
            ttl_seconds=max(600, len(target_rows) * settings.collector.attachment_total_timeout_seconds),
            uses_local_gpu=False,
        )
        if lease_id is None:
            with Session(engine) as session:
                job = session.get(OperationJob, job_id); assert job is not None
                job.status = "failed"; job.last_error_code = "oa_browser_busy"; job.finished_at = datetime.now(timezone.utc)
                session.commit()
            typer.echo("OA browser is busy", err=True)
            raise typer.Exit(2)

        failed = verified = 0
        try:
            with BrowserSession(settings, headed=headed) as browser:
                if browser.login_with_saved_credentials(30) != LoginState.AUTHENTICATED:
                    with Session(engine) as session:
                        job = session.get(OperationJob, job_id); assert job is not None
                        job.status = "auth_required"; job.last_error_code = "auth_required"; job.finished_at = datetime.now(timezone.utc)
                        session.commit()
                    typer.echo("OA authentication required; rerun with --headed or run 'oa login'", err=True)
                    raise typer.Exit(3)
                assert browser.page
                adapter = CollaborationDetailAdapter(
                    browser.page, attachment_resolver=verified_attachment_resolver(engine, settings.data_root),
                )
                for sequence, (occurrence_key, affair_id, title) in enumerate(target_rows, 1):
                    with Session(engine) as session:
                        job = session.get(OperationJob, job_id); assert job is not None
                        session.add(OperationEvent(
                            job_id=job_id, sequence=sequence * 2 - 1, event_type="item", status="running",
                            details_json=json.dumps({"title": title, "attachment_verified": 0, "attachment_total": 0}, ensure_ascii=False),
                        ))
                        job.heartbeat_at = datetime.now(timezone.utc); session.commit()
                    try:
                        capture = adapter.capture(
                            affair_id,
                            max_depth=settings.collector.max_attachment_depth,
                            total_timeout_seconds=settings.collector.attachment_total_timeout_seconds,
                            download_timeout_seconds=settings.collector.download_timeout_seconds,
                            direct_url=PendingAdapter.detail_url(browser.base_url, affair_id),
                        )
                        with Session(engine) as session:
                            result = persist_pending_capture(session, occurrence_key, capture, settings.data_root)
                            job = session.get(OperationJob, job_id); assert job is not None
                            job.progress_current = sequence; job.heartbeat_at = datetime.now(timezone.utc)
                            session.add(OperationEvent(
                                job_id=job_id, sequence=sequence * 2, event_type="item",
                                status="completed" if result.failed_attachment_count == 0 else "failed",
                                details_json=json.dumps({
                                    "title": title, "attachment_verified": result.verified_attachment_count,
                                    "attachment_total": result.source_attachment_count,
                                    "attachment_failed": result.failed_attachment_count,
                                }, ensure_ascii=False),
                            ))
                            session.commit()
                        verified += result.verified_attachment_count
                        failed += int(result.failed_attachment_count > 0)
                    except Exception as exc:
                        failed += 1
                        with Session(engine) as session:
                            job = session.get(OperationJob, job_id); assert job is not None
                            job.progress_current = sequence; job.heartbeat_at = datetime.now(timezone.utc)
                            session.add(OperationEvent(
                                job_id=job_id, sequence=sequence * 2, event_type="item", status="failed",
                                details_json=json.dumps({"title": title, "error_code": type(exc).__name__}, ensure_ascii=False),
                            ))
                            session.add(ReviewEntry(
                                kind="pending_capture_failed", container_key=occurrence_key,
                                details_json=json.dumps({"error": _sanitize_operational_error(exc)}, ensure_ascii=False),
                            ))
                            session.commit()
                    browser.page.wait_for_timeout(int(settings.collector.item_delay_seconds * 1000))
            with Session(engine) as session:
                job = session.get(OperationJob, job_id); assert job is not None
                job.status = "completed" if failed == 0 else "failed"
                job.last_error_code = None if failed == 0 else "item_failures"
                job.finished_at = datetime.now(timezone.utc); session.commit()
            typer.echo(json.dumps({"job_id": job_id, "processed": len(target_rows), "failed": failed, "attachments_verified": verified}, ensure_ascii=False))
        except typer.Exit:
            raise
        except Exception as exc:
            with Session(engine) as session:
                job = session.get(OperationJob, job_id)
                if job is not None and job.status in {"queued", "running"}:
                    job.status = "failed"
                    job.last_error_code = type(exc).__name__
                    job.finished_at = datetime.now(timezone.utc)
                    session.commit()
            raise
        finally:
            coordinator.release(lease_id, owner)
    finally:
        engine.dispose()
