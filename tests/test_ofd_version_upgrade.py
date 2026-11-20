import hashlib
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.db.models import ArchivedFile, ContentObject, ParseArtifact, ParseJob
from oa_knowledge.pipeline import ParsePipeline
from oa_knowledge.parsers.ofd_parser import VERSION
from oa_knowledge.runtime_paths import resolve_original_path
from test_source_library import setup_case
from test_ofd_parser import fixture


@pytest.mark.parametrize('status,error_code', [
    ('skipped', 'ofd_page_requires_ocr'),
    ('unsupported', 'ofd_member_size_limit'),
])
def test_an_old_ofd_failure_is_retried_once_per_implementation(tmp_path, status, error_code):
    settings, engine = setup_case(tmp_path, '合成事项', '旧合成解析文本')
    with Session(engine) as db:
        source=db.scalar(select(ArchivedFile));original=resolve_original_path(settings,source.local_relpath)
        fixture(original)
        digest=hashlib.sha256(original.read_bytes()).hexdigest()
        source.sha256=digest;source.size_bytes=original.stat().st_size
        content=db.get(ContentObject,source.content_object_id);content.sha256=digest;content.active_parse_artifact_id=None
        job=db.scalar(select(ParseJob));job.engine='ofd';job.engine_version='unknown'
        job.status=status;job.error_code=error_code
        db.commit();identity=job.id;file_id=source.id
    pipeline=ParsePipeline(settings,engine)
    assert pipeline.enqueue(file_id)==identity
    with Session(engine) as db:
        job=db.get(ParseJob,identity);assert job.status=='queued' and job.engine_version==VERSION
        job.status=status;job.error_code=error_code;db.commit()
    assert pipeline.enqueue(file_id)==identity
    with Session(engine) as db:assert db.get(ParseJob,identity).status==status


def test_old_ofd_active_and_shared_products_do_not_mask_layout_upgrade(tmp_path):
    settings, engine = setup_case(tmp_path, '合成事项', '旧合成解析文本')
    with Session(engine) as db:
        source = db.scalar(select(ArchivedFile))
        original = resolve_original_path(settings, source.local_relpath)
        extra = '<TextObject Boundary="8 0 12 5" Size="4"><TextCode X="0" Y="4">档案局</TextCode></TextObject>'
        fixture(original, text='合成', extra=extra)
        # Position the first object too; the fixture intentionally defaults to
        # unpositioned runs for the parser's lossless fallback tests.
        import zipfile
        with zipfile.ZipFile(original) as z:
            members = {n: z.read(n) for n in z.namelist()}
        page = 'Doc_0/Pages/Page_0/Content.xml'
        members[page] = members[page].replace(b'<TextObject>', b'<TextObject Boundary="0 0 8 5" Size="4">').replace(
            b'<TextCode>', b'<TextCode X="0" Y="4">')
        with zipfile.ZipFile(original, 'w') as z:
            for name, data in members.items():
                z.writestr(name, data)
        digest = hashlib.sha256(original.read_bytes()).hexdigest()
        source.sha256 = digest; source.size_bytes = original.stat().st_size
        content = db.get(ContentObject, source.content_object_id)
        content.sha256 = digest; content.size_bytes = source.size_bytes
        old = db.scalar(select(ParseArtifact))
        old.engine = 'ofd'; old.engine_version = 'ofd-text-v1'; old.source_sha256 = digest
        job = db.get(ParseJob, old.parse_job_id)
        job.engine = 'ofd'; job.engine_version = 'ofd-text-v1'; job.status = 'completed'
        db.add(ParseArtifact(parse_job_id=job.id, content_object_id=content.id,
            source_sha256=digest, engine='ofd', engine_version='ofd-text-v1',
            config_hash='e'*64, lifecycle_status='valid', output_relpath=old.output_relpath,
            product_sha256=old.product_sha256, quality_score=old.quality_score))
        db.commit(); file_id = source.id
    pipeline = ParsePipeline(settings, engine)
    job_id = pipeline.enqueue(file_id)
    with Session(engine) as db:
        assert db.get(ParseJob, job_id).status == 'queued'
    result = pipeline.run(job_id)
    assert result.engine_version == VERSION
    assert '合成档案局' in result.output_path.read_text(encoding='utf8')
