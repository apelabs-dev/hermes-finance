"""Enable Banking's screens (issue #61) in headless Chrome: the chooser's row, the country and bank sheet, the trip to the
bank on both return paths with every error, and a connection's row, menu and Disconnect. A throwaway loopback server on a
synthetic DB, with the fake bank of test_enablebanking_connect; the bank's tab is a recorder, so nothing leaves here."""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

import pytest

import gate_dbs
from cdp import Chrome, Server, find_chrome
from hermes_finance import db, doctor, ebconnect, logos
from hermes_finance import enablebanking as eb
from pngtools import make_png
from test_enablebanking_connect import (BRAND, CODE, PNG, STILL_SAVING, Held, address, bank, in_background,  # noqa: F401
                                        never_closes)                                 # (bank is a fixture)
from test_task22f_sync_ui import CLOCK

pytestmark = pytest.mark.skipif(find_chrome() is None, reason="Chrome is not installed")

TABS = """window.__tabs = []; window.open = (...a) => { const t = {args: a, opener: window, document: {body: {}}, closed: false,
  location: {replace: (u) => { t.url = u; }}, close: () => { t.closed = true; }}; window.__tabs.push(t); return window.__blocked ? null : t; };"""
SHEET = """(() => { const m = document.getElementById('modal'), s = document.getElementById('sheet');
  if (!m.classList.contains('on')) return null;
  const vis = (e) => e.getClientRects().length > 0, t = (e) => e.textContent.trim();
  return {title: t(s.querySelector('h2')), text: s.innerText, field: s.querySelector('#eb-address')?.value ?? null,
    error: [...s.querySelectorAll('[role=alert]')].map(t).filter(Boolean).join(' | '),
    steps: [...s.querySelectorAll('.eb-steps > li b')].map(t), wide: s.scrollWidth > s.clientWidth + 1,
    buttons: [...s.querySelectorAll('.row button, .row a, .eb-fix button')].filter(vis).map((b) => [t(b), !b.disabled])}; })()"""
TOAST = "(document.querySelector('#toast.on .tm')?.textContent || '')"
ROWS = """[...document.querySelectorAll('#page .eb-conn')].map((r) => ({name: r.querySelector('.grow > b').textContent,
  text: r.querySelector('.grow > span:last-child').textContent, tone: r.querySelector('.grow > span:last-child').className,
  dot: r.querySelector('.st') ? (r.querySelector('.st.bad') ? 'bad' : 'ok') : null, logo: Boolean(r.querySelector('img')),
  buttons: [...r.querySelectorAll('button')].map((b) => b.textContent || b.getAttribute('aria-label'))}))"""
# a 60 x 60 symbol with a notch, then a word
WIDE_LOGO = make_png(240, 60, lambda x, y: (255, 255, 255, 255) if (20 < x < 40 and y < 20) or 60 <= x <= 76 or (x > 76 and x % 26 <= 6)
                     else (200, 30, 40, 255) if x < 60 else (20, 60, 160, 255))
SESSION = "0f5b2c1e-0000-4000-8000-00000000000a"


@pytest.fixture(scope="module")
def browser():
    with Chrome() as b:
        b.call("Page.addScriptToEvaluateOnNewDocument", source=TABS)
        yield b


@pytest.fixture
def site(tmp_path, bank, monkeypatch, browser):  # noqa: F811
    monkeypatch.setattr(doctor, "enablebanking_check", lambda *a, **k: doctor.Check("enablebanking", "ok", "ready"))
    synced = []
    monkeypatch.setattr(eb, "sync", lambda conn, item: synced.append(item) or {"ok": True, "partial": False, "added": 0, "modified": 0, "message": "Enable Banking synced."})
    path = gate_dbs.build("features", tmp_path / "finance.db")
    srv = Server(path)
    srv.db_path, srv.synced = path, synced
    open_page(browser, srv)
    browser.js("(localStorage.clear(), sessionStorage.clear(), 1)")
    browser.problems()                            # what an earlier test left in the shared console
    yield srv
    browser.js("(localStorage.clear(), sessionStorage.clear(), 1)")
    c = srv.app.enablebanking
    if c.current() is not None:
        c.cancel(c.current().id)
    if c._listener is not None:
        c._listener.join(5)
    srv.close()


def open_page(b, site, width=1440, theme="dark", host=None):
    b.size(width, 900)
    b.goto(f"{site.url.replace('127.0.0.1', host) if host else site.url}/?t={time.time():.3f}#/accounts")
    if theme != "dark":
        b.js(f"(window.HFTheme.set({json.dumps(theme)}), 1)")
    b.settled()


def click(b, text, root="#sheet"):
    b.js(f"""(() => {{ const el = [...document.querySelectorAll({json.dumps(root + ' button, ' + root + ' a')})].find((e) => e.getClientRects().length
      && (e.textContent.trim() === {json.dumps(text)} || (e.querySelector('b') || e.querySelector('.grow'))?.textContent === {json.dumps(text)}
      || e.getAttribute('aria-label') === {json.dumps(text)})); if (!el) throw new Error('no ' + {json.dumps(text)}); el.click(); return 1; }})()""")


def wait(b, expr, timeout=8.0):
    """until() answers its last value when the time is up; here that is a failure."""
    assert b.until(expr, timeout), (expr, b.js(SHEET), b.js(TOAST))


def sheet(b, title):
    wait(b, f"(document.querySelector('#modal.on #sheet h2')?.textContent || '') === {json.dumps(title)}")
    return b.js(SHEET)


def picker(b, country="ES"):
    b.js("(document.querySelector('[data-add=home]').click(), 1)")
    click(b, "Link a bank or card")
    click(b, "Bank in Europe")
    wait(b, "Boolean(document.querySelector('#eb-country option[value=ES]'))")
    if country:
        choose_country(b, country)


