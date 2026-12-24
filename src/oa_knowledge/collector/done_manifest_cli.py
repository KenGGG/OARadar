from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
import typer
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from oa_knowledge.config import load_settings
from oa_knowledge.collector import BrowserSession, CollaborationDetailAdapter, DoneAdapter, LoginState
from oa_knowledge.collector.detail import AuthRequiredError
from oa_knowledge.detail_archive import archive_collaboration_detail
from oa_knowledge.db.models import ArchivedFile, ItemOccurrence, OAItem, OAManifestItem, OAManifestSync, OperationJob, PipelineTask
from oa_knowledge.collector.done import DoneDiscovery
from oa_knowledge.collector.capture_support import _oa_detail_url, _sanitize_operational_error, verified_attachment_resolver
from oa_knowledge.collector.pending_detail import extract_pending_detail_identifiers
from oa_knowledge.full_manifest import archive_proxy, classify_manifest, classify_manifest_rows, effective_exclusion_keywords, export_manifest_csv, finalize_manifest_sync, manifest_counts, reuse_existing_archive, synchronize_manifest, upsert_manifest_page
from oa_knowledge.ops.cli import require_engine
from oa_knowledge.resources import ResourceCoordinator
from oa_knowledge.reconcile import reconcile_done_occurrence
from oa_knowledge.source_roles import MARKDOWN_SOURCE_ROLES
from oa_knowledge.collector.capture_support import SystemicBrowserClosedError, is_systemic_browser_closed, _attachment_failure_summary

app = typer.Typer(help="Canonical full Done-list synchronization and selective download")


@contextmanager
def _manifest_engine(settings):
    engine = require_engine(settings)
    try:
        yield engine
    finally:
        engine.dispose()


def _audit_opens_detail(processing_status: str) -> bool:
    """A full audit reopens every item not skipped by the latest policy set."""
    return processing_status != "skipped"


def _has_verified_attachment(session: Session, oa_item_key: str) -> bool:
    return bool(session.scalar(
        select(func.count()).select_from(ArchivedFile).join(OAItem).where(
            OAItem.oa_item_key == oa_item_key,
            ArchivedFile.file_role.in_(MARKDOWN_SOURCE_ROLES),
            ArchivedFile.download_status == "verified",
            ArchivedFile.local_relpath.is_not(None),
        )
    ))


