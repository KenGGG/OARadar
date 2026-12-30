import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
import zipfile
import fitz
import pytest
from oa_knowledge.archive.writer import windows_io_path
from oa_knowledge.parsers import libreoffice_parser as parser


def test_word_conversion_timeout_increases_for_large_scans_and_stays_bounded():
    mib = 1024 * 1024
    assert parser._word_conversion_timeout(0) == 180
    assert parser._word_conversion_timeout(mib) == 180
    assert parser._word_conversion_timeout(4 * mib + 1) == 420
    assert parser._word_conversion_timeout(100 * mib) == 600


def test_word_repair_never_accepts_stale_destination_pdf(tmp_path, monkeypatch):
    source = tmp_path/'synthetic.docx'
    with zipfile.ZipFile(source, 'w') as out:
        out.writestr('[Content_Types].xml', '<Types/>')
        out.writestr('word/document.xml', '<document/>')
    original = source.read_bytes()
    output = tmp_path/'output'
    output.mkdir()
    (output/'document.pdf').write_bytes(b'stale incomplete conversion')
    monkeypatch.setattr(parser, 'office_executable', lambda: 'synthetic-office')
    monkeypatch.setattr(parser, 'restore_scan_pages', lambda source, pdf: 0)
    def convert(command, **kwargs):
        assert kwargs["timeout"] == 180
        destination = Path(command[command.index('--outdir')+1])
        assert destination != output
        with fitz.open() as document:
            document.new_page().insert_text((30,30), 'Synthetic verified conversion')
            document.save(destination/'document.pdf')
        return SimpleNamespace(returncode=0, stdout='', stderr='')
    monkeypatch.setattr(parser, '_run_office_process', convert)
    result = parser.word_to_pdf(source, output)
    with fitz.open(result) as document:
        assert 'Synthetic verified conversion' in document[0].get_text()
    assert source.read_bytes() == original


@pytest.mark.skipif(os.name != "nt", reason="Windows extended paths")
def test_word_profile_and_command_paths_are_local_even_for_extended_cache(tmp_path, monkeypatch):
    source = tmp_path / "sample.docx"
    with zipfile.ZipFile(source, "w") as out:
        out.writestr("[Content_Types].xml", "<Types/>")
        out.writestr("word/document.xml", "<document/>")
    output = windows_io_path(tmp_path / "测试 cache #1" / ("x" * 110) / ("y" * 110), allow_long_children=True)
    monkeypatch.setattr(parser, "office_executable", lambda: "synthetic-office")
    monkeypatch.setattr(parser, "restore_scan_pages", lambda source, pdf: 0)
    profiles = []

    def convert(command, **kwargs):
        profile = command[1].removeprefix("-env:UserInstallation=")
        destination = Path(command[command.index("--outdir") + 1])
        assert profile.startswith("file:///") and not urlsplit(profile).netloc
        assert profile == (destination / "profile").as_uri()
        assert len(destination.drive) == 2 and len(str(destination)) < 180
        assert Path(command[-1]).parent == destination
        profiles.append(destination)
        with fitz.open() as document:
            document.new_page().insert_text((30, 30), "Isolated conversion")
            document.save(destination / "document.pdf")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(parser, "_run_office_process", convert)
    for _ in range(2):
        result = parser.word_to_pdf(source, output)
        assert result.parent == output and result.read_bytes().startswith(b"%PDF")
    assert len(set(profiles)) == 2 and not any(p.exists() for p in profiles)
