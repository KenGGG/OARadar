"""Nonblocking process locks, released when the owning file is closed."""

from __future__ import annotations

import errno
import os
import time


def lock_exclusive(descriptor: int, *, blocking: bool = False) -> None:
    if os.name == "nt":
        import msvcrt

        # Windows locks a byte range. All workers contend for the first byte.
        if os.fstat(descriptor).st_size == 0:
            os.write(descriptor, b"\0")
        os.lseek(descriptor, 0, os.SEEK_SET)
        while True:
            try:
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                if not blocking:
                    raise BlockingIOError(errno.EAGAIN, "worker lock is held") from exc
                time.sleep(0.1)
    else:
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
