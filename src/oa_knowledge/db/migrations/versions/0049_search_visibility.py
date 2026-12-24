"""Cache search visibility with the fingerprint of the active title policy."""
from alembic import op
import sqlalchemy as sa

revision = "0049_search_visibility"
down_revision = "0048_delivery_projection"
branch_labels = None
depends_on = None


def upgrade():
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("item_delivery_projection")}
    for name, kind in (("search_policy", sa.String()), ("search_visible", sa.Boolean())):
        if name not in columns:
            op.add_column("item_delivery_projection", sa.Column(name, kind))
    op.execute("DELETE FROM item_delivery_projection WHERE search_policy IS NULL")


def downgrade():
    op.drop_column("item_delivery_projection", "search_visible")
    op.drop_column("item_delivery_projection", "search_policy")
