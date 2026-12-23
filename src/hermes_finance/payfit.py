"""Which pay schedule a payer's deposits follow, read with one joint fit.

Every candidate schedule (weekly, every two or four weeks, twice a month, monthly, every two months) explains all the
deposits at once: each deposit is the check for one payday or an extra, each payday has one check or was missed, and the
pay can change. Every departure has a cost, and the cheapest explanation wins. If one that gives a different forecast
costs nearly the same, it's unclear.

`fit` is the way in, called by `reports.detected_paychecks`. Costs have no unit: only how they compare matters. They were
tuned together on made-up payers with a known calendar (tests/test_paycheck_benchmark.py), so don't change one alone.
"""
import calendar
import functools
import math
import statistics
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from typing import NamedTuple

HOLIDAY = .15           # posting around a bank holiday some countries keep; weekends are free
EXTRA = 3.0             # a deposit that isn't the check for any payday
TWIN = 1.5              # more for a deposit that looks like a check but isn't used as one (see _align)
MISSED = 4.0            # a payday that passed without a check
NOT_YET = .85           # a check still to come, against one that came as late: a little likelier
CHANGE = 2.8            # a new pay: it needs two checks (see _align), and then costs less than two odd ones
AGAIN = 4.0             # an odd check the size of one that came the payday before: that is a new pay
BREAK = {1: 1.0, 2: .5}   # the share of MISSED for the 1st and 2nd payday missed in a row; more are one long break, free
UNCLEAR = .6            # a different answer this close to the best one gets a warning
UNCLEAR_LATE = 1.4      # the same while a payday has passed without its usual check
UNCLEAR_EARLY = .3      # and before a payday, when a deposit may be its check posting early
VARIES = .2             # pay may vary this much from check to check, in the middle case
PER, SPARE = 1.3, 1.6   # dearer than this per deposit, plus this, and it isn't a paycheck
MOST = .6               # the share of deposits, or of checks, that must agree with a schedule
TRIED = 24              # how many schedules, the likeliest first, are fitted in full
SIZES = 6               # how many different pay amounts are considered, the most common first
# What a schedule costs before any deposit: the less common ones need a better fit
PRIOR = {"weekly": 0.0, "biweekly": 0.0, "fourweekly": 1.5, "semimonthly": 1.2, "monthly": 1.0, "bimonthly": 1.5}
# How many days before and after a payday its check can post
WINDOW = {"weekly": (-3, 4), "biweekly": (-4, 7), "fourweekly": (-5, 7), "semimonthly": (-4, 5), "monthly": (-5, 7),
          "bimonthly": (-5, 7)}
# About how many days there are between two paydays
STEP = {"weekly": 7, "biweekly": 14, "fourweekly": 28, "semimonthly": 15, "monthly": 30, "bimonthly": 61}
COMMON = {1, 5, 10, 15, 20, 25, 31}   # days of the month to prefer when two fit exactly as well
DAY = timedelta(days=1)
STOPPED = "stopped"     # what fit() returns for pay that ended
STAYS = "stays"         # paydays that don't move off weekends

Deposit = tuple[date, float]
Payday = tuple[date, dict[date, float]]   # the day, and {day its check can post without an explanation: cost}


class Check(NamedTuple):
    day: date        # when it posted
    amount: float
    payday: date     # the payday it was for
    usual: bool      # the pay at that time, not an odd amount


@dataclass(frozen=True, slots=True)
class Fit:
    """One explanation of all the deposits."""
    cost: float
    cadence: str
    spec: int | tuple       # which day of the cycle, or (days of the month, how they move)
    level: int              # the pay now, an index into the payer's `levels`
    checks: list[Check]
    payday: date            # the last payday with a check
    future: list[date]      # the paydays after it

    @property
    def last(self) -> date:
        return self.checks[-1].day

    @property
    def nxt(self) -> date:
        return self.future[0]


@dataclass(frozen=True, slots=True)
class _Payer:
    """One payer's deposits, prepared once for every schedule."""
    deposits: list[Deposit]                 # in date order
    split: set[date]                        # days when the check came in parts, added up here
    levels: list[float]                     # the different amounts, the most common first
    same: Callable[[float, float], bool]    # whether two amounts are the same pay
    swing: float                            # how much the amount changes between deposits, in the middle case
    business: dict[date, int]               # business days counted from before the first deposit


