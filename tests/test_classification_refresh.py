import json
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.classification_refresh import improves, refresh_classification
from oa_knowledge.db.models import ArchiveClassificationResult, ArchivedFile, OAManifestItem, ParseArtifact, PipelineTask
from test_source_library import setup_case


@pytest.mark.parametrize('model,field,value', [
    (OAManifestItem, 'sender', '合成经办'),
    (ArchivedFile, 'local_relpath', 'originals/corrected.pdf'),
    (ParseArtifact, 'output_relpath', 'work/corrected.md'),
])
def test_corrected_input_invalidates_refresh_checkpoint(tmp_path, model, field, value):
    settings, engine = setup_case(tmp_path, '合成材料', '普通附件内容')
    try:
        assert refresh_classification(settings, engine)['evaluated'] == 1
        assert refresh_classification(settings, engine)['evaluated'] == 0
        with Session(engine) as db:
            record = db.scalar(select(model))
            if model is ParseArtifact:
                destination = settings.cache_root / value
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes((settings.cache_root / record.output_relpath).read_bytes())
            setattr(record, field, value)
            db.commit()
        assert refresh_classification(settings, engine)['evaluated'] == 1
        assert refresh_classification(settings, engine)['evaluated'] == 0
    finally:
        engine.dispose()


def test_policy_change_revisits_checkpoint_once(tmp_path, monkeypatch):
    import oa_knowledge.classification_refresh as refresh
    settings, engine = setup_case(tmp_path, '合成材料', '普通附件内容')
    try:
        assert refresh_classification(settings, engine)['evaluated'] == 1
        monkeypatch.setattr(refresh, 'REFRESH_POLICY_REVISION', refresh.REFRESH_POLICY_REVISION + 1)
        assert refresh_classification(settings, engine)['evaluated'] == 1
        assert refresh_classification(settings, engine)['evaluated'] == 0
    finally:
        engine.dispose()


def test_refresh_uses_issuer_snapshot_even_if_file_changes_mid_batch(tmp_path, monkeypatch):
    import oa_knowledge.classification_refresh as refresh
    from oa_knowledge.source_library import classifier

    settings, engine = setup_case(tmp_path, '合成材料', '普通附件内容')
    settings.classification_private_dir = tmp_path / 'routing'
    settings.classification_private_dir.mkdir()
    profile = settings.classification_private_dir / 'regional_issuers.json'
    profile.write_text('{"issuers":["合成甲"]}', encoding='utf-8')
    original = refresh.classify_library_item
    snapshots = []

    def classify(*args, **kwargs):
        snapshots.append(kwargs['regional_config']['issuers'])
        profile.write_text('{"issuers":["合成乙"]}', encoding='utf-8')
        return original(*args, **kwargs)

    def unexpected_reload(*args):
        pytest.fail("Classifier reloaded issuer configuration within the batch")

    monkeypatch.setattr(refresh, 'classify_library_item', classify)
    monkeypatch.setattr(classifier, 'private_routing_config', unexpected_reload)
    try:
        assert refresh_classification(settings, engine)['evaluated'] == 1
        assert refresh_classification(settings, engine)['evaluated'] == 1
        assert refresh_classification(settings, engine)['evaluated'] == 0
        assert snapshots == [['合成甲'], ['合成乙']]
    finally:
        engine.dispose()