def choose_country(b, country):
    b.js(f"(() => {{ const s = document.getElementById('eb-country'); s.value = {json.dumps(country)}; s.dispatchEvent(new Event('change')); return 1; }})()")
    wait(b, "Boolean(document.querySelector('#sheet .eb-bank'))")


def go(b, title, name="Example Bank"):
    click(b, name)
    click(b, f"Go to {name}")
    return sheet(b, title)


def paste(b, url):
    b.js(f"(() => {{ const i = document.getElementById('eb-address'); i.value = {json.dumps(url)}; i.dispatchEvent(new Event('input')); return 1; }})()")
    click(b, "Finish connecting")


def wait_error(b, text):
    wait(b, f"[...document.querySelectorAll('#sheet [role=alert]')].some((e) => e.textContent.includes({json.dumps(text)}))")
    return b.js(SHEET)


def wait_toast(b, text):
    wait(b, f"{TOAST}.includes({json.dumps(text)})", timeout=12)


def problems(b):
    """What the console says, without the logos the offline fake doesn't have (a 404, drawn as initials)."""
    return [p for p in b.problems() if "/api/enablebanking/logo" not in p]


def connection(site, name="Example Bank", until=None, status="active", session=SESSION, country="ES", synced=True, error=None):
    """One stored connection with two accounts, as attach() leaves it."""
    until = until or "2099-06-14T12:00:00+00:00"
    item = eb.digest(name)
    with db.connect(site.db_path) as conn:
        conn.execute("INSERT INTO items(item_id,institution_id,institution_name,access_token,status,error_message,created_at,last_sync_at,provider) "
                     "VALUES(?,?,?,'',?,?,?,?,'enablebanking')", (item, eb.bank_id("ES", name), name, status, error, db.now(), db.now() if synced else None))
        for n in ("one", "two"):
            aid = eb.digest(item, n)
            conn.execute("INSERT INTO accounts(account_id,item_id,name,type,subtype,iso_currency,current_balance,updated_at) "
                         "VALUES(?,?,?,'depository','checking','EUR',10,?)", (aid, item, n, db.now()))
            conn.execute("INSERT INTO ais_accounts(account_id,uid,valid_until) VALUES(?,?,?)", (aid, "0f5b2c1e-0000-4000-8000-000000000001", until))
        conn.execute("INSERT INTO ais_sessions(item_id,session_id,country,valid_until,created_at) VALUES(?,?,?,?,?)",
                     (item, session, country, until, db.now()))
    return item


def soon(**kw):
    return (datetime.now(timezone.utc) + timedelta(**kw)).isoformat()


# --- choosing -----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("width", [1440, 390])
def test_the_country_and_bank_sheet(site, browser, width):
    open_page(browser, site, width)
    browser.js("(document.querySelector('[data-add=home]').click(), 1)")
    click(browser, "Link a bank or card")
    row = browser.js("document.querySelector('#sheet .ways + .eb-way').innerText.split('\\n').filter(Boolean)")
    assert row[-2:] == ["Bank in Europe", "Connect with Enable Banking. You sign in on the bank’s own page."]
    click(browser, "Bank in Europe")
    sheet(browser, "Choose your bank")
    wait(browser, "Boolean(document.querySelector('#eb-country option[value=ES]'))")
    assert browser.js("[...document.querySelectorAll('#eb-country option')].map((o) => o.textContent)") == ["Pick a country", "Finland", "Spain"]
    choose_country(browser, "ES")
    s = browser.js(SHEET)
    assert s["buttons"] == [["Pick a bank", False], ["Back", True]] and not s["wide"]          # nothing picked for the owner
    names = browser.js("[...document.querySelectorAll('.eb-bank .grow')].map((x) => x.textContent)")
    assert "Example Bank" in names and names == sorted(names)
    click(browser, "Example Bank")
    assert browser.js(SHEET)["buttons"][0] == ["Go to Example Bank", True]
    choose_country(browser, "FI")                                                              # another country: no bank picked
    browser.settled()
    assert browser.js(SHEET)["buttons"][0] == ["Pick a bank", False]
    browser.js("(() => { const q = document.querySelector('#sheet .tfq'); q.value = 'exam'; q.dispatchEvent(new Event('input')); return 1; })()")
    assert browser.js("[...document.querySelectorAll('.eb-bank .grow')].map((x) => x.textContent)") == ["Example Bank"]
    open_page(browser, site, width)
    picker(browser, None)
    wait(browser, "Boolean(document.querySelector('#sheet .eb-bank'))")
    assert browser.js("document.getElementById('eb-country').value") == "FI"                   # this device's last country
    assert browser.js("window.__tabs.length") == 0 and problems(browser) == []


def test_a_long_list_loads_the_logos_on_screen_only(site, browser, bank, monkeypatch):  # noqa: F811
    asked = []
    monkeypatch.setattr(logos, "http_get", lambda url: asked.append(url) or (
        logos.Response(404, "text/html", b"", url) if "/B001/" in url else logos.Response(200, "image/png", WIDE_LOGO, url)))
    monkeypatch.setattr(eb, "banks", lambda country: [
        {"id": eb.bank_id(country, f"Bank {n:03}"), "name": f"Bank {n:03}", "logo": f"https://enablebanking.com/brands/ES/B{n:03}/"} for n in range(300)])
    open_page(browser, site)
    picker(browser)
    wait(browser, "document.querySelectorAll('.eb-bank .ia img').length > 2")
    browser.settled()
    assert browser.js("document.querySelectorAll('.eb-bank').length") == 300 and 3 <= len(asked) <= 12
    got = browser.js("""[...document.querySelectorAll('.eb-bank')].slice(0, 3).map((r) => { const p = r.querySelector('.ia'), i = p.querySelector('img'), b = p.getBoundingClientRect();
      return {box: [b.width, b.height], img: i && [i.naturalWidth, i.naturalHeight], text: p.textContent}; })""")
    assert got[0]["box"] == got[1]["box"] and got[0]["box"][0] == got[0]["box"][1], "one round icon, with a logo or without"
    assert got[0]["img"] == [60, 60], "the symbol alone, not the wide logo"
    assert got[1]["img"] is None and got[1]["text"]                                            # no logo there: initials
    browser.js("(document.querySelector('.eb-banks').scrollTop = 5000, 1)")
    wait(browser, "Boolean([...document.querySelectorAll('.eb-bank')].slice(90).some((r) => r.querySelector('img')))")
    assert len(asked) < 40


