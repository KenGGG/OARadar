import io
import zipfile
import pytest
from PIL import Image
from oa_knowledge.parsers.ofd_parser import parse_with_ofd


def raster_fixture(path, *, count=2, attributes='', extra=''):
    pixels=io.BytesIO();Image.new('RGB',(100,200),'white').save(pixels,format='PNG')
    with zipfile.ZipFile(path,'w') as z:
        z.writestr('OFD.xml','<OFD><DocRoot>Doc/Document.xml</DocRoot></OFD>')
        pages=''.join(f'<Page ID="{n}" BaseLoc="Page{n}.xml"/>' for n in range(count))
        z.writestr('Doc/Document.xml', '<Document><CommonData><PageArea><PhysicalBox>0 0 100 200</PhysicalBox></PageArea></CommonData><DocumentRes>Res.xml</DocumentRes><Pages>'+pages+'</Pages></Document>')
        z.writestr('Doc/Res.xml','<Res><MultiMedia ID="1" Type="Image"><MediaFile>scan.png</MediaFile></MultiMedia></Res>')
        z.writestr('Doc/scan.png',pixels.getvalue())
        for n in range(count):
            attrs=attributes or 'Boundary="0 0 100 200" CTM="100 0 0 200 0 0"'
            z.writestr(f'Doc/Page{n}.xml', f'<Page><Layer><ImageObject ResourceID="1" {attrs}/>{extra}</Layer></Page>')


def test_every_raster_page_is_recognized_and_original_images_are_retained(tmp_path):
    source=tmp_path/'synthetic.ofd';raster_fixture(source)
    calls=[]
    def ocr(data, output):
        calls.append((data,output.name));return '合成理论正文以及合成文件的完整识别内容。'*8
    result=parse_with_ofd(source,tmp_path/'out',ocr_image=ocr)
    text=result.output_path.read_text(encoding='utf8')
    assert len(calls)==2 and calls[0][0]==calls[1][0]
    assert calls[0][1]=='page-0001' and calls[1][1]=='page-0002'
    assert '第 1 页' in text and '第 2 页' in text and result.image_count==2
    assert 'local_windows_ocr_text' in result.warnings
    for path in (tmp_path/'out/images').glob('*.png'):
        with Image.open(path) as image: assert image.size==(100,200)


def test_a_missing_page_result_never_becomes_a_successful_document(tmp_path):
    source=tmp_path/'synthetic.ofd';raster_fixture(source)
    calls=[]
    def ocr(data, output):
        calls.append(output);return '合成完整识别内容。'*10 if len(calls)==1 else ''
    with pytest.raises(RuntimeError,match='low_quality'):
        parse_with_ofd(source,tmp_path/'out',ocr_image=ocr)
    assert not (tmp_path/'out/document.md').exists()


def test_explicit_no_body_scan_keeps_the_page_image(tmp_path):
    source = tmp_path / 'synthetic.ofd'
    raster_fixture(source, count=1)
    result = parse_with_ofd(source, tmp_path / 'out', ocr_image=lambda *_: '（ 此 页 无 正 文 ）\n识别残片')
    text = result.output_path.read_text(encoding='utf8')
    assert '（此页无正文）' in text and '识别残片' not in text
    assert result.image_count == 1


@pytest.mark.parametrize('attributes,extra', [
    ('Boundary="0 0 90 200" CTM="90 0 0 200 0 0"',''),
    ('Boundary="0 0 100 200" CTM="0 100 -200 0 0 0"',''),
    ('Boundary="0 0 100 200" CTM="100 0 0 200 0 0"','<PathObject/>'),
    ('Boundary="0 0 100 200" CTM="100 0 0 200 0 0"','<Clips/>'),
])
def test_partial_transformed_or_vector_pages_require_a_real_renderer(tmp_path,attributes,extra):
    source=tmp_path/'synthetic.ofd';raster_fixture(source,attributes=attributes,extra=extra)
    def forbidden(*args):raise AssertionError('unverified page must not enter OCR')
    with pytest.raises(RuntimeError,match='requires_ocr'):
        parse_with_ofd(source,tmp_path/'out',ocr_image=forbidden)


def test_real_pipeline_dispatch_uses_the_local_ocr_adapter(tmp_path, monkeypatch):
    import hashlib
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from oa_knowledge.db.models import ArchivedFile, ContentObject, ParseJob
    from oa_knowledge.pipeline import ParsePipeline
    from oa_knowledge.runtime_paths import resolve_original_path
    from test_source_library import setup_case
    settings, engine=setup_case(tmp_path,'合成事项','旧合成文本')
    with Session(engine) as db:
        f=db.scalar(select(ArchivedFile));path=resolve_original_path(settings,f.local_relpath)
        raster_fixture(path);digest=hashlib.sha256(path.read_bytes()).hexdigest()
        f.sha256=digest;f.size_bytes=path.stat().st_size
        c=db.get(ContentObject,f.content_object_id);c.sha256=digest;c.active_parse_artifact_id=None
        db.commit();identity=f.id
    calls=[]
    def ocr(data, output):
        calls.append(output);return '合成识别正文。'*20
    monkeypatch.setattr('oa_knowledge.parsers.windows_ocr.image_text',ocr)
    pipeline=ParsePipeline(settings,engine);job_id=pipeline.enqueue(identity);result=pipeline.run(job_id)
    assert len(calls)==2 and result.engine=='ofd'
    assert '第 2 页' in result.output_path.read_text(encoding='utf8')
    with Session(engine) as db: assert db.get(ParseJob,job_id).engine_version==result.engine_version
