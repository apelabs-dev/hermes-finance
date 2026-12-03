"""A cross-process exclusive lock on `data/.tokens.lock`, with one backend per platform.

POSIX locks with `fcntl.flock(LOCK_EX)`. Windows locks byte 0 with `msvcrt.locking(LK_LOCK)`: that call waits about
ten seconds and then gives up, so it is retried until the lock is granted, and released with `LK_UNLCK`. It is a real
interprocess lock on both, never a thread-only substitute.

Neither platform module is imported at module load: the backend is chosen on first use, and only the module that
actually runs is touched. Importing `hermes_finance` therefore never needs a module the host does not have (round-8
Major 1: the module-level `import fcntl` in link.py kept `finance serve` from starting on Windows).
"""

from __future__ import annotations

import errno
import os
import time

_BACKEND: str | None = None
_BYTE = 0               # the locked range starts at byte 0 of the lock file (msvcrt locks from the current position)
_BYTES = 1
_RETRY_SECONDS = 0.2    # LK_LOCK already waits ~10 s before it gives up; keep waiting the way flock does
_MSVCRT_CONTENDED = {errno.EACCES, errno.EDEADLK}
if hasattr(errno, "EDEADLOCK"):
    _MSVCRT_CONTENDED.add(errno.EDEADLOCK)


def _load(name: str):
    if name == "fcntl":
        import fcntl
        return fcntl
    import msvcrt
    return msvcrt


def backend() -> str:
    """`'fcntl'` or `'msvcrt'`, chosen once on first use. A missing platform module is only ever touched by a backend
    that is not selected (the other is tried first)."""
    global _BACKEND
    if _BACKEND is None:
        order = ("msvcrt", "fcntl") if os.name == "nt" else ("fcntl", "msvcrt")
        for name in order:
            try:
                _load(name)
            except ImportError:
                continue
            _BACKEND = name
            break
        else:
            raise ImportError("no cross-process file-lock backend (fcntl or msvcrt) is available")
    return _BACKEND


def acquire(fd: int) -> None:
    """Block until this process holds the exclusive lock on byte 0 of the file open as `fd`."""
    if backend() == "msvcrt":
        msvcrt = _load("msvcrt")
        while True:
            os.lseek(fd, _BYTE, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_LOCK, _BYTES)
                return
            except OSError as e:
                if e.errno not in _MSVCRT_CONTENDED:
                    raise
                time.sleep(_RETRY_SECONDS)
    fcntl = _load("fcntl")
    fcntl.flock(fd, fcntl.LOCK_EX)


def release(fd: int) -> None:
    """Release the lock `acquire` took on `fd`."""
    if backend() == "msvcrt":
        msvcrt = _load("msvcrt")
        os.lseek(fd, _BYTE, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, _BYTES)
        return
    fcntl = _load("fcntl")
    fcntl.flock(fd, fcntl.LOCK_UN)
