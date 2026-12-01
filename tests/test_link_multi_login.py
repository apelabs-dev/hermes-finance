"""Issue #41: one Item per login, not one per institution.

A second login at a bank that is already connected is its own Item (accounts, sync and net worth cover both), while
linking the *same* login again is undone at once: the exchange is kept only long enough to call Plaid's /item/remove,
nothing is stored, and the attempt is recorded as a used slot (Plaid created an Item either way).
"""

from __future__ import annotations

import json

import pytest

from conftest import TOKEN_A, TOKEN_B, TOKEN_NEW, account, add_item, err, item_row, page
from hermes_finance import config, db, link, report
from hermes_finance.sync import upsert_accounts
from hermes_finance.web import App

EXCHANGE = "/item/public_token/exchange"
REMOVE = "/item/remove"
HOST = {"Host": "127.0.0.1:8765", "Content-Type": "application/json"}


def make_app(client):
    return App(config.db_path(), lambda: client, "127.0.0.1", 8765)


def post(app, path, payload):
    status, ctype, body = app.handle("POST", path, HOST, json.dumps(payload).encode())
    return status, json.loads(body)


def get(app, path):
    status, ctype, body = app.handle("GET", path, {"Host": "127.0.0.1:8765"}, b"")
    return status, body.decode()


def meta(institution_id="ins_1", name="Nova", accounts=(("1234", "Everyday Checking", "checking"),)):
    """Link's onSuccess metadata: the institution and the accounts it just saw (mask, name and subtype)."""
    return {"institution": {"institution_id": institution_id, "name": name},
            "accounts": [{"id": f"link_acc_{i}", "mask": mask, "name": acct, "subtype": subtype}
                         for i, (mask, acct, subtype) in enumerate(accounts)]}


def payload(institution_id="ins_1", name="Nova", accounts=(("1234", "Everyday Checking", "checking"),),
            public_token="public-production-11111111-2222-3333-4444-555555555555"):
    return {"public_token": public_token, "metadata": meta(institution_id, name, accounts)}


def seed_login(conn, item_id="item_a", institution_id="ins_1", name="Nova", token=TOKEN_A,
               rows=(("acc_chk", "Everyday Checking", "1234", "depository", "checking", 1000.0),)):
    add_item(conn, item_id, institution_id, name=name, token=token)
    with conn:   # upsert_accounts leaves the transaction to its caller
        upsert_accounts(conn, item_id, [
            account(account_id=aid, name=acct, mask=mask, type_=typ, subtype=subtype, current=current)
            for aid, acct, mask, typ, subtype, current in rows])


def outcomes(conn):
    return [tuple(r) for r in conn.execute("SELECT outcome, item_id FROM link_attempts")]


def test_a_second_login_at_the_same_bank_is_its_own_item(conn, client, fake):
    seed_login(conn)
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/accounts/get", {"accounts": [account(account_id="acc_b", name="Second Login Checking", mask="2222",
                                                  subtype="checking", current=2500.0)]})
    fake.on("/transactions/sync", page(accounts=[account(account_id="acc_b", name="Second Login Checking",
                                                         mask="2222", subtype="checking", current=2500.0)]))

    status, body = post(make_app(client), "/api/exchange",
                        payload(accounts=(("2222", "Second Login Checking", "checking"),)))

    assert status == 200, body
    assert body["item_id"] == "item_b" and body["sync_ok"]
    assert item_row(conn, "item_a")["access_token"] == TOKEN_A           # the first login is untouched
    assert item_row(conn, "item_b")["access_token"] == TOKEN_NEW
    assert item_row(conn, "item_b")["institution_id"] == "ins_1"
    assert REMOVE not in fake.paths()
    assert db.slots_used(conn) == 2
    assert outcomes(conn) == [("exchanged", "item_b")]

    # both logins' accounts are in the app: two Items, each with its own accounts, and net worth counts both
    s = report.status(conn)
    assert [it["item_id"] for it in s["items"]] == ["item_a", "item_b"]
    by_item = {it["item_id"]: [a["account_id"] for a in it["accounts"]] for it in s["items"]}
    assert by_item == {"item_a": ["acc_chk"], "item_b": ["acc_b"]}
    assert report.status_text(s).count("Nova") == 2
    assert json.loads(get(make_app(client), "/api/accounts")[1])["connected_institution_ids"] == ["ins_1"]
    assert fake.paths().count(EXCHANGE) == 1


