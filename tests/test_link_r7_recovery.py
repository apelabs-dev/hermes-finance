"""Issue #41, round 7: the journal ordering, the cross-process lock, Cancel's cleanup and the last Lows.

Sol's round-6 review (Major) found that Check again published an "active" recovery record before the verification
committed; the Opus security delta added four Lows (N1 cross-process journal race, N2 Cancel's checkpoint stalling
writers, R1 crash-left temps surviving Cancel, R2 a round-3-era declined Item keeping a raw token). Each test below
fails on 8d2eeae, where those behaviours do not exist; the control marks behaviour that must keep working.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from conftest import TOKEN_A, TOKEN_NEW, account, add_item, item_row, page
from hermes_finance import config, db, link
from hermes_finance.sync import upsert_accounts
from hermes_finance.web import App

EXCHANGE = "/item/public_token/exchange"
HOST = {"Host": "127.0.0.1:8765", "Content-Type": "application/json"}


def make_app(client):
    return App(config.db_path(), lambda: client, "127.0.0.1", 8765)


def post(app, path, body):
    status, _ctype, out = app.handle("POST", path, HOST, json.dumps(body).encode())
    return status, json.loads(out)


def journal(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def ids(path):
    return [r.get("item_id") for r in journal(path)]


def restore_view():
    """What journal-only recovery (docs/guide.md) can rebuild: an active line restores an Item as active, a pending
    line restores it as `pending_verification` and never as active."""
    return {"active": ids(config.token_backup_path()), "pending": ids(config.pending_token_path())}


def seed_pending(conn, item_id="item_b", token=TOKEN_NEW, attempt=True):
    """A pending Item as an interrupted exchange leaves it: the row, and (optionally) its attempt row."""
    add_item(conn, item_id, "ins_1", name="Nova", token=token, status="pending_verification")
    if attempt:
        with conn:
            conn.execute(
                """INSERT INTO link_attempts (created_at, institution_id, institution_name, outcome, item_id)
                   VALUES (?, 'ins_1', 'Nova', 'exchanged_pending', ?)""", (db.now(), item_id))


def no_overlap_evidence(fake, account_id="acc_b", mask="9999", subtype="savings"):
    fake.on("/item/get", {"item": {"item_id": "item_b", "institution_id": "ins_1"}})
    fake.on("/accounts/get", {"accounts": [account(account_id=account_id, name="Savings", mask=mask,
                                                  subtype=subtype)]})
    acct = account(account_id=account_id, name="Savings", mask=mask, subtype=subtype)
    fake.on("/transactions/sync", page(accounts=[acct]))


# --- round 7 Major: an activation is published only after it commits -------------------------------------------------

def test_an_interrupted_check_again_is_only_restorable_as_pending(conn, client, fake, monkeypatch):
    """Plaid's evidence arrived, the pending copy was written, and the process stopped before the SQL commit. Journal-
    only recovery must not restore the Item as active: the only durable copy is the pending line."""
    seed_pending(conn)                                   # a DB-only Item: no journal line yet
    no_overlap_evidence(fake)

    class Crash(BaseException):
        pass

    real_now = link.now
    calls = {"n": 0}

    def now_then_crash():
        calls["n"] += 1
        if calls["n"] == 1:                              # _expire_comparison, before any journal write
            return real_now()
        raise Crash()                                    # inside the activation transaction
    monkeypatch.setattr(link, "now", now_then_crash)
    with pytest.raises(Crash):
        link.verify(conn, client, "item_b")
    monkeypatch.setattr(link, "now", real_now)

    assert item_row(conn, "item_b")["status"] == "pending_verification"
    view = restore_view()
    print("after the interruption, journal-only recovery sees:", view)
    assert view["active"] == []                          # an active line here would restore a pending Item as active
    assert view["pending"] == ["item_b"]                 # ... so the durable copy is the pending line
    assert item_row(conn, "item_b")["access_token"] == TOKEN_NEW


def test_a_retry_after_the_interruption_promotes_only_after_the_commit(conn, client, fake, monkeypatch):
    """The successful retry: the pending copy stays through the commit, then the active record is written and the
    pending line cleared. The final state is the one an ordinary restore may rebuild as active."""
    seed_pending(conn)
    no_overlap_evidence(fake)

    class Crash(BaseException):
        pass
    real_now = link.now
    calls = {"n": 0}

    def now_then_crash():
        calls["n"] += 1
        if calls["n"] == 1:
            return real_now()
        raise Crash()
    monkeypatch.setattr(link, "now", now_then_crash)
    with pytest.raises(Crash):
        link.verify(conn, client, "item_b")
    monkeypatch.setattr(link, "now", real_now)
    assert restore_view()["pending"] == ["item_b"] and restore_view()["active"] == []

    status, out = post(make_app(client), "/api/exchange/verify", {"item_id": "item_b"})
    assert status == 200 and out["sync_ok"], out
    assert item_row(conn, "item_b")["status"] == "active"
    assert restore_view() == {"active": ["item_b"], "pending": []}


def test_a_failed_promotion_keeps_the_pending_copy_and_the_sweep_heals(conn, client, fake, monkeypatch):
    """If the active-journal write fails after the commit, the Item is active but its recovery copy is the pending
    line; the sweep promotes it from the database once storage works. Nothing was ever published as active early."""
    seed_pending(conn)
    link.backup_pending_token({"item_id": "item_b", "access_token": TOKEN_NEW, "institution_name": "Nova",
                               "created_at": db.now()})
    no_overlap_evidence(fake)
    real_backup = link.backup_token

    def boom(record):
        raise OSError("disk full")
    monkeypatch.setattr(link, "backup_token", boom)
    status, out = post(make_app(client), "/api/exchange/verify", {"item_id": "item_b"})
    assert status == 200 and out["sync_ok"] and out.get("warning"), out
    assert item_row(conn, "item_b")["status"] == "active"
    assert restore_view() == {"active": [], "pending": ["item_b"]}   # durable copy stays until promoted

    monkeypatch.setattr(link, "backup_token", real_backup)
    link.sweep_journals(conn)
    assert restore_view() == {"active": ["item_b"], "pending": []}


def test_an_ordinary_active_record_still_restores_as_active(conn):
    """The control: a normally connected Item's active line is still what recovery restores as active."""
    add_item(conn, "item_a", "ins_1", name="Nova", token=TOKEN_A)
    link.backup_token({"item_id": "item_a", "access_token": TOKEN_A, "institution_id": "ins_1"})
    assert restore_view() == {"active": ["item_a"], "pending": []}


