"""Tests for stage 3 document parsing pipeline."""

from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.config import Settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.migrate import upgrade_database
from oa_knowledge.db.models import (
    ArchivedFile,
    ContentObject,
    OAItem,
    ParseArtifact,
    ParseJob,
)
from oa_knowledge.parsers.eligibility import evaluate_eligibility
from oa_knowledge.parsers.markitdown_parser import parse_with_markitdown
from oa_knowledge.parsers.mineru_parser import (
    MineruResponseError,
    _extract_mineru_zip,
    parse_with_mineru,
)
from oa_knowledge.parsers.quality import assess_quality
from oa_knowledge.parsers.router import (
    ParseResult,
    parse_file,
    preflight,
    resolve_parser_version,
)
from oa_knowledge.pipeline import ParsePipeline


def test_markitdown_preserves_utf8_html_after_long_ascii_header(tmp_path):
    source = tmp_path / 'synthetic.htm'
    source.write_text('<!doctype html><html><head><style>/*' + 'a' * 4500
                      + '*/</style></head><body><table><tr><td>来文单位</td><td>合成机构</td>'
                      '</tr></table></body></html>', encoding='utf-8')
    result = parse_with_markitdown(source, tmp_path / 'parsed')
    assert '| 来文单位 | 合成机构 |' in result.output_path.read_text(encoding='utf-8')


def _make_synthetic_pdf(
    tmp_path: Path, name: str = "test.pdf", content: str = ""
) -> Path:
    """Create a minimal synthetic PDF file for testing."""
    pdf_path = tmp_path / name
    # Create a minimal valid PDF
    pdf_content = (
        "%PDF-1.4\n"
        "1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        "2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        "3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>\nendobj\n"
        "xref\n0 4\n"
        "trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n0\n%%EOF\n"
    )
    if content:
        pdf_path.write_text(content, encoding="utf-8")
    else:
        pdf_path.write_bytes(pdf_content.encode())
    return pdf_path



def test_office_timeout_kills_spawned_child(tmp_path):
    import subprocess
    import sys
    import time
    from oa_knowledge.parsers.libreoffice_parser import _run_office_process

    marker = tmp_path / "orphan-ran"
    child = "import time; from pathlib import Path; time.sleep(0.5); Path(%r).write_text('orphan')" % str(marker)
    launcher = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',%r]); time.sleep(30)" % child
    with pytest.raises(subprocess.TimeoutExpired):
        _run_office_process([sys.executable, "-c", launcher], timeout=0.1)
    time.sleep(0.7)
    assert not marker.exists()

def test_word_pdf_conversion_normalizes_copy_and_leaves_original(monkeypatch, tmp_path):
    from oa_knowledge.parsers.libreoffice_parser import word_to_pdf
    import fitz
    from types import SimpleNamespace
    source = tmp_path / 'synthetic without extension'
    with zipfile.ZipFile(source, 'w') as package:
        package.writestr('[Content_Types].xml', '<Types/>')
        package.writestr('word/document.xml', '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Synthetic editable text 12345</w:t></w:r></w:p></w:body></w:document>')
    original = source.read_bytes()
    monkeypatch.setattr('oa_knowledge.parsers.libreoffice_parser.shutil.which', lambda _: '/synthetic/soffice')
    def run(command, **kwargs):
        copied = Path(command[-1])
        assert copied.suffix == '.docx' and copied != source
        assert copied.read_bytes() == original
        pdf = fitz.open(); page = pdf.new_page(); page.insert_text((72,72),'Synthetic editable text 12345')
        pdf.save(Path(command[command.index('--outdir')+1])/'document.pdf'); pdf.close()
        return SimpleNamespace(returncode=0,stdout='',stderr='')
    monkeypatch.setattr('oa_knowledge.parsers.libreoffice_parser._run_office_process', run)
    result = word_to_pdf(source, tmp_path/'derived')
    assert source.read_bytes() == original
    with fitz.open(result) as pdf:
        assert len(pdf) == 1 and '12345' in pdf[0].get_text()


def test_libreoffice_version_is_valid_parse_cache_identity(monkeypatch):
    from types import SimpleNamespace
    from oa_knowledge.parsers.libreoffice_parser import libreoffice_engine_version
    monkeypatch.setattr('oa_knowledge.parsers.libreoffice_parser.shutil.which', lambda _: '/synthetic/soffice')
    monkeypatch.setattr('oa_knowledge.parsers.libreoffice_parser.subprocess.run', lambda *a,**k: SimpleNamespace(stdout='LibreOffice 24.2.7.2 420(Build:2)\n',stderr=''))  # public-release: synthetic software version, not an IP address
    assert libreoffice_engine_version() == '24.2.7.2'  # public-release: synthetic software version, not an IP address


