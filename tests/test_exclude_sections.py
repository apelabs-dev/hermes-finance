"""#47 part 2: an account left out of chosen sections. It leaves the figures of those sections, to the cent, and every other
section answers exactly as before.

As in test_hide_account.py nothing is sampled: every GET route and every agent read tool is asked with the business bank
(hidden_bank.py) left out of one section at a time, and FOLLOWS says which part of which answer follows which section."""

from __future__ import annotations

import json
import shutil
import sqlite3

import pytest

import test_simplefin_sync as sf
from agent_tools import TODAY, plugin_ctx, run_cli
from factory import acct, basic, cap, tx
from hermes_finance import (api, bills, chat, cli, config, db, features, goals, insights, manual, reads, simplefin_sync, tooldefs,
                            valuation, visibility)
from hidden_bank import BANK, CARD, CHECKING, HIDDEN, LOAN, MARK, SHARED, differences, pair_of_databases
from test_hide_account import P, S, change, demo, every_answer, every_tool, financed, no_logo_fetches, pick, twin  # noqa: F401

SECTIONS = tuple(visibility.SECTIONS)
WHOLE = ("",)
# {section: {route or tool: the parts of its answer that follow the section}}. "" is the whole answer.
FOLLOWS = {
    "spending": {
        "/api/overview": (".cashflow", ".categories", ".category_history", ".pace", ".spend_groups", ".summary"),
        "/api/reports/spending": WHOLE, "/api/reports/cashflow": WHOLE, "/api/reports/forecast": WHOLE,
        "finance_spend": WHOLE, "finance_cashflow": WHOLE, "finance_budget_status": (".spending",),
        "finance_reports_spending": WHOLE, "finance_reports_cashflow": WHOLE, "finance_reports_forecast": WHOLE},
    "budgets": {
        "/api/overview": (".alerts", ".budgets"), "/api/budgets": WHOLE, "/api/categories/page": (".categories", ".groups"),
        "/api/counts": (".over",),
        "finance_budget_status": (".caps", ".group_rest", ".totals", ".uncapped"), "finance_categories": WHOLE},
    "bills": {
        "/api/overview": (".bills", ".recurring_totals", ".upcoming"), "/api/recurring": WHOLE, "/api/counts": (".recurring",),
        "/api/bills-calendar": WHOLE, "/api/bills/lookup": WHOLE, "finance_bills": WHOLE},
    "goals": {"/api/overview": (".goals",), "/api/goals": WHOLE, "finance_goals": WHOLE},
    "investments": {
        "/api/overview": (".cards_due", ".debt", ".investments"), "/api/investments": WHOLE, "/api/debt": WHOLE,
        "finance_loans": WHOLE, "finance_holdings": WHOLE},
    "transactions": {
        "/api/overview": (".recent",), "/api/transactions": WHOLE, "/api/tags": WHOLE,
        "/api/counts": (".review", ".transactions"), "finance_transactions": WHOLE},
}
# which accounts are left out of what: the settings' own answers
SAYS_SO = {"/api/accounts/visibility": (".accounts",), "finance_account_visibility": (".counted",)}
# What only "hide everywhere" changes: the full net worth, the Accounts page, matching a manual account's payments, and
# suggested rules (they file a payment, whatever counts it)
NO_SECTION = {
    "/api/overview": (".net_worth",), "/api/accounts": WHOLE, "/api/manual": WHOLE, "/api/manual/match": WHOLE,
    "/api/settings": (".excluded_accounts", ".networth_excluded"), "/api/accounts/visibility": WHOLE, "/api/rules": (".suggestions",),
    "finance_networth": WHOLE, "finance_status": WHOLE, "finance_rules": (".suggestions",), "finance_account_visibility": WHOLE,
}


