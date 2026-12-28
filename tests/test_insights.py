"""insights.py on fixture DBs: month maths, pace, caps, suggestions, recurring, alerts, cash flow, net worth."""

from __future__ import annotations

from datetime import date

import pytest

from factory import acct, bank, basic, cap, snapshot, tx
from hermes_finance import insights

TODAY = date(2026, 9, 25)


@pytest.fixture
def c(conn):
    basic(conn)
    return conn


# --- month helpers ---------------------------------------------------------------------------------

@pytest.mark.parametrize("month,days", [("2026-02", 28), ("2028-02", 29), ("2026-04", 30), ("2026-03", 31),
                                        ("2026-12", 31)])
def test_days_in_month(month, days):
    assert insights.days_in_month(month) == days


def test_add_months_crosses_years():
    assert insights.add_months("2026-01", -1) == "2025-12"
    assert insights.add_months("2025-12", 1) == "2026-01"
    assert insights.add_months("2026-09", -12) == "2025-09"


@pytest.mark.parametrize("bad", ["2026-13", "2026-00", "26-09", "2026-9", "2026-09-01", "", None, "abcd-ef"])
def test_parse_month_rejects(bad):
    with pytest.raises(ValueError):
        insights.parse_month(bad)


# --- 1. month_summary ------------------------------------------------------------------------------

def test_month_summary_current_month(c):
    tx(c, "2026-09-01", 100, "Rent Co", cat="Rent & Utilities")
    tx(c, "2026-09-03", 40, "Trader Joe's", cat="Groceries")
    tx(c, "2026-09-03", -10, "Trader Joe's", cat="Groceries")           # refund nets
    tx(c, "2026-09-10", 25, "Chipotle", cat="Eating Out", pending=True)
    tx(c, "2026-09-12", 500, "To Savings", cat="Transfers")             # never spend
    tx(c, "2026-09-15", -2000, "Payroll", cat="Income")
    tx(c, "2026-08-02", 50, "Amazon", cat="Other Shopping")
    tx(c, "2026-08-25", 30, "Amazon", cat="Other Shopping")
    tx(c, "2026-08-31", 70, "Amazon", cat="Other Shopping")
    tx(c, "2026-08-15", -1500, "Payroll", cat="Income")

    s = insights.month_summary(c, "2026-09", TODAY)

    assert s["is_current"] and s["day"] == 25 and s["days_in_month"] == 30 and s["days_left"] == 5
    assert s["mtd"] == 155.0
    assert len(s["cum"]) == 25 and s["cum"][0] == 100.0 and s["cum"][2] == 130.0 and s["cum"][-1] == 155.0
    assert len(s["cum_prev"]) == 31 and s["cum_prev"][-1] == 150.0
    assert s["prev_same_day"] == 80.0                  # Aug 1-25
    assert s["delta"] == 75.0 and s["prev_total"] == 150.0
    assert s["income"] == 2000.0 and s["income_prev"] == 1500.0
    assert (s["pending_spend"], s["pending_count"]) == (25.0, 1)


def test_month_summary_boundaries_28_30_31(c):
    tx(c, "2026-01-31", 11, "A", cat="Other Shopping")
    tx(c, "2026-02-01", 5, "A", cat="Other Shopping")
    tx(c, "2026-02-28", 7, "A", cat="Other Shopping")
    tx(c, "2026-03-01", 3, "A", cat="Other Shopping")
    tx(c, "2026-03-31", 2, "A", cat="Other Shopping")
    tx(c, "2026-04-30", 9, "A", cat="Other Shopping")

    feb = insights.month_summary(c, "2026-02", date(2026, 3, 31))      # a finished 28-day month
    assert (feb["days_in_month"], feb["day"], feb["days_left"], len(feb["cum"])) == (28, 28, 0, 28)
    assert feb["mtd"] == 12.0 and len(feb["cum_prev"]) == 31 and feb["prev_total"] == 11.0
    assert feb["prev_same_day"] == 11.0                # finished month: compared with January's total

    mar = insights.month_summary(c, "2026-03", date(2026, 3, 31))      # 31 days after a 28-day month
    assert (mar["days_in_month"], mar["day"], len(mar["cum"]), len(mar["cum_prev"])) == (31, 31, 31, 28)
    assert mar["mtd"] == 5.0 and mar["prev_same_day"] == 12.0

    apr = insights.month_summary(c, "2026-04", date(2026, 4, 30))      # 30 days after a 31-day month
    assert (apr["days_in_month"], apr["day"], apr["days_left"]) == (30, 30, 0)
    assert apr["prev_same_day"] == 3.0                 # March 1-30: the 31st isn't the same day
    assert apr["mtd"] == 9.0

    early = insights.month_summary(c, "2026-03", date(2026, 3, 1))
    # a row dated after today still counts: it lands on today, so the chart ends at the month-to-date total
    assert early["day"] == 1 and early["cum"] == [5.0] == [early["mtd"]]
    assert early["prev_same_day"] == 5.0              # February 1

    future = insights.month_summary(c, "2026-05", date(2026, 4, 30))
    assert future["day"] == 0 and future["cum"] == [] and future["mtd"] == 0.0 and future["days_left"] == 31


def test_leap_february(c):
    tx(c, "2028-02-29", 4, "A", cat="Other Shopping")
    s = insights.month_summary(c, "2028-02", date(2028, 3, 5))
    assert s["days_in_month"] == 29 and len(s["cum"]) == 29 and s["mtd"] == 4.0


# --- 2. pace_projection ----------------------------------------------------------------------------

def _monthly(c, merchant, amount, days, cat):
    for d in days:
        tx(c, d, amount, merchant, cat=cat)


def test_pace_projection_parts_add_up(c):
    # rent (fixed category) + a monthly car payment (recurring merchant) + day-to-day spending
    _monthly(c, "Rent Co", 1500, ["2026-06-01", "2026-07-01", "2026-08-01", "2026-09-01"], "Rent & Utilities")
    _monthly(c, "Zenith Financial Services", 465.10, ["2026-06-05", "2026-07-05", "2026-08-05", "2026-09-05"],
             "Car payment")
    _monthly(c, "GEICO", 165.03, ["2026-06-26", "2026-07-26", "2026-08-26"], "Insurance")   # due Sep 26, not yet seen
    tx(c, "2026-09-02", 60, "Trader Joe's", cat="Groceries")
    tx(c, "2026-09-20", 140, "Amazon", cat="Other Shopping")

    p = insights.pace_projection(c, "2026-09", TODAY)

    assert p["mtd"] == 2165.10
    assert p["fixed_mtd"] == 1965.10                   # rent + the recurring car payment
    assert p["discretionary_mtd"] == 200.0
    assert (p["days_elapsed"], p["days_left"]) == (25, 5)
    assert p["daily_pace"] == 8.0 and p["pace_add"] == 40.0
    assert [b["merchant"] for b in p["bills_due"]] == ["GEICO"]
    assert p["bills_due_total"] == 165.03
    assert p["projection"] == round(p["mtd"] + p["pace_add"] + p["bills_due_total"], 2) == 2370.13


def test_pace_projection_past_month_is_the_total(c):
    tx(c, "2026-08-10", 90, "Amazon", cat="Other Shopping")
    p = insights.pace_projection(c, "2026-08", TODAY)
    assert p["days_left"] == 0 and p["pace_add"] == 0.0 and p["bills_due"] == []
    assert p["projection"] == p["mtd"] == 90.0


def test_pace_projection_counts_a_one_time_purchase_once(c):
    # $640 RAM off Reddit on day 6 is not "$107 a day for the rest of the month"
    tx(c, "2026-09-02", 60, "Trader Joe's", cat="Groceries")
    tx(c, "2026-09-06", 640, "Robert Nyari", cat="Other Shopping")
    p = insights.pace_projection(c, "2026-09", TODAY)
    assert p["one_offs"] == [{"date": "2026-09-06", "merchant": "Robert Nyari", "category": "Other Shopping",
                              "amount": 640.0}]
    assert p["one_off_total"] == 640.0
    assert p["discretionary_mtd"] == 60.0 and p["pace_add"] == 12.0          # 60 / 25 days * 5 left
    assert p["projection"] == 700.0 + 12.0
    assert insights.category_pace(c, "2026-09", TODAY)["Other Shopping"] == 640.0  # same rule per category


def test_pace_projection_keeps_a_regular_merchants_big_charge_in_the_pace(c):
    for d in ("2026-06-10", "2026-07-10", "2026-08-10"):
        tx(c, d, 120, "Costco", cat="Groceries")
    tx(c, "2026-09-05", 300, "Costco", cat="Groceries")            # big, but Costco is a regular
    tx(c, "2026-09-07", 299.99, "Best Buy", cat="Other Shopping")        # just under the threshold
    p = insights.pace_projection(c, "2026-09", TODAY)
    assert p["one_offs"] == [] and p["one_off_total"] == 0.0
    assert p["discretionary_mtd"] == 599.99


def test_pace_projection_empty_month(c):
    p = insights.pace_projection(c, "2026-09", date(2026, 9, 1))
    assert p["projection"] == 0.0 and p["daily_pace"] == 0.0


# --- 3. category_spend / 4. budgets ----------------------------------------------------------------

def test_category_spend_statuses(c):
    tx(c, "2026-09-03", 100, "CVS", cat="Other Health")            # cap 100 -> exactly 100%: over
    tx(c, "2026-09-03", 80, "Chipotle", cat="Eating Out")     # cap 100 -> exactly 80%: warn
    tx(c, "2026-09-03", 79.99, "Amazon", cat="Other Shopping")      # cap 100 -> ok
    tx(c, "2026-09-03", 45, "Shell", cat="Other Transport")         # no cap
    for m, v in (("2026-08", 30), ("2026-07", 60), ("2026-06", 90), ("2026-05", 999)):
        tx(c, f"{m}-10", v, "CVS", cat="Other Health")
    cap(c, "Other Health", 100)
    cap(c, "Eating Out", 100)
    cap(c, "Other Shopping", 100)

    cats = {x["category"]: x for x in insights.category_spend(c, "2026-09", TODAY)}

    assert (cats["Other Health"]["status"], cats["Other Health"]["pct"]) == ("over", 100.0)
    assert (cats["Eating Out"]["status"], cats["Eating Out"]["pct"]) == ("warn", 80.0)
    assert cats["Other Shopping"]["status"] == "ok"
    trans = cats["Other Transport"]
    assert (trans["status"], trans["pct"], trans["cap"]) == ("nocap", None, None)
    health = cats["Other Health"]
    assert health["last_month"] == 30.0 and health["avg3"] == 60.0   # May is outside the 3 months
    assert cats["Other Health"]["count"] == 1
    assert "Income" not in cats and "Transfers" not in cats
    assert list(cats)[0] == "Other Health"                          # sorted by spend


