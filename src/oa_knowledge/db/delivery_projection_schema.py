"""SQLite DDL shared by migration 0048 and metadata-created databases."""
ITEM_KEY = "SELECT oa_item_key FROM oa_items WHERE id = {row}.oa_item_id"
FILE_KEY = ("SELECT i.oa_item_key FROM oa_items i JOIN files f ON i.id = f.oa_item_id "
            "WHERE f.id = {row}.")
KEY_QUERIES = {
    "oa_items": "SELECT {row}.oa_item_key",
    "oa_manifest_items": "SELECT {row}.oa_item_key",
    "title_screening_overrides": "SELECT {row}.oa_item_key",
    "classification_decisions": "SELECT {row}.oa_item_key",
    "archive_classification_results": "SELECT {row}.oa_item_key",
    "files": ITEM_KEY,
    "parse_jobs": FILE_KEY + "file_id",
    "markdown_tasks": FILE_KEY + "source_file_id",
    "markdown_exports": ITEM_KEY + " UNION " + FILE_KEY + "source_file_id",
    "archive_classification_plans": None,
}


def invalidation_triggers():
    for table, query in KEY_QUERIES.items():
        for event, rows in (("INSERT", ["NEW"]), ("DELETE", ["OLD"]), ("UPDATE", ["OLD", "NEW"])):
            delete = "DELETE FROM item_delivery_projection"
            if query:
                keys = " UNION ".join(query.format(row=row) for row in rows)
                delete += f" WHERE oa_item_key IN ({keys})"
            yield (f"CREATE TRIGGER IF NOT EXISTS delivery_projection_{table}_{event} AFTER {event} ON {table} "
                       f"BEGIN {delete}; END")
