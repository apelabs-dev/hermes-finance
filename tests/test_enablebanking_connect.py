"""Enable Banking in the dashboard (issue #61): connect, renew and disconnect through the HTTP routes, on both return
paths (the local listener and a pasted address), and what a wrong, reused, expired or foreign address does: nothing.

Everything is fake: `eb.request` answers from Bank below, the listener takes a free port, and logos are drawn here.
"""

from __future__ import annotations

import http.client
import io
import json
import logging
import re
import socket
import struct
import threading
import time
import zlib
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

import pytest

from hermes_finance import api, config, cronpipe, db, ebconnect, link, logos, reads, syncnow, tooldefs, visibility
from hermes_finance import enablebanking as eb
from hermes_finance.web import App
from agent_tools import run_cli
from pngtools import SIG, chunk, decode_png, logo_png, make_png, pixel
from test_auth_task18 import cookie_of, csrf_of, enroll, sign_in
from test_tools_task17 import READ_CALLS

LOCAL = {"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765", "Content-Type": "application/json"}
TODAY = date(2026, 12, 21)
CODE = "code-SENTINEL-51d2"
BRAND = "https://enablebanking.com/brands/ES/Example/"
PNG = logo_png(64)


class Bank:
    """Enable Banking's API, as eb.request sees it."""

    def __init__(self):
        self.calls, self.name, self.hashes = [], "Example Bank", ["one", "two"]
        self.session_ids, self.state, self.delete_fails, self.sessions_answer = [], None, False, None
        self.hold, self.currency = None, "EUR"
        self.closed, self.close_takes = [], 0        # the sessions whose DELETE was answered, and how long that takes

    def __call__(self, path, *, body=None, query=None, method=None):
        self.calls.append((method or ("POST" if body else "GET"), path))
        if path == "/application":
            return {"countries": ["FI", "ES", "bad", None]}
        if path == "/aspsps":
            return {"aspsps": [
                {"name": n, "country": query["country"], "logo": logo, "maximum_consent_validity": 86400 * 90}
                for n, logo in (("Second Bank", "https://logos.example/x.png"), ("Example Bank", BRAND), ("No Logo Bank", None),
                                ("Twice", None), ("Twice", None))]}
        if path == "/auth":
            if self.hold:
                self.hold.wait(5)
            assert body["access"].keys() == {"valid_until"} and body["psu_type"] == "personal"
            assert body["redirect_url"] == eb.REDIRECT
            self.state = body["state"]
            return {"url": "https://auth.enablebanking.com/ais/start?sessionid=x"}
        if path == "/sessions":
            assert body == {"code": CODE}
            if self.sessions_answer is not None:
                if isinstance(self.sessions_answer, Exception):
                    raise self.sessions_answer
                return self.sessions_answer
            self.session_ids.append(str(uuid4()))
            return {"session_id": self.session_ids[-1], "psu_type": "personal",
                    "aspsp": {"name": self.name, "country": "ES"}, "access": {"valid_until": "2099-06-14T00:00:00Z"},
                    "accounts": [{"identification_hash": h, "uid": str(uuid4()), "product": f"Account {h}",
                                  "currency": self.currency, "cash_account_type": "CACC"} for h in self.hashes]}
        if method == "DELETE":
            time.sleep(self.close_takes)
            if self.delete_fails:
                raise eb.Error("Enable Banking could not be reached.")
            self.closed.append(path.rsplit("/", 1)[1])
            return None
        raise AssertionError(path)

    def deleted(self):
        return [p.rsplit("/", 1)[1] for m, p in self.calls if m == "DELETE"]


@pytest.fixture
def bank(monkeypatch):
    b = Bank()
    monkeypatch.setattr(eb, "request", b)
    monkeypatch.delenv("HERMES_ENABLEBANKING", raising=False)
    monkeypatch.setattr(logos, "http_get", lambda url: logos.Response(200, "image/png", PNG, url))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(eb, "REDIRECT", f"http://127.0.0.1:{port}/enablebanking/callback")
    return b


@pytest.fixture
def app(conn, bank):
    a = App(config.db_path(), lambda: None, "127.0.0.1", 8765)
    yield a
    live = a.enablebanking.current()
    if live is not None:
        a.enablebanking.cancel(live.id)
    if a.enablebanking._listener is not None:
        a.enablebanking._listener.join(5)
        assert not a.enablebanking._listener.is_alive(), "a stuck listener"


def call(app, method, path, body=None, headers=LOCAL):
    status, ctype, out, _ = app.respond(method, "/api/enablebanking" + path, headers,
                                        b"" if body is None else json.dumps(body).encode(), None)
    return status, json.loads(out) if ctype.startswith("application/json") else out


def connect(app, name="Example Bank", headers=LOCAL):
    status, out = call(app, "POST", "/connect", {"country": "ES", "bank": name}, headers)
    assert status == 200, out
    return out["attempt"]


def address(bank, **change):
    return eb.REDIRECT + "?" + urlencode({"state": bank.state, "code": CODE, **change})


def paste(app, attempt, url, headers=LOCAL):
    return call(app, "POST", "/finish", {"attempt": attempt["id"], "url": url}, headers)


def visit(path, host=None):
    netloc = urlsplit(eb.REDIRECT).netloc
    c = http.client.HTTPConnection(netloc, timeout=5)
    try:
        c.request("GET", path, headers={"Host": host} if host else {})
        r = c.getresponse()
        return r.status, r.read().decode(), dict(r.getheaders())
    finally:
        c.close()


def wait_for(app, attempt, *statuses):
    for _ in range(200):
        status, out = call(app, "GET", f"/attempt?id={attempt['id']}")
        if status == 200 and out["attempt"]["status"] in statuses:
            return out["attempt"]
        time.sleep(.02)
    raise AssertionError(out)


def rows(conn, sql, *args):
    return [tuple(r) for r in conn.execute(sql, args)]


def port_is_closed():
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", urlsplit(eb.REDIRECT).port)) != 0


def nothing_connected(conn):
    return rows(conn, "SELECT COUNT(*) FROM items") == rows(conn, "SELECT COUNT(*) FROM ais_sessions") == [(0,)]


# --- the list ---------------------------------------------------------------------------------------------------------

def test_countries_and_banks(app):
    assert call(app, "GET", "/countries") == (200, {"countries": ["ES", "FI"]})
    status, out = call(app, "GET", "/banks?country=ES")
    assert status == 200 and [(b["name"], b["logo"]) for b in out["banks"]] == [
        ("Example Bank", True), ("No Logo Bank", False), ("Second Bank", False)]     # a name listed twice can't be started
    assert "logos.example" not in json.dumps(out) and "enablebanking.com" not in json.dumps(out)
    for bad in ("", "es", "ESP", "E1", "../"):
        assert call(app, "GET", f"/banks?country={bad}")[0] == 400


def test_setup_state_names_what_is_missing_and_never_a_value(app, monkeypatch, tmp_path):
    keyfile = tmp_path / "SENTINEL-key.pem"
    monkeypatch.setenv("HERMES_ENABLEBANKING", "off")
    assert call(app, "GET", "")[1]["state"] == "off"
    monkeypatch.delenv("HERMES_ENABLEBANKING")
    monkeypatch.delenv("ENABLE_BANKING_APP_ID", raising=False)
    status, out = call(app, "GET", "")
    assert status == 200 and out["state"] == "keys" and "ENABLE_BANKING_APP_ID" in out["missing"]
    monkeypatch.setenv("ENABLE_BANKING_APP_ID", "SENTINEL-app")
    monkeypatch.setenv("ENABLE_BANKING_KEY_FILE", str(keyfile))
    status, out = call(app, "GET", "")
    assert status == 200 and out["state"] == "key_file" and "SENTINEL" not in json.dumps(out)


# --- connect, both ways back ------------------------------------------------------------------------------------------

def test_a_pasted_address_connects(app, bank, conn):
    call(app, "GET", "/banks?country=ES")
    attempt = connect(app)
    assert attempt["status"] == "waiting" and attempt["listening"] and attempt["expires_at"]
    status, out = paste(app, attempt, f"  {address(bank)}\n")
    assert status == 200 and out["attempt"]["status"] == "done" and out["attempt"]["accounts"] == 2
    item = out["attempt"]["item_id"]
    assert rows(conn, "SELECT session_id,country,closed_at FROM ais_sessions WHERE item_id=?", item) == [
        (bank.session_ids[0], "ES", None)]
    accounts = api.accounts(conn, {}, TODAY)
    row = next(i for i in accounts["items"] if i["item_id"] == item)
    assert row["consent_until"] == "2099-06-14T00:00:00Z" and row["closes_at_bank"] is True
    assert bank.session_ids[0] not in json.dumps(accounts)
    app.enablebanking._listener.join(5)
    assert port_is_closed()


def test_connecting_asks_no_resolver_about_this_computer(app, bank, monkeypatch):
    """HTTPServer's own server_bind looks 127.0.0.1 up in reverse DNS. Where nothing answers that, as on the Nightly's
    Mac, the answer to Connect waited for it: the sheet said "Opening the bank…" for more than 8 s (51265195764)."""
    asked = []
    monkeypatch.setattr(socket, "getfqdn", lambda *a: asked.append(a) or "localhost")
    assert connect(app)["listening"] and asked == []


def test_the_local_listener_connects_by_itself(app, bank, conn):
    attempt = connect(app)
    path = urlsplit(address(bank))
    status, text, headers = visit(f"{path.path}?{path.query}")
    assert status == 200 and "close this tab" in text and CODE not in text and bank.state not in text
    assert headers["Cache-Control"] == "no-store" and headers["Referrer-Policy"] == "no-referrer"
    assert wait_for(app, attempt, "done")["accounts"] == 2
    assert rows(conn, "SELECT institution_name,status,provider FROM items") == [("Example Bank", "active", "enablebanking")]
    app.enablebanking._listener.join(5)
    assert port_is_closed()


