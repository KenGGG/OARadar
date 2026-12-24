"""Cover the per-file latest attachment lookup used in projected searches."""
from alembic import op

revision = "0050_search_latest_export"
down_revision = "0049_search_visibility"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE INDEX IF NOT EXISTS ix_search_latest_export ON markdown_exports "
               "(source_file_id, document_kind, updated_at DESC, id DESC)")


def downgrade():
    op.execute("DROP INDEX IF EXISTS ix_search_latest_export")
