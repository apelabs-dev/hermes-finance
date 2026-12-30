"""v32 (issue #61): ais_sessions, one row per Enable Banking consent with the session id that closes it.

The v31 fixture has two connections made before the id was stored. The upgrade keeps every old row as it was and gives
each connection one row with no id, so Disconnect knows there is a consent it can't close.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from hermes_finance import backup, db, report

FIXTURE = Path(__file__).with_name("fixtures") / "schema_v31.sql"


def dump(conn):
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    return {t: [tuple(r) for r in conn.execute(f'SELECT * FROM "{t}" ORDER BY rowid')] for t in tables}


@pytest.fixture
def v31(tmp_path):
    path = tmp_path / "v31.db"
    with closing(sqlite3.connect(path)) as raw:
        raw.executescript(FIXTURE.read_text())
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 31
        return path, dump(raw)


def test_every_old_row_is_kept_and_each_connection_gets_one_row(v31):
    path, before = v31
    assert len(before["items"]) >= 2 and len(before["ais_accounts"]) == 3 and before["transactions"]
    with closing(db.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 33
        after = dump(conn)
        sessions = [tuple(r) for r in conn.execute(
            """SELECT i.institution_name, s.session_id, s.country, s.valid_until, s.closed_at
               FROM ais_sessions s JOIN items i USING(item_id) ORDER BY 1""")]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert len(after.pop("ais_sessions")) == 2 and after.pop("ais_connections") == []
    assert {r[-1] for r in after["items"]} == {None}             # v33 adds items.label, NULL on every old row
    after["items"] = [r[:-1] for r in after["items"]]
    assert after == before
    assert sessions == [("Example Bank", None, None, "2099-06-14T00:00:00Z", None),
                        ("Second Bank", None, None, "2099-03-01T00:00:00Z", None)]
    with closing(db.connect(path)) as conn:
        again = dump(conn)
    assert len(again.pop("ais_sessions")) == 2 and again.pop("ais_connections") == []
    assert {r[-1] for r in again["items"]} == {None}
    again["items"] = [r[:-1] for r in again["items"]]
    assert again == before


def test_an_interrupted_upgrade_finishes_on_the_next_start(v31, monkeypatch):
    path, before = v31
    real = db._v32_ais_sessions

    def stops(conn):
        real(conn)
        raise RuntimeError("stopped")

    monkeypatch.setattr(db, "_v32_ais_sessions", stops)
    with pytest.raises(RuntimeError):
        db.connect(path)
    monkeypatch.setattr(db, "_v32_ais_sessions", real)
    with closing(db.connect(path)) as conn:
        after = dump(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 33
    assert len(after.pop("ais_sessions")) == 2 and after.pop("ais_connections") == []
    assert {r[-1] for r in after["items"]} == {None}             # v33 adds items.label, NULL on every old row
    after["items"] = [r[:-1] for r in after["items"]]
    assert after == before


def test_a_new_database_has_the_same_tables(v31, tmp_path):
    sql = "SELECT name, sql FROM sqlite_master WHERE name IN ('ais_sessions','ais_connections') ORDER BY name"
    with closing(db.connect(v31[0])) as old, closing(db.connect(tmp_path / "new.db")) as new:
        tables = [tuple(r) for r in old.execute(sql)]
        assert len(tables) == 2 and tables == [tuple(r) for r in new.execute(sql)]


def test_the_session_id_stays_out_of_reads_and_backups(v31, tmp_path):
    path, _ = v31
    secret = "5e551010-0000-4000-8000-000000000001"
    with closing(db.connect(path)) as conn, conn:
        conn.execute("UPDATE ais_sessions SET session_id=?", (secret,))
    with closing(db.connect_readonly(path)) as ro:
        assert {r[0] for r in ro.execute("SELECT session_id FROM ais_sessions")} == {None}
    with closing(db.connect(path)) as conn:
        saved = backup.make_backup(conn, tmp_path / "copy.db")
    with closing(sqlite3.connect(saved)) as raw:
        assert {r[0] for r in raw.execute("SELECT session_id FROM ais_sessions")} == {None}
    assert secret.encode() not in saved.read_bytes()
