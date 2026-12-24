"""Read registered local conversion progress without contacting OA."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

from sqlalchemy import distinct, func, select
from oa_knowledge.db.models import ArchivedFile, ItemDeliveryProjection, OAManifestItem, OAItem, PipelineTask, ParseJob


def read_pipeline_conversion(settings, session=None):
    """Current delivery queue, never an old traversal's completion flag."""
    if session is None:
        if not settings.database_path.is_file():
            return None
        from sqlalchemy.orm import Session
        from oa_knowledge.db.engine import create_readonly_engine
        engine = create_readonly_engine(settings.database_path)
        try:
            with Session(engine) as db:
                return read_pipeline_conversion(settings, db)
        finally:
            engine.dispose()
    connection = session.connection()
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN")
    delivery = PipelineTask.queue_name == 'markdown_delivery'
    ranked = select(
        PipelineTask.logical_item_key, PipelineTask.status,
        func.row_number().over(partition_by=PipelineTask.logical_item_key,
                               order_by=PipelineTask.id.desc()).label("position"),
    ).where(delivery).subquery()
    latest = ranked.c.position == 1
    waiting = ranked.c.status.in_(("queued", "local_queued"))
    latest_failure = latest & (ranked.c.status == "failed")
    projection = ItemDeliveryProjection
    (
        scope, processed, failed, historical_failed, pending, waiting_items, running_count, paused,
        failed_complete, failed_excluded, failed_unverified,
    ) = session.execute(select(
        func.count().filter(latest),
        func.count().filter(latest & ranked.c.status.in_(("completed", "failed"))),
        func.count().filter(latest_failure),
        func.count().filter(ranked.c.status == "failed"),
        func.count().filter(waiting),
        func.count(distinct(ranked.c.logical_item_key)).filter(waiting),
        func.count().filter(ranked.c.status == "running"),
        func.count().filter(latest & (ranked.c.status == "paused")),
        func.count().filter(latest_failure & (projection.status == "complete")),
        func.count().filter(latest_failure & (projection.status == "excluded")),
        func.count().filter(latest_failure & projection.status.is_(None)),
    ).select_from(ranked).outerjoin(
        projection, latest_failure & (projection.oa_item_key == ranked.c.logical_item_key)
    )).one()
    if not scope:
        return None
    now = datetime.now(timezone.utc)
    running = session.execute(select(PipelineTask.stage, PipelineTask.payload_json, PipelineTask.logical_item_key)
                              .where(delivery, PipelineTask.status == "running").order_by(PipelineTask.id)).all() if running_count else []
    heartbeat = None
    pid = None
    fresh = False
    worker_mode = None
    alive = None
    try:
        raw = json.loads((settings.runtime_root / 'local-delivery-worker.json').read_text(encoding='utf8'))
        pid = int(raw['pid'])
        if not 0 < pid < 2**31:
            raise ValueError("invalid PID")
        if raw.get("status") in ("maintenance", "migration_required"):
            worker_mode = raw["status"]
        heartbeat = datetime.fromisoformat(raw['heartbeat_at'])
        age = (now - heartbeat).total_seconds()
        alive = process_running(pid)
        fresh = 0 <= age <= 120
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        pass
    checkpoints = 0
    checkpoint_at = None
    for task in running:
        if task.stage != "parse":
            continue
        try:
            payload = json.loads(task.payload_json or "{}")
        except (TypeError, ValueError):
            payload = {}
        file_ids = payload.get("repair_file_ids") if isinstance(payload, dict) else None
        # A single bounded query per active parser avoids a pair of queries for
        # every attachment. Ignore checkpoints from other items and old jobs.
        jobs = (
            select(ArchivedFile.content_object_id, func.max(ParseJob.id))
            .join(OAItem, OAItem.id == ArchivedFile.oa_item_id)
            .join(ParseJob, ParseJob.file_id == ArchivedFile.id)
            .where(OAItem.oa_item_key == task.logical_item_key, ArchivedFile.content_object_id.is_not(None))
            .group_by(ArchivedFile.id).order_by(ArchivedFile.id).limit(32)
        )
        if isinstance(file_ids, list):
            ids = [value for value in file_ids[:32] if type(value) is int and 0 < value < 2**63]
            jobs = jobs.where(ArchivedFile.id.in_(ids))
        for object_id, job_id in session.execute(jobs):
            work = settings.parse_work_root / "parse" / str(object_id) / f"artifact-{job_id}"
            for path in work.rglob('member-result.json'):
                try:
                    stamp = path.stat().st_mtime
                except OSError:
                    continue
                checkpoints += 1
                checkpoint_at = max(checkpoint_at or stamp, stamp)
    progress_age = now.timestamp() - checkpoint_at if checkpoint_at else None
    suspected = bool(running and progress_age is not None and progress_age > max(1800, settings.mineru.read_timeout_seconds * 2))
    # A terminal failure is a delivery outcome, not evidence that a live queue stalled.
    stage = running[0].stage if running else "waiting" if pending else "paused" if paused else "finished"
    worker_state = ("stopped" if alive is False else "unknown" if heartbeat is None
                    else "stale" if not fresh else "running" if alive else "heartbeat_only")
    status = stage
    if running or pending:
        status = ("stopped" if alive is False else "unknown" if not fresh else
                  "blocked" if suspected else "running" if running else "waiting")
    if worker_mode and fresh and alive is not False:
        status = worker_mode
    return dict(available=True, live=True, source='pipeline', status=status, stage=stage,
                worker_state=worker_state, paused=paused, failed_complete=failed_complete,
                failed_excluded=failed_excluded, failed_unverified=failed_unverified,
                failed_incomplete=failed - failed_complete - failed_excluded - failed_unverified,
                scope_done_items=scope, processed=processed,
                queued=pending, running=len(running), failed=failed,
                historical_failed=historical_failed, waiting_items=waiting_items,
                worker_pid=pid, heartbeat_at=heartbeat.isoformat() if heartbeat else None,
                updated_at=heartbeat.isoformat() if heartbeat else None, stale=not fresh,
                member_checkpoints=checkpoints,
                last_progress_at=datetime.fromtimestamp(checkpoint_at, timezone.utc).isoformat() if checkpoint_at else None,
                stall_suspected=suspected, current_title=None, current_attachment=None)


