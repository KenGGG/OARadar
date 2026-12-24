"""Refresh knowledge visibility when a manual screening decision changes."""
from alembic import op

from oa_knowledge.db.delivery_projection_schema import invalidation_triggers

revision = "0052_screening_visibility"
down_revision = "0051_delivery_queue_precedence"
branch_labels = None
depends_on = None


def _invalidate():
    op.execute("DELETE FROM item_delivery_projection WHERE oa_item_key IN "
               "(SELECT oa_item_key FROM title_screening_overrides)")


def upgrade():
    for ddl in invalidation_triggers():
        op.execute(ddl)
    _invalidate()


def downgrade():
    for event in ("INSERT", "UPDATE", "DELETE"):
        op.execute(f"DROP TRIGGER IF EXISTS delivery_projection_title_screening_overrides_{event}")
    _invalidate()