@pytest.mark.parametrize("spend,cap_,status", [(0, 100, "ok"), (79.99, 100, "ok"), (80, 100, "warn"),
                                               (99.99, 100, "warn"), (100, 100, "over"), (180, 225, "warn"),
                                               (0, 0, "ok"), (1, 0, "over"), (5, None, "nocap")])
def test_cap_status(spend, cap_, status):
    assert insights.cap_status(spend, cap_) == status


def test_budgets_left_to_spend_and_allowance(c):
    tx(c, "2026-09-03", 120, "CVS", cat="Other Health")        # cap 100: 20 over, which counts against what's left
    tx(c, "2026-09-03", 50, "Chipotle", cat="Eating Out")  # cap 250: 200 left
    tx(c, "2026-09-03", 10, "Shell", cat="Other Transport")    # no cap: ignored
    cap(c, "Other Health", 100)
    cap(c, "Eating Out", 250)

    b = insights.budgets(c, "2026-09", TODAY)
    assert b["count"] == 2 and [x["category"] for x in b["categories"]] == ["Other Health", "Eating Out"]
    assert b["left"] == 180.0 and b["days_left"] == 5 and b["per_day"] == 36.0    # (350 - 170) / 5
    assert (b["total_cap"], b["total_spend"], b["over"], b["warn"]) == (350.0, 170.0, 1, 0)
    assert (b["under"], b["over_amount"]) == (200.0, 20.0)

    last_day = insights.budgets(c, "2026-09", date(2026, 9, 30))
    assert last_day["days_left"] == 0 and last_day["per_day"] == 180.0      # all of it is for today
    past = insights.budgets(c, "2026-08", TODAY)
    assert past["per_day"] is None and past["left"] == 350.0


# The owner's real September (TASK-11 c/d, measured 2026-09-26): 7 caps, $1,940 budgeted, $1,649.33 spent in them.
SEPT_CAPS = {  # category: (cap, spent)
    "Other Transport": (800, 161.35), "Groceries": (300, 293.78), "Entertainment": (150, 12.79), "Travel": (100, 52.99),
    "Other Shopping": (200, 688.15), "Eating Out": (150, 197.21), "Other Health": (240, 243.06)}
SEPT_26 = date(2026, 9, 26)


def _real_september(c):
    for category, (value, spent) in SEPT_CAPS.items():
        tx(c, "2026-09-05", spent, f"{category} shop", cat=category)
        cap(c, category, value)


def test_budgets_left_counts_overspending_against_it(c):
    """(c) Left to spend is the net, budgeted - spent: the $538.42 over in Other Shopping, Eating Out and Other Health
    counts against it (it used to count 0, so the tile said $829.09 left while the ring said 85% used)."""
    _real_september(c)
    b = insights.budgets(c, "2026-09", SEPT_26)
    assert (b["count"], b["total_cap"], b["total_spend"]) == (7, 1940.0, 1649.33)
    assert b["left"] == round(b["total_cap"] - b["total_spend"], 2) == 290.67
    assert (b["under"], b["under_count"], b["over_amount"], b["over"]) == (829.09, 4, 538.42, 3)
    assert b["days_left"] == 4 and b["per_day"] == 72.67                  # about $73 a day, not $207
    lefts = {x["category"]: x["left"] for x in b["categories"]}
    assert lefts["Other Shopping"] == -488.15 and lefts["Other Transport"] == 638.65  # per category: cap - spend


def test_budgets_left_goes_negative_with_no_allowance(c):
    tx(c, "2026-09-03", 160, "CVS", cat="Other Health")
    cap(c, "Other Health", 100)
    b = insights.budgets(c, "2026-09", TODAY)
    assert b["left"] == -60.0 and b["per_day"] == 0.0 and b["over"] == 1 and b["over_amount"] == 60.0


def test_budgets_count_bills_still_due_in_capped_categories(c):
    """(d) GEICO ($165.03, expected Sep 26) and Zenith ($465.10, Sep 29) are recurring Other Transport bills not paid
    yet: only $8.52 of Other Transport is free, and the month is $339.46 over once they clear."""
    _real_september(c)
    _monthly(c, "GEICO", 165.03, ["2026-06-26", "2026-07-26", "2026-08-26"], "Other Transport")
    _monthly(c, "Zenith Financial Services", 465.10, ["2026-06-29", "2026-07-29", "2026-08-29"],
             "Other Transport")           # filed in Other Transport (from v16 the car-payment code is Car Payment)
    b = insights.budgets(c, "2026-09", SEPT_26)
    assert b["total_due"] == 630.13
    assert b["left"] == round(b["total_cap"] - b["total_spend"] - b["total_due"], 2) == -339.46
    assert b["per_day"] == 0.0
    assert [x["merchant"] for x in b["bills_due"]] == ["GEICO", "Zenith Financial Services"]
    t = next(x for x in b["categories"] if x["category"] == "Other Transport")
    assert (t["spend"], t["due"], t["left"]) == (161.35, 630.13, 8.52)
    assert t["status"] == "warn"                                           # 791.48 of 800: from spent + due
    assert (b["under"], b["over_amount"], b["over"]) == (198.96, 538.42, 3)
    # the same numbers everywhere a category's status shows: the category list and the cap alerts
    cats = {x["category"]: x for x in insights.category_spend(c, "2026-09", SEPT_26)}
    assert (cats["Other Transport"]["due"], cats["Other Transport"]["status"]) == (630.13, "warn")
    alert = next(a for a in insights.alerts(c, "2026-09", SEPT_26) if a.get("category") == "Other Transport")
    assert alert["level"] == "warn" and alert["due"] == 630.13
    assert alert["message"] == ("Other Transport is at 99% of its cap once bills clear: $161.35 spent + $630.13 still "
                                "due of $800")
    # a past month has no bills still due
    assert insights.budgets(c, "2026-08", SEPT_26)["total_due"] == 0.0


def _rent(c, *days):
    """$2,000 of rent under a $2,100 cap, so $100 is free from the day the month's rent is known."""
    cap(c, "Rent & Utilities", 2100)
    _monthly(c, "Rent Co", 2000, days, "Rent & Utilities")


@pytest.mark.parametrize("day,per_day", [(1, 3.33), (2, 3.45), (6, 4.0), (22, 11.11), (31, 100.0)])
def test_a_late_bill_stays_due_until_the_end_of_its_month(c, day, per_day):
    """Rent expected on Saturday, Aug 1 and not charged: 0, 1, 5, 21 and 30 days late, the same $100 is left."""
    _rent(c, "2026-05-01", "2026-06-01", "2026-07-01")
    today = date(2026, 8, day)
    assert _rec(c, today)["Rent Co"]["next_expected"] == "2026-08-01"
    b = insights.budgets(c, "2026-08", today)
    assert (b["total_spend"], b["total_due"], b["left"], b["per_day"]) == (0.0, 2000.0, 100.0, per_day)
    assert [x["merchant"] for x in b["bills_due"]] == ["Rent Co"]          # once
    [r] = b["categories"]
    assert (r["due"], r["left"], r["status"]) == (2000.0, 100.0, "warn")   # 2,000 of 2,100 is 95%
    [alert] = [a for a in insights.alerts(c, "2026-08", today) if a["kind"] == "cap"]
    assert (alert["level"], alert["due"]) == ("warn", 2000.0)
    p = insights.pace_projection(c, "2026-08", today)
    assert (p["mtd"], p["bills_due_total"], p["projection"]) == (0.0, 2000.0, 2000.0)
    assert insights.category_pace(c, "2026-08", today)["Rent & Utilities"] == 2000.0


def test_a_late_bill_is_never_counted_twice(c):
    """The bank posts the Aug 1 rent on Monday, Aug 3: due the day before, spent from then on, $100 left throughout."""
    _rent(c, "2026-05-01", "2026-06-01", "2026-07-01")
    seen = []
    for day in (1, 2, 3, 31):
        if day == 3:
            tx(c, "2026-08-03", 2000, "Rent Co", cat="Rent & Utilities")
        today = date(2026, 8, day)
        b, p = insights.budgets(c, "2026-08", today), insights.pace_projection(c, "2026-08", today)
        seen.append((b["total_spend"], b["total_due"], b["left"], p["projection"]))
    assert seen == [(0.0, 2000.0, 100.0, 2000.0), (0.0, 2000.0, 100.0, 2000.0),
                    (2000.0, 0.0, 100.0, 2000.0), (2000.0, 0.0, 100.0, 2000.0)]


def test_a_paid_bill_expected_again_in_the_same_month_is_not_due(c):
    """Charged every 30 days, the last time on Aug 1: the next one is Aug 31, but August's is paid."""
    _rent(c, "2026-06-02", "2026-07-02", "2026-08-01")
    for day in (2, 31):
        today = date(2026, 8, day)
        r = _rec(c, today)["Rent Co"]
        assert (r["next_expected"], r["paid_this_month"]) == ("2026-08-31", True)
        b = insights.budgets(c, "2026-08", today)
        assert (b["total_spend"], b["total_due"], b["left"]) == (2000.0, 0.0, 100.0)


@pytest.mark.parametrize("days,expected", [
    (("2026-05-01", "2026-06-01", "2026-07-01"), "2026-08-01"),   # the first day of its month
    (("2026-05-10", "2026-06-10", "2026-07-10"), "2026-08-10"),
    (("2026-05-31", "2026-06-30", "2026-07-31"), "2026-08-31")])  # the last
def test_a_late_bill_drops_out_on_the_1st_of_the_next_month(c, days, expected):
    _rent(c, *days)
    aug, sep = date(2026, 8, 31), date(2026, 9, 1)
    b = insights.budgets(c, "2026-08", aug)
    assert (b["total_due"], b["left"]) == (2000.0, 100.0)
    r = _rec(c, sep)["Rent Co"]                                   # still listed and unpaid, but not September's bill
    assert (r["next_expected"], r["paid_this_month"]) == (expected, False)
    b = insights.budgets(c, "2026-09", sep)
    assert (b["total_due"], b["left"], b["bills_due"]) == (0.0, 2100.0, [])
    assert insights.pace_projection(c, "2026-09", sep)["projection"] == 0.0


@pytest.mark.parametrize("usual,cat,cap_amount,charged,left", [
    (100, "Rent & Utilities", 200, 155, 45),          # a summer electricity bill, on its usual day or later
    (2000, "Rent & Utilities", 3000, 2700, 300)])