def process_running(pid: int) -> bool | None:
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        api = ctypes.WinDLL('kernel32', use_last_error=True)
        api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        api.OpenProcess.restype = wintypes.HANDLE
        api.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = api.OpenProcess(0x1000, False, pid)
        if not handle:
            return None if ctypes.get_last_error() == 5 else False
        try:
            code = wintypes.DWORD()
            return code.value == 259 if api.GetExitCodeProcess(handle, ctypes.byref(code)) else None
        finally:
            api.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return None


def read_local_conversion(settings, session=None):
    registration = settings.runtime_root / 'local-conversion.json'
    if not registration.exists():
        return None
    try:
        reference = json.loads(registration.read_text(encoding='utf8'))
        root = settings.runtime_root.resolve()
        path = (root / reference['progress_relpath']).resolve()
        path.relative_to(root)
        raw = json.loads(path.read_text(encoding='utf8'))
        if not isinstance(raw, dict):
            raise ValueError("invalid progress")
        processed, total = raw.get('processed', 0), raw.get('total', 0)
        if any(type(v) is not int or v < 0 for v in (processed, total)) or processed > total:
            raise ValueError('invalid progress')
        pid = raw.get('pid')
        if type(pid) is not int or not 0 < pid < 2**31:
            raise ValueError('invalid worker PID')
        updated = datetime.fromisoformat(raw['updated_at'])
        age = (datetime.now(timezone.utc) - updated).total_seconds()
        stage = raw.get('stage', 'unknown')
        alive = process_running(pid)
        finished = stage in {'local_conversion_finished', 'sequence_finished'}
        status = 'finished' if finished else 'blocked' if stage == 'blocked' else 'stopped' if alive is False else 'running' if alive else 'unknown'
        result = dict(available=True, live=True, status=status, stage=stage,
                      scope_done_items=total, processed=processed, updated_at=updated.isoformat(),
                      stale=age > 900, current_title=None, current_attachment=None,
                      parser=raw.get('parser'), actual_format=raw.get('actual_format'))
        if session is not None:
            if raw.get('current_item'):
                row = session.scalar(select(OAManifestItem).where(OAManifestItem.oa_item_key == str(raw['current_item'])))
                result['current_title'] = row.title if row else None
            if raw.get('current_file_id'):
                source = session.get(ArchivedFile, int(raw['current_file_id']))
                result['current_attachment'] = source.original_name if source else None
        return result
    except (OSError, ValueError, KeyError, TypeError):
        return dict(available=False, live=True, message='当前转换进度暂不可读，请稍后刷新')
