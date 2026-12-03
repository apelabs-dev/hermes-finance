"""Issue #41, round 4: a pending Item's credential, its slot and its question, counted honestly.

The review of a6e3f00 found five things: a pending Item could be activated by Reconnect/update mode without the check
that keeps it out of totals (security M1); its credential entered the active recovery journal before it was active, a
Cancel kept a recoverable copy, and a failed journal write did not stop the flow (M2/L5); the possible-slot count
could be inflated by repeated submissions, declines and retries (Major 4); Check again had no demo guard (Major 5); a
Cancel could target a wrong Item or silently fail (L1/L2), and the question's binding material was not fully hidden
from a backup (L3).

Every test here fails on a6e3f00 (the base of round 4): the behaviours do not exist there.
"""

from __future__ import annotations

import json

import pytest

from conftest import TOKEN_A, TOKEN_NEW, account, add_item, item_row, page
from hermes_finance import backup, config, db, insights, link, prefs, report
from hermes_finance.plaid import PlaidClient
from hermes_finance.sync import upsert_accounts
from hermes_finance.web import App

EXCHANGE = "/item/public_token/exchange"
HOST = {"Host": "127.0.0.1:8765", "Content-Type": "application/json"}


def make_app(client):
    return App(config.db_path(), lambda: client, "127.0.0.1", 8765)


def post(app, path, body):
    status, ctype, out = app.handle("POST", path, HOST, json.dumps(body).encode())
    return status, json.loads(out)


def meta(accounts=(("1234", "Everyday Checking", "checking"),), institution_id="ins_1", name="Nova"):
    return {"institution": {"institution_id": institution_id, "name": name},
            "accounts": [{"id": f"link_acc_{i}", "mask": mask, "name": acct, "subtype": subtype}
                         for i, (mask, acct, subtype) in enumerate(accounts)]}


def payload(accounts=(("1234", "Everyday Checking", "checking"),), public_token="public-production-11111111-2222-3333-4444-555555555555",
            confirm=False, attempt_id=None, attempt_token=None, institution_id="ins_1", name="Nova"):
    out = {"public_token": public_token, "metadata": meta(accounts, institution_id, name)}
    if confirm:
        out["confirm_overlap"] = True
    if attempt_id is not None:
        out["attempt_id"] = attempt_id
    if attempt_token is not None:
        out["attempt_token"] = attempt_token
    return out


def answer(asked, **extra):
    return {"confirm_overlap": True, "attempt_id": asked["attempt_id"], "attempt_token": asked["attempt_token"], **extra}


def seed_login(conn, item_id="item_a", institution_id="ins_1", name="Nova", token=TOKEN_A,
               rows=(("acc_chk", "Everyday Checking", "1234", "depository", "checking", 1000.0),)):
    add_item(conn, item_id, institution_id, name=name, token=token)
    with conn:
        upsert_accounts(conn, item_id, [account(account_id=aid, name=acct, mask=mask, type_=typ, subtype=subtype,
                                                current=current)
                                        for aid, acct, mask, typ, subtype, current in rows])


def attempt(conn, attempt_id):
    return conn.execute("SELECT * FROM link_attempts WHERE id=?", (attempt_id,)).fetchone()


