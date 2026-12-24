"""Cache derived delivery facts and invalidate them on changes to their inputs."""
from alembic import op

revision = "0048_delivery_projection"
down_revision = "0047_search_fields"
branch_labels = None
depends_on = None

from oa_knowledge.db.delivery_projection_schema import KEY_QUERIES, invalidation_triggers


def upgrade():
    op.execute("CREATE TABLE IF NOT EXISTS item_delivery_projection "
               "(oa_item_key TEXT PRIMARY KEY NOT NULL, status TEXT NOT NULL, facts_json TEXT NOT NULL)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_item_delivery_projection_status ON item_delivery_projection(status)")
    for ddl in invalidation_triggers():
        op.execute(ddl)


def downgrade():
    for table in KEY_QUERIES:
        for event in ("INSERT", "DELETE", "UPDATE"):
            op.execute(f"DROP TRIGGER IF EXISTS delivery_projection_{table}_{event}")
    op.execute("DROP TABLE item_delivery_projection")