@pytest.mark.parametrize("state, missing, says", [
    ("missing", ["ENABLE_BANKING_APP_ID"], "Not set yet: ENABLE_BANKING_APP_ID"),
    ("error", [], "The app can’t use the key file."), ("missing", [], "The signing package is missing."),
    ("off", [], "Enable Banking is switched off")])
def test_without_keys_the_row_opens_the_set_up(site, browser, monkeypatch, state, missing, says):
    check = doctor.Check("enablebanking", state, "the key file /secret/place/key.pem can't be used")
    object.__setattr__(check, "missing_keys", missing)
    monkeypatch.setattr(doctor, "enablebanking_check", lambda *a, **k: check)
    open_page(browser, site, 390)
    browser.js("(document.querySelector('[data-add=home]').click(), 1)")
    click(browser, "Link a bank or card")
    click(browser, "Bank in Europe")
    s = sheet(browser, "Set up Enable Banking")
    browser.js("(document.querySelector('#sheet .btn.w').dataset.asked = 1, 1)")
    click(browser, "Check again")
    wait(browser, "!document.querySelector('#sheet [data-asked]')")     # answered: most of these say it before the check too
    s = wait_error(browser, says)
    assert "/secret" not in s["text"] and "http://127.0.0.1:18765" in s["text"] and not s["wide"]
    assert ("uv sync --extra enablebanking" in s["text"]) == (state == "missing" and not missing)
    monkeypatch.setattr(doctor, "enablebanking_check", lambda *a, **k: doctor.Check("enablebanking", "ok", "ready"))
    click(browser, "Check again")
    sheet(browser, "Choose your bank")


@pytest.mark.parametrize("hermes, title, names", [
    (True, "Save the app ID and the private key in Hermes",
     ["hermes config set ENABLE_BANKING_APP_ID …", "hermes config set ENABLE_BANKING_PRIVATE_KEY …"]),
    (False, "Set the app ID and the key file’s path", ["ENABLE_BANKING_APP_ID", "ENABLE_BANKING_KEY_FILE"])])
def test_the_set_up_names_the_keys_the_app_reads(site, browser, monkeypatch, hermes, title, names):
    monkeypatch.setattr(ebconnect, "setup_state", lambda: {"state": "keys", "missing": ["ENABLE_BANKING_APP_ID"], "hermes": hermes})
    open_page(browser, site, 390)
    browser.js("(document.querySelector('[data-add=home]').click(), 1)")
    click(browser, "Link a bank or card")
    click(browser, "Bank in Europe")
    text = sheet(browser, "Set up Enable Banking")["text"]
    assert title in text and ("ENABLE_BANKING_KEY_FILE" in text) != hermes
    assert browser.js("[...document.querySelectorAll('#sheet code')].slice(1).map((c) => c.textContent)") == names
    assert browser.js("document.documentElement.scrollWidth <= innerWidth && !document.querySelector('#sheet input, #sheet textarea')")


# --- the trip: the computer that runs the app ---------------------------------------------------------------------------

def test_on_this_computer_the_sheet_waits_and_moves_on_by_itself(site, browser, bank):  # noqa: F811
    open_page(browser, site)
    picker(browser)
    s = go(browser, "Waiting for Example Bank")
    assert re.search(r"Waiting until \d+:\d\d", s["text"]) and s["buttons"] == [["Open the bank’s page again", True], ["Cancel", True]]
    tab = browser.js("(({url, closed, opener}) => ({url, closed, opener}))(window.__tabs[0])")
    assert tab == {"url": "https://auth.enablebanking.com/ais/start?sessionid=x", "closed": False, "opener": None}
    parts = urlsplit(address(bank))
    c = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
    c.request("GET", f"{parts.path}?{parts.query}")
    assert c.getresponse().status == 200
    wait_toast(browser, "Connected Example Bank. Syncing 2 accounts…")
    assert browser.js(SHEET) is None
    wait(browser, "Boolean(document.querySelector('#page .eb-conn'))")
    assert [r["name"] for r in browser.js(ROWS)] == ["Example Bank"]
    deadline = time.monotonic() + 5
    while not site.synced and time.monotonic() < deadline:
        time.sleep(0.05)
    assert len(site.synced) == 1


def test_a_blocked_tab_leaves_a_link_and_cancel_ends_the_attempt(site, browser):
    open_page(browser, site)
    browser.js("(window.__blocked = true, 1)")
    picker(browser)
    s = go(browser, "Waiting for Example Bank")
    assert s["buttons"][0] == ["Open the bank’s page", True]
    link = browser.js("(({href, target, rel}) => ({href, target, rel}))(document.querySelector('#sheet .row a'))")
    assert link == {"href": "https://auth.enablebanking.com/ais/start?sessionid=x", "target": "_blank", "rel": "noopener noreferrer"}
    click(browser, "Cancel")
    wait(browser, "!document.getElementById('modal').classList.contains('on')")
    assert site.app.enablebanking.current() is None


def test_a_busy_port_shows_the_four_steps(site, browser, bank):  # noqa: F811
    with socket.socket() as s:
        s.bind(("127.0.0.1", urlsplit(eb.REDIRECT).port))
        s.listen()
        open_page(browser, site)
        picker(browser)
        got = go(browser, "Finish connecting Example Bank")
    assert "This computer can’t listen for the bank right now. Paste the address instead." in got["text"] and len(got["steps"]) == 4
    paste(browser, address(bank))
    wait_toast(browser, "Connected Example Bank. Syncing 2 accounts…")


