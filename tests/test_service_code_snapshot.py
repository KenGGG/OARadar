from oa_knowledge.web import create_web_app
from test_source_markdown_service import _seed


def test_health_reports_loaded_code_instead_of_claiming_new_disk_rules(tmp_path,monkeypatch):
    import oa_knowledge.source_library as library
    import oa_knowledge.web.service_health as health
    settings,_,_,_=_seed(tmp_path)
    original=library.CLASSIFIER_IMPLEMENTATION_SHA256
    app=create_web_app(settings)
    monkeypatch.setattr(health,'service_health',lambda settings:{'status':'synthetic'})
    monkeypatch.setattr(library,'CLASSIFIER_IMPLEMENTATION_SHA256','f'*64)
    route=next(r for r in app.routes if getattr(r,'path',None)=='/api/service-health')
    result=route.endpoint()
    assert result['server_code']['classifier_implementation_sha256']==original
    assert len(result['server_code']['loaded_code_sha256'])==64
    result['server_code']['classifier_implementation_sha256']='changed-response'
    assert route.endpoint()['server_code']['classifier_implementation_sha256']==original
