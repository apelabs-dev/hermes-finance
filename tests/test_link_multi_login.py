"""Issue #41: one Item per login, not one per institution.

A second login at a bank that is already connected is its own Item (accounts, sync and net worth cover both). A
suspected duplicate is never exchanged: the accounts Link reports are compared with every live connection *before* the
public token is exchanged, and an overlap asks the owner (409 possible_same_login, Connect anyway / Cancel). The
question is bound to that attempt: the confirmation must carry its id and one-use token, the public token it was asked
about and the accounts shown. After the exchange the Item is activated only on Plaid's own evidence (/item/get and
/accounts/get); a failed or overlapping lookup leaves it stored as 'pending_verification' out of totals until the
owner resolves it through /api/exchange/verify. A declined or lapsed question keeps the possible-slot warning.
"""

from __future__ import annotations

import json

import pytest

from conftest import TOKEN_A, TOKEN_B, TOKEN_NEW, account, add_item, err, item_row, page
from hermes_finance import config, db, insights, link, report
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
            public_token="public-production-11111111-2222-3333-4444-555555555555", confirm=False,
            attempt_id=None, attempt_token=None):
    out = {"public_token": public_token, "metadata": meta(institution_id, name, accounts)}
    if confirm:
        out["confirm_overlap"] = True
    if attempt_id is not None:
        out["attempt_id"] = attempt_id
    if attempt_token is not None:
        out["attempt_token"] = attempt_token
    return out


def answer(asked, **extra):
    """The confirmation a Connect anyway sends: that question's id and one-use token."""
    return {"confirm_overlap": True, "attempt_id": asked["attempt_id"], "attempt_token": asked["attempt_token"],
            **extra}


def seed_login(conn, item_id="item_a", institution_id="ins_1", name="Nova", token=TOKEN_A,
               rows=(("acc_chk", "Everyday Checking", "1234", "depository", "checking", 1000.0),)):
    add_item(conn, item_id, institution_id, name=name, token=token)
    with conn:   # upsert_accounts leaves the transaction to its caller
        upsert_accounts(conn, item_id, [
            account(account_id=aid, name=acct, mask=mask, type_=typ, subtype=subtype, current=current)
            for aid, acct, mask, typ, subtype, current in rows])


def outcomes(conn):
    return [tuple(r) for r in conn.execute("SELECT outcome, item_id FROM link_attempts")]


def attempt(conn, attempt_id):
    return conn.execute("SELECT * FROM link_attempts WHERE id=?", (attempt_id,)).fetchone()


def stored_accounts(conn, item_id="item_b"):
    row = conn.execute("SELECT accounts FROM link_attempts WHERE item_id=? AND outcome IN "
                       "('exchanged', 'exchanged_pending')", (item_id,)).fetchone()
    return json.loads(row[0]) if row and row[0] else None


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
    # the comparison snapshot is not kept once the accounts are in the accounts table
    assert stored_accounts(conn) is None
    assert conn.execute("SELECT COUNT(*) FROM accounts WHERE item_id='item_b'").fetchone()[0] == 1

    # both logins' accounts are in the app: two Items, each with its own accounts, and net worth counts both
    s = report.status(conn)
    assert [it["item_id"] for it in s["items"]] == ["item_a", "item_b"]
    by_item = {it["item_id"]: [a["account_id"] for a in it["accounts"]] for it in s["items"]}
    assert by_item == {"item_a": ["acc_chk"], "item_b": ["acc_b"]}
    assert report.status_text(s).count("Nova") == 2
    assert json.loads(get(make_app(client), "/api/accounts")[1])["connected_institution_ids"] == ["ins_1"]
    assert fake.paths().count(EXCHANGE) == 1

    # now that they are live accounts, the same login is still caught (no snapshot needed)
    status, asked = post(make_app(client), "/api/exchange",
                         payload(accounts=(("2222", "Second Login Checking", "checking"),),
                                 public_token="public-production-second-completion"))
    assert status == 409 and asked["code"] == "possible_same_login"
    assert fake.paths().count(EXCHANGE) == 1