@pytest.fixture(scope="module")
def answers(tmp_path_factory):
    """{"counted" | "hidden" | a section: every answer with the business bank there, and the database's path}."""
    from hermes_finance import logos
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(logos, "_vendor_worker", lambda *a, **k: None)
        folder = tmp_path_factory.mktemp("sections")
        _, business = pair_of_databases(folder)
        conn = db.connect(business)
        for n, (account_id, item) in enumerate(((CARD, "zqx_item"), (SHARED, "demo_nova"))):      # one for Recent activity
            tx(conn, TODAY.isoformat(), 31.5 + n, f"Zqx Today {n}", cat="Groceries", account_id=account_id, item_id=item)
        visibility.change(conn, count_in={s: HIDDEN for s in SECTIONS})          # Custom starts without the investments
        conn.close()
        out = {}
        for name in ("counted", "hidden", *SECTIONS):
            path = folder / name / "finance.db"
            config.ensure_data_dir(path.parent)
            with sqlite3.connect(business) as src, sqlite3.connect(path) as to:
                src.backup(to)
            if name != "counted":
                assert change(path, **({"hide": HIDDEN} if name == "hidden" else {"leave_out": {name: HIDDEN}}))
            out[name] = ({**every_answer(path), **every_tool(path)}, path)
        yield out


def under(d, prefixes):
    return any(p == "" or d.startswith((p + ".", p + "[", p + ":")) for p in prefixes)


@pytest.mark.parametrize("section", FOLLOWS)
def test_a_section_answers_as_if_the_account_wasnt_there_and_every_other_one_as_before(answers, section):
    before, hidden, got = (answers[k][0] for k in ("counted", "hidden", section))
    follows, wrong, moved = FOLLOWS[section], [], {}
    for key, answer in got.items():
        mine = follows.get(key[0], ())
        for d in differences(before[key], answer):
            if under(d, mine):
                moved.setdefault(key[0], set()).update(p for p in mine if under(d, (p,)))
            elif not under(d, SAYS_SO.get(key[0], ())):
                wrong.append(f"{key} doesn't follow {section}, but moved: {d}")
        wrong += [f"{key} still counts it: {d}" for d in differences(hidden[key], answer) if under(d, mine)]
    assert not wrong, "\n".join(wrong)
    assert moved == {k: set(v) for k, v in follows.items()}                     # every part listed really counted the bank


def test_what_hiding_changes_belongs_to_a_section_or_is_listed(answers):
    before, hidden = answers["counted"][0], answers["hidden"][0]
    loose = [f"{key} {d}" for key in before for d in differences(before[key], hidden[key])
             if not under(d, NO_SECTION.get(key[0], ())) and not any(under(d, f.get(key[0], ())) for f in FOLLOWS.values())]
    assert not loose, "\n".join(loose)


def test_custom_net_worth_leaves_it_out_and_the_full_one_doesnt(answers):
    before, hidden, got = (answers[k][0] for k in ("counted", "hidden", visibility.CUSTOM))
    allowed = {"/api/overview": (".net_worth.custom",), "/api/settings": (".networth_excluded",),
               "/api/accounts": (".net_worth.custom", ".net_worth.breakdown", ".net_worth.history", ".networth_excluded"),
               "finance_networth": (".custom", ".groups", ".history"), **SAYS_SO}
    asked = json.dumps({"custom": True})
    wrong = [f"{key} {d}" for key in before for d in differences(before[key], got[key])
             if not under(d, allowed.get(key[0], ())) and '"custom": true' not in key[1]]
    assert not wrong, "\n".join(wrong)
    worth = lambda a: a["/api/accounts", "{}"]["net_worth"]  # noqa: E731
    for k in ("assets", "debts", "net"):
        assert worth(got)["custom"][k] == worth(hidden)["custom"][k] != worth(before)["custom"][k]
        assert worth(got)[k] == worth(before)[k] != worth(hidden)[k]
        assert got["finance_networth", asked][k] == hidden["finance_networth", asked][k]
    points = {h["date"]: h["custom_net"] for h in worth(hidden)["history"]}
    assert points
    for h, b in zip(worth(got)["history"], worth(before)["history"], strict=True):
        assert h["net"] == b["net"] and h["custom_net"] == points.get(h["date"], h["custom_net"]), h["date"]


