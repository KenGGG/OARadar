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
