"""Fresh-code local attachment delivery, isolated from legacy OA consumers."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import sys
import threading
import time
from sqlalchemy import select, text, or_
from sqlalchemy.orm import Session
from sqlalchemy.exc import OperationalError
from oa_knowledge.config import load_settings
from oa_knowledge.db.models import PipelineTask
from oa_knowledge.db.readiness import ready
from oa_knowledge.db.engine import schema_revision, sqlite_busy
from oa_knowledge.source_markdown.publication import recover_publications
from oa_knowledge.platform_lock import lock_exclusive
from oa_knowledge.delivery_facts import refresh_missing_delivery_facts
from oa_knowledge.web.worker import OperationWorker
from oa_knowledge.web.local_conversion import process_running
from oa_knowledge.archive.writer import atomic_write_bytes
from oa_knowledge.code_revision import CodeChangeMonitor, package_fingerprint
from oa_knowledge.archive_classification import CLASSIFIER_REVISION
from oa_knowledge.source_library import CLASSIFIER_IMPLEMENTATION_SHA256
import json


def run(config, *, code_fingerprint=package_fingerprint, settle_seconds=2.0, once=False, poll_seconds=2.0):
    settings = load_settings(config)
    settings.runtime_root.mkdir(parents=True, exist_ok=True)
    monitor = CodeChangeMonitor(code_fingerprint(), settle_seconds=settle_seconds)
    with (settings.runtime_root/'local-delivery.lock').open('a+') as lock:
        try:lock_exclusive(lock.fileno())
        except BlockingIOError:return
        worker = OperationWorker(settings, config_path=config)
        heartbeat_stop = threading.Event()
        maintenance = settings.runtime_root / "delivery.maintenance"
        version = {"schema_revision": schema_revision(worker.engine), "status": "starting"}
        def heartbeat():
            while not heartbeat_stop.is_set():
                atomic_write_bytes(json.dumps({'pid': os.getpid(), 'heartbeat_at': datetime.now(timezone.utc).isoformat(),
                    'classifier_revision': CLASSIFIER_REVISION, 'classifier_implementation_sha256': CLASSIFIER_IMPLEMENTATION_SHA256,
                    **version, 'status': 'maintenance' if maintenance.exists() else version['status'],
                    'loaded_code_sha256': monitor.loaded}).encode(),
                                   settings.runtime_root, 'local-delivery-worker.json')
                heartbeat_stop.wait(15)
        heartbeat_thread = threading.Thread(target=heartbeat, daemon=True)
        heartbeat_thread.start()
        last_refresh = 0.0
        next_projection_check = 0.0
        next_code_check = 0.0
        recovered = False
        next_integrity_check = 0.0
        from oa_knowledge.classification_refresh import RefreshMonitor
        refresh_monitor = RefreshMonitor()
        changed_items = set()
        try:
            while True:
                try:
                    if maintenance.exists():
                        if once:
                            return
                        heartbeat_stop.wait(poll_seconds)
                        continue
                    # Check only between units of work. The lock and heartbeat
                    # are released by finally before the replacement starts.
                    try:
                        if time.monotonic() >= next_code_check or monitor.pending or code_fingerprint is not package_fingerprint:
                            if monitor.ready(code_fingerprint(), time.monotonic()):
                                return True
                            next_code_check = time.monotonic() + 30
                        if monitor.pending is not None:
                            heartbeat_stop.wait(0.5)
                            continue
                    except OSError:
                        pass  # An editor may briefly replace a source file.
                    if not recovered:
                        with worker.engine.connect() as conn:
                            compatible = ready(conn)
                        if not compatible:
                            version['status'] = 'migration_required'
                            if once:
                                raise RuntimeError('Database migration required before delivery')
                            heartbeat_stop.wait(poll_seconds)
                            continue
                        version['schema_revision'] = schema_revision(worker.engine)
                        recover_publications(worker.settings, worker.engine)
                        recovered = True
                        version['status'] = 'running'
                    with Session(worker.engine) as db:
                        db.execute(text('BEGIN IMMEDIATE'))
                        if not ready(db.connection()):
                            recovered = False
                            continue
                        # Recover only this consumer's tasks, never steal live work.
                        for row in db.scalars(select(PipelineTask).where(PipelineTask.status=='running',PipelineTask.payload_json.like('%"local_delivery": true%'))):
                            try:alive=process_running(int((row.lease_owner or '').removeprefix('worker-')))
                            except ValueError:alive=None
                            if alive is False:row.status='local_queued'
                        task = db.scalar(select(PipelineTask).where(PipelineTask.status=='local_queued',
                            or_(PipelineTask.next_retry_at.is_(None),PipelineTask.next_retry_at<=datetime.now(timezone.utc))).order_by(PipelineTask.priority, PipelineTask.updated_at, PipelineTask.id))
                        if task is not None:
                            task.status='running';task.lease_owner=worker.owner
                            task.lease_expires_at=datetime.now(timezone.utc)+timedelta(minutes=10)
                            task.started_at=task.started_at or datetime.now(timezone.utc);task.attempts+=1
                            db.commit();db.refresh(task);db.expunge(task)
                        else:
                            if time.monotonic() >= next_projection_check:
                                refreshed = refresh_missing_delivery_facts(db)
                                next_projection_check = time.monotonic() + (2 if refreshed else 60)
                            db.commit()
                    if task is not None:
                        worker.settings=load_settings(config)
                        worker._execute_pipeline_task(task)
                        changed_items.add(task.logical_item_key)
                    elif not once:
                        if time.monotonic() - last_refresh >= 60:
                            from oa_knowledge.classification_refresh import refresh_classification
                            worker.settings = load_settings(config)
                            try:
                                if changed_items:
                                    batch = set(sorted(changed_items)[:25])
                                    refresh_classification(worker.settings, worker.engine, target_keys=batch)
                                    changed_items.difference_update(batch)
                                elif refresh_monitor.due(worker.settings):
                                    stats = refresh_classification(worker.settings, worker.engine)
                                    refresh_monitor.finished(worker.settings, stats)
                            except (OSError, ValueError):
                                import logging
                                logging.getLogger(__name__).warning('Historical classification refresh unavailable; will retry')
                            last_refresh = time.monotonic()
                        if time.monotonic() >= next_integrity_check:
                            from oa_knowledge.delivery_integrity import audit_if_due
                            try:
                                audit_if_due(worker.settings, worker.engine)
                            except (OSError, ValueError):
                                import logging
                                logging.getLogger(__name__).warning("Delivery integrity audit unavailable")
                            next_integrity_check = time.monotonic() + 3600
                        heartbeat_stop.wait(poll_seconds)
                    if once:
                        return
                except OperationalError as exc:
                    if once or not sqlite_busy(exc):
                        raise
                    heartbeat_stop.wait(poll_seconds)
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=2)
            worker.engine.dispose()


def main():
    config = Path(sys.argv[1]).resolve()
    if run(config) and os.environ.get('OARADAR_SUPERVISED') != '1':
        import subprocess
        settings = load_settings(config)
        environment = os.environ.copy()
        # A content-specific bytecode directory also handles same-second edits
        # with unchanged file sizes; a replacement must load the new source.
        environment['PYTHONPYCACHEPREFIX'] = str(settings.runtime_root/'code-cache'/package_fingerprint()[:16])
        with (settings.runtime_root/'local-delivery-reload.stdout.log').open('ab') as output, (settings.runtime_root/'local-delivery-reload.stderr.log').open('ab') as error:
            subprocess.Popen([sys.executable, '-X', 'utf8', '-m', 'oa_knowledge.local_delivery_worker', str(config)],
                cwd=str(config.parent), stdin=subprocess.DEVNULL, stdout=output, stderr=error,
                env=environment,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)


if __name__=='__main__':main()
