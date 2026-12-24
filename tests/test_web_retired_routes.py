from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from oa_knowledge.config import load_settings
from oa_knowledge.db.migrate import upgrade_database
from oa_knowledge.web import create_web_app
from oa_knowledge.web.app import RETIRED_API_PREFIXES


@pytest.fixture
def client(config_file: Path) -> TestClient:
    settings = load_settings(config_file)
    settings.data_root.mkdir(parents=True)
    upgrade_database(settings.database_path)
    return TestClient(create_web_app(settings))


def test_running_collection_adopts_new_archive_only_after_restart(tmp_path):
    config = tmp_path / "config.yaml"
    def write_config(name):
        config.write_text(yaml.safe_dump({"app": {"data_root": str(tmp_path / name / "data")},
            "runtime": {"state_root": str(tmp_path / name / "state")}}), encoding="utf-8")
        return load_settings(config)

    first = write_config("first")
    upgrade_database(first.database_path)
    with TestClient(create_web_app(first, config)) as running:
        second = write_config("second")
        assert running.get("/api/done-collection").status_code == 200
        assert not second.database_path.exists()
    upgrade_database(second.database_path)
    with TestClient(create_web_app(second, config)) as restarted:
        assert restarted.get("/api/done-collection").status_code == 200
        assert Path(restarted.app.state.db_engine.url.database).resolve() == second.database_path


@pytest.mark.parametrize("path", [
    "/api/audits/online",
    "/api/governance/inventory",
    "/api/reviews",
    "/api/batches",
    "/api/backfill/status",
    "/api/maintenance",
    "/api/lifecycle/knowledge",
    "/api/lifecycle/processing-center",
])
def test_retired_v2_routes_return_json_404(client: TestClient, path: str) -> None:
    response = client.get(path)

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["detail"] == "API route not found"


def test_retired_v2_routes_are_not_registered(client: TestClient) -> None:
    retired_prefixes = (*RETIRED_API_PREFIXES, "/api/governance")
    registered_paths = [getattr(route, "path", "") for route in client.app.routes]

    assert not [
        path for path in registered_paths if path.startswith(retired_prefixes)
    ]


def test_overview_online_audit_is_available_and_validates_filter(client: TestClient, monkeypatch) -> None:
    def reject_queue_write(*args, **kwargs):
        raise AssertionError('Overview must not initialize or alter the Markdown queue')
    monkeypatch.setattr('oa_knowledge.markdown_queue.queue_view', reject_queue_write)
    response = client.get('/api/overview/online-audit?item_filter=review&item_page_size=10')
    assert response.status_code == 200
    assert response.json()['run'] is None
    assert client.get('/api/overview/online-audit?item_filter=invalid').status_code == 422


def test_policy_routes_use_the_application_pool(client: TestClient, monkeypatch) -> None:
    from sqlalchemy import event

    headers = {"x-csrf-token": client.get("/").cookies["oa_csrf"]}
    pool = client.app.state.db_engine.pool
    checkouts = []
    event.listen(pool, "checkout", lambda *_: checkouts.append(True))
    def reject_engine(*args, **kwargs):
        pytest.fail("Policy request created a separate database engine")
    monkeypatch.setattr("oa_knowledge.web.status.create_db_engine", reject_engine)
    monkeypatch.setattr("oa_knowledge.db.engine.create_db_engine", reject_engine)

    for method, path, kwargs in [
        ("POST", "/api/policies", {"params": {"name": "synthetic", "pattern": "synthetic"}}),
        ("POST", "/api/policies/bulk", {"json": {"text": "synthetic-bulk"}}),
        ("GET", "/api/policies/preview", {"params": {"pattern": "synthetic"}}),
        ("GET", "/api/policies", {}),
    ]:
        checkouts.clear()
        response = client.request(method, path, headers=headers, **kwargs)
        assert response.status_code == 200
        assert checkouts
    policy_id = next(p["id"] for p in response.json() if p["name"] == "synthetic")
    for method, kwargs in [("PUT", {"json": {"pattern": "updated"}}), ("DELETE", {})]:
        checkouts.clear()
        assert client.request(method, f"/api/policies/{policy_id}", headers=headers, **kwargs).status_code == 200
        assert checkouts


def test_screening_routes_borrow_engine_on_reads_and_rejected_writes(client: TestClient, monkeypatch):
    headers = {"x-csrf-token": client.get("/").cookies["oa_csrf"]}
    def reject_engine(*args, **kwargs):
        pytest.fail("Expected to borrow the application engine")
    monkeypatch.setattr("oa_knowledge.db.engine.create_db_engine", reject_engine)
    monkeypatch.setattr("oa_knowledge.title_screening.create_db_engine", reject_engine)
    pool = client.app.state.db_engine.pool
    for path in ("/api/title-screening", "/api/title-screening/export.csv"):
        assert client.get(path).status_code == 200
    for prefix in ("archive-classification", "title-screening"):
        assert client.post(f"/api/{prefix}/999/activate", headers=headers).status_code == 400
    assert client.app.state.db_engine.pool is pool


def test_title_exclusion_policy_routes_are_available_from_system_settings(client: TestClient) -> None:
    """Removing the live policy route would make title exclusions uneditable."""
    csrf = client.get("/").cookies.get("oa_csrf")
    response = client.post(
        "/api/policies/bulk",
        json={"text": "合成排除关键词", "action": "skip", "scope": "title"},
        headers={"x-csrf-token": csrf or ""},
    )
    assert response.status_code == 200
    policies = client.get("/api/policies")
    assert policies.status_code == 200
    assert any(policy["pattern"] == "合成排除关键词" and policy["action"] == "skip" for policy in policies.json())


def test_title_exclusion_policy_can_be_edited_by_id(client: TestClient) -> None:
    """A legacy title rule must remain visible and become editable in settings."""
    csrf = client.get("/").cookies.get("oa_csrf")
    created = client.post(
        "/api/policies/bulk",
        json={"text": "旧的合成标题规则", "action": "metadata_only", "scope": "title"},
        headers={"x-csrf-token": csrf or ""},
    )
    assert created.status_code == 200
    policy_id = created.json()["policies"][0]["id"]

    response = client.put(
        f"/api/policies/{policy_id}",
        json={"pattern": "更新后的合成标题规则"},
        headers={"x-csrf-token": csrf or ""},
    )

    assert response.status_code == 200
    assert response.json()["pattern"] == "更新后的合成标题规则"
    assert response.json()["action"] == "skip"
    policies = client.get("/api/policies").json()
    assert any(policy["id"] == policy_id and policy["pattern"] == "更新后的合成标题规则" for policy in policies)