@pytest.mark.parametrize("kind", ["document_prefix", "issuer_alias"])
def test_review_rule_invalidates_checkpoint_and_resolves_historical_item(tmp_path, kind):
    from oa_knowledge.classification.private_config import save_review_rule
    from oa_knowledge.db.models import OAItem
    from test_classification_private_config import _write_private_config

    settings, engine = setup_case(tmp_path, "合成材料", "普通附件内容\n合成别名\n2026年3月2日")
    settings.classification_private_dir = _write_private_config(tmp_path / "private")
    try:
        with Session(engine) as db:
            db.scalar(select(OAItem)).document_number = "合成发〔2026〕8号"
            db.commit()
        assert refresh_classification(settings, engine)["unchanged"] == 1
        assert refresh_classification(settings, engine)["evaluated"] == 0
        save_review_rule(settings.classification_private_dir, kind, "合成别名" if kind == "issuer_alias" else "合成发", "合成监管局")
        assert refresh_classification(settings, engine)["improved"] == 1
        with Session(engine) as db:
            result = json.loads(db.scalars(select(ArchiveClassificationResult).order_by(ArchiveClassificationResult.id.desc())).first().result_json)
            assert result["classification_source"] == "reviewed_issuer_rule"
            assert result["review_rule_evidence"] == [kind if kind == "document_prefix" else "dated_signature_alias"]
            assert result["archive_organization"] == "合成监管局"
    finally:
        engine.dispose()


def test_disagreeing_reviewed_prefix_and_signature_leave_item_unresolved(tmp_path):
    from oa_knowledge.classification.private_config import save_review_rule
    from oa_knowledge.db.models import OAItem
    from test_classification_private_config import _write_private_config

    settings, engine = setup_case(tmp_path, "合成材料", "普通附件内容\n合成别名\n2026年3月2日")
    settings.classification_private_dir = _write_private_config(tmp_path / "private")
    try:
        with Session(engine) as db:
            db.scalar(select(OAItem)).document_number = "合成发〔2026〕8号"
            db.commit()
        save_review_rule(settings.classification_private_dir, "issuer_alias", "合成别名", "合成甲机构")
        save_review_rule(settings.classification_private_dir, "document_prefix", "合成发", "合成乙机构")
        assert refresh_classification(settings, engine)["unchanged"] == 1
        with Session(engine) as db:
            from oa_knowledge.source_library import classify_library_item
            result = classify_library_item(db, settings, db.scalar(select(OAManifestItem)), persist=False)
            assert result["archive_category_id"] == "UNKNOWN"
    finally:
        engine.dispose()


@pytest.mark.parametrize('title,document,initial,updated', [
    ('季度培训需求汇总', '| 部门培训需求表 |\n各部门：\n为提高本公司员工技能，请以部门为单位将培训需求表交至合成人事部办理。',
     {}, {'training_recipient_departments': ['合成人事部']}),
    ('关于征求对公司风控制度修改意见的通知',
     '# 关于征求对公司风控制度修改意见的通知\n合成财务部、合成甲部：\n我司拟修订风险管理制度。\n请审阅。\n以部为单位反馈至合成反馈部。\n合成签发部',
     {'feedback_signers': {}}, {'feedback_signers': {'合成反馈部': '合成签发部'}}),
])
def test_department_rule_change_refreshes_archived_form(tmp_path, title, document, initial, updated):
    settings, engine = setup_case(tmp_path, title, document)
    root = settings.data_root / 'classification'
    root.mkdir(exist_ok=True, parents=True)
    profile = root / 'regional_issuers.json'
    try:
        profile.write_text(json.dumps(initial), encoding='utf-8')
        with Session(engine) as db:
            db.scalar(select(ArchivedFile)).file_role = 'official_body'
            db.commit()
        assert refresh_classification(settings, engine)['unchanged'] == 1
        assert refresh_classification(settings, engine)['evaluated'] == 0
        profile.write_text(json.dumps(updated), encoding='utf-8')
        assert refresh_classification(settings, engine)['improved'] == 1
        assert refresh_classification(settings, engine)['evaluated'] == 0
        with Session(engine) as db:
            latest = db.scalar(select(ArchiveClassificationResult.result_json).order_by(ArchiveClassificationResult.id.desc()))
            assert json.loads(latest)['archive_category_id'] == 'SELF'
    finally:
        engine.dispose()


