"""PR #28 round 3 (0.5): the AI mask guard in one pass, the two super-linear `layout.parse` loops, drawn rules.

Every file here is synthetic and built by `pdf_fixtures.py`; each stays under the guard child's caps (50 pages,
40,000 words, 200 characters a word, 2,000,000 characters) unless a test says otherwise. A step that could hang the
suite on a regression runs in a child process with a hard deadline (as the round-2 freezes do): the parent-side work
these tests bound held the GIL, so an in-process timer never fires on it.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import statistics
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

import pytest

import hermes_finance
from hermes_finance.pdfimport import PdfRefused, ai, layout, parse_statement, words

from pdf_fixtures import (irregular_pitch_statement, letter_run_words_pdf, long_statement, long_word_pdf,
                          rule_statement, statement)

SRC = str(Path(hermes_finance.__file__).resolve().parent.parent)

_CHILD_HEAD = r'''
import json, os, subprocess, sys, time
from datetime import date
from hermes_finance.pdfimport import PdfRefused, ai_outgoing, guard, parse_statement

try:
    import resource
except ImportError:             # Windows: no child CPU figure; the pace (below) then reads slower, never faster
    resource = None

# Every file here passes the content caps (pages, words, characters), and the read clock is not the step these tests
# bound: on a loaded machine a 1.2 M glyph read trips it and turns the outcome into pdf_too_complex before the parent
# step runs. Raise it, and let this process's own deadline (the parent's kill) be the stop.
guard.LIMITS = guard.Limits(seconds=120.0)


def kids():
    if resource is None:
        return 0.0
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime
'''

# The guard puts its read child in a session of its own (`start_new_session=True`), so a harness timeout that killed
# only this process's group left it running for up to its 120 s CPU budget / 360 s wall clock, holding a read slot and
# up to 786 MB. A pid recorded in a file is not ownership of that child: once `guard.read` has reaped it the number can
# be reused, and a timeout that lands before the record is written misses it. Here the read child stays in this
# process's group instead -- the group `_run` created for this process -- so `_run` owns one group from spawn to reap,
# signals that group through the `Popen` it still holds (un-reaped, so the id cannot be reused), and never signals a
# number from a file. `guard._kill` is the guard's own abort (a timeout, the memory sampler): it signals only the child
# it owns, so the harness stays the group's one owner.
_SAME_GROUP = r'''
_real_popen = subprocess.Popen


def _same_group(args, *a, **kw):
    """Start the guard's read child in this process's group, not in a session of its own."""
    kw.pop("start_new_session", None)
    return _real_popen(args, *a, **kw)


def _kill_own(proc):
    """The guard's own abort (a timeout, the memory sampler): the child it owns, not the harness's whole group."""
    proc.kill()


subprocess.Popen = _same_group
guard._kill = _kill_own
'''

# For a test to look at, never for cleanup: the pid of each read child this process starts, in a sidecar next to the
# PDF. Cleanup above cannot read it, so a missing or duplicated line cannot make it signal the wrong thing.
_NOTE = r'''
_started = subprocess.Popen


def _noted(args, *a, **kw):
    """Start the process, and note the pid when the command is the guard's read child (`-I -c <CHILD> ...`)."""
    proc = _started(args, *a, **kw)
    if isinstance(args, list) and "-I" in args and "-c" in args:
        try:
            with open(sys.argv[1] + ".reader-pids", "a", encoding="ascii") as fh:
                fh.write(f"{proc.pid}\n")
        except (OSError, IndexError):
            pass
    return proc


subprocess.Popen = _noted
'''

_CHILD = _CHILD_HEAD + _SAME_GROUP + r'''
raw = open(sys.argv[1], "rb").read()
started, cpu, child_cpu = time.monotonic(), time.process_time(), kids()
try:
    if sys.argv[2] == "preview":
        parse_statement(None, raw, today=date(2026, 11, 24))
    else:
        ai_outgoing(raw)
    outcome = "ok"
except PdfRefused as exc:
    outcome = exc.code
except Exception as exc:        # noqa: BLE001 - a test must see a crash, and it must not look like a refusal
    outcome = "error:" + type(exc).__name__
print(json.dumps({"outcome": outcome, "wall": time.monotonic() - started,
                  "cpu": time.process_time() - cpu, "child_cpu": kids() - child_cpu}))