def test_counting_it_again_brings_every_answer_back(answers, tmp_path):
    path = tmp_path / "finance.db"
    shutil.copy(answers["spending"][1], path)
    assert change(path, leave_out={s: HIDDEN for s in SECTIONS})
    # hidden everywhere wins, whatever the sections say, and they are kept for when it counts again
    change(path, hide=HIDDEN)
    hidden = answers["hidden"][0]
    got = {**every_answer(path), **every_tool(path)}
    own = {"/api/accounts": (".net_worth", ".networth_excluded"), "/api/settings": (".networth_excluded",),
           "/api/overview": (".net_worth.custom.excluded",), "/api/accounts/visibility": (".accounts",),
           "finance_networth": (".custom.excluded",)}
    assert [f"{k} {d}" for k in got for d in differences(hidden[k], got[k]) if not under(d, own.get(k[0], ()))] == []
    change(path, unhide=HIDDEN)
    conn = db.connect(path)
    assert set(visibility.left_out(conn)[CHECKING]) == set(SECTIONS)
    conn.close()
    assert change(path, count_in={s: HIDDEN for s in SECTIONS})
    after = {**every_answer(path), **every_tool(path)}
    assert [f"{k} {d}" for k, a in answers["counted"][0].items() for d in differences(a, after[k])] == []


# --- to the cent, one account and one section at a time -----------------------------------------------------------------------

@pytest.fixture
def two(conn):
    """A household and a side business, one purchase each this month: $40.25 and $60.50 of groceries."""
    basic(conn)
    acct(conn, "acc_biz", name="Side Business", current=9000.0, mask="7777")
    day = f"{TODAY:%Y-%m}-10"
    tx(conn, day, 40.25, "Market", cat="Groceries", tid="t_home")
    tx(conn, day, 60.5, "Wholesale", cat="Groceries", account_id="acc_biz", tid="t_biz")
    cap(conn, "Groceries", 500)
    return conn


def figures(conn):
    d = api.overview(conn, {}, TODAY)
    month = f"{TODAY:%Y-%m}"
    return {"spending": d["summary"]["mtd"],
            "report": reads.spend(conn, reads.parse_filters(conn, TODAY, month=month, spending=True), TODAY)["total"],
            "budgets": next(c for c in d["budgets"]["categories"] if c["category"] == "Groceries")["spend"],
            "status": next(c for c in reads.budget_status(conn, month, TODAY)["caps"] if c["category"] == "Groceries")["spent"],
            "list": api.transactions(conn, {"month": month}, TODAY)["sum"]}


ALL = {"spending": 100.75, "report": 100.75, "budgets": 100.75, "status": 100.75, "list": 100.75}


@pytest.mark.parametrize("sections, out", [
    (["spending"], ("spending", "report")), (["budgets"], ("budgets", "status")), (["transactions"], ("list",)),
    (["spending", "budgets"], ("spending", "report", "budgets", "status")), (["bills", "goals", "investments"], ())])
def test_budgets_and_spending_can_differ(two, sections, out):
    assert figures(two) == ALL
    assert visibility.change(two, leave_out={s: ["acc_biz"] for s in sections})
    assert figures(two) == {**ALL, **{k: 40.25 for k in out}}
    assert not visibility.change(two, leave_out={s: ["acc_biz"] for s in sections})           # already so
    visibility.change(two, hide=["acc_biz"])
    assert figures(two) == {k: 40.25 for k in ALL}
    visibility.change(two, unhide=["acc_biz"])
    assert figures(two) == {**ALL, **{k: 40.25 for k in out}}