def journal(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


# --- Major 4: one completed Link is one possible slot, however often it is submitted or answered ----------------

def test_a_repeated_submission_of_one_completion_counts_one_possible_slot(conn, client, fake):
    seed_login(conn)
    app = make_app(client)
    _, first = post(app, "/api/exchange", payload())
    _, again = post(app, "/api/exchange", payload())     # the page retries the very same Link result
    assert again["code"] == "possible_same_login" and again["attempt_id"] == first["attempt_id"]
    assert conn.execute("SELECT COUNT(*) FROM link_attempts").fetchone()[0] == 1
    assert db.blocked_duplicates(conn) == 1
    assert EXCHANGE not in fake.paths()                  # still nothing exchanged


def test_a_declined_question_stays_one_possible_slot_when_the_completion_is_retried(conn, client, fake):
    seed_login(conn)
    app = make_app(client)
    _, asked = post(app, "/api/exchange", payload())
    assert post(app, "/api/exchange/decline",
                {"attempt_id": asked["attempt_id"], "attempt_token": asked["attempt_token"]})[0] == 200
    assert db.blocked_duplicates(conn) == 1              # declined: Plaid may still have counted it
    _, again = post(app, "/api/exchange", payload())     # the same completion, submitted again
    assert again["code"] == "possible_same_login"
    assert db.blocked_duplicates(conn) == 1              # reopened, never added
    assert conn.execute("SELECT COUNT(*) FROM link_attempts").fetchone()[0] == 1
    assert EXCHANGE not in fake.paths()


def test_a_confirmation_counts_the_item_not_the_question(conn, client, fake):
    seed_login(conn)
    app = make_app(client)
    _, asked = post(app, "/api/exchange", payload())
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    status, out = post(app, "/api/exchange", dict(payload(), **answer(asked)))
    assert status == 200, out
    # the Item counts one slot; the settled (confirmed) question must not add a second possible-slot count
    assert db.slots_used(conn) == 2 and db.blocked_duplicates(conn) == 0
    assert report.status(conn)["blocked_duplicate_links"] == 0


def test_one_account_without_a_mask_keeps_the_item_pending(conn, client, fake):
    """Minor 3: a mask-less provider account could be the one an existing login already has. No comparison can rule
    that out, so the Item is stored but stays out of totals (never activated on partial evidence)."""
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/accounts/get", {"accounts": [account(account_id="acc_b", name="Savings", mask="9999", subtype="savings"),
                                           account(account_id="acc_c", name="Brokerage", mask=None, type_="investment",
                                                   subtype="brokerage")]})
    seed_login(conn)
    status, out = post(make_app(client), "/api/exchange", payload(accounts=(("9999", "Savings", "savings"),)))
    assert status == 202 and out["pending"] is True and out["item_id"] == "item_b"
    assert item_row(conn, "item_b")["status"] == "pending_verification"
    assert db.blocked_duplicates(conn) == 0
    # Check again cannot activate it either: the evidence still cannot exclude an overlap
    status, body = post(make_app(client), "/api/exchange/verify", {"item_id": "item_b"})
    assert status == 409 and body["code"] == "verification_pending"
    assert item_row(conn, "item_b")["status"] == "pending_verification"
    assert insights.net_worth(conn, history=False)["assets"] == pytest.approx(1000.0)


def test_a_second_completion_with_the_same_public_token_cannot_be_exchanged_twice(conn, client, fake):
    """A completion is bound to its one exchange: a page that re-posts it after it was stored changes nothing."""
    seed_login(conn)
    app = make_app(client)
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/accounts/get", {"accounts": [account(account_id="acc_b", name="Savings", mask="9999", subtype="savings")]})
    fake.on("/transactions/sync", page(accounts=[account(account_id="acc_b", name="Savings", mask="9999",
                                                         subtype="savings")]))
    status, out = post(app, "/api/exchange", payload(accounts=(("9999", "Savings", "savings"),)))
    assert status == 200, out
    status, body = post(app, "/api/exchange", dict(payload(accounts=(("7777", "Other", "checking"),)),
                                                   confirm=True, attempt_id=999, attempt_token="whatever"))
    assert status == 409 and body["code"] in ("overlap_confirmation_invalid", "link_completion_used")
    assert fake.paths().count(EXCHANGE) == 1
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 2


# --- Major 2 / M2 / L5: the credential of a pending Item ------------------------------------------------

def test_a_pending_items_token_never_enters_the_active_journal(conn, client, fake):
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/accounts/get", {"accounts": [account(account_id="acc_b", name="Everyday Checking", mask="1234")]})
    seed_login(conn)
    status, out = post(make_app(client), "/api/exchange", payload(accounts=(("2222", "Second Login", "checking"),)))
    assert status == 409 and out["pending_item_id"] == "item_b"
    assert not config.token_backup_path().exists()       # not active yet: no active recovery record
    assert [r["item_id"] for r in journal(config.pending_token_path())] == ["item_b"]
    assert journal(config.pending_token_path())[0]["access_token"] == TOKEN_NEW


