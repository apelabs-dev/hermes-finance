"""#47's sections on screen, in headless Chrome over the real app and SQLite: the sheet's "Leave out of some sections" and its
switches, the card's group for them, each page's "accounts left out" line, and an account left out of the Transactions
list picked in the filter. The demo database plus the synthetic business bank of hidden_bank.py."""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import pytest

import hidden_bank as hb
from cdp import find_chrome
from hermes_finance import db, goals, insights, visibility
from test_browser_hide_account import (CARD, PAGES, T, base, browser, click, go, hide, open_accounts, saved,  # noqa: F401
                                       sheet_open, site, text)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import audit_numbers  # noqa: E402

pytestmark = pytest.mark.skipif(find_chrome() is None, reason="Chrome is not installed")
SECTION_OF = {"Budgets": "budgets", "Spending": "spending", "Bills": "bills", "Goals": "goals", "Investments & debt": "investments",
              "Transactions": "transactions"}
SWITCHES = "Object.fromEntries([...document.querySelectorAll('#sheet .tgl')].map((s) => [s.dataset.section, s.getAttribute('aria-checked') === 'true']))"
VISIBLE = "(() => { const e = document.querySelector('#sheet .actsecs'); return Boolean(e && e.offsetParent); })()"


def leave_out(srv, sections, *ids):
    conn = db.connect(srv.db)
    visibility.change(conn, leave_out={s: ids for s in sections})
    conn.close()


def group_of(b, account):
    return next(k for k, ids in b.js(CARD).items() if account in ids)


def test_an_account_is_left_out_of_two_sections_from_settings(browser, site):  # noqa: F811
    b = browser
    go(b, site, "settings")
    figures = """Promise.all(['/api/overview', '/api/budgets'].map((u) => fetch(u).then((r) => r.json()))).then(([o, g]) =>
      ({spent: o.summary.mtd, worth: o.net_worth.net, budgets: g.categories.reduce((n, c) => n + c.spend, 0)}))"""
    before = b.js(figures)
    click(b, f"[data-account={hb.CARD}]")
    assert b.js("[...document.querySelectorAll('#sheet [role=radio] b')].map((e) => e.textContent)") == [
        "Count everywhere", "Leave out of some sections", "Hide everywhere"]
    assert not b.js(VISIBLE)
    b.js("document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key: 'ArrowDown', bubbles: true}))")
    assert b.js("document.activeElement.dataset.want") == "some" and b.js(VISIBLE)
    # the names and their order are the server's; on = it counts there
    assert b.js("[...document.querySelectorAll('#sheet .tgl')].map((s) => [s.dataset.section, s.getAttribute('aria-label')])") == [
        [k, v] for k, v in visibility.SECTIONS.items()]
    assert b.js(SWITCHES) == dict.fromkeys(visibility.SECTIONS, True)
    # an arrow key on a switch is not the choices' own
    b.js("(() => { const s = document.querySelector('#sheet .tgl'); s.focus(); "
         "s.dispatchEvent(new KeyboardEvent('keydown', {key: 'ArrowDown', bubbles: true})); })()")
    assert b.js("document.querySelector('#sheet [role=radio][aria-checked=true]').dataset.want") == "some"
    for s in ("budgets", "spending"):
        click(b, f"#sheet .tgl[data-section={s}]")
    assert saved(site, "left_out.budgets") == []                                     # nothing is saved until Save
    click(b, "#sheet .btn.w")
    assert b.until("document.getElementById('toast').textContent.includes('Zqx Company Card is left out of Spending and Budgets.')")
    assert not sheet_open(b) and group_of(b, hb.CARD).startswith("Left out of some sections · ")
    assert text(b, f"[data-account={hb.CARD}] .actsub") == "Not in Spending or Budgets"
    assert b.js("document.activeElement.dataset.account") == hb.CARD
    assert saved(site, "left_out.budgets") == saved(site, "left_out.spending") == [hb.CARD] and saved(site) == []
    after = b.js(figures)
    assert after["worth"] == before["worth"] and after["spent"] < before["spent"] and after["budgets"] < before["budgets"]
    # opened again: as saved. Every switch on is "Count everywhere"
    click(b, f"[data-account={hb.CARD}]")
    assert b.js("document.activeElement.dataset.want") == "some"
    assert [k for k, on in b.js(SWITCHES).items() if not on] == ["spending", "budgets"]
    for s in ("budgets", "spending"):
        click(b, f"#sheet .tgl[data-section={s}]")
    click(b, "#sheet .btn.w")
    assert b.until("document.getElementById('toast').textContent.includes('counts in your totals again')")
    assert group_of(b, hb.CARD).startswith("Counted everywhere · ") and saved(site, "left_out.budgets") == []
    assert b.js(figures) == before
    assert b.problems() == []