def test_other_plan_decision_does_not_block_active_plan(tmp_path):
    from oa_knowledge.db.models import ArchiveClassificationPlan
    settings, engine = setup_case(tmp_path, '合成通知', '发文单位：合成集团')
    with Session(engine) as db:
        active = db.scalar(select(ArchiveClassificationPlan))
        previous = ArchiveClassificationPlan(version='synthetic-retired', spec_json=active.spec_json,
            source_sha256='f' * 64, active=False)
        db.add(previous)
        db.flush()
        row = db.scalar(select(OAManifestItem))
        db.add(ArchiveClassificationResult(plan_id=previous.id, oa_item_key=row.oa_item_key,
            input_sha256='a' * 64,
            result_json=json.dumps({'archive_category_id': 'SELF', 'needs_review': False})))
        db.commit()
    result = refresh_classification(settings, engine)
    assert result['improved'] == 1
    assert result['conflict'] == 0
    engine.dispose()


def test_resolved_sources_cannot_be_silently_changed():
    old = {'archive_category_id': 'SELF', 'needs_review': False}
    assert not improves(old, {'archive_category_id': 'GROUP', 'needs_review': False})
    assert not improves(old, {'archive_category_id': 'UNKNOWN', 'needs_review': True})
    assert improves({'archive_category_id': 'UNKNOWN', 'needs_review': True}, old)


def test_own_request_body_supersedes_reference_attachment_source():
    previous = {'archive_category_id': 'EXTERNAL', 'needs_review': False,
                'classification_source': 'external_heading_or_signature'}
    candidate = {'archive_category_id': 'SELF', 'needs_review': False,
                 'original_title': '关于报送合成统计表的请示',
                 'classification_source': 'internal_body_context', 'source_evidence_level': 'body_context'}
    assert improves(previous, candidate)
    assert not improves({**previous, 'classification_source': 'body_issuer_label'}, candidate)
    assert not improves({**previous, 'classification_source': 'primary_external_document_code'}, candidate)
    assert not improves(previous, {**candidate, 'original_title': '关于合成事项的通知'})
    assert not improves(previous, {**candidate, 'source_evidence_level': 'title'})


def test_new_body_preview_rechecks_unchanged_attachment_inputs(tmp_path):
    from oa_knowledge.db.models import TitleReviewEvidence
    from oa_knowledge.title_screening import title_hash
    settings, engine = setup_case(tmp_path, '合成材料', '普通附件内容')
    assert refresh_classification(settings, engine)['unchanged'] == 1
    assert refresh_classification(settings, engine)['evaluated'] == 0
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem))
        db.add(TitleReviewEvidence(oa_item_key=row.oa_item_key, title_sha256=title_hash(row.title),
            payload_json=json.dumps({'source': 'oa_body_preview', 'body': '发文单位：合成监管局', 'body_truncated': False})))
        db.commit()
    result = refresh_classification(settings, engine)
    assert result['evaluated'] == result['improved'] == 1


@pytest.mark.parametrize('later_revision', [None, 'five-category-source-20'])
def test_older_rule_or_title_cache_cannot_override_attachment_decision(tmp_path, later_revision):
    from oa_knowledge.db.models import ArchiveClassificationPlan
    settings, engine = setup_case(tmp_path, '合成通知', '发文单位：合成集团')
    with Session(engine) as db:
        plan = db.scalar(select(ArchiveClassificationPlan))
        row = db.scalar(select(OAManifestItem))
        for fingerprint, decision in [('b' * 64, {'archive_category_id': 'SELF',
                'needs_review': False, 'library_revision': 'five-category-source-25'}),
                ('c' * 64, {'archive_category_id': 'UNKNOWN', 'needs_review': True,
                              'library_revision': later_revision})]:
            db.add(ArchiveClassificationResult(plan_id=plan.id, oa_item_key=row.oa_item_key,
                input_sha256=fingerprint, result_json=json.dumps(decision)))
            db.flush()
        db.commit()
    result = refresh_classification(settings, engine)
    assert result['conflict'] == 1
    assert result['improved'] == 0
    engine.dispose()