def test_net_worth_counts_both_logins(conn, client, fake):
    seed_login(conn, rows=(("acc_a", "Everyday Checking", "1234", "depository", "checking", 1000.0),))
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/accounts/get", {"accounts": [account(account_id="acc_b", name="Second Login Checking", mask="2222",
                                                  subtype="checking", current=2500.0)]})
    fake.on("/transactions/sync", page(accounts=[account(account_id="acc_b", name="Second Login Checking",
                                                         mask="2222", subtype="checking", current=2500.0)]))
    post(make_app(client), "/api/exchange", payload(accounts=(("2222", "Second Login Checking", "checking"),)))

    nw = insights.net_worth(conn, history=False)
    assert nw["assets"] == pytest.approx(3500.0)
    assert [b["institution_name"] for b in nw["institutions"]] == ["Nova", "Nova"]


# --- an overlap asks, and only a bound confirmation exchanges ----------------------------------

def test_an_overlap_asks_before_exchanging_anything(conn, client, fake):
    seed_login(conn)
    app = make_app(client)

    status, body = post(app, "/api/exchange", payload())          # the same login again

    assert status == 409, body
    assert body["code"] == "possible_same_login"
    assert body["connection_label"] == "Nova"
    assert body["overlapping"] == [{"name": "Everyday Checking", "mask": "1234"}]
    assert body["error"].startswith("These accounts may already be connected through Nova.")
    assert "different login" in body["error"] and "Reconnect" in body["error"]
    assert "twice" in body["error"]                               # says continuing can double-count shared accounts
    assert EXCHANGE not in fake.paths() and REMOVE not in fake.paths()   # nothing was exchanged
    assert item_row(conn, "item_dup") is None
    assert item_row(conn)["access_token"] == TOKEN_A
    assert db.slots_used(conn) == 1
    assert not config.token_backup_path().exists()               # no token to back up: none was made
    assert outcomes(conn) == [("possible_same_login", None)]
    row = attempt(conn, body["attempt_id"])
    assert row["outcome"] == "possible_same_login" and row["accounts"] is None   # no snapshot on a question
    assert row["challenge_hash"] and row["challenge_expires_at"] and row["public_token_hash"] and row["evidence_hash"]
    assert row["owner"] is None                                   # a local app: no session to bind to
    # the provider may have counted the completed Link: the warning stays (worded as possible, never as a duplicate)
    assert db.blocked_duplicates(conn) == 1
    assert "Plaid may still have used a Trial slot" in get(app, "/")[1]
    assert "duplicate" not in get(app, "/")[1].lower()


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

    status, out = post(app, "/api/exchange", dict(body, **answer(asked)))

    assert status == 200, out
    assert out["item_id"] == "item_b"
    assert fake.paths().count(EXCHANGE) == 1
    assert item_row(conn, "item_b")["access_token"] == TOKEN_NEW
    assert REMOVE not in fake.paths()
    assert outcomes(conn) == [("possible_same_login", None), ("exchanged", "item_b")]
    # the confirmation settled that question: its Item counts the slot, so the warning no longer adds one
    first = attempt(conn, asked["attempt_id"])
    assert (first["settled_how"], first["accounts"]) == ("confirmed", None)
    assert db.blocked_duplicates(conn) == 0
    assert db.slots_used(conn) == 2


def test_connect_anyway_without_the_question_is_refused(conn, client, fake):
    seed_login(conn)
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    status, out = post(make_app(client), "/api/exchange", dict(payload(), confirm_overlap=True))
    assert status == 409 and out["code"] == "overlap_confirmation_invalid"
    assert EXCHANGE not in fake.paths()


def test_connect_anyway_with_another_questions_token_is_refused(conn, client, fake):
    seed_login(conn)
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    app = make_app(client)
    _, asked = post(app, "/api/exchange", payload())
    for wrong in ("not-the-token", "", None):
        status, out = post(app, "/api/exchange",
                           dict(payload(), confirm_overlap=True, attempt_id=asked["attempt_id"],
                                attempt_token=wrong))
        assert status == 409 and out["code"] == "overlap_confirmation_invalid", wrong
    assert EXCHANGE not in fake.paths()
    assert attempt(conn, asked["attempt_id"])["settled_how"] is None      # still open for the real answer


