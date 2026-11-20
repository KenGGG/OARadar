from types import SimpleNamespace
import pytest
from oa_knowledge.source_library import _title_primary_file_ids


def source(identity, name, status='verified'):
    return SimpleNamespace(id=identity, original_name=name, file_role='official_attachment', download_status=status)


def test_exact_main_title_discards_only_display_metadata():
    files = [source(1, '关于合成事项的通知.pdf (5M)'), source(2, '参考材料.pdf')]
    assert _title_primary_file_ids(files, '【文件传阅】关于合成事项的通知(由甲原发)(由乙原发)') == {1}


@pytest.mark.parametrize('title,files', [
    ('关于合成事项的通知', [source(1, '关于合成事项的通知.pdf'), source(2, '关于合成事项的通知.docx')]),
    ('关于合成事项的通知（两文合办）', [source(1, '关于合成事项的通知（两文合办）.pdf')]),
    ('关于合成事项的通知', [source(1, '关于合成事项的通知（修订版）.pdf')]),
    ('关于合成事项的通知', [source(1, '关于合成事项的通知.pdf', 'pending')]),
    ('关于合成事项的通知', [source(1, '关于另一合成事项的通知.pdf')]),
])
def test_ambiguous_versioned_unverified_and_thematic_matches_never_choose_main(title, files):
    assert not _title_primary_file_ids(files, title)
