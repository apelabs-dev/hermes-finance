"""Issue #41 in headless Chrome: a second login at an already-connected bank, and two logins read as two connections.

Plaid's script never loads here: the stub stands in for it and drives SELECT_INSTITUTION / onExit the way Link does.
The link-token route is stubbed in the page too (it saves a slot in the real app), so no server Plaid client is needed.
Synthetic data only.
"""

from __future__ import annotations

from datetime import date

import pytest

import demo_data
from cdp import Chrome, Server, find_chrome
from hermes_finance import db

pytestmark = pytest.mark.skipif(find_chrome() is None, reason="Chrome is not installed")

STUB = r"""
window.__calls = [];
window.__link = {opens: 0, exits: 0, handlers: []};
window.Plaid = {create: (o) => {
  const h = {
    open: () => { window.__link.opens++; window.__calls.push(['open', o.token]); },
    exit: () => { window.__link.exits++; if (o.onExit) o.onExit(null, {}); },
    destroy: () => {},
  };
  h.select = (id, name) => o.onEvent('SELECT_INSTITUTION', {institution_id: id, institution_name: name});
  window.__link.handlers.push(h);
  return h;
}};
window.__select = (id, name) => window.__link.handlers[window.__link.handlers.length - 1].select(id, name);
const _fetch = window.fetch;
window.fetch = (url, opts) => {
  if (String(url).startsWith('/api/link_token')) {
    window.__calls.push([String(url), opts && opts.body ? JSON.parse(opts.body) : null]);
    return Promise.resolve(new Response(JSON.stringify({link_token: 'link-test'}), {status: 200,
      headers: {'Content-Type': 'application/json'}}));
  }
  return _fetch(url, opts);
};
"""
SETTLE = "new Promise((r) => setTimeout(r, 400))"


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    path = tmp_path_factory.mktemp("multi") / "finance.db"
    conn = db.connect(path)
    today = date(2026, 9, 26)
    demo_data.build(conn, today=today)
    # A second login at Nova: its own Item and account, as a real second link would store them.
    with conn:
        conn.execute(
            """INSERT INTO items (item_id, institution_id, institution_name, access_token, status, products,
                   created_at, last_sync_at) VALUES ('demo_nova_2', 'ins_demo_nova', 'Nova',
                   'access-production-demo-nova-2', 'active', '["transactions"]', ?, ?)""",
            (db.now(), db.now()))
        conn.execute(
            """INSERT INTO accounts (account_id, item_id, name, mask, type, subtype, current_balance, iso_currency,
                   updated_at) VALUES ('acc_nova_chk2', 'demo_nova_2', 'Second Login Checking', '5150',
                   'depository', 'checking', 750.0, 'USD', ?)""", (db.now(),))
    conn.close()
    srv = Server(path, today=today)
    yield srv
    srv.close()


@pytest.fixture(scope="module")
def browser():
    with Chrome() as b:
        b.call("Page.addScriptToEvaluateOnNewDocument", source=STUB)
        yield b


def accounts(browser, site, width=1440, height=900):
    browser.size(width, height)
    browser.goto(f"{site.url}/#/accounts")
    browser.settle()
    browser.js(f"(async () => {{ await {SETTLE}; }})()")


OPEN_LINK_SHEET = """(async () => {
  document.querySelector('[data-add=home]').click();
  await new Promise((r) => setTimeout(r, 150));
  [...document.querySelectorAll('#sheet button')].find((b) => /Link a bank or card/.test(b.textContent)).click();
  await new Promise((r) => setTimeout(r, 150));
  [...document.querySelectorAll('#sheet button')].find((b) => b.textContent === 'Continue with Plaid').click();
  await new Promise((r) => setTimeout(r, 150));
})()"""


def click(browser, text):
    browser.js(f"[...document.querySelectorAll('#sheet button')].find((b) => b.textContent === {text!r}).click()")


def settle(browser, n=1):
    browser.js(f"(async () => {{ await {SETTLE}; }})()")


def test_the_connection_sheet_offers_add_another_account(browser, site):
    accounts(browser, site)
    browser.js(OPEN_LINK_SHEET)
    buttons = browser.js("[...document.querySelectorAll('#sheet button')].map((b) => b.textContent)")
    assert "Add another account" in buttons
    assert "Connect a different bank" not in buttons
    assert browser.js("[...document.querySelectorAll('#sheet .duplist button')].every((b) => b.textContent === 'Update')")
    assert browser.problems() == []


def test_a_connected_bank_asks_instead_of_refusing_the_whole_bank(browser, site):
    accounts(browser, site)
    browser.js(OPEN_LINK_SHEET)
    browser.js("window.__calls = []; window.__link.opens = 0; window.__link.exits = 0")
    click(browser, "Add another account")
    settle(browser)
    assert browser.js("window.__link.opens") == 1

    browser.js("window.__select('ins_demo_chase', 'Chase')")
    settle(browser)

    text = browser.js("document.querySelector('#sheet').innerText")
    assert "Chase is already connected" in text, text
    assert "Add a different login" in text and "Cancel" in text, text
    # the copy says what is fine, what is undone, and what Reconnect is for
    assert "A different login at the same bank" in text, text
    assert "Reconnect" in text and "undone" in text, text
    # 3 demo banks + this test's second Nova login = 4 of 10 used
    assert "6 of 10 Plaid connections are left" in text, text
    assert browser.js("window.__link.exits") == 1

    # Cancel: nothing is exchanged and Link never reopens
    click(browser, "Cancel")
    settle(browser)
    assert browser.js("document.querySelector('#modal').classList.contains('on')") is False
    assert browser.js("window.__link.opens") == 1
    assert [c for c in browser.js("window.__calls") if c[0] == "/api/exchange"] == []
    assert browser.problems() == []


def test_add_a_different_login_reopens_link_without_asking_again(browser, site):
    accounts(browser, site)
    browser.js(OPEN_LINK_SHEET)
    browser.js("window.__calls = []; window.__link.opens = 0; window.__link.exits = 0")
    click(browser, "Add another account")
    settle(browser)
    browser.js("window.__select('ins_demo_chase', 'Chase')")
    settle(browser)
    click(browser, "Add a different login")
    settle(browser, 2)

    assert browser.js("window.__link.opens") == 2
    assert browser.js("document.querySelector('#modal').classList.contains('on')") is False
    assert len([c for c in browser.js("window.__calls") if c[0] == "/api/link_token"]) == 2

    # this attempt is deliberate: selecting the same bank again goes on to the login, no second dialog
    browser.js("window.__select('ins_demo_chase', 'Chase')")
    settle(browser)
    assert browser.js("window.__link.exits") == 1
    assert browser.js("document.querySelector('#modal').classList.contains('on')") is False
    assert browser.problems() == []


def test_two_logins_at_one_bank_read_as_two_connections(browser, site):
    accounts(browser, site)
    rows = browser.js("[...document.querySelectorAll('#page .conn .grow > b')].map((b) => b.textContent)")
    assert "Nova" in rows and "Nova · login 2" in rows, rows
    side = browser.js("[...document.querySelectorAll('#banks .bank > .row .link .nm')].map((n) => n.textContent)")
    assert "Nova" in side and "Nova · login 2" in side, side
    browser.js(OPEN_LINK_SHEET)
    names = browser.js("[...document.querySelectorAll('#sheet .duplist .conn .grow b')].map((b) => b.textContent)")
    assert sorted(names) == ["Chase", "Nova", "Nova · login 2", "U.S. Bank"], names
    assert browser.problems() == []