def test_hidden_wins_and_the_sections_come_back(browser, site):  # noqa: F811
    b = browser
    leave_out(site, ["bills"], hb.CARD)
    hide(site, hb.CARD)
    go(b, site, "settings")
    assert group_of(b, hb.CARD) == "Hidden everywhere · 1"
    assert text(b, f"[data-account={hb.CARD}] .actsub") == "Credit card · Zqx Business Bank"
    click(b, f"[data-account={hb.CARD}]")
    click(b, "#sheet [data-want=some]")
    assert [k for k, on in b.js(SWITCHES).items() if not on] == ["bills"]
    click(b, "#sheet .btn.w")
    assert b.until("document.getElementById('toast').textContent.includes('is left out of Bills.')")
    assert saved(site) == [] and text(b, f"[data-account={hb.CARD}] .actsub") == "Not in Bills"
    assert b.problems() == []


def test_net_worth_custom_is_the_sheets_own_selection(browser, site):  # noqa: F811
    b = browser
    go(b, site, "settings")
    click(b, f"[data-account={hb.CARD}]")
    click(b, "#sheet [data-want=some]")
    click(b, "#sheet .tgl[data-section=networth_custom]")
    click(b, "#sheet .btn.w")
    assert b.until("document.getElementById('toast').textContent.includes('is left out of Net worth (Custom).')")
    conn = db.connect(site.db)
    assert hb.CARD in insights.networth_excluded(conn)
    conn.close()
    assert b.js("fetch('/api/accounts').then((r) => r.json()).then((d) => d.networth_excluded)").count(hb.CARD) == 1


@pytest.mark.parametrize("page,name", [p for p in PAGES if p[1] in SECTION_OF])
def test_a_page_counts_its_own_section_and_the_hidden_ones(browser, site, page, name):  # noqa: F811
    b, mine = browser, SECTION_OF[name]
    leave_out(site, [s for s in visibility.SECTIONS if s != mine], hb.CHECKING)
    go(b, site, page)
    assert b.js("[...document.querySelectorAll('.actout')].map((e) => [e.hidden, e.textContent])") == [[True, ""]]   # other sections only
    leave_out(site, [mine], hb.CHECKING)
    go(b, site, page)
    assert text(b, ".actout") == "1 account left out"            # its SimpleFIN copy isn't a second one
    hide(site, hb.CARD)
    leave_out(site, [mine], hb.CARD)                               # hidden and left out: still one account
    go(b, site, page)
    assert text(b, ".actout") == "2 accounts left out"
    click(b, ".actout button")
    rows = b.js(f"(() => {{ {T} return [...document.querySelectorAll('#sheet .actrow')].map((r) => [T(r.querySelector('.nm')), T(r.querySelector('.actsub'))]); }})()")
    assert rows == [["Zqx Operating", f"Left out of {name}"], ["Zqx Company Card", "Hidden everywhere"]]
    assert b.problems() == []


