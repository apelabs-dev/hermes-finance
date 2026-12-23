"""Paycheck benchmark: made-up payers with a known schedule and a known pay, so every forecast has a right answer that comes from
the payer's calendar and never from the code under test.

A payer is a schedule plus up to three things that happened lately. Each thing alone, and any two together, must be read right;
three at once are a known limit, printed and not asserted. A new pay counts from its second check; after one odd check the usual
pay stays. Any two are drawn once more for pay that drifts by up to 2% from check to check.

Try payers nobody has seen: PAY_SEED=<n> PAY_CASES=125 pytest -s tests/test_paycheck_benchmark.py. Keep the 125 cases a group
(about two minutes): at the default 30, one or two wrong cases put a small group over its limit.
"""
import calendar
import itertools
import math
import os
import random
from collections import defaultdict
from datetime import date, timedelta
from typing import NamedTuple

from hermes_finance import reports
from test_reports_numbers import _txn, books  # noqa: F401

SEED = int(os.environ.get("PAY_SEED", 1))
CASES = int(os.environ.get("PAY_CASES", 30))

KEY = "acc_chk|USD|example payroll"
USUAL = 1300
DAY = timedelta(days=1)
# same day: another deposit on a payday. waiting: payday passed and the check isn't here yet
THINGS = ("change", "late", "extra", "short", "holiday", "waiting", "same day")
PAIRS = [(1, 15), (5, 20), (7, 22), (10, 25), (15, 31), (3, 17), (12, 27), (2, 16), (14, 28)]   # twice a month

# Percent wrong that each group may reach. "each" limits hold for every group of that kind on its own.
LIMITS = {"one thing or none": 1.0, "two together": 1.5, "each schedule": 2.0, "drifting pay": 1.5, "each pair": 5.0, "each weekend payer": 5.0, "back from a break": 2.0,
          "stopped, then one odd deposit": 2.0, "hourly": 3.0, "loose monthly": 5.0, "irregular": 6.0}
STEADY_WARNS = 5.0   # percent of steady payers asked about a payday


class Case(NamedTuple):
    group: str
    kind: str
    checks: list[tuple[date, float]]
    today: date
    pay: float | None        # the pay to forecast, or None when there's no paycheck
    counts: list[int]        # how many paydays the next 30 days may hold; near the edge either count is fair
    ask: bool = False        # a deposit near the overdue payday may have been the check, so asking is right too


# ---- the calendar ----------------------------------------------------------------------------------------------------

