"""Safe local runtime and final-original path helpers."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from oa_knowledge.storage_paths import resolve_data_path

if TYPE_CHECKING:
    from oa_knowledge.config import Settings


def installation_root() -> Path:
    """Locate project-owned tools for source and local wheel installations.

    The console and its workers may run from an installed wheel in the
    project's .venv. Never discover local executables via the caller's cwd.
    """
    package = Path(__file__).resolve().parent
    prefix = Path(sys.prefix).resolve()
    if prefix.name == ".venv" and package.is_relative_to(prefix) and (prefix.parent / "pyproject.toml").is_file():
        return prefix.parent
    return package.parent.parent


def ensure_owned_directory(path: Path, *, mode: int = 0o700) -> Path:
    """Create one private local runtime directory without following a symlink."""
    resolved = path.expanduser().resolve(strict=False)
    if resolved == resolved.parent:
        raise ValueError("runtime directory must not be a filesystem root")
    if resolved.exists() and resolved.is_symlink():
        raise ValueError("runtime directory must not be a symlink")
    resolved.mkdir(parents=True, exist_ok=True, mode=mode)
    if resolved.is_symlink() or not resolved.is_dir():
        raise ValueError("runtime directory is not a real directory")
    os.chmod(resolved, mode)
    return resolved


def resolve_original_path(settings: "Settings", relpath: str) -> Path:
    """Resolve only a final immutable-original path below ``data/originals``."""
    return resolve_data_path(
        settings.data_root,
        relpath,
        allowed_prefixes=("originals",),
    )


def resolve_cache_path(settings: "Settings", relpath: str) -> Path:
    """Resolve a relative rebuildable product below the private cache root."""
    relative = Path(relpath)
    if not relpath or relative.is_absolute() or ".." in relative.parts:
        raise ValueError("cache path must be a non-empty relative path")
    root = settings.cache_root.resolve()
    candidate = (root / relative).resolve(strict=False)
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("cache path escapes the cache root") from exc
    return candidate
