from __future__ import annotations

import json
import os
import hashlib
from oa_knowledge.platform_lock import lock_exclusive
from threading import Event
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

import typer
from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.batch_cli import batch_app, backfill_app
from oa_knowledge.wiki.cli import wiki_app
from oa_knowledge.config import Settings, load_settings
from oa_knowledge.collector import BrowserSession, LoginState
from oa_knowledge.archive_reconciliation import migrate_archive_paths
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.migrate import upgrade_database
from oa_knowledge.db.readiness import require_ready
from oa_knowledge.collector.done_manifest_cli import app as manifest_app, retry_failed, _audit_opens_detail as _audit_opens_detail
from oa_knowledge.collector.capture_support import (
    SystemicBrowserClosedError as SystemicBrowserClosedError,
    is_systemic_browser_closed as is_systemic_browser_closed,
    _oa_detail_url as _oa_detail_url,
    _sanitize_operational_error as _sanitize_operational_error,
    verified_attachment_resolver as verified_attachment_resolver,
)
from oa_knowledge.collector.pending_cli import app as pending_app
from oa_knowledge.ops.cli import app as ops_app, audit, capacity, doctor, require_engine, scale_capacity, status
from oa_knowledge.curation.cli import app as curate_app
from oa_knowledge.data_governance.cli import app as data_app
from oa_knowledge.parsers.cli import app as parse_app
from oa_knowledge.notifications.cli import app as notifications_app
from oa_knowledge.knowledge_mcp import serve as serve_knowledge_mcp
from oa_knowledge.knowledge_search_cli import read_document, recent_policies, search
from oa_knowledge.ops.exclusion_cleanup import cleanup_excluded_archives
from oa_knowledge.schedule_cli import app as schedule_app
from oa_knowledge.markdown_export.service import convert_archive, markdown_status as get_markdown_status
from oa_knowledge.done_convergence import DoneConvergencePlanner

app = typer.Typer(help="OARadar V2 local read-only OA workspace")
db_app = typer.Typer(help="Database migration commands")
archive_app = typer.Typer(help="Local archive path reconciliation and migration")
app.add_typer(ops_app, name="ops")
app.command("search")(search)
app.command("mcp")(serve_knowledge_mcp)
app.command("read-document")(read_document)
app.command("recent-policies")(recent_policies)
# Retain the original top-level entry points for installed scripts.
for command in (audit, capacity, doctor, scale_capacity, status):
    app.command()(command)
app.add_typer(db_app, name="db")
app.add_typer(batch_app, name="batch")
app.add_typer(backfill_app, name="backfill", hidden=True)
app.add_typer(parse_app, name="parse")
app.add_typer(manifest_app, name="manifest")
app.command("retry-failed")(retry_failed)
app.add_typer(pending_app, name="pending")
app.add_typer(archive_app, name="archive")
app.add_typer(schedule_app, name="schedule")
app.add_typer(notifications_app, name="notifications")
knowledge_app = typer.Typer(help="Done-archive to Markdown knowledge handoff")
app.add_typer(knowledge_app, name="knowledge", hidden=True)
app.add_typer(curate_app, name="curate", hidden=True)
app.add_typer(data_app, name="data", hidden=True)