'''


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGKILL the group `proc` leads, while `proc` is still un-reaped: until it is, neither its pid nor its group id
    can be reused, so the signal can only reach the tree this `_run` call created."""
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
    else:
        proc.kill()


def _reap(proc: subprocess.Popen, bound: float = 10.0) -> None:
    """Reap `proc` after `_kill_group`, within `bound` seconds: a drain that never ends must fail the test, not hang."""
    try:
        proc.communicate(timeout=bound)
    except subprocess.TimeoutExpired:
        for stream in (proc.stdout, proc.stderr):
            with contextlib.suppress(Exception):
                stream.close()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=bound)
        pytest.fail(f"the harness child did not drain within {bound:.0f} s of its group kill")


def _reader_pid_file(pdf: Path) -> Path:
    """Where the harness child notes the pid of each read child it starts: for a test to observe, never to signal."""
    return pdf.with_name(pdf.name + ".reader-pids")


def _reader_pids(pdf: Path) -> list[int]:
    path = _reader_pid_file(pdf)
    return [int(token) for token in path.read_text(encoding="ascii").split()] if path.exists() else []


def _gone(pid: int) -> bool:
    """Whether `pid` is gone, polling briefly: a killed child is a zombie until it is reaped."""
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        time.sleep(0.02)
    return False


def _run(tmp_path, raw: bytes, mode: str, deadline: float, name: str = "case"):
    """{wall, cpu, outcome} for one preview / ai_view in a killable child process, or None past `deadline`.

    `cpu` is the parent-side time (`process_time` of this child process, not of the guard's own read child): that is
    the share these tests bound. The child raises the read clock (its files pass the content caps), so a loaded
    machine cannot turn the read into a refusal ahead of the step under test; a regression is killed at `deadline`
    instead of hanging the suite.

    This call creates the child's session, and the child keeps the guard's read child in it (`_SAME_GROUP`), so the
    tree has one owner: on a timeout this side kills that one group through the `Popen` it still holds -- before
    reaping it -- and a reader that was already reaped is never signalled.
    """
    pdf = tmp_path / f"{name}.pdf"
    pdf.write_bytes(raw)
    script = tmp_path / "round3_child.py"
    script.write_text(_CHILD)
    with contextlib.suppress(FileNotFoundError):
        _reader_pid_file(pdf).unlink()      # a second run under the same name starts with nothing noted
    env = {"PYTHONPATH": SRC, "PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path),
           "PYTHONDONTWRITEBYTECODE": "1"}
    kwargs = {"start_new_session": True} if os.name == "posix" else {}
    proc = subprocess.Popen([sys.executable, str(script), str(pdf), mode], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env, **kwargs)
    try:
        out, err = proc.communicate(timeout=deadline)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        _reap(proc)
        return None
    if proc.returncode != 0:
        pytest.fail(f"the {mode} child failed: {err.decode()[-800:]}")
    return json.loads(out.decode().strip().splitlines()[-1])


PACE_DEADLINE = 60.0    # the pace read: one page, about 0.3 s here; still running past this, the guard never returns
OUTER_CAP = 120.0      # the fixed ceiling on any one harness deadline, whatever the pace read measured


def _outer(budget: float, pace: float) -> float:
    """The harness deadline for one run: twice its load-relative budget, but never past `OUTER_CAP`.

    `pace` is measured on the machine, so one slow baseline read would otherwise stretch every later deadline without
    bound. A stuck read must fail here, in seconds, not at the CI job's timeout.
    """
    return min(2 * budget * pace, OUTER_CAP)


def _pace(tmp_path) -> float:
    """How many wall seconds one CPU second takes on this machine right now (at least 1): a one-page ai_view through
    the same harness, run just before the read under test. A starved runner (other workers, Chromes) stretches wall
    time, not CPU time, so a budget times this pace is a budget for the work and not for the machine's load."""
    answer = _run(tmp_path, statement([("05/03/2024", "Coffee", "10.00", "", "90.00")]), "ai_view", PACE_DEADLINE,
                  "pace")
    assert answer is not None, f"the one-page pace read was still running after {PACE_DEADLINE:.0f} s"
    assert answer["outcome"] == "ok", answer["outcome"]
    return max(1.0, answer["wall"] / max(0.05, answer["cpu"] + answer["child_cpu"]))


def _one(tmp_path, raw: bytes, mode: str, budget: float, name: str):
    """One preview / ai_view under a time budget (wall seconds on an unloaded machine) scaled by the measured pace.

    Two separate bounds, so a slow runner fails neither and a regression still fails one: the run's own wall time
    must fit `budget x pace`, and a run still going at twice that -- or at `OUTER_CAP`, whichever comes first -- is
    killed and fails as stuck (a read that never returns is caught in seconds, not at the job's limit). Absolute
    bounds lost to a runner 3.3x slower than usual (Nightly 45902688036: "runs_6000 ai_view was still running after
    30 s").
    """
    pace = _pace(tmp_path)
    allowed = budget * pace
    outer = _outer(budget, pace)
    answer = _run(tmp_path, raw, mode, outer, name)
    assert answer is not None, (f"{name} {mode} was still running after {outer:.0f} s ({budget} s at pace "
                                f"{pace:.1f}): the request thread is stuck")
    assert not answer["outcome"].startswith("error:"), answer["outcome"]
    assert answer["wall"] < allowed, (f"{name} {mode} took {answer['wall']:.1f} s, past its {budget} s budget at pace "
                                      f"{pace:.1f}")
    return answer


# ---------------------------------------------------------------- 1. the mask guard: one pass, same verdicts

def test_the_mask_guard_still_catches_a_name_a_word_and_a_number():
    """The linear rewrite must refuse exactly what the old per-token regex searches refused.

    Every case below is one the old `re.search`-per-token loop raised on: a merchant/name word, a number, and a
    number that sits inside a decorated word of the view. This is red if the guard's checks are removed.
    """
    real = ["Zelle", "Grocery", "1,234.56", "05/03/2024"]
    clean = "L4 p1 y40: 1@40-80:Opening 2@95-135:balance 3@500-540:99.99"
    ai.assert_masked(clean, real)                                  # nothing readable leaked: no raise
    with pytest.raises(PermissionError):
        ai.assert_masked(clean + " 7@160-200:Grocery", real)        # a merchant word survived
    with pytest.raises(PermissionError):
        ai.assert_masked(clean + " 8@300-340:1,234.56", real)       # an amount survived, in its own chunk
    with pytest.raises(PermissionError):
        ai.assert_masked(clean + " 9@40-90:05/03/2024", real)       # a date survived
    with pytest.raises(PermissionError):
        ai.assert_masked("3@500-540:99.99 1,234.56", real)          # ...and inside a decorated word
    ai.assert_masked("12 34", ["1234"])                             # a token split across two chunks is not a match


def test_the_mask_guard_does_not_rescan_the_view_per_token(tmp_path):
    """42 KB, 426 words, 15,604 distinct letter runs, a 41,636-character view: 8.0 s a pass on 768794f, 40.9 s five."""
    answer = _one(tmp_path, letter_run_words_pdf(400), "ai_view", 20, "runs_400")
    assert answer["outcome"] == "ok", answer["outcome"]
    assert answer["cpu"] < 4.0, f"the parent spent {answer['cpu']:.2f} s of CPU on the mask guard"


def test_a_worst_case_ai_view_under_every_cap_answers_in_the_budget(tmp_path):
    """481 KB, 4,826 words (194 characters the longest), 187,204 letter runs, a 498,106-character view: every cap passes."""
    answer = _one(tmp_path, letter_run_words_pdf(4_800), "ai_view", 45, "runs_4800")
    assert answer["outcome"] == "ok", answer["outcome"]
    assert answer["cpu"] < 6.0, f"the parent spent {answer['cpu']:.2f} s of CPU on the mask guard"


def test_an_ai_view_over_the_ceiling_is_a_typed_refusal(tmp_path):
    """6,000 runs make a view of about 620,000 characters: past `ai.MAX_VIEW_CHARS` the file is refused, not screened."""
    answer = _one(tmp_path, letter_run_words_pdf(6_000), "ai_view", 30, "runs_6000")
    assert answer["outcome"] == "pdf_too_complex", answer["outcome"]
    assert ai.MAX_VIEW_CHARS < 620_000


# ---------------------------------------------------------------- 2. a drawn rule is not a word (7-word regression)

def test_a_statement_with_a_long_drawn_rule_still_parses(conn):
    """A 300-dot rule at 9 pt is one 300-character "word": 21ba046 parsed this statement as 3 rows, 768794f refused it."""
    st = parse_statement(conn, rule_statement(300), today=date(2026, 11, 24))
    assert [(r.date, r.amount) for r in st.rows] == [("2024-03-05", 10.0), ("2024-03-14", -50.0),
                                                     ("2024-03-20", 40.0)]
    assert str(st.opening) == "100.00" and str(st.closing) == "100.00"


def test_an_over_cap_word_of_letters_is_still_refused(conn):
    """The rule skip is only for rule characters: a 300-character word of letters still refuses the file."""
    raw = statement([("05/03/2024", "Coffee", "10.00", "", "90.00")], extra=[(40, 200, "A" * 300)])
    with pytest.raises(PdfRefused) as caught:
        parse_statement(conn, raw, today=date(2026, 11, 24))
    assert caught.value.code == "pdf_too_complex"
    with pytest.raises(words.TooComplex):
        words.read(long_word_pdf(1_000_000))


# ---------------------------------------------------------------- 3. layout.parse: the two super-linear loops

def test_parse_does_not_resort_row_pitch_on_every_line(tmp_path):
    """220 KB, 50 pages, 37,504 table lines: 48.2 s of parent CPU on 768794f, from a median() of a growing list."""
    answer = _one(tmp_path, irregular_pitch_statement(), "preview", 40, "pitch")
    assert answer["outcome"] == "no_balances", answer["outcome"]
    assert answer["cpu"] < 6.0, f"the parent spent {answer['cpu']:.2f} s of CPU on the parse"


def _money_line_pages(count: int = 20_000):
    """The pages a `gen2.py money <count>` file reads to: a header, one dated row, then `count` money words on it."""
    def w(text, x0, top, width=None):
        width = width if width is not None else max(1.0, 4.0 * len(text))
        return {"text": text, "x0": x0, "x1": x0 + width, "top": top, "bottom": top + 8.0}

    page = [w("Statement", 40, 20), w("period", 90, 20), w("01/03/2024", 130, 20), w("to", 190, 20),
            w("31/03/2024", 210, 20), w("Opening", 40, 32), w("balance", 80, 32), w("100.00", 130, 32),
            w("Date", 40, 44), w("Description", 120, 44), w("Debit", 300, 44), w("Credit", 380, 44),
            w("Balance", 460, 44), w("05/03/2024", 40, 56)]
    for i in range(count):
        page.append(w("1.00", 300 + i * 79.0 / count, 56, width=0.001))
    page.append(w("90.00", 460, 56))
    return [page], [(612.0, 792.0)]


def test_parse_does_not_scan_the_line_money_words_for_every_word(monkeypatch):
    """`gen2.py money`'s shape, scaled up: one row line of 20,000 money words, 6.9 s of parent CPU on 768794f.

    Built as words, not read from a PDF: at 19,500 words the read itself is past the guard child's clock, and the
    quadratic step under test is the parent's per-word identity scan over the line's own money words.

    Counted, not timed. On 768794f the per-word comprehension scanned the line's money groups until it met the word's
    own identity (`not any(w is x for _, _, g in money for x in g)`): short-circuiting, but still about n²/2 group
    visits across a row of n money words, so quadratic. `parse` builds `money_ids` once now: 20,003 visits, about one
    per money word. To count the
    visits, every group `merge_money` returns is wrapped in a list that adds its length on each iteration, and the
    parse must stay at 10 visits per word (c = 10 in c*n): room for a few more passes over the groups, and still
    three orders of magnitude below the regression. The wrapper raises once the budget is passed, so a regression
    fails in a fraction of a second instead of after the quadratic work. CPU time was the old bound; on a runner
    that shares the machine with two browser workers and three Chromes it measured the other work too (1.55 s and
    2.14 s in two Nightlies against 0.18 s here), and it read the same parse as a failure.
    """
    n = 20_000
    limit = 10 * n
    pages, sizes = _money_line_pages(n)
    visits = [0]
    real_merge_money = layout.merge_money

    class PastBudget(Exception):
        pass

    class CountingGroup(list):
        def __iter__(self):
            visits[0] += len(self)
            if visits[0] > limit:
                raise PastBudget(visits[0])
            return super().__iter__()

    def counting_merge_money(ws):
        return [(CountingGroup(grp), txt) for grp, txt in real_merge_money(ws)]

    monkeypatch.setattr(layout, "merge_money", counting_merge_money)
    try:
        parsed = layout.parse(pages, sizes)
    except PastBudget:
        pytest.fail(f"the parse iterated the line's money words past {limit} visits for {n} words")
    assert parsed is not None
    # The lower bound proves the dense row went through the counted groups: a refactor that skips the row or stops
    # calling merge_money would pass the upper bound with zero visits.
    assert n <= visits[0] <= limit, f"the parse iterated the line's money words {visits[0]} times for {n} words"


def test_the_running_median_answers_exactly_what_statistics_median_did():
    """`parse` branched on `median(row_pitch)`: the replacement must return the same float, not an estimate."""
    for values in ([1.0], [3.0, 7.0], [12.0, 4.0, 9.0], [0.5, 0.25, 8.0, 2.0], [float(i % 7) for i in range(500)]):
        running = layout.RunningMedian()
        for i, v in enumerate(values):
            running.add(v)
            assert len(running) == i + 1
            assert running.value() == statistics.median(values[:i + 1]), values[:i + 1]


# ---------------------------------------------------------------- 4. the equivalence pin

def test_a_realistic_statement_still_parses_exactly(conn):
    """1,200 rows over 41 pages, opening 100,000.00, closing 88,000.00: the corpus the round-3 dump compares to 768794f.

    Read under the production `guard.LIMITS` on purpose: a realistic statement must fit the budget on a loaded machine
    too. It costs about 2 s of CPU here; when the budget was a 10 s wall clock, a Nightly runner 3.3x slower than usual
    refused it (45902688036), so the budget is CPU time now (see `guard`).
    """
    raw = long_statement()
    st = parse_statement(conn, raw, today=date(2026, 11, 24))
    assert len(st.rows) == 1200
    assert (st.rows[0].date, st.rows[0].amount) == ("2024-03-01", 10.0)
    assert (st.rows[599].date, st.rows[599].amount) == ("2024-03-15", 10.0)
    assert (st.rows[-1].date, st.rows[-1].amount) == ("2024-03-30", 10.0)
    assert st.rows[0].description == "Payment 0001"
    assert str(st.opening) == "100000.00" and str(st.closing) == "88000.00"
    assert len(ai.outgoing(words.read(raw)[0])) == 5


def test_a_plain_statement_is_unchanged(conn):
    """The smallest statement the fixture builds: three rows, and the AI view still passes the guard."""
    st = parse_statement(conn, statement([("05/03/2024", "Coffee", "10.00", "", "90.00"),
                                          ("14/03/2024", "Salary", "", "50.00", "140.00"),
                                          ("20/03/2024", "Rent", "40.00", "", "100.00")]),
                         today=date(2026, 11, 24))
    assert [(r.date, r.amount) for r in st.rows] == [("2024-03-05", 10.0), ("2024-03-14", -50.0),
                                                     ("2024-03-20", 40.0)]


# ---------------------------------------------------------------- 5. a harness timeout reaps the read child

# The two regression shims: on this branch the read child joins the harness's own group (`_SAME_GROUP`), so the group
# kill in `_run` reaches it whether or not anything was written down. The fail-first run of these two tests (dece5ea,
# see the card) swaps the shims for that commit's record-a-pid design, which is what makes them fail there.
_REAPED_SHIM = _SAME_GROUP
_LATE_SHIM = _SAME_GROUP

_HANGING_CHILD = _CHILD_HEAD + _SAME_GROUP + _NOTE + r'''
guard.CHILD = "import sys, time\nsys.stdin.buffer.read()\ntime.sleep(600)\n"
guard.read(b"%PDF-1.7")         # blocks here: the read child sleeps far past any deadline set below
time.sleep(600)
'''

# Test (a): a whole read completes -- `guard.read` starts its child and reaps it -- and then the harness child hangs.
# The reader's number is in the sidecar, and it is dead by the time cleanup runs. Cleanup must never signal it.
_REAPED_THEN_HANG = _CHILD_HEAD + _REAPED_SHIM + _NOTE + r'''
raw = open(sys.argv[1], "rb").read()
parse_statement(None, raw, today=date(2026, 11, 24))
open(sys.argv[1] + ".read-done", "w", encoding="ascii").close()   # the read returned; the reader was reaped
time.sleep(600)
'''

# Test (b): the read starts a quarter second before the harness deadline, the window in which the old design had not
# recorded the child yet. `_LATE_SHIM` on dece5ea delays that record past the deadline; here the child is already in
# the harness's group, so nothing has to be written down for cleanup to reach it.
_LATE_START = _CHILD_HEAD + _LATE_SHIM + _NOTE + r'''
spawn_at = float(open(sys.argv[1] + ".spawn-at", encoding="ascii").read())
while time.time() < spawn_at:
    time.sleep(0.01)
