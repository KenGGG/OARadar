"""Exercise packaged resources using the locked test environment's dependencies."""
import json
import re
import sqlite3
import sys
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from typer.testing import CliRunner


def main(directory: Path) -> None:
    wheel, = directory.glob("oa_knowledge-*.whl")
    source = Path(__file__).resolve().parents[1] / "src/oa_knowledge/db/migrations"
    config = Config()
    config.set_main_option("script_location", str(source).replace("%", "%%"))
    with tempfile.TemporaryDirectory() as temp:
        # Settings resolves database paths, including Windows short names and junctions.
        root = Path(temp).resolve(strict=True)
        installed = root / "合成安装 100%"
        with zipfile.ZipFile(wheel) as archive:
            archive.extractall(installed)
        static = installed / "oa_knowledge/web/static"
        built = source.parents[1] / "web/static"
        page = (static / "index.html").read_bytes()
        if page != (built / "index.html").read_bytes():
            raise RuntimeError("Wheel console entry page differs from the frontend build")
        assets = re.findall(r'(?:src|href)="/(assets/[^"]+)"', page.decode("utf-8"))
        if not any(path.endswith(".js") for path in assets) or not any(path.endswith(".css") for path in assets):
            raise RuntimeError("Wheel console entry page has no script or stylesheet")
        for asset in assets:
            if (static / asset).read_bytes() != (built / asset).read_bytes():
                raise RuntimeError(f"Wheel console asset differs from the frontend build: {asset}")
        sys.path.insert(0, str(installed))
        from oa_knowledge import cli
        from oa_knowledge.db import migrate
        from oa_knowledge.ops import systemd_render

        if not Path(migrate.__file__).is_relative_to(installed) or not systemd_render.TEMPLATE_DIR.is_relative_to(installed):
            raise RuntimeError("Packaged resources resolved outside the extracted wheel")
        if not Path(cli.__file__).is_relative_to(installed):
            raise RuntimeError("CLI resolved outside the extracted wheel")
        for command in ("schedule", "notifications", "search", "mcp", "supervisor"):
            result = CliRunner().invoke(cli.app, [command, "--help"])
            if result.exit_code:
                raise RuntimeError(f"Packaged CLI command unavailable: {command}") from result.exception
        expected = ScriptDirectory.from_config(config).get_current_head()
        from oa_knowledge.config import load_settings

        settings = root / "config.yaml"
        settings.write_text(
            f"app:\n  data_root: {(root / 'data').as_posix()}\n"
            f"runtime:\n  state_root: {(root / '合成状态 100%').as_posix()}\n",
            encoding="utf-8",
        )
        db = load_settings(settings).database_path
        if not db.is_relative_to(root) or db.exists():
            raise RuntimeError("Wheel check requires a fresh database inside its temporary directory")
        migrate.upgrade_database(db)
        with closing(sqlite3.connect(db)) as connection:
            if connection.execute("SELECT version_num FROM alembic_version").fetchone() != (expected,):
                raise RuntimeError("Packaged migrations did not reach the repository head")
        result = CliRunner().invoke(cli.app, ["search", "synthetic", "--json", "--config", str(settings)])
        if result.exit_code:
            raise RuntimeError("Packaged search could not read the migrated database") from result.exception
        page = json.loads(result.stdout)
        if page["items"] != [] or page["next_cursor"] is not None:
            raise RuntimeError("Unexpected search result from empty synthetic archive")
        context = systemd_render.detect_context(root, settings, "UTC", uv_bin=root / "uv")
        systemd_render.render_units(context)
        print(f"Verified wheel migration {expected} and {len(systemd_render.UNIT_FILES)} service templates")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