@app.command("done-converge")
def done_converge_command(
    dry_run: bool = typer.Option(False, "--dry-run", help="Report required repairs without changing queue state"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Create or revive durable work for every eligible Done item."""
    settings = settings_option(config)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    try:
        report = DoneConvergencePlanner(engine, settings).plan(apply=not dry_run)
        typer.echo(json.dumps({**asdict(report), "applied": not dry_run}, ensure_ascii=False))
    finally:
        engine.dispose()


@app.command("semantic-review-v2")
def semantic_review_v2_command(
    run_id: str = typer.Option(..., "--run-id", help="Durable semantic review run ID"),
    batch_size: int = typer.Option(25, "--batch-size", min=1, max=100),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Run safe semantic review over frozen, Gate-0-admitted classifications.

    The command never reads originals directly.  It only consumes valid local
    ParseArtifacts and uses the local model for every OA package.
    """
    from sqlalchemy.orm import sessionmaker

    from oa_knowledge.classification.semantic_classifier import JsonSemanticCache, SemanticClassifier
    from oa_knowledge.classification.semantic_package_loader import DatabaseSemanticPackageLoader
    from oa_knowledge.classification.semantic_run import SemanticReviewService, semantic_target_keys
    from oa_knowledge.enrich.llm_client import LlmClient

    settings = settings_option(config)
    engine = require_engine(settings)
    try:
        upgrade_database(settings.database_path)
        factory = sessionmaker(engine, expire_on_commit=False)
        with factory() as session:
            target_keys = semantic_target_keys(session)
        private_config_sha256 = hashlib.sha256(
            json.dumps(
                {
                    "llm": settings.llm.model_dump(mode="json"),
                    "prompt_version": "agnes-classifier-v1.1",
                },
                ensure_ascii=False,
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        local_client = LlmClient(
                base_url=settings.llm.base_url,
                api_key_env=settings.llm.api_key_env,
                model=settings.llm.model,
                temperature=0.0,
                max_tokens=_semantic_local_max_tokens(settings.llm.max_tokens),
                timeout_seconds=settings.llm.timeout_seconds,
                max_retries=settings.llm.max_retries,
                provider_mode="local_only",
                context_window_fallback=settings.llm.context_window_fallback,
                context_window_cap=settings.llm.context_window_cap,
                context_safety_margin=settings.llm.context_safety_margin,
            )
        classifier = SemanticClassifier(
            local_client,
            local_client,
            JsonSemanticCache(settings.cache_root / "semantic-v2"),
            prompt_version="agnes-classifier-v1.1",
            local_model=settings.llm.model,
        )
        service = SemanticReviewService(
            factory,
            classifier,
            DatabaseSemanticPackageLoader(factory, settings),
        )
        ref = service.create_run(
            run_id, target_keys, private_config_sha256=private_config_sha256
        )
        service.recover_interrupted(run_id)
        progress = service.progress(run_id)
        while progress.queued:
            progress = service.process_next(run_id, limit=batch_size)
        typer.echo(
            json.dumps(
                {
                    "run_id": ref.run_id,
                    "target_total": ref.target_count,
                    "excluded": ref.excluded_count,
                    "queued": progress.queued,
                    "decided": progress.decided,
                    "failed": progress.failed,
                    "markdown_build_started": False,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
    finally:
        engine.dispose()


def _semantic_local_max_tokens(configured_max_tokens: int) -> int:
    """Keep local semantic JSON responses bounded on the CPU-only model.

    Semantic review requires a conclusion plus concise evidence, not the
    general-purpose 4k response allowance.  Without this cap a malformed or
    overly verbose local response can hold the single local-model slot for an
    hour and prevent the durable run from advancing.
    """
    return min(configured_max_tokens, 512)


@app.command("classified-candidate-build")
def classified_candidate_build_command(
    run_id: str = typer.Option(..., "--run-id", help="New isolated candidate build ID"),
    semantic_run_id: str = typer.Option(
        ..., "--semantic-run-id", help="Completed semantic review run to freeze from"
    ),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Build Markdown strictly from a completed semantic snapshot.

    This command is deliberately one-way: it never creates or executes a
    classification run, calls a model, or mutates classification decisions.
    """
    from sqlalchemy.orm import sessionmaker

    from oa_knowledge.classified_candidate_build import ClassifiedCandidateBuildService
    from oa_knowledge.db.models import ClassificationRun

    settings = settings_option(config)
    engine = require_engine(settings)
    try:
        factory = sessionmaker(engine, expire_on_commit=False)
        with factory() as session:
            semantic_run = session.scalar(
                select(ClassificationRun).where(ClassificationRun.run_id == semantic_run_id)
            )
            if semantic_run is None or semantic_run.status != "completed":
                typer.echo(
                    "candidate build requires a completed semantic review run", err=True
                )
                raise typer.Exit(2)
            if semantic_run.excluded_count != 0:
                typer.echo(
                    "candidate build semantic run must not contain excluded items", err=True
                )
                raise typer.Exit(2)
        service = ClassifiedCandidateBuildService(settings, factory, config_path=config or Path("config.yaml"))
        service.start(run_id)
        progress = service.process(run_id, limit=25)
        while progress.queued:
            progress = service.process(run_id, limit=25)
        result = service.finalize(run_id)
        qa = service.validate(run_id)
        typer.echo(
            json.dumps(
                {
                    "run_id": run_id,
                    "semantic_run_id": semantic_run_id,
                    "output_root": str(result.output_root),
                    "target_total": result.target_total,
                    "package_success": result.package_success,
                    "package_partial": result.package_partial,
                    "package_failed": result.package_failed,
                    "qa_passed": qa.passed,
                    "index_count": qa.index_count,
                    "qa_errors": list(qa.errors),
                    "classification_decision_new": 0,
                    "markdown_published": False,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        if not qa.passed:
            raise typer.Exit(1)
    finally:
        engine.dispose()


def settings_option(config: Path | None) -> Settings:
    return load_settings(config)


def secure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


@app.command("backfill-mvp")
def backfill_mvp_command(
    run_id: str = typer.Option(..., "--run-id", help="Safe candidate run identifier"),
    sample_size: int = typer.Option(100, "--sample-size", min=1, max=6144),
    all_targets: bool = typer.Option(False, "--all-targets"),
    config: Path | None = typer.Option(
        None, "--config", exists=True, dir_okay=False
    ),
) -> None:
    """Build an isolated candidate for a representative sample or all targets."""
    from sqlalchemy.orm import sessionmaker

    from oa_knowledge.backfill_mvp import (
        BackfillMVPRequest,
        BackfillMVPService,
    )
    from oa_knowledge.classification.private_config import (
        load_private_classification_config,
    )

    settings = settings_option(config)
    if settings.classification_private_dir is None:
        typer.echo("classification private directory is not configured", err=True)
        raise typer.Exit(1)
    loaded = load_private_classification_config(settings.classification_private_dir)
    engine = require_engine(settings)
    try:
        factory = sessionmaker(engine, expire_on_commit=False)
        result = BackfillMVPService(
            settings,
            factory,
            loaded.config,
            private_config_sha256=loaded.config_sha256,
        ).run(
            BackfillMVPRequest(
                run_id=run_id,
                sample_size=sample_size,
                all_targets=all_targets,
            )
        )
        typer.echo(
            json.dumps(
                {
                    "run_id": result.run_id,
                    "output_root": str(result.output_root),
                    "processed": result.processed,
                    "packages": result.packages,
                    "classified": result.classified,
                    "needs_review": result.needs_review,
                    "attachments_converted": result.attachments_converted,
                    "attachments_failed": result.attachments_failed,
                    "attachments_skipped": result.attachments_skipped,
                    "exceptions": len(result.exceptions),
                    "reconciled": True,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
    finally:
        engine.dispose()


@app.command("init")
def init_command(config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False)) -> None:
    settings = settings_option(config)
    secure_dir(settings.data_root)
    for relative in ("originals", "markdown"):
        secure_dir(settings.data_root / relative)
    for root in (settings.state_root, settings.cache_root, settings.runtime_root):
        secure_dir(root)
    upgrade_database(settings.database_path)
    os.chmod(settings.database_path, 0o600)
    typer.echo(f"initialized: {settings.data_root}")


@app.command("convert")
def convert_command(
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
    item: str | None = typer.Option(None, "--item"),
    force: bool = typer.Option(False, "--force"),
) -> None:
    settings = settings_option(config)
    require_engine(settings).dispose()
    typer.echo(json.dumps(convert_archive(settings, item=item, force=force), ensure_ascii=False))


@app.command("rebuild-markdown")
def rebuild_markdown_command(config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False)) -> None:
    settings = settings_option(config)
    require_engine(settings).dispose()
    typer.echo(json.dumps(convert_archive(settings, force=True, rebuild=True), ensure_ascii=False))


@app.command("markdown-status")
def markdown_status_command(config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False)) -> None:
    settings = settings_option(config)
    require_engine(settings).dispose()
    typer.echo(json.dumps(get_markdown_status(settings), ensure_ascii=False))


@db_app.command("upgrade")
def db_upgrade(config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False)) -> None:
    settings = settings_option(config)
    secure_dir(settings.database_path.parent)
    upgrade_database(settings.database_path)
    os.chmod(settings.database_path, 0o600)
    typer.echo("database upgraded")


@app.command("cleanup-excluded")
def cleanup_excluded(
    execute: bool = typer.Option(False, "--execute", help="Permanently delete matched local archives"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    if not execute:
        typer.echo("refusing destructive cleanup without --execute", err=True)
        raise typer.Exit(2)
    result = cleanup_excluded_archives(settings_option(config))
    typer.echo(json.dumps(asdict(result), ensure_ascii=False))


@app.command("login")
def login(
    wait_seconds: int = typer.Option(300, "--wait-seconds", min=10, max=900),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    settings = settings_option(config)
    with BrowserSession(settings, headed=True) as browser:
        state = browser.login_with_saved_credentials(wait_seconds)
    typer.echo(str(state))
    if state != LoginState.AUTHENTICATED:
        raise typer.Exit(3)


def _check_service_database(settings):
    engine = require_engine(settings, readonly=True)
    try:
        require_ready(engine)
    finally:
        engine.dispose()


@app.command("web")
def web(
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Run the loopback-only local management console."""
    settings = settings_option(config)
    _check_service_database(settings)
    from oa_knowledge.web import create_web_app
    import uvicorn

    typer.echo(f"OA Web console: http://{settings.web.host}:{settings.web.port}")
    from oa_knowledge.web.app import _load_or_create_bootstrap_token
    bootstrap_token = _load_or_create_bootstrap_token(settings.runtime_root)
    if settings.web.require_auth:
        typer.echo("Web API authentication is ENABLED.")
        typer.echo(f"Console bootstrap token: {bootstrap_token}")
        typer.echo("Paste this token into the console login screen (shown once).")
    uvicorn.run(create_web_app(settings, config_path=config), host=settings.web.host, port=settings.web.port, access_log=False)


@app.command("supervisor")
def supervisor(config: Path = typer.Option(..., "--config", exists=True, dir_okay=False)) -> None:
    """Run the local console, queue workers and daily scheduler under one parent."""
    from oa_knowledge.supervisor import run_supervisor

    run_supervisor(config)


@app.command("worker")
def worker(
    once: bool = typer.Option(False, "--once", help="Process at most one queued job"),
    poll_seconds: float = typer.Option(2.0, "--poll-seconds", min=0.2, max=60),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Run the single durable worker for Web-enqueued read-only OA jobs."""
    settings = settings_option(config)
    _check_service_database(settings)
    lock_path = settings.runtime_root / "operation-worker.lock"
    secure_dir(lock_path.parent)
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        try:
            lock_exclusive(lock_file.fileno())
        except BlockingIOError as exc:
            typer.echo("another operation worker is already running", err=True)
            raise typer.Exit(1) from exc
        os.chmod(lock_path, 0o600)
        from oa_knowledge.web.worker import OperationWorker

        operation_worker = OperationWorker(settings, config_path=config)
        try:
            recovered = operation_worker.recover_expired()
            typer.echo(f"worker started: owner={operation_worker.owner} recovered={recovered}")
            if once:
                operation_worker.run_once()
            else:
                operation_worker.run_forever(poll_seconds=poll_seconds)
        finally:
            operation_worker.close()


@app.command("daily-done")
def daily_done_command(
    managed_workers: bool = typer.Option(False, "--managed-workers", help="Workers are supervised by the service manager."),
    watch: bool = typer.Option(False,'--watch'),
    force: bool = typer.Option(False,'--force'),
    enable: bool = typer.Option(False,'--enable'),
    disable: bool = typer.Option(False,'--disable'),
    config: Path | None = typer.Option(None,'--config',exists=True,dir_okay=False),
) -> None:
    """Coordinate daily Done-only inventory, download and local conversion jobs."""
    from oa_knowledge.daily_done import DailyDoneRunner,ensure_operation_worker,ensure_desktop_collection,ensure_local_delivery
    settings = settings_option(config)
    _check_service_database(settings)
    settings.runtime_root.mkdir(parents=True,exist_ok=True)
    if enable and disable:raise typer.BadParameter('enable and disable are mutually exclusive')
    if enable or disable:
        from oa_knowledge.archive.writer import atomic_write_bytes
        atomic_write_bytes(json.dumps({'enabled':enable}).encode('utf8'),settings.runtime_root,'daily-done-settings.json')
        if not watch:
            typer.echo('Daily Done enabled.'if enable else'Daily Done disabled.');return
        settings.daily_done.enabled=enable
    with(settings.runtime_root/'daily-done.lock').open('a+')as lock_file:
        try:lock_exclusive(lock_file.fileno())
        except BlockingIOError:raise typer.Exit(0)
        runner=DailyDoneRunner(settings)
        try:
            first=True
            while True:
                try:
                    if watch:
                        settings.daily_done=load_settings(config).daily_done
                        if not managed_workers:
                            ensure_operation_worker(settings,config)
                            ensure_desktop_collection(settings,config)
                            ensure_local_delivery(settings,config)
                    result=runner.tick(force=force and first)
                except Exception as exc:
                    if not watch:raise
                    runner.state.update(status='controller_error', last_error_code=type(exc).__name__,
                                        last_error='自动同步暂遇异常，将保留断点重试：'+type(exc).__name__)
                    result=runner._save(datetime.now(timezone.utc))
                first=False
                # The full state contains a private baseline; output summary only.
                typer.echo(json.dumps({key:result.get(key)for key in ('status','inventory_job_id','download_job_id','local_tasks_enqueued','last_error','next_run_at')},ensure_ascii=False))
                if not watch:break
                Event().wait(settings.daily_done.poll_seconds)
        finally:runner.close()


@app.command("markdown-worker")
def markdown_worker_command(
    once: bool = typer.Option(False, "--once"),
    poll_seconds: float = typer.Option(2.0, "--poll-seconds", min=0.2, max=60),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Compatibility entry point for the V2 local delivery worker."""
    from oa_knowledge.local_delivery_worker import run

    settings = settings_option(config)
    require_engine(settings).dispose()
    run(config, once=once, poll_seconds=poll_seconds)


app.add_typer(wiki_app, name="wiki", hidden=True)


@archive_app.command("migrate-paths")
def migrate_paths(
    dry_run: bool = typer.Option(True, "--dry-run/--yes", help="Preview changes (default) or apply them"),
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Unify legacy ``raw/done`` and ``raw/pending`` archives under ``archive/raw/oa``.

    Defaults to a dry run. Pass ``--yes`` to apply. STOP the OA worker and
    markdown-worker and BACK UP ``oa.db`` first — this moves directories on disk
    and rewrites stored relative paths. The operation is idempotent: items
    already under the unified prefix are skipped.
    """
    settings = settings_option(config)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    try:
        with Session(engine) as session:
            counts = migrate_archive_paths(session, settings, dry_run=dry_run)
    finally:
        engine.dispose()
    typer.echo(json.dumps(counts, ensure_ascii=False))
    if dry_run and counts["migrated"]:
        typer.echo("Above items would be migrated. Re-run with --yes after backing up the database.", err=True)




@knowledge_app.command("audit-handoff")
def knowledge_audit_handoff(
    config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False),
) -> None:
    """Audit the Done-archive → Markdown knowledge handoff (plan-0805-02 §4.4)."""
    settings = settings_option(config)
    engine = require_engine(settings)
    try:
        from oa_knowledge.markdown_queue import audit_handoff
        report = audit_handoff(engine, settings)
        typer.echo(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        engine.dispose()


if __name__ == "__main__":
    app()
