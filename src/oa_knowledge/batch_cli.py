"""Historical batch and backfill command groups."""
from __future__ import annotations
import json
import logging
from oa_knowledge.platform_lock import lock_exclusive
import signal
from threading import Event, Thread
from time import monotonic
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from uuid import uuid4
import typer
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from oa_knowledge.batches import BatchPlan, apply_business_exclusions, apply_discovery, batch_dict, cancel_batch, freeze_batch, get_batch, pause_batch, plan_batch, recover_interrupted_items, resume_batch, retry_batch_item, retry_failed_items, reuse_verified_items, validate_batch
from oa_knowledge.backfill import next_month_remainder, shrink_latest
from oa_knowledge.collector import BrowserSession, CollaborationDetailAdapter, DoneAdapter, LoginState
from oa_knowledge.constants import BatchStatus, LEASE_TTL
from oa_knowledge.detail_archive import archive_collaboration_detail
from oa_knowledge.db.models import BatchItem, CollectionBatch, ExclusionPolicy, OperationJob, Run
from oa_knowledge.collector.capture_support import _sanitize_operational_error, verified_attachment_resolver
from oa_knowledge.ops.cli import require_engine
from oa_knowledge.source_roles import MARKDOWN_SOURCE_ROLES
from oa_knowledge.config import load_settings as settings_option

batch_app = typer.Typer(help="Immutable historical collection batch planning")
backfill_app = typer.Typer(help="Stage 2A-7 gated historical backfill")


