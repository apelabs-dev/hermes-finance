"""Round 9 Major 1: a directory I/O error must fail the journal fsync, not be swallowed.

`_fsync_dir` used to return on any `OSError` from the directory `os.open`. An `EIO` (or any real error) therefore
made a failed directory fsync look like a successful one: the sweep counted the active journal's rename as durable
and trimmed the pending recovery copy — the token's only copy at that point.

The open now tolerates only the errnos that mean "this host cannot fsync a directory" (EINVAL / ENOTSUP); every real
error propagates. The two tests below fail on 85af6e0: the ensure reports success after a directory EIO, and the
sweep drops the pending copy.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from conftest import TOKEN_NEW, add_item
from hermes_finance import config, db, link

pytestmark = pytest.mark.skipif(not hasattr(os, "O_DIRECTORY"), reason="the directory fsync needs O_DIRECTORY")


def record(item_id: str = "item_r9") -> dict:
    return {"item_id": item_id, "access_token": TOKEN_NEW, "institution_name": "Nova", "created_at": db.now()}


def fail_journal_dir_open(monkeypatch):
    """`os.open` raises EIO for the journal directory only; opening the journal files themselves still works."""
    real_open = os.open
    data_dir = config.pending_token_path().parent

    def faulty_open(path, flags, *args, **kwargs):
        if flags & os.O_DIRECTORY and Path(path) == data_dir:
            raise OSError(errno.EIO, os.strerror(errno.EIO), os.fspath(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", faulty_open)
    return real_open


def test_a_directory_io_error_fails_the_ensure(data_dir, monkeypatch):
    fail_journal_dir_open(monkeypatch)
    with pytest.raises(OSError):
        link.backup_pending_token(record())


def test_a_directory_io_error_keeps_the_pending_copy_until_a_sweep_can_fsync_it(conn, data_dir, monkeypatch):
    rec = record()
    link.backup_pending_token(rec)                    # Check again's pre-activation copy
    add_item(conn, "item_r9", "ins_1", name="Nova", token=TOKEN_NEW)   # committed active; the promotion is the sweep's

    real_open = fail_journal_dir_open(monkeypatch)
    link.sweep_pending_journal(conn)                  # the active rewrite's directory fsync fails with EIO
    assert link._has_line(config.token_backup_path(), "item_r9")   # the bytes landed …
    assert link._has_line(config.pending_token_path(), "item_r9"), \
        "the sweep dropped the recovery copy after a directory I/O error"

    link.sweep_pending_journal(conn)                  # still failing: the readable active line is not durable
    assert link._has_line(config.pending_token_path(), "item_r9"), \
        "the second sweep counted a rename it could not fsync as durable"

    monkeypatch.setattr(os, "open", real_open)        # storage recovers
    link.sweep_pending_journal(conn)
    assert link._has_line(config.token_backup_path(), "item_r9")
    assert not link._has_line(config.pending_token_path(), "item_r9")