def test_a_wrong_address_changes_nothing_and_the_attempt_keeps_waiting(app, bank, conn):
    attempt = connect(app)
    good = address(bank)
    port = urlsplit(eb.REDIRECT).port
    for url in (good.replace("127.0.0.1", "localhost"), good.replace("http:", "https:"), good.replace(str(port), "80"),
                good.replace("/callback", "/callback/"), good.replace("127.0.0.1", "example.org"),
                good.replace("http://", "http://x@"), address(bank, state="guess"), good + "&state=again", good + "&code=again",
                eb.REDIRECT + "?code=" + CODE, "hello", good + "#frag", "x" * 5000):
        status, out = paste(app, attempt, url)
        assert (status, out["code"]) == (400, "wrong"), url
        assert out["error"].startswith("That's a different page.") and CODE not in json.dumps(out)
    status, out = paste(app, attempt, " ")
    assert (status, out["code"], out["field"]) == (400, "empty", "url")
    part = urlsplit(good)
    for path, host in (("/", None), (f"/other?{part.query}", None), (f"{part.path}?state=guess&code={CODE}", None),
                       (f"{part.path}?{part.query}", "evil.example"), (f"{part.path}?{part.query}", f"localhost:{port}")):
        assert visit(path, host)[0] == 400
    assert ("POST", "/sessions") not in bank.calls and nothing_connected(conn)
    assert call(app, "GET", f"/attempt?id={attempt['id']}")[1]["attempt"]["status"] == "waiting"
    assert paste(app, attempt, good)[0] == 200


def test_an_address_works_once_whichever_way_it_came(app, bank, conn):
    attempt = connect(app)
    good = address(bank)
    assert paste(app, attempt, good)[0] == 200
    status, out = paste(app, attempt, good)
    assert (status, out["code"]) == (409, "used") and out["error"] == (
        "This address was already used. If Example Bank isn't on Accounts, start again at the bank.")
    later = connect(app, "Second Bank")
    assert paste(app, later, good)[1]["code"] == "used"          # an old address in the next attempt's box
    assert bank.calls.count(("POST", "/sessions")) == 1 and len(rows(conn, "SELECT 1 FROM items")) == 1