def _odd_cost(ratio: float, on_payday: bool) -> float:
    """A check that isn't the usual pay, by its share of the usual pay."""
    if ratio < .3:   # a small refund is never the check, unless it's all that came on payday
        return EXTRA + 1 if on_payday else math.inf
    if ratio < .5:
        return 3.2
    if ratio < .65:
        return 2.9
    if ratio <= 1:
        return 1.8
    return 2.6 if ratio <= 1.35 else 2.9 if ratio <= 2.2 else 3.2


def _off_cost(days: int) -> float:
    """A check that posted this many business days early or late."""
    return 0.0 if days == 0 else .6 + .4 * abs(days)


def _schedules(first: date, today: date, closed: Callable[[date], bool], gap: float,
               weekends: bool) -> Iterator[tuple[str, int | tuple, list[Payday]]]:
    """Every (cadence, spec, paydays), from before the first deposit to today + 100. `gap`: days between deposits, in the
    middle case. `weekends`: this payer has posted on a Saturday or Sunday, so its paydays may stay there."""
    start, end = first - 9 * DAY, today + 100 * DAY

    @functools.cache
    def posting(due: date, back: bool | str | None) -> Payday:
        """The day to forecast for `due`, and the days its check can post on. Moved back, forward, either way (None) or
        never (STAYS)."""
        if back is STAYS:
            return due, {due: 0.0}
        # A schedule that moves off weekends doesn't explain a check that posted on one.
        days, plain = {} if weekends and due.weekday() > 4 else {due: 0.0}, due
        for shut, cost in ((lambda d: d.weekday() > 4, 0.0), (closed, HOLIDAY)):   # the holiday list covers several countries
            for step in ((-DAY, DAY) if back is None else (-DAY if back else DAY,)):
                d = due
                while shut(d):
                    d += step
                days.setdefault(d, cost)
                if cost == 0.0 and back is not None:
                    plain = d
        return plain, days

    for cadence in ("weekly", "biweekly", "fourweekly"):
        step = STEP[cadence]
        if cadence == "fourweekly" and gap < 21:
            continue
        for phase in range(step):
            d, paydays = start + phase * DAY, []
            if d.weekday() > 4 and not weekends:
                continue
            back = STAYS if d.weekday() > 4 else None
            while d <= end:
                paydays.append((d, posting(d, back)[1]))
                d += step * DAY
            yield cadence, d.toordinal() % step, paydays

    months = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        months.append((y, m, calendar.monthrange(y, m)[1]))
        y, m = (y, m + 1) if m < 12 else (y + 1, 1)
    specs = [("semimonthly", (a, a + apart)) for apart in range(13, 18) for a in range(1, 32 - apart)]
    specs += [("monthly", (a,)) for a in range(1, 32)]
    for cadence, doms in specs:
        for back in (True, False, STAYS) if weekends else (True, False):
            moved = (posting(date(y, m, min(dom, length)), back) for y, m, length in months for dom in doms)
            paydays = [(day, days) for day, days in moved if start <= day <= end]
            yield cadence, (*doms, back), paydays
            if cadence == "monthly" and gap >= 40:
                yield "bimonthly", (*doms, back, 0), paydays[::2]
                yield "bimonthly", (*doms, back, 1), paydays[1::2]


def _near(payday: Payday, cadence: str, payer: _Payer) -> list[tuple[int, float]]:
    """The deposits that could be this payday's check, and what their dates cost."""
    due, free = payday
    lo, hi = WINDOW[cadence]
    near = []
    for i, (day, _) in enumerate(payer.deposits):
        if day in free:
            near.append((i, free[day]))
        # Early or late counts from a day the bank could pay on, not from a payday that fell on a holiday.
        elif lo <= min(((day - f).days for f in (due, *free)), key=abs) <= hi:
            off = min(abs(payer.business[day] - payer.business[f]) for f in free)
            near.append((i, _off_cost(max(1, off))))
    return near


def _late_cost(due: date, cadence: str, today: date, business: dict[date, int]) -> float:
    """No check for this payday yet: about as unlikely as it is late while it can still come, then missed."""
    if due + WINDOW[cadence][1] * DAY < today:
        return MISSED
    return NOT_YET * _off_cost(business[today - DAY] + 1 - business[due]) if due < today else 0.0