def test_the_overviews_goals_tile_counts_the_accounts_goals_counts(browser, site):  # noqa: F811
    b, figure = browser, "document.querySelector('#page .gtile .big').textContent"
    conn = db.connect(site.db)
    goals.create(conn, {"kind": "monthly", "target": 500}, date.today())            # the tile shows the month's net
    conn.close()
    go(b, site, "overview")
    before = b.js(figure)
    leave_out(site, ["spending", "budgets"], hb.CHECKING)          # other sections: the tile stays
    go(b, site, "overview")
    assert b.js(figure) == before
    leave_out(site, ["goals"], hb.CHECKING)
    go(b, site, "overview")
    net = b.js("fetch('/api/goals').then((r) => r.json()).then((d) => d.cashflow[d.cashflow.length - 1].net)")
    assert b.js(figure) != before and audit_numbers.money(b.js(figure)) == net
    assert b.problems() == []


def test_an_account_left_out_of_the_list_shows_when_it_is_picked(browser, site):  # noqa: F811
    b = browser
    leave_out(site, ["transactions"], hb.CARD)
    go(b, site, "transactions?window=all")
    assert not b.js("/Zqx (Supplies|Lunch)/.test(document.querySelector('#page table').textContent)")
    open_accounts(b)
    assert b.js("document.querySelector('.tfaccts .tfh2')") is None                 # it isn't hidden from any total
    click(b, f".tfaccts [data-account={hb.CARD}] input")
    click(b, ".tfft .btn.w")
    assert b.until("Boolean(document.querySelector('.acthid'))")
    assert text(b, ".acthid") == ("Zqx Company Card is left out of this list, so its payments show only when you pick it. Change")
    assert b.js("[...document.querySelectorAll('#page tr[data-tid]')].every((r) => r.textContent.includes('Zqx'))")
    assert b.js("document.querySelector('.actout').offsetParent === null")
    assert b.problems() == []


@pytest.mark.parametrize("theme", ["dark", "light"])
@pytest.mark.parametrize("width", [1440, 390, 360])
def test_the_switches_fit(browser, site, width, theme):  # noqa: F811
    b = browser
    leave_out(site, list(visibility.SECTIONS)[:6], hb.CARD)
    go(b, site, "settings", width, theme)
    sel = json.dumps(f"[data-account={hb.CARD}]")
    row = b.js(f"(() => {{ const r = document.querySelector({sel}), s = r.querySelector('.actsub'); "
               "return {cut: s.scrollWidth > s.clientWidth + 1, wide: document.documentElement.scrollWidth - innerWidth}; })()")
    assert row == {"cut": False, "wide": 0} or row["wide"] < 0 and not row["cut"], row
    click(b, f"[data-account={hb.CARD}]")
    b.still("#sheet")
    got = b.js("""(() => { const s = document.getElementById('sheet'), box = s.getBoundingClientRect(), r = (e) => e.getBoundingClientRect();
      const rows = [...s.querySelectorAll('.actsecs .srow')], tg = rows.map((x) => r(x.querySelector('.tgl')));
      const names = rows.map((x) => r(x.querySelector('.grow > b')));
      return {rows: rows.length, rights: new Set(tg.map((t) => Math.round(t.right))).size, lefts: new Set(names.map((n) => Math.round(n.left))).size,
        out: tg.filter((t) => t.right > box.right).length, wrapped: rows.filter((x, i) => tg[i].top > r(x.querySelector('.grow')).bottom).length,
        centred: rows.every((x, i) => { const g = r(x.querySelector('.grow')); return Math.abs((g.top + g.bottom) - (tg[i].top + tg[i].bottom)) <= 2; }),
        short: Math.min(...rows.map((x) => r(x).height)), side: s.scrollWidth - s.clientWidth}; })()""")
    assert got["rows"] == 7 and got["rights"] == got["lefts"] == 1 and got["centred"], got
    assert got["out"] == got["wrapped"] == 0 and got["side"] <= 0 and got["short"] >= 40, got
    assert b.problems() == []
