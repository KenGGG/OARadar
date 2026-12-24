"""Add missing hot-path indexes and SQLite FTS5 knowledge search tables."""

from alembic import op

revision = "0046_performance_indexes_and_fts"
down_revision = "0045_archive_classification"
branch_labels = None
depends_on = None

_INDEXES = (
    ("ix_files_oa_item_id", "files", "oa_item_id"),
    ("ix_files_oa_item_role_status", "files", "oa_item_id, file_role, download_status"),
    ("ix_markdown_exports_source_file_id", "markdown_exports", "source_file_id"),
    ("ix_markdown_exports_status_kind", "markdown_exports", "document_kind, status"),
    ("ix_pipeline_tasks_item_stage", "pipeline_tasks", "logical_item_key, stage, id"),
    ("ix_oa_manifest_items_status", "oa_manifest_items", "processing_status"),
    ("ix_parse_jobs_file_id", "parse_jobs", "file_id"),
    ("ix_markdown_tasks_source_file_id", "markdown_tasks", "source_file_id"),
    ("ix_notification_deliveries_logical_status", "notification_deliveries", "logical_item_id, status"),
)


def upgrade() -> None:
    for name, table, cols in _INDEXES:
        op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({cols})")
    op.execute(
        "CREATE TABLE IF NOT EXISTS markdown_search_index ("
        "export_id INTEGER PRIMARY KEY, "
        "markdown_relpath TEXT NOT NULL, "
        "file_mtime_ns INTEGER NOT NULL, "
        "file_size INTEGER NOT NULL, "
        "category TEXT, "
        "tags_json TEXT NOT NULL, "
        "body_text TEXT NOT NULL)"
    )
    op.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS markdown_search_fts USING fts5("
        "body_text, "
        "content='markdown_search_index', "
        "content_rowid='export_id', "
        "tokenize='trigram')"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS markdown_search_fts")
    op.execute("DROP TABLE IF EXISTS markdown_search_index")
    for name, _table, _cols in reversed(_INDEXES):
        op.execute(f"DROP INDEX IF EXISTS {name}")