# --- N1: the plugin's sweep runs in another process ----------------------------------------------------------------

def test_a_second_process_append_is_not_lost_by_the_sweep(conn, data_dir, tmp_path, monkeypatch):
    """The Hermes plugin's `finance_sync` sweeps the same data/ from the gateway process. While the sweep rewrites the
    active journal, the server activates another Item and appends its record. The append must wait on
    data/.tokens.lock and land after the sweep's rewrite, not be silently dropped by it."""
    add_item(conn, "item_z", "ins_1", name="Nova", token=TOKEN_A)          # only a pending line: the sweep promotes it
    link.backup_pending_token({"item_id": "item_z", "access_token": TOKEN_A, "institution_name": "Nova",
                               "created_at": db.now()})
    add_item(conn, "item_y", "ins_2", name="Other", token=TOKEN_NEW)       # the other process is activating this one
    ready, go, done = tmp_path / "ready", tmp_path / "go", tmp_path / "done"
    src = str(link.__file__.rsplit("/hermes_finance/", 1)[0])
    child = textwrap.dedent(f"""
        import os, sys, time
        sys.path.insert(0, {src!r})
        os.environ['FINANCE_DATA_DIR'] = {str(data_dir)!r}
        from hermes_finance import link
        open({str(ready)!r}, 'w').close()
        while not os.path.exists({str(go)!r}):
            time.sleep(0.01)
        t0 = time.monotonic()
        link.backup_token({{"item_id": "item_y", "access_token": {TOKEN_NEW!r}, "institution_id": "ins_2"}})
        open({str(done)!r}, 'w').write(str(time.monotonic() - t0))
    """)
    proc = subprocess.Popen([sys.executable, "-c", child], env={**os.environ})
    try:
        deadline = time.monotonic() + 15
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists(), "the second process did not start"
        real_lines = link._journal_lines
        fired = {"done": False}

        def interleave(path):
            lines = real_lines(path)
            if Path(path) == config.token_backup_path() and not fired["done"]:
                fired["done"] = True
                go.touch()
                time.sleep(0.5)     # uncoupled code appends now; locked code blocks until the sweep is done
            return lines
        monkeypatch.setattr(link, "_journal_lines", interleave)
        link.sweep_pending_journal(conn)
        monkeypatch.setattr(link, "_journal_lines", real_lines)
    finally:
        proc.wait(timeout=20)
    assert done.exists(), "the second process never appended"
    active = ids(config.token_backup_path())
    print("active journal after the interleaved append:", active)
    assert "item_z" in active                            # the sweep's promotion
    assert "item_y" in active                            # the other process's record survived
    assert ids(config.pending_token_path()) == []


