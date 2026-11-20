import hashlib
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.collector.detail import DirectAttachment, DetailCapture
from oa_knowledge.config import load_settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.migrate import upgrade_database
from oa_knowledge.db.models import ArchivedFile, OAItem, OAManifestItem, OnlineAuditItem, OnlineAuditRun, OperationJob, PipelineTask
from oa_knowledge.online_audit import AuditObservation, audit_view, execute_audit, observe_inventory_capture, resolve_inventory_alias, resume_audit, start_audit


def test_inventory_reads_ui_entries_without_file_bodies():
    capture = DetailCapture('https://synthetic.invalid/detail','collaboration',(),(),(
        DirectAttachment('-1','synthetic.pdf',None,None),
        DirectAttachment('cap4-widget:test','synthetic.pdf (1M)',None,None),
    ))
    observation = observe_inventory_capture(capture)
    assert observation.inventory_only and observation.recognized_attachments == 1
    assert observation.attachment_evidence[0][1] == '-1'
    assert observation.online_content_sha256 is None


def test_only_real_ids_can_authorize_supplement_and_manual_imports_are_protected(config_file):
    from types import SimpleNamespace
    from oa_knowledge.online_audit import confirmed_numeric_missing
    settings = load_settings(config_file)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    item = SimpleNamespace(oa_item_key='done:synthetic-manual')
    with Session(engine) as db:
        ui = AuditObservation(1, inventory_only=True, attachment_evidence=(('direct_attachment','cap4-widget:synthetic',None,None),))
        assert not confirmed_numeric_missing(settings, db, item, ui)
        real = AuditObservation(1, inventory_only=True, attachment_evidence=(('direct_attachment','-9000000000000000001',None,None),))
        assert confirmed_numeric_missing(settings, db, item, real) == {'-9000000000000000001'}
        parent = OAItem(oa_item_key=item.oa_item_key, title='synthetic', source_channel='done')
        db.add(parent);db.flush()
        db.add(ArchivedFile(oa_item_id=parent.id, attachment_key='manual-import:synthetic', original_name='synthetic.rar',
            file_role='direct_attachment', source_container_key='synthetic', download_status='verified'))
        db.flush()
        assert not confirmed_numeric_missing(settings, db, item, real)
    engine.dispose()


def test_verification_only_does_not_queue_speculative_downloads(config_file):
    import json
    settings = load_settings(config_file)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    with Session(engine) as db:
        db.add(OAManifestItem(oa_item_key='done:read-only', workitem_id_text='read-only', title='synthetic', list_page=1))
        db.commit()
    run_id = start_audit(settings, inventory_only=True)['run_id']
    with Session(engine) as db:
        run = db.get(OnlineAuditRun, run_id)
        job = db.get(OperationJob, run.job_id)
        parameters = json.loads(job.parameters_json)
        parameters['verification_only'] = True
        job.parameters_json = json.dumps(parameters)
        db.commit()
    execute_audit(settings, run_id, inspect_item=lambda _: AuditObservation(1,
        attachment_evidence=(('direct_attachment','synthetic-file',None,None),), inventory_only=True))
    with Session(engine) as db:
        assert db.scalar(select(OnlineAuditItem)).status == 'missing_download'
        assert not list(db.scalars(select(PipelineTask)))
    engine.dispose()


def test_online_mapping_failure_preserves_local_download_facts(config_file):
    settings = load_settings(config_file)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    payload = b'synthetic protected original'
    path = settings.data_root / 'originals/synthetic.doc'
    path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(payload)
    with Session(engine) as db:
        db.add(OAManifestItem(oa_item_key='done:synthetic-facts', title='synthetic', workitem_id_text='synthetic-facts', list_page=1))
        item = OAItem(oa_item_key='done:synthetic-facts', title='synthetic', source_channel='done')
        db.add(item); db.flush()
        db.add(ArchivedFile(oa_item_id=item.id, attachment_key='synthetic-file', original_name='synthetic.doc',
            source_container_key='root', depth=1, file_role='direct_attachment', download_status='verified',
            local_relpath='originals/synthetic.doc', size_bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest()))
        db.commit()
    run_id = start_audit(settings, inventory_only=True)['run_id']
    def fail(item):
        raise ValueError('Online attachment identity is ambiguous; manual verification required')
    execute_audit(settings, run_id, inspect_item=fail)
    with Session(engine) as db:
        row = db.scalar(select(OnlineAuditItem))
        assert row.downloaded_attachments == row.database_attachments == 1
        assert row.local_evidence_json != '[]'
    engine.dispose()


