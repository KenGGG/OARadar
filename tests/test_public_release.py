from __future__ import annotations

import importlib.util
import ipaddress
import subprocess
import re
from pathlib import Path
from types import ModuleType

import yaml

from oa_knowledge.config import Settings, load_settings


ROOT = Path(__file__).resolve().parents[1]


def _load_release_scanner() -> ModuleType:
    scanner_path = ROOT / "scripts" / "check_public_release.py"
    assert scanner_path.exists(), "public release scanner is missing"
    spec = importlib.util.spec_from_file_location("check_public_release", scanner_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _is_ignored(path: str) -> bool:
    result = subprocess.run(
        ["git", "check-ignore", "--quiet", "--", path],
        cwd=ROOT,
        check=False,
    )
    return result.returncode == 0


def test_public_private_git_boundary() -> None:
    local_only = (
        "data/example.db",
        ".audit-test-synthetic/results.txt",
        ".test-tmp-synthetic/results.txt",
        "synthetic.db-journal",
        "synthetic.sqlite3-shm",
        "synthetic.sqlite-wal",
        "synthetic-profile/Network/Cookies",
        "synthetic-profile/Network/Cookies-journal",
        "private/internal.md",
        "config.yaml",
        ".env",
        ".playwright-cli/page.yml",
        ".claude/settings.local.json",
        "runtime/browser-profile/Cookies",
        "browser-profile-desktop/Default/Login Data",
        "browser-profile-recovery/Local State",
        "deploy/systemd/local.service",
        "webui/tsconfig.app.tsbuildinfo",
        "src/oa_knowledge/__pycache__/module.pyc",
    )
    public = (
        "config.example.yaml",
        "src/oa_knowledge/config.py",
        "tests/fixtures/login_synthetic.html",
    )

    assert {path for path in local_only if not _is_ignored(path)} == set()
    assert {path for path in public if _is_ignored(path)} == set()


def test_release_scanner_blocks_case_variants_and_sqlite_sidecars():
    scanner = _load_release_scanner()
    for relative in ("Data/item.bin", "BROWSER-PROFILE-test/file", "folder/COOKIES",
                     "fixture.SQLITE3-WAL", "local.sqlite-shm", "local.DB-journal",
                     ".AUDIT-TEST-synthetic/results.txt", ".test-tmp-synthetic/results.txt"):
        assert scanner._forbidden_path(relative), relative


def test_release_scanner_checks_bom_encoded_text(tmp_path):
    import codecs
    scanner = _load_release_scanner()
    sample = "合成文档\nhttps://synthetic." + "corp/\n"
    path = tmp_path / "sample.md"
    for encoding, marker in (("utf-16-le", codecs.BOM_UTF16_LE), ("utf-16-be", codecs.BOM_UTF16_BE),
                             ("utf-32-le", codecs.BOM_UTF32_LE), ("utf-32-be", codecs.BOM_UTF32_BE)):
        path.write_bytes(marker + sample.encode(encoding))
        assert scanner.scan_paths([path], tmp_path) == [scanner.Finding("sample.md", "non_public_host", 2)]


def test_release_scanner_flags_unreadable_text_without_printing_contents(tmp_path):
    scanner = _load_release_scanner()
    path = tmp_path / "sample.md"
    for payload in (b"synthetic\xff", "synthetic".encode("utf-16-le")):
        path.write_bytes(payload)
        assert scanner.scan_paths([path], tmp_path) == [scanner.Finding("sample.md", "unreadable_text")]


def test_example_config_is_synthetic() -> None:
    path = ROOT / "config.example.yaml"
    text = path.read_text(encoding="utf-8")
    raw = yaml.safe_load(text)
    settings = load_settings(path)

    assert raw["browser"]["base_url"] == "https://oa.example.invalid"
    numeric_hosts = re.findall(r"https?://((?:\d{1,3}\.){3}\d{1,3})", text)
    assert all(ipaddress.ip_address(host).is_loopback for host in numeric_hosts)
    assert re.search(r"[?&][^=]+=[0-9]{12,}", text) is None
    assert raw["app"] == {
        "timezone": "Asia/Shanghai",
        "data_root": "./data",
        "privacy_mode": "local_only",
    }
    assert raw["llm"]["enabled"] is False
    assert settings.collector.max_attachment_depth == 10


def test_code_defaults_do_not_embed_a_real_oa_endpoint() -> None:
    settings = Settings()

    assert settings.browser.base_url == "https://oa.example.invalid"
    assert settings.browser.context_path == "/oa"
    assert settings.browser.login_path == "/oa/login"
    assert settings.browser.done_list_path == "/oa/done"


def test_release_scanner_rejects_forbidden_paths(tmp_path: Path) -> None:
    scanner = _load_release_scanner()
    paths = [
        tmp_path / ".env",
        tmp_path / "archive.db",
        tmp_path / "runtime.log",
        tmp_path / "private" / "report.md",
        tmp_path / "browser-profile" / "Cookies",
        tmp_path / "browser-profile-desktop" / "Default" / "Login Data",
    ]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic", encoding="utf-8")

    findings = scanner.scan_paths(paths, root=tmp_path)

    assert {(finding.path, finding.rule) for finding in findings} == {
        (".env", "forbidden_path"),
        ("archive.db", "forbidden_path"),
        ("runtime.log", "forbidden_path"),
        ("private/report.md", "forbidden_path"),
        ("browser-profile/Cookies", "forbidden_path"),
        ("browser-profile-desktop/Default/Login Data", "forbidden_path"),
    }


def test_release_scanner_detects_sensitive_content_without_echoing_it(tmp_path: Path) -> None:
    scanner = _load_release_scanner()
    secret = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"  # public-release: synthetic
    cases = {
        "endpoint.txt": "OA_URL=https://10.23.45.67/oa\n",  # public-release: synthetic
        "token.txt": f"api_key = \"{secret}\"\n",  # public-release: synthetic
        "cookie.txt": "Cookie: sessionid=synthetic-session-value\n",  # public-release: synthetic
        "path.txt": "/home/alice/private/config.yaml\n",  # public-release: synthetic
        "winpath.txt": "C:\\Users\\alice\\private\\config.yaml\n",  # public-release: synthetic
        "query.txt": "https://oa.example.invalid/list?fragmentId=1234567890123456\n",  # public-release: synthetic
    }
    paths: list[Path] = []
    for name, content in cases.items():
        path = tmp_path / name
        path.write_text(content, encoding="utf-8")
        paths.append(path)

    findings = scanner.scan_paths(paths, root=tmp_path)
    rendered = "\n".join(scanner.format_finding(finding) for finding in findings)

    assert {finding.rule for finding in findings} == {
        "non_public_ip",
        "credential_value",
        "cookie_header",
        "personal_absolute_path",
        "site_numeric_identifier",
    }
    assert secret not in rendered
    assert "synthetic-session-value" not in rendered


def test_release_scanner_rejects_embedded_source_identifiers(tmp_path: Path) -> None:
    scanner = _load_release_scanner()
    path = tmp_path / "src" / "module.py"
    path.parent.mkdir(parents=True)
    path.write_text('SELECTOR = "sectionHeaderMore1234567890123456"\n', encoding="utf-8")

    assert scanner.scan_paths([path], root=tmp_path) == [
        scanner.Finding("src/module.py", "embedded_long_identifier", 1)
    ]


def test_release_scanner_detects_bare_hosts_and_protocol_relative_urls(tmp_path: Path) -> None:
    scanner = _load_release_scanner()
    path = tmp_path / "tests" / "notes.txt"
    path.parent.mkdir()
    path.write_text(
        "host = synthetic-department." "cn.  # public-release: synthetic\n"
        "asset = //synthetic-agency." "io/image\n",
        encoding="utf-8",
    )
    findings = scanner.scan_paths([path], root=tmp_path)
    assert [(finding.rule, finding.line) for finding in findings] == [("non_public_host", 1), ("non_public_host", 2)]


def test_release_scanner_allows_reserved_and_loopback_examples(tmp_path: Path) -> None:
    scanner = _load_release_scanner()
    path = tmp_path / "safe.txt"
    path.write_text(
        "\n".join(
            (
                "https://oa.example.invalid/oa",
                "http://127.0.0.1:58000/health",
                "http://localhost:2567",
                "documentation address 192.0.2.10",
            )
        ),
        encoding="utf-8",
    )

    assert scanner.scan_paths([path], root=tmp_path) == []


def test_ci_enforces_release_checks() -> None:
    workflow_path = ROOT / ".github" / "workflows" / "ci.yml"
    assert workflow_path.exists(), "public CI workflow is missing"
    workflow = yaml.load(workflow_path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    triggers = workflow["on"]
    steps = workflow["jobs"]["verify"]["steps"]
    commands = "\n".join(step.get("run", "") for step in steps)

    assert {"push", "pull_request"}.issubset(triggers)
    assert "uv sync --locked --extra dev" in commands
    assert "uv run python scripts/check_public_release.py" in commands
    assert "uv run python -m pytest" in commands
    assert "npm ci" in commands
    assert "npm run build" in commands
