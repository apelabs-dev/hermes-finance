"""Forecast-only inflows are independent of imported history and account selection."""

import json
import sqlite3
from datetime import date, timedelta

import pytest

from hermes_finance import api, db, reports, reports_page, visibility
from test_reports_numbers import TODAY, TS, _account, _txn, books  # noqa: F401


def _payroll(books, amounts, *, account="acc_chk", first=TODAY - timedelta(days=59), step=14):
    for i, amount in enumerate(amounts):
        _txn(books, f"pay_new_{i}", (first + timedelta(days=i * step)).isoformat(), -amount,
             "Example Payroll", "wages", account=account)
    return f"{account}|USD|example payroll"


def _events(payload, kind):
    return [(e["date"], e["amount"]) for e in payload["events"] if e["kind"] == kind]


def test_recurring_payroll_survives_bonus_without_forecasting_it(books):
    key = _payroll(books, [1300] * 5)
    date_before_bonus = TODAY - timedelta(days=1)
    before = reports.forecast(books, date_before_bonus, paychecks={key: "add"})
    _txn(books, "bonus", date_before_bonus.isoformat(), -5000, "Example Payroll", "wages")
    pending = reports.forecast(books, date_before_bonus)
    source = next(s for s in pending["paychecks"]["detected"] if s["key"] == key)
    assert source["answer"] is None and source["cadence"] == "biweekly"
    assert _events(pending, "paycheck") == []
    added = reports.forecast(books, date_before_bonus, paychecks={key: "add"})
    assert _events(added, "paycheck") == _events(before, "paycheck") == [("2026-11-26", 1300), ("2026-12-10", 1300)]
    assert books.execute("SELECT category FROM v_transactions WHERE transaction_id='bonus'").fetchone()[0] == "Income"


@pytest.mark.parametrize(("checks", "posted", "forecast_day", "dates", "review", "unfiltered"), [
    (3, "2026-10-08", date(2026, 10, 16), ["2026-10-29", "2026-11-12"], None,
     ["2026-10-22", "2026-10-29", "2026-11-05", "2026-11-12"]),
    (4, "2026-11-11", TODAY, ["2026-11-26", "2026-12-10"], "2026-11-12", ["2026-11-25", "2026-12-09"]),
])
def test_automatic_payroll_prefers_regular_checks_over_a_moderate_outlier(books, checks, posted, forecast_day,
                                                                       dates, review, unfiltered):
    key = _payroll(books, [1300] * checks)
    _txn(books, "moderate_extra", posted, -1820, "Example Payroll", "wages")
    payload = reports.forecast(books, forecast_day, paychecks={key: "add"})
    source = next(s for s in payload["paychecks"]["detected"] if s["key"] == key)
    assert _events(payload, "paycheck") == [(day, 1300) for day in dates]
    assert source.get("payday_needs_review") == review

    api.save_settings(books, {"reports_paycheck_overrides": {key: False}})
    payload = reports.forecast(books, forecast_day)
    assert _events(payload, "paycheck") == [(day, 1300) for day in unfiltered]
    assert "payday_needs_review" not in next(s for s in payload["paychecks"]["detected"] if s["key"] == key)