def _easter(y):
    a, b, c = y % 19, y // 100, y % 100
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    k = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * k) // 451
    return date(y, (h + k - 7 * m + 114) // 31, (h + k - 7 * m + 114) % 31 + 1)


def _nth(y, m, weekday, n):
    days = [d for d in range(1, calendar.monthrange(y, m)[1] + 1) if date(y, m, d).weekday() == weekday]
    return date(y, m, days[n if n < 0 else n - 1])


def _holidays(region, y):
    easter = _easter(y)
    if region == "us":
        fixed = [date(y, 1, 1), date(y, 6, 19), date(y, 7, 4), date(y, 11, 11), date(y, 12, 25)]
        return {d + DAY if d.weekday() == 6 else d for d in fixed} | {
            _nth(y, 1, 0, 3), _nth(y, 2, 0, 3), _nth(y, 5, 0, -1), _nth(y, 9, 0, 1), _nth(y, 10, 0, 2), _nth(y, 11, 3, 4)}
    if region == "eu":
        return {date(y, 1, 1), easter - 2 * DAY, easter + DAY, date(y, 5, 1), date(y, 12, 25), date(y, 12, 26)}
    out = {easter - 2 * DAY, easter + DAY, _nth(y, 5, 0, 1), _nth(y, 5, 0, -1), _nth(y, 8, 0, -1)}
    for d in (date(y, 1, 1), date(y, 12, 25), date(y, 12, 26)):   # weekends move to the next working day
        while d.weekday() > 4 or d in out:
            d += DAY
        out.add(d)
    return out


CLOSED = {region: set().union(*(_holidays(region, y) for y in range(2023, 2029))) for region in ("us", "eu", "uk")}


def _moved(d, back, closed=frozenset()):
    """Off weekends and the `closed` days, to the business day before or after."""
    while d.weekday() > 4 or d in closed:
        d += -DAY if back else DAY
    return d


# ---- the payers ------------------------------------------------------------------------------------------------------

def _schedule(r, stays=False):
    """(kind, paydays, the days they post, whether they move back). `stays`: they post on the day itself, weekends and
    holidays too."""
    kind = r.choice(("weekly", "two weeks", "two weeks", "twice", "twice", "monthly"))
    region, back = r.choice(("us", "us", "uk", "eu")), r.random() < .7
    if kind in ("weekly", "two weeks"):
        step = 7 if kind == "weekly" else 14
        weekday = r.choice((5, 6)) if stays else r.choice((0, 1, 2, 3, 4, 4, 4))
        first = date(2025, 1, 6) + (weekday + 7 * r.randrange(2)) * DAY
        due = [first + step * i * DAY for i in range(1000 // step)]
    else:
        doms = r.choice(PAIRS) if kind == "twice" else (r.choice((1, 5, 10, 15, 20, 25, 28, 31)),)
        due = [date(y, m, min(d, calendar.monthrange(y, m)[1])) for y in (2025, 2026, 2027) for m in range(1, 13) for d in doms]
    return kind, due, list(due) if stays else [_moved(d, back, CLOSED[region]) for d in due], back


def _size(r):
    """What another deposit is worth, against the usual pay."""
    return r.choice((.1, .3, .5, .7, 1, 1.4, 2.5)) if r.random() < .5 else math.exp(r.uniform(math.log(.05), math.log(3)))


def _payer(r, things, stays=False, by=(.6, .7, .8, 1.2, 1.3, 1.6)):
    """One payer to whom these `things` happened, or None when the draw can't have them all. `by`: how pay can change."""
    kind, due, days, back = _schedule(r, stays)
    n = r.choice((4, 5, 6, 8, 10, 12) if kind != "monthly" else (4, 5, 6))
    ends = [i for i in range(n + 1, len(days) - 8) if date(2025, 6, 1) < days[i]]
    if "holiday" in things:   # a bank holiday, not only a weekend, moved one of the last three checks
        ends = [i for i in ends if any(days[j] != _moved(due[j], back) for j in range(i - 2, i + 1))]
    if not ends:
        return None
    end = r.choice(ends)
    posted = days[end - n + 1:end + 1]
    if stays and all(d.weekday() < 5 for d in posted):   # nothing shows it yet
        return None
    pay, amounts, changed = USUAL, [USUAL] * n, 0
    if "change" in things:
        changed = r.choice((2, 2, 3, 4))
        if changed > n - 2:
            return None
        pay = round(USUAL * r.choice(by))
        amounts[-changed:] = [pay] * changed
    if "short" in things:   # one odd check, not one of those that make a new pay
        amounts[-(changed + 1)] = round(USUAL * r.choice((.5, .7, 1.3, 1.5)))
    if "late" in things:
        at = r.randrange(-3, 0)
        day = posted[at] + r.choice((-2, -1, 1, 2, 3) if kind == "weekly" else (-2, -1, 1, 2, 3, 4, 5)) * DAY
        if day.weekday() > 4 and not stays or posted[at - 1] >= day or at < -1 and day >= posted[at + 1]:
            return None
        posted[at] = day
    checks = list(zip(posted, amounts))
    nxt = days[end + 1]
    today = posted[-1] + r.randrange(0, max(1, (nxt - posted[-1]).days)) * DAY
    if "waiting" in things:
        today = nxt + r.randrange(1, 4) * DAY
        if posted[-1] >= nxt or today >= days[end + 2]:
            return None
    if "extra" in things:
        since = posted[-3] + DAY
        free = [since + i * DAY for i in range((today - since).days + 1)]
        free = [d for d in free if (stays or d.weekday() < 5) and d not in posted]
        if not free:
            return None
        day, amount = r.choice(free), round(USUAL * _size(r))
        if today >= nxt and (nxt - day).days <= 6 and .88 * pay <= amount <= 1.12 * pay:   # nobody could tell it from the check
            return None
        checks.append((day, amount))
    if "same day" in things:   # any size, or what makes a cut check as large as the usual pay
        top_up = pay < USUAL and r.random() < .3
        at = r.randrange(-changed, 0) if top_up else r.randrange(-3, 0)
        amount = USUAL - pay if top_up else round(USUAL * _size(r))
        odd = -(changed + 1)
        if "short" in things and abs(at - odd) == 1 and max(amount, amounts[odd]) <= 1.12 * min(amount, amounts[odd]):
            return None   # one new amount on two paydays in a row: that is a new pay, whatever it was meant as
        checks.append((posted[at], amount))
    r.shuffle(checks)   # deposits of one day come in any order
    checks.sort(key=lambda c: c[0])
    if today >= nxt and "waiting" not in things:
        return None
    last = today + 29 * DAY
    sure = sum(d <= last - 3 * DAY for d in days[end + 1:])
    edge = sum(last - 3 * DAY < d <= last + 3 * DAY for d in days[end + 1:])
    ask = "waiting" in things and any(nxt - 5 * DAY <= d <= today for d, _ in checks)
    name = ("weekend: " if stays else "") + (" + ".join(things) or "steady")
    return Case(name, kind, checks, today, pay, [sure + i for i in range(edge + 1)], ask)


def _drawn(r, things, **how):
    while True:
        if case := _payer(r, things, **how):
            return case


def _irregular(r):
    """Not a paycheck: irregular income from one payer."""
    d, checks = date(2026, 1, 5) + r.randrange(60) * DAY, []
    for _ in range(r.randrange(4, 12)):
        checks.append((d, round(r.uniform(150, 2500))))
        d += max(1, round(r.expovariate(1 / 13))) * DAY
    return Case("irregular", "irregular", checks, checks[-1][0] + 2 * DAY, None, [])


def _hourly(r):
    """Every check varies by up to 15%."""
    case = _drawn(r, ())
    return case._replace(group="hourly", checks=[(d, round(a * r.uniform(.85, 1.15), 2)) for d, a in case.checks])


def _drifting(r, things):
    """Every check varies by up to 2%, and a change can be as small as 10%."""
    case = _drawn(r, things, by=(.8, .9, 1.1, 1.12, 1.2))
    return case._replace(group="drifting pay", checks=[(d, round(a * r.uniform(.98, 1.02), 2)) for d, a in case.checks])


def _loose(r):
    """Monthly pay that never keeps to its day: up to five days either way."""
    dom, n, month = r.randrange(6, 24), r.choice((4, 5, 6)), r.randrange(1, 7)
    checks = [(date(2026, month + i, dom) + r.randrange(-5, 6) * DAY, USUAL) for i in range(n)]
    today = checks[-1][0] + r.randrange(0, 15) * DAY
    return Case("loose monthly", "monthly", checks, today, USUAL, [1, 2] if (today - checks[-1][0]).days > 5 else [0, 1, 2])


def _break(r, stopped):
    """A long break in the pay, then it comes back at the usual or a new amount. `stopped`: one odd deposit comes, long after."""
    while True:
        kind, _, days, _ = _schedule(r)
        n, gap, back = r.choice((5, 6, 8)), r.choice((3, 4, 6)), 1 if stopped else r.choice((1, 2, 3))
        i = r.randrange(8, len(days) - n - gap - back - 8)
        end = i + n + gap + back
        if kind != "monthly" and (days[end - 1] - days[i]).days < 170 and days[end - 1].year < 2027:   # in the six months it reads
            break
    if stopped:
        pay = round(USUAL * r.choice((.4, .55, 2)))
    else:
        pay = round(USUAL * r.choice((.8, 1.3))) if back > 1 and r.random() < .5 else USUAL
    checks = [(d, USUAL) for d in days[i:i + n]] + [(d, pay) for d in days[i + n + gap:end]]
    today = checks[-1][0] + r.randrange(0, 3) * DAY
    if stopped:
        return Case("stopped, then one odd deposit", kind, checks, today, None, [])
    last = today + 29 * DAY
    return Case("back from a break", kind, checks, today, pay,
                sorted({sum(d <= last + k * DAY for d in days[end:]) for k in (-3, 0, 3)}))


def _payers(r, cases):
    combos = sorted((things for size in range(4) for things in itertools.combinations(THINGS, size)),
                    key=lambda things: [THINGS.index(t) for t in things])   # a seed's payers depend on this order
    for things in combos:
        yield from (_drawn(r, things) for _ in range(cases))
    yield from (_irregular(r) for _ in range(cases))
    yield from (_hourly(r) for _ in range(cases))
    for things in combos:
        if len(things) < 3 and "holiday" not in things:
            yield from (_drawn(r, things, stays=True) for _ in range(cases))
    for things in combos:
        if len(things) == 2:
            yield from (_drifting(r, things) for _ in range(cases))
    yield from (_loose(r) for _ in range(cases))
    yield from (_break(r, stopped=False) for _ in range(cases))
    yield from (_break(r, stopped=True) for _ in range(cases))


# ---- the score -------------------------------------------------------------------------------------------------------

def _forecast(conn, case):
    """(income in the next 30 days, whether it asks about a payday, whether it found a paycheck)"""
    conn.execute("DELETE FROM transactions WHERE transaction_id LIKE 'pay_%'")
    for i, (d, a) in enumerate(case.checks):
        if d <= case.today:
            _txn(conn, f"pay_{i}", d.isoformat(), -a, "Example Payroll", "wages")
    result = reports.forecast(conn, case.today, 30, paychecks={KEY: "add"})
    source = next((s for s in result["paychecks"]["detected"] if s["key"] == KEY), None)
    return round(result["expected"]["in"], 2), bool(source and source.get("payday_needs_review")), source is not None


def _is_right(case, got):
    total, asks, found = got
    if case.pay is None:
        return not found
    counts = [case.counts[0] - 1, *case.counts] if case.ask and asks else case.counts   # not paying it twice
    slack = {"hourly": .15, "drifting pay": .04}.get(case.group, 0)
    return found and any(abs(total - n * case.pay) <= (slack * n or .02) * case.pay for n in counts)


def _limits(case):
    """The (name, limit) pairs a case counts toward."""
    group = case.group
    if group in LIMITS:
        return [(group, LIMITS[group])]
    if group.startswith("weekend: "):
        return [(group, LIMITS["each weekend payer"])]
    size = group.count("+")
    if size > 1:
        return [("three together", None)]
    name = "two together" if size else "one thing or none"
    pair = [(group, LIMITS["each pair"])] if size else []   # so one bad pair can't hide in the average
    return [(name, LIMITS[name]), (f"schedule: {case.kind}", LIMITS["each schedule"]), *pair]


def test_paychecks_are_read_right_for_payers_with_a_known_calendar(books):
    made, wrong, limits, misses, steady = defaultdict(int), defaultdict(int), {}, [], []
    for case in _payers(random.Random(SEED), CASES):
        got = _forecast(books, case)
        ok = _is_right(case, got)
        if case.group == "steady":
            steady.append(got[1])
        for name, limit in _limits(case):
            made[name] += 1
            wrong[name] += not ok
            limits[name] = limit
        if not ok:
            misses.append((case, got))
    share = {name: 100 * wrong[name] / n for name, n in made.items()}
    share["steady pay that asks"], limits["steady pay that asks"] = 100 * sum(steady) / len(steady), STEADY_WARNS
    over = [name for name, limit in limits.items() if limit is not None and share[name] > limit]

    print(f"\nPercent wrong, seed {SEED}, {CASES} cases a group:")
    for name, limit in limits.items():
        print(f"  {name:34}{share[name]:6.2f}  " + ("not asserted" if limit is None else f"limit {limit}") + "  OVER" * (name in over))
    asserted = [(case, got) for case, got in misses if any(name in over for name, _ in _limits(case))]
    for case, (total, asks, found) in asserted[:10]:
        want = " or ".join(f"{n * case.pay:g}" for n in case.counts) if case.pay else "no paycheck"
        print(f"{case.group} | {case.kind} | {' '.join(f'{d}:{a:g}' for d, a in case.checks)} | today {case.today} | "
              f"got {f'{total:g}' if found else 'no paycheck'}{', asks' if asks else ''} | want {want}")
    assert not over, f"too many wrong: {', '.join(f'{name} {share[name]:.2f}%' for name in over)}"