# --- the trip: a pasted address -----------------------------------------------------------------------------------------

def steps_sheet(b, site, width=390):
    open_page(b, site, width)
    picker(b)
    go(b, "Waiting for Example Bank")
    click(b, "Signing in on another device?")
    return sheet(b, "Finish connecting Example Bank")


def test_the_four_steps_and_a_wrong_address(site, browser, bank):  # noqa: F811
    s = steps_sheet(browser, site)
    assert s["steps"] == ["Sign in at the bank and approve", "Wait for a page that won’t load", "Copy that page’s whole address", "Paste it here"]
    assert s["buttons"] == [["Finish connecting", True], ["Cancel", True]] and not s["wide"]
    click(browser, "Finish connecting")
    assert wait_error(browser, "Paste the address of the page that didn’t load.")["buttons"][0][0] == "Finish connecting"
    paste(browser, "https://bank.example/inicio")
    s = wait_error(browser, "That's a different page.")
    assert "bank.example" not in s["error"] and s["buttons"][0] == ["Finish connecting", True]
    paste(browser, address(bank))
    wait_toast(browser, "Connected Example Bank. Syncing 2 accounts…")
    everything = browser.js("document.documentElement.outerHTML + JSON.stringify({...localStorage}) + JSON.stringify({...sessionStorage})")
    assert CODE not in everything and bank.state not in everything


def test_another_device_goes_straight_to_the_steps(site, browser, monkeypatch):
    hosts, origins, name = site.app.allowed_hosts, site.app.allowed_origins, f"app.localhost:{site.port}"
    monkeypatch.setattr(site.app, "allowed_hosts", lambda: hosts() | {name})
    monkeypatch.setattr(site.app, "allowed_origins", lambda acc=None: origins(acc) | {f"http://{name}"})
    open_page(browser, site, 390, host="app.localhost")
    picker(browser)
    s = go(browser, "Finish connecting Example Bank")
    assert "One extra step, because the app runs on another computer." in s["text"] and len(s["steps"]) == 4


@pytest.mark.parametrize("case, says", [
    ("used", "This address was already used. If Example Bank isn't on Accounts, start again at the bank."),
    ("expired", "This address ran out after 10 minutes. Nothing was connected."),
    ("denied", "Example Bank says you didn't approve it. Nothing was connected."),
    ("restarted", "The app restarted while you were at the bank. Nothing was connected."),
    ("no_accounts", "Example Bank sent no accounts. Link them in the Enable Banking control panel, then start again.")])
def test_a_trip_that_fails_says_why_and_starts_again(site, browser, bank, monkeypatch, case, says):  # noqa: F811
    c = site.app.enablebanking
    old = None
    if case == "used":
        a, _ = c.begin("Example Bank", "ES")
        old = address(bank)
        c._claim(a, old)
        c._end(a, "failed", "no_accounts")
    steps_sheet(browser, site)
    url = old or address(bank)
    if case == "expired":
        c.current().mono = 0
    elif case == "denied":
        url = f"{eb.REDIRECT}?state={bank.state}&error=access_denied&error_description=%3Cb%3EX"
    elif case == "restarted":
        live = c.current()
        c.cancel(live.id)
        c._past.clear()
    elif case == "no_accounts":
        bank.hashes = []
    if case in ("expired", "restarted"):          # the page finds out by itself
        s = wait_error(browser, says)
    else:
        paste(browser, url)
        s = wait_error(browser, says)
    assert s["field"] == "" and s["buttons"] == [["Start again", True], ["Cancel", True]]
    bank.hashes = ["one", "two"]
    click(browser, "Start again")
    sheet(browser, "Waiting for Example Bank")
    assert browser.js("window.__tabs.length") == 2 and c.current().bank == "Example Bank"


def test_a_second_attempt_can_cancel_the_first(site, browser, bank):  # noqa: F811
    first, _ = site.app.enablebanking.begin("Second Bank", "ES")
    open_page(browser, site)
    picker(browser)
    click(browser, "Example Bank")
    click(browser, "Go to Example Bank")
    s = wait_error(browser, "Another bank is being connected. Finish or cancel that one first.")
    assert ["Cancel the other one", True] in s["buttons"] and browser.js("window.__tabs[0].closed")
    click(browser, "Cancel the other one")
    sheet(browser, "Waiting for Example Bank")
    assert first.status == "cancelled" and site.app.enablebanking.current().bank == "Example Bank"


def test_a_page_the_phone_reloaded_finds_its_sheet_again(site, browser, bank):  # noqa: F811
    steps_sheet(browser, site)
    open_page(browser, site, 390)
    sheet(browser, "Waiting for Example Bank")
    click(browser, "Signing in on another device?")
    paste(browser, address(bank))
    wait_toast(browser, "Connected Example Bank. Syncing 2 accounts…")
    assert browser.js("sessionStorage.length") == 0


def test_a_page_reloaded_while_the_consent_is_being_closed_still_says_how_it_ended(site, browser, bank):  # noqa: F811
    open_page(browser, site)
    picker(browser)
    go(browser, "Waiting for Example Bank")
    bank.hashes, bank.delete_fails, bank.close_takes = [], True, 6
    parts = urlsplit(address(bank))
    c = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
    c.request("GET", f"{parts.path}?{parts.query}")
    assert c.getresponse().status == 200
    open_page(browser, site)
    assert site.app.enablebanking.current().status == "finishing"
    sheet(browser, "Waiting for Example Bank")
    s = sheet(browser, "Finish connecting Example Bank")
    assert "Example Bank sent no accounts." in s["text"]
    assert "The bank may still show a consent for this app. End it on the bank's website or app." in s["text"]


