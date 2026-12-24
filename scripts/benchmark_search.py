"""Measure synthetic archive searches, pagination, and reads during an uncommitted write."""
import hashlib
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from sqlalchemy import insert, text
from sqlalchemy.orm import Session

from oa_knowledge.config import Settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.db.migrate import upgrade_database
from oa_knowledge.db.models import ArchivedFile, MarkdownExport, OAItem, OAManifestItem, TitleScreeningPlan
from oa_knowledge.title_screening import SIMPLE_ORDER
from oa_knowledge.web.delivery_facts import refresh_missing_delivery_facts
from oa_knowledge.web.knowledge_search import search_knowledge


def seed(session, count):
    rules = [{"id": key, "name": key, "pattern": "DEFAULT" if key == "DEFAULT" else f"synthetic-exclude-{key}",
              "action": "保留下载" if key == "DEFAULT" else "建议排除"} for key in SIMPLE_ORDER]
    spec = json.dumps({"version": "benchmark", "rules": rules,
                       "custom_patterns": {"admin_purpose": "synthetic-admin", "workflow": "synthetic-flow"}})
    session.add(TitleScreeningPlan(version="benchmark", spec_json=spec, active=True,
                                   source_sha256=hashlib.sha256(spec.encode()).hexdigest()))
    # Keep count visible documents and one indexed document denied by the active policy.
    excluded_id = count + 1
    ids = range(1, excluded_id + 1)
    excluded_title = "synthetic-exclude-E01"
    session.execute(insert(OAItem), [
        dict(id=i, oa_item_key=str(i), source_channel="done", title=excluded_title if i == excluded_id else "Synthetic")
        for i in ids
    ])
    session.add(OAManifestItem(oa_item_key=str(excluded_id), title=excluded_title, list_page=1))
    session.execute(insert(ArchivedFile), [
        dict(id=i, oa_item_id=i, attachment_key=str(i), original_name="example.pdf",
             file_role="direct_attachment", source_container_key="root") for i in ids
    ])
    session.execute(insert(MarkdownExport), [
        dict(id=i, oa_item_id=i, source_file_id=i, source_sha256="a" * 64,
             source_relpath=f"originals/{i}", markdown_relpath=f"docs/{i}.md", parse_engine="synthetic",
             parse_engine_version="1", parse_config_hash="1", schema_version="1", status="success") for i in ids
    ])
    session.execute(text("""
        INSERT INTO markdown_search_index(export_id, markdown_relpath, file_mtime_ns, file_size, tags_json, body_text)
        SELECT id, markdown_relpath, 1, 24, '[]', CASE WHEN id=100 THEN 'needle' ELSE 'other text' END
        FROM markdown_exports
    """))


def measure(settings, engine, count):
    samples = []
    for attempt in range(8):
        start = perf_counter()
        page = search_knowledge(settings, query="needle", tag="", category="", before=None, engine=engine)
        elapsed = (perf_counter() - start) * 1000
        assert page["scanned"] == count and [row["id"] for row in page["items"]] == [100]
        if attempt:
            samples.append(elapsed)
    return median(samples)


def check_broad_pages(settings, engine, count):
    cursor = None
    ids = []
    timings = []
    while True:
        start = perf_counter()
        page = search_knowledge(settings, query="other text", tag="", category="", before=cursor, engine=engine)
        timings.append((perf_counter() - start) * 1000)
        assert page["scanned"] == count and page["unavailable"] == 0
        ids.extend(row["id"] for row in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
        assert page["items"] and len(ids) < count
    assert ids == [i for i in range(count, 0, -1) if i != 100]
    return len(timings), median(timings)


def main():
    count = 2000
    with TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        settings = Settings.model_validate({
            "app": {"data_root": root / "data"},
            "runtime": {"state_root": root / "state", "cache_root": root / "cache"},
        })
        if not settings.database_path.is_relative_to(root) or settings.database_path.exists():
            raise RuntimeError("Benchmark requires a fresh temporary database")
        upgrade_database(settings.database_path)
        engine = create_db_engine(settings.database_path)
        try:
            with Session(engine) as session, session.begin():
                seed(session, count)
            print(f"fallback median: {measure(settings, engine, count):.2f} ms")
            with Session(engine) as session, session.begin():
                while refresh_missing_delivery_facts(session, limit=250):
                    continue
            print(f"projected median: {measure(settings, engine, count):.2f} ms")
            pages, latency = check_broad_pages(settings, engine, count)
            print(f"broad query: {pages} pages, median {latency:.2f} ms/page")
            with engine.connect() as writer:
                writer.exec_driver_sql("BEGIN IMMEDIATE")
                writer.exec_driver_sql("UPDATE markdown_search_index SET body_text='uncommitted' WHERE export_id=100")
                print(f"selective median during write: {measure(settings, engine, count):.2f} ms")
                pages, latency = check_broad_pages(settings, engine, count)
                print(f"broad query during write: {pages} pages, median {latency:.2f} ms/page")
                writer.commit()
            assert not search_knowledge(settings, query="needle", tag="", category="", before=None, engine=engine)["items"]
            committed = search_knowledge(settings, query="uncommitted", tag="", category="", before=None, engine=engine)
            assert [row["id"] for row in committed["items"]] == [100]
        finally:
            engine.dispose()


if __name__ == "__main__":
    main()