@pytest.mark.parametrize("day", [8, 10, 11, 19, 20, 31])   # Aug 20 is past the 40 days that make it late
def test_a_bill_charged_at_another_amount_is_not_still_due(c, usual, cat, cap_amount, charged, left, day):
    cap(c, cat, cap_amount)
    _monthly(c, "City Power", usual, ("2026-05-10", "2026-06-10", "2026-07-10"), cat)
    tx(c, f"2026-08-{day:02d}", charged, "City Power", cat=cat)
    for today in (date(2026, 8, max(day, 11)), date(2026, 8, 31)):
        r = _rec(c, today)["City Power"]              # the detector still goes by the usual amount
        assert (r["next_expected"], r["paid_this_month"], r["last_amount"]) == ("2026-08-10", False, usual)
        assert r["settled_on"] == f"2026-08-{day:02d}"
        b, p = insights.budgets(c, "2026-08", today), insights.pace_projection(c, "2026-08", today)
        assert (b["total_spend"], b["total_due"], b["left"], p["projection"]) == (charged, 0.0, left, charged)


@pytest.mark.parametrize("extra", ["2026-07-24", "2026-08-03", "2026-08-25"])
def test_an_extra_charge_off_the_cycle_does_not_settle_the_bill(c, extra):
    """$20, 14, 24 and 46 days after the last $100 bill."""
    cap(c, "Rent & Utilities", 200)
    _monthly(c, "City Power", 100, ("2026-05-10", "2026-06-10", "2026-07-10"), "Rent & Utilities")
    tx(c, extra, 20, "City Power", cat="Rent & Utilities")
    today = date(2026, 8, 26)
    assert _rec(c, today)["City Power"]["settled_on"] is None
    b = insights.budgets(c, "2026-08", today)
    spent = 20.0 if extra.startswith("2026-08") else 0.0
    assert (b["total_spend"], b["total_due"], b["left"]) == (spent, 100.0, 100.0 - spent)


def _labelled_rent(c, *more):
    cap(c, "Rent & Utilities", 2100)
    names = ("VALLEY PROPERTY MGMT RENT JUN 0601", "VALLEY PROPERTY MGMT RENT JUL 0701 REF 88A21")
    for day, amount, name in (("2026-05-01", 2000, "VALLEY PROPERTY MGMT RENT MAY 0501"), ("2026-06-01", 2000, names[0]),
                              ("2026-07-01", 2000, names[1]), *more):
        tx(c, day, amount, "Valley Property", name=name, cat="Rent & Utilities")


@pytest.mark.parametrize("amount,name", [
    (150, "VALLEY PROPERTY MGMT PARKING"),        # another word
    (1200, "VALLEY PROPERTY MGMT STORAGE FEE"),   # the same, at more than half the rent
    (150, "VALLEY PROPERTY MGMT RENT AUG 0803"),  # the rent's words, but far too little
    (999.99, "VALLEY PROPERTY MGMT RENT")])
@pytest.mark.parametrize("day", [1, 3, 20])
def test_a_separate_charge_from_the_same_merchant_leaves_the_bill_due(c, amount, name, day):
    """Parking from the landlord while the Aug 1 rent is unpaid: the $2,000 stays due until the rent itself posts."""
    _labelled_rent(c, (f"2026-08-{day:02d}", amount, name))
    today = date(2026, 8, 25)
    assert _rec(c, today)["Valley Property"]["settled_on"] is None
    b, p = insights.budgets(c, "2026-08", today), insights.pace_projection(c, "2026-08", today)
    assert (b["total_spend"], b["total_due"], p["projection"]) == (amount, 2000.0, amount + 2000)
    tx(c, "2026-08-25", 2000, "Valley Property", name="VALLEY PROPERTY MGMT RENT AUG 0825", cat="Rent & Utilities")
    b, p = insights.budgets(c, "2026-08", today), insights.pace_projection(c, "2026-08", today)
    assert (b["total_spend"], b["total_due"], p["projection"]) == (amount + 2000, 0.0, amount + 2000)


@pytest.mark.parametrize("amount", [1000, 2700])
@pytest.mark.parametrize("day", [1, 3, 20, 31])
def test_the_rent_at_another_amount_is_known_by_its_description(c, amount, day):
    """From half the usual amount, with another month, date and reference; the parking next to it is just spent."""
    _labelled_rent(c, ("2026-08-01", 150, "VALLEY PROPERTY MGMT PARKING"),
                   (f"2026-08-{day:02d}", amount, "VALLEY PROPERTY MGMT RENT AUG 08 REF 4C107"))
    today = date(2026, 8, 31)
    assert _rec(c, today)["Valley Property"]["settled_on"] == f"2026-08-{day:02d}"
    b = insights.budgets(c, "2026-08", today)
    assert (b["total_spend"], b["total_due"]) == (amount + 150, 0.0)


def test_parking_charged_with_the_rent_before_does_not_make_it_the_rent(c):
    """Parking on the day of the July rent, too: its words are still not the rent's."""
    _labelled_rent(c, ("2026-07-01", 150, "VALLEY PROPERTY MGMT PARKING"), ("2026-08-03", 1200, "VALLEY PROPERTY MGMT PARKING"))
    assert _rec(c, date(2026, 8, 4))["Valley Property"]["settled_on"] is None


@pytest.mark.parametrize("day,settled", [("2026-07-24", None), ("2026-08-03", None), ("2026-08-04", "2026-08-04")])
def test_a_charge_sooner_than_the_shortest_month_is_not_the_bill(c, day, settled):
    """$60 that looks like the $100 bill, 14, 24 and 25 days after the last one."""
    _monthly(c, "City Power", 100, ("2026-05-10", "2026-06-10", "2026-07-10"), "Rent & Utilities")
    tx(c, day, 60, "City Power", cat="Rent & Utilities")
    assert _rec(c, date(2026, 8, 12))["City Power"]["settled_on"] == settled


def _described(c, names, amount, *more, cat="Rent & Utilities"):
    """The same bill on May, June and July 10, one description each, and what came after it."""
    for day, name in zip(("2026-05-10", "2026-06-10", "2026-07-10"), names):
        tx(c, day, amount, "City Power", name=name, cat=cat)
    for day, paid, name, category in more:
        tx(c, day, paid, "City Power", name=name, cat=category)
    return _rec(c, date(2026, 8, 25))["City Power"]["settled_on"]


@pytest.mark.parametrize("name", [
    "CITY POWER REF ZPX1849",                # another reference: letters and digits
    "CITY POWER ACH WEB PMT CONF 7QK22",     # paid another way
    "CITY POWER AUG AUTOPAY PPD", "CITY POWER DIRECT DEBIT", "CITY POWER AUTOMATIC PAYMENT", "CITY POWER ONLINE BILL PAY",
    "CITY POWER"])
def test_a_reference_or_another_way_to_pay_is_not_another_charge(c, name):
    names = ("CITY POWER AUTOPAY REF KLM2201", "CITY POWER AUTOPAY REF BRT0417", "CITY POWER AUTOPAY REF WQS7730")
    cap(c, "Rent & Utilities", 200)
    assert _described(c, names, 100, ("2026-08-10", 155, name, "Rent & Utilities")) == "2026-08-10"
    b, p = (f(c, "2026-08", date(2026, 8, 25)) for f in (insights.budgets, insights.pace_projection))
    assert (b["total_due"], b["left"], p["projection"]) == (0.0, 45.0, 155.0)


@pytest.mark.parametrize("name,settled", [
    ("RENT AND PARKING AUG", "2026-08-10"),
    ("PARKING", None), ("RENT", None), ("CITY POWER", None),   # part of what the bill always says
    ("RENT AND PARKING STORAGE", None)])
def test_part_of_the_description_is_not_the_bill(c, name, settled):
    names = ("RENT AND PARKING MAY", "RENT AND PARKING JUN", "RENT AND PARKING JUL")
    assert _described(c, names, 2000, ("2026-08-10", 1200, name, "Rent & Utilities")) == settled


def test_a_word_only_some_of_its_charges_had_may_come_or_go(c):
    names = ("RENT UNIT", "RENT", "RENT TOWER")
    assert _described(c, names, 2000, ("2026-08-10", 1200, "RENT TOWER", "Rent & Utilities")) == "2026-08-10"


@pytest.mark.parametrize("amount,settled", [(1200, None), (1600, None), (2700, "2026-08-03")])
def test_a_bill_that_names_only_the_merchant_has_to_be_the_whole_amount(c, amount, settled):
    _labelled_rent(c, ("2026-08-03", amount, "VALLEY PROPERTY MGMT"))
    assert _rec(c, date(2026, 8, 4))["Valley Property"]["settled_on"] == settled


@pytest.mark.parametrize("name,amount,due", [
    ("VALLEY PROPERTY", 2700, 0.0), (" Valley Property ", 2700, 0.0),
    ("VALLEY PROPERTY", 1200, 2000.0),            # less than the usual amount
    ("VALLEY PROPERTY PARKING", 2700, 2000.0)])   # another name, so not this merchant's
def test_a_payment_the_bank_sent_without_its_merchant(c, name, amount, due):
    cap(c, "Rent & Utilities", 3500)
    for month in "567":
        tx(c, f"2026-0{month}-10", 2000, "Valley Property", name="VALLEY PROPERTY RENT", cat="Rent & Utilities")
    tx(c, "2026-08-12", amount, None, name=name, cat="Rent & Utilities")
    b, p = (f(c, "2026-08", date(2026, 8, 31)) for f in (insights.budgets, insights.pace_projection))
    assert (b["total_due"], b["left"], p["projection"]) == (due, 3500.0 - amount - due, amount + due)


def _paid_without_merchant(c, merchant, described, usual, paid, name, *, cap_amount=3500, category="Rent & Utilities"):
    """Three charges on the 10th, then one on Aug 12 without a merchant. (still due, left, on pace) on Aug 31."""
    cap(c, "Rent & Utilities", cap_amount)
    for month in "567":
        tx(c, f"2026-0{month}-10", usual, merchant, name=described, cat="Rent & Utilities")
    tx(c, "2026-08-12", paid, None, name=name, cat=category)
    b, p = (f(c, "2026-08", date(2026, 8, 31)) for f in (insights.budgets, insights.pace_projection))
    return b["total_due"], b["left"], p["projection"]


@pytest.mark.parametrize("merchant,described,usual,paid,name", [
    ("Valley Property", "VALLEY PROPERTY RENT", 2000, 2450, "VALLEY PROPERTY RENT"),
    ("Valley Property", "VALLEY PROPERTY RENT", 2000, 2700, " Valley Property Rent "),
    ("Valley Property", "VALLEY PROPERTY RENT", 2000, 1200, "VALLEY PROPERTY RENT"),  # the description says what it is for
    ("Southern California Edison", "SCE ELECTRIC BILL", 100, 160, "SCE ELECTRIC BILL")])  # no word of the merchant's name