def test_connect_anyway_after_the_evidence_changed_is_refused(conn, client, fake):
    """The owner said yes to the accounts shown; a post that reports different accounts is not that answer."""
    seed_login(conn)
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    app = make_app(client)
    _, asked = post(app, "/api/exchange", payload())
    changed = payload(accounts=(("4444", "A New Card", "credit card"),))
    status, out = post(app, "/api/exchange", dict(changed, **answer(asked)))
    assert status == 409 and out["code"] == "overlap_confirmation_invalid"
    assert EXCHANGE not in fake.paths()


def test_a_confirmation_from_another_session_is_refused(conn, client, fake):
    seed_login(conn)
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    app = make_app(client)
    from hermes_finance import link
    with pytest.raises(link.LinkRefused) as asked:
        link.exchange(conn, client, payload()["public_token"], meta(), owner="session:one")
    assert asked.value.code == "possible_same_login"
    with pytest.raises(link.LinkRefused) as wrong:
        link.exchange(conn, client, payload()["public_token"], meta(), confirm_overlap=True,
                      attempt_id=asked.value.extra["attempt_id"],
                      attempt_token=asked.value.extra["attempt_token"], owner="session:two")
    assert wrong.value.code == "overlap_confirmation_invalid" and EXCHANGE not in fake.paths()
    ok = link.exchange(conn, client, payload()["public_token"], meta(), confirm_overlap=True,
                       attempt_id=asked.value.extra["attempt_id"],
                       attempt_token=asked.value.extra["attempt_token"], owner="session:one")
    assert ok["item_id"] == "item_b"


def test_a_declined_question_keeps_the_slot_warning(conn, client, fake):
    seed_login(conn)
    app = make_app(client)
    status, asked = post(app, "/api/exchange", payload())
    assert status == 409

    status, out = post(app, "/api/exchange/decline", {"attempt_id": asked["attempt_id"],
                                                      "attempt_token": asked["attempt_token"]})
    assert status == 200 and out["ok"]
    row = attempt(conn, asked["attempt_id"])
    assert (row["settled_how"], row["accounts"]) == ("declined", None)
    assert db.blocked_duplicates(conn) == 1                    # Plaid may have counted it: the warning stays
    assert EXCHANGE not in fake.paths()

    status, again = post(app, "/api/exchange", dict(payload(), **answer(asked)))
    assert status == 409 and again["code"] == "overlap_confirmation_invalid"   # one answer only
    assert EXCHANGE not in fake.paths()


def test_an_expired_question_is_refused_and_keeps_the_warning(conn, client, fake):
    seed_login(conn)
    app = make_app(client)
    _, asked = post(app, "/api/exchange", payload())
    with conn:
        conn.execute("UPDATE link_attempts SET challenge_expires_at='2000-01-01T00:00:00Z' WHERE id=?",
                     (asked["attempt_id"],))
    status, out = post(app, "/api/exchange", dict(payload(), **answer(asked)))
    assert status == 409 and out["code"] == "overlap_confirmation_expired"
    assert EXCHANGE not in fake.paths()

    post(app, "/api/exchange", payload(public_token="public-production-another-completion"))
    row = attempt(conn, asked["attempt_id"])
    assert (row["settled_how"], row["challenge_hash"], row["public_token_hash"], row["evidence_hash"]) == \
        ("expired", None, None, None)   # the question lapsed; its binding material goes with it
    assert db.blocked_duplicates(conn) == 2   # two different completed Links: one possible slot each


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
    fake.on("/item/get", {"item": {"item_id": "item_new", "institution_id": "ins_9", "products": ["transactions"]}})
    status, body = post(make_app(client), "/api/exchange", payload("ins_9", "Harbor"))
    assert status == 200, body
    assert REMOVE not in fake.paths()
    assert item_row(conn, "item_new")["institution_id"] == "ins_9"
    assert db.slots_used(conn) == 1


# --- Plaid's own evidence decides activation ---------------------------------------------------

