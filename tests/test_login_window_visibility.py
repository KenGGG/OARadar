from sqlalchemy.orm import Session
from oa_knowledge.collector import LoginState
from oa_knowledge.db.models import OperationJob
import oa_knowledge.done_collection as collection
from test_done_collection import setup


def test_explicit_login_does_not_close_immediately_after_success(setup, monkeypatch):
    settings, worker = setup
    calls = []
    class Page:
        def bring_to_front(self): calls.append('front')
        def wait_for_timeout(self, milliseconds): calls.append(('visible', milliseconds))
    class Browser:
        def __init__(self, current_settings, headed=False):
            assert headed and current_settings.browser.user_data_dir == settings.browser.user_data_dir
            self.page = Page()
        def __enter__(self): return self
        def __exit__(self, *args): calls.append('closed')
        def login_with_saved_credentials(self, seconds):
            calls.append(('default_login', seconds))
            return LoginState.AUTHENTICATED
    monkeypatch.setattr(collection, 'BrowserSession', Browser)
    identifier = collection.start_collection(settings, 'done_login')['id']
    collection.run_login(worker, identifier)
    assert calls.index(('visible', 15000)) < calls.index('closed')
    assert ('default_login', 300) in calls
    with Session(worker.engine) as db:
        assert db.get(OperationJob, identifier).status == 'completed'
