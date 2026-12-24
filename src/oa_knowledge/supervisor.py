"""Foreground supervision of local OARadar services."""
from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event
from time import monotonic
from zoneinfo import ZoneInfo

from sqlalchemy.exc import OperationalError
from oa_knowledge.db.engine import create_db_engine

from oa_knowledge.config import load_settings
from oa_knowledge.platform_lock import lock_exclusive


def service_commands(config: Path, *, windows: bool) -> dict[str, list[str]]:
    executable = Path(sys.executable)
    if windows and executable.name.lower() == "pythonw.exe":
        executable = executable.with_name("python.exe")
    python = [str(executable), "-X", "utf8", "-m"]
    cli = [*python, "oa_knowledge.cli"]
    options = ["--config", str(config.resolve())]
    commands = {
        "web": [*cli, "web", *options],
        "worker": [*cli, "worker", *options],
        "local_delivery_worker": [*python, "oa_knowledge.local_delivery_worker", options[1]],
        "daily-done": [*cli, "daily-done", "--watch", "--managed-workers", *options],
    }
    if windows:
        commands["desktop_collection"] = [*python, "oa_knowledge.desktop_collection", options[1]]
    return commands


def stop_child(process):
    if process.poll() is not None:
        return
    if os.name == "nt":
        # A venv launcher may have a second Python process underneath it.
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            process.kill()
        else:
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)


def schedule_slot(stage: str, local_time: datetime) -> str:
    return local_time.strftime("%Y-%m-%dT%H") if stage == "hourly" else local_time.date().isoformat()


def due_schedule(local_time: datetime):
    if local_time.weekday() < 5 and 9 <= local_time.hour <= 17 and local_time.minute >= 5:
        return "hourly"
    if local_time.hour == 23 and local_time.minute >= 30:
        return "nightly"
    return None


def next_hourly_run(now: datetime) -> datetime:
    slot = now.replace(minute=5, second=0, microsecond=0)
    if slot <= now:
        slot += timedelta(hours=1)
    while slot.weekday() >= 5 or not 9 <= slot.hour <= 17:
        slot += timedelta(hours=1)
    return slot


def supervise(commands, stop: Event, *, tick=None):
    processes = {}
    retry_at = {}
    environment = {**os.environ, "OARADAR_SUPERVISED": "1"}
    try:
        while not stop.is_set():
            for name, command in commands.items():
                child = processes.get(name)
                if child is not None:
                    if child.poll() is None:
                        continue
                    logging.warning("Service %s exited with status %s", name, child.returncode)
                    del processes[name]
                    retry_at[name] = monotonic() + 5
                if monotonic() < retry_at.get(name, 0):
                    continue
                try:
                    processes[name] = subprocess.Popen(
                        command, stdin=subprocess.DEVNULL, env=environment,
                        stdout=subprocess.DEVNULL if sys.stdout is None else None,
                        stderr=subprocess.DEVNULL if sys.stderr is None else None,
                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                        start_new_session=os.name != "nt",
                    )
                except OSError as exc:
                    logging.error("Could not launch %s (%s)", name, type(exc).__name__)
                    retry_at[name] = monotonic() + 5
            if tick is not None:
                tick()
            stop.wait(1)
    finally:
        # ExitStack attempts every shutdown in reverse launch order, even if
        # stopping one process times out or raises an OS error.
        with ExitStack() as cleanup:
            for child in processes.values():
                cleanup.callback(stop_child, child)


def run_supervisor(config: Path):
    settings = load_settings(config)
    if not settings.database_path.is_file():
        raise RuntimeError("Initialize the local database before starting services")
    settings.runtime_root.mkdir(parents=True, exist_ok=True)
    with (settings.runtime_root / "supervisor.lock").open("a+b") as lock:
        try:
            lock_exclusive(lock.fileno())
        except BlockingIOError as exc:
            raise RuntimeError("A supervisor already owns this runtime directory") from exc
        stop = Event()
        from oa_knowledge.web.schedule_views import trigger_schedule_run
        from oa_knowledge.db.readiness import require_ready
        engine = create_db_engine(settings.database_path)
        require_ready(engine)
        zone = ZoneInfo(settings.app.timezone)
        last_slot = None
        retry_after = 0.0
        heartbeat_due = 0.0

        def tick():
            nonlocal last_slot, retry_after, heartbeat_due
            now = datetime.now(zone)
            if monotonic() >= heartbeat_due:
                from oa_knowledge.archive.writer import atomic_write_bytes
                heartbeat_due = monotonic() + 15
                payload = {"pid": os.getpid(), "heartbeat_at": now.astimezone(timezone.utc).isoformat(),
                           "next_hourly_at": next_hourly_run(now).isoformat()}
                try:
                    atomic_write_bytes(json.dumps(payload).encode(), settings.runtime_root, "supervisor.json")
                except OSError:
                    logging.warning("Could not update supervisor heartbeat")
            stage = due_schedule(now)
            if stage is None or monotonic() < retry_after:
                return
            slot = schedule_slot(stage, now)
            if last_slot == (stage, slot):
                return
            try:
                trigger_schedule_run(settings, stage, engine=engine, slot=slot)
            except OperationalError:
                retry_after = monotonic() + 5
                logging.warning("Could not enqueue %s schedule; will retry", stage)
            else:
                last_slot = (stage, slot)

        previous = {}
        try:
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous[sig] = signal.signal(sig, lambda *_: stop.set())
            supervise(service_commands(config, windows=os.name == "nt"), stop, tick=tick)
        finally:
            engine.dispose()
            (settings.runtime_root / "supervisor.json").unlink(missing_ok=True)
            for sig, handler in previous.items():
                signal.signal(sig, handler)