def test_net_worth_counts_both_logins(conn, client, fake):
    seed_login(conn, rows=(("acc_a", "Everyday Checking", "1234", "depository", "checking", 1000.0),))
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/accounts/get", {"accounts": [account(account_id="acc_b", name="Second Login Checking", mask="2222",
                                                  subtype="checking", current=2500.0)]})
    fake.on("/transactions/sync", page(accounts=[account(account_id="acc_b", name="Second Login Checking",
                                                         mask="2222", subtype="checking", current=2500.0)]))
    post(make_app(client), "/api/exchange", payload(accounts=(("2222", "Second Login Checking", "checking"),)))

    from hermes_finance import insights
    nw = insights.net_worth(conn, history=False)
    assert nw["assets"] == pytest.approx(3500.0)
    assert [b["institution_name"] for b in nw["institutions"]] == ["Nova", "Nova"]


def test_linking_the_same_login_again_removes_it_and_keeps_the_first(conn, client, fake):
    seed_login(conn)
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_dup"})
    fake.on(REMOVE, {"request_id": "req-remove"})
    app = make_app(client)

    status, body = post(app, "/api/exchange", payload())

    assert status == 409
    assert "already connected" in body["error"] and "Reconnect" in body["error"]
    assert "one Plaid connection" in body["error"]
    assert fake.paths() == [EXCHANGE, REMOVE]
    assert fake.bodies(REMOVE) == [{"access_token": TOKEN_NEW}]
    assert fake.bodies(EXCHANGE)  # the exchange happened: the Item existed at Plaid and had to be removed
    assert item_row(conn, "item_dup") is None
    first = item_row(conn)
    assert (first["item_id"], first["access_token"], first["removed_at"]) == ("item_a", TOKEN_A, None)
    assert db.slots_used(conn) == 2                     # the removed link still used a Plaid slot
    assert outcomes(conn) == [("duplicate_removed", "item_dup")]
    assert not config.token_backup_path().exists()      # a token we never keep is never backed up


def test_a_partial_overlap_means_the_same_login(conn, client, fake):
    seed_login(conn, rows=(("acc_chk", "Everyday Checking", "1234", "depository", "checking", 1000.0),
                           ("acc_sav", "Savings", "9999", "depository", "savings", 500.0)))
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_dup"})
    fake.on(REMOVE, {"request_id": "req-remove"})

    status, body = post(make_app(client), "/api/exchange",
                        payload(accounts=(("4444", "A New Card", "credit card"),
                                          ("9999", "Savings", "savings"))))

    assert status == 409 and "already connected" in body["error"]
    assert fake.bodies(REMOVE) == [{"access_token": TOKEN_NEW}]
    assert item_row(conn, "item_dup") is None
    assert db.slots_used(conn) == 2


def test_missing_accounts_metadata_is_refused_before_the_exchange(conn, client, fake):
    seed_login(conn)
    app = make_app(client)

    status, body = post(app, "/api/exchange", {"public_token": "public-x",
                                               "metadata": {"institution": {"institution_id": "ins_1",
                                                                            "name": "Nova"}}})

    assert status == 400 and "refusing to exchange" in body["error"] and "accounts" in body["error"]
    assert EXCHANGE not in fake.paths()
    assert outcomes(conn) == [("rejected", None)]
    assert db.slots_used(conn) == 1


