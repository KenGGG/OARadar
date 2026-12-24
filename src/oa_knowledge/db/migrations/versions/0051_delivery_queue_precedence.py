"""Invalidate cached delivery facts for attachments present in both queues."""
from alembic import op

revision = "0051_delivery_queue_precedence"
down_revision = "0050_search_latest_export"
branch_labels = None
depends_on = None


def _invalidate_overlapping_items():
    op.execute("""
        DELETE FROM item_delivery_projection WHERE oa_item_key IN (
            SELECT oa_items.oa_item_key FROM markdown_tasks
            JOIN files ON files.id = markdown_tasks.source_file_id
            JOIN oa_items ON oa_items.id = files.oa_item_id
            WHERE EXISTS (SELECT 1 FROM parse_jobs WHERE parse_jobs.file_id = files.id)
        )
    """)


def upgrade():
    _invalidate_overlapping_items()


def downgrade():
    _invalidate_overlapping_items()