def test_the_usual_description_without_a_merchant_is_the_bill(c, merchant, described, usual, paid, name):
    assert _paid_without_merchant(c, merchant, described, usual, paid, name) == (0.0, 3500.0 - paid, float(paid))


@pytest.mark.parametrize("described,name", [
    ("VALLEY PROPERTY RENT", "VALLEY PROPERTY PARKING"),  # a description the bill never had
    ("VALLEY PROPERTY RENT", "VALLEY PROPERTY RENT 2"),
    ("ACH DEBIT PAYMENT", "ACH DEBIT PAYMENT")])          # one that says nothing
def test_another_description_without_a_merchant_leaves_the_bill_due(c, described, name):
    assert _paid_without_merchant(c, "Valley Property", described, 2000, 2450, name) == (2000.0, -950.0, 4450.0)


def test_a_separate_charge_the_merchant_had_before_leaves_the_bill_due_without_a_merchant_too(c):
    tx(c, "2026-06-20", 150, "Valley Property", name="VALLEY PROPERTY PARKING", cat="Rent & Utilities")
    due, _, _ = _paid_without_merchant(c, "Valley Property", "VALLEY PROPERTY RENT", 2000, 2450, "VALLEY PROPERTY PARKING")
    assert due == 2000.0


def test_a_description_two_merchants_had_settles_neither(c):
    tx(c, "2026-06-02", 40, "Hill Homes", name="MONTHLY RENT PORTAL", cat="Other Shopping")
    assert _paid_without_merchant(c, "Valley Property", "MONTHLY RENT PORTAL", 2000, 2450, "MONTHLY RENT PORTAL")[0] == 2000.0


def test_a_payment_without_a_merchant_changes_nothing_but_the_day_it_was_paid(c):
    _paid_without_merchant(c, "Valley Property", "VALLEY PROPERTY RENT", 2000, 2450, "VALLEY PROPERTY RENT")
    (bill,) = insights.recurring(c, today=date(2026, 8, 31))["items"]
    assert (bill["settled_on"], bill["last_date"], bill["amount"], bill["charges"], bill["next_expected"]) == (
        "2026-08-12", "2026-07-10", 2000.0, 3, "2026-08-10")


@pytest.mark.parametrize("own,settled", [(False, "2026-08-12"), (True, None)])
def test_a_tracked_bill_and_a_payment_without_a_merchant(c, own, settled):
    """A payment that is tracked as a bill of its own isn't another bill's."""
    _paid_without_merchant(c, "Valley Property", "VALLEY PROPERTY RENT", 2000, 2450, "VALLEY PROPERTY RENT")
    mark = {"cadence": "monthly", "variable": 0, "usual_low": None, "usual_high": None, "stopped_at": None}
    tracked = [{**mark, "merchant_key": "valley property", "merchant": "Valley Property", "anchor_date": "2026-05-10",
                "anchor_amount": 2000.0, "anchor_transaction_id": "none"}]
    if own:
        tracked.append({**mark, "merchant_key": "valley property rent", "merchant": "Rent", "anchor_date": "2026-08-12",
                        "anchor_amount": 2450.0, "anchor_transaction_id": "none"})
    items = insights.recurring(c, today=date(2026, 8, 31), tracked=tracked)["items"]
    assert {i["key"]: i["settled_on"] for i in items}["valley property"] == settled


@pytest.mark.parametrize("described", ["ONLINE PAYMENT BILLMATRIX", "RIVER GATE HOUSING"])
def test_another_bill_with_the_same_description_does_not_settle_this_one(c, described):
    """$1,250 comes every month without a merchant. The $2,000 stays due: $625 over a $2,625 cap."""
    for month in "567":
        tx(c, f"2026-0{month}-10", 1250, None, name=described, cat="Rent & Utilities")
    assert _paid_without_merchant(c, "Valley Property", described, 2000, 1250, described, cap_amount=2625) == (
        2000.0, -625.0, 3250.0)


@pytest.mark.parametrize("days,amount", [
    (["2026-07-12"], 1250),                  # not a bill yet, but July's rent was paid as well
    (["2026-08-19", "2026-08-26"], 1250),    # a weekly bill that began after the last rent
    (["2026-08-26"], 1900)])                 # one that comes every two weeks, at an amount like the rent
def test_a_description_that_is_something_else_does_not_settle_the_bill(c, days, amount):
    for day in days:
        tx(c, day, amount, None, name="RIVER GATE HOUSING", cat="Rent & Utilities")
    assert _paid_without_merchant(c, "Valley Property", "RIVER GATE HOUSING", 2000, 1250, "RIVER GATE HOUSING")[0] == 2000.0


@pytest.mark.parametrize("months", ["03", "04", "05", "06", "07", "05 06", "04 06"])
def test_an_earlier_payment_of_the_bill_without_a_merchant_is_not_something_else(c, months):
    """Rent since March; in these months it also came without the merchant. May or June and August alone look like a bill
    every 2 or 3 months."""
    for month in "34":
        tx(c, f"2026-0{month}-10", 2000, "Valley Property", name="VALLEY PROPERTY RENT", cat="Rent & Utilities")
    _paid_without_merchant(c, "Valley Property", "VALLEY PROPERTY RENT", 2000, 2450, "VALLEY PROPERTY RENT")
    for month in months.split():
        c.execute("UPDATE transactions SET merchant_name = NULL WHERE date = ?", (f"2026-{month}-10",))
    b = insights.budgets(c, "2026-08", date(2026, 8, 31))
    assert (b["total_due"], b["left"]) == (0.0, 1050.0)


@pytest.mark.parametrize("amount", [1250, 1800])  # an odd amount for the quarterly bill, and one like it
def test_a_monthly_bill_does_not_settle_a_quarterly_one_with_the_same_description(c, amount):
    """It began in June, so it never came in a month when the quarterly bill was charged."""
    for day in ("2025-11-10", "2026-02-10", "2026-05-10"):
        tx(c, day, 2000, "Valley Property", name="RIVER GATE HOUSING", cat="Rent & Utilities")
    for day in ("2026-06-12", "2026-07-12", "2026-08-12"):
        tx(c, day, amount, None, name="RIVER GATE HOUSING", cat="Rent & Utilities")
    items = {i["key"]: i for i in insights.recurring(c, today=date(2026, 8, 31))["items"]}
    assert (items["valley property"]["cadence"], items["valley property"]["settled_on"]) == ("quarterly", None)


@pytest.mark.parametrize("day,amount", [
    ("2026-08-20", 75), ("2026-08-20", 3), ("2026-06-20", 75), ("2026-07-10", 75), ("2026-08-20", 999)])
@pytest.mark.parametrize("track", [False, True])
def test_a_small_fee_with_the_same_description_leaves_the_bill_paid(c, day, amount, track):
    tx(c, day, amount, None, name="RIVER GATE HOUSING", cat="Rent & Utilities")
    _paid_without_merchant(c, "Valley Property", "RIVER GATE HOUSING", 2000, 2450, "RIVER GATE HOUSING")
    tracked = [_tracked("monthly")] if track else []
    (bill,) = insights.recurring(c, today=date(2026, 8, 31), tracked=tracked)["items"]
    assert (bill["settled_on"], bill["amount"]) == ("2026-08-12", 2000.0)
    b = insights.budgets(c, "2026-08", date(2026, 8, 31))
    assert (b["total_due"], b["left"]) == (0.0, 1050.0 - (amount if day[5:7] == "08" else 0))


@pytest.mark.parametrize("track", [False, True])
@pytest.mark.parametrize("paid", [2000, 2450])
def test_a_regular_small_fee_with_the_same_description_leaves_the_bill_paid(c, paid, track):
    """The bank takes $3 with each payment, on the day of August's too."""
    for month in "678":
        tx(c, f"2026-0{month}-12", 3, None, name="RIVER GATE HOUSING", cat="Rent & Utilities")
    _paid_without_merchant(c, "Valley Property", "RIVER GATE HOUSING", 2000, paid, "RIVER GATE HOUSING")
    tracked = [_tracked("monthly")] if track else []
    assert _settled(c, date(2026, 8, 31), tracked) == "2026-08-12"
    b = insights.budgets(c, "2026-08", date(2026, 8, 31))
    assert (b["total_due"], b["left"]) == (0.0, 3500.0 - paid - 3)


@pytest.mark.parametrize("track", [False, True])
@pytest.mark.parametrize("extra", [("2026-08-12", 500), ("2026-08-14", 390), ("2026-08-14", 500)])
def test_a_regular_extra_that_came_too_leaves_the_rent_paid(c, extra, track):
    """The rent and $420 beside it, with one description. August's extra is a little more or less."""
    for month in "67":
        tx(c, f"2026-0{month}-12", 420, None, name="RIVER GATE HOUSING", cat="Rent & Utilities")
    tx(c, extra[0], extra[1], None, name="RIVER GATE HOUSING", cat="Rent & Utilities")
    _paid_without_merchant(c, "Valley Property", "RIVER GATE HOUSING", 2000, 2000, "RIVER GATE HOUSING")
    assert _settled(c, date(2026, 8, 31), [_tracked("monthly")] if track else []) == "2026-08-12"
    b = insights.budgets(c, "2026-08", date(2026, 8, 31))
    assert (b["total_due"], b["left"]) == (0.0, 1500.0 - extra[1])


@pytest.mark.parametrize("paid,other", [
    (2450, 1000),    # half of the $2,000 rent, though less than half of what came
    (1200, 700)])    # more than half of what came, though less than half of the rent
def test_a_charge_that_could_be_the_bill_is_not_a_small_fee(c, paid, other):
    tx(c, "2026-08-20", other, None, name="RIVER GATE HOUSING", cat="Rent & Utilities")
    due, _, _ = _paid_without_merchant(c, "Valley Property", "RIVER GATE HOUSING", 2000, paid, "RIVER GATE HOUSING")
    assert due == 2000.0


@pytest.mark.parametrize("day", ["2026-06-20", "2026-08-20"])
def test_the_merchants_own_small_charge_leaves_the_bill_paid(c, day):
    """June's rent came without the merchant, and a $100 parking charge with it."""
    tx(c, day, 100, "Valley Property", name="VALLEY PROPERTY PARKING", cat="Rent & Utilities")
    for month in "34":
        tx(c, f"2026-0{month}-10", 2000, "Valley Property", name="VALLEY PROPERTY RENT", cat="Rent & Utilities")
    _paid_without_merchant(c, "Valley Property", "VALLEY PROPERTY RENT", 2000, 2450, "VALLEY PROPERTY RENT")
    c.execute("UPDATE transactions SET merchant_name = NULL WHERE date = '2026-06-10'")
    assert insights.budgets(c, "2026-08", date(2026, 8, 31))["total_due"] == 0.0


