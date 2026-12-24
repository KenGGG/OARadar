"""Exercise the Python commands embedded in the Linux scripts on both CI platforms."""
from pathlib import Path
import re
import subprocess
import sys

from oa_knowledge.config import load_settings


def test_embedded_commands_load_quoted_unicode_config(config_file):
    config = config_file.rename(config_file.with_name("合成 'settings'.yaml"))
    settings = load_settings(config)
    assert settings.database_path.is_relative_to(config.parent.parent)
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    for name in ("deploy-local.sh", "healthcheck.sh"):
        source = (scripts / name).read_text(encoding="utf-8")
        commands = re.findall(r"""python - "\$CONFIG" <<'PY'[^\n]*\n(.*?)\nPY\b""", source, re.S)
        assert commands, name
        for command in commands:
            result = subprocess.run(
                [sys.executable, "-X", "utf8", "-", str(config)], input=command, encoding="utf-8",
                capture_output=True, timeout=60,
            )
            assert result.returncode == 0, f"{name}: {result.stderr}"
    assert settings.database_path.is_file()