def test_refresh_only_queues_improvements_and_reuses_checkpoint(tmp_path):
    settings, engine = setup_case(tmp_path, '合成通知', '发文单位：合成集团')
    first = refresh_classification(settings, engine)
    assert first['improved'] == 1
    with Session(engine) as db:
        tasks = list(db.scalars(select(PipelineTask)))
        assert len(tasks) == 1 and tasks[0].stage == 'classify'
        assert tasks[0].status == 'local_queued'
    second = refresh_classification(settings, engine)
    assert second['evaluated'] == 0
    engine.dispose()


def test_refresh_retains_conflicting_resolved_decision(tmp_path):
    settings, engine = setup_case(tmp_path, '合成通知', '发文单位：合成集团')
    with Session(engine) as db:
        from oa_knowledge.db.models import ArchiveClassificationPlan
        plan = db.scalar(select(ArchiveClassificationPlan))
        row = db.scalar(select(OAManifestItem))
        db.add(ArchiveClassificationResult(plan_id=plan.id, oa_item_key=row.oa_item_key,
            input_sha256='0'*64, result_json=json.dumps({'archive_category_id':'SELF', 'needs_review':False})))
        db.commit()
    result = refresh_classification(settings, engine)
    assert result['conflict'] == 1
    with Session(engine) as db:
        assert len(list(db.scalars(select(ArchiveClassificationResult)))) == 1
        assert db.scalar(select(PipelineTask)) is None
    engine.dispose()


def test_refresh_preserves_manual_opinion(tmp_path):
    from oa_knowledge.db.models import TitleScreeningOverride
    settings, engine = setup_case(tmp_path, '合成通知', '发文单位：合成集团')
    with Session(engine) as db:
        row = db.scalar(select(OAManifestItem))
        db.add(TitleScreeningOverride(oa_item_key=row.oa_item_key, action='download',
            reason='synthetic manual review', previous_json='{}'))
        db.commit()
    result = refresh_classification(settings, engine)
    assert result['manual'] == 1 and result['evaluated'] == 0
    with Session(engine) as db:
        assert db.scalar(select(PipelineTask)) is None
    engine.dispose()



@pytest.mark.parametrize('concurrent_change', ['manual_skip', 'sender'])
def test_refresh_releases_writer_during_classification_and_discards_stale_candidate(tmp_path, monkeypatch, concurrent_change):
    import oa_knowledge.classification_refresh as refresh
    from oa_knowledge.db.models import TitleScreeningOverride
    settings, engine = setup_case(tmp_path, '合成通知', '发文单位：合成集团')
    original = refresh.classify_library_item
    def concurrent_manual_change(db, settings, row, **kwargs):
        # This independent writer must succeed while evidence is being read.
        with Session(engine) as other:
            other.connection().exec_driver_sql('PRAGMA busy_timeout=50')
            if concurrent_change == 'sender':
                other.get(OAManifestItem, row.id).sender = '合成经办'
            else:
                other.add(TitleScreeningOverride(oa_item_key=row.oa_item_key, action='skip',
                          reason='synthetic concurrent manual choice', previous_json='{}'))
            other.commit()
        return original(db, settings, row, **kwargs)
    monkeypatch.setattr(refresh, 'classify_library_item', concurrent_manual_change)
    counts = refresh.refresh_classification(settings, engine)
    assert counts['improved'] == 0
    with Session(engine) as db:
        assert db.scalar(select(PipelineTask)) is None
        assert db.scalar(select(ArchiveClassificationResult)) is None
    monkeypatch.setattr(refresh, 'classify_library_item', original)
    retried = refresh.refresh_classification(settings, engine)
    assert retried['manual' if concurrent_change == 'manual_skip' else 'improved'] == 1
    engine.dispose()
