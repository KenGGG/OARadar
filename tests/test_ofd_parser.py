import zipfile
from types import SimpleNamespace
import pytest
import xml.etree.ElementTree as ET
from oa_knowledge.parsers.ofd_parser import parse_with_ofd
from oa_knowledge.parsers.format_router import detect_format
from oa_knowledge.parsers.eligibility import evaluate_eligibility


def test_positioned_fragments_reconstruct_issuer_and_date_in_reading_order():
    from oa_knowledge.parsers.ofd_parser import _page_text
    root = ET.fromstring('''<Page><Layer>
      <TextObject Boundary="18 30 18 5" Size="4"><TextCode X="0" Y="4">档案局</TextCode></TextObject>
      <TextObject Boundary="10 40 30 5" Size="4"><TextCode X="0" Y="4">2026年11月</TextCode></TextObject>
      <TextObject Boundary="10 30 8 5" Size="4"><TextCode X="0" Y="4">合成</TextCode></TextObject>
      <TextObject Boundary="80 40 12 5" Size="4"><TextCode X="0" Y="4">另列</TextCode></TextObject>
    </Layer></Page>''')
    assert _page_text(root) == '合成档案局\n2026年11月 另列'


@pytest.mark.parametrize('attributes', ['CTM="1 0 0 1 4 5"', 'ReadDirection="90"', 'Boundary="NaN 0 1 1"'])
def test_uncertain_layout_preserves_every_original_fragment(attributes):
    from oa_knowledge.parsers.ofd_parser import _page_text
    root = ET.fromstring(f'''<Page><TextObject {attributes} Size="4">
      <TextCode X="0" Y="4">合成</TextCode><TextCode X="8" Y="4">正文</TextCode>
    </TextObject></Page>''')
    assert _page_text(root) == '合成\n正文'


def fixture(path, text='合成文件正文', *, location='Pages/Page_0/Content.xml', extra=''):
    with zipfile.ZipFile(path, 'w') as out:
        out.writestr('OFD.xml', '<OFD><DocBody><DocRoot>Doc_0/Document.xml</DocRoot></DocBody></OFD>')
        out.writestr('Doc_0/Document.xml', f'<Document><Pages><Page BaseLoc="{location}"/></Pages></Document>')
        out.writestr('Doc_0/Pages/Page_0/Content.xml', f'<Page><Content><Layer><TextObject><TextCode>{text}</TextCode></TextObject>{extra}</Layer></Content></Page>')


def test_ofd_identified_by_container_and_delivers_page_text(tmp_path):
    source = tmp_path / 'synthetic.ofd (1M)'
    fixture(source)
    assert detect_format(source).actual_file_type == 'ofd'
    assert evaluate_eligibility(source).routing_hint == 'ofd'
    result = parse_with_ofd(source, tmp_path / 'output')
    assert '合成文件正文' in result.output_path.read_text(encoding='utf8')
    assert result.engine == 'ofd'


def test_truly_empty_page_is_preserved_as_blank(tmp_path):
    source = tmp_path / 'blank-page.ofd'
    with zipfile.ZipFile(source, 'w') as out:
        out.writestr('OFD.xml', '<OFD><DocRoot>Doc/Document.xml</DocRoot></OFD>')
        out.writestr('Doc/Document.xml', '<Document><Pages><Page ID="1" BaseLoc="Page.xml"/></Pages></Document>')
        out.writestr('Doc/Page.xml', '<Page><Content><Layer><PageBlock/></Layer></Content></Page>')
    result = parse_with_ofd(source, tmp_path / 'output')
    assert '原件空白页' in result.output_path.read_text(encoding='utf8')


def test_full_page_scan_allows_small_margins_only():
    from oa_knowledge.parsers.ofd_parser import _full_page_scan
    document = ET.fromstring('<Document><PhysicalBox>0 0 210 297</PhysicalBox></Document>')
    page = ET.fromstring('<Page><ImageObject Boundary="0 4 210 289" CTM="210 0 0 289 0 0"/></Page>')
    assert _full_page_scan(page, document) is page[0]
    page[0].set('Boundary', '0 30 210 289')
    assert _full_page_scan(page, document) is None