def _align(cadence: str, paydays: list[Payday], payer: _Payer,
           today: date) -> dict[tuple[int, int], tuple[float, tuple]]:
    """The cheapest explanations on one schedule: {(level, last payday with a check): (cost, checks)}, where a check is
    (deposit, payday, whether it's the usual pay)."""
    deposits, levels, same = payer.deposits, payer.levels, payer.same
    size = [next((k for k, level in enumerate(levels) if same(a, level)), None) for _, a in deposits]
    # state: (next deposit, level, whether that level still needs its second check, size of the last check if it was odd, the
    # other deposits around it, last paid payday) -> (cost, checks). On a tie the first explanation found stays, so the order
    # below matters.
    states = {(0, k, False, None, frozenset(), -1): (0.0, ()) for k in range(len(levels))}

    def put(into: dict, key: tuple, cost: float, checks: tuple) -> None:
        if key not in into or cost < into[key][0]:
            into[key] = (cost, checks)

    for p, payday in enumerate(paydays):
        due = payday[0]
        if due + WINDOW[cadence][0] * DAY > today:
            break
        near, late = _near(payday, cadence, payer), _late_cost(due, cadence, today, payer.business)
        after = {}
        around = {i for i, _ in near}
        for (j, level, new, was, beside, last), (cost, checks) in states.items():
            # No check for this payday. That's free before the first check.
            skip = late * BREAK.get(p - last, 0.0) if last >= 0 else 0.0
            put(after, (j, level, new, was, beside, last), cost + skip, checks)
            for i, off in near:
                if i < j:
                    continue
                day, a = deposits[i]
                others = frozenset(e for e in around if e >= j and e != i)
                here = cost + off + EXTRA * (i - j)
                if was is not None and any(size[e] == was and deposits[e][0] == day for e in others):
                    here += TWIN   # the odd size came again, beside this one: it's more likely the new pay
                if same(a, levels[level]):
                    before = deposits[checks[-1][0]][1] if checks and checks[-1][2] else levels[level]
                    here += .01 * abs(math.log(a / before))   # of two that both fit, the one closer to the last check
                    put(after, (i + 1, level, False, None, others, p), here, (*checks, (i, p, True)))
                if new or last < 0:   # the first check sets the pay; a new pay needs its second check next
                    continue
                far = abs(math.log(a / levels[level]))
                odd = math.inf if same(a, levels[level]) else _odd_cost(a / levels[level], off == 0)
                if odd < math.inf and p - last <= len(BREAK) + 1:   # one odd deposit after a break doesn't bring the pay back
                    # The check before may have passed for the usual pay and still be nearer to this one.
                    b = deposits[checks[-1][0]][1]
                    again = checks[-1][2] and same(a, b) and abs(math.log(a / b)) < abs(math.log(b / levels[level]))
                    again = again or size[i] == was or any(e != i and size[e] == size[i] for e in beside)
                    if size[i] is not None and again:
                        odd = max(odd, AGAIN)
                    put(after, (i + 1, level, False, size[i], others, p), here + odd, (*checks, (i, p, False)))
                for k, value in enumerate(levels):
                    if k != level and same(a, value) and abs(math.log(a / value)) < far and a >= .3 * levels[level]:
                        put(after, (i + 1, k, True, None, others, p), here + CHANGE, (*checks, (i, p, True)))
        states = after

    done = {}
    for (j, level, new, _, _, last), (cost, checks) in states.items():
        if last >= 0 and not new:
            put(done, (level, last), cost + EXTRA * (len(deposits) - j), checks)
    # One extra may well be the size of the pay. More of them, each alone on its day, are more likely checks.
    days = [day for day, _ in deposits]
    lone = [i for i, day in enumerate(days) if days.count(day) == 1]
    for (level, last), (cost, checks) in done.items():
        used = {i for i, _, _ in checks}
        alike = sum(i not in used and same(deposits[i][1], levels[level]) for i in lone)
        done[level, last] = cost + TWIN * max(0, alike - 1), checks
    return done