def test_provider_accounts_that_overlap_keep_the_item_out_of_totals(conn, client, fake):
    """Link's browser metadata said nothing overlapped; Plaid's own accounts say one does. The owner is asked, and the
    stored Item does not sync into totals until the answer."""
    seed_login(conn, rows=(("acc_a", "Everyday Checking", "1234", "depository", "checking", 1000.0),))
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/accounts/get", {"accounts": [account(account_id="acc_b", name="Joint Checking", mask="1234",
                                                  subtype="checking", current=500.0)]})

    status, out = post(make_app(client), "/api/exchange", payload(accounts=(("2222", "New Checking", "checking"),)))

    assert status == 409 and out["code"] == "possible_same_login"
    assert out["pending_item_id"] == "item_b"
    assert out["overlapping"] == [{"name": "Joint Checking", "mask": "1234"}]
    item = item_row(conn, "item_b")
    assert (item["status"], item["access_token"], item["institution_id"]) == ("pending_verification", TOKEN_NEW, "ins_1")
    assert "/transactions/sync" not in fake.paths()             # stored, but not synced
    assert conn.execute("SELECT COUNT(*) FROM accounts WHERE item_id='item_b'").fetchone()[0] == 0
    assert insights.net_worth(conn, history=False)["assets"] == pytest.approx(1000.0)   # only the first login counts
    assert db.slots_used(conn) == 2                             # the exchanged Item does count a slot
    # an unresolved Item's credential stays in the pending journal only: the active journal may not restore it as
    # active until Check again activates it
    assert not config.token_backup_path().exists()
    assert [json.loads(line)["item_id"] for line in config.pending_token_path().read_text().splitlines()] == ["item_b"]

    # the owner's answer through verify: the same question, then active + synced
    fake.on("/transactions/sync", page(accounts=[account(account_id="acc_b", name="Joint Checking", mask="1234",
                                                         subtype="checking", current=500.0)]))
    status, done = post(make_app(client), "/api/exchange/verify",
                        {"item_id": "item_b", **answer(out)})
    assert status == 200, done
    assert done["item_id"] == "item_b" and done["sync_ok"]
    assert item_row(conn, "item_b")["status"] == "active"
    assert insights.net_worth(conn, history=False)["assets"] == pytest.approx(1500.0)
    pending_attempt = attempt(conn, out["attempt_id"])
    assert pending_attempt["settled_how"] == "confirmed" and pending_attempt["accounts"] is None
    assert db.blocked_duplicates(conn) == 0


def test_a_failed_provider_identity_keeps_the_item_pending_and_unnamed(conn, client, fake):
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/item/get", err("INTERNAL_SERVER_ERROR", "API_ERROR", 500))
    fake.on("/accounts/get", {"accounts": [account(account_id="acc_b", name="Checking", mask="2222",
                                                  subtype="checking")]})

    status, out = post(make_app(client), "/api/exchange",
                       payload("ins_9", "Harbor", accounts=(("2222", "Checking", "checking"),)))

    assert status == 202 and out["pending"] is True and out["code"] == "verification_pending"
    item = item_row(conn, "item_b")
    assert item["status"] == "pending_verification"
    assert item["institution_id"] is None    # the posted id is never promoted to identity
    assert "/transactions/sync" not in fake.paths()

    # verify again with Plaid answering: the provider id is stored and the Item joins the totals
    fake.on("/item/get", {"item": {"item_id": "item_b", "institution_id": "ins_real", "products": ["transactions"]}})
    status, done = post(make_app(client), "/api/exchange/verify", {"item_id": "item_b"})
    assert status == 200, done
    assert item_row(conn, "item_b")["institution_id"] == "ins_real"
    assert item_row(conn, "item_b")["status"] == "active"