@pytest.mark.parametrize("older", ["2025-02-10", "2025-10-10", "2026-01-10"])
def test_a_payment_from_before_the_cadences_window_says_nothing(c, older):
    """A monthly bill is found in its last 7 months: from Jan 31 on."""
    tx(c, older, 2000, None, name="RIVER GATE HOUSING", cat="Rent & Utilities")
    due = _paid_without_merchant(c, "Valley Property", "RIVER GATE HOUSING", 2000, 2450, "RIVER GATE HOUSING")[0]
    assert due == 0.0


def _rent_and_another(c, rent, rent_days, others, paid):
    """Valley Property's rent, and `others` and `paid` that came with its description and no merchant."""
    for day in rent_days:
        tx(c, day, rent, "Valley Property", name="RIVER GATE HOUSING", cat="Rent & Utilities")
    for day, amount in (*others, paid):
        tx(c, day, amount, None, name="RIVER GATE HOUSING", cat="Rent & Utilities")


def _settled(c, today, tracked=()):
    items = insights.recurring(c, today=today, tracked=list(tracked))["items"]
    return {i["key"]: i["settled_on"] for i in items}["valley property"]


RENT_DAYS = [f"2025-{m:02}-10" for m in range(8, 13)] + [f"2026-{m:02}-10" for m in range(1, 8)]


@pytest.mark.parametrize("track", [False, True])
@pytest.mark.parametrize("rent_days,year_ago,paid,settled", [
    (RENT_DAYS, ("2025-08-08", 1800), 1800, None),                 # both came last August
    (RENT_DAYS, ("2025-08-08", 1650), 1800, None),
    (RENT_DAYS[2:], ("2025-08-08", 1800), 1800, None),             # the rent started later, and 1,800 is not the rent
    (RENT_DAYS, ("2025-10-24", 1800), 1800, "2026-08-08"),         # no year between them
    (RENT_DAYS[1:], ("2025-08-08", 2000), 1800, "2026-08-08"),     # last August's rent, without its merchant
    (RENT_DAYS[1:], ("2025-08-08", 2000), 2000, "2026-08-08")])    # both Augusts' rent, without their merchant
def test_a_yearly_bill_with_the_same_description_does_not_settle_the_rent(c, rent_days, year_ago, paid, settled, track):
    _rent_and_another(c, 2000, rent_days, [year_ago], ("2026-08-08", paid))
    assert _settled(c, date(2026, 8, 12), [_tracked("monthly")] if track else []) == settled


@pytest.mark.parametrize("track", [False, True])
@pytest.mark.parametrize("others,settled", [
    ([(f"2026-0{m}-07", 90) for m in range(1, 8)], None),                            # its $225 peak in August
    ([("2026-06-07", 90), ("2026-07-07", 90)], None),
    ([("2026-06-07", 90), ("2026-06-19", 3), ("2026-07-07", 90)], None),             # and a fee between them
    ([("2026-06-07", 90), ("2026-07-07", 90), ("2026-08-19", 3)], None),             # and a fee in August
    ([("2026-06-07", 90), ("2026-07-07", 90), ("2026-08-08", 3)], None),             # and a fee on the day it's paid
    ([(f"2026-0{m}-07", 30) for m in range(4, 8)], None),                            # its peak is 7.5 times as much
    ([(f"2026-0{m}-07", 30) for m in range(4, 8)] + [("2026-08-19", 100)], None),    # and something else in August
    ([("2026-06-07", 3), ("2026-07-07", 3)], "2026-08-08"),                          # fees alone
    ([("2026-08-08", 150)], "2026-08-08"),                                           # something else on the day it's paid
    ([("2026-06-07", 90), ("2026-07-07", 90), ("2026-08-08", 90)], "2026-08-08"),    # August's $90 came the same day
    ([(f"2026-0{m}-07", 90) for m in range(1, 9)], "2026-08-08"),                    # August's $90 came as well
    ([("2026-07-07", 90)], "2026-08-08"),                                            # one fee
    ([("2026-06-24", 90), ("2026-07-08", 90)], "2026-08-08"),                        # two weeks, then a month
    ([("2026-05-28", 90), ("2026-07-07", 90)], "2026-08-08")])                       # two at odd times
def test_a_seasonal_bill_with_the_same_description_does_not_settle_the_rent(c, others, settled, track):
    _rent_and_another(c, 450, RENT_DAYS, others, ("2026-08-08", 225))
    assert _settled(c, date(2026, 8, 12), [_tracked("monthly")] if track else []) == settled


def test_a_payment_in_the_rents_gap_at_an_odd_amount_does_not_settle_it(c):
    _rent_and_another(c, 2000, [d for d in RENT_DAYS if d != "2026-03-10"], [("2026-03-10", 1300)], ("2026-08-08", 1300))
    assert _settled(c, date(2026, 8, 12)) is None


@pytest.mark.parametrize("track", [False, True])
def test_the_first_two_payments_of_a_monthly_bill_do_not_settle_a_quarterly_one(c, track):
    quarterly = [f"{y}-{m}-10" for y in (2024, 2025) for m in ("03", "06", "09", "12")] + ["2026-03-10", "2026-06-10"]
    _rent_and_another(c, 450, quarterly, [("2026-09-12", 300)], ("2026-10-12", 300))
    assert _settled(c, date(2026, 10, 13), [_tracked("quarterly")] if track else []) is None


def test_monthly_payments_with_the_same_description_do_not_settle_a_new_weekly_bill(c):
    monthly = [(f"2026-0{m}-10", 100) for m in range(3, 7)]
    _rent_and_another(c, 100, ["2026-07-14", "2026-07-21", "2026-07-28"], monthly, ("2026-08-08", 155))
    assert _settled(c, date(2026, 8, 9)) is None


@pytest.mark.parametrize("track", [False, True])
@pytest.mark.parametrize("days,settled", [
    (["2026-07-12", "2026-08-12"], None),     # a new monthly bill, against two years of quarterly ones
    (["2026-08-12"], None),
    (["2026-07-12"], None),
    ([], "2026-09-12")])
def test_a_new_monthly_bill_does_not_settle_a_quarterly_one_with_a_long_history(c, days, settled, track):
    quarterly = [f"{y}-{m}-10" for y in (2024, 2025) for m in ("03", "06", "09", "12")] + ["2026-03-10", "2026-06-10"]
    _rent_and_another(c, 2000, quarterly, [(d, 1800) for d in days], ("2026-09-12", 1800))
    assert _settled(c, date(2026, 9, 14), [_tracked("quarterly")] if track else []) == settled


@pytest.mark.parametrize("track", [False, True])
def test_a_rent_paid_late_one_month_and_on_time_the_next_is_still_the_rent(c, track):
    _rent_and_another(c, 2000, RENT_DAYS[:-1], [("2026-07-25", 2000)], ("2026-08-05", 2450))
    assert _settled(c, date(2026, 8, 6), [_tracked("monthly")] if track else []) == "2026-07-25"


def _tracked(cadence):
    return {"merchant_key": "valley property", "merchant": "Valley Property", "cadence": cadence, "variable": 0,
            "usual_low": None, "usual_high": None, "stopped_at": None, "anchor_date": "2026-06-10",
            "anchor_amount": 2000.0, "anchor_transaction_id": "none"}


@pytest.mark.parametrize("days,settled", [
    (["2026-07-10"], "2026-08-12"),                  # July's rent also came without the merchant
    (["2026-07-10", "2026-07-24"], None),            # and so did something else
    (["2026-06-24", "2026-07-24"], None)])           # another monthly bill
def test_a_tracked_bill_is_measured_by_its_own_cadence(c, days, settled):
    """Tracked from its first charge, so its two charges alone are not yet a bill that is found by itself."""
    for day in ("2026-05-10", "2026-06-10"):
        tx(c, day, 2000, "Valley Property", name="RIVER GATE HOUSING", cat="Rent & Utilities")
    for day in days:
        tx(c, day, 2200, None, name="RIVER GATE HOUSING", cat="Rent & Utilities")
    tx(c, "2026-08-12", 2450, None, name="RIVER GATE HOUSING", cat="Rent & Utilities")
    items = insights.recurring(c, today=date(2026, 8, 31), tracked=[_tracked("monthly")])["items"]
    assert {i["key"]: i["settled_on"] for i in items}["valley property"] == settled


def test_two_charges_in_one_month_are_not_both_the_bill(c):
    for month in "23456":
        tx(c, f"2026-0{month}-10", 2000, "Valley Property", name="RIVER GATE HOUSING", cat="Rent & Utilities")
    for day, amount in (("2026-07-10", 1850), ("2026-07-24", 1850), ("2026-08-12", 2450)):
        tx(c, day, amount, None, name="RIVER GATE HOUSING", cat="Rent & Utilities")
    items = {i["key"]: i for i in insights.recurring(c, today=date(2026, 8, 5))["items"]}
    assert items["valley property"]["settled_on"] is None


def test_a_monthly_bill_does_not_settle_a_tracked_quarterly_one(c):
    for day in ("2025-12-10", "2026-03-10", "2026-06-10"):
        tx(c, day, 2000, "Valley Property", name="RIVER GATE HOUSING", cat="Rent & Utilities")
    for day in ("2026-07-12", "2026-08-12", "2026-09-12"):
        tx(c, day, 1800, None, name="RIVER GATE HOUSING", cat="Rent & Utilities")
    items = insights.recurring(c, today=date(2026, 9, 30), tracked=[_tracked("quarterly")])["items"]
    assert {i["key"]: i["settled_on"] for i in items}["valley property"] is None


@pytest.mark.parametrize("described", [
    "ACH WITHDRAWAL", "ONLINE PAYMENT BILLMATRIX", "PAYPAL 4471QX", "ACH WITHDRAWAL 88121", "ACH WITHDRAWAL AUTHORIZED",
    "PREAUTHORIZED DEBIT", "DEBIT CARD PURCHASE", "POS PURCHASE", "PAYPAL INST XFER", "CHECKCARD PURCHASE",
    "EXTERNAL TRANSFER", "ONLINE BANKING PAYMENT", "BILL PAY SERVICE", "INSTANT TRANSACTION", "WIRE TRANSFER SENT"])
def test_a_description_that_says_only_how_it_was_paid_is_nobodys(c, described):
    assert _paid_without_merchant(c, "Valley Property", described, 2000, 2450, described) == (2000.0, -950.0, 4450.0)


@pytest.mark.parametrize("described", [
    "ACH WITHDRAWAL AUTHORIZED RIVERSIDE", "PREAUTHORIZED DEBIT RENT", "DEBIT CARD PURCHASE RIVERSIDE",
    "PAYPAL INST XFER RIVERSIDE"])
def test_a_way_of_paying_and_what_it_was_for_is_the_bill(c, described):
    assert _paid_without_merchant(c, "Valley Property", described, 2000, 2450, described) == (0.0, 1050.0, 2450.0)


