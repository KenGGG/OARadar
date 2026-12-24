"""Read-only OA browser jobs in the signed-in Windows desktop session."""
from __future__ import annotations
import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from sqlalchemy.exc import OperationalError
from oa_knowledge.archive.writer import atomic_write_bytes
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.models import OperationJob
from oa_knowledge.platform_lock import lock_exclusive
from oa_knowledge.web.local_conversion import process_running


def open_batch_browser(factory, settings, headed=False):
    candidate = factory(settings, headed=headed)
    try:
        candidate.__enter__()
    except Exception:
        import sys
        try:
            candidate.__exit__(*sys.exc_info())
        except Exception:
            logging.getLogger(__name__).debug("browser cleanup during open failure failed", exc_info=True)
        raise
    return candidate


def desktop_owner(settings):
    if os.name != 'nt':
        return None
    try:
        state = json.loads((settings.runtime_root / 'desktop-collection.json').read_text(encoding='utf8'))
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(state['heartbeat_at'])).total_seconds()
        if age < 30 and process_running(int(state['pid'])) is not False:
            return f"worker-{int(state['pid'])}"
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def reserve_desktop(settings, job):
    owner = desktop_owner(settings)
    if owner:
        job.lease_owner = owner
        job.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)


def claim_desktop_job(engine, owner, job_types):
    try:
        with Session(engine) as db:
            db.execute(text('BEGIN IMMEDIATE'))
            for job in db.scalars(select(OperationJob).where(OperationJob.job_type.in_(job_types), OperationJob.status.in_(('queued','running'))).order_by(OperationJob.id)):
                previous = job.lease_owner
                ours = previous == owner
                abandoned = previous is None
                if previous and previous.startswith('worker-'):
                    try:abandoned = process_running(int(previous[7:])) is False
                    except ValueError:pass
                if not ours and not abandoned:continue
                if job.status == 'running' and not abandoned:continue
                job.status = 'running'
                job.lease_owner = owner
                job.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
                result = job.id, job.job_type
                db.commit()
                return result
    except OperationalError:
        # Retry a busy database without tearing down an authenticated browser.
        return None
    return None


def run_desktop_download(worker, job_id, browser=None):
    """Release the shared profile before the watchdog-owned download child."""
    from oa_knowledge.done_collection import run_download
    if browser is not None:
        browser.__exit__(None, None, None)
    run_download(worker, job_id)


def close_batch_browser(browser, settings, *args):
    """Save the session and release its profile while the browser lease is held."""
    from oa_knowledge.collector.browser import LoginState
    try:
        if not browser.page.is_closed() and browser.login_state() == LoginState.AUTHENTICATED:
            from oa_knowledge.collector.session_cache import save_session
            save_session(settings, browser.context)
    finally:
        browser.__exit__(*args)