def test_a_confirmation_only_covers_the_accounts_it_showed(conn, client, fake):
    """The browser hinted one overlapping account; Plaid reports another. That was not what the owner saw, so the
    stored Item waits again with a question built from Plaid's own evidence."""
    seed_login(conn, rows=(("acc_chk", "Everyday Checking", "1234", "depository", "checking", 1000.0),
                           ("acc_sav", "Savings", "9999", "depository", "savings", 500.0)))
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/accounts/get", {"accounts": [account(account_id="acc_b", name="Savings", mask="9999",
                                                  subtype="savings")]})
    app = make_app(client)
    body = payload(accounts=(("1234", "Everyday Checking", "checking"),))
    status, asked = post(app, "/api/exchange", body)
    assert status == 409 and asked["overlapping"] == [{"name": "Everyday Checking", "mask": "1234"}]

    status, out = post(app, "/api/exchange", dict(body, **answer(asked)))
    assert status == 409 and out["code"] == "possible_same_login"
    assert out["pending_item_id"] == "item_b"
    assert out["overlapping"] == [{"name": "Savings", "mask": "9999"}]
    assert fake.paths().count(EXCHANGE) == 1
    assert item_row(conn, "item_b")["status"] == "pending_verification"
    assert "/transactions/sync" not in fake.paths()
    # the original question was answered (the Item counts its slot), the provider question is what is open now
    assert attempt(conn, asked["attempt_id"])["settled_how"] == "confirmed"
    assert db.blocked_duplicates(conn) == 0

    fake.on("/transactions/sync", page(accounts=[account(account_id="acc_b", name="Savings", mask="9999",
                                                         subtype="savings")]))
    status, done = post(app, "/api/exchange/verify", {"item_id": "item_b", **answer(out)})
    assert status == 200, done
    assert item_row(conn, "item_b")["status"] == "active"


def test_verify_refuses_when_plaid_has_not_answered_yet(conn, client, fake):
    add_item(conn, "item_b", "ins_9", name="Harbor", token=TOKEN_NEW, status="pending_verification")
    fake.on("/item/get", err("INTERNAL_SERVER_ERROR", "API_ERROR", 500))
    status, out = post(make_app(client), "/api/exchange/verify", {"item_id": "item_b"})
    assert status == 409 and out["code"] == "verification_pending"
    assert "/transactions/sync" not in fake.paths()
    assert item_row(conn, "item_b")["status"] == "pending_verification"


def test_a_pending_item_is_not_synced_by_a_full_sync(conn, client, fake):
    add_item(conn, "item_b", "ins_9", name="Harbor", token=TOKEN_NEW, status="pending_verification")
    from hermes_finance import sync
    assert sync.sync_all(conn, client) == []
    assert "/transactions/sync" not in fake.paths()
    one = sync.sync_all(conn, client, "item_b")[0]
    assert one.ok is False and one.error_code == "VERIFICATION_PENDING"
    assert "/transactions/sync" not in fake.paths()


def test_a_declined_pending_item_stops_being_a_connection(conn, client, fake):
    """Cancel follows the 2026-12-02 decision: the row and the slot stay, the raw token goes from the database and
    from both recovery files, and Plaid is never called."""
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/accounts/get", {"accounts": [account(account_id="acc_b", name="Joint Checking", mask="1234")]})
    seed_login(conn)
    status, out = post(make_app(client), "/api/exchange", payload(accounts=(("2222", "New Checking", "checking"),)))
    assert status == 409 and out["pending_item_id"] == "item_b"
    status, done = post(make_app(client), "/api/exchange/decline",
                        {"item_id": "item_b", "attempt_id": out["attempt_id"], "attempt_token": out["attempt_token"]})
    assert status == 200 and done["ok"]
    item = item_row(conn, "item_b")
    assert item["removed_at"] and item["access_token"] == link.DECLINED_TOKEN
    assert conn.execute("SELECT COUNT(*) FROM items WHERE access_token=?", (TOKEN_NEW,)).fetchone()[0] == 0
    assert attempt(conn, out["attempt_id"])["settled_how"] == "declined"
    # no recovery record keeps it: not the pending journal, not the active one (and none is written for a pending Item)
    assert not config.token_backup_path().exists()
    assert not config.pending_token_path().read_text().strip()
    assert db.blocked_duplicates(conn) == 0   # the stored Item itself counts the slot, so the warning must not add one
    assert db.slots_used(conn) == 2
    assert insights.net_worth(conn, history=False)["assets"] == pytest.approx(1000.0)


