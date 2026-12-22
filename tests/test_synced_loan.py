"""Issue #67: a car or home can be linked to a synced loan or mortgage (manual_accounts.linked_account_id). Equity is the
value minus the bank's balance, and the link never changes a total: the debt counts once, as the synced account."""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import audit_numbers  # noqa: E402
from conftest import account, add_item
from hermes_finance import api, cli, db, insights, manual, portfolio, sync, valuation

TODAY = date(2026, 11, 2)
T = "2026-11-01T00:00:00Z"


def add_loan(conn, account_id="acc_mtg", item_id="item_a", name="Home Mortgage", balance=310250.55, currency="USD",
             type_="loan", subtype="mortgage", mask="5678"):
    with conn:
        conn.execute("INSERT INTO accounts (account_id, item_id, name, mask, type, subtype, current_balance, iso_currency, "
                     "updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (account_id, item_id, name, mask, type_, subtype, balance, currency, T))
    return account_id


def add_terms(conn, account_id="acc_mtg", item_id="item_a", kind="mortgage", payment=2100.25, rate=5.125,
              due="2026-12-01"):
    with conn:
        conn.execute("INSERT INTO liabilities (account_id, kind, item_id, minimum_payment_amount, next_payment_due_date, "
                     "interest_rate, updated_at) VALUES (?,?,?,?,?,?,?)", (account_id, kind, item_id, payment, due, rate, T))


def home(conn, balance=500000, **kw):
    return manual.create(conn, {"kind": "property", "name": "Home", "balance": balance, **kw}, TODAY)


def car(conn, **kw):
    return manual.create(conn, {"kind": "vehicle", "name": "Car", "balance": 20000, "vehicle_year": 2020,
                                "vehicle_make": "Zenith", "vehicle_model": "Comet", **kw}, TODAY)


def typed_loan(conn, balance=5907.88, **kw):
    return manual.create(conn, {"kind": "loan", "name": "Car Loan", "institution": "TFS", "subtype": "auto",
                                "original_amount": 30000, "balance": balance, "monthly_payment": 465.1, **kw}, TODAY)


def loan_of(conn, asset):
    return valuation.detail(conn, asset["id"], TODAY)["loan"]


@pytest.fixture
def bank(conn):
    add_item(conn, name="Fictional Bank")
    return conn


# --- equity -------------------------------------------------------------------------------------------------------------

def test_equity_is_the_value_minus_the_synced_balance_to_the_cent(bank):
    add_loan(bank)
    add_terms(bank)
    h = home(bank, 500000.10, linked_account_id="acc_mtg")
    assert (h["linked_account_id"], h["linked_loan_id"]) == ("acc_mtg", None)
    loan = loan_of(bank, h)
    assert (loan["id"], loan["synced"], loan["name"], loan["institution"], loan["currency"]) == \
        ("acc_mtg", True, "Home Mortgage", "Fictional Bank", "USD")
    assert (loan["balance"], loan["equity"], loan["loan_share"]) == (310250.55, 189749.55, 0.6205)
    assert (loan["monthly_payment"], loan["interest_rate"], loan["next_payment"]) == (2100.25, 5.125, "2026-12-01")
    # the payoff is the Loans & debt page's own, from the same bank figures
    row = next(x for x in portfolio.debt(bank, TODAY)["loans"] if x["id"] == "acc_mtg")
    assert (loan["payoff_month"], loan["payments_left"]) == (row["payoff"]["payoff_month"], row["payoff"]["payments_left"])
    assert loan["payments_left"] > 0


def test_equity_follows_the_next_sync(conn, client, fake):
    add_item(conn, products=("transactions",))
    mortgage = lambda current: account("acc_mtg", "Home Mortgage", "5678", "loan", "mortgage", current, None)  # noqa: E731
    for current, equity in ((310250.55, 189749.45), (309400.20, 190599.80)):
        fake.on("/accounts/get", {"accounts": [mortgage(current)]})
        fake.on("/transactions/sync", {"added": [], "modified": [], "removed": [], "next_cursor": "c1", "has_more": False,
                                       "accounts": [mortgage(current)]})
        sync.sync_all(conn, client)
        if not manual.rows(conn):
            h = home(conn, linked_account_id="acc_mtg")
        assert loan_of(conn, h)["equity"] == equity


@pytest.mark.parametrize("terms, shown", [
    (None, (None, None, None)),
    ({"payment": None, "rate": 5.125, "due": None}, (None, 5.125, None)),
    ({"payment": 2100.25, "rate": None, "due": "2026-12-01"}, (2100.25, None, "2026-12-01")),
])
def test_what_the_bank_does_not_report_is_left_empty(bank, terms, shown):
    add_loan(bank)
    if terms:
        add_terms(bank, **terms)
    loan = loan_of(bank, home(bank, linked_account_id="acc_mtg"))
    assert (loan["monthly_payment"], loan["interest_rate"], loan["next_payment"]) == shown
    assert loan["payoff_month"] is None and loan["payments_left"] is None      # never worked out from half the terms
    assert loan["equity"] == 189749.45


@pytest.mark.parametrize("balance, equity, share", [(0, 500000.0, 0.0), (None, None, None)])
def test_a_zero_balance_is_all_equity_and_a_missing_one_is_no_equity(bank, balance, equity, share):
    add_loan(bank, balance=balance)
    add_terms(bank)
    loan = loan_of(bank, home(bank, linked_account_id="acc_mtg"))
    assert (loan["balance"], loan["equity"], loan["loan_share"]) == (balance, equity, share)
    assert loan["payoff_month"] is None


# --- totals -------------------------------------------------------------------------------------------------------------

def totals(conn):
    """Every total a link could touch: net worth with its groups and history, and the Loans & debt page."""
    return json.loads(json.dumps({"networth": insights.net_worth(conn, today=TODAY), "debt": portfolio.debt(conn, TODAY)}))


def test_a_link_changes_no_total_and_no_history(bank):
    add_loan(bank)
    add_terms(bank)
    with bank:
        for day, balance in (("2026-10-01", 311000.10), ("2026-11-01", 310250.55)):
            bank.execute("INSERT INTO balance_snapshots (account_id, date, current, iso_currency) VALUES ('acc_mtg',?,?,'USD')",
                         (day, balance))
    h = home(bank)
    before = totals(bank)
    assert before["networth"]["history"] and before["networth"]["debts"] == 310250.55
    manual.edit(bank, h["id"], {"linked_account_id": "acc_mtg"}, TODAY)
    assert loan_of(bank, h)["equity"] == 189749.45
    assert totals(bank) == before
    manual.edit(bank, h["id"], {"linked_account_id": None}, TODAY)
    assert totals(bank) == before and loan_of(bank, h) is None


# --- one loan at most ---------------------------------------------------------------------------------------------------

def test_setting_one_kind_of_loan_clears_the_other(bank):
    add_loan(bank)
    typed = typed_loan(bank)
    c = car(bank, linked_loan_id=typed["id"])
    links = lambda m: (m["linked_loan_id"], m["linked_account_id"])  # noqa: E731
    assert links(c) == (typed["id"], None)
    assert links(manual.edit(bank, c["id"], {"linked_account_id": "acc_mtg"}, TODAY)) == (None, "acc_mtg")
    assert links(manual.edit(bank, c["id"], {"name": "Renamed"}, TODAY)) == (None, "acc_mtg")
    assert links(manual.edit(bank, c["id"], {"linked_loan_id": typed["id"]}, TODAY)) == (typed["id"], None)
    # a form that sends both fields, one of them empty, sets the one it names
    assert links(manual.edit(bank, c["id"], {"linked_loan_id": None, "linked_account_id": "acc_mtg"}, TODAY)) == (None, "acc_mtg")
    assert links(manual.edit(bank, c["id"], {"linked_loan_id": typed["id"], "linked_account_id": None}, TODAY)) == (typed["id"], None)
    for write in (lambda d: manual.edit(bank, c["id"], d, TODAY), lambda d: car(bank, **d)):
        with pytest.raises(manual.ManualError, match="not both") as e:
            write({"linked_loan_id": typed["id"], "linked_account_id": "acc_mtg"})
        assert e.value.field == "linked_account_id"
    assert links(manual.get(bank, c["id"])) == (typed["id"], None) and len(manual.rows(bank)) == 2


def test_a_manual_link_works_as_before(bank):
    typed = typed_loan(bank)
    loan = loan_of(bank, car(bank, linked_loan_id=typed["id"]))
    assert (loan["id"], loan["synced"], loan["equity"], loan["monthly_payment"]) == (typed["id"], False, 14092.12, 465.1)
    manual.archive(bank, typed["id"], TODAY)
    assert loan_of(bank, manual.rows(bank)[0]) is None


def test_only_a_loan_on_a_connected_login_is_accepted(bank):
    add_loan(bank, "acc_card", type_="credit", subtype="credit card")
    add_loan(bank, "acc_chk", type_="depository", subtype="checking")
    add_item(bank, "item_gone", "ins_2", "Old Bank", removed=True)
    add_loan(bank, "acc_gone", "item_gone")
    h = home(bank)
    for bad in ("acc_card", "acc_chk", "acc_gone", "nope", "", "  ", 1, True):
        with pytest.raises(manual.ManualError, match="Synced loan must be a loan from a connected bank") as e:
            manual.edit(bank, h["id"], {"linked_account_id": bad}, TODAY)
        assert e.value.field == "linked_account_id"
    assert manual.get(bank, h["id"])["linked_account_id"] is None
    with pytest.raises(manual.ManualError, match="doesn't apply to loan"):
        manual.validate("loan", {"linked_account_id": "acc_mtg"}, TODAY, partial=True)


# --- the account goes away, and comes back ------------------------------------------------------------------------------

@pytest.mark.parametrize("gone, back", [
    ("UPDATE items SET removed_at = '2026-11-02T00:00:00Z'", "UPDATE items SET removed_at = NULL"),
    ("DELETE FROM accounts WHERE account_id = 'acc_mtg'", None),
])
def test_a_loan_that_goes_away_shows_no_equity_and_comes_back(bank, gone, back):
    add_loan(bank)
    h = home(bank, linked_account_id="acc_mtg")
    with bank:
        bank.execute(gone)
    assert loan_of(bank, h) is None and manual.loan_options(bank) == []
    # the form still saves while it's gone, with every field it holds, and keeps the link
    kept = manual.edit(bank, h["id"], {"name": "Our home", "linked_loan_id": None, "linked_account_id": "acc_mtg"}, TODAY)
    assert (kept["name"], kept["linked_account_id"]) == ("Our home", "acc_mtg")
    if back:
        with bank:
            bank.execute(back)
    else:
        add_loan(bank)
    assert loan_of(bank, h)["equity"] == 189749.45


# --- another currency, and the account policy: a synced and a manual loan do the same ---------------------------------------

def car_with_loan(conn, kind, loan_currency, car_currency):
    """The page of a 20,000 car with a 5,907.88 loan, a synced or a manual one. None: no currency stored."""
    if kind == "synced":
        link = {"linked_account_id": add_loan(conn, balance=5907.88, currency=loan_currency, subtype="auto")}
    else:
        link = {"linked_loan_id": typed_loan(conn)["id"]}
        with conn:
            conn.execute("UPDATE manual_accounts SET currency = ? WHERE kind = 'loan'", (loan_currency,))
    c = car(conn, **link)
    with conn:
        conn.execute("UPDATE manual_accounts SET currency = ? WHERE kind = 'vehicle'", (car_currency,))
    return valuation.detail(conn, c["id"], TODAY)


@pytest.mark.parametrize("kind", ["synced", "manual"])
def test_a_loan_in_another_currency_gives_no_equity(bank, kind):
    """Nothing is converted, so nothing is subtracted across currencies. The loan still shows, in its own currency."""
    d = car_with_loan(bank, kind, "EUR", "USD")
    loan = d["loan"]
    assert (loan["equity"], loan["loan_share"]) == (None, None)
    assert (loan["balance"], loan["currency"], d["currency"]) == (5907.88, "EUR", "USD")


@pytest.mark.parametrize("kind", ["synced", "manual"])
@pytest.mark.parametrize("loan_currency, car_currency, equity", [
    ("EUR", "EUR", 14092.12), (None, "EUR", 14092.12), ("EUR", None, 14092.12), (None, None, 14092.12),
    (None, "USD", None), ("USD", None, None)])
def test_a_missing_currency_reads_as_the_display_one_before_the_two_are_compared(bank, kind, loan_currency, car_currency, equity):
    with bank:
        bank.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('region.currency', '\"EUR\"', ?)", (T,))
    assert car_with_loan(bank, kind, loan_currency, car_currency)["loan"]["equity"] == equity


def test_a_loan_left_out_by_the_account_policy_does_what_a_manual_loan_does(bank):
    """The policy is about totals: the loan leaves them, its link and equity stay."""
    add_loan(bank, balance=5907.88, subtype="auto")
    typed = typed_loan(bank)
    cars = [car(bank, linked_loan_id=typed["id"]), car(bank, linked_account_id="acc_mtg")]
    insights.save_excluded_accounts(bank, ["acc_mtg", f"manual:{typed['id']}"])
    assert [loan_of(bank, c)["equity"] for c in cars] == [14092.12, 14092.12]
    assert portfolio.debt(bank, TODAY)["loans"] == []
    assert [o["id"] for o in manual.loan_options(bank)] == [typed["id"], "acc_mtg"]


# --- the picker's list, and the CLI -----------------------------------------------------------------------------------------

def test_the_api_lists_the_loans_the_picker_offers(bank):
    add_loan(bank)
    add_loan(bank, "acc_nobal", name="New Loan", balance=None, currency=None, mask=None, subtype="auto")
    add_loan(bank, "acc_card", type_="credit", subtype="credit card")
    typed = typed_loan(bank)
    manual.archive(bank, typed_loan(bank, name="Paid", balance=0)["id"], TODAY)
    assert api.accounts(bank, {}, TODAY)["loan_options"] == [
        {"id": typed["id"], "name": "Car Loan", "institution": "TFS", "mask": None, "balance": 5907.88, "currency": "USD",
         "synced": False},
        {"id": "acc_mtg", "name": "Home Mortgage", "institution": "Fictional Bank", "mask": "5678", "balance": 310250.55,
         "currency": "USD", "synced": True},
        {"id": "acc_nobal", "name": "New Loan", "institution": "Fictional Bank", "mask": None, "balance": None,
         "currency": "USD", "synced": True}]


def test_the_cli_sets_swaps_and_clears_a_synced_loan(bank, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_today", lambda: TODAY)
    add_loan(bank)
    typed, h = typed_loan(bank), home(bank)
    links = lambda: tuple(manual.get(bank, h["id"])[k] for k in ("linked_loan_id", "linked_account_id"))  # noqa: E731
    edit = ["manual", "edit", str(h["id"])]
    assert cli.main([*edit, "--synced-loan", "acc_mtg"]) == 0 and links() == (None, "acc_mtg")
    assert cli.main([*edit, "--loan", str(typed["id"])]) == 0 and links() == (typed["id"], None)
    assert cli.main([*edit, "--synced-loan", "acc_mtg"]) == 0 and links() == (None, "acc_mtg")
    assert cli.main([*edit, "--clear", "linked_account_id"]) == 0 and links() == (None, None)
    capsys.readouterr()
    assert cli.main([*edit, "--synced-loan", "nope"]) == 2
    assert "Synced loan must be a loan from a connected bank" in capsys.readouterr().err
    # where to find the id: `manual list` names the synced loans under the accounts
    assert cli.main(["manual", "list"]) == 0
    assert "--synced-loan acc_mtg" in capsys.readouterr().out


# --- the dashboard moves a loan; the CLI's flags don't ---------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["synced", "manual"])
def test_a_loan_picked_in_the_dashboard_moves_from_the_asset_that_had_it(bank, kind):
    field, loan = ("linked_account_id", add_loan(bank)) if kind == "synced" else ("linked_loan_id", typed_loan(bank)["id"])
    first, second = home(bank, **{field: loan}), car(bank)
    api.manual_edit(bank, second["id"], {"balance": 21000}, TODAY)          # not about the loan: nothing moves
    assert manual.get(bank, first["id"])[field] == loan
    assert api.manual_edit(bank, second["id"], {field: loan}, TODAY)[field] == loan
    assert manual.get(bank, first["id"])[field] is None
    third = api.manual_create(bank, {"kind": "property", "name": "Cabin", "balance": 1, field: loan}, TODAY)
    assert (third[field], manual.get(bank, second["id"])[field]) == (loan, None)
    valuation.edit(bank, first["id"], {field: loan}, TODAY)                  # `finance manual edit --loan`: as before
    assert (manual.get(bank, first["id"])[field], manual.get(bank, third["id"])[field]) == (loan, loan)


# --- the numbers audit (scripts/audit_numbers.py) knows when there is no equity --------------------------------------------

NO_BALANCE = "Equity shows once the balance syncs."
CURRENCIES = "The loan is in EUR and the car is in USD, so equity can't be worked out."


@pytest.mark.parametrize("balance, currency, right, wrong", [
    (5907.88, "USD", {"equity": "$14,092.12", "legend": ["$5,907.88", "$14,092.12"]}, {"equity": "$14,095", "legend": []}),
    (None, "USD", {"equity": None, "legend": [], "why": NO_BALANCE}, {"equity": "$20,000", "legend": [], "why": None}),
    (5907.88, "EUR", {"equity": None, "legend": ["€5,907.88"], "why": CURRENCIES},
     {"equity": "$14,092.12", "legend": ["$5,907.88", "$14,092.12"], "why": None}),
])
def test_the_numbers_audit_checks_equity_or_the_reason_there_is_none(bank, balance, currency, right, wrong):
    add_loan(bank, balance=balance, currency=currency, subtype="auto")
    asset = car(bank, linked_account_id="acc_mtg")
    acc = api.accounts(bank, TODAY)
    details = {asset["id"]: valuation.detail(bank, asset["id"], TODAY)}

    def fails(page):
        a = audit_numbers.Audit(log=lambda *_: None)
        audit_numbers.check_details(a, acc, details, {f"asset-{asset['id']}": page}, None)
        return [r["check"] for r in a.fails() if "equity" in r["check"] or "legend" in r["check"]]
    assert fails(right) == []
    assert len(fails(wrong)) >= 2
