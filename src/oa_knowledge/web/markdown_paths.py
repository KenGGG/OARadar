"""Restrict Web reads to published Markdown export directories."""
from pathlib import Path

from oa_knowledge.archive_classification import CATEGORIES
from oa_knowledge.config import Settings
from oa_knowledge.storage_paths import resolve_data_path


def resolve_markdown_export_path(settings: Settings, relative_path: str) -> Path:
    workspace = settings.workspace_root.resolve()
    path = resolve_data_path(workspace, relative_path, allowed_prefixes=(
        settings.markdown_export.source_markdown_dir.as_posix(), *CATEGORIES.values(),
    ))
    current = workspace
    for part in path.relative_to(workspace).parts:
        current /= part
        if current.is_junction():
            raise ValueError("junction Markdown paths are not allowed")
    return path
