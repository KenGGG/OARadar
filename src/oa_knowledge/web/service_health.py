"""Count-only health snapshots. Never expose receipt keys or cache exceptions."""
from datetime import UTC, datetime
from functools import lru_cache
import json
import os
import re
from time import monotonic

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from oa_knowledge.code_revision import package_fingerprint
from oa_knowledge.db.engine import create_readonly_engine, schema_revision
from oa_knowledge.web.local_conversion import process_running, read_pipeline_conversion


SERVICES = (
    ("OA 任务执行器", "operation-worker.json", "worker"),
    ("桌面采集", "desktop-collection.json", "desktop_collection"),
    ("本地交付", "local-delivery-worker.json", "local_delivery_worker"),
    ("每日已办同步", "daily-done.json", "daily_done"),
)
REASONS = {
    "running": "心跳及进程正常",
    "stopped": "进程已退出",
    "stale": "心跳时间异常或已过期",
    "heartbeat_only": "业务心跳正常，进程状态核验受限",
    "unknown": "缺少心跳或进程状态无法确认",
    "not_registered": "未发现本地服务登记",
}
COUNTERS = ("evaluated", "improved", "unchanged", "conflict", "manual", "failed")


@lru_cache(maxsize=1)
def _disk_version(_bucket):
    # The local supervisor and several tabs may poll at the same time.
    return package_fingerprint()


def _snapshot(path):
    try:
        raw = json.loads(path.read_text(encoding="utf8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _counter_map(raw, keys):
    if not isinstance(raw, dict):
        raw = {}
    return {key: raw[key] if type(raw.get(key)) is int and raw[key] >= 0 else 0 for key in keys}


def _identifier(value):
    if isinstance(value, str) and re.fullmatch("[A-Za-z0-9_.-]{1,100}", value):
        return value
    return None


def _timestamp(value):
    try:
        return datetime.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        return None


def _classification(root):
    raw = _snapshot(root / "classification-refresh.json")
    if not raw:
        return None
    failures = raw.get("failures")
    entries = [item for item in failures.values() if isinstance(item, dict)] if isinstance(failures, dict) else []
    waiting = [item for item in entries if not item.get("needs_review")]
    retries = []
    for item in waiting:
        try:
            at = datetime.fromisoformat(item["retry_at"])
            if at.tzinfo:
                retries.append(at.astimezone(UTC))
        except (KeyError, TypeError, ValueError):
            continue
    return {
        "revision": _identifier(raw.get("revision")),
        "plan_id": raw.get("plan_id") if type(raw.get("plan_id")) is int else None,
        "updated_at": _timestamp(raw.get("updated_at")),
        "last_batch": _counter_map(raw.get("last_batch"), COUNTERS),
        "totals": _counter_map(raw.get("totals"), COUNTERS),
        "retry_pending": len(waiting), "review_required": len(entries) - len(waiting),
        "next_retry_at": min(retries).isoformat() if retries else None,
    }


def integrity_snapshot(settings):
    raw = _snapshot(settings.runtime_root / "delivery-integrity.json")
    keys = ("checked", "missing", "mismatch", "unindexed")
    extra = ("missing_assets", "source_mismatch", "unreadable")
    keys += tuple(key for key in extra if key in raw)
    if not raw or any(type(raw.get(key)) is not int or raw[key] < 0 for key in keys):
        return None
    try:
        checked_at = datetime.fromisoformat(raw["checked_at"])
    except (KeyError, ValueError, TypeError):
        return None
    return {**_counter_map(raw, keys), "checked_at": checked_at.isoformat()}


def _service(settings, name, filename, owner, now):
    raw = _snapshot(settings.runtime_root / filename)
    state = "not_registered" if not raw else "unknown"
    pid = None
    try:
        pid = int(raw["pid"])
        if not 0 < pid < 2**31:
            raise ValueError
        alive = process_running(pid)
        if alive is False:
            state = "stopped"
        elif raw.get("heartbeat_at"):
            age = (now - datetime.fromisoformat(raw["heartbeat_at"])).total_seconds()
            ttl = max(120, settings.daily_done.poll_seconds * 3) if owner == "daily_done" else 120
            state = "stale" if not 0 <= age <= ttl else "running" if alive else "heartbeat_only"
    except (OSError, TypeError, KeyError, ValueError, OverflowError):
        pass
    entry = {
        "name": name, "owner": owner, "state": state, "pid": pid, "reason": REASONS[state],
        "status": _identifier(raw.get("status")), "heartbeat_at": _timestamp(raw.get("heartbeat_at")),
        "next_run_at": _timestamp(raw.get("next_run_at")), "last_success_at": _timestamp(raw.get("inventory_completed_at")),
    }
    revision = raw.get("loaded_code_sha256")
    if isinstance(revision, str) and re.fullmatch("[0-9a-f]{64}", revision):
        entry["loaded_code_sha256"] = revision
    for key in ("schema_revision", "phase", "run_date", "last_error_code", "wait_reason"):
        if value := _identifier(raw.get(key)):
            entry[key] = value
    return entry


def service_health(settings):
    from oa_knowledge.web.schedule_views import SYSTEMD_UNITS, _unit_detail

    now = datetime.now(UTC)
    services = [_service(settings, *service, now) for service in SERVICES]
    if os.name != "nt":
        for name, unit in SYSTEMD_UNITS.items():
            detail = _unit_detail(unit)
            services.append({
                "name": name, "owner": "systemd",
                "state": "running" if detail["active"] else "stopped" if detail["installed"] else "not_registered",
                "heartbeat_at": detail["last_started_at"], "next_run_at": detail["next_run_at"],
                "last_success_at": None, "reason": detail["last_error"] or unit,
            })
    conversion = revision = None
    if settings.database_path.is_file():
        engine = create_readonly_engine(settings.database_path)
        try:
            revision = schema_revision(engine)
            with Session(engine) as session:
                conversion = read_pipeline_conversion(settings, session)
        except SQLAlchemyError:
            # A migration or a busy database must not hide otherwise healthy heartbeats.
            conversion = {"available": False, "message": "交付队列暂不可读，请检查数据库版本与可用性"}
        finally:
            engine.dispose()
    try:
        disk = _disk_version(int(monotonic() // 30))
    except OSError:
        disk = None
    return {
        "services": services, "classification": _classification(settings.runtime_root), "conversion": conversion,
        "integrity_check": integrity_snapshot(settings), "schema_revision": revision, "disk_code_sha256": disk,
    }
