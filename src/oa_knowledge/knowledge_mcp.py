"""Local stdio tools for the published archive."""
from pathlib import Path
from typing import Annotated, Any

import typer
from pydantic import Field

from oa_knowledge.config import load_settings
from oa_knowledge.knowledge_search_cli import _readonly_engine
from oa_knowledge.web.knowledge_search import (
    published_document_body, recent_policy_documents, search_knowledge, validate_search_cursor,
)


def serve(config: Path | None = typer.Option(None, "--config", exists=True, dir_okay=False)) -> None:
    """Serve published OA documents to a local MCP client over standard input/output."""
    from mcp.server.fastmcp import FastMCP

    settings = load_settings(config)
    server = FastMCP("OARadar")

    @server.tool()
    def search_oa_documents(query: str, tag: str = "", category: str = "", before: str | None = None) -> dict[str, Any]:
        """Search published attachments. Pass next_cursor as before for the following page."""
        validate_search_cursor(before)
        with _readonly_engine(settings) as engine:
            return search_knowledge(settings, query=query, tag=tag, category=category, before=before, engine=engine)

    @server.tool()
    def get_oa_document_markdown(export_id: Annotated[int, Field(ge=1, le=(1 << 63) - 1)]) -> str:
        """Read the published Markdown for an eligible export ID."""
        with _readonly_engine(settings) as engine:
            body = published_document_body(settings, export_id, engine)
        if body is None:
            raise ValueError("Published document unavailable.")
        return body

    @server.tool()
    def list_recent_policies(limit: Annotated[int, Field(ge=1, le=100)] = 25) -> list[dict[str, Any]]:
        """List published policy documents in descending order of export update."""
        with _readonly_engine(settings) as engine:
            return recent_policy_documents(settings, limit, engine)

    server.run(transport="stdio")