@pytest.mark.parametrize('text,extra,reason', [('', '', 'requires_ocr'), ('\ue123', '', 'requires_ocr'), ('合成', '<CompositeObject/>', 'composite'), ('合成', '<ImageObject ResourceID="404"/>', 'resource_missing')])
def test_incomplete_ofd_is_never_reported_success(tmp_path, text, extra, reason):
    source = tmp_path / 'synthetic.ofd'
    fixture(source, text, extra=extra)
    with pytest.raises(RuntimeError, match=reason):
        parse_with_ofd(source, tmp_path / 'output')


def test_ofd_rejects_reference_escape(tmp_path):
    source = tmp_path / 'synthetic.ofd'
    fixture(source, location='../../outside.xml')
    with pytest.raises(RuntimeError, match='unsafe_reference'):
        parse_with_ofd(source, tmp_path / 'output')


def test_text_annotations_are_preserved(tmp_path):
    source = tmp_path / 'annotated.ofd'
    with zipfile.ZipFile(source, 'w') as out:
        out.writestr('OFD.xml', '<OFD><DocRoot>Doc/Document.xml</DocRoot></OFD>')
        out.writestr('Doc/Document.xml', '<Document><Pages><Page ID="1" BaseLoc="Page.xml"/></Pages><Annotations>Annotations.xml</Annotations></Document>')
        out.writestr('Doc/Page.xml', '<Page><TextCode>合成主文</TextCode></Page>')
        out.writestr('Doc/Annotations.xml', '<Annotations><Page PageID="1"><FileLoc>Note.xml</FileLoc></Page></Annotations>')
        out.writestr('Doc/Note.xml', '<PageAnnot><Annot><TextCode>合成批注</TextCode></Annot></PageAnnot>')
    result = parse_with_ofd(source, tmp_path / 'output')
    assert '合成批注' in result.output_path.read_text(encoding='utf8')


@pytest.mark.parametrize('composite', [False, True])
def test_annotation_image_is_exported_with_text(tmp_path, composite):
    from io import BytesIO
    from PIL import Image

    source = tmp_path / 'annotation-image.ofd'
    image = BytesIO()
    Image.new('RGB', (2, 2), 'red').save(image, format='PNG')
    with zipfile.ZipFile(source, 'w') as out:
        out.writestr('OFD.xml', '<OFD><DocRoot>Doc/Document.xml</DocRoot></OFD>')
        out.writestr('Doc/Document.xml', '<Document><Pages><Page ID="1" BaseLoc="Page.xml"/></Pages><Annotations>Annotations.xml</Annotations><DocumentRes>Res.xml</DocumentRes></Document>')
        out.writestr('Doc/Page.xml', '<Page><TextCode>合成主文</TextCode></Page>')
        out.writestr('Doc/Annotations.xml', '<Annotations><Page PageID="1"><FileLoc>Note.xml</FileLoc></Page></Annotations>')
        picture = '<ImageObject ResourceID="7"/>'
        annotation = '<CompositeObject ResourceID="8"/>' if composite else picture
        unit = f'<CompositeGraphicUnit ID="8"><Content><PageBlock>{picture}</PageBlock></Content></CompositeGraphicUnit>' if composite else ''
        out.writestr('Doc/Note.xml', f'<PageAnnot><Annot><TextCode>合成批注</TextCode>{annotation}</Annot></PageAnnot>')
        out.writestr('Doc/Res.xml', f'<Res><MultiMedia ID="7" Type="Image"><MediaFile>Note.png</MediaFile></MultiMedia>{unit}</Res>')
        out.writestr('Doc/Note.png', image.getvalue())
    result = parse_with_ofd(source, tmp_path / 'output')
    markdown = result.output_path.read_text(encoding='utf8')
    assert '合成批注' in markdown and '![原文批注图片](images/image-1.png)' in markdown
    with Image.open(result.output_path.parent / 'images/image-1.png') as exported:
        assert exported.getpixel((0, 0)) == (255, 0, 0)


def test_ofd_internal_depth_limit_is_not_bypassed(tmp_path):
    source = tmp_path / 'deep.ofd'
    location = 'a/' * 11 + 'Content.xml'
    fixture(source, location=location)
    with pytest.raises(RuntimeError, match='depth_limit_reached'):
        parse_with_ofd(source, tmp_path/'output')
