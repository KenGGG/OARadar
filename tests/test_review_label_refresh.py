import json
from types import SimpleNamespace
import pytest
from sqlalchemy.orm import Session

import oa_knowledge.done_collection as collection
import oa_knowledge.collector.review as review
from oa_knowledge.collector.browser import LoginState
from oa_knowledge.db.models import OAManifestItem, OperationJob, TitleReviewEvidence
from oa_knowledge.title_screening import set_active, title_hash
from test_title_screening import setup


@pytest.mark.parametrize('mode,old_body,new_body,expected_body,expected_reads', [
    ('refresh_attachment_labels', '合成旧正文', '', '合成旧正文', 1),
    ('refresh_body', '  ', '合成新正文', '合成新正文', 1),
    ('refresh_body', '合成旧正文', '合成新正文', '合成旧正文', 0),
])
def test_preview_refresh_respects_existing_body_and_checkpoints(
        setup, monkeypatch, mode, old_body, new_body, expected_body, expected_reads):
    settings, engine, plan_id = setup
    settings.browser.base_url = 'https://synthetic-oa.test'
    with Session(engine) as db:
        row = db.query(OAManifestItem).one()
        row.title = '付款申请 用途不明'
        payload = {'source':'oa_body_preview','body':old_body,'body_truncated':False}
        if mode == 'refresh_body':
            payload['attachment_label_scope'] = 'visible_form_fields'
        db.add(TitleReviewEvidence(oa_item_key=row.oa_item_key, title_sha256=title_hash(row.title),
            payload_json=json.dumps(payload)))
        db.commit()
    set_active(settings, plan_id)
    job = collection.start_collection(settings, 'done_review')
    with Session(engine) as db:
        stored = db.get(OperationJob, job['id']); params=json.loads(stored.parameters_json)
        params[mode]=True; stored.parameters_json=json.dumps(params); db.commit()
    class Browser:
        def __init__(self, settings): self.page=object(); self.context=object(); self.base_url=settings.browser.base_url
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def login_with_saved_credentials(self, seconds): return LoginState.AUTHENTICATED
    class Adapter:
        def __init__(self, *args): pass
        def open_list(self): pass
        def navigate_to_page(self, page): pass
        def detail_link_for_item(self, identity): return '/synthetic-detail'
    calls=[]
    def preview(*args):
        calls.append(True)
        return {'source':'oa_body_preview','body':new_body,'attachment_label_scope':'visible_form_fields','attachment_labels':[]}
    monkeypatch.setattr(collection,'BrowserSession',Browser)
    monkeypatch.setattr(collection,'DoneAdapter',Adapter)
    monkeypatch.setattr(review,'preview_detail',preview)
    worker=SimpleNamespace(engine=engine,settings=settings,config_path=None,owner='worker-synthetic')
    collection.run_review(worker,job['id'])
    with Session(engine) as db:
        rows=db.query(TitleReviewEvidence).order_by(TitleReviewEvidence.id).all()
        assert len(rows)==1+expected_reads
        payload=json.loads(rows[-1].payload_json)
        assert payload['body']==expected_body
        if mode == 'refresh_attachment_labels':
            assert payload['body_retained_from_evidence_id']==rows[0].id
        stored=db.get(OperationJob,job['id']); assert stored.status=='completed'
        params=json.loads(stored.parameters_json);params['next_item']=0;stored.parameters_json=json.dumps(params);db.commit()
    collection.run_review(worker,job['id'])
    assert len(calls)==expected_reads
    with Session(engine) as db:
        assert db.query(TitleReviewEvidence).count()==1+expected_reads


@pytest.mark.parametrize('changed', ['', 'origin', 'method', 'caption', 'hash'])
def test_forwarded_edoc_requires_safe_view_and_bound_exchange_fields(monkeypatch, changed):
    from oa_knowledge.archive_classification import ArchiveRules
    from oa_knowledge.collector.detail import CollaborationDetailAdapter
    from oa_knowledge.source_library import _linked_district_edoc_issuers
    from test_archive_classification import specification

    base = 'https://synthetic-oa.test'
    origin = 'https://other.test' if changed == 'origin' else base
    method = 'approve' if changed == 'method' else 'detailIFrame'
    title = '合成办文通知'
    handler = f"openDetailURL('{origin}/seeyon/edocController.do?method={method}&openFrom=glwd', 'view');"
    form_title = '不同事项' if changed == 'caption' else title
    form = (f'<p>公文交换表 区公文信息 文件标题 {form_title} 交换编号 123 文号 '
            '来文单位 区委、党工委、管委会（文电法规科承办） 拟文单位 文电法规科 '
            '收文日期 2024-01-19 文件内容 合成发文内容用于验证标题、文单与发文单位字段的一致性。</p>')
    child = SimpleNamespace(url=base+'/seeyon/govdoc/govdoc.do',
                            frames=[SimpleNamespace(url=base+'/seeyon/content/content.do',content=lambda:form)],
                            goto=lambda *args, **kwargs: None, close=lambda:None)
    parent = SimpleNamespace(url=base+'/seeyon/collaboration/collaboration.do',
                             frames=[SimpleNamespace(url=base+'/seeyon/collaboration/collaboration.do',
                                     locator=lambda _:SimpleNamespace(evaluate_all=lambda *args:[handler]))],
                             context=SimpleNamespace(new_page=lambda:child))
    monkeypatch.setattr(CollaborationDetailAdapter,'_wait_dynamic_content',lambda *args, **kwargs:None)
    forwarded_title = title+'(由测试员原发)'
    record = review.forwarded_edoc_evidence(parent,base,forwarded_title)
    if changed == 'hash':
        record['text'] += 'tampered'
    assert bool(_linked_district_edoc_issuers(ArchiveRules(specification()),forwarded_title,
                {'source':'oa_body_preview','forwarded_edoc_evidence':record})) == (not changed)