def test_a_payment_is_still_found_by_its_accounts_name_and_can_be_edited(two):
    visibility.change(two, leave_out={"transactions": ["acc_biz"]})
    get = lambda **p: api.transactions(two, p, TODAY)  # noqa: E731
    assert [r["transaction_id"] for r in get()["rows"]] == ["t_home"]
    assert [r["transaction_id"] for r in get(account=["acc_biz"])["rows"]] == ["t_biz"]
    facet = get(facets="1")["facets"]["accounts"]
    assert {a["id"]: (a["state"], a["left_out"]) for a in facet} == {"acc_chk": ("counted", []),
                                                                     "acc_biz": ("counted", ["transactions"])}
    listed = lambda **kw: [r["transaction_id"] for r in reads.txns(  # noqa: E731
        two, reads.parse_filters(two, TODAY, default_period="all", **kw), TODAY)["rows"]]
    assert listed() == ["t_home"] and listed(account="Side Business") == ["t_biz"]
    visibility.change(two, leave_out={"spending": ["acc_biz"]})
    with pytest.raises(reads.ReadError, match="no account matches"):                  # spend by account follows Spending
        reads.parse_filters(two, TODAY, account="Side Business", spending=True)


def test_a_tracked_bill_follows_the_account_that_pays_it(conn):
    basic(conn)
    acct(conn, "acc_biz", name="Side Business", current=9000.0, mask="7777")
    tid = tx(conn, "2026-09-05", 80.0, "Quiet Hosting", cat="Other", account_id="acc_biz")
    start = lambda: bills.plan(conn, TODAY, "track", transaction_id=tid, every="1m")  # noqa: E731
    bills.apply(conn, start(), TODAY)
    names = lambda **kw: [r["merchant"] for r in insights.recurring(conn, TODAY, **kw)["items"]]  # noqa: E731
    assert names() == names(section="spending") == ["Quiet Hosting"]
    visibility.change(conn, leave_out={"bills": ["acc_biz"]})
    assert names() == [] and names(section="spending") == ["Quiet Hosting"]
    with pytest.raises(bills.BillError, match="left out of Bills"):
        start()
    visibility.change(conn, count_in={"bills": ["acc_biz"]}, hide=["acc_biz"])        # its saved first charge doesn't count either
    assert names() == names(section="spending") == []


def test_a_goal_doesnt_read_an_account_left_out_of_goals(two):
    goal = goals.create(two, {"kind": "save", "name": "Cushion", "target": 20000, "track": "account", "account_id": "acc_biz"}, TODAY)
    row = lambda: next(g for g in goals.payload(two, TODAY)["goals"] if g["id"] == goal["id"])  # noqa: E731
    assert row()["progress"] == 9000.0
    visibility.change(two, leave_out={s: ["acc_biz"] for s in SECTIONS if s != "goals"})
    assert row()["progress"] == 9000.0
    visibility.change(two, leave_out={"goals": ["acc_biz"]})
    assert row()["excluded_account"] and row()["progress"] is None


def test_a_linked_loan_left_out_of_sections_still_gives_its_home_equity(financed):  # noqa: F811
    conn, home, loan, field, key = financed
    before = valuation.detail(conn, home, TODAY)
    visibility.change(conn, leave_out={s: [key] for s in SECTIONS})
    after = valuation.detail(conn, home, TODAY)
    assert after["loan"] == before["loan"] and after["loan"]["equity"] == 189749.45 and after["loan_hidden"] is False
    assert loan in [o["id"] for o in api.accounts(conn, {}, TODAY)["loan_options"]]
    assert manual.get(conn, home)[field] == loan


# --- SimpleFIN duplicates ------------------------------------------------------------------------------------------------------

def test_an_answer_about_a_duplicate_keeps_the_section_choice(conn, twin):  # noqa: F811
    out = lambda: {s: set(insights.excluded_accounts(conn, s)) - set(insights.excluded_accounts(conn))  # noqa: E731
                   for s in ("budgets", "spending")}
    visibility.change(conn, leave_out={"budgets": [P]})
    for source, other in (("simplefin", S), ("plaid", P), ("simplefin", S)):
        pick(conn, source)                                    # whichever copy counts, Budgets leaves the account out
        assert out() == {"budgets": {other}, "spending": set()}, source
    pick(conn, "not_duplicate")                               # two accounts: the SimpleFIN one was the copy that counted
    kept = out()["budgets"]
    assert len(kept) == 1 and out()["spending"] == set()
    visibility.change(conn, count_in={"budgets": [S, P]})
    assert out()["budgets"] == set()