def _read(history: list[Deposit], today: date, closed: Callable[[date], bool]) -> _Payer | None:
    """The deposits, ready to fit. None when there are too few to tell, or so many that most can't be checks even on a
    weekly schedule."""
    by_day: dict[date, list[float]] = {}
    for d, a in history:
        by_day.setdefault(d, []).append(a)
    usual = statistics.median(a for _, a in history)
    deposits, split = [], set()
    alone = [amounts[0] for amounts in by_day.values() if len(amounts) == 1]
    for d, amounts in sorted(by_day.items()):
        # Pay split over two deposits on one day is one check. But when a part also came alone on another day, that part is
        # the pay and the rest is an extra, unless the parts are the same size.
        halves = max(amounts) <= 1.1 * min(amounts)
        if (len(amounts) > 1 and .9 <= sum(amounts) / usual <= 1.1 and max(amounts) < .8 * usual
                and (halves or not any(max(a, b) <= 1.1 * min(a, b) for a in alone for b in amounts))):
            split.add(d)
            amounts = [sum(amounts)]
        deposits.extend((d, a) for a in amounts)
    if len(deposits) < 3 or MOST * len(deposits) > (deposits[-1][0] - deposits[0][0]).days / 7 + 2:
        return None

    # Pay that varies from check to check gets a wider band, measured on this payer's own deposits. Amounts that jump
    # around aren't pay that varies a little.
    swing = statistics.median(abs(math.log(b / a)) for (_, a), (_, b) in zip(deposits, deposits[1:]))
    band = 1 + (max(.1, 1.5 * swing) if swing <= VARIES else .1)

    def same(a: float, b: float) -> bool:
        return max(a, b) <= band * min(a, b)

    levels: list[float] = []
    for a in sorted({a for _, a in deposits}, key=lambda a: -sum(same(a, b) for _, b in deposits)):
        if not any(same(a, level) for level in levels):
            levels.append(a)

    first, count, business = deposits[0][0] - 20 * DAY, 0, {}
    for i in range((today - first).days + 140):
        count += not closed(first + i * DAY)
        business[first + i * DAY] = count
    return _Payer(deposits, split, levels[:SIZES], same, swing, business)


def _rough_cost(cadence: str, paydays: list[Payday], deposits: list[Deposit]) -> float:
    """A quick estimate from the dates alone, to choose which schedules to fit in full."""
    days = [d for d, _ in deposits]
    on = {d for _, free in paydays for d in free}
    hit = sum(d in on for d in days)
    due = sum(days[0] <= d <= days[-1] for d, _ in paydays)
    due -= sum(max(0, round((b - a).days / STEP[cadence]) - 1 - len(BREAK)) for a, b in zip(days, days[1:]))   # long breaks
    return PRIOR[cadence] + (len(days) - hit) + 1.5 * max(0, due - len(days)) + 1.5 * max(0, len(days) - due - 1)


def _explains(cadence: str, checks: tuple, paydays: list[Payday], payer: _Payer) -> bool:
    """Whether most deposits are checks, most checks are the usual pay, and most came within a business day of payday."""
    usual = sum(ok for _, _, ok in checks)
    near = sum(min(abs(payer.business[payer.deposits[i][0]] - payer.business[d]) for d in paydays[p][1]) <= 1
               for i, p, _ in checks)
    if len(checks) < 3 or min(len(checks) / len(payer.deposits), usual / len(checks), near / len(checks)) < MOST:
        return False
    # Every four weeks is an exact schedule. Without most checks on its days, it's monthly pay that posts loosely.
    return cadence != "fourweekly" or sum(payer.deposits[i][0] in paydays[p][1] for i, p, _ in checks) >= MOST * len(checks)


def _explanations(payer: _Payer, today: date, closed: Callable[[date], bool], limit: float) -> tuple[list[Fit], str | None]:
    """The explanations with pay still to come, the cheapest first, and STOPPED if one says that the pay ended."""
    deposits = payer.deposits
    gap = statistics.median((b[0] - a[0]).days for a, b in zip(deposits, deposits[1:]))
    weekends = any(d.weekday() > 4 for d, _ in deposits)
    likeliest = sorted(_schedules(deposits[0][0], today, closed, gap, weekends),
                       key=lambda s: _rough_cost(s[0], s[2], deposits))
    fits, ended = [], None
    for cadence, spec, paydays in likeliest[:TRIED]:
        for (level, last), (cost, checks) in _align(cadence, paydays, payer, today).items():
            if not _explains(cadence, checks, paydays, payer):
                continue
            future = [d for d, _ in paydays[last + 1:]]
            if (today - future[0]).days > STEP[cadence]:   # missed a whole extra cycle: it stopped
                # Not counting the paydays since it ended. Loose deposits can look like pay that ended, so nearly all of
                # them must be checks.
                if len(checks) >= .8 * len(deposits) and cost - sum(BREAK.values()) * MISSED <= limit:
                    ended = STOPPED
                continue
            fits.append(Fit(cost + PRIOR[cadence], cadence, spec, level,
                            [Check(*deposits[i], paydays[p][0], ok) for i, p, ok in checks], paydays[last][0], future))

    def unusual(f: Fit) -> int:
        doms = f.spec[:2 if f.cadence == "semimonthly" else 1] if isinstance(f.spec, tuple) else ()
        return sum(d not in COMMON for d in doms)

    return sorted(fits, key=lambda f: (round(f.cost, 6), unusual(f))), ended


