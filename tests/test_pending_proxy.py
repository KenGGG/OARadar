import httpx
import pytest
from oa_knowledge.config import PendingProxyConfig
from oa_knowledge.pending_provider import PendingProxyClient


def test_proxy_preserves_v1_and_never_follows_redirect(monkeypatch):
    monkeypatch.setenv('SYNTHETIC_PROXY_KEY', 'synthetic-only')
    real = httpx.Client
    seen = []
    def respond(request):
        seen.append(request)
        return httpx.Response(200, json={'choices': [{'message': {'content': '{"summary":"synthetic"}'}}]})
    def factory(**kwargs):
        assert kwargs['trust_env'] is False
        assert kwargs['follow_redirects'] is False
        return real(transport=httpx.MockTransport(respond), **kwargs)
    monkeypatch.setattr(httpx, 'Client', factory)
    config = PendingProxyConfig(base_url='http://proxy.example.invalid/v1', api_key_env='SYNTHETIC_PROXY_KEY')
    assert PendingProxyClient(config).chat('system', 'synthetic')['error'] is None
    assert str(seen[0].url) == 'http://proxy.example.invalid/v1/chat/completions'
    assert seen[0].headers['Authorization'] == 'Bearer synthetic-only'


def test_proxy_errors_do_not_expose_response_or_key(monkeypatch):
    monkeypatch.setenv('SYNTHETIC_PROXY_KEY', 'synthetic-only')
    real = httpx.Client
    monkeypatch.setattr(httpx, 'Client', lambda **kw: real(transport=httpx.MockTransport(
        lambda request: httpx.Response(302, headers={'location': 'https://other.example.invalid'}, text='private response')), **kw))
    result = PendingProxyClient(PendingProxyConfig(api_key_env='SYNTHETIC_PROXY_KEY')).chat('system', 'synthetic')
    assert result == {'error': 'pending_proxy_request_failed', 'content': None}


@pytest.mark.parametrize('url', ['http://user:secret@host/v1', 'http://host/v1?key=secret', 'file:///v1'])
def test_proxy_rejects_credential_urls(url):
    with pytest.raises(ValueError):
        PendingProxyConfig(base_url=url)


def test_local_key_is_reloaded_but_never_serialized(config_file):
    from oa_knowledge.config import load_settings
    env = config_file.parent / '.env'
    env.write_text('PENDING_PROXY_API_KEY=synthetic-one\n', encoding='utf8')
    first = load_settings(config_file)
    assert first.pending_proxy.resolved_key() == 'synthetic-one'
    assert 'synthetic-one' not in first.model_dump_json()
    env.write_text('PENDING_PROXY_API_KEY=synthetic-two\n', encoding='utf8')
    assert load_settings(config_file).pending_proxy.resolved_key() == 'synthetic-two'
