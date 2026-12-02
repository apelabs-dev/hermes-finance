"""Issue #41: one Item per login, not one per institution.

A second login at a bank that is already connected is its own Item (accounts, sync and net worth cover both). A
suspected duplicate is never exchanged: the accounts Link reports are compared with every live connection *before* the
public token is exchanged, and an overlap asks the owner (409 possible_same_login, Connect anyway / Cancel). The
accounts Link reported are kept on the exchanged attempt row, so a second completion in another tab — or a re-link
after a failed first sync — is compared with them too.
"""

from __future__ import annotations

import json

import pytest

from conftest import TOKEN_A, TOKEN_B, TOKEN_NEW, account, add_item, err, item_row, page
from hermes_finance import config, db, report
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
            public_token="public-production-11111111-2222-3333-4444-555555555555", confirm=False):
    out = {"public_token": public_token, "metadata": meta(institution_id, name, accounts)}
    if confirm:
        out["confirm_overlap"] = True
    return out


def seed_login(conn, item_id="item_a", institution_id="ins_1", name="Nova", token=TOKEN_A,
               rows=(("acc_chk", "Everyday Checking", "1234", "depository", "checking", 1000.0),)):
    add_item(conn, item_id, institution_id, name=name, token=token)
    with conn:   # upsert_accounts leaves the transaction to its caller
        upsert_accounts(conn, item_id, [
            account(account_id=aid, name=acct, mask=mask, type_=typ, subtype=subtype, current=current)
            for aid, acct, mask, typ, subtype, current in rows])


def outcomes(conn):
    return [tuple(r) for r in conn.execute("SELECT outcome, item_id FROM link_attempts")]


def stored_accounts(conn, item_id="item_b"):
    row = conn.execute("SELECT accounts FROM link_attempts WHERE item_id=? AND outcome='exchanged'",
                       (item_id,)).fetchone()
    return json.loads(row[0]) if row else None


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
    # what Link reported is kept (name, mask, subtype only): the next completion is compared with it too
    assert stored_accounts(conn) == [{"name": "Second Login Checking", "mask": "2222", "subtype": "checking"}]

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


# --- an overlap asks, and only an explicit confirm exchanges ------------------------------------

def test_an_overlap_asks_before_exchanging_anything(conn, client, fake):
    seed_login(conn)
    app = make_app(client)

    status, body = post(app, "/api/exchange", payload())          # the same login again

    assert status == 409, body
    assert body["code"] == "possible_same_login"
    assert body["connection_label"] == "Nova"
    assert body["overlapping"] == [{"name": "Everyday Checking", "mask": "1234"}]
    assert body["error"].startswith("These accounts are already connected through Nova.")
    assert "different login" in body["error"] and "Reconnect" in body["error"]
    assert EXCHANGE not in fake.paths() and REMOVE not in fake.paths()   # nothing was exchanged
    assert item_row(conn, "item_dup") is None
    assert item_row(conn)["access_token"] == TOKEN_A
    assert db.slots_used(conn) == 1
    assert not config.token_backup_path().exists()               # no token to back up: none was made
    assert outcomes(conn) == [("possible_same_login", None)]


def test_the_overlapping_accounts_are_labels_with_no_ids_or_tokens(conn, client, fake):
    seed_login(conn)
    status, body = post(make_app(client), "/api/exchange", payload())
    assert status == 409
    text = json.dumps(body)
    assert "link_acc_0" not in text and "acc_chk" not in text and TOKEN_A not in text
    assert set(body["overlapping"][0]) == {"name", "mask"}


def test_connect_anyway_exchanges_the_same_public_token(conn, client, fake):
    seed_login(conn)
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    app = make_app(client)
    body = payload()   # one public token, posted twice: the first attempt did not use it

    status, asked = post(app, "/api/exchange", body)
    assert status == 409 and asked["code"] == "possible_same_login"
    assert EXCHANGE not in fake.paths()

    status, out = post(app, "/api/exchange", dict(body, confirm_overlap=True))

    assert status == 200, out
    assert out["item_id"] == "item_b"
    assert fake.paths().count(EXCHANGE) == 1
    assert item_row(conn, "item_b")["access_token"] == TOKEN_NEW
    assert REMOVE not in fake.paths()
    assert outcomes(conn) == [("possible_same_login", None), ("exchanged", "item_b")]
    assert db.slots_used(conn) == 2