def test_check_again_moves_the_token_into_the_active_journal(conn, client, fake):
    add_item(conn, "item_b", "ins_1", name="Nova", token=TOKEN_NEW, status="pending_verification")
    fake.on("/item/get", {"item": {"item_id": "item_b", "institution_id": "ins_1"}})
    fake.on("/accounts/get", {"accounts": [account(account_id="acc_b", name="Savings", mask="9999",
                                                    subtype="savings")]})
    fake.on("/transactions/sync", page(accounts=[account(account_id="acc_b", name="Savings", mask="9999",
                                                         subtype="savings")]))
    with conn:   # the pending journal line of that Item, as the interrupted exchange left it
        link.backup_pending_token({"item_id": "item_b", "access_token": TOKEN_NEW, "institution_name": "Nova",
                                   "created_at": db.now()})
    status, out = post(make_app(client), "/api/exchange/verify", {"item_id": "item_b"})
    assert status == 200, out
    assert [r["item_id"] for r in journal(config.token_backup_path())] == ["item_b"]
    assert journal(config.token_backup_path())[0]["access_token"] == TOKEN_NEW
    assert journal(config.pending_token_path()) == []    # activation moved it, and only after the active record


def test_a_failed_pending_journal_write_stops_before_the_next_provider_call(conn, client, fake, monkeypatch):
    """The token must never be left only in memory: no journal record, no further Plaid call, nothing stored."""
    seed_login(conn)

    def boom(record):
        raise OSError("disk full")
    monkeypatch.setattr(link, "backup_pending_token", boom)
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    status, out = post(make_app(client), "/api/exchange", payload(accounts=(("9999", "Savings", "savings"),)))
    assert status == 500 and out["code"] == "token_journal_failed"
    assert fake.paths() == [EXCHANGE]                    # nothing after the exchange, not even /item/get
    assert item_row(conn, "item_b") is None and conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1
    assert not config.token_backup_path().exists()


def test_a_crash_after_the_exchange_leaves_the_pending_line_the_sweep_keeps(conn):
    """Interrupted between the exchange and the Item insert: the pending line is the only copy, so it stays."""
    link.backup_pending_token({"item_id": "item_b", "access_token": TOKEN_NEW, "institution_name": "Nova",
                               "created_at": db.now()})
    link.sweep_pending_journal(conn)
    assert [r["item_id"] for r in journal(config.pending_token_path())] == ["item_b"]


def test_a_crash_after_the_insert_is_repaired_by_the_sweep(conn):
    """Interrupted after the Item row was committed but before the journals were swapped: the sweep writes the active
    record first and only then drops the pending line."""
    add_item(conn, "item_b", "ins_1", name="Nova", token=TOKEN_NEW)          # active, as the insert left it
    link.backup_pending_token({"item_id": "item_b", "access_token": TOKEN_NEW, "institution_name": "Nova",
                               "created_at": db.now()})
    link.sweep_pending_journal(conn)
    assert [r["item_id"] for r in journal(config.token_backup_path())] == ["item_b"]
    assert journal(config.pending_token_path()) == []


def test_the_sweep_keeps_a_pending_items_line_and_drops_a_removed_ones(conn):
    add_item(conn, "item_b", "ins_1", name="Nova", token=TOKEN_NEW, status="pending_verification")
    add_item(conn, "item_c", "ins_1", name="Nova", token="access-production-cccc", status="pending_verification")
    with conn:
        conn.execute("UPDATE items SET removed_at=? WHERE item_id='item_c'", (db.now(),))
    for item_id, token in (("item_b", TOKEN_NEW), ("item_c", "access-production-cccc")):
        link.backup_pending_token({"item_id": item_id, "access_token": token, "institution_name": "Nova",
                                   "created_at": db.now()})
    link.sweep_pending_journal(conn)
    assert [r["item_id"] for r in journal(config.pending_token_path())] == ["item_b"]
    assert not config.token_backup_path().exists()


