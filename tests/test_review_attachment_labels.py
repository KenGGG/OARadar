from types import SimpleNamespace
import os
import pytest

from oa_knowledge.collector.review import visible_attachment_labels
from oa_knowledge.source_library import _review_primary_file_ids


def test_visible_labels_keep_text_ids_and_reject_zero_byte_or_unknown_roles():
    values = [
        {'filename': '合成正文.pdf (48KB)', 'attachment_key': '9007199254740993', 'role': 'official_body'},
        {'filename': '合成空白.pdf (0 B)', 'attachment_key': 'synthetic-zero', 'role': 'official_body'},
        {'filename': '合成附件.pdf', 'role': 'arbitrary'},
    ]
    page = SimpleNamespace(frames=[SimpleNamespace(evaluate=lambda script: values)])
    assert visible_attachment_labels(page) == [
        {'filename': '合成正文.pdf', 'attachment_key': '9007199254740993', 'role': 'official_body'}]


def file(identity, key='synthetic-key', name='合成正文.pdf', status='verified'):
    return SimpleNamespace(id=identity, attachment_key=key, original_name=name, download_status=status)


def payload(labels):
    return {'source': 'oa_body_preview', 'attachment_label_scope': 'visible_form_fields', 'attachment_labels': labels}


def test_primary_labels_match_this_items_exact_key_and_name():
    labels = [{'attachment_key': 'synthetic-key', 'filename': '合成正文.pdf (48KB)', 'role': 'official_body'}]
    assert _review_primary_file_ids([file(1)], payload(labels)) == {1}
    assert not _review_primary_file_ids([file(2, key='another-key')], payload(labels))
    assert not _review_primary_file_ids([file(3, name='不同的文件.pdf')], payload(labels))
    assert not _review_primary_file_ids([file(4, status='discovered')], payload(labels))
    assert not _review_primary_file_ids([file(5)], payload([{**labels[0], 'attachment_key': 0}]))


def test_unique_name_fallback_abstains_on_duplicate_or_conflicting_roles():
    labels = [{'filename': '合成正文.pdf', 'role': 'official_body'}]
    assert _review_primary_file_ids([file(1)], payload(labels)) == {1}
    assert not _review_primary_file_ids([file(1), file(2)], payload(labels))
    labels.append({'filename': '合成正文.pdf', 'role': 'official_attachment'})
    assert not _review_primary_file_ids([file(1)], payload(labels))
    assert not _review_primary_file_ids([file(1)], {'attachment_labels': labels})


@pytest.mark.skipif(not os.environ.get('OARADAR_TEST_CHROME'), reason='Explicit local Chrome executable required for offline DOM test')
def test_offline_dom_labels_do_not_click_or_fetch(tmp_path):
    from playwright.sync_api import sync_playwright
    html = '''<section><span fieldval='displayName:"正文"'></span><div id="attachmentDiv_main"><a _temp="/fileDownload.do?method=download" _id="9007199254740993" title="合成主文.pdf (24KB)">下载</a></div></section>
    <section><span fieldval='displayName:"附件"'></span><a _temp="/fileDownload.do?method=download" _id="synthetic-ref" title="合成参考.pdf">下载</a></section>
    <section><span fieldval='displayName:"正文"'></span><span fieldval='displayName:"附件"'></span><a _temp="/fileDownload.do?method=download" title="歧义文件.pdf">下载</a></section>
    <section><span fieldval='displayName:"正文";displayName:"附件"'></span><a _temp="/fileDownload.do?method=download" title="复合歧义文件.pdf">下载</a></section>
    <div class="cap4-attach"><span class="cap4-attach__left">正文</span><div class="cap4-attach__att"><span class="cap4-attach__aright">合成盖章版.pdf (12KB)</span></div></div>
    <div class="cap4-attach"><span class="cap4-attach__left">正文说明</span><div class="cap4-attach__att"><span class="cap4-attach__aright">不确定文件.pdf</span></div></div>
    <script>window.clicks=0;document.addEventListener('click',()=>{window.clicks++});</script>'''
    with sync_playwright() as playwright:
        browser_env = os.environ.copy()
        if os.name == 'nt' and os.environ.get('OARADAR_TEST_WINDOWS_PROFILE'):
            # Keep the real Windows identity available to Chrome while its
            # user data remains confined to this empty synthetic directory.
            browser_env['USERPROFILE'] = os.environ['OARADAR_TEST_WINDOWS_PROFILE']
        browser = playwright.chromium.launch_persistent_context(str(tmp_path / 'chrome'),
            executable_path=os.environ['OARADAR_TEST_CHROME'], headless=True,
            args=['--disable-background-networking'], env=browser_env, timeout=15_000)
        try:
            browser.set_default_timeout(5_000)
            page = browser.pages[0] if browser.pages else browser.new_page(); requests=[]
            page.route('**/*', lambda route: route.abort())
            page.on('request', lambda request: requests.append(request.url))
            page.set_content(html)
            labels = visible_attachment_labels(page)
            assert len(labels) == 3
            assert labels[0]['attachment_key'] == '9007199254740993'
            assert {v['filename'] for v in labels} == {'合成主文.pdf','合成参考.pdf','合成盖章版.pdf'}
            assert page.evaluate('window.clicks') == 0 and requests == []
        finally:
            browser.close()
