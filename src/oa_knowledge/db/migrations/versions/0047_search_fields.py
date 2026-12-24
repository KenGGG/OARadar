"""Index published document metadata alongside its searchable body."""
from alembic import op

revision = "0047_search_fields"
down_revision = "0046_performance_indexes_and_fts"
branch_labels = None
depends_on = None

COLUMNS = ("oa_title", "attachment_filename", "source_organization", "tags_text", "body_text")


def upgrade():
    for field in COLUMNS[:-1]:
        op.execute(f"ALTER TABLE markdown_search_index ADD COLUMN {field} TEXT NOT NULL DEFAULT ''")
    op.execute("""
        UPDATE markdown_search_index AS idx SET
            oa_title=coalesce(item.title, ''), attachment_filename=coalesce(file.original_name, ''),
            tags_text=coalesce((SELECT group_concat(value, ' ') FROM json_each(idx.tags_json)), '')
        FROM markdown_exports AS exp JOIN files AS file ON exp.source_file_id=file.id
        JOIN oa_items AS item ON file.oa_item_id=item.id WHERE idx.export_id=exp.id
    """)
    fields = ", ".join(COLUMNS)
    op.execute("DROP TABLE markdown_search_fts")
    op.execute(f"CREATE VIRTUAL TABLE markdown_search_fts USING fts5({fields}, "
               "content='markdown_search_index', content_rowid='export_id', tokenize='trigram')")
    op.execute("INSERT INTO markdown_search_fts(markdown_search_fts) VALUES('rebuild')")
    insert = (f"INSERT INTO markdown_search_fts(rowid, {fields}) VALUES(new.export_id, "
              + ", ".join(f"new.{field}" for field in COLUMNS) + ");")
    delete = (f"INSERT INTO markdown_search_fts(markdown_search_fts, rowid, {fields}) VALUES('delete', old.export_id, "
              + ", ".join(f"old.{field}" for field in COLUMNS) + ");")
    for event, action in (("INSERT", insert), ("DELETE", delete), ("UPDATE", delete + insert)):
        op.execute(f"CREATE TRIGGER search_index_{event} AFTER {event} ON markdown_search_index BEGIN {action} END")


def downgrade():
    for event in ("INSERT", "DELETE", "UPDATE"):
        op.execute(f"DROP TRIGGER search_index_{event}")
    op.execute("DROP TABLE markdown_search_fts")
    for field in reversed(COLUMNS[:-1]):
        op.execute(f"ALTER TABLE markdown_search_index DROP COLUMN {field}")
    op.execute("CREATE VIRTUAL TABLE markdown_search_fts USING fts5(body_text, content='markdown_search_index', "
               "content_rowid='export_id', tokenize='trigram')")
    op.execute("INSERT INTO markdown_search_fts(markdown_search_fts) VALUES('rebuild')")