def test_a_declined_item_cannot_be_recovered_as_active_from_any_journal(conn, client, fake):
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    fake.on("/accounts/get", {"accounts": [account(account_id="acc_b", name="Everyday Checking", mask="1234")]})
    seed_login(conn)
    app = make_app(client)
    status, out = post(app, "/api/exchange", payload(accounts=(("2222", "Second Login", "checking"),)))
    assert status == 409 and out["pending_item_id"] == "item_b"
    assert post(app, "/api/exchange/decline",
                {"item_id": "item_b", "attempt_id": out["attempt_id"], "attempt_token": out["attempt_token"]})[0] == 200
    # nothing a restore could pick up: no line in either journal, and the DB row holds a marker, not the credential
    assert journal(config.pending_token_path()) == []
    assert journal(config.token_backup_path()) == []
    assert item_row(conn, "item_b")["access_token"] == link.DECLINED_TOKEN
    link.sweep_pending_journal(conn)
    assert journal(config.token_backup_path()) == []
    assert item_row(conn, "item_b")["access_token"] != TOKEN_NEW


# --- Major 2 / security M1: no path from a pending Item into an active one without the check ----------------

def test_a_pending_item_cannot_be_reconnected_or_update_linked(conn, client, fake):
    add_item(conn, "item_b", "ins_1", name="Nova", token=TOKEN_NEW, status="pending_verification")
    app = make_app(client)
    status, body = post(app, "/api/reconnected", {"item_id": "item_b"})
    assert status == 409 and body["code"] == "verification_pending"
    status, body = post(app, "/api/link_token/update", {"item_id": "item_b"})
    assert status == 409 and body["code"] == "verification_pending"
    assert fake.paths() == []                            # neither an update token nor a sync was asked for
    assert item_row(conn, "item_b")["status"] == "pending_verification"

    # an ordinary Reconnect of an active Item is untouched
    seed_login(conn)
    fake.on("/link/token/create", {"link_token": "link-production-abc", "expiration": "2026-12-02T20:00:00Z"})
    status, out = post(app, "/api/link_token/update", {"item_id": "item_a"})
    assert status == 200 and out["link_token"] == "link-production-abc"


def test_a_pending_item_stays_out_of_totals_after_a_reconnect_attempt(conn, client, fake):
    from hermes_finance import sync
    add_item(conn, "item_b", "ins_1", name="Nova", token=TOKEN_NEW, status="pending_verification")
    post(make_app(client), "/api/reconnected", {"item_id": "item_b"})
    assert sync.sync_all(conn, client) == []             # the only Item is pending: nothing to sync
    assert "/transactions/sync" not in fake.paths()
    assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0
    assert insights.net_worth(conn, history=False)["assets"] == pytest.approx(0.0)
    assert item_row(conn, "item_b")["status"] == "pending_verification"


# --- Major 5: Check again obeys the demo-mode guard before any provider I/O --------------------------------

def test_check_again_refuses_a_production_client_in_demo_mode(conn, client, fake):
    prefs.save(conn, {"plaid.demo": True}, allowed=["plaid.demo"])
    add_item(conn, "item_p", "ins_1", name="Nova", token=TOKEN_NEW, status="pending_verification")
    with pytest.raises(link.LinkRefused) as refused:
        link.verify(conn, client, "item_p")
    assert refused.value.status == 409 and "Demo mode only uses Plaid Sandbox" in str(refused.value)
    assert fake.calls == []
    assert item_row(conn, "item_p")["status"] == "pending_verification"


