import hashlib
import json
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.db.models import ArchivedFile, ContentObject, OAManifestItem, ParseArtifact, ParseJob
from oa_knowledge.source_library import classify_library_item
from test_source_library import setup_case
from test_library_review_evidence import add_preview


@pytest.mark.parametrize('combined', [True, False])
@pytest.mark.parametrize('mapped', [True, False])
@pytest.mark.parametrize('named', [True, False, 'district_alias'])
def test_merged_dispatch_preserves_other_primary_documents(tmp_path, combined, mapped, named):
    other_name = '合成档案局' if mapped else '澄川开发区合成档案局'
    displayed_name = '区合成档案局' if named == 'district_alias' and not mapped else other_name
    title = '合成监管局关于合成事项的通知；' + displayed_name + '关于合成事项的通知' if combined and named else '关于合成事项的通知'
    title += '（两文合办）' if combined else ''
    settings, engine = setup_case(tmp_path, title, '发文单位：合成监管局')
    with Session(engine) as db:
        from oa_knowledge.db.models import ArchiveClassificationPlan
        plan = db.scalar(select(ArchiveClassificationPlan))
        spec = json.loads(plan.spec_json)
        if mapped:
            spec['mappings']['external_organizations'].append(dict(
                id='E2', name=other_name, issuer_name_pattern=other_name, document_code_pattern='合档'))
        plan.spec_json = json.dumps(spec, ensure_ascii=False)
        source = db.scalar(select(ArchivedFile))
        source.file_role = 'official_body'
        original_artifact = db.scalar(select(ParseArtifact))
        text = '# ' + other_name + '文件\n关于合成事项的通知\n合成正文'
        if mapped:
            text += '\n发文单位：' + other_name
        path = settings.cache_root / 'other-primary.md'
        path.write_text(text, encoding='utf8')
        raw = b'synthetic other primary document'
        (settings.data_root / 'other-primary.pdf').write_bytes(raw)
        digest = hashlib.sha256(raw).hexdigest()
        content = ContentObject(sha256=digest, size_bytes=len(raw))
        db.add(content); db.flush()
        other = ArchivedFile(oa_item_id=source.oa_item_id, attachment_key='other-primary',
            original_name='另一合办通知.pdf', local_relpath='other-primary.pdf', sha256=digest,
            download_status='verified', file_role='official_attachment', source_container_key='synthetic',
            content_object_id=content.id)
        db.add(other); db.flush()
        job = ParseJob(file_id=other.id, engine='synthetic', engine_version='1', config_hash='d'*64, status='completed')
        db.add(job); db.flush()
        artifact = ParseArtifact(parse_job_id=job.id, content_object_id=content.id, source_sha256=digest,
            engine=original_artifact.engine, engine_version=original_artifact.engine_version,
            config_hash='d'*64, lifecycle_status='valid', output_relpath='other-primary.md',
            product_sha256=hashlib.sha256(path.read_bytes()).hexdigest(), quality_score=1)
        db.add(artifact); db.flush(); content.active_parse_artifact_id = artifact.id
        result = classify_library_item(db, settings, db.scalar(select(OAManifestItem)))
        assert result['archive_category_id'] == 'EXTERNAL'
        assert not result['needs_review']
        if combined and (mapped or named):
            assert set(result['source_organizations']) == {'合成监管局', other_name}
            assert result['archive_organization'] is None
        else:
            assert result['archive_organization'] == '合成监管局'
        if combined and not mapped and named is True:
            spec['mappings']['group_organizations'][0]['issuer_name_pattern'] = other_name
            plan.spec_json = json.dumps(spec, ensure_ascii=False)
            plan.source_sha256 = hashlib.sha256(plan.spec_json.encode()).hexdigest()
            mixed = classify_library_item(db, settings, db.scalar(select(OAManifestItem)))
            assert mixed['archive_category_id'] == 'UNKNOWN'
            assert mixed['needs_review']
            spec['mappings']['group_organizations'].clear()
            for suffix in ['甲', '乙']:
                spec['mappings']['external_organizations'].append(dict(
                    id='外部' + suffix, name='合成机构' + suffix, issuer_name_pattern=other_name,
                    document_code_pattern='档' + suffix))
            plan.spec_json = json.dumps(spec, ensure_ascii=False)
            plan.source_sha256 = hashlib.sha256(plan.spec_json.encode()).hexdigest()
            ambiguous = classify_library_item(db, settings, db.scalar(select(OAManifestItem)))
            assert ambiguous['archive_category_id'] == 'UNKNOWN'
            assert ambiguous['needs_review']


