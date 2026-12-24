import asyncio
import sys

import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from sqlalchemy.orm import Session

from oa_knowledge.config import load_settings
from oa_knowledge.db.engine import managed_engine
from oa_knowledge.db.migrate import upgrade_database
from oa_knowledge.db.models import ArchivedFile, MarkdownExport, OAItem, OAManifestItem
from oa_knowledge.web.knowledge_search import rebuild_search_index


def test_mcp_reads_synthetic_archive_over_stdio(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({
        "app": {"data_root": str(tmp_path / "data")},
        "runtime": {"state_root": str(tmp_path / "state")},
    }), encoding="utf-8")
    settings = load_settings(config)
    database = settings.database_path
    upgrade_database(database)
    ids = {}
    with managed_engine(settings) as engine, Session(engine) as db:
        for key in ("published", "withdrawn"):
            item = OAItem(oa_item_key=key, title="合成制度", source_channel="done")
            manifest = OAManifestItem(oa_item_key=key, title=item.title, list_page=1, processing_status="downloaded")
            db.add_all([item, manifest])
            db.flush()
            source = ArchivedFile(oa_item_id=item.id, attachment_key=key, original_name=f"{key}.txt",
                                  file_role="direct_attachment", source_container_key=key)
            db.add(source)
            db.flush()
            path = settings.markdown_export.source_markdown_dir / f"{key}.md"
            export = MarkdownExport(oa_item_id=item.id, source_file_id=source.id, source_sha256="a" * 64,
                                    source_relpath=f"originals/{key}.txt", markdown_relpath=path.as_posix(),
                                    parse_engine="synthetic", parse_engine_version="1", parse_config_hash="1",
                                    schema_version="1", status="success")
            target = settings.workspace_root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"---\ntags: [制度]\n---\nsynthetic {key}\n", encoding="utf-8")
            db.add(export)
            db.flush()
            ids[key] = export.id
        db.commit()
        assert rebuild_search_index(settings, engine)["indexed"] == 2
        # Change visibility after indexing so the hidden document still has a search hit.
        db.query(OAManifestItem).filter_by(oa_item_key="withdrawn").one().processing_status = "skipped"
        db.commit()
    before = database.read_bytes()
    server = StdioServerParameters(command=sys.executable, args=[
        "-m", "oa_knowledge.cli", "mcp", "--config", str(config),
    ])

    async def check():
        async with stdio_client(server) as streams, ClientSession(*streams) as client:
            await client.initialize()
            catalog = await client.list_tools()
            assert {tool.name for tool in catalog.tools} == {
                "search_oa_documents", "get_oa_document_markdown", "list_recent_policies",
            }
            search = await client.call_tool("search_oa_documents", {"query": "synthetic"})
            assert not search.isError
            assert [item["id"] for item in search.structuredContent["items"]] == [ids["published"]]
            recent = await client.call_tool("list_recent_policies", {})
            assert not recent.isError
            assert [item["id"] for item in recent.structuredContent["result"]] == [ids["published"]]
            body = await client.call_tool("get_oa_document_markdown", {"export_id": ids["published"]})
            assert not body.isError and body.content[0].text == "synthetic published\n"
            hidden = await client.call_tool("get_oa_document_markdown", {"export_id": ids["withdrawn"]})
            assert hidden.isError
            assert "synthetic withdrawn" not in hidden.content[0].text

    asyncio.run(asyncio.wait_for(check(), timeout=45))
    assert database.read_bytes() == before