def test_check_again_reaches_a_sandbox_client_in_demo_mode(conn):
    """The same guard lets Sandbox through: the call is made (here it lands on the question, not on a refusal)."""
    from hermes_finance.config import Settings
    seed_login(conn)
    add_item(conn, "item_p", "ins_1", name="Nova", token=TOKEN_NEW, status="pending_verification")
    prefs.save(conn, {"plaid.demo": True}, allowed=["plaid.demo"])
    seen = []

    def transport(url, data, headers, timeout):
        assert url.startswith("https://sandbox.plaid.com/")
        seen.append(url)
        path = url.split("sandbox.plaid.com")[1]
        body = {"/item/get": {"item": {"item_id": "item_p", "institution_id": "ins_1"}},
                "/accounts/get": {"accounts": [account(account_id="acc_p", name="Everyday Checking", mask="1234")]}}
        return 200, json.dumps(body[path]).encode()
    sandbox = PlaidClient(Settings(client_id="client", secret="secret", env="sandbox"), transport=transport)
    with pytest.raises(link.LinkRefused) as refused:
        link.verify(conn, sandbox, "item_p")
    assert refused.value.code == "possible_same_login"   # past the guard: Plaid's evidence asked the question
    assert seen and all("sandbox.plaid.com" in url for url in seen)


# --- L3: the question's binding material is hidden, stripped from a backup and cleared when settled ---------

def test_the_question_binding_material_is_hidden_from_read_only_queries():
    for column in ("owner", "challenge_hash", "public_token_hash", "evidence_hash", "completion"):
        assert ("link_attempts", column) in db.HIDDEN_COLUMNS, column


def test_a_backup_carries_slot_history_but_no_question_binding_material(conn, client, fake, tmp_path):
    seed_login(conn)
    fake.on("/link/token/create", {"link_token": "link-production-abc"})
    status, _ = post(make_app(client), "/api/exchange", payload())   # asks: rows now hold owner?/hashes + completion
    assert status == 409
    row = conn.execute("SELECT * FROM link_attempts").fetchone()
    assert row["challenge_hash"] and row["public_token_hash"] and row["evidence_hash"] and row["completion"]
    dest = backup.make_backup(conn, tmp_path / "b.db")
    out = __import__("sqlite3").connect(dest)
    out.row_factory = __import__("sqlite3").Row
    got = out.execute("SELECT * FROM link_attempts").fetchall()
    assert len(got) == 1 and got[0]["outcome"] == "possible_same_login"
    assert (got[0]["owner"], got[0]["challenge_hash"], got[0]["public_token_hash"], got[0]["evidence_hash"],
            got[0]["accounts"]) == (None,) * 5
    assert got[0]["completion"] == row["completion"]      # slot history stays: one Link, one possible slot
    out.close()


def test_settling_a_question_keeps_no_binding_material(conn, client, fake):
    seed_login(conn)
    app = make_app(client)
    _, asked = post(app, "/api/exchange", payload())
    assert attempt(conn, asked["attempt_id"])["evidence_hash"]
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": "item_b"})
    assert post(app, "/api/exchange", dict(payload(), **answer(asked)))[0] == 200
    row = attempt(conn, asked["attempt_id"])
    assert row["settled_how"] == "confirmed"
    assert (row["owner"], row["challenge_hash"], row["public_token_hash"], row["evidence_hash"],
            row["accounts"]) == (None, None, None, None, None)
    assert row["completion"]                              # slot history stays


def test_a_refused_question_never_stores_the_owner_or_the_token_hash(conn, client, fake):
    """The binding columns only exist while the question is open: a rejected completion keeps none of them."""
    seed_login(conn)
    status, out = post(make_app(client), "/api/exchange", payload(accounts=(("1234", "Everyday Checking", "checking"),),
                                                                  institution_id=None))
    assert status == 400
    row = conn.execute("SELECT * FROM link_attempts").fetchone()
    assert row is not None and row["outcome"] == "rejected"
    assert (row["challenge_hash"], row["public_token_hash"], row["evidence_hash"], row["owner"]) == (None,) * 4
    assert row["completion"]                              # the completion key is kept: the Link was completed