@batch_app.command("plan")
def batch_plan(
    from_date: str = typer.Option(..., "--from", help="Inclusive local date (YYYY-MM-DD)"),
    to_date: str = typer.Option(..., "--to", help="Inclusive local date (YYYY-MM-DD)"),
    source: str = typer.Option("done", "--source"),
    window_field: str = typer.Option("completed_at", "--window-field"),
    max_items: int = typer.Option(20, "--max-items", min=1, max=500),
    notes: str | None = typer.Option(None, "--notes"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    settings = settings_option(config)
    try:
        start_date = date.fromisoformat(from_date)
        end_date = date.fromisoformat(to_date)
        zone = ZoneInfo(settings.app.timezone)
        start = datetime.combine(start_date, time.min, zone)
        end = datetime.combine(end_date + timedelta(days=1), time.min, zone)
        with Session(require_engine(settings)) as session:
            batch, created = plan_batch(session, BatchPlan(source, start, end, window_field, max_items, notes))
            session.commit()
            payload = batch_dict(batch)
            payload["created"] = created
            typer.echo(json.dumps(payload, ensure_ascii=False))
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc


@batch_app.command("show")
def batch_show(
    identifier: str,
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    settings = settings_option(config)
    try:
        with Session(require_engine(settings)) as session:
            typer.echo(json.dumps(batch_dict(get_batch(session, identifier)), ensure_ascii=False))
    except LookupError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@batch_app.command("freeze")
def batch_freeze(
    identifier: str,
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    settings = settings_option(config)
    try:
        with Session(require_engine(settings)) as session:
            batch = freeze_batch(session, identifier)
            session.commit()
            typer.echo(json.dumps(batch_dict(batch), ensure_ascii=False))
    except (LookupError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@batch_app.command("cancel")
def batch_cancel(
    identifier: str,
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    settings = settings_option(config)
    try:
        with Session(require_engine(settings)) as session:
            batch = cancel_batch(session, identifier)
            session.commit()
            typer.echo(json.dumps(batch_dict(batch), ensure_ascii=False))
    except (LookupError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@batch_app.command("discover")
def batch_discover(
    identifier: str,
    headed: bool = typer.Option(False, "--headed"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    settings = settings_option(config)
    engine = require_engine(settings)
    lock_path = settings.runtime_root / "discovery.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    discovery_lock = lock_path.open("a+")
    try:
        lock_exclusive(discovery_lock.fileno())
    except BlockingIOError:
        discovery_lock.close()
        typer.echo("another discovery process is already running", err=True)
        raise typer.Exit(2)
    with Session(engine) as session:
        try:
            batch = get_batch(session, identifier)
            if batch.frozen_at is None:
                raise ValueError("batch must be frozen before discovery")
            if batch.status in {BatchStatus.READY, BatchStatus.RUNNING, BatchStatus.PAUSED, BatchStatus.COMPLETED}:
                typer.echo(json.dumps(batch_dict(batch), ensure_ascii=False))
                discovery_lock.close()
                return
            limit = batch.planned_limit
            window_field = batch.window_field
            window_start = batch.window_start.replace(tzinfo=None) if batch.window_start else None
            window_end = batch.window_end.replace(tzinfo=None) if batch.window_end else None
        except (LookupError, ValueError) as exc:
            discovery_lock.close()
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from exc
    previous_alarm_handler = signal.getsignal(signal.SIGALRM)
    signal.signal(signal.SIGALRM, lambda _signum, _frame: (_ for _ in ()).throw(TimeoutError("discovery hard timeout exceeded")))
    signal.alarm(1800)
    try:
        with BrowserSession(settings, headed=headed) as browser:
            state = browser.login_with_saved_credentials(30)
            if state != LoginState.AUTHENTICATED:
                typer.echo("OA authentication required; rerun with --headed or run 'oa login'", err=True)
                raise typer.Exit(3)
            assert browser.page
            done_url = f"{browser.base_url}{settings.browser.done_list_path}"
            def in_window(item) -> bool:
                value = item.completed_at if window_field == "completed_at" else item.created_at
                return bool(value and (window_start is None or value >= window_start) and (window_end is None or value < window_end))

            max_pages = min(30, max(20, (limit + 19) // 20 + 5))
            discovery = DoneAdapter(browser.page, done_url).discover_pages(
                limit, accept=in_window, max_pages=max_pages,
                page_delay_seconds=settings.collector.list_page_delay_seconds,
                deal_time_start=window_start,
                deal_time_end=window_end,
            )
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous_alarm_handler)
        discovery_lock.close()
    try:
        with Session(engine) as session:
            batch = apply_discovery(session, get_batch(session, identifier), discovery.items)
            batch.source_total_count = discovery.source_total_count
            batch.source_total_pages = discovery.source_total_pages
            batch.pages_scanned = discovery.pages_scanned
            batch.query_count = discovery.query_count
            batch.scanned_row_count = discovery.scanned_row_count
            session.commit()
            typer.echo(json.dumps(batch_dict(batch), ensure_ascii=False))
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@batch_app.command("archive-samples")
def batch_archive_samples(
    identifier: str,
    max_items: int = typer.Option(3, "--max-items", min=1, max=3),
    headed: bool = typer.Option(False, "--headed"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Archive at most three ordinary collaboration samples (stage 2A-2)."""
    settings = settings_option(config)
    engine = require_engine(settings)
    with Session(engine) as session:
        batch = get_batch(session, identifier)
        if batch.status not in {BatchStatus.READY, BatchStatus.RUNNING}:
            typer.echo("batch must be ready or running", err=True)
            raise typer.Exit(1)
        candidates = session.scalars(
            select(BatchItem)
            .where(BatchItem.batch_id == batch.id, BatchItem.archive_status == "pending")
            .order_by(BatchItem.ordinal)
            .limit(max_items)
        ).all()
        if not candidates:
            typer.echo(json.dumps(batch_dict(batch), ensure_ascii=False))
            return
        work = [(candidate.id, candidate.workitem_id_text) for candidate in candidates]

    results: list[dict[str, object]] = []
    with BrowserSession(settings, headed=headed) as browser:
        state = browser.login_with_saved_credentials(30)
        if state != LoginState.AUTHENTICATED:
            typer.echo("OA authentication required", err=True)
            raise typer.Exit(3)
        assert browser.page
        done_url = f"{browser.base_url}{settings.browser.done_list_path}"
        DoneAdapter(browser.page, done_url).open_list()
        adapter = CollaborationDetailAdapter(browser.page)
        for item_id, workitem_id in work:
            try:
                capture = adapter.capture(workitem_id)
                with Session(engine) as session:
                    item = session.get(BatchItem, item_id)
                    assert item is not None
                    manifest = archive_collaboration_detail(session, item, capture, settings.data_root)
                    batch = session.get(CollectionBatch, item.batch_id)
                    assert batch is not None
                    batch.status = BatchStatus.RUNNING
                    batch.archived_count = session.scalar(
                        select(func.count()).select_from(BatchItem).where(
                            BatchItem.batch_id == batch.id, BatchItem.archive_status == "archived"
                        )
                    ) or 0
                    session.commit()
                results.append({"workitem_id": workitem_id, "status": "archived", "files": sum(len(c.files) for c in manifest.containers), "attachments": len(capture.attachments)})
            except Exception as exc:
                with Session(engine) as session:
                    item = session.get(BatchItem, item_id)
                    if item is not None:
                        item.archive_status = "collect_failed"
                        item.retry_count += 1
                        item.last_error = f"{type(exc).__name__}: {exc}"[:1000]
                        session.commit()
                results.append({"workitem_id": workitem_id, "status": "collect_failed", "error": type(exc).__name__})
    typer.echo(json.dumps(results, ensure_ascii=False))
    if any(result["status"] != "archived" for result in results):
        raise typer.Exit(2)


@batch_app.command("archive-related")
def batch_archive_related(
    identifier: str,
    ordinal: int = typer.Option(..., "--ordinal", min=1),
    max_depth: int = typer.Option(10, "--max-depth", min=10, max=10),
    headed: bool = typer.Option(False, "--headed"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Re-capture one archived sample and follow every association up to depth 10."""
    settings = settings_option(config)
    engine = require_engine(settings)
    with Session(engine) as session:
        batch = get_batch(session, identifier)
        item = session.scalar(select(BatchItem).where(BatchItem.batch_id == batch.id, BatchItem.ordinal == ordinal))
        if item is None:
            typer.echo("batch item ordinal not found", err=True)
            raise typer.Exit(1)
        item_id, workitem_id = item.id, item.workitem_id_text
    try:
        with BrowserSession(settings, headed=headed) as browser:
            if browser.login_with_saved_credentials(30) != LoginState.AUTHENTICATED:
                raise RuntimeError("OA authentication required")
            assert browser.page
            DoneAdapter(browser.page, f"{browser.base_url}{settings.browser.done_list_path}").open_list()
            capture = CollaborationDetailAdapter(browser.page).capture(
                workitem_id, max_depth=max_depth,
                total_timeout_seconds=settings.collector.attachment_total_timeout_seconds,
                download_timeout_seconds=settings.collector.download_timeout_seconds,
            )
        with Session(engine) as session:
            item = session.get(BatchItem, item_id)
            assert item is not None
            manifest = archive_collaboration_detail(session, item, capture, settings.data_root)
            batch = session.get(CollectionBatch, item.batch_id)
            assert batch is not None
            batch.status = BatchStatus.RUNNING
            batch.archived_count = session.scalar(
                select(func.count()).select_from(BatchItem).where(
                    BatchItem.batch_id == batch.id, BatchItem.archive_status == "archived"
                )
            ) or 0
            session.commit()
        payload = {
            "workitem_id": workitem_id,
            "containers": len(manifest.containers),
            "max_depth": max(container.depth for container in manifest.containers),
            "files": sum(len(container.files) for container in manifest.containers),
            "verified_attachments": sum(
                1 for container in manifest.containers for file in container.files
                if file.file_role in MARKDOWN_SOURCE_ROLES and file.download_status == "verified"
            ),
            "depth_limit_reached": manifest.depth_limit_reached,
        }
        typer.echo(json.dumps(payload, ensure_ascii=False))
    except Exception as exc:
        with Session(engine) as session:
            item = session.get(BatchItem, item_id)
            if item is not None:
                item.retry_count += 1
                item.last_error = f"{type(exc).__name__}: {exc}"[:1000]
                session.commit()
        typer.echo(f"related archive failed: {type(exc).__name__}", err=True)
        raise typer.Exit(2) from exc


@batch_app.command("pause")
def batch_pause(
    identifier: str,
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    engine = require_engine(settings_option(config))
    try:
        with Session(engine) as session:
            batch = pause_batch(session, identifier)
            session.commit()
            typer.echo(json.dumps(batch_dict(batch), ensure_ascii=False))
    except (LookupError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@batch_app.command("resume")
def batch_resume(
    identifier: str,
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    engine = require_engine(settings_option(config))
    try:
        with Session(engine) as session:
            batch = resume_batch(session, identifier)
            session.commit()
            typer.echo(json.dumps(batch_dict(batch), ensure_ascii=False))
    except (LookupError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@batch_app.command("retry-item")
def batch_retry_item(
    identifier: str,
    ordinal: int = typer.Option(..., "--ordinal", min=1),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    engine = require_engine(settings_option(config))
    try:
        with Session(engine) as session:
            item = retry_batch_item(session, identifier, ordinal)
            session.commit()
            typer.echo(json.dumps({"ordinal": item.ordinal, "archive_status": item.archive_status}, ensure_ascii=False))
    except (LookupError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@batch_app.command("retry-failed")
def batch_retry_failed(
    identifier: str,
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    engine = require_engine(settings_option(config))
    try:
        with Session(engine) as session:
            count = retry_failed_items(session, identifier)
            session.commit()
            typer.echo(json.dumps({"retried": count}, ensure_ascii=False))
    except (LookupError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@batch_app.command("validate")
def batch_validate(
    identifier: str,
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Reconcile a batch: OA query count = manifest dedup count = archived + skipped + unresolved."""
    settings = settings_option(config)
    engine = require_engine(settings)
    try:
        with Session(engine) as session:
            report = validate_batch(session, identifier)
            payload = {
                "batch_key": report.batch_key,
                "discovered": report.discovered,
                "archived": report.archived,
                "failed": report.failed,
                "skipped": report.skipped,
                "reviewed": report.reviewed,
                "unresolved": report.unresolved,
                "reconciled": report.reconciled,
                "query_count": report.query_count,
                "source_match": report.source_match,
                "status": report.status,
            }
            typer.echo(json.dumps(payload, ensure_ascii=False))
            if not report.reconciled:
                raise typer.Exit(1)
            if not report.source_match:
                raise typer.Exit(2)
    except (LookupError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@backfill_app.command("next")
def backfill_next(
    from_date: str = typer.Option("2019-01-01", "--from", help="Oldest inclusive completion date"),
    to_date: str = typer.Option("2026-01-01", "--to", help="Newest exclusive completion date"),
    headed: bool = typer.Option(False, "--headed"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Discover and freeze only the next gated month/half-month/week window."""
    settings = settings_option(config)
    engine = require_engine(settings)
    try:
        range_start, range_end = date.fromisoformat(from_date), date.fromisoformat(to_date)
        if range_start >= range_end:
            raise ValueError("backfill --from must be earlier than --to")
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc

    with Session(engine) as session:
        backfill_batches = session.scalars(
            select(CollectionBatch).where(CollectionBatch.notes.like("backfill:v1%"))
            .order_by(CollectionBatch.window_start.desc())
        ).all()
        active = next((batch for batch in backfill_batches if batch.status != BatchStatus.COMPLETED), None)
        if active is not None:
            typer.echo(json.dumps({"created": False, "reason": "current_batch_not_completed", "batch": batch_dict(active)}, ensure_ascii=False))
            raise typer.Exit(1)
        cursor_end = min(
            (batch.window_start.date() for batch in backfill_batches if batch.window_start),
            default=range_end,
        )
    window = next_month_remainder(range_start, cursor_end)
    if window is None:
        typer.echo(json.dumps({"status": "complete", "cursor": cursor_end.isoformat()}, ensure_ascii=False))
        return

    zone = ZoneInfo(settings.app.timezone)
    with BrowserSession(settings, headed=headed) as browser:
        if browser.login_with_saved_credentials(30) != LoginState.AUTHENTICATED:
            typer.echo("OA authentication required", err=True)
            raise typer.Exit(3)
        assert browser.page
        adapter = DoneAdapter(browser.page, f"{browser.base_url}{settings.browser.done_list_path}")
        while True:
            start = datetime.combine(window.start, time.min)
            end = datetime.combine(window.end, time.min)
            discovery = adapter.discover_pages(
                501, max_pages=500,
                page_delay_seconds=settings.collector.list_page_delay_seconds,
                deal_time_start=start, deal_time_end=end,
            )
            if len(discovery.items) <= 500:
                break
            window = shrink_latest(window)

    with Session(engine) as session:
        start_aware = datetime.combine(window.start, time.min, zone)
        end_aware = datetime.combine(window.end, time.min, zone)
        notes = f"backfill:v1;granularity={window.granularity};range={from_date}:{to_date}"
        batch, created = plan_batch(session, BatchPlan(
            "done", start_aware, end_aware, "completed_at", max(1, len(discovery.items)), notes,
        ))
        if not created:
            typer.echo(json.dumps({"created": False, "batch": batch_dict(batch)}, ensure_ascii=False))
            return
        freeze_batch(session, batch.batch_key)
        batch = apply_discovery(session, batch, discovery.items)
        batch.source_total_count = discovery.source_total_count
        batch.source_total_pages = discovery.source_total_pages
        batch.pages_scanned = discovery.pages_scanned
        batch.query_count = discovery.query_count
        batch.scanned_row_count = discovery.scanned_row_count
        apply_business_exclusions(session, batch.id, settings.collector.excluded_title_patterns)
        from oa_knowledge.web.status import _apply_policy_to_pending
        for policy in session.scalars(select(ExclusionPolicy).where(ExclusionPolicy.enabled.is_(True))).all():
            _apply_policy_to_pending(session, policy)
        if batch.discovered_count == 0:
            batch.status = BatchStatus.COMPLETED
            batch.finished_at = datetime.now(timezone.utc)
        session.commit()
        typer.echo(json.dumps({
            "created": True, "granularity": window.granularity,
            "window": {"start": window.start.isoformat(), "end": window.end.isoformat()},
            "batch": batch_dict(batch),
        }, ensure_ascii=False))


@backfill_app.command("start")
def backfill_start(
    from_date: str = typer.Option("2019-01-01", "--from"),
    to_date: str = typer.Option("2026-01-01", "--to"),
    chunk_size: int = typer.Option(20, "--chunk-size", min=1, max=20),
    time_budget_seconds: int = typer.Option(1800, "--time-budget-seconds", min=60, max=1800),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Queue a restart-safe campaign that completes every gated historical window."""
    from oa_knowledge.web.status import start_backfill_campaign

    try:
        payload = start_backfill_campaign(
            settings_option(config), from_date, to_date, chunk_size, time_budget_seconds,
        )
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc
    typer.echo(json.dumps(payload, ensure_ascii=False))


@batch_app.command("run")
def batch_run(
    identifier: str,
    max_items: int = typer.Option(20, "--max-items", min=1, max=100),
    time_budget_seconds: int = typer.Option(900, "--time-budget-seconds", min=10, max=3600),
    headed: bool = typer.Option(False, "--headed"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
    operation_job_id: int | None = typer.Option(None, "--operation-job-id", hidden=True),
) -> None:
    """Run or continue a bounded Pilot-20 batch, committing after every item."""
    settings = settings_option(config)
    engine = require_engine(settings)
    run_key = f"pilot20-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{uuid4().hex[:8]}"
    with Session(engine) as session:
        for stale_run in session.scalars(select(Run).where(Run.status == "running")).all():
            stale_run.status = "interrupted"
            stale_run.finished_at = datetime.now(timezone.utc)
            stale_run.summary_json = json.dumps({"recovered_by": run_key})
        batch = get_batch(session, identifier)
        if batch.status == BatchStatus.PAUSED:
            typer.echo("batch is paused; run 'oa batch resume' first", err=True)
            raise typer.Exit(1)
        if batch.status == BatchStatus.READY:
            batch.status = BatchStatus.RUNNING
        elif batch.status not in {BatchStatus.RUNNING, BatchStatus.FAILED}:
            typer.echo(f"batch cannot run from status: {batch.status}", err=True)
            raise typer.Exit(1)
        if batch.status == BatchStatus.FAILED:
            batch.status = BatchStatus.RUNNING
        excluded = apply_business_exclusions(session, batch.id, settings.collector.excluded_title_patterns)
        reused = reuse_verified_items(session, batch.id)
        recover_interrupted_items(session, batch.id)
        run = Run(run_key=run_key, stage="2A-4", status="running")
        session.add(run)
        session.commit()
        batch_id, run_id = batch.id, run.id
        batch_window_start = batch.window_start.replace(tzinfo=None) if batch.window_start else None
        batch_window_end = batch.window_end.replace(tzinfo=None) if batch.window_end else None

    deadline = monotonic() + time_budget_seconds
    processed = 0
    outcome = "paused"
    interruption_error: str | None = None
    heartbeat_stop = Event()
    heartbeat_thread: Thread | None = None
    if operation_job_id is not None:
        heartbeat_thread = Thread(
            target=_operation_heartbeat_loop,
            args=(engine, operation_job_id, heartbeat_stop),
            daemon=True,
            name=f"operation-heartbeat-{operation_job_id}",
        )
        heartbeat_thread.start()
    try:
        with BrowserSession(settings, headed=headed) as browser:
            if browser.login_with_saved_credentials(30) != LoginState.AUTHENTICATED:
                outcome = "auth_required"
                raise RuntimeError("OA authentication required")
            assert browser.page
            list_adapter = DoneAdapter(browser.page, f"{browser.base_url}{settings.browser.done_list_path}")
            list_frame = list_adapter.open_list()
            if batch_window_start is not None and batch_window_end is not None:
                list_adapter.apply_deal_time_filter(list_frame, batch_window_start, batch_window_end)
            adapter = CollaborationDetailAdapter(
                browser.page,
                attachment_resolver=verified_attachment_resolver(engine, settings.data_root),
            )
            current_list_page = 1
            while processed < max_items and monotonic() < deadline:
                item_failed = False
                with Session(engine) as session:
                    batch = session.get(CollectionBatch, batch_id)
                    assert batch is not None
                    if batch.status == BatchStatus.PAUSED:
                        outcome = "paused"
                        break
                    item = session.scalar(
                        select(BatchItem).where(
                            BatchItem.batch_id == batch_id, BatchItem.archive_status == "pending"
                        ).order_by(BatchItem.ordinal).limit(1)
                    )
                    if item is None:
                        outcome = "drained"
                        break
                    item.archive_status = "archiving"
                    item_id, workitem_id, list_page = item.id, item.workitem_id_text, item.list_page or 1
                    session.commit()
                try:
                    if list_page != current_list_page:
                        list_adapter.navigate_to_page(list_page, settings.collector.list_page_delay_seconds)
                        current_list_page = list_page
                    capture = adapter.capture(
                        workitem_id, max_depth=10,
                        total_timeout_seconds=settings.collector.attachment_total_timeout_seconds,
                        download_timeout_seconds=settings.collector.download_timeout_seconds,
                    )
                    with Session(engine) as session:
                        item = session.get(BatchItem, item_id)
                        assert item is not None
                        archive_collaboration_detail(session, item, capture, settings.data_root)
                        if item.archive_status == "download_failed":
                            terminal_attachment_failure = any(
                                attachment.download_status == "known_download_failed"
                                for attachment in capture.attachments
                            ) or any(
                                attachment.download_status == "known_download_failed"
                                for container in capture.related_containers
                                for attachment in container.attachments
                            )
                            item.retry_count = max(item.retry_count + 1, 2 if terminal_attachment_failure else 1)
                            item.last_error = "attachment_verification_failed"
                            item_failed = True
                            outcome = "item_failed"
                        session.commit()
                except Exception as exc:
                    with Session(engine) as session:
                        item = session.get(BatchItem, item_id)
                        if item is not None:
                            item.archive_status = "collect_failed"
                            item.retry_count += 1
                            item.last_error = _sanitize_operational_error(exc)
                            session.commit()
                    item_failed = True
                    outcome = "item_failed"
                processed += 1
                if operation_job_id is not None:
                    with Session(engine) as session:
                        operation_job = session.get(OperationJob, operation_job_id)
                        if operation_job is not None:
                            now = datetime.now(timezone.utc)
                            if operation_job.job_type != "backfill_campaign":
                                operation_job.progress_current = processed
                            operation_job.heartbeat_at = now
                            operation_job.lease_expires_at = now + LEASE_TTL
                            session.commit()
                if item_failed:
                    break
                browser.page.wait_for_timeout(int(settings.collector.item_delay_seconds * 1000))
            if monotonic() >= deadline:
                outcome = "budget_exhausted"
    except Exception as exc:
        interruption_error = f"{type(exc).__name__}: {exc}"[:1000]
        if outcome != "auth_required":
            outcome = "interrupted"
    finally:
        heartbeat_stop.set()
        if heartbeat_thread is not None:
            heartbeat_thread.join(timeout=2)
        with Session(engine) as session:
            batch = session.get(CollectionBatch, batch_id)
            run = session.get(Run, run_id)
            assert batch is not None and run is not None
            batch.archived_count = session.scalar(select(func.count()).select_from(BatchItem).where(BatchItem.batch_id == batch_id, BatchItem.archive_status == "archived")) or 0
            active_failed = session.scalar(select(func.count()).select_from(BatchItem).where(BatchItem.batch_id == batch_id, BatchItem.archive_status.in_({"collect_failed", "download_failed"}))) or 0
            review_required = session.scalar(select(func.count()).select_from(BatchItem).where(BatchItem.batch_id == batch_id, BatchItem.archive_status == "review_required")) or 0
            batch.failed_count = active_failed + review_required
            batch.skipped_count = session.scalar(select(func.count()).select_from(BatchItem).where(BatchItem.batch_id == batch_id, BatchItem.archive_status == "confirmed_skip")) or 0
            pending = session.scalar(select(func.count()).select_from(BatchItem).where(BatchItem.batch_id == batch_id, BatchItem.archive_status.in_({"pending", "archiving"}))) or 0
            if batch.archived_count + batch.skipped_count + review_required == batch.discovered_count:
                batch.status = BatchStatus.COMPLETED
                batch.finished_at = datetime.now(timezone.utc)
                outcome = "completed_with_issues" if review_required else "completed"
            else:
                batch.status = BatchStatus.PAUSED
            run.status = outcome
            run.finished_at = datetime.now(timezone.utc)
            run.summary_json = json.dumps({"processed": processed, "reused": reused, "excluded": excluded, "pending": pending, "failed": active_failed, "review_required": review_required, "interruption_error": interruption_error})
            payload = batch_dict(batch) | {"run_key": run_key, "run_status": outcome, "processed": processed, "reused": reused, "excluded": excluded, "interruption_error": interruption_error}
            session.commit()
    typer.echo(json.dumps(payload, ensure_ascii=False))
    if outcome in {"auth_required", "interrupted"}:
        raise typer.Exit(2)


def _operation_heartbeat_loop(engine, job_id: int, stop: Event) -> None:
    """Keep a long single-item capture lease live without changing its progress."""
    while not stop.is_set():
        try:
            with Session(engine) as session:
                job = session.get(OperationJob, job_id)
                if job is None or job.status not in {"queued", "running"}:
                    return
                now = datetime.now(timezone.utc)
                job.heartbeat_at = now
                job.lease_expires_at = now + LEASE_TTL
                session.commit()
        except Exception:
            # The item transaction is authoritative; a transient SQLite lock is retried.
            logging.getLogger(__name__).debug("operation heartbeat update skipped", exc_info=True)
        stop.wait(15)