def test_a_first_answer_brings_the_other_copy_along(conn):
    sf.plaid_account(conn, 100.0)
    visibility.change(conn, leave_out={"spending": [P]})
    bridge = sf.duplicate_bridge("200.00")
    sf.claimed(conn, bridge)
    simplefin_sync.confirm(conn, {S: {"type": "checking"}, "CON-1:ACT-1": {"type": "checking"}}, transport=bridge,
                           resolve=sf.PUBLIC, today=sf.TODAY, sleep=lambda s: None, jitter=0)
    assert pick(conn, "simplefin") == 200.0
    assert S in insights.excluded_accounts(conn, "spending") and S not in insights.excluded_accounts(conn)


# --- the settings, the endpoint, the commands, the agent tool --------------------------------------------------------------------

def test_the_sections_are_policy_sections_and_custom_isnt_stored_twice(conn):
    assert set(db.SECTION_KEYS) == set(SECTIONS) - {visibility.CUSTOM}
    basic(conn)
    insights.save_networth_excluded(conn, [])
    visibility.change(conn, leave_out={visibility.CUSTOM: ["acc_cc"]})
    assert insights.networth_excluded(conn) == ["acc_cc"]
    assert not [r[0] for r in conn.execute("SELECT key FROM settings WHERE key LIKE 'left_out.%'")]
    for section, key in db.SECTION_KEYS.items():
        visibility.change(conn, leave_out={section: ["acc_chk"]})
        assert insights.excluded_accounts(conn, section) == ["acc_chk"] and insights.excluded_accounts(conn) == []
        assert [r[0] for r in conn.execute("SELECT a.account_id FROM accounts a WHERE "
                                           + db.account_policy_sql("a", section=section))] == ["acc_cc"]
        assert json.loads(conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()[0]) == ["acc_chk"]


@pytest.mark.parametrize("damaged", ["nope", "{}", "null", "[1, null]", ""])
def test_a_damaged_list_leaves_nothing_out(two, damaged):
    with two:
        for key in db.SECTION_KEYS.values():
            two.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, '')", (key, damaged))
    assert figures(two) == ALL
    assert visibility.change(two, leave_out={"spending": ["acc_biz"]}) and figures(two)["spending"] == 40.25


def test_the_endpoint_saves_one_accounts_sections(two):
    post = lambda **d: features.POST_ROUTES["/api/accounts/visibility"](two, d, TODAY)  # noqa: E731
    row = lambda got: next(a for a in got["accounts"] if a["id"] == "acc_biz")  # noqa: E731
    got = post(id="acc_biz", state="counted", left_out=["budgets", "spending"])
    assert got["changed"] and (row(got)["state"], row(got)["left_out"]) == ("counted", ["spending", "budgets"])
    assert not post(id="acc_biz", state="counted", left_out=["spending", "budgets"])["changed"]
    got = post(id="acc_biz", state="hidden")
    assert (row(got)["state"], row(got)["left_out"]) == ("hidden", ["spending", "budgets"])
    assert row(post(id="acc_biz", state="counted"))["left_out"] == ["spending", "budgets"]          # as they were
    for bad in (["typo"], "spending", [["spending"]], None, {"spending": 1}):
        with pytest.raises(api.ApiError) as e:
            post(id="acc_biz", state="counted", left_out=bad)
        assert e.value.status == 400 and e.value.field == "left_out"
    with pytest.raises(api.ApiError):
        post(id="acc_biz", state="hidden", left_out=["spending"])
    assert row(post(id="acc_biz", state="counted", left_out=[]))["left_out"] == []


