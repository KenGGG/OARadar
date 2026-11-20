import hashlib
from pathlib import Path
from urllib.parse import unquote
import pytest
from oa_knowledge.source_markdown.image_assets import stage_parser_images, _path_units
from oa_knowledge.markdown_export.publisher import IMAGE_LINK, publish_markdown
from oa_knowledge.markdown_export.service import rewrite_parser_asset_links


def test_long_library_path_keeps_every_image_byte_and_working_link(tmp_path):
    parent = tmp_path / 'published'
    while _path_units(parent.resolve()) < 222:
        width = min(60, 221 - _path_units(parent.resolve()))
        if width <= 0:
            break
        parent /= '合' * width
    parent.mkdir(parents=True)
    source = tmp_path / 'parse'; (source / 'images').mkdir(parents=True)
    first = b'synthetic image one'; second = b'synthetic image two'
    (source / 'images' / 'long-synthetic-image-001.png').write_bytes(first)
    (source / 'images' / 'long-synthetic-image-002.png').write_bytes(second)
    parsed = source / 'document.md'
    body = '![first](images/long-synthetic-image-001.png)\n![second](images/long-synthetic-image-002.png)'
    parsed.write_text(body, encoding='utf8')
    assets = tmp_path / 'staged'; assets.mkdir()
    destination = parent / 'report.pdf.md'
    body = stage_parser_images(body, parsed, destination, assets, windows=True)
    body = rewrite_parser_asset_links(body, destination, assets)
    content = '---\nsource_sha256: ' + 'a'*64 + '\n---\n' + body
    publish_markdown(destination, content, 'a'*64, assets)
    links = IMAGE_LINK.findall(destination.read_text(encoding='utf8'))
    assert len(links) == 2 and '![first]' in content and '![second]' in content
    products = [destination.parent / unquote(link) for link in links]
    assert all(_path_units(path) <= 259 for path in products)
    assert {hashlib.sha256(path.read_bytes()).hexdigest() for path in products} == {
        hashlib.sha256(first).hexdigest(), hashlib.sha256(second).hexdigest()}
    assert not list(parent.glob('.md-*'))


def test_compaction_never_accepts_parser_image_traversal(tmp_path):
    parsed = tmp_path / 'parse' / 'document.md'; parsed.parent.mkdir()
    assets = tmp_path / 'assets'; assets.mkdir()
    with pytest.raises(ValueError, match='unsafe parser image path'):
        stage_parser_images('![](../outside.png)', parsed, tmp_path/'report.md', assets, windows=True)
