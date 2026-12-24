import json
from oa_knowledge.web.service_health import service_health
from oa_knowledge.config import Settings


def test_dead_process_never_reported_running(tmp_path, monkeypatch):
    settings = Settings(app={'data_root': str(tmp_path)})
    settings.runtime_root.mkdir(parents=True, exist_ok=True)
    (settings.runtime_root/'desktop-collection.json').write_text(json.dumps({'pid':123, 'heartbeat_at':'2026-01-01T00:00:00+00:00'}))
    monkeypatch.setattr('oa_knowledge.web.service_health.process_running', lambda pid: False)
    result = service_health(settings)
    assert next(s for s in result['services'] if s['owner']=='desktop_collection')['state']=='stopped'


def test_fresh_heartbeat_with_restricted_process_access_is_explicit(tmp_path,monkeypatch):
    from datetime import datetime,timezone
    settings=Settings(app={'data_root':str(tmp_path)})
    settings.runtime_root.mkdir(parents=True,exist_ok=True)
    (settings.runtime_root/'operation-worker.json').write_text(json.dumps({'pid':123,'heartbeat_at':datetime.now(timezone.utc).isoformat(),'status':'idle'}))
    monkeypatch.setattr('oa_knowledge.web.service_health.process_running',lambda pid:None)
    service=next(s for s in service_health(settings)['services'] if s['owner']=='worker')
    assert service['state']=='heartbeat_only' and service['pid']==123


def test_count_only_service_receipts_versions_and_retry_schedule(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    settings = Settings(app={"data_root": str(tmp_path)})
    root = settings.runtime_root
    root.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat()
    monkeypatch.setattr("oa_knowledge.web.service_health.process_running", lambda pid: True)
    (root / "daily-done.json").write_text(json.dumps({
        "pid": 17, "heartbeat_at": now, "status": "waiting", "wait_reason": "writer_busy",
        "phase": "inventory", "run_date": "2026-01-01", "loaded_code_sha256": "a" * 64,
        "schema_revision": "v123", "last_error": "synthetic-private",
    }))
    (root / "classification-refresh.json").write_text(json.dumps({
        "revision": "rev1", "last_batch": {"failed": 1, "raw": "synthetic-private"},
        "failures": {
            "synthetic-private-one": {"retry_at": "2026-01-02T00:00:00+00:00", "needs_review": False},
            "synthetic-private-two": {"retry_at": now, "needs_review": True},
        },
    }))
    check = {"checked": 17, "missing": 1, "mismatch": 2, "unindexed": 1, "checked_at": now,
             "missing_assets": 2, "source_mismatch": 1, "unreadable": 3}
    (root / "delivery-integrity.json").write_text(json.dumps({**check, "issues": ["synthetic-private"]}))

    health = service_health(settings)
    service = next(row for row in health["services"] if row["owner"] == "daily_done")
    assert service["state"] == "running" and service["status"] == "waiting"
    assert service["wait_reason"] == "writer_busy" and service["schema_revision"] == "v123"
    assert service["loaded_code_sha256"] == "a" * 64 and len(health["disk_code_sha256"]) == 64
    assert health["classification"]["retry_pending"] == health["classification"]["review_required"] == 1
    assert health["classification"]["next_retry_at"] == "2026-01-02T00:00:00+00:00"
    assert health["integrity_check"] == check
    assert "synthetic-private" not in json.dumps(health)
    assert not settings.database_path.exists()


def test_invalid_integrity_receipts_do_not_report_clean_files(tmp_path):
    from oa_knowledge.web.service_health import integrity_snapshot
    settings = Settings(app={"data_root": str(tmp_path)})
    settings.runtime_root.mkdir(parents=True, exist_ok=True)
    path = settings.runtime_root / "delivery-integrity.json"
    previous = {"checked": 3, "missing": 0, "mismatch": 0, "unindexed": 0, "checked_at": "2026-02-01T00:00:00+00:00"}
    path.write_text(json.dumps(previous))
    assert integrity_snapshot(settings) == previous
    for invalid in ({"checked": -1}, {"missing": False}, {"unreadable": "1"}, {"checked_at": "invalid"}):
        path.write_text(json.dumps({**previous, **invalid}))
        assert integrity_snapshot(settings) is None
