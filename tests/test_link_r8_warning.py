"""Round 8 Minor: the post-commit promotion warning names the action that retries the sweep.

The dashboard's Sync now runs `syncnow.begin`, which calls `link.sweep_journals` (syncnow.py:417-421), so once
storage is writable Sync now really does retry the recovery write. The old warning promised "the next sync repairs
it", which `finance sync` (which calls sync_all directly) does not do. The copy now says what to use; the page shows
it (see tests/test_browser_multi_login.py::test_check_again_shows_the_recovery_warning).
"""

from __future__ import annotations

import json

from conftest import TOKEN_NEW, account, add_item, page
from hermes_finance import config, db, link
from hermes_finance.web import App

HOST = {"Host": "127.0.0.1:8765", "Content-Type": "application/json"}
WARNING = ("The connection is active. Its pending recovery copy was kept. "
           "Once storage is writable, use Sync now in the dashboard to retry the recovery write.")


def make_app(client):
    return App(config.db_path(), lambda: client, "127.0.0.1", 8765)


def post(app, path, body):
    status, _ctype, out = app.handle("POST", path, HOST, json.dumps(body).encode())
    return status, json.loads(out)


def test_the_promotion_warning_names_the_dashboard_sync_now(conn, client, fake, monkeypatch):
    add_item(conn, "item_r8", "ins_1", name="Nova", token=TOKEN_NEW, status="pending_verification")
    with conn:
        conn.execute(
            """INSERT INTO link_attempts (created_at, institution_id, institution_name, outcome, item_id)
               VALUES (?, 'ins_1', 'Nova', 'exchanged_pending', 'item_r8')""", (db.now(),))
    acct = account(account_id="acc_r8", name="Savings", mask="9999", subtype="savings")
    fake.on("/item/get", {"item": {"item_id": "item_r8", "institution_id": "ins_1", "products": ["transactions"]}})
    fake.on("/accounts/get", {"accounts": [acct]})
    fake.on("/transactions/sync", page(accounts=[acct]))

    monkeypatch.setattr(link, "backup_token", lambda record: (_ for _ in ()).throw(OSError("disk full")))
    status, out = post(make_app(client), "/api/exchange/verify", {"item_id": "item_r8"})

    assert status == 200 and out["sync_ok"], out
    assert out["warning"] == WARNING
    assert "Sync now in the dashboard" in out["warning"]
