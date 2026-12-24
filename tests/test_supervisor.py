"""Exercise the supervisor with expendable local Python processes."""
import sys
from threading import Event, Thread
from time import monotonic, sleep

from oa_knowledge.supervisor import service_commands, supervise


def test_status_uses_fresh_supervisor_schedule_and_expires_stale_heartbeat(config_file, monkeypatch):
    import json
    from datetime import datetime, timedelta, timezone
    from oa_knowledge.config import load_settings
    from oa_knowledge.db.migrate import upgrade_database
    from oa_knowledge.supervisor import next_hourly_run
    from oa_knowledge.web import schedule_views

    settings = load_settings(config_file)
    upgrade_database(settings.database_path)
    settings.runtime_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(schedule_views, "_systemctl_show", lambda unit: {})
    friday = datetime(2026, 12, 11, 17, 5, tzinfo=timezone(timedelta(hours=8)))
    monday = next_hourly_run(friday)
    assert monday.isoformat() == "2026-12-14T09:05:00+08:00"
    path = settings.runtime_root / "supervisor.json"
    for age, expected in [(0, True), (90, False)]:
        heartbeat = datetime.now(timezone.utc) - timedelta(seconds=age)
        path.write_text(json.dumps({"heartbeat_at": heartbeat.isoformat(), "next_hourly_at": monday.isoformat()}))
        status = schedule_views.schedule_status(settings, include_system_info=False)
        assert status["schedule_available"] is status["hourly_enabled"] is expected
        assert status["next_run_at"] == (monday.isoformat() if expected else None)

    import subprocess
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=10)
    path.write_text(json.dumps({"pid": child.pid, "heartbeat_at": datetime.now(timezone.utc).isoformat(),
                                "next_hourly_at": monday.isoformat()}))
    assert schedule_views._supervisor_schedule(settings) is None


def test_active_supervisor_takes_precedence_over_retired_timer():
    from oa_knowledge.web.schedule_views import _overall_status

    legacy = {"available": True, "units": {
        "worker": {"installed": True}, "hourly_timer": {"installed": True, "enabled": False},
    }}
    assert _overall_status(legacy, None, "ok") == "已暂停"
    assert _overall_status(legacy, None, "ok", supervisor_active=True) == "正常"
    assert _overall_status(legacy, {"status": "auth_required"}, "ok", supervisor_active=True) == "登录失效"


def test_service_commands_share_one_config_and_delegate_worker_restarts(tmp_path):
    config = tmp_path / "synthetic config.yaml"
    windows = service_commands(config, windows=True)
    linux = service_commands(config, windows=False)
    assert windows.keys() - linux.keys() == {"desktop_collection"}
    assert linux.keys() == {"web", "worker", "local_delivery_worker", "daily-done"}
    assert "--managed-workers" in windows["daily-done"]
    assert all(command[-1] == str(config.resolve()) for command in windows.values())


def test_windowless_supervisor_uses_console_interpreter_for_children(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "executable", str(tmp_path / "pythonw.exe"))
    commands = service_commands(tmp_path / "synthetic config.yaml", windows=True)
    assert all(command[0] == str(tmp_path / "python.exe") for command in commands.values())


def test_shutdown_attempts_every_child_after_one_stop_fails(monkeypatch):
    import pytest
    from oa_knowledge import supervisor

    stopped = []
    stop = Event()

    def stop_child(child):
        stopped.append(child)
        if child == "worker":
            raise OSError("synthetic stop failure")

    monkeypatch.setattr(supervisor.subprocess, "Popen", lambda command, **kwargs: command[0])
    monkeypatch.setattr(supervisor, "stop_child", stop_child)
    commands = {name: [name] for name in ("web", "worker", "delivery")}
    with pytest.raises(OSError, match="synthetic stop failure"):
        supervise(commands, stop, tick=stop.set)
    assert stopped == ["delivery", "worker", "web"]


def test_supervisor_restarts_exited_child_and_stops_its_replacement(tmp_path):
    marker = tmp_path / "synthetic-runs.txt"
    program = """
import os, pathlib, sys, time
marker = pathlib.Path(sys.argv[1])
first = not marker.exists()
with marker.open('a') as stream:
    print(os.getpid(), file=stream, flush=True)
if not first:
    time.sleep(120)
"""
    stop = Event()
    thread = Thread(target=supervise, args=({"synthetic": [sys.executable, "-c", program, str(marker)]}, stop))
    thread.start()
    try:
        deadline = monotonic() + 25
        while monotonic() < deadline:
            if marker.exists() and len(marker.read_text().splitlines()) == 2:
                break
            sleep(0.1)
        pids = marker.read_text().splitlines()
        assert len(set(pids)) == 2
    finally:
        stop.set()
        thread.join(timeout=25)
    assert not thread.is_alive()
    from oa_knowledge.web.local_conversion import process_running
    assert process_running(int(pids[1])) is False

def test_calendar_slots_and_idempotent_timer_jobs(config_file):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from oa_knowledge.config import load_settings
    from oa_knowledge.db.engine import create_db_engine
    from oa_knowledge.db.migrate import upgrade_database
    from oa_knowledge.db.models import OperationJob
    from oa_knowledge.supervisor import due_schedule, schedule_slot
    from oa_knowledge.web.schedule_views import trigger_schedule_run

    zone = ZoneInfo("Asia/Shanghai")
    for local, expected in (
        ("2026-12-07T09:04", None), ("2026-12-07T09:05", "hourly"),
        ("2026-12-07T17:59", "hourly"), ("2026-12-07T18:05", None),
        ("2026-12-06T09:05", None), ("2026-12-06T23:29", None), ("2026-12-06T23:30", "nightly"),
    ):
        assert due_schedule(datetime.fromisoformat(local).replace(tzinfo=zone)) == expected
    settings = load_settings(config_file)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    try:
        slot = schedule_slot("hourly", datetime(2026, 12, 7, 9, 5, tzinfo=zone))
        def enqueue(_):
            return trigger_schedule_run(settings, "hourly", engine=engine, slot=slot)["job_id"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(enqueue, range(2))
        assert first == second
        with Session(engine) as session:
            job = session.get(OperationJob, first)
            job.status = "completed"
            session.commit()
        assert trigger_schedule_run(settings, "hourly", engine=engine, slot=slot)["status"] == "completed"
        assert trigger_schedule_run(settings, "hourly", engine=engine)["job_id"] != first
        with Session(engine) as session:
            assert len(session.scalars(select(OperationJob.id)).all()) == 2
    finally:
        engine.dispose()
