"""Gate fixtures must make the states they promise reachable across calendar boundaries."""
from datetime import date

import pytest

import gate_dbs
from hermes_finance import db, rulebook, syncnow


@pytest.mark.parametrize('today', [date(2026, 10, 1), date(2026, 10, 2), date(2027, 1, 1)])
def test_empty_fixture_keeps_transaction_sheet_rows_in_current_month(tmp_path, today):
    path = gate_dbs.build('empty', tmp_path / 'finance.db', today)
    conn = db.connect(path)
    try:
        dates = [row[0] for row in conn.execute('SELECT date FROM transactions')]
        assert len(dates) == 3
        assert all(day.startswith(today.strftime('%Y-%m')) and day <= today.isoformat() for day in dates)
        assert not rulebook.suggestions(conn)
    finally:
        conn.close()


@pytest.mark.parametrize('kind', [kind for kind in gate_dbs.KINDS if kind != 'empty'])
def test_rule_suggestions_reachable_without_mocked_api(tmp_path, kind):
    path = gate_dbs.build(kind, tmp_path / 'finance.db', date(2026, 10, 1))
    conn = db.connect(path)
    try:
        assert rulebook.suggestions(conn)
    finally:
        conn.close()


def test_the_sync_scene_has_no_pending_connection(tmp_path):
    """tests/sync_scene.py marks every Item active to stand for a synced scene (8 Plaid banks). The gate's `full` DB
    carries a pending connection for the gates; inheriting it would make it a 9th, active bank in the sync panel and
    health (round-7 add-on: 12 browser tests in test_task22f_sync_ui.py and test_hotfix1.py counted it)."""
    import sync_scene
    path = sync_scene.build(tmp_path / "scene.db", date(2026, 11, 15))
    conn = db.connect(path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM items WHERE removed_at IS NULL").fetchone()[0] == 8
        assert conn.execute("SELECT COUNT(*) FROM items WHERE status='pending_verification'").fetchone()[0] == 0
        assert len(syncnow.plan(conn, None)["items"]) == 8
    finally:
        conn.close()


def test_a_pending_connection_on_the_full_fixture_is_never_a_sync_bank(tmp_path):
    """The gate's `full` keeps the pending row for the layout and controls gates, and a sync never covers it."""
    path = gate_dbs.build('full', tmp_path / 'finance.db', date(2026, 11, 15))
    conn = db.connect(path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM items WHERE status='pending_verification' "
                            "AND removed_at IS NULL").fetchone()[0] == 1
        assert all(it["status"] != "pending_verification" for it in syncnow.plan(conn, None)["items"])
    finally:
        conn.close()