def _already_paid(best: Fit, fits: list[Fit], today: date) -> Fit | None:
    """An explanation nearly as cheap in which the latest deposit was the next payday's check: early, late or an odd
    amount."""
    near = UNCLEAR_LATE if best.nxt <= today else UNCLEAR_EARLY
    return next((f for f in fits if f.cost <= best.cost + near and f.payday > best.payday and f.last > best.last
                 and any(abs((f.payday - d).days) <= 3 for d in best.future[:3])), None)


def _pair_at_the_edge(best: Fit, payer: _Payer) -> list[float] | None:
    """The last two checks, when they are a new pay so close to the old one that only one of them falls outside its band."""
    level, pair = payer.levels[best.level], [c.amount for c in best.checks[-2:]]
    if len(best.checks) < 4 or sum(payer.same(a, level) for a in pair) != 1:
        return None
    apart = abs(math.log(pair[0] / pair[1]))
    return pair if all(abs(math.log(a / level)) > 2 * apart for a in pair) else None


def _is_unsure(best: Fit, fits: list[Fit], pay: float, payer: _Payer) -> bool:
    """Whether the last check may not have been the paycheck: very short, maybe a bonus, or one of two that both fit."""
    if best.last in payer.split:
        return True
    final = best.checks[-1]
    if final.usual or _pair_at_the_edge(best, payer):
        return False
    ratio = final.amount / pay
    lo, hi = WINDOW[best.cadence]
    checks = {(c.day, c.amount) for c in best.checks}
    rival = any(a >= .3 * pay and lo <= (d - best.payday).days <= hi and (d, a) not in checks for d, a in payer.deposits)
    # The reverse of _already_paid: that odd deposit may have been an extra, with the check for its payday still to come.
    to_come = any(f.cost <= best.cost + UNCLEAR and f.last < best.last and abs((f.nxt - best.payday).days) <= 3
                  for f in fits)
    return ratio < .65 or ratio > 1 or (best.payday - best.last).days > 1 or rival or to_come


def _other_schedule(best: Fit, fits: list[Fit], today: date) -> tuple[str, date] | None:
    """Another schedule for the same deposits, about as cheap, whose next two paydays differ by more than a weekend."""
    for f in fits:
        if f.cost > best.cost + (UNCLEAR_LATE if f.nxt <= today else UNCLEAR):
            continue
        if (f.payday >= best.last - 3 * DAY and f.cadence != best.cadence
                and max(abs((a - b).days) for a, b in zip(best.future[:2], f.future[:2])) > 3):
            return f.cadence, f.nxt
    return None


def _pay(best: Fit, payer: _Payer) -> float:
    """The pay now: the middle of its last three checks."""
    if pair := _pair_at_the_edge(best, payer):
        return round(statistics.median(pair), 2)
    amounts = [c.amount for c in best.checks if c.usual and payer.same(c.amount, payer.levels[best.level])]
    return round(statistics.median(amounts[-3:]) if len(amounts) > 2 else amounts[-1], 2)


def _previous_pay(best: Fit, pay: float, payer: _Payer) -> float | None:
    """The pay before this one, for the first few checks after a change. Not for pay that varies."""
    if _pair_at_the_edge(best, payer):
        older = [c.amount for c in best.checks[:-2] if c.usual]
        return round(statistics.median(older[-3:]), 2) if older and payer.swing <= .03 else None
    usual = [c.amount for c in best.checks if c.usual]
    run = next((i for i, a in enumerate(reversed(usual)) if not payer.same(a, pay)), len(usual))
    older = usual[:len(usual) - run]
    return round(statistics.median(older[-3:]), 2) if older and 2 <= run < 5 and payer.swing <= .03 else None


def fit(history: list[Deposit], today: date,
        closed: Callable[[date], bool]) -> tuple[Fit, float, date | None, float | None, tuple[str, date] | None] | str | None:
    """(best, pay, payday to ask about, previous pay, (cadence, next payday) it could also be). STOPPED when this was a
    paycheck and it ended, None when no schedule explains the deposits. `closed` says whether banks are closed on a day."""
    payer = _read(history, today, closed)
    if payer is None:
        return None
    limit = PER * len(payer.deposits) + SPARE
    fits, ended = _explanations(payer, today, closed, limit)
    if not fits:
        return ended
    paid = _already_paid(fits[0], fits, today)   # ask about that payday, and don't pay it twice
    best = paid or fits[0]
    if best.cost - PRIOR[best.cadence] > limit:
        return ended
    pay = _pay(best, payer)
    review = best.payday if paid or _is_unsure(best, fits, pay, payer) else None
    return best, pay, review, _previous_pay(best, pay, payer), _other_schedule(best, fits, today)
