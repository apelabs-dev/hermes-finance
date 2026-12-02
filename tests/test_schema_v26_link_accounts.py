"""Schema v26: link_attempts.accounts, the accounts Link reported for an exchanged Item (issue #41).

A v25 database (tests/fixtures/schema_v25.sql, dumped from the tree before the change) upgrades with every row and
every value kept, one nullable column added, and NULL on every existing attempt row. Idempotent; a read-only connection
never upgrades it; a fresh v26 database has the same shape.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest

from hermes_finance import db, tooldefs

V25 = (Path(__file__).parent / "fixtures" / "schema_v25.sql").read_text()


def _ddl(conn: sqlite3.Connection, name: str) -> str:
    """The table's shape: comments and whitespace are documentation and may change, the columns may not."""
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0]
    return " ".join(re.sub(r"--[^\n]*", "", sql).split())


def _v25_db(path: Path) -> None:
    raw = sqlite3.connect(path)
    raw.executescript(V25)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 25
    raw.close()


def _tables(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                                       "AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def _rows(conn: sqlite3.Connection, cols: dict[str, list[str]]) -> dict[str, list[tuple]]:
    return {t: [tuple(r) for r in conn.execute(f"SELECT {', '.join(c)} FROM {t} ORDER BY rowid")]
            for t, c in cols.items()}


def test_v25_upgrades_and_keeps_every_row(tmp_path):
    path = tmp_path / "v25.db"
    _v25_db(path)
    raw = sqlite3.connect(path)
    cols = {t: [r[1] for r in raw.execute(f"PRAGMA table_info({t})")] for t in _tables(raw)}
    before = _rows(raw, cols)
    assert before["items"] and before["accounts"] and before["transactions"] and before["settings"]
    assert [r[4] for r in before["link_attempts"]][:2] == ["exchanged", "duplicate_counted"]
    assert "accounts" not in cols["link_attempts"]
    raw.close()

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    db.init_schema(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION >= 26
    assert _rows(conn, cols) == before                       # every table, every row, every value: unchanged
    link_cols = [r[1] for r in conn.execute("PRAGMA table_info(link_attempts)")]
    assert link_cols.count("accounts") == 1                  # the v26 step's column (v27 adds its own after it)
    assert next(r[2:] for r in conn.execute("PRAGMA table_info(link_attempts)") if r[1] == "accounts")[0] == "TEXT"
    assert [r[0] for r in conn.execute("SELECT accounts FROM link_attempts")] == [None, None]

    # the column is what the exchange path stores: name, mask and subtype only (no ids, no tokens)
    reported = [{"name": "Everyday Checking", "mask": "1234", "subtype": "checking"}]
    with conn:
        conn.execute("INSERT INTO link_attempts (created_at, institution_id, institution_name, outcome, item_id, "
                     "accounts) VALUES ('2026-11-02T00:00:00Z', 'ins_1', 'Fictional Bank', 'exchanged', "
                     "'item_a', ?)", (json.dumps(reported),))
    assert json.loads(conn.execute("SELECT accounts FROM link_attempts ORDER BY id DESC LIMIT 1").fetchone()[0]) == \
        reported
    conn.close()


def test_the_upgrade_is_idempotent_and_keeps_a_rerun_schema(tmp_path):
    path = tmp_path / "v25.db"
    _v25_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    db.init_schema(conn)
    master = sorted(tuple(r) for r in conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master"))
    rows = _rows(conn, {t: [r[1] for r in conn.execute(f"PRAGMA table_info({t})")] for t in _tables(conn)})
    db.init_schema(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert sorted(tuple(r) for r in conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master")) == master
    assert _rows(conn, {t: [r[1] for r in conn.execute(f"PRAGMA table_info({t})")] for t in _tables(conn)}) == rows
    conn.close()


def test_an_upgraded_v25_database_has_a_fresh_current_shape(tmp_path):
    path = tmp_path / "v25.db"
    _v25_db(path)
    upgraded = db.connect(path)
    fresh = db.connect(tmp_path / "fresh.db")
    try:
        shape = lambda c: {t: [r[1] for r in c.execute(f"PRAGMA table_info({t})")] for t in _tables(c)}
        assert shape(upgraded) == shape(fresh)
        assert _ddl(upgraded, "link_attempts") == _ddl(fresh, "link_attempts")
        db.init_schema(upgraded)
        assert shape(upgraded) == shape(fresh)
    finally:
        upgraded.close()
        fresh.close()


def test_a_read_only_connection_never_upgrades_a_v25_database(tmp_path):
    path = tmp_path / "v25.db"
    _v25_db(path)
    with pytest.raises(tooldefs.ToolError) as refused:
        tooldefs.read_connection(path)
    assert "schema v25" in str(refused.value) and f"need v{db.SCHEMA_VERSION}" in str(refused.value)
    raw = sqlite3.connect(path)
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 25
        assert "accounts" not in {r[1] for r in raw.execute("PRAGMA table_info(link_attempts)")}
    finally:
        raw.close()