@pytest.mark.parametrize(("changed", "amount", "total", "review"), [
    ([910], 1300, 2600, None),
    ([910] * 2, 910, 1820, None),
    ([910] * 3, 910, 1820, None),
    ([910] * 4, 910, 1820, None),
    ([1820], 1300, 2600, "2026-11-12"),
    ([1460, 1460, 1820], 1460, 2920, "2026-11-12"),
    ([1820, 1810], 1810, 3620, None),
    ([1690] * 2, 1690, 3380, None),
    ([1690] * 3, 1690, 3380, None),
    ([1690] * 4, 1690, 3380, None),
])
def test_pay_amount_changes_on_payday_keep_the_schedule(books, changed, amount, total, review):
    first = date(2026, 11, 12) - timedelta(weeks=2 * (7 + len(changed)))
    key = _payroll(books, [1300] * 8 + changed, first=first)
    result = reports.forecast(books, TODAY, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-11-26", amount), ("2026-12-10", amount)]
    assert result["expected"]["in"] == total
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    # The last check it's sure of: never the deposit it asks about.
    assert (source["cadence"], source["last_date"], source.get("payday_needs_review")) == (
        "biweekly", "2026-10-29" if review else "2026-11-12", review)
    assert any("check whether" in warning and "Example Payroll" in warning for warning in result["warnings"]) == bool(review)


@pytest.mark.parametrize("step", [7, 14])
@pytest.mark.parametrize("moved", [-1, 1])
@pytest.mark.parametrize(("changed", "amount", "review"), [
    ([910], 1300, False), ([910] * 2, 910, False), ([910] * 4, 910, False),
    ([1690], 1300, True), ([1690] * 2, 1690, False), ([1690] * 4, 1690, False),
    ([1300, 910], 1300, False), ([1300, 910, 910], 910, False),
])
def test_a_pay_change_counts_after_a_check_that_moved_for_a_holiday(books, step, moved, changed, amount, review):
    holiday = date(2026, 11, 26)
    key = _payroll(books, [1300] * 10, first=holiday - timedelta(days=10 * step), step=step)
    _txn(books, "moved_check", (holiday + timedelta(days=moved)).isoformat(), -1300, "Example Payroll", "wages")
    for i, pay in enumerate(changed, 1):
        last = holiday + timedelta(days=i * step)
        _txn(books, f"changed_{i}", last.isoformat(), -pay, "Example Payroll", "wages")
    result = reports.forecast(books, last + timedelta(days=1), 2 * step, paychecks={key: "add"})
    assert _events(result, "paycheck") == [((last + timedelta(days=n * step)).isoformat(), amount) for n in (1, 2)]
    assert _reviewed(result, key) == (last.isoformat() if review else None)


@pytest.mark.parametrize("step", [7, 14])
@pytest.mark.parametrize("moved", [0, -1])
@pytest.mark.parametrize(("changed", "amount", "review"), [
    ([780], 1300, True), ([780] * 2, 780, False), ([780] * 4, 780, False), ([520, 540], 540, False),
    ([2080], 1300, True), ([2080] * 2, 2080, False), ([2600] * 3, 2600, False),
    ([800, 2600], 1300, True),       # two odd deposits that don't agree are not a new pay
    ([40] * 2, 1300, True),          # nor are two small refunds
    ([780, 1300], 1300, False),      # one short check, then the usual one
    ([780, 1300, 780], 1300, True),  # not two in a row
])
def test_a_large_pay_change_counts_once_two_paydays_agree(books, step, moved, changed, amount, review):
    first = date(2026, 12, 4) - timedelta(days=11 * step)
    key = _payroll(books, [1300] * 10, first=first, step=step)
    _txn(books, "last_usual", (first + timedelta(days=10 * step + moved)).isoformat(), -1300, "Example Payroll", "wages")
    for i, pay in enumerate(changed):
        last = date(2026, 12, 4) + timedelta(days=i * step)
        _txn(books, f"changed_{i}", last.isoformat(), -pay, "Example Payroll", "wages")
    result = reports.forecast(books, last + timedelta(days=1), 2 * step, paychecks={key: "add"})
    pay = _events(result, "paycheck")
    assert ([a for _, a in pay], _reviewed(result, key) is not None) == ([amount] * 2, review)
    assert all(abs((date.fromisoformat(d) - last).days - n * step) <= 1 for n, (d, _) in enumerate(pay, 1))


def test_split_pay_two_paydays_in_a_row_is_flagged_not_read_as_a_pay_cut(books):
    key = _payroll(books, [1300] * 11, first=date(2026, 7, 3))
    for day in ("2026-12-04", "2026-12-18"):
        for part in "ab":
            _txn(books, f"split_{day}_{part}", day, -650, "Example Payroll", "wages")
    result = reports.forecast(books, date(2026, 12, 19), paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2027-01-01", 1300), ("2027-01-15", 1300)]
    assert _reviewed(result, key) == "2026-12-18"


def test_on_schedule_amount_changes_count_even_with_a_separate_bonus(books):
    key = _payroll(books, [1300] * 8 + [910, 910, 1300], first=date(2026, 6, 25))
    _txn(books, "off_cycle_bonus", "2026-11-14", -5000, "Example Payroll", "wages")
    api.save_settings(books, {"reports_paycheck_overrides": {key: True}})
    result = reports.forecast(books, TODAY)
    assert _events(result, "paycheck") == [("2026-11-26", 910), ("2026-12-10", 910)]
    assert result["expected"]["in"] == 1820


@pytest.mark.parametrize("posted", ["2026-12-03", "2026-12-05", "2026-12-07"])
@pytest.mark.parametrize(("preceding", "amount", "total"), [(1300, 1300, 2600), (910, 910, 1820)])
def test_shifted_pay_amount_counts_without_moving_payday(books, posted, preceding, amount, total):
    key = _payroll(books, [1300] * 10 + [preceding], first=date(2026, 7, 3))
    _txn(books, "shifted_check", posted, -910, "Example Payroll", "wages")
    result = reports.forecast(books, max(date(2026, 12, 5), date.fromisoformat(posted)), paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-12-18", amount), ("2027-01-01", amount)]
    assert result["expected"]["in"] == total
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert (source["last_date"], source["next_expected"], source.get("payday_needs_review")) == (
        posted, "2026-12-18", None)


def _reviewed(result, key):
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    review = source.get("payday_needs_review")
    warned = [w for w in result["warnings"] if "check whether the deposit near" in w]
    assert len(warned) == bool(review) and all(f"near {review} " in w and "Example Payroll" in w for w in warned)
    return review


def _could_be(result):
    """The two dates in the "could be" warning, or None."""
    said = [w.partition("the next paycheck could be ")[2] for w in result["warnings"] if "the next paycheck could be" in w]
    if not said:
        return None
    (dates, _, used), = [s.partition(". Forecast uses ") for s in said]
    first, other = dates.split(" or ")
    assert used == f"{first}."
    return first, other


def test_competing_amount_changes_flag_the_payday_instead_of_paying_it_again(books):
    key = _payroll(books, [1300] * 11, first=date(2026, 7, 3))
    _txn(books, "early_credit", "2026-12-03", -910, "Example Payroll", "wages")
    _txn(books, "on_day_credit", "2026-12-04", -920, "Example Payroll", "wages")
    result = reports.forecast(books, date(2026, 12, 5), paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-12-18", 1300), ("2027-01-01", 1300)]
    assert result["expected"]["in"] == 2600
    assert _reviewed(result, key) == "2026-12-04"


@pytest.mark.parametrize(("deposits", "today", "total", "review"), [
    ([], "2026-12-05", 3900, None),                                             # nothing came: the paycheck is late
    ([("2026-12-04", 800)], "2026-12-05", 2600, "2026-12-04"),                  # too short to be sure of
    ([("2026-12-04", 300)], "2026-12-05", 2600, "2026-12-04"),
    ([("2026-12-04", 650), ("2026-12-04", 650)], "2026-12-05", 2600, "2026-12-04"),     # paid in two halves
    ([("2026-12-03", 910), ("2026-12-03", 920)], "2026-12-03", 2600, "2026-12-04"),     # both a day early
    ([("2026-12-03", 40)], "2026-12-03", 3900, None),                           # a small extra; payday is tomorrow
    ([("2026-12-03", 40)], "2026-12-04", 3900, None),                           # payday is here, and a refund isn't the check
    ([("2026-12-03", 40), ("2026-12-04", 1300)], "2026-12-05", 2600, None),     # the regular check settles it
    ([("2026-12-10", 800)], "2026-12-10", 2600, "2026-12-04"),                  # no check on payday, then this
    ([("2026-12-12", 800)], "2026-12-12", 3900, None),                          # more than a week late
    ([("2026-12-04", 1300), ("2026-12-10", 800)], "2026-12-10", 2600, None),    # paid on time; this is an extra
    ([("2026-12-01", 800)], "2026-12-05", 2600, "2026-12-04"),                  # three days early, a holiday week
    ([("2026-11-30", 2600)], "2026-12-05", 2600, "2026-12-04"),
    ([("2026-12-01", 300)], "2026-12-05", 3900, None),                          # too small and too early to be the pay
    ([("2026-11-29", 800)], "2026-12-05", 3900, None),                          # five days early
    ([("2026-12-18", 800)], "2026-12-18", 2600, "2026-12-18"),                  # nothing on December 4, then this
    ([("2026-12-18", 800)], "2026-12-20", 2600, "2026-12-18"),
    ([("2026-12-04", 800), ("2027-01-01", 800)], "2027-01-01", 1600, None),     # one payday missed, and two agree: the new pay
])
def test_a_deposit_near_payday_never_adds_a_second_paycheck(books, deposits, today, total, review):
    key = _payroll(books, [1300] * 11, first=date(2026, 7, 3))
    for i, (day, amount) in enumerate(deposits):
        _txn(books, f"credit_{i}", day, -amount, "Example Payroll", "wages")
    result = reports.forecast(books, date.fromisoformat(today), paychecks={key: "add"})
    assert result["expected"]["in"] == total
    assert _reviewed(result, key) == review
    assert any("Forecast now uses $800 a paycheck. It was $1,300." in w for w in result["warnings"]) == (total == 1600)


WEEKLY = [date(2026, 11, 27) - timedelta(weeks=i) for i in range(8)]
MONTHLY = [date(2026, month, 15) for month in range(5, 11)]


@pytest.mark.parametrize(("paid", "posted", "flagged", "nxt"), [
    (WEEKLY, "2026-12-08", "2026-12-04", "2026-12-11"),       # four days late
    (WEEKLY, "2026-12-11", "2026-12-11", "2026-12-18"),       # nothing on December 4, then this
    (MONTHLY, "2026-12-17", "2026-12-15", "2027-01-15"),      # nothing on November 15
])
@pytest.mark.parametrize("amount", [500, 2600])
def test_an_odd_check_after_a_missed_payday_is_flagged_not_paid_again(books, paid, posted, flagged, nxt, amount):
    for i, day in enumerate(paid):
        _txn(books, f"check_{i}", day.isoformat(), -1300, "Example Payroll", "wages")
    _txn(books, "this_check", posted, -amount, "Example Payroll", "wages")
    key = "acc_chk|USD|example payroll"
    result = reports.forecast(books, date.fromisoformat(posted), paychecks={key: "add"})
    assert _events(result, "paycheck")[0] == (nxt, 1300)
    assert _reviewed(result, key) == flagged


@pytest.mark.parametrize("amount", [50, 800, 2600])
def test_a_deposit_long_after_the_pay_stopped_doesnt_bring_it_back(books, amount):
    key = _payroll(books, [1300] * 8, first=date(2026, 5, 29))                     # the last one is September 4
    _txn(books, "refund", "2026-11-27", -amount, "Example Payroll", "wages")       # on what would have been a payday
    result = reports.forecast(books, date(2026, 11, 27), paychecks={key: "add"})
    assert _events(result, "paycheck") == [] and key not in {s["key"] for s in result["paychecks"]["detected"]}


@pytest.mark.parametrize(("amount", "review"), [(1300, None), (800, "2026-09-01"), (2600, "2026-09-01")])
@pytest.mark.parametrize("posted", ["2026-09-01", "2026-09-02", "2026-09-03"])
def test_twice_a_month_pay_is_not_paid_again_when_its_payday_drifts(books, amount, review, posted):
    # The 1st and 15th, or the business day before: after Friday, August 14 it's 18 days to September 1.
    days = ["2026-04-01", "2026-04-15", "2026-05-01", "2026-05-15", "2026-06-01", "2026-06-15", "2026-07-01", "2026-07-15",
            "2026-07-31", "2026-08-14"]
    for i, day in enumerate(days):
        _txn(books, f"check_{i}", day, -1300, "Example Payroll", "wages")
    _txn(books, "this_check", posted, -amount, "Example Payroll", "wages")
    key = "acc_chk|USD|example payroll"
    result = reports.forecast(books, date.fromisoformat(posted), paychecks={key: "add"})
    paydays = _events(result, "paycheck")
    assert paydays and paydays[0][0] == "2026-09-15" and {pay for _, pay in paydays} == {1300}
    assert _reviewed(result, key) == review


# The 15th and the last day of the month, or the business day before: 13 to 18 days apart, on no fixed weekday.
TWICE_A_MONTH = ["2026-01-15", "2026-01-30", "2026-02-13", "2026-02-27", "2026-03-13", "2026-03-31", "2026-04-15",
                 "2026-04-30", "2026-05-15", "2026-05-29", "2026-06-15", "2026-06-30", "2026-07-15", "2026-07-31",
                 "2026-08-14", "2026-08-31", "2026-09-15", "2026-09-30", "2026-10-15", "2026-10-30", "2026-11-13"]


def _paid_on(books, days, amounts):
    for i, (day, amount) in enumerate(zip(days, amounts, strict=True)):
        _txn(books, f"check_{i}", day, -amount, "Example Payroll", "wages")
    return "acc_chk|USD|example payroll"


@pytest.mark.parametrize(("changed", "pay"), [
    ([910], 1300), ([910] * 2, 910), ([910] * 3, 910), ([910] * 4, 910), ([910] * 5, 910),          # a pay cut
    ([1690], 1300), ([1690] * 2, 1690), ([1690] * 4, 1690), ([1690] * 5, 1690),                       # a raise
    ([910, 1300], 1300), ([1690, 1300, 1300], 1300),                                                 # one odd check
])
@pytest.mark.parametrize("first", range(10, 15))
def test_twice_a_month_pay_changes_count_once_each(books, first, changed, pay):
    days = TWICE_A_MONTH[:first + len(changed)]
    key = _paid_on(books, days, [1300] * first + changed)
    today = date.fromisoformat(days[-1]) + timedelta(days=1)
    result = reports.forecast(books, today, 30, paychecks={key: "add"})
    end = (today + timedelta(days=29)).isoformat()
    due = [d for d in TWICE_A_MONTH if days[-1] < d <= end]
    assert due and _events(result, "paycheck") == [(d, pay) for d in due]
    assert result["expected"]["in"] == len(due) * pay
    assert _reviewed(result, key) == (days[-1] if changed == [1690] else None)   # one larger check could be a bonus


@pytest.mark.parametrize(("first", "before", "changed", "pay"), [
    (0, 5, [910] * 2, 910), (2, 3, [910] * 2, 910), (1, 4, [1690] * 2, 1690), (2, 3, [910], 1300), (0, 5, [1690], 1300),
])
@pytest.mark.parametrize("after", [1, 10])
def test_twice_a_month_pay_changes_count_with_only_a_few_checks(books, first, before, changed, pay, after):
    days = TWICE_A_MONTH[first:first + before + len(changed)]
    key = _paid_on(books, days, [1300] * before + changed)
    result = reports.forecast(books, date.fromisoformat(days[-1]) + timedelta(days=after), 30, paychecks={key: "add"})
    assert [a for _, a in _events(result, "paycheck")] == [pay] * 2 and result["expected"]["in"] == 2 * pay


@pytest.mark.parametrize("by_hand", [False, True])
@pytest.mark.parametrize("before", [3, 4, 5])
def test_a_friday_check_posting_on_monday_keeps_the_friday_payday(books, before, by_hand):
    fridays = ["2026-07-17", "2026-07-31", "2026-08-14", "2026-08-28", "2026-09-11"][-before:]
    key = _paid_on(books, [*fridays, "2026-09-28"], [1300] * before + [910])
    if by_hand:
        api.save_settings(books, {"reports_paycheck_overrides": {key: True}})
    result = reports.forecast(books, date(2026, 10, 8), 30, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-10-09", 1300), ("2026-10-23", 1300), ("2026-11-06", 1300)]
    # With three checks before it, the 14th and 28th fit as well, if a holiday moved the one on Sep 11: that costs more.
    assert _reviewed(result, key) is None and _could_be(result) is None


@pytest.mark.parametrize("by_hand", [False, True])
@pytest.mark.parametrize(("days", "changed", "today", "due", "pay"), [
    # The 1st and 15th, or the next business day: Sep 1 was a Sunday and Sep 2 Labor Day.
    (["2024-09-03", "2024-09-16", "2024-10-01", "2024-10-15", "2024-11-01"], 2, "2024-11-12", ["2024-11-15", "2024-12-02"], 910),
    # The 16th and the last day, or the business day before: Feb 16 was Presidents' Day. Every other Friday fits as well, with
    # the last check on Monday, so Forecast uses the Fridays and warns.
    (["2026-01-16", "2026-01-30", "2026-02-13", "2026-02-27", "2026-03-16"], 2, "2026-03-27",
     ["2026-03-27", "2026-04-10", "2026-04-24"], 910),
    # The 5th and 19th in the euro area: Apr 5 was Easter Sunday.
    (["2026-04-07", "2026-04-20", "2026-05-05", "2026-05-19", "2026-06-05"], 1, "2026-06-16", ["2026-06-19", "2026-07-06"], 1300),
    # The 5th and 20th in the UK: Apr 20 was Easter Sunday and May 5 a bank holiday.
    (["2025-04-22", "2025-05-06", "2025-05-20", "2025-06-05", "2025-06-20"], 1, "2025-07-01", ["2025-07-07", "2025-07-21"], 1300),
    # The 3rd and 17th in Scotland, or the business day before: Aug 3 was a bank holiday there.
    (["2026-06-17", "2026-07-03", "2026-07-17", "2026-07-31", "2026-08-17"], 2, "2026-08-28", ["2026-09-03", "2026-09-17"], 910),
    # The 14th and 28th in Northern Ireland: Jul 14 was a bank holiday there.
    (["2025-06-16", "2025-06-30", "2025-07-15", "2025-07-28", "2025-08-14"], 2, "2025-08-25", ["2025-08-28", "2025-09-15"], 910),
    # The 1st and 15th in Ireland, or the business day before: Jun 1 was a holiday there that isn't on the list.
    (["2026-04-15", "2026-05-01", "2026-05-15", "2026-05-29", "2026-06-15"], 2, "2026-06-16", ["2026-07-01", "2026-07-15"], 910),
])
def test_twice_a_month_pay_moved_by_a_bank_holiday_keeps_two_checks(books, days, changed, today, due, pay, by_hand):
    key = _paid_on(books, days, [1300] * (5 - changed) + [910] * changed)
    if by_hand:
        api.save_settings(books, {"reports_paycheck_overrides": {key: True}})
    result = reports.forecast(books, date.fromisoformat(today), 30, paychecks={key: "add"})
    assert _events(result, "paycheck") == [(d, pay) for d in due]
    if len(due) == 3:   # the other date it shows is April 1, a day after this payer's March 31, so only the first is checked
        assert _could_be(result)[0] == due[0]


@pytest.mark.parametrize("by_hand", [False, True])
@pytest.mark.parametrize(("days", "changed", "today", "due", "pay"), [
    # The 3rd and 17th in Northern Ireland, or the business day before: Mar 17 was St Patrick's Day, so pay came 11 days
    # after Mar 3.
    (["2025-02-03", "2025-02-17", "2025-03-03", "2025-03-14", "2025-04-03"], 2, "2025-04-04", ["2025-04-17", "2025-05-02"], 910),
    (["2025-02-03", "2025-02-17", "2025-03-03", "2025-03-14", "2025-04-03"], 2, "2025-04-15", ["2025-04-17", "2025-05-02"], 910),
    # No holiday, only weekends: the 15th and the last day (Feb 15, then Feb 26), and the 7th and 22nd (Feb 22, then Mar 5).
    (["2026-12-15", "2026-12-31", "2027-01-15", "2027-01-29", "2027-02-15", "2027-02-26", "2027-03-15"], 1, "2027-03-25",
     ["2027-03-31", "2027-04-15"], 1300),
    (["2026-12-22", "2027-01-07", "2027-01-22", "2027-02-05", "2027-02-22", "2027-03-05", "2027-03-22"], 2, "2027-04-01",
     ["2027-04-07", "2027-04-22"], 910),
])
def test_twice_a_month_paydays_eleven_days_apart_are_both_paychecks(books, days, changed, today, due, pay, by_hand):
    key = _paid_on(books, days, [1300] * (len(days) - changed) + [910] * changed)
    if by_hand:
        api.save_settings(books, {"reports_paycheck_overrides": {key: True}})
    result = reports.forecast(books, date.fromisoformat(today), 30, paychecks={key: "add"})
    assert _events(result, "paycheck") == [(d, pay) for d in due]   # and no payday shown as overdue


def test_twice_a_month_checks_that_share_a_weekday_by_chance_keep_two_checks(books):
    """The 2nd and 17th, or the next business day, when Presidents' Day moved one: all five within two days of a Monday. The
    15th fits these checks exactly as well (Feb 15 and Mar 15 were Saturdays), and of two exact fits it's the more common payday."""
    key = _paid_on(books, ["2025-02-03", "2025-02-18", "2025-03-03", "2025-03-17", "2025-04-02"], [1300] * 3 + [910] * 2)
    result = reports.forecast(books, date(2025, 4, 13), 30, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2025-04-15", 910), ("2025-05-02", 910)]


@pytest.mark.parametrize("extra", ["2026-06-16", "2026-06-17", "2026-06-23", "2026-06-24"])
def test_an_extra_close_to_a_twice_a_month_check_is_not_a_paycheck(books, extra):
    """The 1st and 15th: a credit 1, 2, 8 or 9 days after a check has no payday of its own, so it isn't one."""
    days = ["2026-04-01", "2026-04-15", "2026-05-01", "2026-05-15", "2026-06-01", "2026-06-15"]
    key = _paid_on(books, [*days, extra], [1300] * 6 + [910])
    result = reports.forecast(books, date.fromisoformat(extra) + timedelta(days=1), 30, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-07-01", 1300), ("2026-07-15", 1300)]


@pytest.mark.parametrize(("days", "extra", "today", "due"), [
    # The 10th and 25th, then the 1st and 15th, or the business day before: the extra comes eight or nine days after the
    # last check, and only days off that aren't on the list would give it a payday.
    (["2026-01-23", "2026-02-10", "2026-02-25", "2026-03-10", "2026-03-25"], "2026-04-02", "2026-04-06",
     ["2026-04-10", "2026-04-24"]),
    (["2024-08-01", "2024-08-15", "2024-08-30", "2024-09-13", "2024-10-01"], "2024-10-10", "2024-10-12",
     ["2024-10-15", "2024-11-01"]),
])
def test_an_extra_that_needs_unlisted_days_off_does_not_move_the_next_paycheck(books, days, extra, today, due):
    key = _paid_on(books, days, [1300] * 5)
    today = date.fromisoformat(today)
    assert _events(reports.forecast(books, today, 30, paychecks={key: "add"}), "paycheck") == [(d, 1300) for d in due]
    _txn(books, "extra", extra, -910, "Example Payroll", "wages")
    assert _events(reports.forecast(books, today, 30, paychecks={key: "add"}), "paycheck") == [(d, 1300) for d in due]
    assert reports.forecast(books, today, 7, paychecks={key: "add"})["expected"]["in"] == 1300


@pytest.mark.parametrize("by_hand", [False, True])
@pytest.mark.parametrize(("step", "first", "before", "moved", "then", "due"), [
    # Every other Friday, and Dec 26 is Boxing Day: the first smaller check comes before both holidays.
    (14, "2025-10-03", 6, ["2025-12-24"], ["2026-01-09"], ["2026-01-23", "2026-02-06"]),
    (14, "2025-10-03", 6, ["2025-12-26"], ["2026-01-09"], ["2026-01-23", "2026-02-06"]),        # on time
    (14, "2025-10-03", 6, ["2025-12-29"], ["2026-01-09"], ["2026-01-23", "2026-02-06"]),        # the business day after
    # Fridays, and Good Friday pay on the Tuesday after Easter: nearer the next payday than its own.
    (7, "2026-02-27", 5, ["2026-04-07"], ["2026-04-10"], ["2026-04-17", "2026-04-24", "2026-05-01", "2026-05-08"]),
    # Thursdays, with Christmas in 2025 and New Year's Day both a day early: Wednesday isn't the new payday.
    (7, "2025-12-04", 3, ["2025-12-24", "2025-12-31"], ["2026-01-08"], ["2026-01-15", "2026-01-22", "2026-01-29", "2026-02-05"]),
    # The same, with the usual pay at Christmas.
    (7, "2025-12-04", 3, ["2025-12-24:1300", "2025-12-31"], ["2026-01-08"],
     ["2026-01-15", "2026-01-22", "2026-01-29", "2026-02-05"]),
])
def test_a_pay_change_counts_when_a_bank_holiday_moved_its_first_check(books, step, first, before, moved, then, due, by_hand):
    usual = [(date.fromisoformat(first) + timedelta(days=step * i)).isoformat() for i in range(before)]
    changed = [(d, float(a or 910)) for d, _, a in (m.partition(":") for m in moved)] + [(d, 910) for d in then]
    key = _paid_on(books, [*usual, *(d for d, _ in changed)], [1300] * before + [a for _, a in changed])
    if by_hand:
        api.save_settings(books, {"reports_paycheck_overrides": {key: True}})
    result = reports.forecast(books, date.fromisoformat(then[-1]) + timedelta(days=1), 30, paychecks={key: "add"})
    assert _events(result, "paycheck") == [(d, 910) for d in due]
    assert _reviewed(result, key) is None


def test_a_bank_holiday_does_not_explain_twice_a_month_checks_that_share_no_weekday(books):
    """The 5th and 20th, or the next business day, with an extra right after the last check. Martin Luther King Day did move a
    check, but no weekday fits all four, so the holiday mustn't pull the next payday earlier and add a third paycheck."""
    key = _paid_on(books, ["2025-01-06", "2025-01-21", "2025-02-05", "2025-02-20", "2025-02-21"], [1300] * 4 + [910])
    result = reports.forecast(books, date(2025, 3, 4), 30, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2025-03-05", 1300), ("2025-03-20", 1300)]


@pytest.mark.parametrize("cut", [910, 1690])
@pytest.mark.parametrize(("usual", "changed", "today", "due"), [
    # Fridays, both checks at the new pay on time, and an extra from the same payer on the Tuesday between them.
    (["2025-03-07", "2025-03-14", "2025-03-21", "2025-03-28", "2025-04-04", "2025-04-11", "2025-04-18", "2025-04-25"],
     ["2025-05-02", "2025-05-06", "2025-05-09"], "2025-05-10", ["2025-05-16", "2025-05-23", "2025-05-30", "2025-06-06"]),
    # Every other Friday, the first check at the new pay two business days late, after New Year's Day.
    (["2025-11-07", "2025-11-21", "2025-12-05", "2025-12-19"], ["2026-01-06", "2026-01-16"], "2026-01-17",
     ["2026-01-30", "2026-02-13"]),
    # The same without a holiday near it, late and early.
    (["2025-08-01", "2025-08-15", "2025-08-29", "2025-09-12"], ["2025-09-30", "2025-10-10"], "2025-10-11",
     ["2025-10-24", "2025-11-07"]),
    (["2025-08-01", "2025-08-15", "2025-08-29", "2025-09-12"], ["2025-09-24", "2025-10-10"], "2025-10-11",
     ["2025-10-24", "2025-11-07"]),
])
def test_a_pay_change_counts_whatever_day_its_checks_posted(books, usual, changed, today, due, cut):
    key = _paid_on(books, [*usual, *changed], [1300] * len(usual) + [cut] * len(changed))
    result = reports.forecast(books, date.fromisoformat(today), 30, paychecks={key: "add"})
    assert _events(result, "paycheck") == [(d, cut) for d in due]


@pytest.mark.parametrize(("changed", "note"), [
    ([], None),
    ([910], None),                                    # one odd check changes nothing yet
    ([910] * 2, "Forecast now uses $910 a paycheck. It was $1,300."),
    ([910] * 4, "Forecast now uses $910 a paycheck. It was $1,300."),
    ([910] * 5, None),                                # no longer news
    ([1690.5] * 2, "Forecast now uses $1,690.50 a paycheck. It was $1,300."),
    ([1350] * 3, None),                               # a small raise
    ([1000, 1400, 1150, 1500, 950, 1250], None),      # pay that varies
])
@pytest.mark.parametrize("step", [7, 14])
def test_forecast_says_when_it_moved_to_a_new_pay(books, step, changed, note):
    key = _payroll(books, [1300] * 8 + changed, first=TODAY - timedelta(days=1 + step * (7 + len(changed))), step=step)
    result = reports.forecast(books, TODAY, paychecks={key: "add"})
    said = [w.partition(": ")[2] for w in result["warnings"] if "Forecast now uses" in w]
    assert said == ([note] if note else [])
    assert [w for w in reports.forecast(books, TODAY)["warnings"] if "Forecast now uses" in w] == []   # not added, not in the line


def test_two_credits_around_a_closed_payday_are_not_both_paychecks(books):
    """Boxing Day pay with an extra the same week: neither one is taken as the new pay, and no payday is added."""
    days = ["2025-10-03", "2025-10-17", "2025-10-31", "2025-11-14", "2025-11-28", "2025-12-12"]
    key = _paid_on(books, [*days, "2025-12-24", "2025-12-29"], [1300] * 6 + [910] * 2)
    result = reports.forecast(books, date(2025, 12, 30), 30, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-01-09", 1300), ("2026-01-23", 1300)]
    assert _reviewed(result, key) == "2025-12-26"


@pytest.mark.parametrize(("due", "first", "end"), [
    ("2026-11-10", "2026-11-09", "2026-11-12"),       # Veterans Day after it
    ("2025-12-26", "2025-12-24", "2025-12-29"),       # Christmas before it, a weekend after it
    ("2026-04-03", "2026-04-02", "2026-04-07"),       # Good Friday to Easter Monday
    ("2026-10-22", "2026-10-21", "2026-10-23"),
])
@pytest.mark.parametrize("late", [False, True])
def test_a_check_can_post_one_business_day_early_or_late(books, due, first, end, late):
    payday, posted = date.fromisoformat(due), end if late else first
    key = _payroll(books, [1300] * 8, first=payday - timedelta(weeks=16))
    _txn(books, "this_check", posted, -1300, "Example Payroll", "wages")
    result = reports.forecast(books, date.fromisoformat(posted), 35, paychecks={key: "add"})
    assert _events(result, "paycheck") == [((payday + timedelta(weeks=w)).isoformat(), 1300) for w in (2, 4)]
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert source["last_date"] == posted and _reviewed(result, key) is None


def test_bank_holidays():
    def closed(year):
        return {f"{d:%m-%d}" for d in reports._bank_holidays(year)}
    # Good Friday and Easter Monday, the US and UK Mondays (Aug 3 is Scotland's), Thanksgiving. July 4 was a Saturday, which US
    # banks don't make up; July 12 was a Sunday, which Northern Ireland does.
    assert closed(2026) == {"01-01", "01-02", "01-19", "02-16", "03-17", "04-03", "04-06", "05-01", "05-04", "05-25", "06-19",
                            "07-13", "08-03", "08-31", "09-07", "10-12", "11-11", "11-26", "11-30", "12-25", "12-28"}
    assert {"11-23", "04-14", "04-17"} <= closed(2028)                       # November begins on a Wednesday
    assert {"12-27", "12-28", "07-05", "01-04"} <= closed(2027)              # Christmas and Jan 2 on a weekend, July 4 on a Sunday


@pytest.mark.parametrize(("amounts", "pay"), [([1300] * 3 + [910] * 2, 910), ([1300] * 4 + [910], 1300), ([1300] * 5, 1300)])
def test_a_changed_check_whose_date_fits_two_schedules_is_flagged(books, amounts, pay):
    """The 15th and the last day of the month, or every second Friday with the last check posted on Monday. Forecast uses the
    Fridays, shows both dates, and holds no payday back."""
    days = ["2025-01-31", "2025-02-14", "2025-02-28", "2025-03-14", "2025-03-31"]
    key = _paid_on(books, days, amounts)
    result = reports.forecast(books, date(2025, 4, 10), 30, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2025-04-11", pay), ("2025-04-25", pay), ("2025-05-09", pay)]
    assert _could_be(result) == ("2025-04-11", "2025-04-15") and _reviewed(result, key) is None


EVERY_SECOND_TUESDAY = [date(2025, 8, 26) + timedelta(weeks=2 * i) for i in range(7)]   # to Nov 18


@pytest.mark.parametrize(("pay", "credit", "on"), [
    (910, None, None), (910, 1250, 5), (910, 1250, 6), (910, 390, 5), (910, 390, 6), (910, 910, 5), (1690, 1250, 5), (1690, 1250, 6)])
def test_a_new_pay_counts_from_its_second_check_whatever_else_came_that_day(books, pay, credit, on):
    """The last two checks are a cut or a raise, and a separate credit came with one of them: about the old pay, or exactly what
    was cut."""
    key = _paid_on(books, [d.isoformat() for d in EVERY_SECOND_TUESDAY], [1300] * 5 + [pay] * 2)
    if credit:
        _txn(books, "credit", EVERY_SECOND_TUESDAY[on].isoformat(), -credit, "Example Payroll", "wages")
    result = reports.forecast(books, date(2025, 11, 28), 30, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2025-12-02", pay), ("2025-12-16", pay)]
    assert _reviewed(result, key) is None
    assert any(f"Forecast now uses ${pay:,} a paycheck. It was $1,300." in w for w in result["warnings"])


@pytest.mark.parametrize("credit", [1250, 390])
def test_one_odd_check_with_a_credit_that_day_keeps_the_usual_pay(books, credit):
    key = _paid_on(books, [d.isoformat() for d in EVERY_SECOND_TUESDAY], [1300] * 6 + [910])
    _txn(books, "credit", EVERY_SECOND_TUESDAY[6].isoformat(), -credit, "Example Payroll", "wages")
    result = reports.forecast(books, date(2025, 11, 28), 30, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2025-12-02", 1300), ("2025-12-16", 1300)]


@pytest.mark.parametrize("last", [[1165, 1178], [1178, 1165], [1442, 1455], [1455, 1442]])
def test_a_small_pay_change_counts_when_only_one_of_its_checks_looks_new(books, last):
    """Pay that drifts a little changes by about 10%: one of the two new checks is still within 10% of the old pay."""
    key = _paid_on(books, [d.isoformat() for d in EVERY_SECOND_TUESDAY], [1291, 1311, 1313, 1289, 1293, *last])
    result = reports.forecast(books, date(2025, 11, 28), 30, paychecks={key: "add"})
    assert [day for day, _ in _events(result, "paycheck")] == ["2025-12-02", "2025-12-16"]
    assert result["expected"]["in"] == pytest.approx(sum(last), rel=.01)
    assert _reviewed(result, key) is None and any("Forecast now uses" in w for w in result["warnings"])


@pytest.mark.parametrize("amounts", [[1300, 910, 910], [1300, 1690, 1690], [1300] * 3])
def test_a_source_added_by_hand_needs_no_more_history_than_a_suggested_one(books, amounts):
    key = _payroll(books, amounts, first=date(2026, 10, 16))
    today = date(2026, 11, 14)
    suggested = _events(reports.forecast(books, today, paychecks={key: "add"}), "paycheck")
    assert suggested == [("2026-11-27", amounts[-1]), ("2026-12-11", amounts[-1])]
    for exclude_outliers in (True, False):
        api.save_settings(books, {"reports_paycheck_overrides": {key: exclude_outliers}})
        assert _events(reports.forecast(books, today), "paycheck") == suggested


def test_steady_twice_a_month_pay_never_adds_an_extra_paycheck(books):
    key = _paid_on(books, TWICE_A_MONTH[:11], [1300] * 11)
    result = reports.forecast(books, date(2026, 6, 25), 30, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-06-30", 1300), ("2026-07-15", 1300)]


def test_a_very_short_twice_a_month_check_is_flagged(books):
    key = _paid_on(books, TWICE_A_MONTH[:15], [1300] * 14 + [780])
    result = reports.forecast(books, date(2026, 8, 15), 30, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-08-31", 1300)] and _reviewed(result, key) == "2026-08-14"


def test_an_extra_between_twice_a_month_checks_is_left_out(books):
    key = _paid_on(books, [*TWICE_A_MONTH[:14], "2026-08-06"], [1300] * 14 + [910])
    result = reports.forecast(books, date(2026, 8, 7), 30, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-08-14", 1300), ("2026-08-31", 1300)]


@pytest.mark.parametrize(("changed", "after", "pay"), [
    ([2100], 1, 3000), ([2100], 10, 3000), ([2100] * 2, 1, 2100), ([2100] * 2, 10, 2100), ([2100] * 3, 10, 2100),
])
def test_monthly_pay_moved_off_weekends_can_change(books, changed, after, pay):
    days = ["2026-01-15", "2026-02-13", "2026-03-13", "2026-04-15", "2026-05-15", "2026-06-15", "2026-07-15",
            "2026-08-14", "2026-09-15"]
    days = days[:6 + len(changed)]
    key = _paid_on(books, days, [3000] * 6 + changed)
    today = date.fromisoformat(days[-1]) + timedelta(days=after)
    result = reports.forecast(books, today, 33, paychecks={key: "add"})
    assert [a for _, a in _events(result, "paycheck")] == [pay] and _reviewed(result, key) is None


def test_a_delayed_regular_paycheck_and_an_extra_do_not_fill_the_same_cycle(books):
    key = _payroll(books, [1300] * 8 + [910, 910], first=date(2026, 7, 24))
    # Nov 13 really was short. The Nov 27 credit is separate from payroll, which arrived Monday instead of Friday.
    _txn(books, "monday_paycheck", "2026-11-30", -1300, "Example Payroll", "wages")
    result = reports.forecast(books, date(2026, 12, 1), paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-12-11", 1300), ("2026-12-25", 1300)]
    assert result["expected"]["in"] == 2600


@pytest.mark.parametrize(("posted", "today", "events", "total"), [
    # Four days after the credit is too close for a separate weekly paycheck; six days fits the cadence. The first one can be
    # Christmas Day's pay on the next business day, so payday stays a Friday.
    ("2026-12-29", date(2026, 12, 30), [("2027-01-01", 1300), ("2027-01-08", 1300)], 2600),
    ("2026-12-31", date(2027, 1, 1), [("2027-01-08", 910), ("2027-01-15", 910)], 1820),
])
def test_changed_weekly_amounts_must_fit_separate_pay_cycles(books, posted, today, events, total):
    key = _payroll(books, [1300] * 8 + [910, 910], first=date(2026, 10, 23), step=7)
    _txn(books, "regular_paycheck", posted, -1300, "Example Payroll", "wages")
    result = reports.forecast(books, today, 15, paychecks={key: "add"})
    assert _events(result, "paycheck") == events
    assert result["expected"]["in"] == total


@pytest.mark.parametrize("extra_on_payday", [False, True])
def test_a_holiday_shift_does_not_make_the_next_off_cycle_credit_a_paycheck(books, extra_on_payday):
    key = _payroll(books, [1300] * 8, first=date(2026, 10, 2), step=7)
    _txn(books, "early_paycheck", "2026-11-26", -1300, "Example Payroll", "wages")
    if extra_on_payday:
        _txn(books, "holiday_credit", "2026-11-26", -1250, "Example Payroll", "wages")
    _txn(books, "extra_credit", "2026-12-03", -910, "Example Payroll", "wages")
    result = reports.forecast(books, date(2026, 12, 4), 15, paychecks={key: "add"})
    # Thursday's credit could be another early check, so Friday's payday is flagged and not paid again.
    assert _events(result, "paycheck") == [("2026-12-11", 1300), ("2026-12-18", 1300)]
    assert result["expected"]["in"] == 2600
    assert _reviewed(result, key) == "2026-12-04"

    for day, amount in [("2026-12-04", 1300), ("2026-12-11", 1300), ("2026-12-18", 910), ("2026-12-25", 910)]:
        _txn(books, f"pay_{day}", day, -amount, "Example Payroll", "wages")
    if extra_on_payday:
        _txn(books, "friday_credit", "2026-12-11", -1250, "Example Payroll", "wages")
    result = reports.forecast(books, date(2026, 12, 26), 14, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2027-01-01", 910), ("2027-01-08", 910)]
    assert result["expected"]["in"] == 1820


@pytest.mark.parametrize(("nov", "dec"), [("2026-11-30", "2026-12-31"), ("2026-11-27", "2027-01-01")])
def test_a_raise_on_a_short_months_last_day_preserves_the_month_end_schedule(books, nov, dec):
    for day, amount in [("2026-08-31", 1300), ("2026-09-30", 1300), ("2026-10-31", 1300),
                        (nov, 1690), (dec, 1690)]:
        _txn(books, f"pay_{day}", day, -amount, "Example Payroll", "wages")
    key = "acc_chk|USD|example payroll"
    result = reports.forecast(books, date(2027, 1, 1), 60, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2027-01-31", 1690), ("2027-02-28", 1690)]


def test_a_changed_bimonthly_paycheck_keeps_the_established_month_end_anchor(books):
    for day, amount in [("2025-12-31", 1300), ("2026-02-28", 1300), ("2026-04-30", 1300),
                        ("2026-06-30", 1690)]:
        _txn(books, f"pay_{day}", day, -amount, "Example Payroll", "wages")
    key = "acc_chk|USD|example payroll"
    result = reports.forecast(books, date(2026, 6, 30), 62, paychecks={key: "add"})
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert (source["last_date"], source["next_expected"]) == ("2026-04-30", "2026-08-31")
    assert _reviewed(result, key) == "2026-06-30"   # one larger check: not the last one it's sure of
    assert result["expected"]["in"] == 0


def test_credits_on_one_shifted_monthly_payday_do_not_confirm_a_new_anchor(books):
    for i, day in enumerate(["2026-04-30", "2026-05-31", "2026-06-30", "2026-07-31", "2026-08-31",
                             "2026-09-28", "2026-09-28", "2026-09-28"]):
        _txn(books, f"month_end_{i}", day, -1300, "Example Payroll", "wages")
    _txn(books, "extra_credit", "2026-10-28", -910, "Example Payroll", "wages")
    key = "acc_chk|USD|example payroll"
    result = reports.forecast(books, date(2026, 10, 28), paychecks={key: "add"})
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert (source["last_date"], source["next_expected"]) == ("2026-09-28", "2026-11-30")   # still the month end
    assert _events(result, "paycheck") == []
    assert result["expected"]["in"] == 0
    assert _reviewed(result, key) == "2026-10-31"


@pytest.mark.parametrize(("posted", "forecast_day", "events"), [
    # A standalone bonus on payday is not proof that pay landed. Call out the ambiguity.
    ("2026-11-12", TODAY, [("2026-11-26", 1300), ("2026-12-10", 1300)]),
    # A combined payment can arrive early; don't add an overdue duplicate to the opening balance.
    ("2026-11-11", TODAY, [("2026-11-26", 1300), ("2026-12-10", 1300)]),
    # A recent ambiguous payday should not make the whole source disappear as stale.
    ("2026-11-12", date(2026, 11, 27), [("2026-11-27", 1300), ("2026-12-10", 1300), ("2026-12-24", 1300)]),
])
def test_large_deposit_near_payday_flags_only_that_cycle(books, posted, forecast_day, events):
    key = _payroll(books, [1300] * 4)
    _txn(books, "large_deposit", posted, -5000, "Example Payroll", "wages")
    payload = reports.forecast(books, forecast_day, paychecks={key: "add"})
    src = next(s for s in payload["paychecks"]["detected"] if s["key"] == key)
    assert src["last_date"] == "2026-10-29"
    assert src["payday_needs_review"] == "2026-11-12"
    assert any("check whether" in w and "Example Payroll" in w for w in payload["warnings"])
    assert _events(payload, "paycheck") == events
    # Once the separate regular check arrives, the schedule doesn't need a warning for that cycle.
    _txn(books, "regular_deposit", "2026-11-12", -1300, "Example Payroll", "wages")
    resolved = reports.forecast(books, TODAY, paychecks={key: "add"})
    assert "payday_needs_review" not in next(s for s in resolved["paychecks"]["detected"] if s["key"] == key)
    assert _events(resolved, "paycheck") == [("2026-11-26", 1300), ("2026-12-10", 1300)]


@pytest.mark.parametrize(("due", "posted"), [
    (date(2026, 12, 4), "2026-12-07"),  # Friday's payday could post the following Monday.
    (date(2026, 12, 7), "2026-12-04"),  # Monday's payday could post the preceding Friday.
    (date(2026, 12, 8), "2026-12-10"),  # Preserve the existing two-calendar-day warning.
])
def test_large_deposit_warns_across_the_payday_window(books, due, posted):
    key = _payroll(books, [1300] * 11, first=due - timedelta(weeks=22))
    _txn(books, "large_deposit", posted, -5000, "Example Payroll", "wages")
    result = reports.forecast(books, max(due, date.fromisoformat(posted)), paychecks={key: "add"})
    assert _events(result, "paycheck") == [((due + timedelta(weeks=w)).isoformat(), 1300) for w in (2, 4)]
    assert result["expected"]["in"] == 2600
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert source["last_date"] == (due - timedelta(weeks=2)).isoformat()
    assert source["payday_needs_review"] == due.isoformat()
    assert any(f"check whether the deposit near {due}" in warning for warning in result["warnings"])


def test_manual_source_can_include_or_ignore_outliers_without_duplicate_events(books):
    key = _payroll(books, [1300, 1300, 1300, 1300, 5000])
    api.save_settings(books, {"reports_paychecks": {key: "add"}, "reports_paycheck_overrides": {key: True}})
    filtered = reports_page.forecast(books, {}, TODAY)
    source = next(s for s in filtered["paychecks"]["sources"] if s["key"] == key)
    assert source == {"key": key, "label": "Example Payroll", "account_id": "acc_chk",
                      "account_name": "Everyday checking", "manual": True, "detected": True, "exclude_outliers": True,
                      "saved_answer": "add"}
    assert _events(filtered, "paycheck") == [("2026-11-26", 1300), ("2026-12-10", 1300)]
    saved = api.save_settings(books, {"reports_paycheck_overrides": {key: False}})
    assert saved["reports_paycheck_overrides"] == {key: False}
    unfiltered = reports.forecast(books, TODAY)
    assert _events(unfiltered, "paycheck") == [("2026-11-26", 1300), ("2026-12-10", 1300)]
    api.save_settings(books, {"reports_paycheck_overrides": {}, "reports_paychecks": {}})
    assert _events(reports.forecast(books, TODAY), "paycheck") == []


def test_manual_source_cannot_invent_an_unknown_cadence(books):
    key = _payroll(books, [1300] * 2)
    before = reports_page.forecast(books, {}, TODAY)
    assert any(s["key"] == key and not s["detected"] for s in before["paychecks"]["sources"])
    api.save_settings(books, {"reports_paycheck_overrides": {key: False}})
    after = reports_page.forecast(books, {}, TODAY)
    assert any(s["key"] == key and s["manual"] and not s["detected"] for s in after["paychecks"]["sources"])
    assert _events(after, "paycheck") == []


def test_planned_inflows_are_one_off_forecast_only_and_respect_account_and_window(books):
    row = {"label": "Expected reimbursement", "date": "2026-11-20", "amount": "42.75", "account_id": "acc_sav"}
    baseline = books.execute("SELECT count(*) FROM transactions").fetchone()[0]
    saved, = api.save_settings(books, {"reports_planned_inflows": [row]})["reports_planned_inflows"]
    assert saved == row | {"id": saved["id"], "amount": 42.75, "currency": "USD"}
    assert _events(reports.forecast(books, TODAY), "planned_inflow") == []  # savings is not ticked
    accounts = ["acc_chk", "acc_sav"]
    assert _events(reports.forecast(books, TODAY, 5, accounts=accounts), "planned_inflow") == []
    included = reports.forecast(books, TODAY, 6, accounts=accounts)
    assert _events(included, "planned_inflow") == [("2026-11-20", 42.75)]
    assert included["expected"]["in"] == 42.75
    assert "planned_inflows" not in included
    assert reports_page.forecast(books, {}, TODAY)["planned_inflows"] == [saved]
    assert _events(reports.forecast(books, date(2026, 11, 21), accounts=accounts), "planned_inflow") == []
    edited, = api.save_settings(books, {"reports_planned_inflows": [saved | {"amount": "21.50"}]})["reports_planned_inflows"]
    assert edited == saved | {"amount": 21.50}
    assert api.save_settings(books, {"reports_planned_inflows": []})["reports_planned_inflows"] == []
    assert books.execute("SELECT count(*) FROM transactions").fetchone()[0] == baseline


@pytest.mark.parametrize(("leave", "count"), [
    ({"hide": ["acc_chk"]}, {"unhide": ["acc_chk"]}),
    ({"leave_out": {"spending": ["acc_chk"]}}, {"count_in": {"spending": ["acc_chk"]}}),
])
def test_an_account_left_out_takes_its_saved_inflows_off_the_page_and_keeps_them(books, leave, count):
    key = _payroll(books, [1300] * 5)
    plans = [{"label": f"Refund to {account}", "date": "2026-11-20", "amount": 42.75, "account_id": account}
             for account in ("acc_chk", "acc_sav")]
    saved = api.save_settings(books, {"reports_paycheck_overrides": {key: True}, "reports_planned_inflows": plans}, today=TODAY)
    before = reports_page.forecast(books, {}, TODAY)
    assert [s["key"] for s in before["paychecks"]["sources"] if s["manual"]] == [key]
    assert [p["label"] for p in before["planned_inflows"]] == ["Refund to acc_chk", "Refund to acc_sav"]

    assert visibility.change(books, **leave)
    page = reports_page.forecast(books, {}, TODAY)
    assert [p["label"] for p in page["planned_inflows"]] == ["Refund to acc_sav"]
    for payload in (page, reports.forecast(books, TODAY)):
        text = json.dumps(payload).casefold()
        assert "acc_chk" not in text and "example payroll" not in text
    # the page saves into the full lists, so changing another account's plan keeps these
    kept = api.settings(books)
    assert kept["reports_paycheck_overrides"] == {key: True}
    assert kept["reports_planned_inflows"] == saved["reports_planned_inflows"]
    edited = [p | {"amount": 50.0} if p["account_id"] == "acc_sav" else p for p in kept["reports_planned_inflows"]]
    assert api.save_settings(books, {"reports_planned_inflows": edited}, today=TODAY)["reports_planned_inflows"] == edited

    assert visibility.change(books, **count)
    after = reports_page.forecast(books, {}, TODAY)
    assert after["paychecks"]["sources"] == before["paychecks"]["sources"]
    assert after["planned_inflows"] == edited


def test_a_plan_on_a_duplicate_copy_stays_listed_so_it_can_be_moved(books):
    plan = {"label": "Expected refund", "date": "2026-11-20", "amount": 42.75, "account_id": "acc_chk"}
    row, = api.save_settings(books, {"reports_planned_inflows": [plan]}, today=TODAY)["reports_planned_inflows"]
    visibility.save_duplicates(books, ["acc_chk"], [{"simplefin": "acc_sav", "plaid": "acc_chk", "picked": "simplefin"}])
    page = reports_page.forecast(books, {}, TODAY)
    assert page["planned_inflows"] == [row] and _events(page, "planned_inflow") == []
    moved = row | {"account_id": "acc_sav"}
    assert api.save_settings(books, {"reports_planned_inflows": [moved]}, today=TODAY)["reports_planned_inflows"] == [moved]


def test_forecast_settings_limits_round_trip_in_utf16():
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA encoding = 'UTF-16'")
        db.init_schema(conn)
        conn.execute("INSERT INTO items (item_id, institution_id, institution_name, access_token, status, created_at) "
                     "VALUES ('item_a', 'ins_1', 'Bank', 'tok', 'active', ?)", (TS,))
        account = "example-checking-" + "x" * 50
        _account(conn, account, "Checking", "depository", "checking", 2000, 2000)
        row = {"label": "x" * 120, "date": "2026-11-20", "amount": 42.75, "account_id": account}
        plans = api.save_settings(conn, {"reports_planned_inflows": [row] * 100})["reports_planned_inflows"]
        assert len(plans) == 100
        assert api.settings(conn)["reports_planned_inflows"] == plans


def test_planned_inflow_can_match_early_different_deposit_and_unmatch(books):
    plan = {"label": "Expected reimbursement", "date": "2026-11-20", "amount": "42.75", "account_id": "acc_chk"}
    row, = api.save_settings(books, {"reports_planned_inflows": [plan]})["reports_planned_inflows"]
    _txn(books, "deposit_early", "2026-11-14", -40, "Example reimbursement", "other_income")
    ledger = [tuple(r) for r in books.execute("SELECT * FROM transactions ORDER BY transaction_id")]
    assert _events(reports.forecast(books, TODAY), "planned_inflow") == [("2026-11-20", 42.75)]

    update = row | {"matched_transaction_id": "deposit_early"}
    saved, = api.save_settings(books, {"reports_planned_inflows": [update]}, today=TODAY)["reports_planned_inflows"]
    assert saved == update
    payload = reports_page.forecast(books, {}, TODAY)
    assert _events(payload, "planned_inflow") == []
    assert payload["expected"]["in"] == 0
    assert payload["planned_inflows"] == [saved | {"match": {
        "transaction_id": "deposit_early", "date": "2026-11-14", "label": "Example reimbursement", "amount": 40}}]
    assert [tuple(r) for r in books.execute("SELECT * FROM transactions ORDER BY transaction_id")] == ledger
    assert "planned_inflows" not in reports.forecast(books, TODAY)

    books.execute("UPDATE transactions SET removed=1 WHERE transaction_id='deposit_early'")
    # An ordinary edit does not drop the link, even when the transaction no longer exists in the feed.
    edited, = api.save_settings(books, {"reports_planned_inflows": [row | {"label": "Revised reimbursement"}]},
                                today=TODAY)["reports_planned_inflows"]
    assert edited["matched_transaction_id"] == "deposit_early"
    unavailable = reports_page.forecast(books, {}, TODAY)
    assert unavailable["planned_inflows"] == [edited | {"match": None}]
    assert _events(unavailable, "planned_inflow") == []
    api.save_settings(books, {"reports_planned_inflows": [edited | {"matched_transaction_id": None}]}, today=TODAY)
    assert _events(reports.forecast(books, TODAY), "planned_inflow") == [("2026-11-20", 42.75)]


def test_planned_inflow_candidates_and_validation(books):
    plan = {"label": "Expected deposit", "date": "2026-11-15", "amount": "42.75", "account_id": "acc_chk"}
    first, second = api.save_settings(books, {"reports_planned_inflows": [plan, plan]})["reports_planned_inflows"]
    _txn(books, "exact", "2026-11-12", -42.75, "Exact", "other_income")
    _txn(books, "close", "2026-11-15", -45, "Close", "other_income")
    _txn(books, "old_exact", "2026-10-01", -42.75, "Old exact", "other_income")
    _txn(books, "pending", "2026-11-15", -42.75, "Pending", "other_income")
    books.execute("UPDATE transactions SET pending=1 WHERE transaction_id='pending'")
    _txn(books, "foreign", "2026-11-15", -42.75, "Foreign", "other_income", currency="EUR")
    _txn(books, "other_account", "2026-11-15", -42.75, "Other account", "other_income", account="acc_sav")
    _txn(books, "outflow", "2026-11-15", 42.75, "Outflow", "groceries")
    _txn(books, "own_transfer", "2026-11-15", -42.75, "Transfer", "transfer_out")
    _txn(books, "future", "2026-11-16", -42.75, "Future", "other_income")
    before = reports_page.forecast_inflow_matches(books, {"id": first["id"]}, TODAY)["candidates"]
    ids = [r["transaction_id"] for r in before]
    assert ids[:2] == ["exact", "close"]
    invalid = {"pending", "foreign", "other_account", "outflow", "own_transfer", "future", "unknown"}
    assert "old_exact" in ids and not invalid.intersection(ids)
    for bad_id in invalid:
        with pytest.raises(api.ApiError, match="posted deposit"):
            api.save_settings(books, {"reports_planned_inflows": [first | {"matched_transaction_id": bad_id}]}, today=TODAY)
    matched, _ = api.save_settings(books, {"reports_planned_inflows": [first | {"matched_transaction_id": "exact"}, second]},
                                   today=TODAY)["reports_planned_inflows"]
    after = reports_page.forecast_inflow_matches(books, {"id": second["id"]}, TODAY)["candidates"]
    assert "exact" not in {r["transaction_id"] for r in after}
    with pytest.raises(api.ApiError, match="already matched"):
        api.save_settings(books, {"reports_planned_inflows": [matched, second | {"matched_transaction_id": "exact"}]}, today=TODAY)
    with pytest.raises(api.ApiError, match="Unmatch"):
        api.save_settings(books, {"reports_planned_inflows": [matched | {"account_id": "acc_sav"}, second]}, today=TODAY)


@pytest.mark.parametrize("invalid", [{"amount": True}, {"amount": "NaN"}, {"amount": "1.111"}, {"amount": -1},
                                    {"amount": "1e99999"}, {"date": "2026-02-30"}, {"account_id": "acc_eur"},
                                    {"label": " "}, {"id": "unknown"}])
def test_bad_planned_inflow_cannot_partially_write_other_settings(books, invalid):
    row = {"label": "Test deposit", "date": "2026-11-20", "amount": "10.00", "account_id": "acc_chk"}
    with pytest.raises(api.ApiError) as exc:
        api.save_settings(books, {"reports_planned_inflows": [row | invalid], "reports_paychecks": {"test": "add"}})
    assert exc.value.field == "reports_planned_inflows"
    assert not reports.paycheck_answers(books)
