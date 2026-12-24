import zipfile
from oa_knowledge.parsers.archive_parser import _members, _sync_metadata


def test_small_office_locks_are_skipped_without_skipping_real_members(tmp_path):
    source = tmp_path / 'synthetic.zip'
    with zipfile.ZipFile(source, 'w') as archive:
        archive.writestr('folder/~$synthetic.docx', b'synthetic-lock')
        archive.writestr('folder/synthetic.txt', b'synthetic business content')
    target = tmp_path / 'extracted'
    target.mkdir()
    members = [(name, path.read_bytes()) for name, path in _members(source, target, {'files': 0, 'bytes': 0}, 0)]
    assert members == [('folder/synthetic.txt', b'synthetic business content')]
    assert not list(target.iterdir())


def test_lock_name_alone_cannot_exclude_large_or_unrelated_content():
    assert _sync_metadata('folder/~$synthetic.DOCX', 162)
    assert not _sync_metadata('folder/~$synthetic.docx', 2048)
    assert not _sync_metadata('folder/~$synthetic.pdf', 162)
    assert not _sync_metadata('folder/synthetic.docx', 162)