def test_a_bill_taken_off_the_list_does_not_settle_another(c):
    _paid_without_merchant(c, "Valley Property", "RIVER GATE HOUSING", 2000, 2450, "RIVER GATE HOUSING")
    off = {"merchant_key": "river gate housing", "merchant": "River Gate Housing", "cadence": "monthly", "variable": 0,
           "usual_low": None, "usual_high": None, "stopped_at": "2026-08-20", "anchor_date": "2026-08-12",
           "anchor_amount": 2450.0, "anchor_transaction_id": "none"}
    (bill,) = insights.recurring(c, today=date(2026, 8, 31), tracked=[off])["items"]
    assert (bill["key"], bill["settled_on"]) == ("valley property", None)


def test_a_renamed_bill_is_known_by_its_new_name_too(c):
    cap(c, "Rent & Utilities", 200)
    for day, merchant in (("2026-05-10", "Comcast"), ("2026-06-10", "Comcast"), ("2026-07-10", "Comcast Xfinity")):
        tx(c, day, 100, merchant, name=f"{merchant.upper()} CABLE", cat="Rent & Utilities")
    tx(c, "2026-08-12", 155, None, name="COMCAST XFINITY", cat="Rent & Utilities")
    b = insights.budgets(c, "2026-08", date(2026, 8, 31))
    assert (b["total_due"], b["left"]) == (0.0, 45.0)


@pytest.mark.parametrize("amount", [125, 260])
def test_a_purchase_is_not_the_service(c, amount):
    """In the same category, from the same merchant: the $200 bill stays due, below and above its amount."""
    cap(c, "Rent & Utilities", 300)
    more = ("2026-08-10", amount, "CITY POWER INTERNET PURCHASE", "Rent & Utilities")
    assert _described(c, ("CITY POWER INTERNET SERVICE",) * 3, 200, more) is None
    b, p = (f(c, "2026-08", date(2026, 8, 25)) for f in (insights.budgets, insights.pace_projection))
    assert (b["total_due"], b["left"], p["projection"]) == (200.0, 100.0 - amount, amount + 200.0)


@pytest.mark.parametrize("name,amount,settled", [
    ("UNIT EAST4 REF 55D08", 1200, "2026-08-10"),
    ("UNIT WEST9 REF 55D08", 1200, None), ("UNIT WEST9", 2700, None),    # another unit, whatever it costs
    ("UNIT", 2700, None), ("CITY POWER WEST9", 2700, None), ("CITY POWER", 1200, None), ("CITY POWER", 2700, "2026-08-10")])
def test_a_code_on_every_charge_says_which_bill_it_is(c, name, amount, settled):
    names = ("UNIT EAST4 REF 88A21", "UNIT EAST4 REF 4C107", "UNIT EAST4 REF 9KX30")
    assert _described(c, names, 2000, ("2026-08-10", amount, name, "Rent & Utilities")) == settled


@pytest.mark.parametrize("name", ["ELECTRIC ACH WEB PMT CONF 7QK22", "ELECTRIC AUTOPAY REF #ZPX1849", "ELECTRIC PPD ID: 90211"])
@pytest.mark.parametrize("before", ["REF KLM2201", "CONF# KLM2201", "Reference No. 2201", "PPD ID: 44110"])
def test_a_labelled_reference_is_not_the_bill_even_when_it_repeats(c, before, name):
    cap(c, "Rent & Utilities", 200)
    names = (f"ELECTRIC AUTOPAY {before}",) * 3
    assert _described(c, names, 100, ("2026-08-12", 155, name, "Rent & Utilities")) == "2026-08-12"
    b, p = (f(c, "2026-08", date(2026, 8, 31)) for f in (insights.budgets, insights.pace_projection))
    assert (b["total_due"], b["left"], p["projection"]) == (0.0, 45.0, 155.0)


@pytest.mark.parametrize("name", ["CITY POWER PARKING", "CITY POWER LOCKER", "PARKING 0810"])
@pytest.mark.parametrize("amount", [120, 260])
def test_one_part_of_a_bundle_is_not_the_bill_at_any_amount(c, name, amount):
    cap(c, "Rent & Utilities", 400)
    names = ("CITY POWER LOCKER AND PARKING",) * 3
    assert _described(c, names, 200, ("2026-08-10", amount, name, "Rent & Utilities")) is None
    b, p = (f(c, "2026-08", date(2026, 8, 31)) for f in (insights.budgets, insights.pace_projection))
    assert (b["total_due"], b["left"], p["projection"]) == (200.0, 200.0 - amount, amount + 200.0)


@pytest.mark.parametrize("amount,settled", [(90, None), (155, "2026-08-10")])
def test_a_new_code_next_to_the_merchant_alone_says_nothing(c, amount, settled):
    more = ("2026-08-10", amount, "CITY POWER 7QK22", "Rent & Utilities")
    assert _described(c, ("CITY POWER ELECTRIC",) * 3, 100, more) == settled


def test_a_date_on_every_charge_is_not_a_code(c):
    names = ("RENT 05/10/2026", "RENT 06/10/2026", "RENT 07/10/2026")
    assert _described(c, names, 2000, ("2026-08-12", 1200, "RENT 08/12/26", "Rent & Utilities")) == "2026-08-12"


@pytest.mark.parametrize("cat,settled", [("Other Shopping", None), ("Rent & Utilities", "2026-08-10")])
def test_a_purchase_that_is_never_a_bill_does_not_settle_one(c, cat, settled):
    """$125 at the shop of the company that sends the $200 internet bill, and a $20 service fee the same day."""
    more = (("2026-08-10", 125, "CITY POWER", cat), ("2026-08-10", 20, "CITY POWER SERVICE FEE", "Rent & Utilities"))
    assert _described(c, ("CITY POWER",) * 3, 200, *more) == settled


def test_a_charge_before_the_expected_day_settles_the_bill_only_after_it(c):
    """$155 on Aug 8, the bill expected on Aug 10: it may be an extra, so the $100 stays due through Aug 10."""
    cap(c, "Rent & Utilities", 300)
    _monthly(c, "City Power", 100, ("2026-05-10", "2026-06-10", "2026-07-10"), "Rent & Utilities")
    tx(c, "2026-08-08", 155, "City Power", cat="Rent & Utilities")
    due = [insights.budgets(c, "2026-08", date(2026, 8, day))["total_due"] for day in (8, 10, 11, 31)]
    assert due == [100.0, 100.0, 0.0, 0.0]
    tx(c, "2026-08-10", 100, "City Power", cat="Rent & Utilities")        # the bill itself: paid, both spent
    b = insights.budgets(c, "2026-08", date(2026, 8, 10))
    assert (b["total_spend"], b["total_due"], b["left"]) == (255.0, 0.0, 45.0)


def test_a_changed_bill_settles_on_its_day(c):
    cap(c, "Rent & Utilities", 200)
    _monthly(c, "City Power", 100, ("2026-05-10", "2026-06-10", "2026-07-10"), "Rent & Utilities")
    tx(c, "2026-08-10", 155, "City Power", cat="Rent & Utilities")
    b = insights.budgets(c, "2026-08", date(2026, 8, 10))
    assert (b["total_spend"], b["total_due"], b["left"]) == (155.0, 0.0, 45.0)


def test_an_extra_charge_does_not_hide_the_bill_that_came_after_it(c):
    """$20 on Aug 3, then the changed bill on Aug 11: the bill is settled, both are spent once."""
    cap(c, "Rent & Utilities", 200)
    _monthly(c, "City Power", 100, ("2026-04-10", "2026-05-10", "2026-06-10", "2026-07-10"), "Rent & Utilities")
    tx(c, "2026-08-03", 20, "City Power", cat="Rent & Utilities")
    tx(c, "2026-08-11", 155, "City Power", cat="Rent & Utilities")
    b = insights.budgets(c, "2026-08", date(2026, 8, 12))
    assert (b["total_spend"], b["total_due"], b["left"]) == (175.0, 0.0, 25.0)


def test_no_caps(c):
    tx(c, "2026-09-03", 50, "Chipotle", cat="Eating Out")
    b = insights.budgets(c, "2026-09", TODAY)
    assert (b["count"], b["left"], b["categories"], b["over"]) == (0, 0.0, [], 0)
    assert all(x["status"] == "nocap" for x in insights.category_spend(c, "2026-09", TODAY))
    assert insights.alerts(c, "2026-09", TODAY) == []


# --- 5. suggest_caps -------------------------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [(0.01, 25), (25, 25), (25.01, 50), (211, 225), (250, 250),
                                            (290, 300), (299.99, 300), (300, 300), (300.01, 350), (1234, 1250)])
def test_round_cap(value, expected):
    assert insights.round_cap(value) == expected


def test_suggest_caps_median_of_complete_months_and_read_only(c):
    for m, v in (("2026-06", 180), ("2026-07", 260), ("2026-08", 211)):   # median 211 -> 225
        tx(c, f"{m}-10", v, "Chipotle", cat="Eating Out")
    for m, v in (("2026-06", 900), ("2026-07", 1020), ("2026-08", 305)):  # median 900 -> 900
        tx(c, f"{m}-10", v, "Amazon", cat="Other Shopping")
    tx(c, "2026-09-10", 5000, "Amazon", cat="Other Shopping")                  # current month is ignored
    tx(c, "2026-05-10", 5000, "Chipotle", cat="Eating Out")              # older than 3 months
    tx(c, "2026-08-10", 40, "CVS", cat="Other Health")                         # median of [0, 0, 40] = 0
    cap(c, "Other Shopping", 700)
    before = c.total_changes

    s = insights.suggest_caps(c, 3, TODAY)

    assert c.total_changes == before
    assert s["months"] == ["2026-06", "2026-07", "2026-08"]
    by = {x["category"]: x for x in s["categories"]}
    assert by["Eating Out"]["values"] == [180.0, 260.0, 211.0]
    assert (by["Eating Out"]["median"], by["Eating Out"]["suggested"]) == (211.0, 225.0)
    assert (by["Other Shopping"]["suggested"], by["Other Shopping"]["cap"]) == (900.0, 700)
    assert by["Other Health"]["suggested"] is None and by["Other Health"]["values"] == [0.0, 0.0, 40.0]
    assert s["total"] == 1125.0
    assert "Income" not in by and "Transfers" not in by