def test_an_empty_accounts_list_is_refused_too(conn, client, fake):
    status, body = post(make_app(client), "/api/exchange", payload(accounts=()))
    assert status == 400 and "refusing to exchange" in body["error"]
    assert EXCHANGE not in fake.paths()


def test_new_bank_still_connects_normally(conn, client, fake):
    """No Item at that institution: the account check has nothing to compare against."""
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_new"})
    status, body = post(make_app(client), "/api/exchange", payload("ins_9", "Harbor"))
    assert status == 200, body
    assert REMOVE not in fake.paths()
    assert item_row(conn, "item_new")["institution_id"] == "ins_9"
    assert db.slots_used(conn) == 1


def test_an_existing_login_with_no_accounts_cannot_be_compared_so_the_link_is_kept(conn, client, fake):
    """The last sync never stored accounts (it failed): nothing to match, and refusing every link would block a real
    second login. The link is kept; Reconnect is still the way to repair the broken one."""
    add_item(conn, "item_a", "ins_1", name="Nova")
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    status, body = post(make_app(client), "/api/exchange", payload())
    assert status == 200, body
    assert REMOVE not in fake.paths()
    assert db.slots_used(conn) == 2


def test_a_failed_remove_keeps_the_new_token_in_the_backup(conn, client, fake):
    seed_login(conn)
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_dup"})
    fake.on(REMOVE, err("ITEM_NOT_FOUND", "ITEM_ERROR"))

    status, body = post(make_app(client), "/api/exchange", payload())

    assert status == 409 and "already connected" in body["error"]
    assert "ITEM_NOT_FOUND" in body["error"]                    # says why the undo did not happen
    assert item_row(conn, "item_dup") is None                    # never stored as a connection
    assert config.token_backup_path().exists()
    lines = [json.loads(line) for line in config.token_backup_path().read_text().splitlines()]
    assert [(l["item_id"], l["access_token"]) for l in lines] == [("item_dup", TOKEN_NEW)]
    assert outcomes(conn) == [("duplicate_removed", "item_dup")]
    assert conn.execute("SELECT error FROM link_attempts").fetchone()[0] == "ITEM_NOT_FOUND"


# --- labels: two Items at one bank never read as one connection --------------------------------

def set_created(conn, item_id, created):
    with conn:
        conn.execute("UPDATE items SET created_at=? WHERE item_id=?", (created, item_id))


def test_two_items_at_one_bank_get_distinct_labels(conn):
    add_item(conn, "item_a", "ins_1", name="Nova")
    add_item(conn, "item_b", "ins_1", name="Nova", token=TOKEN_B)
    add_item(conn, "item_c", "ins_2", name="Harbor", token="access-production-c")
    set_created(conn, "item_a", "2026-09-01T10:00:00Z")
    set_created(conn, "item_b", "2026-09-02T10:00:00Z")
    set_created(conn, "item_c", "2026-09-03T10:00:00Z")

    s = report.status(conn)
    labels = {it["item_id"]: it["connection_label"] for it in s["items"]}
    assert labels == {"item_a": "Nova", "item_b": "Nova · login 2", "item_c": "Harbor"}
    text = report.status_text(s)
    assert "Nova · login 2" in text and "Harbor" in text


def test_a_removed_item_keeps_its_plain_name(conn):
    add_item(conn, "item_a", "ins_1", name="Nova", removed=True)
    add_item(conn, "item_b", "ins_1", name="Nova", token=TOKEN_B)
    set_created(conn, "item_a", "2026-09-01T10:00:00Z")
    set_created(conn, "item_b", "2026-09-02T10:00:00Z")
    labels = {it["item_id"]: it["connection_label"] for it in report.status(conn)["items"]}
    assert labels == {"item_a": "Nova", "item_b": "Nova"}          # only live Items are numbered


def test_connection_labels_helper_is_the_single_source(conn):
    add_item(conn, "item_a", "ins_1", name="Nova")
    assert report.connection_labels(conn) == {"item_a": "Nova"}
