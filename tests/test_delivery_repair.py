import hashlib
from sqlalchemy import select
from sqlalchemy.orm import Session
from oa_knowledge.delivery_repair import repair_local_delivery
from oa_knowledge.db.models import ArchivedFile, ParseJob, PipelineTask, MarkdownExport
from test_source_library import setup_case


def test_unsupported_original_stays_in_delivery_denominator(tmp_path):
    settings, engine = setup_case(tmp_path, '合成事项', '合成正文')
    with Session(engine) as db:
        source = db.scalar(select(ArchivedFile))
        path = settings.data_root / 'originals/synthetic.mp4'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'synthetic video')
        source.local_relpath = path.relative_to(settings.data_root).as_posix()
        source.original_name = 'synthetic.mp4'
        source.sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
        source.size_bytes = path.stat().st_size
        source.content_object_id = None
        db.commit()
    report = repair_local_delivery(settings, engine)
    assert report['counts']['unsupported_original'] == 1
    with Session(engine) as db:
        assert db.scalar(select(ParseJob).where(ParseJob.engine == 'format_gate')).status == 'unsupported'
        assert db.scalar(select(PipelineTask)) is None
    assert path.read_bytes() == b'synthetic video'
    repair_local_delivery(settings, engine)
    assert len(list((settings.runtime_root / 'delivery-repairs').glob('*/before.db'))) == 2
    engine.dispose()


def test_rejected_parse_product_is_not_reused_as_completed(tmp_path):
    from test_source_markdown_service import _seed
    from oa_knowledge.db.models import ParseArtifact
    from oa_knowledge.pipeline import ParsePipeline
    settings, engine, source_id, _ = _seed(tmp_path)
    with Session(engine) as db:
        artifact = db.scalar(select(ParseArtifact))
        artifact.lifecycle_status = 'rejected'
        job_id = artifact.parse_job_id
        db.commit()
    selected = ParsePipeline(settings, engine).enqueue(source_id, engine='synthetic')
    assert selected == job_id
    with Session(engine) as db:
        assert db.get(ParseJob, job_id).status == 'queued'
    engine.dispose()


def test_missing_image_cache_is_reparsed_instead_of_counted_as_success(tmp_path, monkeypatch):
    from oa_knowledge.db.models import ParseArtifact
    settings, engine = setup_case(tmp_path, '合成事项', '合成正文 [图片未嵌入：synthetic]')
    calls = []
    monkeypatch.setattr('oa_knowledge.parsers.libreoffice_parser.office_executable', lambda: 'synthetic-office')
    monkeypatch.setattr('oa_knowledge.pipeline.ParsePipeline.enqueue', lambda self, identity, **kwargs: calls.append(kwargs.get('engine')))
    # The synthetic original is named .docx to exercise the repair selector.
    with Session(engine) as db:
        source = db.scalar(select(ArchivedFile))
        source.original_name = 'synthetic.docx'
        db.commit()
    report = repair_local_delivery(settings, engine)
    assert report['counts']['cached_parse_incomplete'] == 1
    assert report['counts'].get('published_cached', 0) == 0
    assert calls == ['libreoffice']
    engine.dispose()
