import json
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.classification_refresh import improves, refresh_classification
from oa_knowledge.db.models import ArchiveClassificationResult, OAManifestItem, PipelineTask
from test_source_library import setup_case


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



def test_refresh_releases_writer_during_classification_and_discards_stale_candidate(tmp_path, monkeypatch):
    import oa_knowledge.classification_refresh as refresh
    from oa_knowledge.db.models import ArchiveClassificationPlan
    settings, engine = setup_case(tmp_path, '合成通知', '发文单位：合成集团')
    original = refresh.classify_library_item
    def concurrent_manual_change(db, settings, row, **kwargs):
        # This independent writer must succeed while evidence is being read.
        with Session(engine) as other:
            other.connection().exec_driver_sql('PRAGMA busy_timeout=50')
            other.add(TitleScreeningOverride(oa_item_key=row.oa_item_key, action='skip',
                      reason='synthetic concurrent manual choice', previous_json='{}'))
            other.commit()
        return original(db, settings, row, **kwargs)
    from oa_knowledge.db.models import TitleScreeningOverride
    monkeypatch.setattr(refresh, 'classify_library_item', concurrent_manual_change)
    counts = refresh.refresh_classification(settings, engine)
    assert counts['improved'] == 0
    with Session(engine) as db:
        assert db.scalar(select(PipelineTask)) is None
        assert db.scalar(select(ArchiveClassificationResult)) is None
    monkeypatch.setattr(refresh, 'classify_library_item', original)
    assert refresh.refresh_classification(settings, engine)['manual'] == 1
    engine.dispose()