# The page's own requests, bent: polls wait until window.__poll, and with `gateway` ([status, status text, body]) the
# answer to `path` is lost once and a proxy's comes instead.
BENT = """((gateway, path = 'finish') => { const real = window.fetch; window.__poll = false;
  window.fetch = async (u, o) => {
    if (String(u).includes('/enablebanking/attempt')) while (!window.__poll) await new Promise((r) => setTimeout(r, 20));
    if (!gateway || !String(u).includes('/enablebanking/' + path)) return real(u, o);
    const [status, statusText, body] = gateway;
    gateway = null;
    if (path === 'finish') await real(u, o);
    return new Response(body, {status, statusText});
  }; return 1; })"""
STILL_OPEN = "The bank may still show a consent for this app. End it on the bank's website or app."


def come_back(bank):  # noqa: F811
    """The bank sends the browser back to this computer, where the app listens."""
    parts = urlsplit(address(bank))
    c = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
    c.request("GET", f"{parts.path}?{parts.query}")
    assert c.getresponse().status == 200


def used_up(browser, site, bank, gateway=None):  # noqa: F811
    """An attempt that still waits, on a sheet that offers Start again: an older trip's address was pasted. -> the attempt"""
    c = site.app.enablebanking
    a, _ = c.begin("Example Bank", "ES")
    old = address(bank)
    c._claim(a, old)
    c._end(a, "failed", "no_accounts")
    steps_sheet(browser, site)
    browser.js(f"{BENT}({json.dumps(gateway)}, 'cancel')")
    paste(browser, old)
    s = wait_error(browser, "This address was already used.")
    assert s["buttons"] == [["Start again", True], ["Cancel", True]] and c.current().status == "waiting"
    return c.current()


def test_start_again_after_a_failure_says_what_to_do_at_the_bank_first(site, browser, bank):  # noqa: F811
    attempt = used_up(browser, site, bank)
    bank.hashes, bank.delete_fails = [], True
    come_back(bank)
    assert attempt.over.wait(5) and attempt.status == "failed"
    asked = len(bank.calls)
    click(browser, "Start again")                 # the page hasn't heard of the failure yet
    s = wait_error(browser, STILL_OPEN)
    assert "Example Bank sent no accounts." in s["error"] and s["buttons"] == [["Start again", True], ["Cancel", True]]
    browser.settled()
    assert site.app.enablebanking.current() is None and len(bank.calls) == asked, "nothing starts until the owner taps again"
    assert browser.js("window.__tabs.map((t) => [t.closed, Boolean(t.url)])") == [[False, True], [True, False]]
    bank.hashes = ["one", "two"]
    click(browser, "Start again")
    sheet(browser, "Waiting for Example Bank")
    assert site.app.enablebanking.current().status == "waiting"


def test_a_used_address_of_a_failed_sign_in_still_says_what_to_do_at_the_bank(site, browser, bank):  # noqa: F811
    steps_sheet(browser, site)
    own, attempt = address(bank), site.app.enablebanking.current()
    browser.js(f"{BENT}(null)")                    # the page's next look at the attempt never comes
    bank.hashes, bank.delete_fails = [], True
    come_back(bank)
    assert attempt.over.wait(5) and attempt.status == "failed"
    paste(browser, own)
    wait_error(browser, "This address was already used.")
    asked = len(bank.calls)
    click(browser, "Start again")
    wait_error(browser, STILL_OPEN)
    browser.settled()
    assert site.app.enablebanking.current() is None and len(bank.calls) == asked


def test_start_again_after_it_worked_shows_it_as_connected(site, browser, bank):  # noqa: F811
    attempt = used_up(browser, site, bank)
    come_back(bank)
    assert attempt.over.wait(5) and attempt.status == "done"
    click(browser, "Start again")
    wait_toast(browser, "Connected Example Bank. Syncing 2 accounts…")
    assert browser.js(SHEET) is None and site.app.enablebanking.current() is None
    assert browser.js("window.__tabs[1].closed") and browser.js("sessionStorage.length") == 0


def test_start_again_keeps_the_attempt_when_the_cancel_gets_lost(site, browser, bank):  # noqa: F811
    attempt = used_up(browser, site, bank, [502, "Bad Gateway", "<html>"])
    click(browser, "Start again")
    s = wait_error(browser, "The app didn’t confirm that the last sign-in was cancelled. Try again.")
    assert s["buttons"] == [["Start again", True], ["Cancel", True]] and browser.js("window.__tabs[1].closed")
    assert site.app.enablebanking.current() is attempt and browser.js("Object.values({...sessionStorage})") == [attempt.id]
    browser.js("(window.__poll = true, 1)")
    come_back(bank)
    wait_toast(browser, "Connected Example Bank. Syncing 2 accounts…")


def test_start_again_while_it_is_being_saved_waits_for_it(site, browser, bank, monkeypatch):  # noqa: F811
    used_up(browser, site, bank)
    held = Held(monkeypatch, bank, lambda method, path: path == "/sessions")
    try:
        come_back(bank)
        assert held.asked.wait(5)
        click(browser, "Start again")
        wait_error(browser, "Example Bank is being connected right now. Wait a moment.")
    finally:
        held.let_go()
    browser.js("(window.__poll = true, 1)")
    wait_toast(browser, "Connected Example Bank. Syncing 2 accounts…")