def run_desktop_collection(settings, config_path):
    import oa_knowledge.done_collection as collection
    from oa_knowledge.collector.browser import BrowserSession
    from oa_knowledge.done_collection import JOB_TYPES, run_inventory, run_login, run_review
    from oa_knowledge.code_revision import package_fingerprint
    from oa_knowledge.db.readiness import expected_revision, require_ready
    engine = create_db_engine(settings.database_path)
    require_ready(engine)
    version = {"loaded_code_sha256": package_fingerprint(), "schema_revision": expected_revision()}
    owner = f'worker-{os.getpid()}'
    worker = SimpleNamespace(settings=settings, config_path=config_path, engine=engine, owner=owner)
    stop = threading.Event()
    browser = None

    class SharedBrowser:
        def __init__(self, current_settings, headed=False):
            self.settings, self.headed = current_settings, headed

        def __enter__(self):
            nonlocal browser
            if browser is not None and (browser.page is None or browser.page.is_closed() or (self.headed and not browser.headed)):
                previous, browser = browser, None
                previous.__exit__(None, None, None)
            if browser is None:
                # __enter__ failures do not invoke __exit__. Never retain a
                # partially initialized session for tomorrow's scheduled run.
                browser = open_batch_browser(BrowserSession, self.settings, self.headed)
            return browser

        def __exit__(self, *args):
            # Release Chrome before the caller releases its browser lease.
            # An idle context still owns the persistent profile and can make
            # the next audit/inventory process fail with TargetClosedError.
            nonlocal browser
            current, browser = browser, None
            if current is not None:
                close_batch_browser(current, self.settings, *args)
            return False

    collection.BrowserSession = SharedBrowser

    def heartbeat():
        while not stop.is_set():
            try:
                atomic_write_bytes(json.dumps({**version, 'pid': os.getpid(), 'heartbeat_at': datetime.now(timezone.utc).isoformat()}).encode(), settings.runtime_root, 'desktop-collection.json')
                with Session(engine) as db:
                    db.execute(text('BEGIN IMMEDIATE'))
                    for job in db.scalars(select(OperationJob).where(OperationJob.lease_owner == owner, OperationJob.status.in_(('queued', 'running')))):
                        job.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
                        job.heartbeat_at = datetime.now(timezone.utc)
                        if job.job_type == 'done_download':
                            from oa_knowledge.db.models import OAManifestItem
                            params = json.loads(job.parameters_json)
                            rows = list(db.scalars(select(OAManifestItem).where(OAManifestItem.oa_item_key.in_(params['keys']))))
                            job.progress_current = sum(r.processing_status in {'downloaded','no_attachment','skipped'} for r in rows)
                    db.commit()
            except (OperationalError, OSError, KeyError, ValueError):
                # Long archive commits can briefly occupy SQLite's writer.
                # An advisory heartbeat must retry rather than kill its thread.
                logging.getLogger(__name__).debug("desktop heartbeat update skipped", exc_info=True)
            stop.wait(5)

    settings.runtime_root.mkdir(parents=True, exist_ok=True)
    with (settings.runtime_root / 'desktop-collection.lock').open('a+') as lock:
        try:
            lock_exclusive(lock.fileno())
        except BlockingIOError:
            engine.dispose()
            return
        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            while not stop.wait(1):
                claimed = claim_desktop_job(engine, owner, JOB_TYPES)
                if claimed is None:continue
                job_id, kind = claimed
                try:
                    if kind == 'done_download':
                        previous_browser, browser = browser, None
                        run_desktop_download(worker, job_id, previous_browser)
                    else:
                        {'done_inventory': run_inventory, 'done_login': run_login, 'done_review': run_review}[kind](worker, job_id)
                except Exception as exc:
                    # Keep code locations only: exception messages/locals can
                    # contain confidential OA records or browser URLs.
                    import traceback
                    frames = [{'file': os.path.basename(f.filename), 'line': f.lineno, 'function': f.name}
                              for f in traceback.extract_tb(exc.__traceback__)]
                    try:
                        atomic_write_bytes(json.dumps({'job_id':job_id, 'error_type':type(exc).__name__,
                            'frames':frames}).encode(), settings.runtime_root, 'desktop-collection-error.json')
                    except OSError:
                        pass
                    from oa_knowledge.done_collection import _finish_collection
                    _finish_collection(engine, job_id, 'failed', 'desktop_collection_' + type(exc).__name__)
                with Session(engine) as db:
                    job = db.get(OperationJob, job_id)
                    if job.status == 'queued':
                        reserve_desktop(settings, job)
                        db.commit()
                    completed_download = (kind == 'done_download' and job.status in {'completed','failed'}) or (kind == 'done_inventory' and job.status == 'completed')
                if completed_download and browser is not None:
                    # An explicit login may show Chrome; release it only after
                    # the batch finishes. The next scheduled batch starts hidden.
                    browser.__exit__(None, None, None)
                    browser = None
        finally:
            stop.set()
            thread.join(timeout=10)
            if browser is not None:
                browser.__exit__(None, None, None)
            engine.dispose()


if __name__ == '__main__':
    import sys
    from pathlib import Path
    from oa_knowledge.config import load_settings
    config = Path(sys.argv[1]).resolve()
    run_desktop_collection(load_settings(config), config)
