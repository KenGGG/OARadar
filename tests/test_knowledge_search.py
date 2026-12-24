from datetime import datetime
from pathlib import Path

import pytest

from oa_knowledge.db.migrate import upgrade_database

from sqlalchemy.orm import Session

from oa_knowledge.archive_classification import CATEGORIES
from oa_knowledge.config import load_settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.models import ArchivedFile, Base, ClassificationDecision, ClassificationRun, MarkdownExport, OAItem, OAManifestItem
from oa_knowledge.web import knowledge_search


def test_search_counts_follow_connection_and_database_revisions(config_file):
    from contextlib import closing
    import sqlite3
    from sqlalchemy import event

    settings = load_settings(config_file)
    upgrade_database(settings.database_path)
    engine = create_db_engine(settings.database_path)
    count_queries = []

    @event.listens_for(engine, "before_cursor_execute")
    def record(_connection, _cursor, statement, *_args):
        if "count(markdown_search_index.export_id)" in statement:
            count_queries.append(statement)

    def search(query):
        return knowledge_search.search_knowledge(
            settings, engine=engine, query=query, tag="", category="", before=None
        )

    try:
        assert search("synthetic")["scanned"] == search("another")["scanned"] == 0
        assert len(count_queries) == 1
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE synthetic_changes(value INTEGER)")
            connection.exec_driver_sql("INSERT INTO synthetic_changes VALUES (1)")
        search("changed locally")
        assert len(count_queries) == 2
        with closing(sqlite3.connect(settings.database_path)) as other, other:
            other.execute("UPDATE synthetic_changes SET value=2")
        search("changed elsewhere")
        assert len(count_queries) == 3
        with engine.connect() as connection:
            connection.exec_driver_sql("UPDATE synthetic_changes SET value=3")
            for _ in range(2):
                knowledge_search.search_knowledge(
                    settings, engine=connection, query="pending", tag="", category="", before=None
                )
        assert len(count_queries) == 5
        search("after rollback")
        assert len(count_queries) == 6
    finally:
        engine.dispose()


@pytest.mark.parametrize("contents", [None, b"synthetic invalid SQLite file"])
def test_read_commands_leave_missing_or_damaged_database_untouched(config_file, contents):
    from typer.testing import CliRunner
    from oa_knowledge.cli import app

    path = load_settings(config_file).database_path
    if contents is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
    for command in (["search", "synthetic"], ["read-document", "1"], ["recent-policies"]):
        result = CliRunner().invoke(app, [*command, "--config", str(config_file)])
        assert result.exit_code == 1
        if contents is None:
            assert "database is missing" in result.output
            assert not path.exists()
        else:
            assert "Could not read the local search index" in result.output
            assert path.read_bytes() == contents


def test_read_commands_leave_an_unmigrated_database_untouched(config_file):
    import sqlite3
    from typer.testing import CliRunner
    from oa_knowledge.cli import app

    path = load_settings(config_file).database_path
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE synthetic_legacy (value TEXT)")
    connection.close()
    original = path.read_bytes()
    for command in (["search", "synthetic"], ["read-document", "1"], ["recent-policies"]):
        result = CliRunner().invoke(app, [*command, "--config", str(config_file)])
        assert result.exit_code == 1
        assert "Check database access and migration status." in result.output
        assert path.read_bytes() == original