def test_suggest_caps_skips_fixed_and_catch_all_categories(c):
    for m in ("2026-06", "2026-07", "2026-08"):
        tx(c, f"{m}-01", 2252, "Innago", cat="Rent & Utilities")
        tx(c, f"{m}-12", 900, "Misc", cat="Other")
        tx(c, f"{m}-15", 35, "Overdraft", cat="Fees")
        tx(c, f"{m}-20", 180, "Chipotle", cat="Eating Out")

    s = insights.suggest_caps(c, 3, TODAY)

    assert insights.NO_SUGGEST == {"Rent & Utilities", "Internet & Phone", "Other", "Fees"}
    assert not {x["category"] for x in s["categories"]} & insights.NO_SUGGEST
    assert s["total"] == 200.0                                           # only Eating Out: 180 -> 200


# --- 6. recurring ----------------------------------------------------------------------------------

def _rec(c, today=TODAY):
    return {r["merchant"]: r for r in insights.recurring(c, today)["items"]}


def test_recurring_monthly_weekly_yearly(c):
    for d in ("2026-05-12", "2026-06-12", "2026-07-12", "2026-08-12", "2026-09-12"):
        tx(c, d, 15.49, "Netflix", cat="Entertainment", logo="https://plaid-merchant-logos.plaid.com/netflix.png")
    for d in ("2026-08-28", "2026-09-04", "2026-09-11", "2026-09-18"):
        tx(c, d, 7.0 if d != "2026-09-11" else 8.0, "SpotHero", cat="Other Transport")
    tx(c, "2024-10-01", 12.0, "Namecheap", cat="Other")
    tx(c, "2025-10-01", 12.99, "Namecheap", cat="Other")

    r = _rec(c)

    nf = r["Netflix"]
    assert (nf["cadence"], nf["kind"], nf["category"], nf["amount"]) == ("monthly", "subscription", "Entertainment", 15.49)
    assert (nf["last_date"], nf["interval_days"], nf["next_expected"]) == ("2026-09-12", 31, "2026-10-12")   # hotfix 2026-09-29: the 12th, every month
    assert nf["paid_this_month"] and nf["status"] == "upcoming" and nf["charges"] == 5
    assert nf["logo_url"] == "https://plaid-merchant-logos.plaid.com/netflix.png"

    sh = r["SpotHero"]
    assert (sh["cadence"], sh["interval_days"], sh["next_expected"]) == ("weekly", 7, "2026-09-25")
    assert sh["status"] == "due_soon" and sh["days_until"] == 0
    assert sh["monthly_amount"] == round(7.0 * 52 / 12, 2)

    nc = r["Namecheap"]
    assert (nc["cadence"], nc["next_expected"], nc["status"], nc["days_until"]) == ("yearly", "2026-10-01", "upcoming", 6)
    assert nc["monthly_amount"] == round(12.99 / 12, 2)


def test_recurring_rejects_noisy_irregular_excluded_and_transfers(c):
    for d, a in (("2026-06-01", 10), ("2026-07-01", 60), ("2026-08-01", 25), ("2026-09-01", 90)):
        tx(c, d, a, "Noisy Co", cat="Entertainment")                       # monthly, but unstable amounts
    for d in ("2026-04-01", "2026-04-20", "2026-07-15", "2026-09-10"):
        tx(c, d, 20, "Random Shop", cat="Entertainment")                   # irregular intervals
    for d in ("2026-06-03", "2026-07-03", "2026-08-03", "2026-09-03"):
        tx(c, d, 150, "Costco", cat="Groceries")                           # excluded category
        tx(c, d, 200, "To Savings - 7731", cat="Other")                    # transfer-looking name
        tx(c, d, 50, "Emergency Fund Vault", cat="Other")
        tx(c, d, 300, "Card Payment", cat="Card payment")                  # Transfers
        tx(c, d, -2000, "Payroll", cat="Income")                           # money in
    assert _rec(c) == {}


def test_recurring_amount_stability_by_cv(c):
    # max/min = 1.4 (> 1.35) but the coefficient of variation is < 0.2
    for d, a in (("2026-04-10", 100), ("2026-05-10", 100), ("2026-06-10", 100), ("2026-07-10", 100),
                 ("2026-08-10", 100), ("2026-09-10", 140)):
        tx(c, d, a, "Gym", cat="Other Health")
    assert _rec(c)["Gym"]["cadence"] == "monthly"


def test_recurring_bill_kinds(c):
    days = ("2026-06-05", "2026-07-05", "2026-08-05", "2026-09-05")
    for d in days:
        tx(c, d, 2252, "Innago", cat="Rent & Utilities")
        tx(c, d, 465.10, "Zenith Financial Services", cat="Car payment")
        tx(c, d, 165.03, "GEICO", cat="Insurance")
        tx(c, d, 45.23, "AT&T", cat="Phone")
        tx(c, d, 20, "OpenAI", cat="Other")
    r = _rec(c)
    assert {m: x["kind"] for m, x in r.items()} == {"Innago": "bill", "Zenith Financial Services": "bill",
                                                     "GEICO": "bill", "AT&T": "bill", "OpenAI": "subscription"}
    totals = insights.recurring(c, TODAY)["monthly_totals"]
    assert totals == {"bill": round(2252 + 465.10 + 165.03 + 45.23, 2), "subscription": 20.0}


def test_recurring_late_and_stopped(c):
    for d in ("2026-05-10", "2026-06-10", "2026-07-10", "2026-08-10"):
        tx(c, d, 9.99, "Late Sub", cat="Entertainment")        # expected ~Sep 10, now 15 days late
    for d in ("2026-03-01", "2026-04-01", "2026-05-01", "2026-06-01"):
        tx(c, d, 9.99, "Cancelled Sub", cat="Entertainment")   # expected ~Jul 1: missed two cycles -> gone
    for d in ("2026-06-22", "2026-07-22", "2026-08-22"):
        tx(c, d, 5, "Soon Sub", cat="Entertainment")           # expected Sep 22: 3 days ago -> due soon, not late

    r = _rec(c)

    assert set(r) == {"Late Sub", "Soon Sub"}
    late = r["Late Sub"]
    assert (late["status"], late["next_expected"], late["paid_this_month"]) == ("late", "2026-09-10", False)
    assert late["days_until"] == -15
    assert (r["Soon Sub"]["status"], r["Soon Sub"]["days_until"]) == ("due_soon", -3)


def test_recurring_survives_a_merchant_rename(c):
    """(e) Plaid renamed Anomaly's merchant_name to "Opencode Anoma.ly" for the September charge (2026-09-16, $10).
    Grouped by merchant, the charge started a new group and Anomaly showed "late, not paid this month"."""
    today = date(2026, 9, 26)
    for d in ("2026-05-16", "2026-06-16", "2026-07-16", "2026-08-16"):
        tx(c, d, 10.0, "Anomaly", name="ANOMALY", cat="Other")
    tx(c, "2026-09-16", 10.0, "Opencode Anoma.ly", name="OPENCODE ANOMA.LY", cat="Other")

    r = _rec(c, today)

    assert list(r) == ["Opencode Anoma.ly"]                                    # one item, under its new name
    a = r["Opencode Anoma.ly"]
    assert (a["status"], a["paid_this_month"], a["last_date"], a["next_expected"], a["charges"]) == \
        ("upcoming", True, "2026-09-16", "2026-10-16", 5)       # hotfix 2026-09-29: the 16th, every month
    assert sorted(a["keys"]) == ["anomaly", "opencode anoma.ly"]
    assert insights.pace_projection(c, "2026-09", today)["bills_due"] == []   # nothing is still due from it
    assert insights.pace_projection(c, "2026-09", today)["fixed_mtd"] == 10.0  # its September charge isn't paced


def test_recurring_rename_needs_the_same_amount_and_no_overlap(c):
    today = date(2026, 9, 26)
    for d in ("2026-05-16", "2026-06-16", "2026-07-16", "2026-08-16"):
        tx(c, d, 10.0, "Anomaly", name="ANOMALY", cat="Other")
    tx(c, "2026-09-16", 25.0, "Opencode Anoma.ly", name="OPENCODE ANOMA.LY", cat="Other")   # +150%: not the same bill
    for d in ("2026-05-03", "2026-06-03", "2026-07-03", "2026-08-03", "2026-09-03"):
        tx(c, d, 9.99, "Acme Cloud", cat="Entertainment")
    for d in ("2026-06-20", "2026-07-20", "2026-08-20", "2026-09-20"):
        tx(c, d, 9.99, "Acme Storage", cat="Entertainment")                   # same word and price, both running
    for d in ("2026-06-10", "2026-07-10", "2026-08-10"):
        tx(c, d, 30.0, "Online Payment Svc", cat="Entertainment")
    tx(c, "2026-09-10", 30.0, "Payment Online Co", cat="Entertainment")         # shares only generic words

    r = _rec(c, today)

    assert r["Anomaly"]["status"] == "late" and "Opencode Anoma.ly" not in r
    assert r["Acme Cloud"]["charges"] == 5 and r["Acme Storage"]["charges"] == 4
    assert r["Online Payment Svc"]["status"] == "late"


def test_recurring_ignores_pending_duplicates_on_the_same_day(c):
    for d in ("2026-06-15", "2026-07-15", "2026-08-15", "2026-09-15"):
        tx(c, d, 10.99, "Spotify", cat="Entertainment")
    tx(c, "2026-09-15", 0.01, "Spotify", cat="Entertainment", pending=True)   # same-day charges are summed
    assert _rec(c)["Spotify"]["amount"] == 11.0


def test_recurring_ignores_a_one_off_extra_from_the_same_merchant(c):
    # Innago (rent) and OpenAI as synced: one extra charge each used to fail the amount-stability check
    for d, a in (("2026-02-02", 2202), ("2026-03-02", 2202), ("2026-03-04", 51), ("2026-04-01", 2252),
                 ("2026-05-03", 2252), ("2026-06-01", 2252), ("2026-07-01", 2252), ("2026-08-03", 2252),
                 ("2026-09-03", 2252)):
        tx(c, d, a, "Innago", cat="Rent & Utilities")
    for d, a in (("2026-05-23", 20), ("2026-06-23", 20), ("2026-07-23", 20), ("2026-07-31", 85.64),
                 ("2026-08-31", 20)):
        tx(c, d, a, "OpenAI", cat="Other")

    r = _rec(c)

    rent = r["Innago"]
    assert (rent["kind"], rent["cadence"], rent["amount"]) == ("bill", "monthly", 2252.0)
    assert (rent["last_date"], rent["interval_days"], rent["next_expected"]) == ("2026-09-03", 31, "2026-10-04")
    assert rent["paid_this_month"] and rent["charges"] == 7              # Mar-Sep core charges; the $51 isn't a cycle
    ai = r["OpenAI"]
    assert (ai["kind"], ai["cadence"], ai["amount"]) == ("subscription", "monthly", 20.0)
    assert (ai["last_date"], ai["next_expected"], ai["paid_this_month"]) == ("2026-08-31", "2026-10-01", False)
    assert insights.recurring(c, TODAY)["monthly_totals"] == {"bill": 2252.0, "subscription": 20.0}


