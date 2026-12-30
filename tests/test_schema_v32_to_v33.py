"""v32 -> v33: the connection label. A database from the current release (0.9.1) starts at v32, with one Enable
Banking consent carrying a stored session id. The upgrade adds items.label (NULL on every old row), keeps every
old row as it was, and a second open changes nothing."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from hermes_finance import db

FIXTURE = Path(__file__).with_name("fixtures") / "schema_v32.sql"


def dump(conn):
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    return {t: [tuple(r) for r in conn.execute(f'SELECT * FROM "{t}" ORDER BY rowid')] for t in tables}


@pytest.fixture
def v32(tmp_path):
    path = tmp_path / "v32.db"
    with closing(sqlite3.connect(path)) as raw:
        raw.executescript(FIXTURE.read_text())
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 32
        assert raw.execute("SELECT COUNT(*) FROM ais_sessions WHERE session_id IS NOT NULL").fetchone()[0] == 1
        return path, dump(raw)


def test_upgrade_adds_a_null_label_and_keeps_every_old_row(v32):
    path, before = v32
    with closing(db.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 33
        after = dump(conn)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert {r[-1] for r in after["items"]} == {None}             # v33 adds items.label, NULL on every old row
    after["items"] = [r[:-1] for r in after["items"]]
    assert after == before
    # the consent with a stored session id survives the upgrade
    assert any(r[2] == "consent-fixed-0001" for r in after["ais_sessions"])
    with closing(db.connect(path)) as conn:                      # a second open changes nothing
        again = dump(conn)
    assert {r[-1] for r in again["items"]} == {None}
    again["items"] = [r[:-1] for r in again["items"]]
    assert again == before
