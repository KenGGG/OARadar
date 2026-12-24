from __future__ import annotations

import importlib.util
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _load_hygiene_scanner():
    path = ROOT / "scripts" / "check_code_hygiene.py"
    spec = importlib.util.spec_from_file_location("check_code_hygiene", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_code_hygiene_detects_silent_except_duplicate_route_and_undefined_symbol(tmp_path: Path) -> None:
    scanner = _load_hygiene_scanner()
    web_dir = tmp_path / "web"
    web_dir.mkdir(parents=True)
    (web_dir / "a.py").write_text(
        "def create_app(app):\n"
        "    @app.get('/api/ping')\n"
        "    def ping():\n"
        "        return missing_helper()\n",
        encoding="utf-8",
    )
    (web_dir / "b.py").write_text(
        "def create_app(app):\n"
        "    @app.get('/api/ping')\n"
        "    def ping2():\n"
        "        try:\n"
        "            return {'ok': True}\n"
        "        except Exception:\n"
        "            pass\n",
        encoding="utf-8",
    )
    findings = scanner.scan_source_tree(tmp_path, repo_root=tmp_path)
    rules = {f.rule for f in findings}
    assert rules == {"undefined_route_symbol", "duplicate_web_route", "silent_broad_except"}


def test_code_hygiene_passes_on_repository() -> None:
    scanner = _load_hygiene_scanner()
    findings = scanner.scan_source_tree(ROOT / "src" / "oa_knowledge", repo_root=ROOT)
    assert findings == []