def test_recurring_a_one_off_alone_does_not_mark_the_month_paid(c):
    for d, a in (("2026-05-05", 20), ("2026-06-05", 20), ("2026-07-05", 20), ("2026-08-05", 20),
                 ("2026-09-02", 85.64)):
        tx(c, d, a, "OpenAI", cat="Other")
    day = date(2026, 9, 4)

    ai = _rec(c, day)["OpenAI"]

    assert (ai["amount"], ai["last_date"], ai["next_expected"]) == (20.0, "2026-08-05", "2026-09-05")
    assert not ai["paid_this_month"] and ai["status"] == "due_soon"
    assert [b["merchant"] for b in insights.pace_projection(c, "2026-09", day)["bills_due"]] == ["OpenAI"]


def test_recurring_still_rejects_noisy_amounts_with_irregular_dates(c):
    for d, a in (("2026-04-03", 5), ("2026-04-29", 300), ("2026-06-11", 47), ("2026-07-02", 120),
                 ("2026-08-30", 18)):
        tx(c, d, a, "Noisy Mart", cat="Entertainment")
    assert _rec(c) == {}


@pytest.mark.parametrize("extras,found", [((10, 400), True),          # 3 of 5 charges are core: 60%
                                          ((10, 200, 400), False)])   # 3 of 6: 50%
def test_recurring_needs_60_percent_core_charges(c, extras, found):
    for d in ("2026-06-10", "2026-07-10", "2026-08-10"):
        tx(c, d, 50, "Mostly Extras", cat="Entertainment")
    for d, a in zip(("2026-06-20", "2026-07-25", "2026-09-01"), extras):
        tx(c, d, a, "Mostly Extras", cat="Entertainment")
    assert ("Mostly Extras" in _rec(c)) is found


# --- 7. alerts -------------------------------------------------------------------------------------

def test_alerts_caps_and_connections(conn):
    bank(conn, "item_ok", "Chase")
    bank(conn, "item_login", "Wells Fargo", status="login_required", error_code="ITEM_LOGIN_REQUIRED")
    bank(conn, "item_err", "Citi", status="error", error_code="INSTITUTION_DOWN")
    bank(conn, "item_gone", "Old Bank", status="login_required", error_code="ITEM_LOGIN_REQUIRED", removed=True)
    acct(conn, "acc_chk", "item_ok")
    tx(conn, "2026-09-03", 100, "CVS", cat="Other Health", item_id="item_ok")
    tx(conn, "2026-09-03", 85, "Chipotle", cat="Eating Out", item_id="item_ok")
    cap(conn, "Other Health", 90)
    cap(conn, "Eating Out", 100)
    cap(conn, "Other Shopping", 100)

    al = insights.alerts(conn, "2026-09", TODAY)

    by = {a["key"]: a for a in al}
    assert set(by) == {"cap:Other Health:2026-09:over", "cap:Eating Out:2026-09:warn",
                       "item:item_login:ITEM_LOGIN_REQUIRED", "item:item_err:INSTITUTION_DOWN"}
    assert by["cap:Other Health:2026-09:over"]["level"] == "over"
    assert by["cap:Eating Out:2026-09:warn"]["message"] == "Eating Out is at 85% of its cap: $85 of $100"
    login = by["item:item_login:ITEM_LOGIN_REQUIRED"]
    assert login["item_id"] == "item_login" and login["message"] == "Wells Fargo needs a re-login"
    assert login["kind"] == "connection" and login["level"] == "error"
    assert "connection problem (INSTITUTION_DOWN)" in by["item:item_err:INSTITUTION_DOWN"]["message"]


def test_alert_for_error_status_without_code(conn):
    bank(conn, "item_x", "Ally", status="error")
    (a,) = insights.alerts(conn, "2026-09", TODAY)
    assert a["key"] == "item:item_x:ERROR"


# --- 8. cashflow -----------------------------------------------------------------------------------

def test_cashflow_partial_coverage(conn):
    bank(conn, "item_old", "Nova")
    bank(conn, "item_new", "U.S. Bank")
    acct(conn, "acc_old", "item_old")
    acct(conn, "acc_new", "item_new")
    tx(conn, "2024-09-15", 10, "A", cat="Other Shopping", account_id="acc_old", item_id="item_old")
    tx(conn, "2026-04-15", -3000, "Payroll", cat="Income", account_id="acc_old", item_id="item_old")
    tx(conn, "2026-04-20", 1200, "Amazon", cat="Other Shopping", account_id="acc_old", item_id="item_old")
    tx(conn, "2026-04-21", 400, "To Savings", cat="Transfers", account_id="acc_old", item_id="item_old")
    tx(conn, "2026-09-01", 50, "Shell", cat="Other Transport", account_id="acc_new", item_id="item_new")
    tx(conn, "2026-09-02", -100, "Refund", cat="Income", account_id="acc_new", item_id="item_new")

    f = insights.cashflow(conn, 6, TODAY)

    months = f["months"]
    assert [m["month"] for m in months] == ["2026-04", "2026-05", "2026-06", "2026-07", "2026-08", "2026-09"]
    apr, sep = months[0], months[-1]
    assert (apr["income"], apr["spending"], apr["net"]) == (3000.0, 1200.0, 1800.0)
    assert (apr["coverage"], apr["missing"]) == ("partial", ["U.S. Bank"])
    assert all(m["coverage"] == "partial" for m in months[:5])
    assert (sep["coverage"], sep["missing"], sep["is_current"]) == ("full", [], True)   # starts on U.S. Bank's first day
    assert (sep["income"], sep["spending"]) == (100.0, 50.0)
    assert f["first_dates"] == {"Nova": "2024-09-15", "U.S. Bank": "2026-09-01"}
    assert not any(m["is_current"] for m in months[:5])


def test_cashflow_ends_at_a_chosen_month(conn):
    bank(conn)
    acct(conn)
    tx(conn, "2026-01-05", 20, "A", cat="Other Shopping")
    f = insights.cashflow(conn, 3, TODAY, end="2026-02")
    assert [m["month"] for m in f["months"]] == ["2025-12", "2026-01", "2026-02"]
    # history starts Jan 5, so December and January start before it; February is complete
    assert [m["coverage"] for m in f["months"]] == ["partial", "partial", "full"]
    assert f["months"][1]["missing"] == ["Chase"]


# --- 9. net worth ----------------------------------------------------------------------------------

def test_net_worth_groups_and_banks(conn):
    bank(conn, "item_a", "Nova")
    bank(conn, "item_b", "Chase")
    bank(conn, "item_c", "Gone Bank", removed=True)
    acct(conn, "chk", "item_a", current=1000.0)
    acct(conn, "sav", "item_a", subtype="savings", current=9000.0)
    acct(conn, "inv", "item_a", type_="investment", subtype="brokerage", current=500.0)
    acct(conn, "cc", "item_b", type_="credit", subtype="credit card", current=800.0, limit=5000.0)
    acct(conn, "loan", "item_b", type_="loan", subtype="auto", current=12000.0)
    acct(conn, "odd", "item_b", type_="other", subtype="other", current=77.0)
    acct(conn, "old", "item_c", current=5.0)

    nw = insights.net_worth(conn, history=False)

    assert (nw["assets"], nw["debts"], nw["net"]) == (10500.0, 12800.0, -2300.0)
    assert nw["groups"] == {"depository": 10000.0, "investment": 500.0, "credit": 800.0, "loan": 12000.0}
    banks = {b["institution_name"]: b for b in nw["institutions"]}
    assert set(banks) == {"Nova", "Chase"}
    assert banks["Nova"]["net"] == 10500.0 and banks["Chase"]["net"] == -12800.0
    signed = {a["account_id"]: a["signed"] for a in banks["Chase"]["accounts"]}
    assert signed == {"cc": -800.0, "loan": -12000.0, "odd": None}
    assert "history" not in nw


def test_net_worth_history_from_real_snapshots_only(conn):
    bank(conn)
    acct(conn, "chk", current=1200.0)
    acct(conn, "cc", type_="credit", subtype="credit card", current=300.0)
    assert insights.net_worth(conn)["history"] == [] and insights.net_worth(conn)["tracking_since"] is None

    snapshot(conn, "chk", "2026-09-20", 1000.0)
    one = insights.net_worth(conn)
    assert one["history"] == [{"date": "2026-09-20", "assets": 1000.0, "debts": 0.0, "net": 1000.0,   # TASK-15: the
                               "custom_assets": 1000.0, "custom_debts": 0.0, "custom_net": 1000.0}]   # Custom line too
    assert one["tracking_since"] == "2026-09-20"

    snapshot(conn, "cc", "2026-09-21", 200.0)          # card snapshots start a day later: never back-filled
    snapshot(conn, "chk", "2026-09-22", 1100.0)
    h = insights.net_worth(conn)["history"]
    assert [(p["date"], p["net"]) for p in h] == [("2026-09-20", 1000.0), ("2026-09-21", 800.0), ("2026-09-22", 900.0)]


@pytest.fixture
def pacific():
    """The machine's clock in California (archived_at is stored in UTC; history days are local dates)."""
    import os
    import time
    old = os.environ.get("TZ")
    os.environ["TZ"] = "America/Los_Angeles"
    time.tzset()
    yield
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


def test_an_account_archived_in_the_evening_leaves_history_that_day(conn, pacific):
    """Archived at 17:20 on Sep 26 in California is 00:20 UTC on Sep 27: comparing the stored UTC timestamp's date
    with local days kept the account in Sep 26's net worth (the suite failed after 5pm Pacific)."""
    from hermes_finance import manual, portfolio
    bank(conn)
    acct(conn, "chk", current=1000.0)
    for d in ("2026-09-25", "2026-09-26"):
        snapshot(conn, "chk", d, 1000.0)
    iou = manual.create(conn, {"kind": "other_liability", "name": "IOU", "subtype": "Family", "balance": 300.0,
                               "balance_as_of": "2026-09-20"}, date(2026, 9, 26))
    fund = manual.create(conn, {"kind": "investment", "name": "IRA", "institution": "Vanguard", "subtype": "roth_ira",
                                "balance": 500.0, "balance_as_of": "2026-09-20"}, date(2026, 9, 26))
    with conn:
        conn.execute("UPDATE manual_accounts SET archived_at = '2026-09-27T00:20:00Z' WHERE id IN (?, ?)",
                     (iou["id"], fund["id"]))
    h = {p["date"]: p["net"] for p in insights.net_worth(conn)["history"]}
    assert h == {"2026-09-25": 1200.0, "2026-09-26": 1000.0}           # gone on the day it was archived, locally
    series = portfolio._investment_series(conn)[f"manual:{fund['id']}"]
    assert series["until"] == "2026-09-26"
