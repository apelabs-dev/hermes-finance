"""Round 8 Major 1: the journal lock must not make the app unimportable on Windows.

`link.py` used to `import fcntl` at module load, and `finance serve` (cli -> web -> link) and `Sync now`
(syncnow -> link) imported it, so the dashboard could not even start on Windows. The lock now picks its backend on
first use from `hermes_finance.filelock`: `fcntl.flock` on POSIX, `msvcrt.locking` on Windows. The Windows path is
exercised here with `fcntl` unavailable and a fake `msvcrt` that records the lock/unlock calls (no native Windows
host is used); the POSIX path stays covered by the journal serialization tests in test_link_r7_recovery.py.
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from hermes_finance import link


def test_the_app_imports_and_locks_through_msvcrt_without_fcntl(data_dir, tmp_path):
    """Simulate Windows in a fresh process: `import fcntl` raises, a fake `msvcrt` stands in. `hermes_finance.web`
    (and its App) must import, and a journal write must take and release a real msvcrt byte-0 lock (retrying once
    because LK_LOCK gives up before the lock is granted)."""
    src = str(Path(link.__file__).resolve().parents[1])
    child = textwrap.dedent(f"""
        import errno, json, os, subprocess, sys, types
        # Import subprocess before the fake msvcrt exists: CPython's subprocess detects Windows by msvcrt's presence
        # (subprocess.py), and would then want the real _winapi that this simulated host does not have.
        sys.path.insert(0, {src!r})
        os.environ["FINANCE_DATA_DIR"] = {str(data_dir)!r}
        sys.modules["fcntl"] = None                 # as on Windows: importing it raises ImportError

        attempts = []
        class FakeMsvcrt(types.ModuleType):
            LK_UNLCK, LK_LOCK, LK_NBLCK, LK_RLCK = 0, 1, 2, 3
            def __init__(self):
                super().__init__("msvcrt")
                self.fail_once = True
            def locking(self, fd, mode, nbytes):
                at = os.lseek(fd, 0, os.SEEK_CUR)
                attempts.append({{"mode": mode, "nbytes": nbytes, "at": at, "failed": False}})
                if mode == self.LK_LOCK and self.fail_once:   # one contended attempt, then granted
                    self.fail_once = False
                    attempts[-1]["failed"] = True
                    raise OSError(errno.EACCES, "another process holds the lock")

        sys.modules["msvcrt"] = FakeMsvcrt()
        from hermes_finance import config, filelock, link
        from hermes_finance.web import App
        record = {{"item_id": "item_r8", "access_token": "access-test", "institution_name": "Nova"}}
        link.backup_token(record)          # lock, append, unlock
        link.clear_backup_token("item_r8")  # lock, rewrite, unlock
        print(json.dumps({{"backend": filelock.backend(), "attempts": attempts,
                          "app": App.__name__,
                          "line": link._has_line(config.token_backup_path(), "item_r8")}}))
    """)
    out = subprocess.run([sys.executable, "-c", child], capture_output=True, text=True, timeout=120,
                         env={**os.environ}, cwd=str(tmp_path))
    assert out.returncode == 0, f"the fake-Windows process failed:\n{out.stderr}"
    data = json.loads(out.stdout.strip().splitlines()[-1])

    assert data["backend"] == "msvcrt"
    assert data["app"] == "App"
    assert data["line"] is False
    # one contended attempt, a granted lock, its unlock, then the clear's lock/unlock pair
    assert [(a["mode"], a["failed"]) for a in data["attempts"]] == [
        (1, True), (1, False), (0, False), (1, False), (0, False)]
    assert all(a["nbytes"] == 1 and a["at"] == 0 for a in data["attempts"])   # byte 0 of data/.tokens.lock


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="this platform cannot refuse to follow a symlink")
def test_the_lock_file_is_not_followed_through_a_symlink(data_dir):
    """Security's informational note: O_NOFOLLOW where the OS has it. A symlink planted at data/.tokens.lock must not
    redirect the lock to another file."""
    data_dir.mkdir(parents=True, exist_ok=True)
    outside = data_dir.parent / "outside.lock"
    outside.write_text("")
    os.symlink(outside, data_dir / ".tokens.lock")

    with pytest.raises(OSError) as caught:
        with link._journal_file_lock():
            pass
    assert caught.value.errno == errno.ELOOP
    assert outside.read_text() == ""