@app.command("sync")
def manifest_sync(
    headed: bool = typer.Option(False, "--headed"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Synchronize every Done-list row; never opens a detail page."""
    settings = load_settings(config)
    with _manifest_engine(settings) as engine:
        with BrowserSession(settings, headed=headed) as browser:
            if browser.login_with_saved_credentials(30) != LoginState.AUTHENTICATED:
                typer.echo("OA authentication required", err=True)
                raise typer.Exit(3)
            assert browser.page
            discovery = DoneAdapter(browser.page, f"{browser.base_url}{settings.browser.done_list_path}").discover_all_pages(
                page_delay_seconds=settings.collector.list_page_delay_seconds,
            )
        with Session(engine) as session:
            sync = synchronize_manifest(session, discovery)
            report_path = export_manifest_csv(session, settings.data_root)
            session.commit()
            payload = {
                "status": sync.status, "oa_total_count": sync.oa_total_count,
                "local_manifest_count": sync.local_manifest_count,
                "pages_scanned": sync.pages_scanned, "source_total_pages": sync.source_total_pages,
                "report": report_path.relative_to(settings.data_root).as_posix(),
            }
        typer.echo(json.dumps(payload, ensure_ascii=False))


@app.command("refresh-head")
def manifest_refresh_head(
    max_pages: int = typer.Option(3, "--max-pages", min=1, max=20),
    headed: bool = typer.Option(False, "--headed"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Refresh OA totals and the newest Done-list page without scanning all pages."""
    settings = load_settings(config)
    with _manifest_engine(settings) as engine:
        started_at = datetime.now(timezone.utc)
        coordinator = ResourceCoordinator(engine)
        owner = f"done-incremental:{uuid4().hex}"
        lease_id = coordinator.acquire("oa_browser", owner, ttl_seconds=900, uses_local_gpu=False)
        if lease_id is None:
            typer.echo("OA browser is busy", err=True); raise typer.Exit(2)
        try:
            with BrowserSession(settings, headed=headed) as browser:
                if browser.login_with_saved_credentials(30) != LoginState.AUTHENTICATED:
                    typer.echo("OA authentication required", err=True); raise typer.Exit(3)
                assert browser.page
                adapter = DoneAdapter(browser.page, f"{browser.base_url}{settings.browser.done_list_path}")
                discovery = adapter.discover_pages(
                    limit=10_000,
                    max_pages=max_pages,
                    page_delay_seconds=settings.collector.list_page_delay_seconds,
                )
                source_total, source_pages = discovery.source_total_count, discovery.source_total_pages
                if source_total is None or source_pages is None:
                    typer.echo("OA done-list totals unavailable", err=True); raise typer.Exit(4)
                newest = list(discovery.items)
        finally:
            coordinator.release(lease_id, owner)
        with Session(engine) as session:
            before = session.scalar(select(func.count()).select_from(OAManifestItem)) or 0
            upsert_manifest_page(session, newest, started_at)
            rows = session.scalars(select(OAManifestItem).where(OAManifestItem.oa_item_key.in_([item.oa_item_key for item in newest]))).all()
            classify_manifest_rows(session, rows, effective_exclusion_keywords(session), settings.data_root)
            target_keys = [row.oa_item_key for row in rows if row.processing_status in {"pending_download", "download_failed"}]
            active_download = session.scalar(select(OperationJob).where(
                OperationJob.job_type == "full_manifest_retry",
                OperationJob.status.in_(("queued", "running")),
            ).limit(1))
            if target_keys and active_download is None:
                download_job = OperationJob(
                    job_key=f"done-incremental-download-{uuid4().hex[:12]}",
                    job_type="full_manifest_retry",
                    status="queued",
                    idempotency_key=f"done-incremental-download-{uuid4().hex}",
                    parameters_json=json.dumps({"oa_item_keys": target_keys, "source_status": "pending_download"}, ensure_ascii=False),
                    progress_total=len(target_keys),
                )
                session.add(download_job)
            local_count = session.scalar(select(func.count()).select_from(OAManifestItem)) or 0
            refresh_status = "manifest_complete" if local_count == source_total else "manifest_incomplete"
            sync = OAManifestSync(
                oa_total_count=source_total, local_manifest_count=local_count,
                pages_scanned=discovery.pages_scanned, source_total_pages=source_pages,
                status=refresh_status,
                started_at=started_at, finished_at=datetime.now(timezone.utc),
            )
            session.add(sync); session.commit()
        typer.echo(json.dumps({"oa_total_count": source_total, "local_manifest_count": local_count, "source_total_pages": source_pages, "pages_scanned": discovery.pages_scanned, "new_items": max(0, local_count - before)}, ensure_ascii=False))


@app.command("run")
def manifest_run(
    max_pages: int | None = typer.Option(None, "--max-pages", min=1),
    max_items: int | None = typer.Option(None, "--max-items", min=1),
    headed: bool = typer.Option(False, "--headed"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Page pipeline: persist list page, classify/reuse/download it, then advance.

    ``--max-pages`` / ``--max-items`` bound this existing flow for a small
    verification run; bounded runs deliberately skip full-manifest reconciliation.
    """
    settings = load_settings(config)
    with _manifest_engine(settings) as engine:
        started_at = datetime.now(timezone.utc)
        all_items: dict[str, object] = {}
        scanned_rows = 0
        pages_scanned = 0
        auth_retry_counts: dict[int, int] = {}
        with BrowserSession(settings, headed=headed) as browser:
            if browser.login_with_saved_credentials(30) != LoginState.AUTHENTICATED:
                typer.echo("OA authentication required", err=True); raise typer.Exit(3)
            assert browser.page
            list_adapter = DoneAdapter(browser.page, f"{browser.base_url}{settings.browser.done_list_path}")
            frame = list_adapter.open_list()
            source_total, source_pages = list_adapter._list_stats(frame)
            if source_total is None or source_pages is None:
                typer.echo("OA total count/page count unavailable", err=True); raise typer.Exit(4)
            detail_adapter = CollaborationDetailAdapter(
                browser.page, attachment_resolver=verified_attachment_resolver(engine, settings.data_root),
            )
            page_ceiling = min(source_pages, max_pages) if max_pages else source_pages
            for page_number in range(1, page_ceiling + 1):
                remaining = max_items - len(all_items) if max_items else 10_000
                if remaining <= 0:
                    break
                page_items = list_adapter._discover_frame(frame, remaining, page_number, scanned_rows)
                scanned_rows += len(page_items); pages_scanned += 1
                for item in page_items:
                    all_items.setdefault(item.oa_item_key, item)
                keys = [item.oa_item_key for item in page_items]
                with Session(engine) as session:
                    upsert_manifest_page(session, page_items)
                    rows = session.scalars(select(OAManifestItem).where(OAManifestItem.oa_item_key.in_(keys))).all() if keys else []
                    classify_manifest_rows(session, rows, effective_exclusion_keywords(session), settings.data_root)
                    session.commit()
                    row_ids = [row.id for row in rows if row.processing_status in {"pending_download", "download_failed"}]
                for row_id in row_ids:
                    with Session(engine) as session:
                        row = session.get(OAManifestItem, row_id); assert row is not None
                        # Re-check because a prior item may have supplied a reusable attachment.
                        classify_manifest_rows(session, [row], effective_exclusion_keywords(session), settings.data_root)
                        if row.processing_status not in {"pending_download", "download_failed"}:
                            session.commit(); continue
                        row.processing_status = "processing"; row.last_retry_at = datetime.now(timezone.utc)
                        workitem_id = row.workitem_id_text; session.commit()
                    try:
                        if not workitem_id:
                            raise RuntimeError("OA item identifier unavailable")
                        detail_link = list_adapter.detail_link_for_item(workitem_id)
                        try:
                            if detail_link:
                                capture = detail_adapter.capture(
                                    workitem_id, max_depth=10,
                                    total_timeout_seconds=settings.collector.attachment_total_timeout_seconds,
                                    download_timeout_seconds=settings.collector.download_timeout_seconds,
                                    direct_url=_oa_detail_url(browser.base_url, detail_link),
                                )
                            else:
                                capture = detail_adapter.capture_direct(
                                    browser.base_url, workitem_id, max_depth=10,
                                    total_timeout_seconds=settings.collector.attachment_total_timeout_seconds,
                                    download_timeout_seconds=settings.collector.download_timeout_seconds,
                                )
                        except AuthRequiredError:
                            raise
                        except Exception as direct_exc:
                            try:
                                detail_link = list_adapter.detail_link_for_item(workitem_id)
                                capture = detail_adapter.capture(
                                    workitem_id, max_depth=10,
                                    total_timeout_seconds=settings.collector.attachment_total_timeout_seconds,
                                    download_timeout_seconds=settings.collector.download_timeout_seconds,
                                    direct_url=_oa_detail_url(browser.base_url, detail_link) if detail_link else None,
                                )
                            except Exception as fallback_exc:
                                raise RuntimeError(
                                    f"direct detail failed: {_sanitize_operational_error(direct_exc)}; "
                                    f"list fallback failed: {_sanitize_operational_error(fallback_exc)}"
                                ) from fallback_exc
                        with Session(engine) as session:
                            row = session.get(OAManifestItem, row_id); assert row is not None
                            proxy = archive_proxy(row); archive_collaboration_detail(session, proxy, capture, settings.data_root)
                            row.archive_relpath = session.scalar(select(OAItem.archive_relpath).where(OAItem.oa_item_key == row.oa_item_key))
                            attachments = list(capture.attachments) + [a for container in capture.related_containers for a in container.attachments]
                            if proxy.archive_status == "archived":
                                if attachments or _has_verified_attachment(session, row.oa_item_key):
                                    row.processing_status = "downloaded"
                                    row.no_attachment_confirmed = False
                                    row.last_error = None; row.failure_stage = None
                                elif capture.no_attachment_confirmed:
                                    row.processing_status = "no_attachment"
                                    row.no_attachment_confirmed = True
                                    row.last_error = None; row.failure_stage = None
                                else:
                                    row.processing_status = "download_failed"; row.retry_count += 1
                                    row.no_attachment_confirmed = False
                                    row.last_error = "OA attachment inventory was not confirmed"
                                    row.failure_stage = "attachment_inventory"
                            else:
                                row.processing_status = "download_failed"; row.retry_count += 1
                                row.no_attachment_confirmed = False
                                row.last_error = _attachment_failure_summary(capture); row.failure_stage = "attachment"
                            session.commit()
                    except AuthRequiredError as exc:
                        # OA sessions can expire during a long full scan.  Restore
                        # the authenticated list page and append this row back to
                        # the current page's work queue instead of letting a stale
                        # frame abort the whole manifest process.
                        auth_retry_counts[row_id] = auth_retry_counts.get(row_id, 0) + 1
                        if (
                            auth_retry_counts[row_id] <= 2
                            and browser.login_with_saved_credentials(30) == LoginState.AUTHENTICATED
                        ):
                            frame = list_adapter.navigate_to_page(
                                page_number, settings.collector.list_page_delay_seconds,
                            )
                            with Session(engine) as session:
                                row = session.get(OAManifestItem, row_id)
                                if row is not None:
                                    row.processing_status = "pending_download"
                                    row.last_error = None
                                    row.failure_stage = None
                                    row.last_retry_at = datetime.now(timezone.utc)
                                    session.commit()
                            row_ids.append(row_id)
                            continue
                        with Session(engine) as session:
                            row = session.get(OAManifestItem, row_id)
                            if row is not None:
                                row.processing_status = "auth_required"
                                row.last_error = _sanitize_operational_error(exc)
                                row.failure_stage = "authentication"
                                row.last_retry_at = datetime.now(timezone.utc)
                                session.commit()
                        typer.echo("OA authentication required", err=True)
                        raise typer.Exit(3)
                    except Exception as exc:
                        with Session(engine) as session:
                            row = session.get(OAManifestItem, row_id)
                            if row is not None:
                                row.processing_status = "download_failed"; row.retry_count += 1
                                row.last_error = _sanitize_operational_error(exc); row.failure_stage = "detail_or_download"
                                row.last_retry_at = datetime.now(timezone.utc); session.commit()
                    browser.page.wait_for_timeout(int(settings.collector.item_delay_seconds * 1000))
                if len(all_items) >= (max_items or source_total):
                    break
                if page_number < page_ceiling and not list_adapter._next_page(frame, settings.collector.list_page_delay_seconds):
                    break
        bounded = max_pages is not None or max_items is not None
        if bounded:
            with Session(engine) as session:
                counts = manifest_counts(session)
                session.commit()
            typer.echo(json.dumps(counts | {
                "mode": "bounded_existing_manifest_run", "pages_scanned": pages_scanned,
                "items_read": len(all_items), "source_total_pages": source_pages,
            }, ensure_ascii=False))
            return
        discovery = DoneDiscovery(
                tuple(all_items.values()), pages_scanned, len(all_items), scanned_rows, source_total, source_pages,
            )
        with Session(engine) as session:
            sync = finalize_manifest_sync(session, discovery, started_at)
            counts = manifest_counts(session); report_path = export_manifest_csv(session, settings.data_root); session.commit()
            payload = counts | {
                "oa_total_count": source_total, "manifest_status": sync.status,
                "aligned": sync.status == "manifest_complete", "pages_scanned": pages_scanned,
                "source_total_pages": source_pages, "report": report_path.relative_to(settings.data_root).as_posix(),
            }
        typer.echo(json.dumps(payload, ensure_ascii=False))
        if sync.status != "manifest_complete":
            raise typer.Exit(4)


@app.command("classify")
def manifest_classify(
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Apply configured title keywords and reuse locally verified archives."""
    settings = load_settings(config)
    with _manifest_engine(settings) as engine:
        with Session(engine) as session:
            counts = classify_manifest(session, effective_exclusion_keywords(session), settings.data_root)
            report_path = export_manifest_csv(session, settings.data_root)
            session.commit()
        typer.echo(json.dumps(counts | {"report": report_path.relative_to(settings.data_root).as_posix()}, ensure_ascii=False))


@app.command("download")
def manifest_download(
    max_items: int = typer.Option(20, "--max-items", min=1),
    headed: bool = typer.Option(False, "--headed"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
    error_type: str | None = typer.Option(None, "--error-type"),
    item_id: str | None = typer.Option(None, "--item-id"),
    item_ids: str | None = typer.Option(None, "--item-ids"),
    failed_only: bool = typer.Option(False, "--failed-only"),
    recheck_no_attachment: bool = typer.Option(False, "--recheck-no-attachment"),
    audit_all: bool = typer.Option(False, "--audit-all"),
    collection_job: int | None = typer.Option(None, "--collection-job", hidden=True),
) -> None:
    """Download pending/failed items or recheck items previously marked no_attachment."""
    settings = load_settings(config)
    with _manifest_engine(settings) as engine:
        collection_keys = None
        if collection_job is not None:
            with Session(engine) as session:
                job = session.get(OperationJob, collection_job)
                if job is None or job.job_type != "done_download":
                    raise typer.Exit(2)
                collection_params = json.loads(job.parameters_json)
                deferred = set(collection_params.get("deferred_keys", []))
                collection_keys = [key for key in collection_params["keys"] if key not in deferred]
        with Session(engine) as session:
            latest = session.scalar(select(OAManifestSync).order_by(OAManifestSync.id.desc()).limit(1))
            local_count = session.scalar(select(func.count()).select_from(OAManifestItem)) or 0
            if latest is None or (latest.status != "manifest_complete" and local_count != latest.oa_total_count):
                typer.echo("manifest_incomplete: download is blocked", err=True); raise typer.Exit(4)
            # Re-evaluate every existing row against the latest config + Web policy
            # list, without rescanning OA. Successful/skipped rows remain terminal.
            # Recheck only this collection's items. Rewalking every historical file
            # held SQLite's writer for minutes and blocked progress heartbeats.
            if collection_keys is not None:
                from oa_knowledge.full_manifest import classify_manifest_rows
                rows=list(session.scalars(select(OAManifestItem).where(OAManifestItem.oa_item_key.in_(collection_keys))))
                classify_manifest_rows(session,rows,effective_exclusion_keywords(session),settings.data_root)
            else:
                classify_manifest(session, effective_exclusion_keywords(session), settings.data_root)
            session.commit()
        processed = 0
        attempted_ids: set[int] = set()
        auth_retries: dict[int, int] = {}
        auth_failed = False
        with BrowserSession(settings, headed=headed) as browser:
            if browser.login_with_saved_credentials(30) != LoginState.AUTHENTICATED:
                typer.echo("OA authentication required", err=True); raise typer.Exit(3)
            assert browser.page
            list_adapter = DoneAdapter(browser.page, f"{browser.base_url}{settings.browser.done_list_path}")
            list_adapter.open_list()
            detail_adapter = CollaborationDetailAdapter(
                browser.page, attachment_resolver=verified_attachment_resolver(engine, settings.data_root),
            )
            current_page = 1
            while processed < max_items:
                if collection_job is not None:
                    from oa_knowledge.done_collection import pause_requested
                    if pause_requested(engine, collection_job):
                        break
                with Session(engine) as session:
                    if audit_all:
                        statuses = None
                    elif recheck_no_attachment:
                        statuses = ("no_attachment",)
                    else:
                        statuses = ("download_failed",) if failed_only else ("pending_download", "download_failed")
                    query = select(OAManifestItem)
                    if collection_keys is not None:
                        query = query.where(OAManifestItem.oa_item_key.in_(collection_keys))
                    if statuses is not None:
                        query = query.where(OAManifestItem.processing_status.in_(statuses))
                    selected_item_ids = [value.strip() for value in (item_ids or "").split(",") if value.strip()]
                    if item_ids:
                        query = query.where(OAManifestItem.oa_item_key.in_(selected_item_ids))
                    elif item_id:
                        query = query.where((OAManifestItem.workitem_id_text == item_id) | (OAManifestItem.oa_item_key == item_id))
                    if error_type == "meeting":
                        query = query.where(OAManifestItem.last_error.like("%meeting.do%"))
                    elif error_type == "attachment":
                        query = query.where(OAManifestItem.last_error.like("%attachment verification failed%"))
                    if attempted_ids:
                        query = query.where(OAManifestItem.id.not_in(attempted_ids))
                    if collection_keys is not None:
                        # A repeatedly stalled early row must not starve older
                        # failures whenever the same collection is resumed.
                        query = query.order_by(OAManifestItem.last_retry_at.asc())
                    row = session.scalar(query.order_by(
                        OAManifestItem.list_ordinal.asc(), OAManifestItem.id.asc(),
                    ).limit(1))
                    if row is None:
                        break
                    if audit_all and not _audit_opens_detail(row.processing_status):
                        row.last_retry_at = datetime.now(timezone.utc)
                        row.last_error = None
                        row.failure_stage = None
                        session.commit()
                        attempted_ids.add(row.id)
                        processed += 1
                        continue
                    previous_status = row.processing_status
                    previous_last_retry_at = row.last_retry_at
                    row.processing_status = "processing"
                    row.last_retry_at = datetime.now(timezone.utc)
                    row_id, target_page, workitem_id, row_title = row.id, row.list_page, row.workitem_id_text, row.title
                    session.commit()
                    attempted_ids.add(row_id)
                try:
                    if not workitem_id:
                        raise RuntimeError("OA item identifier unavailable")
                    # Repeated failures are often large multi-archive items. Keep the
                    # configured total budget instead of shortening later retries.
                    item_total_timeout = settings.collector.attachment_total_timeout_seconds
                    try:
                        if target_page != current_page:
                            list_adapter.navigate_to_page(
                                target_page, settings.collector.list_page_delay_seconds,
                            )
                            current_page = target_page
                        detail_link = list_adapter.detail_link_for_item(workitem_id)
                        if detail_link:
                            capture = detail_adapter.capture(
                                workitem_id, max_depth=10,
                                total_timeout_seconds=item_total_timeout,
                                download_timeout_seconds=settings.collector.download_timeout_seconds,
                                direct_url=_oa_detail_url(browser.base_url, detail_link),
                            )
                        else:
                            capture = detail_adapter.capture_direct(
                                browser.base_url, workitem_id, max_depth=10,
                                total_timeout_seconds=item_total_timeout,
                                download_timeout_seconds=settings.collector.download_timeout_seconds,
                            )
                    except AuthRequiredError:
                        raise
                    except Exception as direct_exc:
                        if is_systemic_browser_closed(direct_exc):
                            raise SystemicBrowserClosedError(str(direct_exc)) from direct_exc
                        try:
                            located_workitem_id = list_adapter.locate_item(
                                target_page, row_title, workitem_id,
                                settings.collector.list_page_delay_seconds,
                            )
                            current_page = target_page
                            detail_link = list_adapter.detail_link_for_item(located_workitem_id)
                            capture = detail_adapter.capture(
                                located_workitem_id, max_depth=10,
                                total_timeout_seconds=item_total_timeout,
                                download_timeout_seconds=settings.collector.download_timeout_seconds,
                                direct_url=_oa_detail_url(browser.base_url, detail_link) if detail_link else None,
                            )
                        except Exception as fallback_exc:
                            if is_systemic_browser_closed(fallback_exc):
                                raise SystemicBrowserClosedError(str(fallback_exc)) from fallback_exc
                            direct_error = _sanitize_operational_error(direct_exc)
                            fallback_error = _sanitize_operational_error(fallback_exc)
                            raise RuntimeError(f"direct detail failed: {direct_error}; list fallback failed: {fallback_error}") from fallback_exc
                    try:
                        done_identifiers = extract_pending_detail_identifiers(browser.page)
                    except Exception:
                        done_identifiers = None
                    with Session(engine) as session:
                        row = session.get(OAManifestItem, row_id); assert row is not None
                        proxy = archive_proxy(row)
                        archive_collaboration_detail(session, proxy, capture, settings.data_root)
                        row.archive_relpath = session.scalar(select(OAItem.archive_relpath).where(OAItem.oa_item_key == row.oa_item_key))
                        attachments = list(capture.attachments) + [a for container in capture.related_containers for a in container.attachments]
                        if proxy.archive_status == "archived":
                            if attachments or _has_verified_attachment(session, row.oa_item_key):
                                row.processing_status = "downloaded"
                                row.no_attachment_confirmed = False
                                row.last_error = None; row.failure_stage = None
                            elif capture.no_attachment_confirmed:
                                row.processing_status = "no_attachment"
                                row.no_attachment_confirmed = True
                                row.last_error = None; row.failure_stage = None
                            else:
                                row.processing_status = "download_failed"
                                row.no_attachment_confirmed = False
                                row.retry_count += 1
                                row.last_error = "OA attachment inventory was not confirmed"
                                row.failure_stage = "attachment_inventory"
                        else:
                            row.processing_status = "download_failed"
                            row.no_attachment_confirmed = False
                            row.retry_count += 1
                            row.last_error = _attachment_failure_summary(capture)
                            row.failure_stage = "attachment"
                        if done_identifiers and done_identifiers.affair_id_text:
                            candidate = session.scalar(select(ItemOccurrence.id).where(
                                ItemOccurrence.channel == "pending",
                                ItemOccurrence.affair_id_text == done_identifiers.affair_id_text,
                            ).limit(1))
                            if candidate is not None:
                                decision = reconcile_done_occurrence(
                                    session,
                                    identifiers=done_identifiers,
                                    title=row.title,
                                    sender=row.sender,
                                    completed_at=row.completed_at,
                                )
                                if decision.outcome == "exact" and decision.logical_item_id is not None:
                                    task_key = f"realtime-done:{row.oa_item_key}:final-v1"
                                    if session.scalar(select(PipelineTask.id).where(PipelineTask.idempotency_key == task_key)) is None:
                                        session.add(PipelineTask(
                                            queue_name="realtime_done", priority=10,
                                            logical_item_key=row.oa_item_key,
                                            logical_item_id=decision.logical_item_id,
                                            stage="attachment_inventory",
                                            idempotency_key=task_key,
                                            payload_json=json.dumps({"manifest_id": row.id}),
                                        ))
                        session.commit()
                except SystemicBrowserClosedError:
                    with Session(engine) as session:
                        row = session.get(OAManifestItem, row_id)
                        if row is not None:
                            row.processing_status = previous_status
                            row.last_retry_at = previous_last_retry_at
                            row.last_error = None
                            row.failure_stage = None
                            session.commit()
                    typer.echo("browser_closed: retry with a fresh browser session", err=True)
                    raise typer.Exit(5)
                except AuthRequiredError as exc:
                    auth_retries[row_id] = auth_retries.get(row_id, 0) + 1
                    if auth_retries[row_id] <= 2 and browser.login_with_saved_credentials(30) == LoginState.AUTHENTICATED:
                        with Session(engine) as session:
                            row = session.get(OAManifestItem, row_id)
                            if row is not None:
                                row.processing_status = previous_status
                                row.last_error = None; row.failure_stage = None
                                row.last_retry_at = datetime.now(timezone.utc); session.commit()
                        current_page = 0
                        attempted_ids.discard(row_id)
                        continue
                    with Session(engine) as session:
                        row = session.get(OAManifestItem, row_id)
                        if row is not None:
                            row.processing_status = "auth_required"; row.last_error = str(exc); row.failure_stage = "authentication"
                            row.last_retry_at = datetime.now(timezone.utc); session.commit()
                    auth_failed = True
                    break
                except Exception as exc:
                    with Session(engine) as session:
                        row = session.get(OAManifestItem, row_id)
                        if row is not None:
                            if reuse_existing_archive(session, row, settings.data_root):
                                row.last_error = None; row.failure_stage = None
                            else:
                                row.processing_status = "download_failed"; row.retry_count += 1
                                row.last_error = _sanitize_operational_error(exc); row.failure_stage = "detail_or_download"
                            row.last_retry_at = datetime.now(timezone.utc); session.commit()
                processed += 1
        with Session(engine) as session:
            counts = manifest_counts(session); report_path = export_manifest_csv(session, settings.data_root); session.commit()
        typer.echo(json.dumps(counts | {"processed": processed, "report": report_path.relative_to(settings.data_root).as_posix()}, ensure_ascii=False))
        if auth_failed:
            raise typer.Exit(3)


def retry_failed(
    error_type: str | None = typer.Option(None, "--error-type"),
    item_id: str | None = typer.Option(None, "--item-id"),
    max_items: int = typer.Option(100, "--max-items", min=1, max=100),
    headed: bool = typer.Option(False, "--headed"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Retry only rows currently marked download_failed."""
    manifest_download(max_items=max_items, headed=headed, config=config, error_type=error_type, item_id=item_id,
                      item_ids=None, failed_only=True, recheck_no_attachment=False, audit_all=False, collection_job=None)


@app.command("report")
def manifest_report(config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False)) -> None:
    settings = load_settings(config)
    with _manifest_engine(settings) as engine:
        with Session(engine) as session:
            latest = session.scalar(select(OAManifestSync).order_by(OAManifestSync.id.desc()).limit(1))
            counts = manifest_counts(session); path = export_manifest_csv(session, settings.data_root); session.commit()
            payload = counts | {
                "oa_total_count": latest.oa_total_count if latest else None,
                "manifest_status": latest.status if latest else "manifest_incomplete",
                "aligned": bool(latest and latest.status == "manifest_complete"),
                "report": path.relative_to(settings.data_root).as_posix(),
            }
        typer.echo(json.dumps(payload, ensure_ascii=False))