def test_cancel_works_for_a_pending_item_with_no_live_question(conn, client, fake):
    """L1: an Item stored with incomplete evidence has no question to answer, and a lapsed question is not one either.
    The owner can still cancel it locally (by item_id, behind the owner-session gate): it is marked removed and its
    token deleted, with no Plaid call."""
    add_item(conn, "item_b", "ins_9", name="Harbor", token=TOKEN_NEW, status="pending_verification")
    status, done = post(make_app(client), "/api/exchange/decline", {"item_id": "item_b"})
    assert status == 200 and done["ok"]
    item = item_row(conn, "item_b")
    assert item["removed_at"] and item["access_token"] == link.DECLINED_TOKEN
    assert fake.paths() == []
    # an expired question does not block the local cancel either
    add_item(conn, "item_c", "ins_9", name="Harbor", token="access-production-cccc", status="pending_verification")
    with conn:
        stale_id = conn.execute(
            """INSERT INTO link_attempts (created_at, institution_id, institution_name, outcome, item_id,
                   challenge_hash, challenge_expires_at, public_token_hash, evidence_hash)
               VALUES (?, 'ins_9', 'Harbor', 'exchanged_pending', 'item_c', 'hash', '2000-01-01T00:00:00Z',
                       'public-hash', 'evidence-hash')""", (db.now(),)).lastrowid
    status, done = post(make_app(client), "/api/exchange/decline",
                        {"item_id": "item_c", "attempt_id": stale_id, "attempt_token": "stale-token"})
    assert status == 200 and done["ok"]
    assert item_row(conn, "item_c")["access_token"] == link.DECLINED_TOKEN


def test_cancel_refuses_another_items_question(conn, client, fake):
    """L2: a valid answer for question A may not mark pending Item B removed."""
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/accounts/get", {"accounts": [account(account_id="acc_b", name="Joint Checking", mask="1234")]})
    seed_login(conn)
    status, out = post(make_app(client), "/api/exchange", payload(accounts=(("2222", "New Checking", "checking"),)))
    assert status == 409 and out["pending_item_id"] == "item_b"
    add_item(conn, "item_c", "ins_9", name="Harbor", token="access-production-cccc", status="pending_verification")
    status, body = post(make_app(client), "/api/exchange/decline",
                        {"item_id": "item_c", "attempt_id": out["attempt_id"], "attempt_token": out["attempt_token"]})
    assert status == 409 and body["code"] == "decline_target_mismatch"
    assert item_row(conn, "item_c")["removed_at"] is None
    assert item_row(conn, "item_b")["removed_at"] is None


# --- the comparison data is bounded, hidden and expired ----------------------------------------

def test_the_comparison_snapshot_is_hidden_from_readonly_queries(conn, client, fake):
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/transactions/sync", err("INTERNAL_SERVER_ERROR", "API_ERROR", 500))   # no accounts: snapshot kept
    status, out = post(make_app(client), "/api/exchange", payload("ins_9", "Harbor"))
    assert status == 200 and out["sync_ok"] is False
    assert stored_accounts(conn) is not None
    ro = db.connect_readonly(config.db_path())
    try:
        row = ro.execute("SELECT outcome, accounts FROM link_attempts").fetchone()
        assert row["outcome"] == "exchanged" and row["accounts"] is None
    finally:
        ro.close()


def test_metadata_masks_are_kept_to_a_short_display_suffix():
    """Link's metadata is bounded before it is compared or stored: an 8-character alphanumeric mask, a 40-character
    subtype, no ids."""
    from hermes_finance import link
    long_mask = "12-34" + "9" * 200
    long_subtype = "s" * 500
    (snap,) = link.link_accounts([{"id": "link_acc_0", "account_id": "acc_chk", "mask": long_mask, "name": "Checking",
                                   "subtype": long_subtype}])
    assert snap == {"name": "Checking", "mask": "12349999", "subtype": "s" * 40}
    assert link.link_accounts([{"mask": "", "name": "No mask"}]) == []       # nothing to compare
    assert link.link_accounts([{"mask": "1234", "name": "x" * 300}])[0]["name"] == "x" * 120