guard.CHILD = "import sys, time\nsys.stdin.buffer.read()\ntime.sleep(600)\n"
guard.read(b"%PDF-1.7")         # the read child starts just before the deadline, then both wait
time.sleep(600)
'''


@pytest.mark.skipif(os.name != "posix", reason="process groups and os.kill are POSIX")
def test_a_harness_timeout_does_not_leave_the_read_child_running(tmp_path, monkeypatch):
    """L3: the harness killed its own session, but the guard's read child is a session of its own and ran on.

    It outlived the test for up to its 120 s CPU budget / 360 s wall clock, holding a read slot and up to 786 MB. The
    read child now stays in the group this `_run` call created, and a timeout kills that group before reaping it. The
    deadline is a multiple of one cheap round trip measured here, so the read child has started before it fires, on a
    slow runner as well.
    """
    baseline = _run(tmp_path, statement([("05/03/2024", "Coffee", "10.00", "", "90.00")]), "ai_view", PACE_DEADLINE,
                    "baseline")
    assert baseline is not None and baseline["outcome"] == "ok", baseline
    monkeypatch.setattr(sys.modules[__name__], "_CHILD", _HANGING_CHILD)
    deadline = max(3.0, 5 * baseline["wall"])
    assert _run(tmp_path, b"%PDF-1.7", "preview", deadline, "hang") is None, "the harness child did not hang"
    started = _reader_pids(tmp_path / "hang.pdf")
    assert len(started) == 1, f"the harness child never started the guard's read child: {started}"
    strays = [pid for pid in started if not _gone(pid)]
    assert strays == [], f"the harness timeout left read child(s) {strays} running"


@pytest.mark.skipif(os.name != "posix", reason="process groups and os.kill are POSIX")
def test_a_reader_reaped_before_a_timeout_is_never_signalled(tmp_path, monkeypatch):
    """A recorded pid is history, not ownership: the old cleanup killpg'd every number in its file at a timeout, and
    by then this reader had been reaped by `guard.read`, so the number could belong to anything.

    Here the read completes (the reader is reaped: checked), the harness child then hangs, and cleanup runs. No
    `os.killpg`/`os.kill` from this process may carry the dead reader's number.
    """
    monkeypatch.setattr(sys.modules[__name__], "_CHILD", _REAPED_THEN_HANG)
    signalled: list[int] = []
    real_killpg, real_kill = os.killpg, os.kill

    def killpg(pgid, sig):
        signalled.append(pgid)
        return real_killpg(pgid, sig)

    def kill(pid, sig):
        if sig:                                    # signal 0 is the liveness probe in `_gone`, not a signal
            signalled.append(pid)
        return real_kill(pid, sig)

    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr(os, "kill", kill)
    small = statement([("05/03/2024", "Coffee", "10.00", "", "90.00")])
    assert _run(tmp_path, small, "preview", 8.0, "reaped") is None, "the harness child did not hang"
    pids = _reader_pids(tmp_path / "reaped.pdf")
    assert len(pids) == 1, f"the harness child never started the guard's read child: {pids}"
    stale = pids[0]
    assert (tmp_path / "reaped.pdf.read-done").exists(), \
        "the read never returned before the timeout: this proves nothing"
    assert _gone(stale), f"reader {stale} is still running"
    assert stale not in signalled, f"cleanup signalled the reaped reader's pid {stale} (signalled: {signalled})"


@pytest.mark.skipif(os.name != "posix", reason="process groups and os.kill are POSIX")
def test_a_harness_timeout_reaps_a_reader_started_just_before_it_fires(tmp_path, monkeypatch):
    """The window the old design missed: a timeout that lands after the read child starts and before its record lands.

    The child waits until a quarter second before the deadline, then starts a read that never answers. On the old
    harness the record was written after a delay, so cleanup found nothing and the reader ran on; here the reader is
    already in the harness's group, and the group kill ends it.
    """
    monkeypatch.setattr(sys.modules[__name__], "_CHILD", _LATE_START)
    deadline = 6.0
    (tmp_path / "late.pdf.spawn-at").write_text(f"{time.time() + deadline - 0.25:.3f}", encoding="ascii")
    assert _run(tmp_path, b"%PDF-1.7", "preview", deadline, "late") is None, "the harness child did not hang"
    pids = _reader_pids(tmp_path / "late.pdf")
    assert len(pids) == 1, f"the harness child never started the guard's read child: {pids}"
    assert _gone(pids[0]), f"the harness timeout left read child {pids[0]} running"


def test_the_harness_deadline_has_a_fixed_outer_cap():
    """`2 x budget x pace` grew with the pace read: one slow baseline stretched every later deadline without bound,
    so a stuck read ran until the CI job's timeout. The cap is fixed, and only ever lowers the deadline."""
    assert _outer(20, 1.5) == 60.0
    assert _outer(45, 10.0) == OUTER_CAP
    assert _outer(45, 1e6) == OUTER_CAP