@pytest.mark.parametrize("where", ["choosing a bank", "renewing"])
def test_cancel_the_other_one_after_it_failed_says_to_check_at_the_bank(site, browser, bank, where):  # noqa: F811
    c = site.app.enablebanking
    if where == "renewing":
        connection(site)
    other, _ = c.begin("Second Bank", "ES", "session:other")
    open_page(browser, site, 360)
    if where == "renewing":
        browser.js("(document.querySelector('.eb-conn .eb-more').click(), 1)")
        click(browser, "Renew consent", ".eb-menu")
    else:
        picker(browser)
        click(browser, "Example Bank")
        click(browser, "Go to Example Bank")
    wait_error(browser, "Another bank is being connected. Finish or cancel that one first.")
    bank.hashes, bank.delete_fails = [], True
    c.finish(other.id, address(bank), "session:other")
    assert other.status == "failed" and other.error.endswith(STILL_OPEN)
    asked = len(bank.calls)
    click(browser, "Cancel the other one")
    s = wait_error(browser, "The other sign-in had already failed.")
    assert s["error"] == ("The other sign-in had already failed. Its bank may still show a consent for this app. "
                          "Check that bank’s website or app.") and not s["wide"]
    browser.settled()
    assert c.current() is None and len(bank.calls) == asked and browser.js("window.__tabs[1].closed")
    click(browser, "Continue")
    sheet(browser, "Waiting for Example Bank")
    assert c.current().bank == "Example Bank"


@pytest.mark.parametrize("pasting", [False, True])
def test_cancel_after_a_failure_still_says_what_to_do_at_the_bank(site, browser, bank, pasting):  # noqa: F811
    open_page(browser, site, 390)
    picker(browser)
    go(browser, "Waiting for Example Bank")
    if pasting:
        click(browser, "Signing in on another device?")
        sheet(browser, "Finish connecting Example Bank")
    browser.js(f"{BENT}(null)")
    bank.hashes, bank.delete_fails = [], True
    attempt, parts = site.app.enablebanking.current(), urlsplit(address(bank))
    c = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
    c.request("GET", f"{parts.path}?{parts.query}")
    assert c.getresponse().status == 200 and attempt.over.wait(5) and attempt.status == "failed"
    click(browser, "Cancel")                      # the page hasn't heard of the failure yet
    s = wait_error(browser, STILL_OPEN)
    assert s["title"] == "Finish connecting Example Bank" and "Example Bank sent no accounts." in s["error"]
    assert s["buttons"] == [["Start again", True], ["Cancel" if pasting else "Close", True]] and not s["wide"]
    click(browser, "Cancel" if pasting else "Close")
    wait(browser, "!document.getElementById('modal').classList.contains('on')")
    assert browser.js("sessionStorage.length") == 0


@pytest.mark.parametrize("gateway, says", [([502, "Bad Gateway", "<html>"], "Bad Gateway"), ([409, "Conflict", "<html>"], "Conflict"),
                                           ([409, "Conflict", '{"error": "Busy upstream", "code": "conflict"}'], "Busy upstream")])
@pytest.mark.parametrize("connects", [True, False])
def test_a_gateway_error_on_the_pasted_address_keeps_asking(site, browser, bank, connects, gateway, says):  # noqa: F811
    steps_sheet(browser, site)
    if not connects:
        bank.hashes, bank.delete_fails = [], True
    browser.js(f"{BENT}({json.dumps(gateway)})")
    paste(browser, address(bank))
    s = wait_error(browser, says)
    assert s["buttons"] == [["Finish connecting", True], ["Cancel", True]]
    browser.js("(window.__poll = true, 1)")
    if connects:
        wait_toast(browser, "Connected Example Bank. Syncing 2 accounts…")
    else:
        assert wait_error(browser, STILL_OPEN)["buttons"] == [["Start again", True], ["Cancel", True]]


# --- the connection's row -----------------------------------------------------------------------------------------------

def test_the_row_says_when_consent_ends(site, browser):
    connection(site, "Alpha Bank")
    connection(site, "Beta Bank", until=soon(days=9))
    connection(site, "Gamma Bank", until=soon(days=-3), status="login_required")
    connection(site, "Delta Bank", error="Partial sync: incomplete balances for 1 account(s).")
    open_page(browser, site)
    rows = {r["name"]: r for r in browser.js(ROWS)}
    assert rows["Alpha Bank"]["text"] .startswith("Synced ")
    assert re.fullmatch(r"Renew by [A-Z][a-z]{2} \d+", rows["Beta Bank"]["text"])
    assert rows["Gamma Bank"]["text"] == "Consent ended"
    says = browser.js("""[...document.querySelectorAll('.eb-more')].filter((b) => b.getAttribute('aria-label').includes('Gamma')).map((b) => { b.click();
      const t = document.querySelector('.eb-about').innerText; b.click(); return t; })""")
    assert re.fullmatch(r"Enable Banking\nConsent ended [A-Z][a-z]{2} \d+(, \d{4})?", says[0])
    assert rows["Delta Bank"]["text"].startswith("Partial sync")
    assert {n: (r["buttons"], r["dot"]) for n, r in rows.items()} == {
        n: ([f"More for {n}"], dot) for n, dot in (("Alpha Bank", "ok"), ("Beta Bank", "ok"), ("Gamma Bank", "bad"), ("Delta Bank", "bad"))}
    menus = browser.js("""Object.fromEntries([...document.querySelectorAll('.eb-conn .eb-more')].map((b) => { b.click();
      const items = [...document.querySelectorAll('.eb-menu [role=menuitem]')].map((x) => x.textContent); b.click(); return [b.getAttribute('aria-label').slice(9), items]; }))""")
    assert menus == {"Alpha Bank": ["Update", "Rename", "Renew consent", "Disconnect"], "Beta Bank": ["Renew consent", "Update", "Rename", "Disconnect"],
                     "Gamma Bank": ["Renew consent", "Rename", "Disconnect"], "Delta Bank": ["Update", "Rename", "Renew consent", "Disconnect"]}
    assert "enablebanking connect" not in browser.js("document.body.innerText")