@pytest.mark.parametrize("first_export_id", [1, (1 << 63) - 10])
def test_search_matches_indexed_fields_with_independent_source_and_tag_filters(config_file, monkeypatch, first_export_id):
    settings = load_settings(config_file)
    engine = create_db_engine(settings.database_path)
    upgrade_database(settings.database_path)
    source_dir = settings.markdown_export.source_markdown_dir
    with Session(engine) as session:
        for key, status, category in (("keep", "downloaded", "GROUP"), ("skip", "skipped", "GROUP"),
                ("other", "downloaded", "SELF"), ("unsafe", "downloaded", "GROUP"), ("excluded", "downloaded", "GROUP")):
            item = OAItem(oa_item_key=key, title="合成标题", source_channel="done")
            session.add_all([item, OAManifestItem(oa_item_key=key, title=item.title, list_page=1, processing_status=status)])
            session.flush()
            file = ArchivedFile(oa_item_id=item.id, attachment_key=key, original_name=f"{key}.txt",
                file_role="direct_attachment", source_container_key=key)
            session.add(file)
            session.flush()
            relative = source_dir / f"{key}.md" if key != "unsafe" else Path("outside/unsafe.md")
            if key == "keep":
                relative = Path(CATEGORIES["GROUP"]) / "synthetic" / "keep.md"
            export = MarkdownExport(oa_item_id=item.id, source_file_id=file.id, source_sha256="a" * 64,
                source_relpath=f"originals/{key}.txt", markdown_relpath=relative.as_posix(),
                parse_engine="synthetic", parse_engine_version="1", parse_config_hash="1", schema_version="1", status="success")
            if key == "keep":
                export.id = first_export_id
            export.updated_at = datetime(2026, 1, 2 if key == "keep" else 1)
            session.add(export)
            if key == "keep":
                session.flush()
                export_id = export.id
            target = settings.workspace_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"---\narchive_category_id: {category}\ntags: [合成标签, 制度, Straße]\n---\n合成正文内容\n", encoding="utf-8")
        run = ClassificationRun(run_id="synthetic", run_kind="full", input_signature="0" * 64,
            manifest_sha256="0" * 64, exclusion_policy_sha256="0" * 64, rule_version="1",
            schema_version="1", prompt_version="1", model_name="synthetic", private_config_sha256="0" * 64)
        session.add(run)
        session.flush()
        session.add(ClassificationDecision(classification_run_id=run.id, oa_item_key="excluded",
            version=1, is_current=True, decision_input_sha256="0" * 64, decision_source="metadata_rule",
            classification_status="excluded", content_integrity_status="ok", initiator_type="unknown",
            normalized_title="合成标题", classification_confidence=0, rule_version="1", private_config_sha256="0" * 64))
        session.commit()
    assert knowledge_search.rebuild_search_index(settings, engine) == {"indexed": 2, "unavailable": 1}
    assert knowledge_search.published_document_body(settings, export_id, engine) == "合成正文内容\n"
    assert knowledge_search.published_document_body(settings, export_id + 1, engine) is None
    policies = knowledge_search.recent_policy_documents(settings, 25, engine)
    assert [doc["filename"] for doc in policies] == ["keep.txt", "other.txt"]
    assert [doc["oa_item_key"] for doc in policies] == ["keep", "other"]
    assert knowledge_search.recent_policy_documents(settings, 1, engine) == policies[:1]
    engine.dispose()

    # SQLite changes data_version when another connection commits a write,
    # including writes that have not yet been checkpointed from the WAL.
    import sqlite3
    import json
    from contextlib import closing
    from typer.testing import CliRunner
    from oa_knowledge.cli import app

    with closing(sqlite3.connect(settings.database_path)) as observer:
        version = observer.execute("PRAGMA data_version").fetchone()
        runner = CliRunner()
        config = ["--config", str(config_file)]
        page_cli = runner.invoke(app, ["search", "正文", "--json", *config])
        assert page_cli.exit_code == 0
        assert {item["filename"] for item in json.loads(page_cli.output)["items"]} == {"keep.txt", "other.txt"}
        body_cli = runner.invoke(app, ["read-document", str(export_id), *config])
        assert body_cli.exit_code == 0 and body_cli.output == "合成正文内容\n"
        recent_cli = runner.invoke(app, ["recent-policies", *config])
        assert recent_cli.exit_code == 0 and json.loads(recent_cli.output) == policies
        assert observer.execute("PRAGMA data_version").fetchone() == version

    from oa_knowledge.web.workflow_views import markdown_document_path

    assert markdown_document_path(settings, export_id).read_text(encoding="utf8").endswith("合成正文内容\n")
    search = knowledge_search.search_knowledge
    result = search(settings, query="正文", category="GROUP", tag="合成标签", before=None)
    assert [item["filename"] for item in result["items"]] == ["keep.txt"]
    assert result["items"][0]["oa_item_key"] == "keep"
    assert result["items"][0]["snippet"] == "合成正文内容"
    assert result["unavailable"] == 1
    assert result["next_cursor"] is None
    assert len(search(settings, query="合成标签", category="", tag="", before=None)["items"]) == 2

    from oa_knowledge.web.delivery_facts import refresh_missing_delivery_facts
    rebuild = runner.invoke(app, ["ops", "rebuild-search-index", *config])
    assert rebuild.exit_code == 0, rebuild.output
    assert json.loads(rebuild.stdout) == {"indexed": 2, "unavailable": 1}
    strict = runner.invoke(app, ["ops", "rebuild-search-index", "--require-complete", *config])
    assert strict.exit_code == 1
    assert json.loads(strict.stdout) == json.loads(rebuild.stdout)
    with Session(engine) as session:
        assert refresh_missing_delivery_facts(session) == 0
    assert search(settings, query="正文", category="GROUP", tag="合成标签", before=None) == result

    from oa_knowledge.db.models import ItemDeliveryProjection
    with Session(engine) as session:
        session.delete(session.get(ItemDeliveryProjection, "keep"))
        session.commit()
    classified = []
    original = knowledge_search.classification_facts

    def record_classifications(session, keys, **kwargs):
        classified.extend(keys)
        return original(session, keys, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(knowledge_search, "classification_facts", record_classifications)
        assert search(settings, query="正文", category="GROUP", tag="合成标签", before=None) == result
    assert classified == ["keep"]
    with Session(engine) as session:
        assert refresh_missing_delivery_facts(session) == 1
        session.commit()

    monkeypatch.setattr(knowledge_search, "SCAN_LIMIT", 2)
    first = search(settings, query="正文", category="GROUP", tag="", before=None)
    assert [item["filename"] for item in first["items"]] == ["keep.txt"]
    assert first["next_cursor"] is None
    monkeypatch.setattr(knowledge_search, "PAGE_LIMIT", 1)
    page = search(settings, query="正文", category="", tag="STRASSE", before=None)
    next_page = search(settings, query="正文", category="", tag="STRASSE", before=page["next_cursor"])
    cursor = page["next_cursor"]
    assert isinstance(cursor, str if first_export_id > (1 << 53) - 1 else int)
    assert int(str(cursor).split(":")[-1]) == page["items"][0]["id"]
    assert next_page["next_cursor"] is None
    assert {page["items"][0]["filename"], next_page["items"][0]["filename"]} == {"keep.txt", "other.txt"}
    args = ["search", "正文", "--tag", "STRASSE", "--json", *config]
    with closing(sqlite3.connect(settings.database_path)) as observer:
        version = observer.execute("PRAGMA data_version").fetchone()
        initial = runner.invoke(app, args)
        assert initial.exit_code == 0, initial.output
        cli_page = json.loads(initial.stdout)
        assert cli_page == page
        continued = runner.invoke(app, [*args, "--before", str(cli_page["next_cursor"])])
        assert continued.exit_code == 0, continued.output
        assert json.loads(continued.stdout) == next_page
        for invalid in ("0", "r1e999:1", "rnan:2", "r0:9223372036854775808"):
            rejected = runner.invoke(app, [*args, "--before", invalid])
            assert rejected.exit_code == 2
            assert "next_cursor" in rejected.output
        assert observer.execute("PRAGMA data_version").fetchone() == version

    ranked = search(settings, query="正文内容", category="", tag="", before=None)
    assert isinstance(ranked["next_cursor"], str)
    with engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM markdown_search_index WHERE export_id=?",
                                   (ranked["items"][0]["id"],))
    from sqlalchemy import event
    with engine.connect() as connection:
        plans = []

        @event.listens_for(connection, "before_cursor_execute")
        def explain_ranked_page(conn, cursor, statement, parameters, context, executemany):
            if "ranked_matches AS MATERIALIZED" in statement:
                with closing(conn.connection.driver_connection.cursor()) as probe:
                    plans.append(probe.execute("EXPLAIN QUERY PLAN " + statement, parameters).fetchall())

        connection.exec_driver_sql("PRAGMA query_only=ON")
        try:
            remainder = search(settings, query="正文内容", category="", tag="", before=ranked["next_cursor"], engine=connection)
        finally:
            connection.exec_driver_sql("PRAGMA query_only=OFF")
        assert len(plans) == 1
        assert sum("markdown_search_fts VIRTUAL TABLE INDEX" in row[3] for row in plans[0]) == 1
    assert len(remainder["items"]) == 1
    assert remainder["items"][0]["id"] != ranked["items"][0]["id"]

    monkeypatch.setattr(knowledge_search, "MAX_DOCUMENT_BYTES", 1)
    assert search(settings, query="正文", category="", tag="", before=None)["unavailable"] == 3