@pytest.mark.parametrize('mechanism', ['form_labels', 'title_filename', 'ambiguous_title', 'explicit_other_body', 'explicit_labeled_other_body', 'weak_title_main'])
def test_explicit_form_main_file_resolves_conflicting_reference(tmp_path, mechanism):
    settings, engine = setup_case(tmp_path, '【文件传阅】关于合成事项的通知', '发文单位：合成监管局')
    with Session(engine) as db:
        source = db.scalar(select(ArchivedFile))
        source.attachment_key = 'synthetic-main'
        original_artifact = db.scalar(select(ParseArtifact))
        text = '发文单位：合成集团'
        path = settings.cache_root / 'synthetic-reference.md'
        path.write_text(text, encoding='utf8')
        original = settings.data_root / 'synthetic-reference.pdf'
        original.write_bytes(b'synthetic reference source')
        content = ContentObject(sha256=hashlib.sha256(original.read_bytes()).hexdigest(), size_bytes=original.stat().st_size)
        db.add(content); db.flush()
        reference = ArchivedFile(oa_item_id=source.oa_item_id, attachment_key='synthetic-reference',
            original_name='合成参考.pdf', local_relpath='synthetic-reference.pdf', sha256=content.sha256,
            download_status='verified', file_role='official_attachment', source_container_key='synthetic',
            content_object_id=content.id)
        db.add(reference); db.flush()
        job = ParseJob(file_id=reference.id, engine='synthetic', engine_version='1', config_hash='c' * 64, status='completed')
        db.add(job); db.flush()
        artifact = ParseArtifact(parse_job_id=job.id, content_object_id=content.id, source_sha256=content.sha256,
            engine=original_artifact.engine, engine_version=original_artifact.engine_version,
            config_hash='c' * 64, lifecycle_status='valid', output_relpath='synthetic-reference.md',
            product_sha256=hashlib.sha256(path.read_bytes()).hexdigest(), quality_score=1)
        db.add(artifact); db.flush(); content.active_parse_artifact_id=artifact.id
        row = db.scalar(select(OAManifestItem))
        assert classify_library_item(db, settings, row)['needs_review']
        if mechanism == 'form_labels':
            add_preview(db, row, '合成集团文件传阅单', attachment_label_scope='visible_form_fields',
                attachment_labels=[{'filename':source.original_name,'attachment_key':'synthetic-main','role':'official_body'}])
        else:
            source.original_name = '关于合成事项的通知.pdf'
            if mechanism == 'ambiguous_title':
                reference.original_name = '关于合成事项的通知.docx'
            elif mechanism == 'explicit_other_body':
                reference.file_role = 'official_body'
            elif mechanism == 'explicit_labeled_other_body':
                add_preview(db, row, '合成集团文件传阅单', attachment_label_scope='visible_form_fields',
                    attachment_labels=[{'filename':reference.original_name,'attachment_key':'synthetic-reference','role':'official_body'}])
            elif mechanism == 'weak_title_main':
                product = settings.cache_root / original_artifact.output_relpath
                product.write_text('合成正文未提供发文抬头', encoding='utf8')
                original_artifact.product_sha256 = hashlib.sha256(product.read_bytes()).hexdigest()
        result = classify_library_item(db, settings, row)
        if mechanism == 'ambiguous_title':
            assert result['needs_review']
            assert 'library_primary_basis' not in result
            return
        if mechanism in {'explicit_other_body', 'explicit_labeled_other_body', 'weak_title_main'}:
            assert result['archive_category_id'] == 'GROUP'
            assert 'library_primary_basis' not in result
            if mechanism == 'weak_title_main':
                assert result['library_title_match_fallback_file_ids'] == [str(source.id)]
            return
        assert result['archive_category_id'] == 'EXTERNAL'
        assert not result['needs_review']
        if mechanism == 'title_filename':
            assert result['library_primary_basis'] == 'exact_title_filename'
            assert result['library_primary_file_ids'] == [str(source.id)]