def test_a_renewal_just_after_new_year_stays_on_one_line(site, browser):
    """In late December the day to renew by is next year's. With the year in it, the line wrapped at 1200 px (Nightly
    51265195764, the first one less than nine days from January)."""
    year = date.today().year
    noon = round(datetime(year, 12, 28, 12).timestamp() * 1000)
    ident = browser.call("Page.addScriptToEvaluateOnNewDocument", source=CLOCK % noon)["identifier"]
    try:
        connection(site, "Beta Bank", until=f"{year + 1}-01-05T12:00:00+00:00")
        open_page(browser, site, 1200)
        lines = browser.js("""(() => { const r = document.createRange(); r.selectNodeContents(document.querySelector('#page .eb-conn .grow > span:last-child'));
          return new Set([...r.getClientRects()].map((b) => Math.round(b.top))).size; })()""")
        assert ([r["text"] for r in browser.js(ROWS)], lines) == (["Renew by Jan 5"], 1)
    finally:
        browser.call("Page.removeScriptToEvaluateOnNewDocument", identifier=ident)


@pytest.mark.parametrize("width", [360, 390, 1200, 1280, 1440])
def test_the_row_looks_like_a_plaid_or_simplefin_banks(site, browser, width):
    for name, kw in (("Alpha Bank", {}), ("Beta Bank", {"until": soon(days=9)}), ("Gamma Bank", {"until": soon(days=-3), "status": "login_required"})):
        connection(site, name, **kw)
        with db.connect(site.db_path) as conn:
            logos.save_bank_logo(conn, eb.bank_id("ES", name), name, BRAND, logos.square_logo(WIDE_LOGO))
    with db.connect(site.db_path) as conn:
        conn.execute("INSERT INTO items (item_id, institution_name, provider, status, created_at, last_sync_at, access_token) "
                     "VALUES ('sf1', 'Delta Union', 'simplefin', 'active', ?, ?, '')", (db.now(), db.now()))
    open_page(browser, site, width)
    rows = browser.js("""(() => { const card = document.querySelector('.eb-conn').closest('.card');
      return [...card.querySelectorAll('.conn')].map((r) => { const at = r.getBoundingClientRect(), i = r.querySelector('.ia'), b = r.querySelector('.grow > b'), s = b.nextElementSibling;
        const box = i.getBoundingClientRect(), css = (e) => { const c = getComputedStyle(e); return [c.fontSize, c.fontWeight, c.lineHeight]; }, t = r.querySelector(':scope > button'), n = b.querySelector('.nm') || b;
        return {eb: r.classList.contains('eb-conn'), name: b.textContent, whole: n.scrollWidth <= n.clientWidth, height: at.height, end: at.right - t.getBoundingClientRect().right, img: i.querySelector('img')?.getBoundingClientRect().width ?? null,
          look: [[box.left - at.left, box.width, box.height, getComputedStyle(i).borderRadius], b.getBoundingClientRect().left - at.left, css(b), css(s)],
          button: [t.textContent, t.className, t.getBoundingClientRect().height]}; }); })()""")
    mine, others = [r for r in rows if r["eb"]], [r for r in rows if not r["eb"]]
    assert len(mine) == 3 and {r["name"] for r in others} >= {"Chase", "Delta UnionSimpleFIN"}, "all three kinds in one card"
    assert all(r["look"] == others[0]["look"] for r in rows), "the same icon, and the words in the same place"
    assert {r["img"] for r in mine} == {r["img"] for r in others if r["img"]}, "a logo as large as any other bank's"
    assert {r["end"] for r in rows} == {0}, "every button in one column"
    assert all(r["whole"] for r in mine) and max(r["height"] for r in mine) <= max(r["height"] for r in others), "two lines, like the others"
    assert all(r["button"] == ["", "eb-more", 32] for r in rows), "one dots button each, whatever the provider"


@pytest.mark.parametrize("width", [360, 390, 1440])
def test_the_dots_menu(site, browser, width):
    connection(site, "Alpha Bank", until=soon(days=9))
    open_page(browser, site, width)
    browser.js("(document.querySelector('.eb-conn').scrollIntoView({block: 'center'}), 1)")
    browser.settled()
    assert browser.js("document.documentElement.scrollWidth - innerWidth") <= 0
    more = "document.querySelector('.eb-conn .eb-more')"
    browser.js(f"({more}.focus(), {more}.click(), 1)")
    menu = browser.js("""(() => { const m = document.querySelector('.eb-menu'), r = m.getBoundingClientRect();
      return {about: m.querySelector('.eb-about').innerText, says: m.getAttribute('aria-label'), items: [...m.querySelectorAll('[role=menuitem]')].map((x) => x.textContent), box: [r.left, r.top, innerWidth - r.right, innerHeight - r.bottom], focus: document.activeElement.textContent}; })()""")
    assert menu["items"] == ["Renew consent", "Update", "Rename", "Disconnect"] and min(menu["box"]) >= 8 and menu["focus"] == "Renew consent"
    assert re.fullmatch(r"Enable Banking\nConsent until [A-Z][a-z]{2} \d+(, \d{4})?", menu["about"])
    assert menu["says"] == "Alpha Bank, " + menu["about"].replace("\n", ", ")
    key = lambda k: browser.js(f"(document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {{key: '{k}', bubbles: true, cancelable: true}})), document.activeElement.textContent)")  # noqa: E731
    assert [key("ArrowDown"), key("ArrowDown"), key("ArrowUp")] == ["Update", "Rename", "Update"]
    key("Escape")
    gone = f"(!document.querySelector('.eb-menu') && {more}.getAttribute('aria-expanded') === 'false')"
    assert browser.js(f"{gone} && document.activeElement === {more}")
    browser.js(f"({more}.click(), document.querySelector('h1, #page').dispatchEvent(new PointerEvent('pointerdown', {{bubbles: true}})), 1)")
    assert browser.js(gone)