def test_libreoffice_version_is_cached_for_unchanged_executable(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from oa_knowledge.parsers import libreoffice_parser

    fake_exe = tmp_path / "soffice.exe"
    fake_exe.write_text("synthetic", encoding="utf-8")
    calls = 0

    def fake_run(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return SimpleNamespace(stdout="LibreOffice 24.2.7.2\n", stderr="")  # public-release: synthetic software version

    libreoffice_parser._VERSION_CACHE.clear()
    monkeypatch.setattr(libreoffice_parser, "office_executable", lambda: str(fake_exe))
    monkeypatch.setattr(libreoffice_parser.subprocess, "run", fake_run)
    monkeypatch.setattr(libreoffice_parser, "_ORIG_SUBPROCESS_RUN", fake_run)

    assert libreoffice_parser.libreoffice_engine_version() == "24.2.7.2"  # public-release: synthetic software version
    assert libreoffice_parser.libreoffice_engine_version() == "24.2.7.2"  # public-release: synthetic software version
    assert calls == 1


def test_needs_word_pdf_ocr_handles_corrupt_docx(tmp_path):
    from oa_knowledge.parsers.libreoffice_parser import needs_word_pdf_ocr

    bad_docx = tmp_path / "broken.docx"
    # Starts with ZIP header so format router identifies docx, but archive is truncated.
    bad_docx.write_bytes(b"PK\x03\x04corrupted")
    assert needs_word_pdf_ocr(bad_docx, "markitdown", "") is False


def test_preflight_opens_pdf_only_once(tmp_path, monkeypatch):
    import fitz

    pdf = tmp_path / "table.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), ("| col1 | col2 | col3 | col4 |\n" + "synthetic content " * 10))
    doc.save(pdf)
    doc.close()

    orig_open = fitz.open
    open_calls = 0

    def counting_open(*args, **kwargs):
        nonlocal open_calls
        open_calls += 1
        return orig_open(*args, **kwargs)

    monkeypatch.setattr(fitz, "open", counting_open)
    info = preflight(pdf)
    assert open_calls == 1
    assert info["has_tables_hint"] is True


def test_mineru_atomic_swap_rolls_back_on_rename_failure(tmp_path, monkeypatch):
    from oa_knowledge.parsers.mineru_parser import _replace_directory_atomically

    final_dir = tmp_path / "mineru-api-v1"
    final_dir.mkdir()
    (final_dir / "old.md").write_text("old content", encoding="utf-8")

    staging = tmp_path / ".mineru-staging-1"
    staging.mkdir()
    (staging / "new.md").write_text("new content", encoding="utf-8")

    orig_rename = Path.rename

    def flaky_rename(self: Path, target: Path):
        if self == staging and target == final_dir:
            raise PermissionError("simulated lock")
        return orig_rename(self, target)

    monkeypatch.setattr(Path, "rename", flaky_rename)
    with pytest.raises(PermissionError, match="simulated lock"):
        _replace_directory_atomically(staging, final_dir)

    assert (final_dir / "old.md").read_text(encoding="utf-8") == "old content"
    assert not list(tmp_path.glob(".mineru-api-v1.backup-*"))


def test_scan_only_word_restores_ordered_images_lost_by_pdf_layout(tmp_path):
    from oa_knowledge.parsers.libreoffice_parser import restore_scan_pages
    import fitz
    from PIL import Image
    xml='<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><w:body><w:p><a:blip r:embed="r2"/><a:blip r:embed="r1"/></w:p></w:body></w:document>'
    docx=tmp_path/'scans.docx'
    with zipfile.ZipFile(docx,'w')as z:
        z.writestr('word/document.xml',xml)
        z.writestr('word/_rels/document.xml.rels','<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Target="media/red.png"/><Relationship Id="r2" Target="media/blue.png"/></Relationships>')
        for color in ['red','blue']:
            out=io.BytesIO();Image.new('RGB',(1000,1400),color).save(out,format='PNG');z.writestr(f'word/media/{color}.png',out.getvalue())
    pdf=tmp_path/'document.pdf';d=fitz.open();d.new_page();d.save(pdf);d.close()
    assert restore_scan_pages(docx,pdf)==2
    with fitz.open(pdf)as d:
        assert len(d)==2
        assert d[0].get_pixmap().pixel(30,30)==(0,0,255)
        assert d[1].get_pixmap().pixel(30,30)==(255,0,0)


def test_word_ocr_preserves_native_terminal_text_omitted_from_ocr(tmp_path):
    from oa_knowledge.parsers.libreoffice_parser import restore_terminal_text
    import fitz,json
    pdf=tmp_path/'source.pdf';d=fitz.open();d.new_page();p=d.new_page();p.insert_text((50,700),'Synthetic issuing authority printed on 2026-09-06');d.save(pdf);d.close()
    md=tmp_path/'document.md';md.write_text('Main body\n')
    (tmp_path/'document_content_list.json').write_text(json.dumps([{'page_idx':0,'type':'text','text':'Main body'}]))
    assert restore_terminal_text(pdf,md)
    assert 'Synthetic issuing authority printed on 2026-09-06' in md.read_text(encoding='utf-8')
    before=md.read_bytes();assert not restore_terminal_text(pdf,md)
    assert md.read_bytes()==before


def test_word_with_embedded_media_requires_pdf_ocr_not_native_office_only(tmp_path):
    from oa_knowledge.parsers.libreoffice_parser import needs_word_pdf_ocr
    source=_make_synthetic_docx(tmp_path)
    assert not needs_word_pdf_ocr(source,'markitdown','editable text')
    with zipfile.ZipFile(source,'a')as package:package.writestr('word/media/scan.png',b'synthetic')
    assert needs_word_pdf_ocr(source,'markitdown','editable text')
    assert not needs_word_pdf_ocr(source,'libreoffice','full OCR text')


def _make_synthetic_docx(
    tmp_path: Path, name: str = "test.docx", content: str = ""
) -> Path:
    """Create a minimal synthetic DOCX (ZIP with [Content_Types].xml)."""
    import zipfile

    docx_path = tmp_path / name
    with zipfile.ZipFile(docx_path, "w") as zf:
        zf.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types></Types>')
        zf.writestr("word/document.xml", f"<w:document>{content}</w:document>")
    return docx_path


def _make_synthetic_html(tmp_path: Path, name: str = "test.html") -> Path:
    html_path = tmp_path / name
    html_path.write_text(
        "<html><body><p>Hello world</p></body></html>", encoding="utf-8"
    )
    return html_path


def _make_synthetic_md_file(tmp_path: Path, name: str = "test.txt") -> Path:
    text_path = tmp_path / name
    text_path.write_text("这是一份测试文档，包含中文内容。\n" * 100, encoding="utf-8")
    return text_path


# --- Preflight tests ---


def test_preflight_detects_encrypted(tmp_path: Path) -> None:
    """Preflight should detect encrypted PDFs."""
    pdf_path = _make_synthetic_pdf(tmp_path, "enc.pdf")
    info = preflight(pdf_path)
    # A minimal synthetic PDF is not encrypted
    assert info["is_encrypted"] is False
    assert info["is_corrupted"] is False


def test_preflight_returns_page_count(tmp_path: Path) -> None:
    """Preflight should return page_count for valid PDFs."""
    pdf_path = _make_synthetic_pdf(tmp_path, "pages.pdf")
    info = preflight(pdf_path)
    assert isinstance(info["page_count"], int)
    assert info["page_count"] >= 0


def test_preflight_handles_non_pdf(tmp_path: Path) -> None:
    """Preflight should handle non-PDF files gracefully."""
    txt_path = tmp_path / "test.txt"
    txt_path.write_text("just text", encoding="utf-8")
    info = preflight(txt_path)
    # Should not crash; may report corrupted or zero pages
    assert isinstance(info["page_count"], int)


# --- Quality assessment tests ---


def test_quality_high_chinese_doc() -> None:
    """High-quality Chinese document should score near 1.0."""
    md = "这是一份高质量的测试文档。\n" * 50
    result = assess_quality(md, Path("test.md"))
    assert result["quality_score"] > 0.8
    assert result["chinese_char_ratio"] > 0.5


def test_quality_very_short() -> None:
    """Very short output should trigger low score."""
    result = assess_quality("ab", Path("test.md"))
    # score = 1.0 - 0.5 = 0.5, so it's exactly 0.5, not < 0.5
    assert result["quality_score"] <= 0.5
    assert "very_short_output" in result["warnings"]


def test_quality_high_replacement_chars() -> None:
    """Document with many replacement characters should score lower."""
    md = "�" * 200
    result = assess_quality(md, Path("test.pdf"))
    assert result["replacement_char_ratio"] > 0.5
    assert any("high_replacement_char_ratio" in w for w in result["warnings"])


def test_quality_preflight_empty_pages() -> None:
    """Preflight with >20% empty pages should trigger warning."""
    md = "some text"
    preflight_info = {
        "page_count": 10,
        "empty_page_count": 5,
        "has_embedded_text": True,
    }
    result = assess_quality(md, Path("test.pdf"), preflight_info=preflight_info)
    assert any("over_20_percent_empty_pages" in w for w in result["warnings"])


def test_quality_preflight_table_mismatch() -> None:
    """Preflight hinting tables but MD has none should warn."""
    md = "No tables here\n" * 10
    preflight_info = {"has_tables_hint": True}
    result = assess_quality(md, Path("test.pdf"), preflight_info=preflight_info)
    assert "original_has_tables_but_markdown_has_none" in result["warnings"]


def test_quality_review_required_when_low() -> None:
    """Score < 0.5 should set review_required flag."""
    # Short text with high replacement ratio should score < 0.5
    result = assess_quality("�" * 5, Path("test.pdf"))
    assert result["review_required"] is True


# --- Router tests ---


def test_parse_file_requires_file_exists(tmp_path: Path) -> None:
    """parse_file should raise FileNotFoundError for non-existent files."""
    settings = Settings()
    with pytest.raises(FileNotFoundError):
        parse_file(tmp_path / "nonexistent.pdf", settings)


def test_parse_file_office_go_markitdown(tmp_path: Path) -> None:
    """HTML files should route to MarkItDown."""
    settings = Settings()
    html = _make_synthetic_html(tmp_path)
    result = parse_file(html, settings)
    assert result.engine == "markitdown"


def test_parse_file_explicit_engine(tmp_path: Path) -> None:
    """Explicit engine should override auto-routing."""
    settings = Settings()
    txt = _make_synthetic_md_file(tmp_path)
    result = parse_file(txt, settings, engine="markitdown")
    assert result.engine == "markitdown"


def test_parse_file_explicit_mineru_does_not_use_probe_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transient probe failure must not reject an explicitly requested conversion."""
    pdf = _make_synthetic_pdf(tmp_path)
    settings = Settings(mineru={"enabled": True})
    expected = ParseResult(tmp_path / "result.md", "mineru", "1", 1.0)
    monkeypatch.setattr(
        "oa_knowledge.parsers.mineru_parser.mineru_available",
        lambda _settings: False,
    )
    monkeypatch.setattr(
        "oa_knowledge.parsers.mineru_parser.parse_with_mineru",
        lambda *_args, **_kwargs: expected,
    )

    assert parse_file(pdf, settings, engine="mineru") is expected


def test_parse_file_explicit_mineru_rejects_encrypted_pdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf = _make_synthetic_pdf(tmp_path)
    settings = Settings(mineru={"enabled": True})
    monkeypatch.setattr(
        "oa_knowledge.parsers.router.preflight",
        lambda _path: {"is_encrypted": True, "is_corrupted": False},
    )

    with pytest.raises(RuntimeError, match="encrypted_document"):
        parse_file(pdf, settings, engine="mineru")


def test_parse_result_config_hash_deterministic() -> None:
    """ParseResult config_hash should be deterministic."""
    r1 = ParseResult(
        output_path=Path("/tmp/out.md"),
        engine="markitdown",
        engine_version="0.1.0",
        quality_score=0.95,
    )
    r2 = ParseResult(
        output_path=Path("/tmp/out.md"),
        engine="markitdown",
        engine_version="0.1.0",
        quality_score=0.95,
    )
    assert r1.config_hash == r2.config_hash


def test_resolve_parser_version_uses_the_selected_local_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cache key must not reuse output after the selected parser changes version."""
    settings = Settings(mineru={"enabled": True})
    monkeypatch.setattr(
        "oa_knowledge.parsers.markitdown_parser.markitdown_engine_version",
        lambda: "markitdown-test-v2",
    )
    monkeypatch.setattr(
        "oa_knowledge.parsers.mineru_parser.mineru_engine_version",
        lambda _settings: "mineru-test-v3",
    )

    assert resolve_parser_version("markitdown", settings) == "markitdown-test-v2"
    assert resolve_parser_version("mineru", settings) == "mineru-test-v3"
    with pytest.raises(ValueError, match="Unknown engine"):
        resolve_parser_version("unknown", settings)


@pytest.mark.parametrize(
    ("name", "content", "reason"),
    [
        ("empty.pdf", b"", "EMPTY_FILE"),
        ("metadata.json", b"{}", "OA_TECHNICAL_METADATA"),
        ("workflow.json", b"{}", "OA_TECHNICAL_METADATA"),
        ("button-frame.html", b"<button>OK</button>", "BUTTON_OR_MASK_FRAME"),
        ("binary.exe", b"MZ synthetic", "UNSUPPORTED_FORMAT"),
    ],
)
def test_knowledge_eligibility_rejects_non_documents(
    tmp_path: Path, name: str, content: bytes, reason: str
) -> None:
    path = tmp_path / name
    path.write_bytes(content)

    decision = evaluate_eligibility(path)

    assert not decision.eligible
    assert decision.reason_code == reason


def test_knowledge_eligibility_marks_duplicate_without_losing_source(
    tmp_path: Path,
) -> None:
    path = tmp_path / "document.txt"
    path.write_text("Synthetic business content", encoding="utf-8")

    decision = evaluate_eligibility(path, duplicate_content=True)

    assert not decision.eligible
    assert decision.reason_code == "DUPLICATE_CONTENT"
    assert decision.evidence["preserve_source_reference"] is True


def test_knowledge_eligibility_uses_pdf_signature_when_oa_name_has_size_suffix(
    tmp_path: Path,
) -> None:
    path = tmp_path / "document.pdf (903KB)"
    path.write_bytes(b"%PDF-1.4\nsynthetic")

    decision = evaluate_eligibility(path)

    assert decision.eligible
    assert decision.detected_type == "pdf"
    assert decision.routing_hint == "mineru"


# --- MarkItDown parser tests ---


def test_markitdown_parses_text_file(tmp_path: Path) -> None:
    """MarkItDown should successfully parse a text file."""
    txt = _make_synthetic_md_file(tmp_path)
    result = parse_with_markitdown(txt)
    assert result.engine == "markitdown"
    assert result.quality_score >= 0


def test_markitdown_saves_artifacts(tmp_path: Path) -> None:
    """parse_with_markitdown should save .md, _content.json, _quality.json."""
    txt = _make_synthetic_md_file(tmp_path)
    output_dir = tmp_path / "parse_output"
    result = parse_with_markitdown(txt, output_dir=output_dir)
    assert result.output_path.is_file()
    # Check content list and quality JSON exist in the versioned subdirectory
    markitdown_dirs = list(output_dir.glob("markitdown-v*/"))
    assert len(markitdown_dirs) >= 1
    versioned_dir = markitdown_dirs[0]
    stem = txt.stem
    assert (versioned_dir / f"{stem}_content.json").is_file()
    assert (versioned_dir / f"{stem}_quality.json").is_file()


def _mineru_zip(entries: dict[str, str]) -> bytes:
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return payload.getvalue()


def test_mineru_retains_published_images_and_omits_unreferenced_model_crops(tmp_path):
    payload = _mineru_zip({
        "document.md": "![drawing](images/page_1_%69mage_2.jpg)",
        "notes.md": "<img src='images/page_2_chart_1.jpg'>",
        "middle_json.json": "{}",
        "images/page_1_image_2.jpg": "synthetic drawing",
        "images/page_2_chart_1.jpg": "synthetic chart",
        "images/page_1_table_3.jpg": "unused raw crop",
        "images/user-file.jpg": "unknown image format",
    })
    directory = tmp_path / "result"
    _extract_mineru_zip(payload, directory)
    assert sorted(p.name for p in (directory / "images").iterdir()) == [
        "page_1_image_2.jpg", "page_2_chart_1.jpg", "user-file.jpg"]
    assert (directory / "middle_json.json").is_file()


def test_extract_mineru_zip_rejects_path_traversal(tmp_path: Path) -> None:
    payload = _mineru_zip({"../escaped.md": "secret"})

    with pytest.raises(MineruResponseError, match="unsafe ZIP entry"):
        _extract_mineru_zip(payload, tmp_path / "output")

    assert not (tmp_path / "escaped.md").exists()


def test_extract_mineru_zip_requires_markdown(tmp_path: Path) -> None:
    payload = _mineru_zip({"result/content_list.json": "[]"})

    with pytest.raises(MineruResponseError, match="no Markdown"):
        _extract_mineru_zip(payload, tmp_path / "output")


def test_extract_mineru_zip_rejects_empty_markdown(tmp_path: Path) -> None:
    payload = _mineru_zip({"result/document.md": "", "result/content_list.json": "[]"})

    with pytest.raises(MineruResponseError, match="non-empty Markdown"):
        _extract_mineru_zip(payload, tmp_path / "output")


def _v1_handler(payload, *, upload_url="/v1/uploads/u/content", job_status="completed"):
    import httpx
    import json
    def handler(request):
        path = request.url.path
        if path == "/v1/health":
            return httpx.Response(200, json={"version": "4.0.11"})
        if path == "/v1/uploads":
            return httpx.Response(200, json={"id": "u", "status": "pending", "upload_url": upload_url})
        if path == "/v1/uploads/u/content":
            assert request.method == "PUT"
            assert request.read()
            return httpx.Response(200)
        if path == "/v1/uploads/u/complete":
            return httpx.Response(200, json={"status": "completed", "file": {"id": "f"}})
        if path == "/v1/parse/jobs":
            body = json.loads(request.read())
            assert body["tier"] == "standard" and body["output_formats"] == ["zip"]
            return httpx.Response(200, json={"job_id": "j", "status": "queued"})
        if path == "/v1/parse/jobs/j":
            return httpx.Response(200, json={"job_id": "j", "status": job_status, "files": [{"status": "completed", "output_files": {"zip": {"file_id": "z"}}}]})
        assert path == "/v1/files/z/content"
        return httpx.Response(200, content=payload)
    return handler


def test_parse_with_mineru_extracts_zip_atomically(tmp_path, monkeypatch):
    import httpx
    payload = _mineru_zip({"result/document.md": "# Synthetic document", "result/content_list.json": "[]"})
    monkeypatch.setattr("oa_knowledge.parsers.mineru_parser._transport_for_settings", lambda _: httpx.MockTransport(_v1_handler(payload)))
    monkeypatch.setattr("oa_knowledge.parsers.mineru_parser.time.sleep", lambda _: None)
    result = parse_with_mineru(_make_synthetic_pdf(tmp_path), Settings(mineru={"enabled": True}), tmp_path / "parse")
    assert result.engine_version == "4.0.11"
    assert result.output_path.read_text().startswith("# Synthetic")
    assert (result.output_path.parent / "content_list.json").is_file()
    assert not list((tmp_path / "parse").glob(".mineru-staging-*"))


def test_mineru_normalizes_decorated_filename_without_changing_original(tmp_path, monkeypatch):
    import httpx
    import hashlib
    import json
    source = _make_synthetic_pdf(tmp_path)
    decorated = source.with_name("synthetic.pdf (1M)")
    source.rename(decorated)
    before = hashlib.sha256(decorated.read_bytes()).hexdigest()
    uploaded = []
    handler = _v1_handler(_mineru_zip({"markdown.md": "# Synthetic local result"}))
    def capture(request):
        if request.url.path == "/v1/uploads":
            uploaded.append(json.loads(request.content))
        return handler(request)
    monkeypatch.setattr("oa_knowledge.parsers.mineru_parser._transport_for_settings", lambda _: httpx.MockTransport(capture))
    monkeypatch.setattr("oa_knowledge.parsers.mineru_parser.time.sleep", lambda _: None)
    parse_with_mineru(decorated, Settings(mineru={"enabled": True}), tmp_path / "parse")
    assert uploaded[0]["filename"].endswith(".pdf")
    assert uploaded[0]["mime_type"] == "application/pdf"
    assert decorated.is_file()
    assert hashlib.sha256(decorated.read_bytes()).hexdigest() == before


@pytest.mark.parametrize("target", ["https://example.com/upload", "http://127.0.0.1:9999/upload"])
def test_mineru_rejects_remote_upload(tmp_path, monkeypatch, target):
    import httpx
    monkeypatch.setattr("oa_knowledge.parsers.mineru_parser._transport_for_settings", lambda _: httpx.MockTransport(_v1_handler(b"", upload_url=target)))
    with pytest.raises(MineruResponseError, match="local origin"):
        parse_with_mineru(_make_synthetic_pdf(tmp_path), Settings(mineru={"enabled": True}), tmp_path / "parse")


@pytest.mark.parametrize("status", ["partial", "failed", "canceled", "unknown"])
def test_mineru_rejects_incomplete_job(tmp_path, monkeypatch, status):
    import httpx
    monkeypatch.setattr("oa_knowledge.parsers.mineru_parser._transport_for_settings", lambda _: httpx.MockTransport(_v1_handler(b"", job_status=status)))
    monkeypatch.setattr("oa_knowledge.parsers.mineru_parser.time.sleep", lambda _: None)
    with pytest.raises(MineruResponseError, match="ended as"):
        parse_with_mineru(_make_synthetic_pdf(tmp_path), Settings(mineru={"enabled": True}), tmp_path / "parse")


def test_parse_with_mineru_rejects_html_response(tmp_path, monkeypatch):
    import httpx
    monkeypatch.setattr("oa_knowledge.parsers.mineru_parser._transport_for_settings", lambda _: httpx.MockTransport(_v1_handler(b"<!doctype html><title>Error</title>")))
    monkeypatch.setattr("oa_knowledge.parsers.mineru_parser.time.sleep", lambda _: None)
    with pytest.raises(MineruResponseError, match="HTML"):
        parse_with_mineru(_make_synthetic_pdf(tmp_path), Settings(mineru={"enabled": True}), tmp_path / "parse")



# --- ParsePipeline tests ---


def test_pipeline_enqueue_nonexistent_file(tmp_path: Path) -> None:
    """Enqueue should return None for non-existent file."""
    settings = Settings(app={"data_root": str(tmp_path)})
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    pipeline = ParsePipeline(settings, engine)
    assert pipeline.enqueue(99999) is None


@pytest.mark.parametrize("name,content,corrupt", [
    ("test.pdf", b"%PDF-1.4\nfake pdf content\n", False),
    ("truncated.docx", b"PK\x03\x04truncated", True),
])
def test_pipeline_enqueue_valid_file(tmp_path: Path, name: str, content: bytes, corrupt: bool) -> None:
    """Enqueue should create a parse job for a verified file."""
    settings = Settings(app={"data_root": str(tmp_path)})
    db_path = tmp_path / "state" / "oa.db"
    upgrade_database(db_path)
    engine = create_db_engine(db_path)

    # Create the actual file on disk
    raw_dir = tmp_path / "originals"
    raw_dir.mkdir(exist_ok=True)
    source_path = raw_dir / name
    source_path.write_bytes(content)

    with Session(engine) as session:
        item = OAItem(
            oa_item_key="test-1", source_channel="done", title="Test Document"
        )
        session.add(item)
        session.flush()

        file_rec = ArchivedFile(
            oa_item_id=item.id,
            attachment_key=name,
            original_name=name,
            local_relpath=source_path.relative_to(tmp_path).as_posix(),
            file_role="direct_attachment",
            source_container_key="test",
            depth=1,
            download_status="verified",
            sha256=hashlib.sha256(content).hexdigest(),
        )
        session.add(file_rec)
        session.commit()
        file_id = file_rec.id

    pipeline = ParsePipeline(settings, engine)
    job_id = pipeline.enqueue(file_id)
    assert job_id is not None

    with Session(engine) as session:
        job = session.get(ParseJob, job_id)
        assert job is not None
        assert job.status == "queued"
        assert job.engine == "markitdown"
        file_rec = session.get(ArchivedFile, file_id)
        assert file_rec.content_object_id is not None

    if corrupt:
        with pytest.raises(RuntimeError, match="^corrupted_file$"):
            pipeline.run(job_id)
        with Session(engine) as session:
            job = session.get(ParseJob, job_id)
            assert (job.status, job.error_code, job.output_relpath) == ("failed", "corrupted_file", None)
            assert session.scalar(select(ParseArtifact).where(ParseArtifact.parse_job_id == job_id)) is None
    engine.dispose()



def test_parse_does_not_hold_sqlite_writer_during_conversion(tmp_path: Path, monkeypatch) -> None:
    from oa_knowledge.pipeline import ParsePipeline
    from oa_knowledge.parsers.router import ParseResult
    from oa_knowledge.resources import ResourceCoordinator

    settings = Settings(app={"data_root": str(tmp_path)})
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    original = tmp_path / "originals" / "synthetic.txt"
    original.parent.mkdir()
    original.write_text("synthetic source", encoding="utf-8")
    with Session(engine) as session:
        item = OAItem(oa_item_key="done:synthetic-no-long-lock", source_channel="done", title="Synthetic")
        session.add(item)
        session.flush()
        source = ArchivedFile(
            oa_item_id=item.id, attachment_key="synthetic", original_name="synthetic.txt",
            local_relpath="originals/synthetic.txt", file_role="direct_attachment",
            source_container_key="root", depth=1, download_status="verified",
            sha256=hashlib.sha256(original.read_bytes()).hexdigest(),
        )
        session.add(source)
        session.commit()
        source_id = source.id
    pipeline = ParsePipeline(settings, engine)
    job_id = pipeline.enqueue(source_id)
    coordinator = ResourceCoordinator(engine)

    def conversion(_source: Path, output_dir: Path) -> ParseResult:
        lease = coordinator.acquire("synthetic-concurrent-write", "test", ttl_seconds=30, uses_local_gpu=False)
        assert lease is not None
        coordinator.release(lease, "test")
        product = output_dir / "synthetic.md"
        product.parent.mkdir(parents=True, exist_ok=True)
        product.write_text("synthetic parsed text", encoding="utf-8")
        return ParseResult(output_path=product, engine="markitdown", engine_version="test", quality_score=0.9)

    monkeypatch.setattr("oa_knowledge.pipeline.parse_with_markitdown", conversion)
    pipeline.run(job_id)

    with Session(engine) as session:
        assert session.get(ParseJob, job_id).status == "completed"
        assert session.get(ParseJob, job_id).attempts == 1

def test_pipeline_enqueue_idempotent(tmp_path: Path) -> None:
    """Enqueue should return existing job_id for same file."""
    settings = Settings(app={"data_root": str(tmp_path)})
    db_path = tmp_path / "state" / "oa.db"
    upgrade_database(db_path)
    engine = create_db_engine(db_path)

    # Create the actual file on disk
    raw_dir = tmp_path / "originals"
    raw_dir.mkdir(exist_ok=True)
    pdf_file = raw_dir / "idem.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\nfake idem pdf\n")

    with Session(engine) as session:
        item = OAItem(oa_item_key="test-idem", source_channel="done", title="Test")
        session.add(item)
        session.flush()
        file_rec = ArchivedFile(
            oa_item_id=item.id,
            attachment_key="idem.pdf",
            original_name="idem.pdf",
            local_relpath="originals/idem.pdf",
            file_role="direct_attachment",
            source_container_key="test",
            depth=1,
            download_status="verified",
            sha256=hashlib.sha256(pdf_file.read_bytes()).hexdigest(),
        )
        session.add(file_rec)
        session.commit()
        file_id = file_rec.id

    pipeline = ParsePipeline(settings, engine)
    job_id1 = pipeline.enqueue(file_id)
    job_id2 = pipeline.enqueue(file_id)
    assert job_id1 == job_id2


def test_pipeline_requeues_completed_job_when_active_product_is_missing(
    tmp_path: Path,
) -> None:
    settings = Settings(app={"data_root": str(tmp_path)})
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    raw = tmp_path / "originals"
    raw.mkdir()
    source_path = raw / "regenerate.txt"
    source_path.write_text("synthetic source", encoding="utf-8")
    with Session(engine) as session:
        item = OAItem(
            oa_item_key="done:regenerate", source_channel="done", title="Regenerate"
        )
        session.add(item)
        session.flush()
        source = ArchivedFile(
            oa_item_id=item.id,
            attachment_key="regenerate",
            original_name="regenerate.txt",
            local_relpath="originals/regenerate.txt",
            file_role="direct_attachment",
            source_container_key="root",
            depth=1,
            download_status="verified",
            sha256=hashlib.sha256(source_path.read_bytes()).hexdigest(),
        )
        session.add(source)
        session.commit()
        source_id = source.id
    pipeline = ParsePipeline(settings, engine)
    job_id = pipeline.enqueue(source_id)
    pipeline.run(job_id)
    with Session(engine) as session:
        source = session.get(ArchivedFile, source_id)
        artifact_id = session.get(
            ContentObject, source.content_object_id
        ).active_parse_artifact_id
        artifact = session.get(ParseArtifact, artifact_id)
        product = settings.cache_root / artifact.output_relpath
    product.unlink()

    assert pipeline.enqueue(source_id) == job_id
    with Session(engine) as session:
        assert session.get(ParseJob, job_id).status == "queued"

    pipeline.run(job_id)

    with Session(engine) as session:
        source = session.get(ArchivedFile, source_id)
        content = session.get(ContentObject, source.content_object_id)
        assert session.get(ParseJob, job_id).status == "completed"
        assert content.active_parse_artifact_id == artifact_id
        assert session.query(ParseArtifact).filter_by(parse_job_id=job_id).count() == 1


def test_pipeline_does_not_requeue_intact_rejected_quality_artifact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A low-quality result is terminal while its derivative remains intact."""
    settings = Settings(app={"data_root": str(tmp_path)})
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    raw = tmp_path / "originals"
    raw.mkdir()
    source_path = raw / "low-quality.txt"
    source_path.write_text("x", encoding="utf-8")
    with Session(engine) as session:
        item = OAItem(
            oa_item_key="done:low-quality", source_channel="done", title="Synthetic"
        )
        session.add(item)
        session.flush()
        source = ArchivedFile(
            oa_item_id=item.id,
            attachment_key="low-quality",
            original_name="low-quality.txt",
            local_relpath="originals/low-quality.txt",
            file_role="direct_attachment",
            source_container_key="root",
            depth=1,
            download_status="verified",
            sha256=hashlib.sha256(source_path.read_bytes()).hexdigest(),
        )
        session.add(source)
        session.commit()
        source_id = source.id

    pipeline = ParsePipeline(settings, engine)
    job_id = pipeline.enqueue(source_id)

    def low_quality_parse(_source: Path, output_dir: Path) -> ParseResult:
        product = output_dir / "markitdown-test" / "low-quality.md"
        product.parent.mkdir(parents=True)
        product.write_text("synthetic low-quality derivative", encoding="utf-8")
        return ParseResult(
            output_path=product,
            engine="markitdown",
            engine_version="test",
            quality_score=0.3,
        )

    monkeypatch.setattr(
        "oa_knowledge.pipeline.parse_with_markitdown", low_quality_parse
    )
    pipeline.run(job_id)

    with Session(engine) as session:
        artifact = session.scalar(
            select(ParseArtifact).where(ParseArtifact.parse_job_id == job_id)
        )
        assert artifact is not None
        assert artifact.lifecycle_status == "rejected"
        assert (settings.cache_root / artifact.output_relpath).is_file()

    assert pipeline.enqueue(source_id) == job_id
    with Session(engine) as session:
        assert session.get(ParseJob, job_id).status == "completed"


def test_pipeline_does_not_silently_fallback_when_mineru_is_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(app={"data_root": str(tmp_path)})
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    raw = tmp_path / "originals"
    raw.mkdir()
    source = raw / "scan.pdf"
    source.write_bytes(b"%PDF-1.4\nsynthetic scan\n")

    with Session(engine) as session:
        item = OAItem(
            oa_item_key="mineru-required", source_channel="done", title="Synthetic"
        )
        session.add(item)
        session.flush()
        record = ArchivedFile(
            oa_item_id=item.id,
            attachment_key="scan.pdf",
            original_name="scan.pdf",
            local_relpath="originals/scan.pdf",
            file_role="direct_attachment",
            source_container_key="root",
            depth=1,
            download_status="verified",
            sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        )
        session.add(record)
        session.commit()
        file_id = record.id

    job_id = ParsePipeline(settings, engine).enqueue(file_id, engine="mineru")
    monkeypatch.setattr(
        "oa_knowledge.pipeline.mineru_available", lambda _settings: False
    )

    with pytest.raises(RuntimeError, match="MinerU is unavailable"):
        ParsePipeline(settings, engine).run(job_id)


def test_pipeline_does_not_enqueue_oa_technical_metadata(tmp_path: Path) -> None:
    settings = Settings(app={"data_root": str(tmp_path)})
    db_path = tmp_path / "state" / "oa.db"
    upgrade_database(db_path)
    engine = create_db_engine(db_path)
    raw = tmp_path / "originals"
    raw.mkdir()
    metadata = raw / "metadata.json"
    metadata.write_text("{}", encoding="utf-8")
    with Session(engine) as session:
        item = OAItem(oa_item_key="technical", source_channel="done", title="Synthetic")
        session.add(item)
        session.flush()
        record = ArchivedFile(
            oa_item_id=item.id,
            attachment_key="metadata",
            original_name="metadata.json",
            local_relpath="originals/metadata.json",
            file_role="metadata",
            source_container_key="root",
            depth=1,
            download_status="verified",
            sha256=hashlib.sha256(metadata.read_bytes()).hexdigest(),
        )
        session.add(record)
        session.commit()
        file_id = record.id

    assert ParsePipeline(settings, engine).enqueue(file_id) is None
    with Session(engine) as session:
        assert session.query(ParseJob).count() == 0


def test_pipeline_run_all_pending_empty(tmp_path: Path) -> None:
    """run_all_pending should return zero counts when no jobs exist."""
    settings = Settings(app={"data_root": str(tmp_path)})
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    pipeline = ParsePipeline(settings, engine)
    summary = pipeline.run_all_pending(limit=10)
    assert summary["processed"] == 0
    assert summary["succeeded"] == 0
    assert summary["failed"] == 0


def test_pipeline_runs_queued_libreoffice_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(app={"data_root": str(tmp_path)})
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    raw = tmp_path / "originals"
    raw.mkdir()
    source = raw / "synthetic.docx"
    with zipfile.ZipFile(source, "w") as package:
        package.writestr("[Content_Types].xml", "<Types/>")
        package.writestr("word/document.xml", "<document>synthetic content</document>")
    with Session(engine) as session:
        item = OAItem(oa_item_key="done:synthetic-word", source_channel="done", title="Synthetic")
        session.add(item)
        session.flush()
        record = ArchivedFile(
            oa_item_id=item.id,
            attachment_key="synthetic.docx",
            original_name="synthetic.docx",
            local_relpath="originals/synthetic.docx",
            file_role="direct_attachment",
            source_container_key="root",
            depth=1,
            download_status="verified",
            sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
            size_bytes=source.stat().st_size,
        )
        session.add(record)
        session.commit()
        file_id = record.id

    def fake_parse(_source: Path, output_dir: Path, settings: Settings) -> ParseResult:
        assert _source == source
        product = output_dir / "synthetic.md"
        product.parent.mkdir(parents=True)
        product.write_text("synthetic converted content", encoding="utf-8")
        return ParseResult(output_path=product, engine="libreoffice", engine_version="test", quality_score=1.0)

    monkeypatch.setattr("oa_knowledge.parsers.libreoffice_parser.parse_with_libreoffice", fake_parse)
    pipeline = ParsePipeline(settings, engine)
    job_id = pipeline.enqueue(file_id, engine="libreoffice")
    pipeline.run(job_id)

    with Session(engine) as session:
        assert session.get(ParseJob, job_id).status == "completed"
        artifact = session.scalar(select(ParseArtifact).where(ParseArtifact.parse_job_id == job_id))
        assert artifact.engine == "libreoffice"
        assert (settings.cache_root / artifact.output_relpath).read_text() == "synthetic converted content"


def test_mineru_poll_disconnect_resumes_same_job(tmp_path, monkeypatch):
    import httpx
    handler = _v1_handler(_mineru_zip({"markdown.md": "# Synthetic retry"}))
    polls = 0
    submissions = 0
    def transient(request):
        nonlocal polls, submissions
        if request.url.path == "/v1/parse/jobs":
            submissions += 1
        if request.url.path == "/v1/parse/jobs/j":
            polls += 1
            if polls == 1:
                raise httpx.RemoteProtocolError("synthetic disconnect")
        return handler(request)
    monkeypatch.setattr("oa_knowledge.parsers.mineru_parser._transport_for_settings", lambda _: httpx.MockTransport(transient))
    monkeypatch.setattr("oa_knowledge.parsers.mineru_parser.time.sleep", lambda _: None)
    result = parse_with_mineru(_make_synthetic_pdf(tmp_path), Settings(mineru={"enabled": True}), tmp_path / "parse")
    assert result.output_path.is_file()
    assert polls == 2 and submissions == 1


def test_mineru_output_redirect_is_rejected(tmp_path, monkeypatch):
    import httpx
    handler = _v1_handler(b"")
    def redirect(request):
        if request.url.path == "/v1/files/z/content":
            return httpx.Response(302, headers={"location": "https://example.com/result"})
        return handler(request)
    monkeypatch.setattr("oa_knowledge.parsers.mineru_parser._transport_for_settings", lambda _: httpx.MockTransport(redirect))
    monkeypatch.setattr("oa_knowledge.parsers.mineru_parser.time.sleep", lambda _: None)
    with pytest.raises(MineruResponseError, match="redirects"):
        parse_with_mineru(_make_synthetic_pdf(tmp_path), Settings(mineru={"enabled": True}), tmp_path / "parse")


def test_word_ocr_v4_keeps_terminal_text_when_last_page_empty(tmp_path):
    import fitz, json
    from oa_knowledge.parsers.libreoffice_parser import restore_terminal_text
    doc = fitz.open(); page = doc.new_page()
    page.insert_text((50,700), "Synthetic issuing authority printed on 2026-10-10")
    pdf = tmp_path / "test.pdf"; doc.save(pdf); doc.close()
    md = tmp_path / "markdown.md"; md.write_text("Main body")
    middle = tmp_path / "middle_json.json"
    middle.write_text(json.dumps({"pages": [{"page_idx": 0, "blocks": []}]}))
    assert restore_terminal_text(pdf, md)
    assert "2026-10-10" in md.read_text(encoding='utf-8')
    md.write_text("Main body")
    middle.write_text(json.dumps({"pages": [{"page_idx": 0, "blocks": [{"content": [{"content": "Synthetic issuing authority already parsed"}]}]}]}))
    assert not restore_terminal_text(pdf, md)