def test_full_widget_name_uses_verified_local_identity_without_collapsing_two_files(config_file):
    import pytest
    settings = load_settings(config_file)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    with Session(engine) as db:
        item = OAItem(oa_item_key='done:synthetic-alias', title='synthetic', source_channel='done')
        db.add(item); db.flush()
        for key, name, content in [('one', 'synthetic-notice.doc', b'first synthetic file'), ('two', 'synthetic-enrollment.doc', b'second synthetic file')]:
            path = settings.data_root / 'originals' / (key + '.doc')
            path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(content)
            db.add(ArchivedFile(oa_item_id=item.id, attachment_key=key, original_name=name,
                source_container_key='collaboration:synthetic', depth=1, file_role='direct_attachment',
                download_status='verified', local_relpath='originals/' + key + '.doc',
                size_bytes=len(content), sha256=hashlib.sha256(content).hexdigest()))
        db.commit()
    capture = DetailCapture('https://synthetic.invalid/detail', 'collaboration', (), (), (
        DirectAttachment('cap4-widget:notice', 'synthetic-notice.doc', None, None, file_role='official_body'),
        DirectAttachment('one', 'synthetic-....doc', None, None),
        DirectAttachment('two', 'synthetic-....doc', None, None),
    ))
    resolve = lambda alias, matches, container: resolve_inventory_alias(settings, engine, 'done:synthetic-alias', alias, matches, container)
    observation = observe_inventory_capture(capture, resolve_alias=resolve)
    assert observation.recognized_attachments == 2
    assert {r[1] for r in observation.attachment_evidence} == {'one', 'two'}
    # A damaged original cannot supply identity evidence.
    (settings.data_root / 'originals/one.doc').write_bytes(b'changed synthetic file')
    with pytest.raises(ValueError, match='ambiguous'):
        observe_inventory_capture(capture, resolve_alias=resolve)
    engine.dispose()


def test_failed_item_flush_does_not_abort_the_whole_audit(config_file, monkeypatch):
    import oa_knowledge.online_audit as module
    settings = load_settings(config_file)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    with Session(engine) as db:
        for key in ('first', 'second'):
            db.add(OAManifestItem(oa_item_key=f'done:{key}', workitem_id_text=key, title='synthetic', list_page=1))
        db.commit()
    run_id = start_audit(settings, inventory_only=True)['run_id']
    def invalid_task(db, run, item):
        # Force a genuine failed ORM flush, which requires a rollback before
        # the failure can be recorded and the next item can be inspected.
        db.add(PipelineTask())
        db.flush()
    monkeypatch.setattr(module, '_enqueue_missing_download', invalid_task)
    def inspect(item):
        count = 1 if item.workitem_id_text == 'first' else 0
        evidence = (('direct_attachment', 'synthetic-attachment', None, None),) if count else ()
        return AuditObservation(count, attachment_evidence=evidence, inventory_only=True)
    execute_audit(settings, run_id, inspect_item=inspect)
    # Access failures get one bounded retry round; the successful second item
    # remains complete while the failed flush is retried.
    execute_audit(settings, run_id, inspect_item=inspect)
    with Session(engine) as db:
        run = db.get(OnlineAuditRun, run_id)
        assert run.status == 'completed'
        assert run.completed_items == 2
        assert db.scalar(select(OnlineAuditItem).where(OnlineAuditItem.workitem_id_text == 'second')).status == 'matched'
    engine.dispose()


