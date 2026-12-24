"""Check the executing release before allowing a service to claim work."""
from functools import lru_cache
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory


@lru_cache(maxsize=1)
def expected_revision() -> str:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).with_name("migrations")).replace("%", "%%"))
    head = ScriptDirectory.from_config(config).get_current_head()
    if not head:
        raise RuntimeError("Missing database migration head")
    return head


def ready(connection) -> bool:
    if not connection.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='alembic_version'"
    ).scalar():
        return False
    if connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all() != [expected_revision()]:
        return False
    columns = {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(item_delivery_projection)")}
    return {"oa_item_key", "status", "facts_json", "search_policy", "search_visible"} <= columns


def require_ready(engine) -> None:
    with engine.connect() as connection:
        if not ready(connection):
            raise RuntimeError(f"Service paused: verify database and migrate to {expected_revision()} before starting")
