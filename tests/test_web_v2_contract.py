from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from oa_knowledge.config import load_settings
from oa_knowledge.db.migrate import upgrade_database
from oa_knowledge.web import create_web_app


def _client(config_file: Path) -> TestClient:
    settings = load_settings(config_file)
    settings.data_root.mkdir(parents=True)
    upgrade_database(settings.database_path)
    return TestClient(create_web_app(settings))


def test_v2_business_routes_are_available(config_file: Path) -> None:
    client = _client(config_file)
    for path in (
        "/api/simple-status", "/api/pending-notifications", "/api/done-archives",
        "/api/markdown-outputs", "/api/settings", "/api/schedule/status",
    ):
        assert client.get(path).status_code == 200


def test_status_cache_expires_and_local_writes_invalidate(config_file, monkeypatch):
    from oa_knowledge.web.routers import overview

    now = [100.0]
    calls = []
    monkeypatch.setattr(overview, "monotonic", lambda: now[0])

    def status(_settings, *, engine):
        calls.append(engine)
        return {"generation": len(calls)}

    monkeypatch.setattr(overview, "simple_status", status)
    with _client(config_file) as client:
        assert client.get("/api/simple-status").json() == {"generation": 1}
        assert client.get("/api/simple-status").json() == {"generation": 1}
        now[0] += 2.1
        assert client.get("/api/simple-status").json() == {"generation": 2}
        headers = {"x-csrf-token": client.cookies["oa_csrf"]}
        assert client.post("/api/schedule/hourly", headers=headers).status_code == 202
        assert client.get("/api/simple-status").json() == {"generation": 3}
        assert all(engine is client.app.state.db_engine for engine in calls)


def test_schedule_control_routes_do_not_raise_name_error(config_file: Path, monkeypatch) -> None:
    import shutil

    client = _client(config_file)
    csrf = client.get("/").cookies.get("oa_csrf") or ""
    headers = {"x-csrf-token": csrf}

    hourly = client.post("/api/schedule/hourly", headers=headers)
    assert hourly.status_code == 202
    job_id = hourly.json()["job_id"]
    assert hourly.json()["stage"] == "hourly"

    nightly = client.post("/api/schedule/nightly", headers=headers)
    assert nightly.status_code == 202
    assert nightly.json()["stage"] == "nightly"

    job_status = client.get(f"/api/schedule/job/{job_id}")
    assert job_status.status_code == 200
    assert job_status.json()["found"] is True

    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    control = client.post("/api/schedule/control", json={"action": "enable"}, headers=headers)
    assert control.status_code == 409
    assert "systemctl" in control.json()["detail"]