def test_inventory_does_not_hide_extra_downloads_by_equal_hash(config_file):
    settings=load_settings(config_file);upgrade_database(settings.database_path)
    engine=create_db_engine(settings.database_path)
    payload=b'%PDF synthetic';digest=hashlib.sha256(payload).hexdigest()
    with Session(engine) as db:
        db.add_all([OAManifestItem(oa_item_key='done:1',workitem_id_text='1',title='synthetic',list_page=1),
                    OAManifestItem(oa_item_key='done:2',workitem_id_text='2',title='excluded',list_page=1,
                                   processing_status='skipped',matched_exclusion_keyword='manual:test')])
        item=OAItem(oa_item_key='done:1',workitem_id_text='1',title='synthetic',source_channel='done')
        db.add(item);db.flush()
        for key in ['-1','-2']:
            rel='originals/synthetic/'+key+'.pdf';path=settings.data_root/rel;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(payload)
            db.add(ArchivedFile(oa_item_id=item.id,attachment_key=key,original_name='synthetic.pdf',file_role='direct_attachment',source_container_key='collaboration:1',depth=1,download_status='verified',sha256=digest,size_bytes=len(payload),local_relpath=rel))
        db.commit()
    run=start_audit(settings,inventory_only=True)['run_id']
    def inspect(item):
        return AuditObservation(1,attachment_evidence=(('direct_attachment','-1',None,None),),inventory_only=True)
    execute_audit(settings,run,inspect_item=inspect,max_items=1)
    execute_audit(settings,run,inspect_item=inspect)
    with Session(engine) as db:
        rows={i.oa_item_key:i for i in db.scalars(select(OnlineAuditItem).where(OnlineAuditItem.run_id==run))}
        assert rows['done:1'].downloaded_attachments==2
        assert rows['done:1'].status=='historical_retained'
        assert rows['done:1'].comparison_reason.startswith('inventory_only:')
        assert rows['done:2'].comparison_reason=='inventory_only:excluded_from_download'
        assert not list(db.scalars(select(PipelineTask)))
    engine.dispose()


def test_resume_failed_audit_keeps_completed_results(config_file):
    settings = load_settings(config_file)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    with Session(engine) as db:
        db.add(OAManifestItem(oa_item_key='done:resume', workitem_id_text='resume', title='synthetic', list_page=1))
        db.commit()
    run_id = start_audit(settings, inventory_only=True)['run_id']
    with Session(engine) as db:
        run = db.get(OnlineAuditRun, run_id)
        run.status = 'failed'
        db.get(OperationJob, run.job_id).status = 'failed'
        row = db.scalar(select(OnlineAuditItem))
        row.status = 'matched'
        db.commit()
    assert resume_audit(settings, run_id)['run_id'] == run_id
    with Session(engine) as db:
        assert db.scalar(select(OnlineAuditItem)).status == 'matched'
        assert db.get(OnlineAuditRun, run_id).status == 'queued'
    engine.dispose()


def test_inventory_depth_limit_never_matches(config_file):
    settings=load_settings(config_file);upgrade_database(settings.database_path);engine=create_db_engine(settings.database_path)
    with Session(engine) as db:
        db.add(OAManifestItem(oa_item_key='done:depth',workitem_id_text='depth',title='synthetic',list_page=1));db.commit()
    run=start_audit(settings,inventory_only=True)['run_id']
    execute_audit(settings,run,inspect_item=lambda _:AuditObservation(0,depth_limit_reached=True,attachment_evidence=(),inventory_only=True))
    with Session(engine) as db:
        assert db.scalar(select(OnlineAuditItem)).status=='depth_limit_reached'
    engine.dispose()


def test_overview_review_filter_excludes_policy_skips_and_links_archive(config_file):
    settings = load_settings(config_file)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    with Session(engine) as db:
        for key in ('review', 'excluded', 'access', 'missing', 'history'):
            db.add(OAManifestItem(oa_item_key=f'done:{key}', workitem_id_text=key, title='synthetic', list_page=1))
        archive = OAItem(oa_item_key='done:review', workitem_id_text='review', title='synthetic', source_channel='done')
        db.add(archive)
        db.commit()
        archive_id = archive.id
    run = start_audit(settings, inventory_only=True)['run_id']
    with Session(engine) as db:
        rows = {row.workitem_id_text: row for row in db.scalars(select(OnlineAuditItem))}
        rows['review'].status = 'content_unverified'
        rows['excluded'].status = 'content_unverified'
        rows['excluded'].comparison_reason = 'inventory_only:excluded_from_download'
        rows['access'].status = 'access_failed'
        rows['missing'].status = 'missing_download'
        rows['history'].status = 'historical_retained'
        db.commit()
    result = audit_view(settings, run, item_filter='review', item_page_size=10)
    assert result['item_pagination']['total'] == 1
    assert result['items'][0]['archive_item_id'] == archive_id
    assert result['excluded_items'] == 1
    assert result['status_counts']['content_unverified'] == 2
    for category in ('access_failed', 'missing_download', 'historical_retained'):
        result = audit_view(settings, run, item_filter=category, item_page_size=10)
        assert result['item_pagination']['total'] == 1
        assert result['items'][0]['status'] == category
    engine.dispose()
