"""Retire generated derivatives after a verified replacement, keeping recovery ZIPs."""
import hashlib
import json
import os
import shutil
import tempfile
import zipfile
from pathlib import Path

from oa_knowledge.archive.integrity import sha256_file
from oa_knowledge.archive.naming import validate_relative_path
from oa_knowledge.archive.writer import windows_io_path


def library_path(settings, relative):
    root = settings.workspace_root.resolve()
    path = root
    for part in validate_relative_path(relative).parts:
        if ":" in part or "\x00" in part or part.rstrip(". ") != part:
            raise ValueError("invalid Markdown path component")
        path = path / part
        checked = windows_io_path(path)
        if checked.is_symlink() or checked.is_junction():
            raise ValueError("linked Markdown path")
    if path.suffix.lower() != ".md":
        raise ValueError("invalid Markdown path")
    path.resolve().relative_to(settings.markdown_root.resolve())
    return windows_io_path(path, allow_long_children=True)


def rendered_assets(root):
    """Enumerate exactly the regular files included in a digest or backup."""
    pending = [root]
    while pending:
        directory = pending.pop()
        if directory.is_symlink() or directory.is_junction():
            raise ValueError("linked asset directory")
        # iterdir propagates read failures. An incomplete archive cannot
        # serve as proof that the original directory may be removed.
        for child in sorted(directory.iterdir()):
            if child.is_symlink() or child.is_junction():
                raise ValueError("linked asset")
            if child.is_dir():
                pending.append(child)
            elif child.is_file():
                yield child
            else:
                raise ValueError("invalid asset")


def backup_rendered_output(settings, old, assets, old_relpath, old_sha256, new_relpath, new_sha256):
    """Keep previous bytes and images. A failed backup must not truncate an existing ZIP."""
    if sha256_file(old) != old_sha256:
        raise ValueError("previous Markdown changed")
    backup = windows_io_path(settings.runtime_root / "markdown-relocation-backups", allow_long_children=True)
    backup.mkdir(parents=True, exist_ok=True)
    archive = backup / (old_sha256 + ".zip")
    descriptor, name = tempfile.mkstemp(dir=backup, suffix=".tmp")
    os.close(descriptor)
    temporary = Path(name)
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as output:
            output.write(old, "document.md")
            # Stable metadata lets a retried cleanup reuse an existing backup.
            output.writestr(zipfile.ZipInfo("location.json"), json.dumps({
                "old_relpath": old_relpath, "new_relpath": new_relpath,
                "old_sha256": old_sha256, "new_sha256": new_sha256,
            }, ensure_ascii=False))
            if assets.exists() or assets.is_symlink() or assets.is_junction():
                for path in rendered_assets(assets):
                    output.write(path, "assets/" + path.relative_to(assets).as_posix())
        with zipfile.ZipFile(temporary) as saved:
            if saved.testzip() is not None or hashlib.sha256(saved.read("document.md")).hexdigest() != old_sha256:
                raise ValueError("Markdown relocation backup failed verification")
        with temporary.open("r+b") as handle:
            os.fsync(handle.fileno())
        if archive.exists():
            if sha256_file(temporary) == sha256_file(archive):
                return
            # The same Markdown bytes can refer to different asset generations.
            archive = backup / f"{old_sha256}-{sha256_file(temporary)}.zip"
        os.replace(temporary, archive)
    finally:
        temporary.unlink(missing_ok=True)


def retire_rendered_output(settings, old_relpath, old_sha256, new_relpath, new_sha256):
    if not old_relpath or old_relpath == new_relpath:
        return False
    old = library_path(settings, old_relpath)
    new = library_path(settings, new_relpath)
    if old == new or not old.is_file() or sha256_file(old) != old_sha256:
        return False  # Preserve unverified/manual changes for review.
    if not new.is_file() or sha256_file(new) != new_sha256:
        raise ValueError("replacement Markdown is not verified")
    assets = old.with_name(old.stem + ".assets")
    backup_rendered_output(settings, old, assets, old_relpath, old_sha256, new_relpath, new_sha256)
    if sha256_file(old) != old_sha256:
        return False
    old.unlink()
    if assets.is_dir():
        shutil.rmtree(assets)
    parent = old.parent
    root = windows_io_path(settings.markdown_root.resolve(), allow_long_children=True)
    while parent != root and parent.is_dir() and not any(parent.iterdir()):
        parent.relative_to(root)
        parent.rmdir()
        parent = parent.parent
    return True
