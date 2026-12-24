import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.code_revision import CodeChangeMonitor, fingerprint
from oa_knowledge.db.models import ArchiveClassificationResult, OAManifestItem
from oa_knowledge.source_markdown.service import publish_active_artifact
from test_source_library import setup_case
from test_source_markdown_service import _seed


def test_change_requires_a_stable_new_revision():
    monitor=CodeChangeMonitor('loaded',settle_seconds=2)
    assert not monitor.ready('loaded',0)
    assert not monitor.ready('edit-a',1)
    assert not monitor.ready('edit-b',2)
    assert not monitor.ready('edit-b',3)
    assert monitor.ready('edit-b',4)
    assert not monitor.ready('loaded',5)
    assert not monitor.ready('edit-b',6)


def test_fingerprint_depends_on_names_and_contents_not_iteration_order(tmp_path):
    a=tmp_path/'a.py';b=tmp_path/'b.py';a.write_text('synthetic_a=1');b.write_text('synthetic_b=2')
    first=fingerprint(tmp_path,[a,b])
    assert first==fingerprint(tmp_path,[b,a])
    a.write_text('synthetic_a=3')
    assert first!=fingerprint(tmp_path,[a,b])


def test_repeated_heartbeat_hashes_only_on_change_or_periodic_check(tmp_path, monkeypatch):
    from oa_knowledge import code_revision
    calls = []
    now = [0]
    monkeypatch.setattr(code_revision, "PACKAGE", tmp_path)
    monkeypatch.setattr(code_revision, "monotonic", lambda: now[0])

    def count(root, files):
        calls.append(1)
        return fingerprint(root, files)

    monkeypatch.setattr(code_revision, "fingerprint", count)
    file = tmp_path / "synthetic.py"
    file.write_text("a = 1")
    initial = code_revision.package_fingerprint()
    assert code_revision.package_fingerprint() == initial and len(calls) == 1
    file.write_text("a = 23")
    assert code_revision.package_fingerprint() != initial and len(calls) == 2
    now[0] += 301
    code_revision.package_fingerprint()
    assert len(calls) == 3


def test_classifier_cache_is_invalidated_by_implementation_change(tmp_path,monkeypatch):
    import oa_knowledge.source_library as library
    settings,engine=setup_case(tmp_path,'合成材料','普通附件')
    with Session(engine)as db:
        row=db.scalar(select(OAManifestItem));before=library.classify_library_item(db,settings,row)
        monkeypatch.setattr(library,'CLASSIFIER_IMPLEMENTATION_SHA256','a'*64)
        after=library.classify_library_item(db,settings,row)
        assert before['library_implementation_sha256']!=after['library_implementation_sha256']
        assert after['library_implementation_sha256']=='a'*64
        assert len(list(db.scalars(select(ArchiveClassificationResult))))==2


def test_same_rule_version_new_implementation_republishes_markdown(tmp_path,monkeypatch):
    import oa_knowledge.source_library as library
    settings,engine,source_id,_=_seed(tmp_path)
    with Session(engine)as db:
        record=publish_active_artifact(db,settings,source_id);db.commit();old_hash=record.markdown_sha256
        monkeypatch.setattr(library,'CLASSIFIER_IMPLEMENTATION_SHA256','b'*64)
        record=publish_active_artifact(db,settings,source_id);db.commit()
        assert record.markdown_sha256!=old_hash
        header=yaml.safe_load((settings.workspace_root/record.markdown_relpath).read_text(encoding='utf8').split('---',2)[1])
        assert header['library_implementation_sha256']=='b'*64


def test_read_views_keep_highest_persisted_revision_without_running_classifier(tmp_path):
    import json
    from oa_knowledge.archive_classification import ArchiveContext
    from oa_knowledge.db.models import ArchiveClassificationPlan
    import oa_knowledge.source_library as library
    settings,engine=setup_case(tmp_path,'合成材料','发文单位：合成集团')
    with Session(engine)as db:
        row=db.scalar(select(OAManifestItem));result=library.classify_library_item(db,settings,row)
        record=db.scalar(select(ArchiveClassificationResult))
        value=json.loads(record.result_json);value['library_revision']='five-category-source-999';value.pop('library_implementation_sha256')
        record.result_json=json.dumps(value)
        db.add(ArchiveClassificationResult(plan_id=record.plan_id,oa_item_key=row.oa_item_key,input_sha256='d'*64,
            result_json=json.dumps({**value,'library_revision':'five-category-source-20','archive_category_id':'UNKNOWN','needs_review':True})))
        db.flush()
        context=ArchiveContext(db,db.scalar(select(ArchiveClassificationPlan)))
        assert context.decision(row,'download')['archive_category_id']==result['archive_category_id']=='GROUP'