def test_renewing_keeps_the_accounts(site, browser, bank):  # noqa: F811
    open_page(browser, site)
    a, _ = site.app.enablebanking.begin("Example Bank", "ES")
    site.app.enablebanking.finish(a.id, address(bank), None)
    with db.connect(site.db_path) as conn:
        conn.execute("UPDATE items SET status='login_required' WHERE provider='enablebanking'")
    open_page(browser, site)
    browser.js("(document.querySelector('.eb-conn .eb-more').click(), 1)")
    click(browser, "Renew consent", ".eb-menu")
    sheet(browser, "Waiting for Example Bank")
    click(browser, "Signing in on another device?")
    paste(browser, address(bank))
    wait_toast(browser, "Renewed Example Bank. Syncing 2 accounts…")
    with db.connect(site.db_path) as conn:
        assert [tuple(r) for r in conn.execute("SELECT status, removed_at FROM items WHERE provider='enablebanking'")] == [("active", None)]


def test_a_connection_from_before_0_9_picks_its_bank_once(site, browser):
    connection(site, session=None, country=None)
    open_page(browser, site)
    browser.js("(document.querySelector('.eb-conn .eb-more').click(), 1)")
    click(browser, "Renew consent", ".eb-menu")
    sheet(browser, "Renew Example Bank")
    assert browser.js("window.__tabs.length") == 0
    wait(browser, "Boolean(document.querySelector('#eb-country option[value=ES]'))")
    choose_country(browser, "ES")
    go(browser, "Waiting for Example Bank")
    assert site.app.enablebanking.current().renew == eb.digest("Example Bank")


@pytest.mark.parametrize("kind", ["closed", "manual", "failed"])
def test_disconnect(site, browser, bank, kind):  # noqa: F811
    connection(site, session=None if kind == "manual" else SESSION)
    bank.delete_fails = kind == "failed"
    open_page(browser, site, 390)
    browser.js("(document.querySelector('.eb-conn .eb-more').click(), 1)")
    click(browser, "Disconnect", ".eb-menu")
    s = sheet(browser, "Disconnect Example Bank?")
    assert "Its 2 accounts stop counting in your totals. Their history stays here." in s["text"]
    assert ("The app also asks Enable Banking to close its access at the bank." in s["text"]) == (kind != "manual")
    assert ("end the consent on the bank’s website or app" in s["text"]) == (kind == "manual")
    assert ("The app has no stored session ID for this connection" in s["text"]) == (kind == "manual")
    assert browser.js("document.activeElement.textContent") == "Cancel"
    click(browser, "Disconnect")
    wait_toast(browser, {"closed": "Enable Banking closed the app's access.", "manual": "End the consent on the bank's website or app too.",
                         "failed": "Disconnected here, but the bank didn't confirm."}[kind])
    wait(browser, "((rows) => rows.length > 0 && rows.every((r) => r.classList.contains('removed')))"
                  "([...document.querySelectorAll('.eb-conn')])")            # none while the page is being drawn again
    assert [(r["text"], r["buttons"]) for r in browser.js(ROWS)] == [("Disconnected", [])]
    assert problems(browser) == []


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_a_sign_in_still_being_saved_is_told_until_ok_on_a_phone(site, browser, bank, monkeypatch, theme):  # noqa: F811
    connection(site)
    c = site.app.enablebanking
    other, _ = c.begin("Example Bank", "ES", "session:other")
    held = Held(monkeypatch, never_closes(bank, SESSION), lambda method, path: path == "/sessions")
    t, _ = in_background(lambda: c.finish(other.id, address(bank), "session:other"))
    try:
        assert held.asked.wait(5)
        open_page(browser, site, 360, theme)
        # A toast that leaves by itself does so after 6 seconds: here at once.
        browser.js("(() => { const real = window.setTimeout; window.setTimeout = (f, ms, ...a) => real(f, ms === 6000 ? 0 : ms, ...a); return 1; })()")
        browser.js("(document.querySelector('.eb-conn .eb-more').click(), 1)")
        click(browser, "Disconnect", ".eb-menu")
        sheet(browser, "Disconnect Example Bank?")
        click(browser, "Disconnect")
        wait_toast(browser, STILL_SAVING["message"])
        browser.settled()
        browser.still("#toast")
        box = browser.js("""(() => { const t = document.getElementById('toast'), r = t.getBoundingClientRect(), ok = t.querySelector('button');
          const o = ok.getBoundingClientRect(); return {on: t.classList.contains('on'), left: r.left, right: r.right, top: r.top,
            ok: ok.textContent, inside: o.left >= r.left && o.right <= r.right && o.bottom <= r.bottom,
            cut: t.scrollWidth > t.clientWidth + 1, page: document.documentElement.scrollWidth}; })()""")
        assert box["on"] and box["ok"] == "OK" and box["inside"] and not box["cut"], box
        assert box["left"] >= 0 and box["right"] <= 360 and box["top"] >= 0 and box["page"] <= 360, box
        if os.environ.get("HF_SHOTS"):
            browser.screenshot(f"{os.environ['HF_SHOTS']}/disconnect-saving-360-{theme}.png")
        click(browser, "OK", "#toast")
        wait(browser, f"{TOAST} === ''")
    finally:
        held.let_go()
        t.join(5)
    assert problems(browser) == []


def test_an_ordinary_disconnect_message_stays_until_ok(site, browser, bank):  # noqa: F811
    connection(site)
    open_page(browser, site, 360)
    # A toast that leaves by itself does so after 6 seconds: here at once.
    browser.js("(() => { const real = window.setTimeout; window.setTimeout = (f, ms, ...a) => real(f, ms === 6000 ? 0 : ms, ...a); return 1; })()")
    browser.js("(document.querySelector('.eb-conn .eb-more').click(), 1)")
    click(browser, "Disconnect", ".eb-menu")
    sheet(browser, "Disconnect Example Bank?")
    click(browser, "Disconnect")
    says = "Enable Banking closed the app's access. Check the bank's website or app to make sure the consent ended there too."
    wait_toast(browser, says)
    browser.settled()
    assert says in browser.js(TOAST)
    click(browser, "OK", "#toast")
    wait(browser, f"{TOAST} === ''")
