"""A connection's own name (items.label, schema v33): shown instead of the computed "login N" numbering,
and clearing it falls back to the numbering again."""

import sqlite3

import pytest

from hermes_finance import api, db
from hermes_finance.report import connection_labels


def _two_chases(conn):
    for item_id, created in (("item_a", "2026-11-01T00:00:00Z"), ("item_b", "2026-11-02T00:00:00Z")):
        conn.execute("INSERT INTO items (item_id, institution_id, institution_name, access_token, status, "
                     "products, created_at, provider) VALUES (?, 'ins_1', 'Chase', 'tok', 'active', "
                     "'[\"transactions\"]', ?, 'plaid')", (item_id, created))
    conn.commit()


def test_numbering_without_a_label(tmp_path):
    conn = db.connect(tmp_path / "x.db")
    _two_chases(conn)
    assert connection_labels(conn) == {"item_a": "Chase", "item_b": "Chase · login 2"}
    conn.close()


def test_a_stored_label_wins_and_clearing_restores_the_numbering(tmp_path):
    conn = db.connect(tmp_path / "x.db")
    _two_chases(conn)
    assert api.set_connection_label(conn, {"item_id": "item_b", "label": "  Chase (joint)  "}) == {
        "item_id": "item_b", "label": "Chase (joint)"}
    assert connection_labels(conn)["item_b"] == "Chase (joint)"
    assert connection_labels(conn)["item_a"] == "Chase"
    assert api.set_connection_label(conn, {"item_id": "item_b", "label": None}) == {"item_id": "item_b", "label": None}
    assert connection_labels(conn)["item_b"] == "Chase · login 2"
    conn.close()


def test_renaming_the_first_login_keeps_the_second_numbered(tmp_path):
    conn = db.connect(tmp_path / "x.db")
    _two_chases(conn)
    api.set_connection_label(conn, {"item_id": "item_a", "label": "Chase Maggie"})
    labels = connection_labels(conn)
    assert labels["item_a"] == "Chase Maggie"
    assert labels["item_b"] == "Chase · login 2"   # the unedited login keeps its automatic name
    conn.close()


def test_label_is_single_line_and_bounded(tmp_path):
    conn = db.connect(tmp_path / "x.db")
    _two_chases(conn)
    with pytest.raises(api.ApiError):
        api.set_connection_label(conn, {"item_id": "item_a", "label": "Chase\nMaggie"})
    with pytest.raises(api.ApiError):
        api.set_connection_label(conn, {"item_id": "item_a", "label": "x" * 61})
    conn.close()


def test_unknown_connection_and_bad_types(tmp_path):
    conn = db.connect(tmp_path / "x.db")
    _two_chases(conn)
    with pytest.raises(api.ApiError):
        api.set_connection_label(conn, {"item_id": "nope", "label": "X"})
    with pytest.raises(api.ApiError):
        api.set_connection_label(conn, {"item_id": "item_a", "label": 5})
    conn.close()