def test_the_comparison_snapshot_is_bounded_before_it_is_stored(conn, client, fake):
    """The attempt row's snapshot is the provider's accounts, also bounded (never raw Link metadata)."""
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/accounts/get", {"accounts": [account(account_id="acc_b", name="N" * 300, mask="2222")]})
    fake.on("/transactions/sync", err("INTERNAL_SERVER_ERROR", "API_ERROR", 500))
    status, out = post(make_app(client), "/api/exchange",
                       payload("ins_9", "Harbor", accounts=(("9999", "Other", "checking"),)))
    assert status == 200, out
    assert stored_accounts(conn) == [{"name": "N" * 120, "mask": "2222", "subtype": "checking"}]


def test_the_comparison_snapshot_is_dropped_after_its_lifetime(conn, client, fake):
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/transactions/sync", err("INTERNAL_SERVER_ERROR", "API_ERROR", 500))
    post(make_app(client), "/api/exchange", payload("ins_9", "Harbor"))
    assert stored_accounts(conn) is not None
    with conn:
        conn.execute("UPDATE link_attempts SET created_at='2000-01-01T00:00:00Z' WHERE accounts IS NOT NULL")
    fake.on(EXCHANGE, {"access_token": "access-production-second", "item_id": "item_c"})
    post(make_app(client), "/api/exchange", payload("ins_8", "Second Bank"))
    assert stored_accounts(conn, "item_b") is None                # expired: the slot row stays, the labels go
    assert conn.execute("SELECT COUNT(*) FROM link_attempts WHERE item_id='item_b'").fetchone()[0] == 1


# --- a first sync that stored no accounts is still compared with what Link reported ------------

def failing_first_sync(fake, item_id="item_b"):
    """The Item is stored, but its first sync delivers no accounts (transactions fail fatally): the accounts table has
    nothing to compare the next link with, so the attempt row's copy is what must catch it."""
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": item_id})
    fake.on("/transactions/sync", err("INTERNAL_SERVER_ERROR", "API_ERROR", 500))


def test_a_pending_item_is_reported_as_waiting_not_as_a_problem(conn, client, fake):
    add_item(conn, "item_b", "ins_9", name="Harbor", token=TOKEN_NEW, status="pending_verification")
    got = [a for a in insights.alerts(conn, "2026-09") if a["kind"] == "connection"]
    assert [(a["level"], a["error_code"], "waiting for Plaid" in a["message"]) for a in got] == \
        [("warn", "VERIFICATION_PENDING", True)]
    text = report.status_text(report.status(conn))
    assert "[pending verification] Harbor" in text and "not in totals until Plaid confirms" in text


def test_a_relink_after_a_failed_first_sync_is_caught_by_the_stored_accounts(conn, client, fake):
    failing_first_sync(fake)
    app = make_app(client)

    status, out = post(app, "/api/exchange", payload())
    assert status == 200 and out["sync_ok"] is False
    assert conn.execute("SELECT COUNT(*) FROM accounts WHERE item_id='item_b'").fetchone()[0] == 0
    assert stored_accounts(conn) == [{"name": "Checking", "mask": "1234", "subtype": "checking"}]

    # the same login again, before the first one ever stored an account: the attempt row catches it
    fake.on(EXCHANGE, {"access_token": "access-production-second", "item_id": "item_c"})
    status, body = post(app, "/api/exchange", payload(public_token="public-production-second-completion"))
    assert status == 409 and body["code"] == "possible_same_login"
    assert body["connection_label"] == "Nova"
    assert fake.paths().count(EXCHANGE) == 1
    assert item_row(conn, "item_c") is None


def test_two_overlapping_completions_are_both_compared(conn, client, fake):
    """Two tabs, both finishing before either sync stored an account (the second asks, then its confirm is stored)."""
    failing_first_sync(fake)
    app = make_app(client)

    assert post(app, "/api/exchange", payload())[0] == 200
    status, asked = post(app, "/api/exchange", payload(public_token="public-production-second-completion"))
    assert status == 409
    fake.on(EXCHANGE, {"access_token": "access-production-second", "item_id": "item_c"})
    status, out = post(app, "/api/exchange",
                       dict(payload(public_token="public-production-second-completion"), **answer(asked)))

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
