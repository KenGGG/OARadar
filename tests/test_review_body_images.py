import importlib.util
from pathlib import Path
import pytest

spec = importlib.util.spec_from_file_location('recover_review_body_images', Path(__file__).resolve().parents[1] / 'tools/recover_review_body_images.py')
module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)


def test_only_explicit_same_origin_body_image_endpoints_are_returned():
    body = '&lt;p&gt;&lt;img\xa0src="/seeyon/fileUpload.do?method=showRTE&amp;fileId=-900000000000000001&amp;createDate=2026-11-05" /&gt;&lt;/p&gt;'
    result = module.body_images(body, 'https://oa.example.invalid')
    assert len(result) == 1
    assert result[0]['file_id_text'] == '-900000000000000001'
    assert 'type=image' in result[0]['url']


def test_thumbnail_parameters_never_limit_the_downloaded_original():
    result = module.body_images('<img src="/seeyon/fileUpload.do?method=showRTE&amp;fileId=1&amp;w=50&amp;h=30">', 'https://oa.example.invalid')
    assert 'w=' not in result[0]['url'] and 'h=' not in result[0]['url']


@pytest.mark.parametrize('src', [
    'https://other.example.invalid/seeyon/fileUpload.do?method=showRTE&amp;fileId=1',
    '/seeyon/fileUpload.do?method=delete&amp;fileId=1',
    '/seeyon/fileUpload.do?method=showRTE&amp;fileId=1&amp;fileId=2',
    '/seeyon/other.do?method=showRTE&amp;fileId=1',
    'javascript:alert(1)', 'file:///C:/private.png',
])
def test_unrelated_destinations_or_mutating_methods_are_never_requested(src):
    assert not module.body_images('<img src="' + src + '">', 'https://oa.example.invalid')


def test_image_budget_does_not_silently_drop_additional_children():
    body = ''.join('<img src="/seeyon/fileUpload.do?method=showRTE&amp;fileId=' + str(n) + '">' for n in range(6))
    with pytest.raises(ValueError, match='limit_reached'):
        module.body_images(body, 'https://oa.example.invalid')