def test_two_pastes_at_the_same_moment_make_one_connection(app, bank, conn):
    attempt, out = connect(app), []
    url = address(bank)
    threads = [threading.Thread(target=lambda: out.append(paste(app, attempt, url)[0])) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(out) == [200] + [409] * 5 and bank.calls.count(("POST", "/sessions")) == 1


@pytest.mark.parametrize("clock", ["time", "monotonic"])
def test_an_address_runs_out_after_10_minutes_on_both_paths(app, bank, conn, monkeypatch, clock):
    attempt = connect(app)
    real = getattr(time, clock)
    monkeypatch.setattr(ebconnect.time, clock, lambda: real() + 601)
    status, out = paste(app, attempt, address(bank))
    assert (status, out["code"]) == (409, "expired") and "ran out after 10 minutes" in out["error"]
    app.enablebanking._listener.join(5)
    assert port_is_closed() and nothing_connected(conn) and ("POST", "/sessions") not in bank.calls


def test_just_under_10_minutes_still_works(app, bank, monkeypatch):
    attempt = connect(app)
    real = time.time
    monkeypatch.setattr(ebconnect.time, "time", lambda: real() + 590)
    assert paste(app, attempt, address(bank))[0] == 200


@pytest.mark.parametrize("error,code", [("access_denied", "denied"), ("server_error", "bank_error")])
@pytest.mark.parametrize("pasted", [True, False])
def test_the_owner_says_no_at_the_bank(app, bank, conn, pasted, error, code):
    attempt = connect(app)
    query = urlencode({"state": bank.state, "error": error, "error_description": "<b>SENTINEL</b>"})
    if pasted:
        status, out = paste(app, attempt, f"{eb.REDIRECT}?{query}")
        assert (status, out["code"]) == (409, code) and "SENTINEL" not in json.dumps(out)
    else:
        status, text, _ = visit(f"/enablebanking/callback?{query}")
        assert status == 400 and "SENTINEL" not in text
    got = wait_for(app, attempt, "failed")
    assert got["code"] == code and "SENTINEL" not in json.dumps(got) and nothing_connected(conn)


# --- attempts that collide or stop ------------------------------------------------------------------------------------

def test_a_second_attempt_is_told_about_the_first_and_can_cancel_it(app, bank):
    first = connect(app)
    status, out = call(app, "POST", "/connect", {"country": "ES", "bank": "Second Bank"})
    assert status == 409 and out["code"] == "busy" and out["attempt"] == first["id"] and out["bank"] == "Example Bank"
    old = address(bank)
    assert call(app, "POST", "/cancel", {"attempt": first["id"]})[1]["attempt"]["status"] == "cancelled"
    second = connect(app, "Second Bank")
    assert second["listening"], "the first listener's port was still closing"
    assert paste(app, second, old)[1]["code"] == "cancelled"


def test_cancel_while_enable_banking_is_still_answering(app, bank):
    bank.hold, out = threading.Event(), []
    t = threading.Thread(target=lambda: out.append(call(app, "POST", "/connect", {"country": "ES", "bank": "Example Bank"})))
    t.start()
    for _ in range(200):
        a = app.enablebanking.current()
        if a is not None and ("POST", "/auth") in bank.calls:
            break
        time.sleep(.01)
    app.enablebanking.cancel(a.id)
    bank.hold.set()
    t.join(5)
    bank.hold = None
    assert out[0][0] == 409 and out[0][1]["code"] == "cancelled" and port_is_closed()
    assert connect(app)["status"] == "waiting"


def test_a_port_in_use_leaves_the_paste_box(app, bank):
    with socket.socket() as other:
        other.bind(("127.0.0.1", urlsplit(eb.REDIRECT).port))
        other.listen()
        attempt = connect(app)
        assert attempt["listening"] is False and attempt["status"] == "waiting"
        assert paste(app, attempt, address(bank))[0] == 200


def test_after_a_restart_the_old_address_changes_nothing(app, bank, conn):
    attempt, url = connect(app), address(bank)
    fresh = App(config.db_path(), lambda: None, "127.0.0.1", 8765)
    for status, out in (paste(fresh, attempt, url), call(fresh, "GET", f"/attempt?id={attempt['id']}")):
        assert (status, out["code"]) == (409, "restarted") and "app restarted" in out["error"]
    assert nothing_connected(conn)


def test_a_failed_start_leaves_no_attempt_and_no_listener(app, bank, monkeypatch):
    real = eb.start
    monkeypatch.setattr(eb, "start", lambda *a: (_ for _ in ()).throw(eb.Error("Enable Banking could not be reached.")))
    status, out = call(app, "POST", "/connect", {"country": "ES", "bank": "Example Bank"})
    assert status == 502 and out["error"] == "Enable Banking could not be reached."
    assert app.enablebanking.current() is None and port_is_closed()
    monkeypatch.setattr(eb, "start", real)
    assert connect(app)["listening"]


def test_the_port_is_taken_at_the_start_and_opens_only_when_the_attempt_waits(app, bank):
    bank.hold, out = threading.Event(), []
    t = threading.Thread(target=lambda: out.append(connect(app)))
    t.start()
    for _ in range(200):
        if ("POST", "/auth") in bank.calls:
            break
        time.sleep(.01)
    try:
        with socket.socket() as other:
            with pytest.raises(OSError):          # reserved: the command line would stop here, before asking the bank
                other.bind(("127.0.0.1", urlsplit(eb.REDIRECT).port))
        assert port_is_closed(), "nothing is waiting for the bank yet"
    finally:
        bank.hold.set()
        t.join(5)
        bank.hold = None
    assert out[0]["listening"] and not port_is_closed()


def test_the_command_line_asks_the_bank_nothing_when_the_port_is_taken(app, bank):
    with socket.socket() as other:
        other.bind(("127.0.0.1", urlsplit(eb.REDIRECT).port))
        other.listen()
        with pytest.raises(OSError):
            ebconnect.Connector(config.db_path()).begin("Example Bank", "ES", by_bank=False, must_listen=True)
    assert bank.calls == []


def test_a_slow_client_cant_hold_the_port_after_a_cancel(app, bank, monkeypatch):
    monkeypatch.setattr(ebconnect, "CLIENT_LIMIT", .6, raising=False)
    attempt, listener = connect(app), app.enablebanking._listener
    with socket.create_connection(("127.0.0.1", urlsplit(eb.REDIRECT).port), timeout=2) as slow:
        slow.sendall(b"GET /")
        call(app, "POST", "/cancel", {"attempt": attempt["id"]})
        deadline = time.monotonic() + 4
        while listener.is_alive() and time.monotonic() < deadline:
            try:
                slow.sendall(b"x")                # always sooner than the timeout between two reads
            except OSError:
                pass
            time.sleep(.1)
        held = listener.is_alive()
    listener.join(5)
    assert not held and port_is_closed()


@pytest.mark.parametrize("url, ok", [
    ("https://bank.example/login?x=1", True), ("https://bank.example:8443/login", True), ("https://", False),
    ("https:///login", False), ("https://:443/login", False), ("https://user@bank.example/", False),
    ("https://@bank.example/", False), ("https://[bank.example/", False), ("http://bank.example/", False),
    ("https://bank.example:99999/x", False), ("https://bank.example:x/y", False),
    ("https://bank.example\\@other.example/", False), ("https://bank.example\\.other.example/", False),
    ("https://bank.example/a\\b", False)])
def test_the_banks_page_needs_a_plain_host_and_port(monkeypatch, url, ok):
    monkeypatch.setattr(eb, "request", lambda path, **kw: {"url": url} if path == "/auth" else {
        "aspsps": [{"name": "Example Bank", "country": "ES", "psu_types": ["personal"], "maximum_consent_validity": 86400}]})
    if ok:
        assert eb.start("ES", "Example Bank", "s") == url
    else:
        with pytest.raises(eb.Error, match="Invalid authorization URL"):
            eb.start("ES", "Example Bank", "s")


# --- what comes back from the bank ------------------------------------------------------------------------------------

def test_no_accounts_connects_nothing_and_closes_the_session(app, bank, conn):
    sid = str(uuid4())
    bank.sessions_answer = {"session_id": sid, "psu_type": "personal", "aspsp": {"name": "Example Bank", "country": "ES"},
                            "access": {"valid_until": "2099-01-01T00:00:00Z"}, "accounts": []}
    status, out = paste(app, connect(app), address(bank))
    assert (status, out["code"]) == (409, "no_accounts") and out["error"].startswith("Example Bank sent no accounts.")
    assert bank.deleted() == [sid] and nothing_connected(conn)


@pytest.mark.parametrize("answer", [{}, [], None and {}, {"session_id": "not-a-uuid", "accounts": "x"}, 7])
def test_a_broken_answer_is_a_clear_message(app, bank, conn, answer):
    bank.sessions_answer = answer if answer is not None else []
    status, out = paste(app, connect(app), address(bank))
    assert status == 409 and out["code"] == "invalid" and nothing_connected(conn)
    assert app.enablebanking.current() is None


def test_another_bank_is_its_own_connection_and_other_accounts_at_the_same_bank_are_refused(app, bank, conn):
    assert paste(app, connect(app), address(bank))[0] == 200
    bank.name, bank.hashes = "Second Bank", ["three"]
    assert paste(app, connect(app, "Second Bank"), address(bank))[0] == 200
    bank.name, bank.hashes = "Example Bank", ["four"]
    before = rows(conn, "SELECT * FROM ais_accounts")
    status, out = paste(app, connect(app), address(bank))
    assert status == 409 and out["code"] == "second_login" and "--new-connection" in out["error"]
    assert rows(conn, "SELECT * FROM ais_accounts") == before and len(rows(conn, "SELECT 1 FROM items")) == 2
    assert bank.deleted() == bank.session_ids[-1:]


# --- renew ------------------------------------------------------------------------------------------------------------

def test_renew_keeps_the_connection_and_its_history(app, bank, conn):
    paste(app, connect(app), address(bank))
    item, accounts = rows(conn, "SELECT item_id FROM items")[0][0], rows(conn, "SELECT account_id FROM accounts ORDER BY 1")
    with conn:
        conn.execute("UPDATE items SET status='login_required'")
    status, out = call(app, "POST", "/renew", {"item_id": item})
    assert status == 200 and out["attempt"]["renew"] == item and out["attempt"]["bank"] == "Example Bank"
    assert paste(app, out["attempt"], address(bank))[0] == 200
    assert rows(conn, "SELECT item_id,status FROM items") == [(item, "active")]
    assert rows(conn, "SELECT account_id FROM accounts ORDER BY 1") == accounts
    assert rows(conn, "SELECT session_id FROM ais_sessions ORDER BY id") == [(s,) for s in bank.session_ids]


def test_renew_with_other_accounts_is_refused(app, bank, conn):
    paste(app, connect(app), address(bank))
    item = rows(conn, "SELECT item_id FROM items")[0][0]
    before = rows(conn, "SELECT * FROM ais_accounts"), rows(conn, "SELECT * FROM items")
    bank.hashes = ["nine"]
    attempt = call(app, "POST", "/renew", {"item_id": item})[1]["attempt"]
    status, out = paste(app, attempt, address(bank))
    assert status == 409 and out["code"] == "accounts" and "Nothing was changed" in out["error"]
    assert (rows(conn, "SELECT * FROM ais_accounts"), rows(conn, "SELECT * FROM items")) == before


def test_renewing_a_connection_from_before_0_9_asks_for_the_bank(app, bank, conn):
    paste(app, connect(app), address(bank))
    item = rows(conn, "SELECT item_id FROM items")[0][0]
    with conn:
        conn.execute("UPDATE ais_sessions SET session_id=NULL,country=NULL")
    status, out = call(app, "POST", "/renew", {"item_id": item})
    assert (status, out["code"]) == (409, "pick")
    status, out = call(app, "POST", "/renew", {"item_id": item, "country": "ES", "bank": "Example Bank"})
    assert status == 200 and paste(app, out["attempt"], address(bank))[0] == 200
    assert call(app, "POST", "/renew", {"item_id": "nope"})[1]["code"] == "gone"


# --- disconnect -------------------------------------------------------------------------------------------------------

def connected(app, bank, conn):
    paste(app, connect(app), address(bank))
    item, account = rows(conn, "SELECT item_id,account_id FROM accounts ORDER BY name")[0]
    with conn:
        conn.execute("UPDATE accounts SET current_balance=100 WHERE account_id=?", (account,))
        conn.execute("INSERT INTO transactions(transaction_id,item_id,account_id,date,amount,iso_currency,name,first_seen_at,"
                     "updated_at,source) VALUES('t1',?,?,'2026-09-01',5,'EUR','Cafe',?,?,'enablebanking')",
                     (item, account, db.now(), db.now()))
    return item


def test_disconnect_keeps_the_history_stops_counting_and_closes_the_session(app, bank, conn):
    bank.currency = "USD"      # the currency net worth is shown in
    item = connected(app, bank, conn)
    assert reads.networth(conn, TODAY)["assets"] == 100
    status, out = call(app, "POST", "/disconnect", {"item_id": item})
    assert status == 200 and out["at_bank"] == "closed" and "Check the bank's website or app" in out["message"]
    assert bank.deleted() == bank.session_ids and rows(conn, "SELECT closed_at IS NOT NULL FROM ais_sessions") == [(1,)]
    assert rows(conn, "SELECT removed_at IS NOT NULL FROM items") == [(1,)] and eb.items(conn) == []
    assert rows(conn, "SELECT transaction_id FROM transactions") == [("t1",)]
    assert rows(conn, "SELECT uid FROM ais_accounts") == [(None,), (None,)]
    assert reads.networth(conn, TODAY)["assets"] == 0
    assert call(app, "POST", "/disconnect", {"item_id": item})[1]["code"] == "gone"
    # connecting the same accounts again brings the same connection and its history back
    assert paste(app, connect(app), address(bank))[0] == 200
    assert rows(conn, "SELECT item_id,removed_at,status FROM items") == [(item, None, "active")]


def test_a_hidden_bank_stays_hidden_through_renew_disconnect_and_reconnect(app, bank, conn):
    """#47's choices are kept by account id, and a European account gets the same id back. No agent read names it at any step."""
    def answer(name, args):
        try:
            return json.dumps(tooldefs.run_read(name, args, config.db_path(), TODAY))
        except tooldefs.ToolError as e:                  # "no account matches ...; accounts: ..." lists names too
            return str(e)

    def named():
        answers = [answer(name, args) for name, args in READ_CALLS]
        return [n for n in ("Example Bank", "Account one", "Account two") if any(n in a for a in answers)]

    paste(app, connect(app), address(bank))
    ids = [r[0] for r in rows(conn, "SELECT account_id FROM accounts ORDER BY name")]
    item = rows(conn, "SELECT item_id FROM items")[0][0]
    with conn:
        conn.execute("UPDATE accounts SET current_balance = 1234.56")
    visibility.change(conn, leave_out={"budgets": ids[:1]})
    assert len(ids) == 2 and named() == ["Example Bank", "Account one", "Account two"]
    visibility.change(conn, hide=ids)

    def renew():
        return paste(app, call(app, "POST", "/renew", {"item_id": item})[1]["attempt"], address(bank))[0]

    for step in (lambda: 200, renew, lambda: call(app, "POST", "/disconnect", {"item_id": item})[0],
                 lambda: paste(app, connect(app), address(bank))[0]):
        assert step() == 200
        assert visibility.hidden(conn) == set(ids) and visibility.left_out(conn) == {ids[0]: ["budgets"]}
        assert named() == []
    assert rows(conn, "SELECT item_id, removed_at FROM items") == [(item, None)]


def test_disconnect_works_here_when_the_bank_does_not_answer(app, bank, conn):
    item, bank.delete_fails = connected(app, bank, conn), True
    status, out = call(app, "POST", "/disconnect", {"item_id": item})
    assert status == 200 and out["at_bank"] == "failed" and out["message"] == (
        "Disconnected here, but the bank didn't confirm. End the consent on the bank's website or app.")
    assert rows(conn, "SELECT removed_at IS NOT NULL FROM items") == [(1,)]
    assert rows(conn, "SELECT closed_at FROM ais_sessions") == [(None,)]


def test_disconnect_without_a_stored_session_says_to_end_it_at_the_bank(app, bank, conn):
    item = connected(app, bank, conn)
    with conn:
        conn.execute("UPDATE ais_sessions SET session_id=NULL")
    status, out = call(app, "POST", "/disconnect", {"item_id": item})
    assert status == 200 and out["at_bank"] == "manual" and "End the consent on the bank's website" in out["message"]
    assert bank.deleted() == []


def test_disconnect_ends_a_renewal_that_is_waiting(app, bank, conn):
    item = connected(app, bank, conn)
    attempt = call(app, "POST", "/renew", {"item_id": item})[1]["attempt"]
    assert call(app, "POST", "/disconnect", {"item_id": item})[0] == 200
    assert paste(app, attempt, address(bank))[1]["code"] == "cancelled"
    assert rows(conn, "SELECT removed_at IS NOT NULL FROM items") == [(1,)]


class Cli:
    """`finance enablebanking connect`, waiting at the bank in another thread. finish() is the bank sending the browser
    back; `out` is then (exit code, what was already closed at the bank when the command returned)."""

    def __init__(self, app, bank, renew=None):
        if app.enablebanking._listener is not None:
            app.enablebanking._listener.join(5)             # the dashboard's last trip has to free the port
        self.bank, self.out, before = bank, None, bank.state
        args = SimpleNamespace(bank="Example Bank", country="ES", renew=renew, new_connection=False)
        self.thread = threading.Thread(target=lambda: self.run(args), daemon=True)
        self.thread.start()
        for _ in range(500):
            if bank.state != before and not port_is_closed():
                return
            time.sleep(.01)
        raise AssertionError("the command never waited for the bank")

    def run(self, args):
        code = ebconnect.command(args)
        self.out = code, list(self.bank.closed)

    def finish(self):
        part = urlsplit(address(self.bank))
        assert visit(f"{part.path}?{part.query}")[0] == 200
        self.thread.join(10)
        assert self.out, "the command never returned"
        return self.out[0]


def test_disconnect_wins_over_a_dashboard_connect_that_started_before_it(app, bank, conn):
    item = connected(app, bank, conn)
    attempt = connect(app)                    # not a renewal, so Disconnect can't know which connection it is for
    assert call(app, "POST", "/disconnect", {"item_id": item})[0] == 200
    before = rows(conn, "SELECT * FROM items"), rows(conn, "SELECT * FROM ais_accounts")
    status, out = paste(app, attempt, address(bank))
    assert (status, out["code"], out["error"]) == (409, "gone", "This connection was removed. Nothing was changed.")
    assert (rows(conn, "SELECT * FROM items"), rows(conn, "SELECT * FROM ais_accounts")) == before
    assert eb.items(conn) == [] and sorted(bank.deleted()) == sorted(bank.session_ids), "the unused consent stayed open"


@pytest.mark.parametrize("renew", [False, True])
def test_disconnect_wins_over_a_command_line_trip_that_started_before_it(app, bank, conn, capsys, renew):
    item = connected(app, bank, conn)
    cli = Cli(app, bank, item if renew else None)
    assert call(app, "POST", "/disconnect", {"item_id": item})[0] == 200
    assert cli.finish() == 1 and "This connection was removed." in capsys.readouterr().out
    assert rows(conn, "SELECT removed_at IS NOT NULL FROM items") == [(1,)] and eb.items(conn) == []
    assert sorted(bank.deleted()) == sorted(bank.session_ids), "the unused consent stayed open"


@pytest.mark.parametrize("how", ["dashboard", "command line", "command line --renew"])
def test_a_trip_started_after_disconnect_brings_the_bank_back(app, bank, conn, how):
    item = connected(app, bank, conn)
    call(app, "POST", "/disconnect", {"item_id": item})
    if how == "dashboard":
        assert paste(app, connect(app), address(bank))[0] == 200
    else:
        assert Cli(app, bank, item if "renew" in how else None).finish() == 0
    assert rows(conn, "SELECT item_id,removed_at,status FROM items") == [(item, None, "active")]
    assert rows(conn, "SELECT transaction_id FROM transactions") == [("t1",)] and bank.deleted() == bank.session_ids[:1]


def away(bank, renew=None):
    """A command line trip that is at the bank now: (its connector, the attempt, the address it comes back with)."""
    cli = ebconnect.Connector(config.db_path())
    attempt, _ = cli.begin("Example Bank", "ES", renew=renew, by_bank=False)
    return cli, attempt, address(bank)


def dashboard_trip(app, bank):
    """A whole trip in the dashboard while another process has the return port."""
    status, out = paste(app, connect(app), address(bank))
    assert status == 200, out


@pytest.mark.parametrize("renew", [False, True])
def test_a_trip_from_before_a_second_disconnect_is_refused_even_in_the_same_second(app, bank, conn, monkeypatch, renew):
    item = connected(app, bank, conn)
    app.enablebanking._listener.join(5)
    monkeypatch.setattr(db, "now", lambda: "2026-12-21T20:00:00Z")      # both removals carry the same text
    call(app, "POST", "/disconnect", {"item_id": item})
    cli, old, url = away(bank, item if renew else None)
    dashboard_trip(app, bank)
    assert call(app, "POST", "/disconnect", {"item_id": item})[0] == 200
    before = rows(conn, "SELECT * FROM items"), rows(conn, "SELECT * FROM ais_accounts")
    cli.finish(old.id, url, None)
    assert (old.status, old.code) == ("failed", "gone") and old.detail == "This connection was removed."
    assert (rows(conn, "SELECT * FROM items"), rows(conn, "SELECT * FROM ais_accounts")) == before
    assert eb.items(conn) == [] and sorted(bank.closed) == sorted(bank.session_ids)


@pytest.mark.parametrize("renew", [False, True])
def test_a_trip_from_before_a_reconnect_changes_nothing(app, bank, conn, renew):
    item = connected(app, bank, conn)
    app.enablebanking._listener.join(5)
    call(app, "POST", "/disconnect", {"item_id": item})
    cli, old, url = away(bank, item if renew else None)
    bank.hashes = ["one"]                     # brought back on purpose, without the second account
    dashboard_trip(app, bank)
    kept, before = bank.session_ids[-1], (rows(conn, "SELECT * FROM items"), rows(conn, "SELECT * FROM ais_accounts"))
    bank.hashes = ["one", "two"]
    cli.finish(old.id, url, None)
    assert (old.status, old.code) == ("failed", "reconnected")
    assert old.error == "Example Bank was connected again in the meantime. Nothing was changed."
    assert old.detail == "This bank was connected again in the meantime. Nothing was changed."
    assert (rows(conn, "SELECT * FROM items"), rows(conn, "SELECT * FROM ais_accounts")) == before
    assert sorted(bank.closed + [kept]) == sorted(bank.session_ids), "only the consent in use stays open"


def test_an_ordinary_renewal_leaves_a_trip_that_is_under_way_alone(app, bank, conn):
    item = connected(app, bank, conn)
    app.enablebanking._listener.join(5)
    cli, old, url = away(bank)
    status, out = call(app, "POST", "/renew", {"item_id": item})
    assert status == 200 and paste(app, out["attempt"], address(bank))[0] == 200
    cli.finish(old.id, url, None)
    assert old.status == "done" and eb.switches(conn) == {} and bank.closed == []


def test_a_disconnect_while_a_trip_waits_for_the_port_counts_as_later(app, bank, conn):
    item = connected(app, bank, conn)
    app.enablebanking._listener.join(5)
    cli = ebconnect.Connector(config.db_path())

    class StillClosing:                       # the last trip's listener: Disconnect is tapped while it is waited for
        def join(self, timeout):
            assert call(app, "POST", "/disconnect", {"item_id": item})[0] == 200

    cli._listener = StillClosing()
    attempt, _ = cli.begin("Example Bank", "ES", by_bank=False)
    cli.finish(attempt.id, address(bank), None)
    assert (attempt.status, attempt.code) == ("failed", "gone") and eb.items(conn) == []


def test_every_later_reconnect_works(app, bank, conn, monkeypatch):
    item = connected(app, bank, conn)
    monkeypatch.setattr(db, "now", lambda: "2026-12-21T20:00:00Z")
    for n in (1, 2, 3):
        assert call(app, "POST", "/disconnect", {"item_id": item})[0] == 200
        assert paste(app, connect(app), address(bank))[0] == 200
        assert rows(conn, "SELECT item_id,removed_at,status FROM items") == [(item, None, "active")]
        assert eb.switches(conn) == {item: 2 * n} and len(eb.items(conn)) == 1


class Held:
    """Enable Banking keeps one kind of request waiting until let_go(), so a test decides who is first without sleeping."""

    def __init__(self, monkeypatch, bank, matches):
        self.asked, self.go, self.answered = threading.Event(), threading.Event(), []
        before = {t.ident for t in threading.enumerate()}

        def request(path, **kw):
            if not matches(kw.get("method"), path):
                return bank(path, **kw)
            self.asked.set()
            self.go.wait(20)
            try:
                return bank(path, **kw)
            finally:
                self.answered.append(path)

        self.closers = lambda: [t for t in threading.enumerate() if t.name == "eb-close" and t.ident not in before]
        monkeypatch.setattr(eb, "request", request)

    def let_go(self):
        self.go.set()
        for t in self.closers():
            t.join(5)
            assert not t.is_alive()


def in_background(f):
    out = []
    t = threading.Thread(target=lambda: out.append(f()), daemon=True)
    t.start()
    return t, out


def test_disconnect_goes_ahead_while_a_failed_renewal_closes_its_consent(app, bank, conn, monkeypatch):
    item = connected(app, bank, conn)
    old = bank.session_ids[0]
    bank.hashes = ["four"]                                    # not this connection's accounts: the renewal is refused
    attempt = call(app, "POST", "/renew", {"item_id": item})[1]["attempt"]
    held = Held(monkeypatch, bank, lambda method, path: method == "DELETE" and not path.endswith(old))
    t, renewal = in_background(lambda: paste(app, attempt, address(bank)))
    try:
        assert held.asked.wait(5) and app.enablebanking.current().status == "finishing"
        status, out = call(app, "POST", "/disconnect", {"item_id": item})
        assert (status, out) == (200, STILL_SAVING), "the renewal's consent isn't closed yet"
        assert rows(conn, "SELECT removed_at IS NOT NULL FROM items") == [(1,)] and eb.items(conn) == []
        assert t.is_alive(), "Disconnect waited for the renewal"
    finally:
        held.let_go()
        t.join(5)
    assert (renewal[0][0], renewal[0][1]["code"]) == (409, "accounts") and sorted(bank.closed) == sorted(bank.session_ids)


def test_disconnect_first_and_the_renewal_that_is_being_saved_is_refused(app, bank, conn, monkeypatch):
    item = connected(app, bank, conn)
    attempt = call(app, "POST", "/renew", {"item_id": item})[1]["attempt"]
    held = Held(monkeypatch, bank, lambda method, path: path == "/sessions")
    t, renewal = in_background(lambda: paste(app, attempt, address(bank)))
    try:
        assert held.asked.wait(5)
        assert call(app, "POST", "/disconnect", {"item_id": item})[0] == 200
        before = rows(conn, "SELECT * FROM items"), rows(conn, "SELECT * FROM ais_accounts")
    finally:
        held.let_go()
        t.join(5)
    assert (renewal[0][0], renewal[0][1]["code"]) == (409, "gone")
    assert (rows(conn, "SELECT * FROM items"), rows(conn, "SELECT * FROM ais_accounts")) == before
    assert len(bank.session_ids) == 2 and sorted(bank.closed) == sorted(bank.session_ids)


def test_the_renewal_first_and_disconnect_closes_its_consent_too(app, bank, conn, monkeypatch):
    """The other order: the renewal is saved, but its attempt isn't over yet."""
    item = connected(app, bank, conn)
    attempt = call(app, "POST", "/renew", {"item_id": item})[1]["attempt"]
    saved, go, real = threading.Event(), threading.Event(), eb.attach

    def attach(*args, **kw):
        out = real(*args, **kw)
        saved.set()
        go.wait(20)
        return out

    monkeypatch.setattr(eb, "attach", attach)
    t, renewal = in_background(lambda: paste(app, attempt, address(bank)))
    try:
        assert saved.wait(5) and app.enablebanking.current().status == "finishing"
        assert call(app, "POST", "/disconnect", {"item_id": item})[1]["at_bank"] == "closed"
    finally:
        go.set()
        t.join(5)
    assert renewal[0][0] == 200 and rows(conn, "SELECT removed_at IS NOT NULL FROM items") == [(1,)]
    assert eb.items(conn) == [] and rows(conn, "SELECT COUNT(uid) FROM ais_accounts") == [(0,)]
    assert len(bank.session_ids) == 2 and sorted(bank.closed) == sorted(bank.session_ids)


# What Disconnect answers when a sign-in at the same bank was being saved. All of it: nothing about that sign-in is in it.
STILL_SAVING = {"bank": "Example Bank", "at_bank": "saving", "message": (
    "Disconnected Example Bank here. A sign-in at this bank was still being saved, so the app's access may still be open. "
    "Check the bank's website or app, and end any consent you find there.")}


def is_removed(conn):
    return rows(conn, "SELECT removed_at IS NOT NULL FROM items") == [(1,)] and eb.items(conn) == []


def never_closes(bank, *but):
    """Enable Banking as `bank`, but it confirms no close except those of the sessions in `but`."""
    def request(path, **kw):
        if kw.get("method") == "DELETE" and path.rsplit("/", 1)[1] not in but:
            raise eb.Error("Enable Banking could not be reached.")
        return bank(path, **kw)
    return request


def trip_for(app, item, kind):
    return call(app, "POST", "/renew", {"item_id": item})[1]["attempt"] if kind == "renew" else connect(app)


def meanwhile(monkeypatch, then):
    """Run `then` once, when Disconnect has removed the bank here and starts talking to Enable Banking. -> what it gave."""
    real, asker, out = eb.close_sessions, threading.current_thread(), []

    def close_sessions(ids):
        if not out and threading.current_thread() is asker:
            out.append(None)                  # `then` may close a consent on this thread too
            out[0] = then()
        return real(ids)

    monkeypatch.setattr(eb, "close_sessions", close_sessions)
    return out


@pytest.mark.parametrize("held_at", ["saving", "closing"])
@pytest.mark.parametrize("kind", ["renew", "connect"])
def test_disconnect_says_that_a_sign_in_being_saved_may_leave_access_open(app, bank, conn, monkeypatch, kind, held_at):
    item = connected(app, bank, conn)
    old = bank.session_ids[0]
    if held_at == "closing":
        bank.hashes = ["four"]                # refused, so its new consent has to be closed
    attempt = trip_for(app, item, kind)
    held = Held(monkeypatch, never_closes(bank, old), lambda method, path: path == "/sessions" if held_at == "saving"
                else method == "DELETE" and not path.endswith(old))
    t, trip = in_background(lambda: paste(app, attempt, address(bank)))
    try:
        assert held.asked.wait(5) and app.enablebanking.current().status == "finishing"
        assert call(app, "POST", "/disconnect", {"item_id": item}) == (200, STILL_SAVING)
        assert is_removed(conn) and t.is_alive(), "Disconnect waited for the sign-in"
    finally:
        held.let_go()
        t.join(5)
    assert trip[0][0] == 409 and trip[0][1]["error"].endswith(STILL_OPEN) and is_removed(conn)
    assert bank.closed == [old]


def test_disconnect_warns_the_session_that_asked_and_says_nothing_about_the_other(app, bank, conn, monkeypatch):
    from argon2 import PasswordHasher
    from hermes_finance import auth
    monkeypatch.setattr(auth, "_hasher", PasswordHasher(time_cost=1, memory_cost=8, parallelism=1))
    item = connected(app, bank, conn)
    secret, _, cookie = enroll(app, LOCAL)
    laptop, phone = {**LOCAL, **cookie_of(cookie)}, {**LOCAL, **cookie_of(sign_in(app, secret, LOCAL)[2]["Set-Cookie"])}
    for headers in (laptop, phone):
        headers["X-CSRF-Token"] = csrf_of(app, headers)
    assert laptop["Cookie"] != phone["Cookie"]
    attempt = call(app, "POST", "/renew", {"item_id": item}, laptop)[1]["attempt"]
    held = Held(monkeypatch, never_closes(bank, bank.session_ids[0]), lambda method, path: path == "/sessions")
    t, renewal = in_background(lambda: paste(app, attempt, address(bank), laptop))
    try:
        assert held.asked.wait(5)
        assert call(app, "POST", "/disconnect", {"item_id": item}, phone) == (200, STILL_SAVING)
    finally:
        held.let_go()
        t.join(5)
    assert renewal[0][0] == 409 and renewal[0][1]["error"].endswith(STILL_OPEN) and is_removed(conn)
    assert call(app, "GET", f"/attempt?id={attempt['id']}", headers=phone)[1]["code"] == "restarted"


@pytest.mark.parametrize("closes", [True, False])
@pytest.mark.parametrize("kind", ["renew", "connect"])
def test_a_sign_in_that_ends_while_disconnect_talks_to_the_bank(app, bank, conn, monkeypatch, kind, closes):
    item = connected(app, bank, conn)
    attempt = trip_for(app, item, kind)
    held = Held(monkeypatch, bank if closes else never_closes(bank, bank.session_ids[0]), lambda method, path: path == "/sessions")
    t, trip = in_background(lambda: paste(app, attempt, address(bank)))

    def ends():
        held.go.set()
        t.join(5)
        return app.enablebanking.current(), trip[0][1]["code"]

    try:
        assert held.asked.wait(5)
        ended = meanwhile(monkeypatch, ends)
        status, out = call(app, "POST", "/disconnect", {"item_id": item})
    finally:
        held.let_go()
        t.join(5)
    assert status == 200 and ended == [(None, "gone")] and is_removed(conn)
    if closes:
        assert out["at_bank"] == "closed" and sorted(bank.closed) == sorted(bank.session_ids)
    else:
        assert out == STILL_SAVING


@pytest.mark.parametrize("closes", [True, False])
def test_a_connect_that_comes_back_while_disconnect_talks_to_the_bank(app, bank, conn, monkeypatch, closes):
    """It was still waiting when Disconnect started. A plain Connect isn't cancelled then."""
    item = connected(app, bank, conn)
    attempt = connect(app)
    if not closes:
        monkeypatch.setattr(eb, "request", never_closes(bank, bank.session_ids[0]))
    came = meanwhile(monkeypatch, lambda: paste(app, attempt, address(bank))[1]["code"])
    status, out = call(app, "POST", "/disconnect", {"item_id": item})
    assert status == 200 and came == ["gone"] and len(bank.session_ids) == 2 and is_removed(conn)
    assert out["at_bank"] == "closed" if closes else out == STILL_SAVING


@pytest.mark.parametrize("kind", ["renew", "connect"])
def test_a_sign_in_that_comes_back_just_before_disconnect_looks(app, bank, conn, monkeypatch, kind):
    """It waits when Disconnect is tapped, and is finishing by the time Disconnect has the connector's lock."""
    item = connected(app, bank, conn)
    attempt, c = trip_for(app, item, kind), app.enablebanking
    held = Held(monkeypatch, never_closes(bank, bank.session_ids[0]), lambda method, path: path == "/sessions")
    real, asker, trips = c._lock, threading.current_thread(), []

    class Lock:
        def __enter__(self):
            if not trips and threading.current_thread() is asker:
                trips.append(in_background(lambda: paste(app, attempt, address(bank))))
                assert held.asked.wait(5)
            return real.__enter__()

        def __exit__(self, *e):
            return real.__exit__(*e)

    assert c.current().status == "waiting"
    monkeypatch.setattr(c, "_lock", Lock())
    try:
        assert call(app, "POST", "/disconnect", {"item_id": item}) == (200, STILL_SAVING)
    finally:
        held.let_go()
        trips[0][0].join(5)
    assert trips[0][1][0][1]["code"] == "gone" and is_removed(conn)


def test_a_renewal_that_was_saved_first_but_never_closed(app, bank, conn, monkeypatch):
    item = connected(app, bank, conn)
    attempt = trip_for(app, item, "renew")
    saved, go, real = threading.Event(), threading.Event(), eb.attach

    def attach(*args, **kw):
        out = real(*args, **kw)
        saved.set()
        go.wait(20)
        return out

    monkeypatch.setattr(eb, "attach", attach)
    monkeypatch.setattr(eb, "request", never_closes(bank, bank.session_ids[0]))
    t, _ = in_background(lambda: paste(app, attempt, address(bank)))
    try:
        assert saved.wait(5)
        assert call(app, "POST", "/disconnect", {"item_id": item}) == (200, STILL_SAVING)
    finally:
        go.set()
        t.join(5)
    assert is_removed(conn)


@pytest.mark.parametrize("stored, at_bank", [("ES", "closed"), (None, "saving")])
def test_the_same_bank_name_in_another_country_counts_only_when_no_country_is_stored(app, bank, conn, monkeypatch, stored,
                                                                                     at_bank):
    item = connected(app, bank, conn)
    with conn:
        conn.execute("UPDATE ais_sessions SET country=?", (stored,))
    attempt = connect(app)
    app.enablebanking.current().country = "PT"
    held = Held(monkeypatch, bank, lambda method, path: path == "/sessions")
    t, _ = in_background(lambda: paste(app, attempt, address(bank)))
    try:
        assert held.asked.wait(5)
        assert call(app, "POST", "/disconnect", {"item_id": item})[1]["at_bank"] == at_bank
    finally:
        held.let_go()
        t.join(5)


# The controls: when everything is closed, Disconnect says so.

def test_disconnect_after_a_finished_renewal_says_closed(app, bank, conn):
    item = connected(app, bank, conn)
    assert paste(app, trip_for(app, item, "renew"), address(bank))[0] == 200
    assert call(app, "POST", "/disconnect", {"item_id": item})[1] == {"bank": "Example Bank", "at_bank": "closed", "message": (
        "Disconnected Example Bank. Enable Banking closed the app's access. Check the bank's website or app to make sure the "
        "consent ended there too.")}
    assert len(bank.session_ids) == 2 and sorted(bank.closed) == sorted(bank.session_ids)


def test_a_sign_in_at_another_bank_changes_nothing_for_disconnect(app, bank, conn, monkeypatch):
    item = connected(app, bank, conn)
    attempt = connect(app, "Second Bank")
    held = Held(monkeypatch, never_closes(bank, bank.session_ids[0]), lambda method, path: path == "/sessions")
    t, _ = in_background(lambda: paste(app, attempt, address(bank)))
    try:
        assert held.asked.wait(5) and app.enablebanking.current().status == "finishing"
        assert call(app, "POST", "/disconnect", {"item_id": item})[1]["at_bank"] == "closed"
    finally:
        held.let_go()
        t.join(5)


@pytest.mark.parametrize("error", [None, "access_denied"])
def test_a_connect_that_brought_no_consent_changes_nothing_for_disconnect(app, bank, conn, monkeypatch, error):
    item = connected(app, bank, conn)
    attempt = connect(app)
    refused = f"{eb.REDIRECT}?{urlencode({'state': bank.state, 'error': error})}"
    came = meanwhile(monkeypatch, lambda: paste(app, attempt, refused)[1]["code"] if error else attempt["status"])
    assert call(app, "POST", "/disconnect", {"item_id": item})[1]["at_bank"] == "closed"
    assert came == ["denied" if error else "waiting"]


def test_a_failed_attempt_ends_when_the_bank_never_answers_the_close(app, bank, conn, monkeypatch, caplog, capsys):
    monkeypatch.setattr(eb, "CLOSE_TIMEOUT", .4)
    connected(app, bank, conn)
    bank.hashes = ["four"]
    attempt = connect(app)
    held = Held(monkeypatch, bank, lambda method, path: method == "DELETE")
    started = time.monotonic()
    try:
        status, out = paste(app, attempt, address(bank))
        took = time.monotonic() - started
        assert status == 409 and out["error"].endswith(". " + STILL_OPEN) and .4 <= took < 5
        assert [t.daemon for t in held.closers()] == [True], "it would keep the process alive"
        with conn:                            # and it holds no lock
            conn.execute("BEGIN IMMEDIATE")
        assert connect(app)["status"] == "waiting"
    finally:
        held.let_go()
    assert held.answered, "the late answer never came"      # what the owner was told stays
    assert call(app, "GET", f"/attempt?id={attempt['id']}")[1]["attempt"]["error"] == out["error"]
    printed = capsys.readouterr()
    assert not caplog.records and "Traceback" not in printed.err and bank.session_ids[-1] not in printed.out + printed.err


@pytest.mark.parametrize("late", ["confirms", "breaks"])
def test_disconnect_has_one_limit_for_all_consents(app, bank, conn, monkeypatch, caplog, capsys, late):
    monkeypatch.setattr(eb, "CLOSE_TIMEOUT", 1.5)
    item = connected(app, bank, conn)
    for _ in range(2):
        attempt = call(app, "POST", "/renew", {"item_id": item})[1]["attempt"]
        assert paste(app, attempt, address(bank))[0] == 200
    answers = bank.session_ids[1]             # this one is closed at once, the other two never answer
    held = Held(monkeypatch, bank, lambda method, path: method == "DELETE" and not path.endswith(answers))
    started = time.monotonic()
    try:
        status, out = call(app, "POST", "/disconnect", {"item_id": item})
        took = time.monotonic() - started
        assert status == 200 and out["at_bank"] == "failed" and "the bank didn't confirm" in out["message"]
        assert 1.5 <= took < 2.9, "each consent had its own limit"
        assert [t.daemon for t in held.closers()] == [True, True]
        after = rows(conn, "SELECT session_id,closed_at IS NOT NULL FROM ais_sessions ORDER BY id")
        assert after == [(s, int(s == answers)) for s in bank.session_ids]
        bank.delete_fails = late == "breaks"
    finally:
        held.let_go()
    assert len(held.answered) == 2
    assert rows(conn, "SELECT session_id,closed_at IS NOT NULL FROM ais_sessions ORDER BY id") == after
    assert not caplog.records and "Traceback" not in capsys.readouterr().err


# --- a consent that nothing here uses ---------------------------------------------------------------------------------

STILL_OPEN = "The bank may still show a consent for this app. End it on the bank's website or app."


def failed_trip(app, bank, way, capsys):
    """One trip that fails after the code was sent: what the owner reads."""
    if way == "command line":
        assert Cli(app, bank).finish() == 1
        return capsys.readouterr().out.splitlines()[-1]
    attempt = connect(app)
    if way == "pasted":
        status, out = paste(app, attempt, address(bank))
        assert status == 409
        assert call(app, "GET", f"/attempt?id={attempt['id']}")[1]["attempt"]["error"] == out["error"]
        return out["error"]
    part = urlsplit(address(bank))
    assert visit(f"{part.path}?{part.query}")[0] == 200
    return wait_for(app, attempt, "failed")["error"]


@pytest.mark.parametrize("way", ["pasted", "listener", "command line"])
@pytest.mark.parametrize("what", ["closed", "close fails", "close breaks", "no session id", "bad session id", "sessions fails",
                                  "sessions breaks"])
def test_a_consent_that_may_still_be_open_is_said_and_only_then(app, bank, conn, capsys, caplog, monkeypatch, way, what):
    connected(app, bank, conn)
    bank.hashes = ["four"]                    # other accounts at the same bank: the app refuses to save them
    before = rows(conn, "SELECT * FROM items"), rows(conn, "SELECT * FROM ais_sessions")
    if what == "close fails":
        bank.delete_fails = True
    elif what == "close breaks":              # not one of eb.Error's: the attempt must still end
        monkeypatch.setattr(bank, "closed", None)
    elif what in ("no session id", "bad session id"):
        bank.sessions_answer = {} if what == "no session id" else {"session_id": "SENTINEL", "accounts": "x"}
    elif what != "closed":
        bank.sessions_answer = (eb.Error("Enable Banking could not be reached.") if what == "sessions fails"
                                else RuntimeError(f"SENTINEL {CODE}"))
    if way == "command line" and what == "close breaks":
        monkeypatch.setattr(Cli, "run", lambda self, args: setattr(self, "out", (ebconnect.command(args), [])))
    said = failed_trip(app, bank, way, capsys)
    assert said.endswith(". " + STILL_OPEN) if what != "closed" else STILL_OPEN not in said, said
    assert said.count(STILL_OPEN) == (what != "closed") and len(said) > len(STILL_OPEN)
    for secret in ("SENTINEL", CODE, bank.state, *bank.session_ids):
        assert secret not in said and secret not in caplog.text
    assert (rows(conn, "SELECT * FROM items"), rows(conn, "SELECT * FROM ais_sessions")) == before
    assert app.enablebanking.current() is None


def test_the_command_returns_only_after_the_unused_consent_was_closed(app, bank, conn):
    connected(app, bank, conn)
    bank.hashes, bank.close_takes = ["four"], .7
    cli = Cli(app, bank)
    assert cli.finish() == 1 and cli.out == (1, bank.session_ids[-1:])


def test_the_page_hears_nothing_until_the_unused_consent_was_closed(app, bank, conn):
    connected(app, bank, conn)
    bank.hashes, bank.close_takes = ["four"], .7
    attempt, part = connect(app), urlsplit(address(bank))
    assert visit(f"{part.path}?{part.query}")[0] == 200
    for _ in range(200):
        if bank.deleted():
            break
        time.sleep(.01)
    assert not bank.closed and call(app, "GET", f"/attempt?id={attempt['id']}")[1]["attempt"]["status"] == "finishing"
    assert call(app, "POST", "/connect", {"country": "ES", "bank": "Second Bank"})[1]["code"] == "busy"
    assert wait_for(app, attempt, "failed")["code"] == "second_login" and bank.closed == bank.session_ids[-1:]
    assert connect(app)["status"] == "waiting"


def test_closing_a_consent_waits_less_than_other_requests(monkeypatch):
    waited = []

    class Opener:
        def open(self, req, timeout):
            waited.append((req.get_method(), timeout))
            raise TimeoutError

    monkeypatch.delenv("HERMES_ENABLEBANKING", raising=False)
    monkeypatch.setattr(config, "hermes_credentials", lambda: True)
    monkeypatch.setattr(config, "hermes_value", lambda name: "x")
    monkeypatch.setattr("jwt.encode", lambda *a, **k: "token")
    monkeypatch.setattr(eb, "build_opener", lambda *a: Opener())
    assert eb.close_session(str(uuid4())) is False
    with pytest.raises(eb.Error):
        eb.request("/application")
    assert waited == [("DELETE", 10), ("GET", 30)]


# --- who may do this, and what never leaks ----------------------------------------------------------------------------

POSTS = ("connect", "renew", "finish", "cancel", "disconnect")


def test_only_a_signed_in_owner_with_the_csrf_token(conn, bank, app, monkeypatch):
    from argon2 import PasswordHasher
    from hermes_finance import auth
    monkeypatch.setattr(auth, "_hasher", PasswordHasher(time_cost=1, memory_cost=8, parallelism=1))
    signed = {**LOCAL, **cookie_of(enroll(app, LOCAL)[2])}
    bank.calls.clear()
    for path in ("", "/countries", "/banks?country=ES", "/attempt?id=x", "/logo?bank=x"):
        assert call(app, "GET", path)[0] == 401, path
    for path in POSTS:
        body = {"country": "ES", "bank": "Example Bank", "item_id": "x", "attempt": "x", "url": "x"}
        assert call(app, "POST", "/" + path, body)[0] == 401, path
        assert call(app, "POST", "/" + path, body, signed)[0] == 403, path       # signed in, no CSRF token
    assert bank.calls == [] and app.enablebanking.current() is None
    signed["X-CSRF-Token"] = csrf_of(app, signed)
    attempt = connect(app, headers=signed)
    # another session can't finish it, even with the address
    with pytest.raises(ebconnect.Refused):
        app.enablebanking.finish(attempt["id"], address(bank), "session:other")
    assert paste(app, attempt, address(bank), signed)[0] == 200


def test_a_foreign_origin_or_a_get_can_not_start_one(app, bank):
    for headers in ({**LOCAL, "Origin": "https://evil.example"}, {**LOCAL, "Host": "evil.example"},
                    {**LOCAL, "Content-Type": "text/plain"}):
        assert call(app, "POST", "/connect", {"country": "ES", "bank": "Example Bank"}, headers)[0] in (403, 415)
    for path in POSTS:
        assert call(app, "GET", "/" + path)[0] == 404
    assert bank.calls == [] and app.enablebanking.current() is None
    assert connect(app)["status"] == "waiting"               # the control: the same request from the app's own page works


def test_the_page_knows_every_code_that_ends_an_attempt():
    """enablebanking.js ends the attempt on a 409 only for these. The rest are asked again, or never come as a 409."""
    script = (Path(ebconnect.__file__).parent / "static" / "enablebanking.js").read_text()
    over = set(re.findall(r"'(\w+)'", re.search(r"const OVER = \[(.*?)\];", script, re.S)[1]))
    assert over == set(ebconnect.SAYS) - {"wrong", "empty", "used", "pick"} | {"failed"}


def test_a_failure_without_a_code_still_answers_with_one(app, bank, conn, monkeypatch):
    attempt = connect(app)

    ended = SimpleNamespace(status="failed", error=None, code=None)
    monkeypatch.setattr(app.enablebanking, "finish", lambda *a: ended)
    status, out = paste(app, attempt, address(bank))
    assert (status, out["code"]) == (409, "failed")


def test_no_secret_in_logs_answers_or_the_database(app, bank, conn, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    said = []

    def post(path, body):
        said.append(json.dumps(call(app, "POST", path, body)[1]))
        return json.loads(said[-1])

    a = post("/connect", {"country": "ES", "bank": "Example Bank"})["attempt"]
    states, url = [bank.state], address(bank)
    post("/finish", {"attempt": a["id"], "url": url.replace("127.0.0.1", "example.org")})
    post("/finish", {"attempt": a["id"], "url": url})
    post("/finish", {"attempt": a["id"], "url": url})
    item = rows(conn, "SELECT item_id FROM items")[0][0]
    a = post("/renew", {"item_id": item})["attempt"]
    states.append(bank.state)
    part = urlsplit(address(bank))
    said.append(visit(f"{part.path}?{part.query}")[1])
    said.append(json.dumps(wait_for(app, a, "done")))
    bank.sessions_answer = RuntimeError(f"quoted {CODE}")
    a = post("/renew", {"item_id": item})["attempt"]
    states.append(bank.state)
    post("/finish", {"attempt": a["id"], "url": address(bank)})
    post("/disconnect", {"item_id": item})
    out, err = capfd.readouterr()
    everything = "\n".join([*said, caplog.text, out, err])
    dump = "\n".join(conn.iterdump())
    for secret in (CODE, *states):
        assert secret not in everything and secret not in dump
    for sid in bank.session_ids:
        assert sid not in everything


def test_a_log_handler_that_breaks_does_not_print_the_banks_answer(app, bank, conn, capfd):
    """logging prints the exception being handled, with everything it quotes, when a handler fails."""
    class Broken(logging.StreamHandler):
        def emit(self, record):
            try:
                raise ValueError("I/O operation on closed file")
            except ValueError:
                self.handleError(record)

    handler = Broken()
    ebconnect.log.addHandler(handler)
    try:
        bank.sessions_answer = RuntimeError(f"quoted {CODE}")
        assert paste(app, connect(app), address(bank))[0] == 409
    finally:
        ebconnect.log.removeHandler(handler)
    err = capfd.readouterr().err
    assert "Logging error" in err and CODE not in err


# --- logos ------------------------------------------------------------------------------------------------------------

def test_bank_logos_come_from_one_folder_only(monkeypatch):
    asked = []

    def fetch(url, status=200, body=PNG, final=None):
        asked.append(url)
        return logos.Response(status, "image/png", body, final or url)

    monkeypatch.delenv("HERMES_ENABLEBANKING", raising=False)
    assert logos.bank_logo(BRAND, fetch) == PNG and asked == [BRAND + "-/format/png/-/resize/416x/"]
    assert logos.brand_url("https://enablebanking.com/brands/DE/Banco Uno") == \
        "https://enablebanking.com/brands/DE/Banco%20Uno/-/format/png/-/resize/416x/"
    asked.clear()
    for url in (None, "", 7, "http://enablebanking.com/brands/ES/X/", "https://evil.example/brands/ES/X/",
                "https://enablebanking.com.evil.example/brands/X/", "https://x" + "@enablebanking.com/brands/X/",
                "https://enablebanking.com:8443/brands/X/", "https://enablebanking.com/other/X/",
                "https://enablebanking.com/brands/../admin/", "https://enablebanking.com/brands/%2e%2e/admin/",
                "https://enablebanking.com/brands/X/?u=1", "https://enablebanking.com/brands/X/#a",
                "https://enablebanking.com/brands/X/-/preview/", "https://enablebanking.com\\@evil.example/brands/X/"):
        with pytest.raises(logos.LogoError):
            logos.bank_logo(url, fetch)
    assert asked == []
    for kw in ({"status": 404}, {"body": logo_png(12)}, {"body": b"<svg/>"}, {"final": "https://evil.example/brands/x.png"}):
        with pytest.raises(logos.LogoError):
            logos.bank_logo(BRAND, lambda url: fetch(url, **kw))
    asked.clear()
    monkeypatch.setenv("HERMES_ENABLEBANKING", "off")
    with pytest.raises(logos.LogoError):
        logos.bank_logo(BRAND, fetch)
    assert asked == []


def test_a_redirect_off_the_logo_folder_is_refused_before_it_is_followed(monkeypatch):
    import urllib.request
    req = urllib.request.Request(BRAND)
    with pytest.raises(logos.LogoError):
        logos.BrandRedirect().redirect_request(req, None, 302, "", {}, "https://evil.example/x.png")
    # the finished address is checked too: with the resize part it may be too long, and then another opener would take it
    folder, fits = "https://enablebanking.com/brands/ES/", 0
    for n in range(420, 460):
        small = logos.brand_url(folder + "a" * n + "/")
        assert small is None or (len(small) <= 500 and logos._is_brand(small)), n
        fits += small is not None
    assert 0 < fits < 40
    monkeypatch.delenv("HERMES_ENABLEBANKING", raising=False)
    with pytest.raises(logos.LogoError):
        logos.bank_logo(folder + "a" * 455 + "/", lambda url: pytest.fail("fetched"))


def test_the_logo_route_serves_only_banks_from_a_list_it_showed(app, bank, monkeypatch):
    asked = []
    monkeypatch.setattr(logos, "http_get", lambda url: asked.append(url) or logos.Response(200, "image/png", PNG, url))
    mine = eb.bank_id("ES", "Example Bank")
    assert call(app, "GET", f"/logo?bank={mine}")[0] == 404 and asked == []
    call(app, "GET", "/banks?country=ES")
    assert asked == [], "the list loads no logo by itself"
    status, ctype, body, extra = app.respond("GET", f"/api/enablebanking/logo?bank={mine}", LOCAL, b"", None)
    assert (status, ctype, body) == (200, "image/png", PNG)
    call(app, "GET", f"/logo?bank={mine}")
    assert len(asked) == 1
    assert call(app, "GET", f"/logo?bank={eb.bank_id('ES', 'Second Bank')}")[0] == 404       # another host: never asked
    assert call(app, "GET", f"/logo?bank={eb.bank_id('ES', 'No Logo Bank')}")[0] == 404 and len(asked) == 1


def test_a_connected_banks_logo_is_kept_and_plaid_never_hears_of_it(app, bank, conn, monkeypatch):
    call(app, "GET", "/banks?country=ES")
    paste(app, connect(app), address(bank))
    app.enablebanking.logo_job and app.enablebanking.logo_job.join(5)
    mine = eb.bank_id("ES", "Example Bank")
    assert rows(conn, "SELECT institution_id FROM items") == [(mine,)]
    assert logos.institution_logo(conn, mine)[1] == PNG

    class NoPlaid:
        def __getattr__(self, name):
            raise AssertionError("Plaid was asked about an Enable Banking bank")

    logos.refresh_institutions(conn, NoPlaid())
    assert link.live_accounts(conn, mine) == []


RED, BLUE, WHITE, CLEAR = (200, 30, 40, 255), (20, 60, 160, 255), (255, 255, 255, 255), (0, 0, 0, 0)
HOLE = (30, 30, 50, 50, None)


def drawn(*pieces, size=(400, 80), ground=WHITE):
    """A logo made of (left, top, right, bottom, colour) boxes, the first on top; a colour of None is a hole."""
    return make_png(*size, lambda x, y: next((c or ground for a, b, d, e, c in pieces if a <= x < d and b <= y < e), ground))


def word(left, colour=BLUE):
    return [box for x in range(left, left + 5 * 38, 38)                               # letters 30 wide, 8 apart
            for box in ((x + 10, 20, x + 30, 45, None), (x, 20, x + 30, 60, colour))]


@pytest.mark.parametrize("ground", [WHITE, CLEAR])
@pytest.mark.parametrize("pieces, size, colours", [
    ([HOLE, (0, 0, 80, 80, RED), *word(100)], (80, 80), {RED}),                        # a symbol, then the word
    ([*word(4), (250, 30, 270, 50, None), (220, 0, 300, 80, RED)], (80, 80), {RED}),                       # the word, then its symbol
    ([(0, 0, 36, 80, RED), (42, 0, 80, 80, RED), *word(100)], (80, 80), {RED}),  # a symbol drawn in two pieces
    (word(4), (30, 40), {BLUE}),                                                 # only a word: its first letter
    ([(0, 0, 40, 80, RED), (36, 70, 44, 80, RED), (42, 0, 400, 66, BLUE)], (44, 80), {RED}),  # that letter reaches under the next
], ids=["left", "right", "two-pieces", "word", "overlap"])
def test_a_wide_bank_logo_is_cut_to_its_symbol(ground, pieces, size, colours):
    got = logos.square_logo(drawn(*pieces, ground=ground))
    logos.check_image("image/png", got)
    decoded = decode_png(got)
    seen = {pixel(decoded, x, y) for x in range(decoded[0]) for y in range(decoded[1])}
    assert decoded[:2] == size and colours <= seen <= colours | {ground, CLEAR}, "all of the symbol, and none of the word"


def test_a_bank_logo_that_fits_is_kept_and_one_without_a_symbol_is_refused():
    fits = drawn((10, 10, 90, 60, RED), size=(112, 70))
    assert logos.square_logo(fits) is fits
    joined = [(0, 30, 400, 50, BLUE)]
    big = drawn((0, 0, 200, 200, RED), (300, 40, 340, 160, BLUE), (350, 40, 390, 160, BLUE), size=(900, 200))
    block = [(0, 0, 80, 80, RED), *word(100)]
    for body in (drawn(*joined), drawn(*block), drawn(), b"GIF89a" + (400).to_bytes(2, "little") + (80).to_bytes(2, "little") + b"\0" * 20, big):
        with pytest.raises(logos.LogoError):
            logos.square_logo(body)


def test_every_kind_of_png_the_logo_folder_sends_can_be_cut():
    def png(kind, rows, *extra):
        head = struct.pack(">IIBBBBB", 400, 80, 8, kind, 0, 0, 0)
        return SIG + b"".join(chunk(k, d) for k, d in [(b"IHDR", head), *extra, (b"IDAT", zlib.compress(b"".join(b"\0" + r for r in rows))), (b"IEND", b"")])

    ink = [[0 if 30 <= x < 50 and y < 20 else 1 if x < 80 else 2 if 20 <= y < 60 and x > 100 and x % 38 < 30 else 0 for x in range(400)] for y in range(80)]
    table = [WHITE, RED, BLUE]
    rgb = png(2, [b"".join(bytes(table[v][:3]) for v in row) for row in ink])
    colours = b"".join(bytes(c[:3]) for c in table)
    for body in (rgb, png(3, [bytes(row) for row in ink], (b"PLTE", colours)),
                 png(3, [bytes(row) for row in ink], (b"PLTE", b"\0\0\0" + colours[3:]), (b"tRNS", b"\0"))):
        decoded = decode_png(logos.square_logo(body))
        assert decoded[:2] == (80, 80) and {pixel(decoded, x, 40) for x in range(80)} == {RED}
    # one ink on a clear ground of the same colour (a real bank's logo) isn't a blank picture; an all-clear one is
    one_ink = png(3, [bytes(min(v, 1) for v in row) for row in ink], (b"PLTE", b"\x10\x20\x30" * 2), (b"tRNS", b"\0"))
    assert not logos.png_blank(one_ink) and logos.png_blank(png(3, [bytes(400)] * 80, (b"PLTE", b"\x10\x20\x30"), (b"tRNS", b"\0")))


def test_the_daily_sync_tries_a_missing_logo_again(conn, monkeypatch):
    from datetime import timedelta
    monkeypatch.delenv("HERMES_ENABLEBANKING", raising=False)
    mine, asked = eb.bank_id("ES", "Example Bank"), []
    with conn:
        conn.execute("INSERT INTO items(item_id,institution_id,institution_name,access_token,status,created_at,provider) "
                     "VALUES('ais:1',?,'Example Bank','','active',?,'enablebanking')", (mine, db.now()))
    logos.save_bank_logo(conn, mine, "Example Bank", BRAND, None)
    fetch = lambda url: asked.append(url) or logos.Response(200, "image/png", PNG, url)   # noqa: E731
    logos.retry_bank_logos(conn, fetch)
    assert asked == [], "not twice on one day"
    monkeypatch.setenv("HERMES_ENABLEBANKING", "off")
    logos.retry_bank_logos(conn, fetch, logos.utc_today() + timedelta(days=40))
    assert asked == []
    monkeypatch.delenv("HERMES_ENABLEBANKING")
    logos.retry_bank_logos(conn, fetch, logos.utc_today() + timedelta(days=40))
    assert asked == [BRAND + "-/format/png/-/resize/416x/"] and logos.institution_logo(conn, mine)[1] == PNG


def test_sync_now_works_on_a_connection_made_in_the_dashboard(app, bank, conn, monkeypatch):
    paste(app, connect(app), address(bank))
    item = rows(conn, "SELECT item_id FROM items")[0][0]
    monkeypatch.setattr(eb, "fetch", lambda account: (_ for _ in ()).throw(eb.Error("Enable Banking could not be reached.")))
    out = syncnow.run(conn, lambda: None, item)
    assert "could not be reached" in json.dumps(out)


@pytest.mark.parametrize("role", ["daily", "weekly"])
def test_the_scheduled_report_names_no_hidden_european_bank(app, bank, conn, tmp_path, capsys, role):
    """An expired consent is an alert that names the bank, and the report's agent reads it."""
    paste(app, connect(app), address(bank))
    with conn:
        conn.execute("UPDATE ais_accounts SET valid_until = '2026-01-01T00:00:00Z'")

    def runner(args, timeout):
        code, out, err = run_cli(args, capsys)
        return code, out + err

    def job(to):
        out = io.StringIO()
        cronpipe.run(role, to, runner=runner, today=date.today(), out=out)
        return {"what it prints": out.getvalue(), **{f.name: f.read_text() for f in to.glob("*.json")}}

    names = ("Example Bank", *(r[0] for r in rows(conn, "SELECT name FROM accounts")))
    before = job(tmp_path / "before")
    assert "Consent expired" in before["what it prints"] and any("Example Bank" in text for text in before.values())
    visibility.change(conn, hide=[r[0] for r in rows(conn, "SELECT account_id FROM accounts")])
    after = job(tmp_path / "after")
    assert after.keys() == before.keys()
    assert [(k, n) for k, text in after.items() for n in names if n in text] == []