def test_a_partial_overlap_also_asks(conn, client, fake):
    """One account that is already connected is enough to ask (overlap is not proof of the same login either)."""
    seed_login(conn, rows=(("acc_chk", "Everyday Checking", "1234", "depository", "checking", 1000.0),
                           ("acc_sav", "Savings", "9999", "depository", "savings", 500.0)))
    app = make_app(client)

    status, body = post(app, "/api/exchange",
                        payload(accounts=(("4444", "A New Card", "credit card"),
                                          ("9999", "Savings", "savings"))))

    assert status == 409 and body["code"] == "possible_same_login"
    assert body["overlapping"] == [{"name": "Savings", "mask": "9999"}]
    assert EXCHANGE not in fake.paths()
    assert item_row(conn, "item_dup") is None
    assert db.slots_used(conn) == 1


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


def test_accounts_that_are_not_objects_are_refused_too(conn, client, fake):
    """A list of junk is not account metadata: the comparison cannot run, so nothing is exchanged."""
    body = {"public_token": "public-x", "metadata": {"institution": {"institution_id": "ins_1", "name": "Nova"},
                                                     "accounts": ["1234", None, 7]}}
    status, out = post(make_app(client), "/api/exchange", body)
    assert status == 400 and "refusing to exchange" in out["error"]
    assert EXCHANGE not in fake.paths()
    assert conn.execute("SELECT outcome FROM link_attempts").fetchone()[0] == "rejected"


def test_new_bank_still_connects_normally(conn, client, fake):
    """No Item at that institution: the account check has nothing to compare against."""
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_new"})
    fake.on("/item/get", {"item": {"item_id": "item_new", "institution_id": "ins_9",
                                   "products": ["transactions"]}})
    status, body = post(make_app(client), "/api/exchange", payload("ins_9", "Harbor"))
    assert status == 200, body
    assert REMOVE not in fake.paths()
    assert item_row(conn, "item_new")["institution_id"] == "ins_9"
    assert db.slots_used(conn) == 1


# --- a first sync that stored no accounts is still compared with what Link reported ------------

def failing_first_sync(fake):
    """The Item is stored, but its first sync delivers no accounts (transactions fail fatally): the accounts table has
    nothing to compare the next link with, so the attempt row's copy is what must catch it."""
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/transactions/sync", err("INTERNAL_SERVER_ERROR", "API_ERROR", 500))


def test_a_relink_after_a_failed_first_sync_is_caught_by_the_stored_accounts(conn, client, fake):
    failing_first_sync(fake)
    app = make_app(client)

    status, out = post(app, "/api/exchange", payload())
    assert status == 200 and out["sync_ok"] is False
    assert conn.execute("SELECT COUNT(*) FROM accounts WHERE item_id='item_b'").fetchone()[0] == 0
    assert stored_accounts(conn) == [{"name": "Everyday Checking", "mask": "1234", "subtype": "checking"}]

    # the same login again, before the first one ever stored an account: the attempt row catches it
    fake.on(EXCHANGE, {"access_token": "access-production-second", "item_id": "item_c"})
    status, body = post(app, "/api/exchange", payload())
    assert status == 409 and body["code"] == "possible_same_login"
    assert body["connection_label"] == "Nova"
    assert fake.paths().count(EXCHANGE) == 1
    assert item_row(conn, "item_c") is None


def test_two_overlapping_completions_are_both_compared(conn, client, fake):
    """Two tabs, both finishing before either sync stored an account (the second asks, then its confirm is stored)."""
    failing_first_sync(fake)
    app = make_app(client)

    assert post(app, "/api/exchange", payload())[0] == 200
    assert post(app, "/api/exchange", payload())[0] == 409
    fake.on(EXCHANGE, {"access_token": "access-production-second", "item_id": "item_c"})
    status, out = post(app, "/api/exchange", payload(confirm=True))

    assert status == 200 and out["item_id"] == "item_c"
    assert [r["item_id"] for r in conn.execute("SELECT item_id FROM items ORDER BY created_at")] == ["item_b", "item_c"]
    assert fake.paths().count(EXCHANGE) == 2
    assert outcomes(conn) == [("exchanged", "item_b"), ("possible_same_login", None), ("exchanged", "item_c")]


# --- the institution id is the one Plaid reports, never the browser's --------------------------

def test_the_institution_id_comes_from_plaid_not_the_browser(conn, client, fake, data_dir):
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/item/get", {"item": {"item_id": "item_b", "institution_id": "ins_real", "products": ["transactions"]}})

    status, out = post(make_app(client), "/api/exchange",
                       payload("ins_posted", "Nova", (("2222", "Second Login Checking", "checking"),)))

    assert status == 200, out
    assert item_row(conn, "item_b")["institution_id"] == "ins_real"
    lines = [json.loads(line) for line in config.token_backup_path().read_text().splitlines()]
    assert lines == [{"item_id": "item_b", "access_token": TOKEN_NEW, "institution_id": "ins_real",
                      "institution_name": "Nova", "created_at": lines[0]["created_at"]}]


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
