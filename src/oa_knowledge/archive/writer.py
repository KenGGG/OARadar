from __future__ import annotations

import os
import shutil
import tempfile
import time
from pathlib import Path

from .naming import validate_relative_path


def windows_io_path(path: Path, *, allow_long_children: bool = False) -> Path:
    if os.name != "nt":
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith(("\\\\?\\", "\\\\.\\")) or (
        not allow_long_children and len(absolute.encode("utf-16-le", "surrogatepass")) < 248 * 2
    ):
        return path
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def _replace(source: Path, destination: Path) -> None:
    for attempt in range(10):
        try:
            os.replace(windows_io_path(source), windows_io_path(destination))
            return
        except PermissionError:
            if os.name != "nt" or attempt == 9:
                raise
            time.sleep(0.05)


def atomic_commit(source: Path, root: Path, relative_target: str | Path) -> Path:
    relative = validate_relative_path(relative_target)
    destination = root.joinpath(*relative.parts)
    windows_io_path(destination.parent).mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".oa-", dir=windows_io_path(destination).parent)
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        shutil.copyfile(windows_io_path(source), temp_path)
        _replace(temp_path, destination)
    finally:
        temp_path.unlink(missing_ok=True)
    return destination


def atomic_write_bytes(content: bytes, root: Path, relative_target: str | Path) -> Path:
    relative = validate_relative_path(relative_target)
    destination = root.joinpath(*relative.parts)
    windows_io_path(destination.parent).mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".oa-", dir=windows_io_path(destination).parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        _replace(temp_path, destination)
    finally:
        temp_path.unlink(missing_ok=True)
    return destination