# --- N2: Cancel's checkpoint must not hold the lock or the writer slot ----------------------------------------------

def _lock_free() -> bool:
    got = link._exchange_lock.acquire(blocking=False)
    if got:
        link._exchange_lock.release()
    return got


def test_cancel_does_not_wait_for_a_reader_or_block_a_writer(conn, data_dir):
    """An outside reader holds a snapshot. Cancel commits, releases `_exchange_lock`, tries one no-wait checkpoint and
    returns: the lock is free promptly and another connection's write lands."""
    add_item(conn, "item_b", "ins_1", name="Nova", token=TOKEN_NEW, status="pending_verification")
    reader = sqlite3.connect(config.db_path(), timeout=0.1)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM items").fetchone()          # a read mark on the current WAL
    out, start = {}, time.monotonic()

    def cancel():
        w = db.connect(timeout=1)                                    # a short busy timeout: the old loop would take ~3 s
        try:
            out["r"] = link.decline(w, item_id="item_b")
        finally:
            w.close()
        out["t"] = time.monotonic() - start
    thread = threading.Thread(target=cancel)
    thread.start()
    try:
        deadline = start + 10
        while time.monotonic() < deadline and item_row(conn, "item_b")["removed_at"] is None:
            time.sleep(0.005)
        assert item_row(conn, "item_b")["removed_at"] is not None, "Cancel never committed"
        committed = time.monotonic()
        # The commit is visible now. On the old code the TRUNCATE checkpoint is holding SQLite's writer slot, so this
        # insert times out; on the fixed code it lands while Cancel is finishing.
        other = sqlite3.connect(config.db_path(), timeout=0.5)
        try:
            with other:
                other.execute("INSERT INTO settings (key, value, updated_at) VALUES ('probe', '1', 'x')")
            write = "ok"
        except sqlite3.OperationalError as e:
            write = str(e)
        other.close()
        while time.monotonic() - committed < 2 and not _lock_free():
            time.sleep(0.005)
        freed_after = time.monotonic() - committed
    finally:
        thread.join(30)
        reader.rollback()
        reader.close()
    print("cancel took %.2fs, lock free after commit: %.2fs, concurrent write: %s" %
          (out["t"], freed_after, write))
    assert out["r"] == {"ok": True}
    assert freed_after < 1.5                                     # released before the checkpoint's busy wait
    assert write == "ok"                                         # a concurrent writer was never blocked
    assert out["t"] < 3                                          # one no-wait try, not three 1 s waits


