from pathlib import Path
from types import SimpleNamespace
import zipfile
import fitz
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
