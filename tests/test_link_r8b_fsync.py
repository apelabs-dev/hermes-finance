"""Round 8b: the journal re-fsync must hold a writable descriptor (security Low F1 on b5bc79d).

On Windows `os.fsync` is `_commit`, i.e. `FlushFileBuffers`, and that call needs a handle opened with
`GENERIC_WRITE`. The round-8 re-fsync of an already-readable journal line (`_fsync_path`) opened the journal
`O_RDONLY`, so on Windows every Check again and Connect anyway raised `EBADF` and answered 500
`token_journal_failed`: the Item stayed pending and the owner's only way out was Cancel.

The test below emulates the Windows rule — `os.fsync` refuses a descriptor that is not open for writing — and drives
a real Check again through the app. On b5bc79d it fails with the 500; with `_fsync_path` opening the journal for
writing it passes. The descriptor's access mode is read from the flags `os.open` was called with, not from `fcntl`:
round-9 Minor, this file must collect on a host without `fcntl` (Windows), where a module-level import aborted
collection before any test could skip. The directory fsync is stubbed out: Windows returns before opening a
directory, so the emulation models exactly the file-level rule.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

from conftest import TOKEN_NEW, account, add_item, page
from hermes_finance import config, db, link
from hermes_finance.web import App

HOST = {"Host": "127.0.0.1:8765", "Content-Type": "application/json"}


def post(app, path, body):
    status, _ctype, out = app.handle("POST", path, HOST, json.dumps(body).encode())
    return status, json.loads(out)


def journal_ids(path) -> list:
    if not path.exists():
        return []
    return [json.loads(line).get("item_id") for line in path.read_text().splitlines()]


def seed_pending(conn, item_id="item_b", token=TOKEN_NEW) -> None:
    """A pending Item as an interrupted exchange leaves it: the row, its attempt row, and its pending journal line."""
    add_item(conn, item_id, "ins_1", name="Nova", token=token, status="pending_verification")
    with conn:
        conn.execute(
            """INSERT INTO link_attempts (created_at, institution_id, institution_name, outcome, item_id)
               VALUES (?, 'ins_1', 'Nova', 'exchanged_pending', ?)""", (db.now(), item_id))
    link.backup_pending_token({"item_id": item_id, "access_token": token, "institution_id": "ins_1",
                               "institution_name": "Nova", "created_at": db.now()})


def test_check_again_succeeds_when_fsync_needs_a_writable_descriptor(conn, client, fake, data_dir, monkeypatch):
    seed_pending(conn)
    fake.on("/item/get", {"item": {"item_id": "item_b", "institution_id": "ins_1"}})
    acct = account(account_id="acc_b", name="Savings", mask="9999", subtype="savings")
    fake.on("/accounts/get", {"accounts": [acct]})
    fake.on("/transactions/sync", page(accounts=[acct]))
    pending_file = config.pending_token_path().stat()      # the line verify must re-fsync before it commits

    real_open = os.open
    real_fsync = os.fsync
    opened: dict[int, int] = {}      # fd -> the flags os.open got (no fcntl: this file must collect on Windows)
    fsynced = []

    def recording_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        opened[fd] = flags
        return fd

    def windows_fsync(fd):
        """Windows' rule: `_commit`/`FlushFileBuffers` needs GENERIC_WRITE, so a read-only descriptor is EBADF."""
        st = os.fstat(fd)
        read_only = opened.get(fd, os.O_RDWR) & getattr(os, "O_ACCMODE", 3) == os.O_RDONLY
        if stat.S_ISREG(st.st_mode) and read_only:
            raise OSError(errno.EBADF, "Bad file descriptor")
        fsynced.append((st.st_dev, st.st_ino))
        return real_fsync(fd)

    monkeypatch.setattr(os, "open", recording_open)
    monkeypatch.setattr(os, "fsync", windows_fsync)
    monkeypatch.setattr(link, "_fsync_dir", lambda path: None)   # Windows can't open a directory; no directory fsync

    status, out = post(App(config.db_path(), lambda: client, "127.0.0.1", 8765), "/api/exchange/verify",
                       {"item_id": "item_b"})
    assert status == 200, f"Check again failed under the Windows fsync rule: {status} {out}"
    assert out["sync_ok"], out
    assert conn.execute("SELECT status FROM items WHERE item_id='item_b'").fetchone()["status"] == "active"
    assert (pending_file.st_dev, pending_file.st_ino) in fsynced, "the pending journal line was never fsynced"
    assert journal_ids(config.token_backup_path()) == ["item_b"]
    assert journal_ids(config.pending_token_path()) == []


def test_the_file_collects_without_fcntl():
    """Round-9 Minor: `import fcntl` at module load aborted pytest collection on Windows (ModuleNotFoundError). With
    fcntl unavailable the file must still collect — and the emulation above still tells a read-only handle apart,
    from the flags os.open was called with."""
    test_file = str(Path(__file__).resolve())
    code = (
        "import sys, pytest\n"
        "sys.modules['fcntl'] = None\n"
        f"raise SystemExit(pytest.main(['--collect-only', '-q', {test_file!r}]))\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(Path(__file__).resolve().parents[1]),
                          capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "test_check_again_succeeds_when_fsync_needs_a_writable_descriptor" in proc.stdout