# --- R1: Cancel removes a crash-left rewrite temp itself -----------------------------------------------------------

def _crash_mid_rewrite(data_dir) -> int:
    """Kill a child between the temp file's fsync and os.replace: a full journal copy stays on disk."""
    child = textwrap.dedent(f"""
        import os, sys
        sys.path.insert(0, {str(link.__file__.rsplit('/hermes_finance/', 1)[0])!r})
        os.environ['FINANCE_DATA_DIR'] = {str(data_dir)!r}
        from hermes_finance import link
        os.replace = lambda *a, **k: os._exit(9)
        link.clear_pending_token('item_x')
    """)
    return subprocess.run([sys.executable, "-c", child], env={**os.environ}).returncode


def test_cancel_removes_a_crash_left_journal_temp(conn, client, fake, data_dir):
    """security R1: a crash-left rewrite temp holds a full copy of the pending journal, this Item's token included.
    Cancel is a local owner decision, so it removes the temp itself instead of waiting for the next sweep."""
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/accounts/get", {"accounts": [account(account_id="acc_b", name="Everyday Checking", mask="1234")]})
    add_item(conn, "item_a", "ins_1", name="Nova", token=TOKEN_A)
    with conn:   # the existing login's account: Plaid's evidence for the new Item overlaps it -> pending + question
        upsert_accounts(conn, "item_a", [account(account_id="acc_chk", name="Everyday Checking", mask="1234")])
    status, asked = post(make_app(client), "/api/exchange",
                         {"public_token": "public-production-11111111-2222-3333-4444-555555555555",
                          "metadata": {"institution": {"institution_id": "ins_1", "name": "Nova"},
                                       "accounts": [{"id": "l0", "mask": "2222", "name": "Second Login",
                                                     "subtype": "checking"}]}})
    assert status == 409 and asked["pending_item_id"] == "item_b"
    link.backup_pending_token({"item_id": "item_x", "access_token": "access-production-xxxx", "created_at": db.now()})
    assert _crash_mid_rewrite(data_dir) == 9
    leftovers = list(data_dir.glob(".tokens.*.jsonl.*.tmp"))
    assert leftovers and TOKEN_NEW.encode() in leftovers[0].read_bytes()
    status, body = post(make_app(client), "/api/exchange/decline", {"item_id": "item_b"})
    assert status == 200, body
    assert list(data_dir.glob(".tokens.*.jsonl.*.tmp")) == []


# --- R2: a round-3-era declined pending Item keeps no raw token ------------------------------------------------------

def test_a_removed_pending_item_from_an_old_build_is_scrubbed(conn, client, fake, data_dir):
    """security R2: a288eab's decline only set removed_at. The sweep drops its active line and scrubs the column; a
    Cancel that answers already_removed scrubs too, and its checkpoint takes the token out of the -wal. No file in
    data/ and not the row may keep it."""
    add_item(conn, "item_b", "ins_1", name="Nova", token=TOKEN_NEW, status="pending_verification")
    with conn:
        conn.execute("UPDATE items SET removed_at=? WHERE item_id='item_b'", (db.now(),))
    link.backup_token({"item_id": "item_b", "access_token": TOKEN_NEW, "institution_id": "ins_1"})  # round-3 line
    link.sweep_journals(conn)
    assert ids(config.token_backup_path()) == []                 # the sweep dropped the active line
    assert item_row(conn, "item_b")["access_token"] == link.DECLINED_TOKEN

    status, body = post(make_app(client), "/api/exchange/decline", {"item_id": "item_b"})
    assert status == 200 and body.get("already_removed") is True, body
    assert ids(config.token_backup_path()) == [] and ids(config.pending_token_path()) == []
    assert item_row(conn, "item_b")["access_token"] == link.DECLINED_TOKEN
    holders = sorted(path.name for path in data_dir.iterdir()
                     if path.is_file() and path.name != ".tokens.lock" and TOKEN_NEW.encode() in path.read_bytes())
    assert holders == []