def test_exclude_and_include_from_the_command_line(demo, capsys):  # noqa: F811
    code, out, _ = run_cli(["accounts", "exclude", "7731", "Smartly Checking", "--from", "spending", "networth-custom", "--json"], capsys)
    got = {a["id"]: a["left_out"] for a in json.loads(out)["accounts"]}
    assert code == 0 and got["acc_nova_sav"] == got["acc_usb_chk"] == ["networth_custom", "spending"]
    code, out, _ = run_cli(["accounts", "visibility"], capsys)
    assert code == 0 and "Nova Savings ••7731  Nova  counted, not in Net worth (Custom) or Spending  acc_nova_sav" in out
    code, out, _ = run_cli(["accounts"], capsys)
    assert code == 0 and "Nova Savings ••7731  Nova, not in Net worth (Custom) or Spending" in out
    code, out, _ = run_cli(["networth-custom", "--json"], capsys)
    assert code == 0 and "acc_nova_sav" in json.dumps(json.loads(out))
    code, out, _ = run_cli(["accounts", "include", "7731", "--in", "spending"], capsys)
    assert code == 0 and out.startswith("Saved. ") and "counted, not in Net worth (Custom)  acc_nova_sav" in out
    code, out, _ = run_cli(["accounts", "include", "7731"], capsys)
    assert code == 0 and "Nova  counted  acc_nova_sav" in out
    code, out, _ = run_cli(["accounts", "include", "7731"], capsys)
    assert code == 0 and out.startswith("Nothing to change.")
    code, out, err = run_cli(["accounts", "exclude", "7731", "nope", "--from", "bills"], capsys)
    assert code == 2 and out == "" and "no account matches 'nope'" in err
    conn = db.connect(demo)
    assert insights.excluded_accounts(conn, "bills") == []
    conn.close()
    for words in (["accounts", "exclude", "7731"], ["accounts", "exclude", "7731", "--from", "typo"]):
        with pytest.raises(SystemExit) as e:
            cli.main(words)
        assert e.value.code == 2


def test_the_agent_tool_leaves_an_account_out_after_approval(demo):  # noqa: F811
    ctx, tool = plugin_ctx(), "finance_set_account_visibility"
    ask = {"action": "exclude", "account": "7731", "sections": ["budgets", "spending"]}
    asked = ctx.call(tool, ask)["directive"]
    assert asked["action"] == "approve"
    assert "Leave Nova Savings ••7731 (Nova) out of Spending, Budgets. Reports and the forecast follow Spending." in asked["message"]
    conn = db.connect(demo)
    assert visibility.left_out(conn).get("acc_nova_sav", []) == []                          # asking changes nothing
    done = ctx.approved(tool, ask)
    # not hidden: it is named, with what leaves it out
    assert done["applied"] and done["hidden_count"] == 0
    assert next(a for a in done["counted"] if a["name"] == "Nova Savings")["left_out"] == ["spending", "budgets"]
    undone = ctx.approved(tool, {**ask, "action": "include", "sections": ["spending"]})
    assert next(a for a in undone["counted"] if a["name"] == "Nova Savings")["left_out"] == ["budgets"]
    for bad in ({"action": "exclude", "account": "7731"}, {**ask, "sections": ["typo"]}, {**ask, "action": "hide"}):
        with pytest.raises(tooldefs.ToolError, match="section"):
            tooldefs.describe(tool, bad, demo)
    # a hidden account can't be found out by leaving it out
    visibility.change(conn, hide=["acc_nova_sav"])
    said = [ctx.call(tool, {**ask, "account": x})["directive"] for x in ("7731", "0000")]
    assert [s["action"] for s in said] == ["block", "block"] and said[0]["message"].replace("7731", "0000") == said[1]["message"]
    conn.close()


def test_asks_card_says_which_sections():
    a = {"action": "exclude", "account": "Side Business", "sections": ["spending", "bills"]}
    action = {"tool": "finance_set_account_visibility", "arguments": a, "status": "applied", "result": {}, "summary": ""}
    assert chat._title(action) == "Leave Side Business out of some sections?"
    assert chat._result_line(action) == "Saved: Side Business is left out of Spending, Bills"
    action["arguments"] = {**a, "action": "include"}
    assert chat._result_line(action) == "Saved: Side Business counts in Spending, Bills"
