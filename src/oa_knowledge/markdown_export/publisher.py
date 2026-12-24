from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import unquote

import yaml

from oa_knowledge.archive.naming import validate_relative_path
from oa_knowledge.archive.writer import windows_io_path


class PublicationError(ValueError):
    pass


def _direct_child(path: Path, parent: Path) -> None:
    if path.is_symlink() or path.is_junction() or path.resolve().parent != parent.resolve():
        raise PublicationError('publication path escapes expected directory')


IMAGE_LINK = re.compile(r"!\[[^]]*\]\(([^)]+)\)")
SAFE_INLINE_IMAGE = re.compile(r"^data:image/(?:png|jpe?g|gif|webp);base64,[A-Za-z0-9+/=.,_-]*$", re.IGNORECASE)


def _validate(content: str, destination: Path, expected_sha256: str, assets_dir: Path | None) -> None:
    if not content.strip() or not content.startswith("---\n"):
        raise PublicationError("Markdown is empty or has no frontmatter")
    try:
        metadata = yaml.safe_load(content.removeprefix("---\n").split("\n---\n", 1)[0])
    except (yaml.YAMLError, IndexError) as exc:
        raise PublicationError("invalid YAML frontmatter") from exc
    if not isinstance(metadata, dict) or metadata.get("source_sha256") != expected_sha256:
        raise PublicationError("source_sha256 mismatch")
    for link in IMAGE_LINK.findall(content):
        if link.startswith("data:"):
            if not SAFE_INLINE_IMAGE.fullmatch(link):
                raise PublicationError("unsafe image URI")
            continue
        try:
            relative = validate_relative_path(unquote(link.split("#", 1)[0]))
        except ValueError as exc:
            raise PublicationError("unsafe image link") from exc
        if any(":" in part or "\x00" in part for part in relative.parts):
            raise PublicationError("unsafe image link")
        parent, parts = destination.parent, relative.parts
        if parts[0] == destination.name.removesuffix(".md") + ".assets":
            if assets_dir is None:
                raise PublicationError("missing image assets")
            parent, parts = assets_dir, parts[1:]
        candidate = parent.joinpath(*parts)
        if not candidate.resolve().is_relative_to(parent.resolve()):
            raise PublicationError("unsafe image link")
        if not candidate.is_file():
            raise PublicationError(f"missing image asset: {link}")
    if metadata.get("parse_status") in {"failed", "unsupported"} and not metadata.get("last_error_code"):
        raise PublicationError("failure placeholder has no error code")


def stage_markdown(destination: Path, content: str, expected_sha256: str | None, assets_dir: Path | None) -> Path:
    """Build a replacement on the destination volume. Item indexes have no source hash."""
    destination = windows_io_path(destination, allow_long_children=True)
    if assets_dir is not None:
        assets_dir = windows_io_path(assets_dir, allow_long_children=True)
        _direct_child(assets_dir, assets_dir.parent)
    destination.parent.mkdir(parents=True, exist_ok=True)
    _direct_child(destination, destination.parent)
    if expected_sha256 is not None:
        _validate(content, destination, expected_sha256, assets_dir)
    stage_root = Path(tempfile.mkdtemp(prefix=".md-", dir=destination.parent))
    # Staging adds a directory level. Repeating a long attachment name here
    # can exceed Windows' path limit even when the final path fits.
    staged_md = stage_root / "m"
    staged_assets = stage_root / "a"
    try:
        if os.name == "nt":
            # tempfile creates a private Windows ACL. Assets renamed out of
            # that tree otherwise retain permissions excluding the user who
            # owns the library. Inherit the destination directory's ACL before
            # creating any publication files; do not grant additional rights.
            result = subprocess.run(
                ["icacls.exe", str(stage_root), "/reset", "/Q"],
                capture_output=True, timeout=30,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if result.returncode:
                raise PublicationError("could not inherit publication directory permissions")
        staged_md.write_text(content, encoding="utf-8", newline="\n")
        # Windows requires a writable descriptor for FlushFileBuffers/fsync.
        with staged_md.open("r+b") as handle:
            os.fsync(handle.fileno())
        if assets_dir and assets_dir.exists():
            shutil.copytree(assets_dir, staged_assets, ignore=_reject_linked_assets)
        return stage_root
    except BaseException:
        shutil.rmtree(stage_root, ignore_errors=True)
        raise


def _reject_linked_assets(root: str, names: list[str]) -> set[str]:
    """Validate each directory before copytree follows any of its children."""
    parent = Path(root)
    for name in names:
        child = parent / name
        if child.is_symlink() or child.is_junction():
            raise PublicationError("linked publication asset")
    return set()


def publish_markdown(destination: Path, content: str, expected_sha256: str, assets_dir: Path | None = None) -> None:
    """Standalone publication without a database ledger."""
    stage_root = stage_markdown(destination, content, expected_sha256, assets_dir)
    destination = windows_io_path(destination, allow_long_children=True)
    staged_md = stage_root / "m"
    staged_assets = stage_root / "a"
    try:
        final_assets = destination.with_name(destination.name.removesuffix(".md") + ".assets")
        backup_assets = stage_root / "b"
        if final_assets.exists():
            _direct_child(final_assets, destination.parent)
            _direct_child(backup_assets, stage_root)
            final_assets.rename(backup_assets)
        try:
            if staged_assets.exists():
                _direct_child(staged_assets, stage_root)
                _direct_child(final_assets, destination.parent)
                staged_assets.rename(final_assets)
            os.replace(staged_md, destination)
        except Exception:
            if final_assets.exists():
                _direct_child(final_assets, destination.parent)
                shutil.rmtree(final_assets)
            if backup_assets.exists():
                _direct_child(backup_assets, stage_root)
                _direct_child(final_assets, destination.parent)
                backup_assets.rename(final_assets)
            raise
    finally:
        _direct_child(stage_root, destination.parent)
        shutil.rmtree(stage_root, ignore_errors=True)
