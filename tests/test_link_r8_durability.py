"""Round 8 Major 2: a readable journal line is not a durable line.

`_append_jsonl` writes before it fsyncs, so an fsync error leaves the line readable while the caller was told the
write failed. The old code treated a readable line as success (`_has_line`), so a retry returned OK without an fsync,
and the sweep dropped a pending copy without checking that the active destination was durable.

`_ensure_journal_line` now fsyncs the existing line (and the directory entry, where the OS supports it) on every idempotent
ensure, and the sweep fsyncs an already-present active record before it drops the pending copy. Each test below that
targets the new behaviour fails on c823c4a; the recovery test is the deliberate control.
"""

from __future__ import annotations

import os

import pytest

from conftest import TOKEN_NEW, add_item
from hermes_finance import config, db, link


def record(item_id: str = "item_r8") -> dict:
    return {"item_id": item_id, "access_token": TOKEN_NEW, "institution_name": "Nova", "created_at": db.now()}


def boom(fd) -> None:
    raise OSError(5, "input/output error")


# --- (a) the append lands, the fsync raises, and the call fails ------------------------------------------------------

def test_the_append_lands_but_a_failed_fsync_fails_the_call(data_dir, monkeypatch):
    real = os.fsync
    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(OSError):
        link.backup_token(record())
    monkeypatch.setattr(os, "fsync", real)

    # the write reached the file even though the call failed: that is precisely why presence is not enough
    assert link._has_line(config.token_backup_path(), "item_r8")


# --- (b) a retry while fsync still fails must fail again -------------------------------------------------------------

def test_a_retry_still_fails_while_the_fsync_does(data_dir, monkeypatch):
    rec = record()
    real = os.fsync
    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(OSError):
        link.backup_token(rec)
    with pytest.raises(OSError):        # on c823c4a this returns OK: the readable line was mistaken for a durable one
        link.backup_token(rec)
    monkeypatch.setattr(os, "fsync", real)


# --- (c) once fsync works, the retry succeeds ------------------------------------------------------------------------

def test_a_retry_succeeds_once_the_fsync_does(data_dir, monkeypatch):
    rec = record()
    real = os.fsync
    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(OSError):
        link.backup_token(rec)
    monkeypatch.setattr(os, "fsync", real)

    link.backup_token(rec)              # the same Item: the line is re-fsynced, then the call succeeds
    assert link._has_line(config.token_backup_path(), "item_r8")


# --- the other ensure path: the pre-activation pending copy ----------------------------------------------------------

def test_the_activation_copy_is_not_ok_while_its_fsync_fails(data_dir, monkeypatch):
    rec = record()
    real = os.fsync
    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(OSError):
        link._ensure_pending_token(rec)
    with pytest.raises(OSError):        # on c823c4a this returns OK without re-fsyncing
        link._ensure_pending_token(rec)
    monkeypatch.setattr(os, "fsync", real)

    link._ensure_pending_token(rec)
    assert link._has_line(config.pending_token_path(), "item_r8")


# --- (d) the sweep may drop the pending copy only after the active line is durable in that sweep ----------------------

def test_the_sweep_keeps_a_pending_copy_until_the_active_line_is_durable(conn, data_dir, monkeypatch):
    rec = record()
    link.backup_pending_token(rec)                          # Check again's pre-activation copy
    add_item(conn, "item_r8", "ins_1", name="Nova", token=TOKEN_NEW)   # committed active; its promotion then failed

    real = os.fsync
    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(OSError):
        link.backup_token(rec)                              # the active line lands, its fsync raises (the warning case)
    active = config.token_backup_path().stat()              # the readable, not-yet-durable active record

    def active_fsync_fails(fd):
        """Only the active journal's own fsync fails: the pending journal can still be rewritten."""
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) == (active.st_dev, active.st_ino):
            raise OSError(5, "input/output error")
        return real(fd)

    monkeypatch.setattr(os, "fsync", active_fsync_fails)
    assert link._has_line(config.token_backup_path(), "item_r8")
    assert link._has_line(config.pending_token_path(), "item_r8")

    link.sweep_pending_journal(conn)                        # fsync still failing: the pending copy must stay
    assert link._has_line(config.pending_token_path(), "item_r8"), "the sweep dropped a copy it had not made durable"

    monkeypatch.setattr(os, "fsync", real)                  # storage recovers: confirm active, then drop pending
    link.sweep_pending_journal(conn)
    assert link._has_line(config.token_backup_path(), "item_r8")
    assert not link._has_line(config.pending_token_path(), "item_r8")
