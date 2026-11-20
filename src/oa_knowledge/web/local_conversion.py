"""Read registered local conversion progress without contacting OA."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

from sqlalchemy import select
from oa_knowledge.db.models import ArchivedFile, OAManifestItem, OAItem, PipelineTask, ParseJob


def read_pipeline_conversion(settings, session=None):
    """Current delivery queue, never an old traversal's completion flag."""
    if session is None:
        if not settings.database_path.is_file():
            return None
        from sqlalchemy.orm import Session
        from oa_knowledge.db.engine import create_db_engine
        engine = create_db_engine(settings.database_path)
        try:
            with Session(engine) as db:
                return read_pipeline_conversion(settings, db)
        finally:
            engine.dispose()
    tasks = list(session.scalars(select(PipelineTask).where(PipelineTask.queue_name == 'markdown_delivery').order_by(PipelineTask.id)))
    if not tasks:
        return None
    now = datetime.now(timezone.utc)
    latest = {task.logical_item_key: task for task in tasks}
    waiting = [t for t in tasks if t.status in {'queued', 'local_queued'}]
    running = [t for t in tasks if t.status == 'running']
    failed = sum(t.status == 'failed' for t in latest.values())
    heartbeat = None
    pid = None
    fresh = False
    alive = None
    try:
        raw = json.loads((settings.runtime_root / 'local-delivery-worker.json').read_text(encoding='utf8'))
        pid = int(raw['pid'])
        heartbeat = datetime.fromisoformat(raw['heartbeat_at'])
        age = (now - heartbeat).total_seconds()
        fresh = 0 <= age <= 120
        alive = process_running(pid)
    except (OSError, ValueError, TypeError, KeyError):
        pass
    checkpoints = 0
    checkpoint_at = None
    for task in running:
        file_ids = json.loads(task.payload_json or '{}').get('repair_file_ids')
        if file_ids is None:
            file_ids = list(session.scalars(select(ArchivedFile.id).join(OAItem).where(
                OAItem.oa_item_key == task.logical_item_key).limit(32)))
        for file_id in file_ids[:32]:
            source = session.get(ArchivedFile, file_id)
            job = session.scalar(select(ParseJob).where(ParseJob.file_id == file_id).order_by(ParseJob.id.desc()))
            if source is None or job is None:
                continue
            work = settings.parse_work_root / 'parse' / str(source.content_object_id) / f'artifact-{job.id}'
            for path in work.rglob('member-result.json'):
                try:
                    stamp = path.stat().st_mtime
                except OSError:
                    continue
                checkpoints += 1
                checkpoint_at = max(checkpoint_at or stamp, stamp)
    progress_age = now.timestamp() - checkpoint_at if checkpoint_at else None
    suspected = bool(running and progress_age is not None and progress_age > max(1800, settings.mineru.read_timeout_seconds * 2))
    pending = len(waiting)
    status = ('stopped' if alive is False else 'unknown' if not fresh else
              'blocked' if suspected else 'running' if running else 'waiting') if (running or pending) else ('blocked' if failed else 'finished')
    return dict(available=True, live=True, source='pipeline', status=status,
                stage=running[0].stage if running else 'waiting' if pending else 'finished',
                scope_done_items=len(latest), processed=sum(t.status in {'completed', 'failed'} for t in latest.values()),
                queued=pending, running=len(running), failed=failed,
                historical_failed=sum(t.status == 'failed' for t in tasks),
                waiting_items=len({t.logical_item_key for t in waiting}),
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
        processed, total = raw.get('processed', 0), raw.get('total', 0)
        if any(type(v) is not int or v < 0 for v in (processed, total)) or processed > total:
            raise ValueError('invalid progress')
        pid = raw.get('pid')
        if type(pid) is not int or pid <= 0:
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