def test_fts5_search_handles_2char_3char_case_insensitive_and_reindex_updates(config_file):
    from sqlalchemy import text
    from oa_knowledge.config import load_settings
    from oa_knowledge.db.engine import create_db_engine
    from oa_knowledge.db.models import ArchivedFile, Base, MarkdownExport, OAItem, OAManifestItem
    from oa_knowledge.web.knowledge_search import search_knowledge

    settings = load_settings(config_file)
    engine = create_db_engine(settings.database_path)
    upgrade_database(settings.database_path)
    rel = settings.markdown_export.source_markdown_dir / "fts-doc.md"
    target = settings.workspace_root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("---\narchive_category_id: SELF\ntags: [制度]\n---\n" + "合成段落\n" * 8000
                      + "旧版本正文内容 AlphaBeta\n跨行关键词\n", encoding="utf-8")

    with Session(engine) as session:
        item = OAItem(oa_item_key="done:fts-1", title="FTS 合成事项", source_channel="done")
        session.add_all([item, OAManifestItem(oa_item_key="done:fts-1", title=item.title, list_page=1, processing_status="downloaded")])
        session.flush()
        file_rec = ArchivedFile(
            oa_item_id=item.id, attachment_key="att-1", original_name="fts-doc.pdf",
            file_role="direct_attachment", source_container_key="root",
        )
        session.add(file_rec)
        session.flush()
        export = MarkdownExport(
            oa_item_id=item.id, source_file_id=file_rec.id, source_sha256="b" * 64,
            source_relpath="originals/fts-doc.pdf", markdown_relpath=rel.as_posix(),
            parse_engine="synthetic", parse_engine_version="1", parse_config_hash="1",
            schema_version="1", status="success",
        )
        session.add(export)
        session.commit()

    knowledge_search.rebuild_search_index(settings, engine)
    # 2-char Chinese query, 3+-char trigram query, and case-insensitive ASCII query.
    assert len(search_knowledge(settings, query="正文", tag="", category="", before=None, engine=engine)["items"]) == 1
    assert len(search_knowledge(settings, query="正文内容", tag="", category="", before=None, engine=engine)["items"]) == 1
    hits = search_knowledge(settings, query="alphabeta", tag="", category="", before=None, engine=engine)["items"]
    assert [hit["snippet"] for hit in hits] == ["旧版本正文内容 AlphaBeta"]

    from oa_knowledge.web.delivery_facts import refresh_missing_delivery_facts
    with Session(engine) as session:
        assert refresh_missing_delivery_facts(session) == 1
        session.commit()

    with engine.connect() as connection:
        from sqlalchemy import event
        statements = []

        @event.listens_for(connection, "before_cursor_execute")
        def capture_query(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement.lower())

        connection.exec_driver_sql("PRAGMA query_only=ON")
        for term in ("合成事项", "fts-doc.pdf", "制度", "AlphaBeta\n跨行"):
            matches = search_knowledge(settings, query=term, tag="制度", category="", before=None, engine=connection)
            assert [entry["filename"] for entry in matches["items"]] == ["fts-doc.pdf"]
        assert matches["items"][0]["snippet"] == "旧版本正文内容 AlphaBeta\n跨行关键词"
        assert not search_knowledge(settings, query="AlphaBeta", tag="其他标签", category="", before=None, engine=connection)["items"]
        connection.exec_driver_sql("PRAGMA query_only=OFF")

    assert not any("parse_jobs" in sql or "markdown_tasks" in sql for sql in statements)

    from typer.testing import CliRunner
    from oa_knowledge.cli import app
    import json

    result = CliRunner().invoke(app, ["search", "AlphaBeta", "--json", "--config", str(config_file)])
    assert result.exit_code == 0, result.output
    assert [entry["filename"] for entry in json.loads(result.stdout)["items"]] == ["fts-doc.pdf"]

    # Update the file on disk with a bumped mtime/size and confirm stale FTS5 row is cleanly replaced.
    target.write_text("---\narchive_category_id: SELF\ntags: [制度]\n---\n更新后的全新条款 GammaDelta\n", encoding="utf-8")
    knowledge_search.rebuild_search_index(settings, engine)
    assert search_knowledge(settings, query="AlphaBeta", tag="", category="", before=None, engine=engine)["items"] == []
    updated = search_knowledge(settings, query="GammaDelta", tag="", category="", before=None, engine=engine)
    assert len(updated["items"]) == 1
    assert "GammaDelta" in updated["items"][0]["snippet"]
    read_args = ["read-document", str(updated["items"][0]["id"]), "--config", str(config_file)]
    reader = CliRunner()
    recent_args = ["recent-policies", "--config", str(config_file), "--limit", "1"]
    assert json.loads(reader.invoke(app, recent_args).stdout)[0]["id"] == updated["items"][0]["id"]
    document = reader.invoke(app, read_args)
    assert document.exit_code == 0, document.output
    assert document.stdout == "更新后的全新条款 GammaDelta\n"

    missing = target.with_suffix(".unavailable")
    target.rename(missing)
    try:
        report = knowledge_search.rebuild_search_index(settings, engine, refresh_projections=True)
        assert report == {"indexed": 0, "unavailable": 1}
        assert not search_knowledge(settings, query="GammaDelta", tag="", category="", before=None, engine=engine)["items"]
        assert reader.invoke(app, read_args).exit_code == 1
        assert json.loads(reader.invoke(app, recent_args).stdout) == []
    finally:
        missing.rename(target)
    assert knowledge_search.rebuild_search_index(settings, engine) == {"indexed": 1, "unavailable": 0}
    assert reader.invoke(app, read_args).stdout == document.stdout

    # A replacement that cannot be indexed must retire the previous searchable body.
    with Session(engine) as session:
        export_id = updated["items"][0]["id"]
        size = target.stat().st_size
        with target.open("ab") as stream:
            stream.truncate(knowledge_search.MAX_DOCUMENT_BYTES + 1)
        try:
            assert knowledge_search.upsert_markdown_search_index(session, settings, export_id, rel.as_posix()) is None
            assert session.scalar(text("SELECT count(*) FROM markdown_search_fts WHERE markdown_search_fts MATCH 'GammaDelta'")) == 0
        finally:
            with target.open("r+b") as stream:
                stream.truncate(size)
            session.rollback()

    from oa_knowledge.db.models import ItemDeliveryProjection, TitleScreeningPlan
    from test_title_screening import specification

    with Session(engine) as session:
        assert session.query(ItemDeliveryProjection).one().search_visible is True
        spec = specification()
        spec["title_only_pattern"] = "合成事项"
        plan = TitleScreeningPlan(version="synthetic", spec_json=json.dumps(spec), source_sha256="0" * 64, active=True)
        session.add(plan)
        session.commit()
        denied = reader.invoke(app, read_args)
        assert json.loads(reader.invoke(app, recent_args).stdout) == []
        assert denied.exit_code == 1
        assert "Published document unavailable." in denied.output
        assert "GammaDelta" not in denied.output
        assert search_knowledge(settings, query="GammaDelta", tag="", category="", before=None, engine=engine)["items"] == []
        assert refresh_missing_delivery_facts(session) == 1
        session.commit()
        assert session.query(ItemDeliveryProjection).one().search_visible is False
        assert reader.invoke(app, read_args).exit_code == 1
        assert refresh_missing_delivery_facts(session) == 0
        assert search_knowledge(settings, query="GammaDelta", tag="", category="", before=None, engine=engine)["items"] == []

        from oa_knowledge.db.models import TitleScreeningOverride
        for action, visible in (("download", True), ("skip", False), ("download", True), ("inherit", False)):
            session.add(TitleScreeningOverride(oa_item_key=updated["items"][0]["oa_item_key"],
                        action=action, reason="synthetic review", previous_json="{}"))
            session.commit()
            assert session.query(ItemDeliveryProjection).count() == 0
            for materialized in (False, True):
                if materialized:
                    assert refresh_missing_delivery_facts(session) == 1
                    session.commit()
                matches = search_knowledge(settings, query="GammaDelta", tag="", category="", before=None, engine=engine)
                assert bool(matches["items"]) == visible
                assert (reader.invoke(app, read_args).exit_code == 0) == visible

    with Session(engine) as session:
        session.execute(text("INSERT INTO markdown_search_fts(markdown_search_fts) VALUES('integrity-check')"))
    engine.dispose()
