"""The PDF read's resource limits and malformed-file refusals (0.5, PR #28 review).

Every file here is synthetic, built by tests/pdf_fixtures.py. The refusals are the product's own
(`PdfRefused`) and every limit is checked at the seam the web routes call (parse_statement / ai_outgoing),
not only in the guard.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import math
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import date
from pathlib import Path

import pytest

import hermes_finance
from hermes_finance.pdfimport import (PdfRefused, ai, ai_outgoing, guard, layout, parse_statement, templates,
                                      words)

from pdf_fixtures import (deep_page_tree, double_flate_pdf, infinite_mediabox_statement, infinite_position_statement,
                          long_word_pdf, many_pages_pdf, one_line_words, rotate_string_page, statement)

GOOD = [("05/03/2024", "Coffee", "10.00", "", "90.00"),
        ("14/03/2024", "Salary", "", "50.00", "140.00"),
        ("20/03/2024", "Rent", "40.00", "", "100.00")]
NAME_IS_A_LIST_WORD = [("05/03/2024", "Money New", "10.00", "", "90.00"),
                       ("14/03/2024", "March", "", "50.00", "140.00"),
                       ("20/03/2024", "Rent", "40.00", "", "100.00")]
CFG = {"header_words": ["date", "description", "debit", "credit", "balance"],
       "columns": [{"role": "date", "x0": 40, "x1": 70}, {"role": "desc", "x0": 120, "x1": 200},
                   {"role": "debit", "x0": 300, "x1": 330}, {"role": "credit", "x0": 380, "x1": 410},
                   {"role": "balance", "x0": 460, "x1": 495}]}


def refused(conn, raw, code, **kw):
    with pytest.raises(PdfRefused) as caught:
        parse_statement(conn, raw, today=date(2026, 9, 28), **kw)
    assert caught.value.code == code, caught.value.code
    assert caught.value.message
    return caught.value


# ---------------------------------------------------------------- 1. the caps

def _within(fn, bound: float):
    """(wall seconds, the exception `fn` raised or None), with `fn` run on a daemon thread joined for `bound` seconds.

    An in-process read cannot be killed, so a guard that never returns would hang the suite; this fails the test
    instead ("still waiting at N s"). Only for calls that touch no SQLite connection (a connection is per-thread).
    """
    box: dict = {}

    def run():
        started = time.monotonic()
        try:
            fn()
        except BaseException as exc:        # noqa: BLE001 - handed back to the test, which asserts on it
            box["exc"] = exc
        box["wall"] = time.monotonic() - started

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(bound)
    assert not worker.is_alive(), f"still waiting at {bound:.0f} s: the read never returned"
    return box["wall"], box.get("exc")


def _overhead() -> float:
    """Wall seconds of one guarded read of a one-page statement, measured now: the child's start, its imports, one
    page. A bound built on it moves with the machine's load (a starved runner is slow at this too). The read is
    itself bounded, at twice the guard's clock: a guard that never returns fails here rather than hanging."""
    wall, exc = _within(lambda: guard.read(statement(GOOD)), 2 * guard.wall_clock(guard.LIMITS))
    assert exc is None, repr(exc)
    return wall


def _child_answers(monkeypatch) -> list:
    """Every answer the guard's child wrote itself (its JSON), in order. A read the parent killed (clock, CPU budget,
    memory, reply cap) never reaches `_answer`, so it adds nothing here."""
    seen: list = []
    real = guard._answer

    def spy(out):
        with contextlib.suppress(ValueError, TypeError):
            seen.append(json.loads(out))
        return real(out)

    monkeypatch.setattr(guard, "_answer", spy)
    return seen


def test_a_statement_over_the_page_cap_is_refused_before_any_page_is_read(monkeypatch):
    """12,000 pages in 1.2 MB: refused on the page count, not after walking (and keeping) every page.

    The old read walked all 12,000 pages (10.2 s / 1.28 GB), so it ended on one of the guard's kills, never on the
    child's own answer: that answer is the proof, on any machine. The time is bounded by the guard's deadline plus a
    one-page read measured just before, not by an absolute number (a Nightly runner 3.3x slower than usual took 5.56 s
    here against the old `< 5`); a read still running well past both is a guard that never returns.
    """
    overhead = _overhead()
    answers = _child_answers(monkeypatch)
    raw = many_pages_pdf(12_000)
    deadline = guard.wall_clock(guard.LIMITS)
    wall, exc = _within(lambda: parse_statement(None, raw, today=date(2026, 9, 28)), 2 * deadline + overhead)
    assert isinstance(exc, PdfRefused) and exc.code == "pdf_too_complex", repr(exc)
    assert answers == [{"refused": "pdf_too_complex"}], answers    # the child's own page count, not a kill
    assert wall < deadline + overhead, f"{wall:.1f} s: past the guard's {deadline:.0f} s clock + {overhead:.1f} s"


def test_the_page_cap_is_read_from_the_limits_and_checked_before_extraction():
    raw = many_pages_pdf(200)
    with pytest.raises(words.TooComplex):
        words.read(raw, max_pages=10)              # 200 pages is fine by default, 10 is the limit here


def test_the_word_cap_is_refused():
    with pytest.raises(words.TooComplex):
        words.read(statement(GOOD), max_words=5)   # a normal statement has more than five words


def test_a_slow_pdf_is_stopped_by_the_wall_clock_limit():
    """64 MB of NULs through two Flate layers took 3.9 s / 1.0 GB in the review's probe and 10.9 s here for 32 MB."""
    raw = double_flate_pdf(32 * 1024 * 1024)
    limits = dataclasses.replace(guard.LIMITS, seconds=0.5, memory_mb=2048)
    started = time.monotonic()
    with pytest.raises(words.TooComplex):
        guard.read(raw, limits=limits)
    assert time.monotonic() - started < 5


def test_a_flate_bomb_is_stopped_by_the_memory_limit():
    """The same 247-byte file peaks at 170 MB on the old read; this guard kills it at 48 MB."""
    raw = double_flate_pdf(64 * 1024 * 1024)
    limits = dataclasses.replace(guard.LIMITS, seconds=30.0, memory_mb=48)
    started = time.monotonic()
    with pytest.raises(words.TooComplex):
        guard.read(raw, limits=limits)
    assert time.monotonic() - started < 15


def test_a_limit_hit_through_parse_statement_is_a_refusal_not_a_crash(conn, monkeypatch):
    monkeypatch.setattr(guard, "LIMITS", dataclasses.replace(guard.LIMITS, seconds=1.0, memory_mb=2048))
    refused(conn, double_flate_pdf(32 * 1024 * 1024), "pdf_too_complex")


def test_the_default_page_cap_is_the_documented_number():
    assert (guard.LIMITS.pages, guard.LIMITS.words) == (50, 40_000)
    assert words.MAX_PAGES == guard.LIMITS.pages and words.MAX_WORDS == guard.LIMITS.words


def test_a_normal_statement_still_parses_exactly_as_before(conn):
    st = parse_statement(conn, statement(GOOD), today=date(2026, 9, 28))
    assert [(r.date, r.amount) for r in st.rows] == [("2024-03-05", 10.0), ("2024-03-14", -50.0),
                                                     ("2024-03-20", 40.0)]
    assert str(st.opening) == "100.00" and str(st.closing) == "100.00"


# ---------------------------------------------------------------- 2. malformed PDFs

@pytest.mark.parametrize("build", [deep_page_tree, rotate_string_page, infinite_mediabox_statement],
                         ids=["deep_page_tree", "rotate_string_page", "infinite_mediabox"])
def test_a_malformed_pdf_is_pdf_unreadable_not_a_500(conn, build):
    refused(conn, build(), "pdf_unreadable")


def test_an_infinite_text_position_is_dropped_not_rounded():
    pages, sizes = words.read(infinite_position_statement())
    coords = [v for page in pages for w in page for v in (w["x0"], w["x1"], w["top"], w["bottom"])]
    assert coords and all(math.isfinite(v) for v in coords)


def test_ai_outgoing_survives_an_infinite_position():
    """ai.word_view round()s every position; a non-finite one used to be a 500 on the ai_view route."""
    assert isinstance(ai_outgoing(infinite_position_statement()), list)


def test_the_read_logs_the_exception_type_only(conn, caplog):
    raw = rotate_string_page()
    with caplog.at_level(logging.WARNING, logger="hermes_finance.pdfimport.words"):
        refused(conn, raw, "pdf_unreadable")
    logged = " ".join(record.getMessage() for record in caplog.records)
    assert "TypeError" in logged                  # the type, for the operator
    assert "not all arguments" not in logged      # ...never the exception's message (it can carry PDF bytes)
    assert "ninety" not in logged and "MediaBox" not in logged


def test_a_broken_producer_is_empty_not_an_exception():
    assert words.producer(rotate_string_page()) == ""


# ---------------------------------------------------------------- 3. client regex patterns

def test_a_catastrophic_client_pattern_is_refused():
    with pytest.raises(ValueError, match="plain text"):
        templates.clean_config({**CFG, "skip_pattern": r"^(\s*\S*)*Z$"})


def test_a_catastrophic_taught_pattern_is_refused_before_it_is_saved(conn):
    fingerprint = {"header_roles": ["date"], "header_words": ["date"], "page_w": 612, "page_h": 792,
                   "top_shape": []}
    with pytest.raises(ValueError, match="plain text"):
        templates.save(conn, fingerprint, {**CFG, "table_start_pattern": r"^(\s*\S*)*Z$"}, "user")
    assert conn.execute("SELECT COUNT(*) FROM pdf_templates").fetchone()[0] == 0


def test_a_list_word_outside_the_header_and_balance_lines_is_masked():
    """A merchant or person called "Money" or "New" is masked; the same word in the header or a balance line is kept,
    because there it is the statement's own vocabulary and the columns need it."""
    header = [("Date", 40), ("Description", 120), ("Debit", 300), ("Credit", 400), ("Balance", 500)]
    pages = [[{"text": t, "x0": x, "x1": x + 50, "top": 10, "bottom": 20} for t, x in header]
             + [{"text": "Opening", "x0": 40, "x1": 90, "top": 30, "bottom": 40},
                {"text": "balance", "x0": 95, "x1": 140, "top": 30, "bottom": 40},
                {"text": "100.00", "x0": 500, "x1": 540, "top": 30, "bottom": 40}]
             + [{"text": "Money", "x0": 120, "x1": 170, "top": 60, "bottom": 70},
                {"text": "New", "x0": 120, "x1": 150, "top": 80, "bottom": 90},
                {"text": "10.00", "x0": 300, "x1": 340, "top": 60, "bottom": 70},
                {"text": "20.00", "x0": 300, "x1": 340, "top": 80, "bottom": 90},
                {"text": "30.00", "x0": 300, "x1": 340, "top": 100, "bottom": 110}]]
    view, _gid = ai.word_view(pages)
    assert "Money" not in view and "New" not in view
    assert "Date" in view and "Opening" in view and "balance" in view


def test_indic_vowel_signs_are_masked_with_their_letters():
    masked = words.mask_text("मार्च", keep=False)
    assert masked.isascii() and len(masked) == 5        # 3 letters + 2 combining marks, every one masked


def test_masked_ai_view_of_a_name_that_is_a_list_word_passes_the_guard():
    pages, _sizes = words.read(statement(NAME_IS_A_LIST_WORD))
    assert ai.outgoing(pages)   # the first view survived the mask guard: nothing readable is left in it


@pytest.mark.parametrize("pattern,line", [(r"^transactions$", "Transactions"), (r"^0\.00$", "0.00"),
                                          ("total", "Subtotal 12.00"), (r"closing balance", "Closing balance 1.00")])
def test_plain_text_patterns_are_still_accepted(pattern, line):
    import re
    cleaned = templates.clean_config({**CFG, "skip_pattern": pattern})["skip_pattern"]
    assert re.search(cleaned, line, re.I)


def test_a_saved_pattern_from_before_the_grammar_is_ignored(conn):
    """A template row taught by the old code can hold a backtracking pattern; it is skipped on find and load."""
    pages, sizes = words.read(statement(GOOD))
    fp = templates.fingerprint(pages, sizes, "")
    legacy = {**CFG, "skip_pattern": r"^(\s*\S*)*Z$"}
    conn.execute("INSERT INTO pdf_templates (id, layout_id, fingerprint, config, source, created_at) "
                 "VALUES (?, ?, ?, ?, ?, ?)",
                 ("legacy", templates.layout_id(fp), json.dumps(fp), json.dumps(legacy), "user", "2024-01-01T00:00:00Z"))
    assert templates.find(conn, fp) is None
    assert templates.load(conn, "legacy") is None


def test_a_taught_plain_pattern_still_starts_the_table(conn):
    """The teach-once fixture's own pattern keeps working through the validator and the parser."""
    assert templates.clean_config({**CFG, "table_start_pattern": r"^transactions$"})["table_start_pattern"] \
        == r"^transactions$"


# ---------------------------------------------------------------- 4. parent-side work on what the child returns

_PREVIEW_CHILD = r'''
import json, sys, time
from datetime import date
from hermes_finance.pdfimport import PdfRefused, ai_outgoing, parse_statement

raw = open(sys.argv[1], "rb").read()
started, cpu = time.monotonic(), time.process_time()
try:
    if sys.argv[2] == "preview":
        parse_statement(None, raw, today=date(2026, 11, 24))
    else:
        ai_outgoing(raw)
    outcome = "ok"
except PdfRefused as exc:
    outcome = exc.code
except Exception as exc:            # noqa: BLE001 - the test must see it, and it must not look like a refusal
    outcome = "error:" + type(exc).__name__
print(json.dumps({"outcome": outcome, "wall": time.monotonic() - started,
                  "cpu": time.process_time() - cpu}))
'''

_SRC = str(Path(hermes_finance.__file__).resolve().parent.parent)


def _in_child(tmp_path, script: str, raw: bytes, name: str, deadline: float, *args: str) -> dict | None:
    """`script`'s last stdout line as JSON, run over `raw` in a killable child process, or None at `deadline`.

    The parent-side parse is what the review froze the server with. It holds the GIL, so a storm-watch thread inside
    the same process never gets scheduled to time it out; a child process can be killed, so a regression fails the
    test in `deadline` seconds instead of hanging the suite. `script` gets `raw`'s path and `args` as its argv.
    """
    pdf = tmp_path / f"{name}.pdf"
    pdf.write_bytes(raw)
    path = tmp_path / f"{name}_child.py"
    path.write_text(script)
    env = {"PYTHONPATH": _SRC, "PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)}
    kwargs = {"start_new_session": True} if os.name == "posix" else {}
    proc = subprocess.Popen([sys.executable, str(path), str(pdf), *args], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env, **kwargs)
    try:
        out, err = proc.communicate(timeout=deadline)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
        proc.communicate()
        return None
    if proc.returncode != 0:
        pytest.fail(f"the {name} child failed: {err.decode()[-800:]}")
    return json.loads(out.decode().strip().splitlines()[-1])


_FREEZE_CASES = {"paren_1000000": lambda: long_word_pdf(1_000_000),
                 "line_paren_2000": lambda: one_line_words(2_000, "("),
                 "one_line_20k": lambda: one_line_words(20_000)}


@pytest.mark.parametrize("mode", ["preview", "ai_view"])
@pytest.mark.parametrize("name", ["paren_1000000", "line_paren_2000", "one_line_20k"])
def test_a_guard_approved_read_cannot_freeze_the_parent(tmp_path, name, mode):
    """The child's caps bound the read; the parent's work on the words it returns used to have no bound at all.

    Measured on 21ba046: the 1,000,000-character word never answered (about 37 minutes extrapolated), the 2,000-word
    "(" line took 25.2 s and 20,000 words on one line took 123 s, each holding the GIL so the server stopped answering.
    The files are built per call: fpdf stamps /CreationDate with the current second, so a PDF built at collection time
    gives a different test id (and a different id on every xdist worker).
    """
    raw = _FREEZE_CASES[name]()
    # The child's read may hold its read slot up to the guard's wall clock on a loaded machine, so the deadline is
    # that clock plus slack. What this test bounds is the parent's own work, and that is measured in CPU: the preview
    # child's `process_time` is this process's own (a waited-for child is counted separately), so a slow machine
    # stretches wall time, not this number.
    deadline = guard.wall_clock(guard.LIMITS) + 20
    answer = _in_child(tmp_path, _PREVIEW_CHILD, raw, mode, deadline, mode)
    assert answer is not None, f"{mode} was still running after {deadline:.0f} s: the request thread is frozen"
    wall, outcome, cpu = answer["wall"], answer["outcome"], answer["cpu"]
    # These files are not statements, so a typed refusal is a correct answer (a bomb is refused, a headerless page
    # says no_header); what must never happen is an error, a freeze, or a request that takes longer than the budget.
    assert outcome in ("ok", "pdf_too_complex", "no_header"), outcome
    assert cpu < 5, f"{mode} spent {cpu:.1f} s of the parent's CPU ({wall:.1f} s on the clock)"


def test_role_of_is_linear_on_an_unclosed_parenthesis_run():
    """`\\(.*?\\)` scanned to the end of the phrase from every position: 40,000 "(" cost 3.64 s here and held the GIL."""
    started = time.monotonic()
    assert layout.role_of("(" * 40_000) is None
    assert time.monotonic() - started < 0.5


def test_a_line_over_the_header_word_cap_is_rejected_before_the_phrase_scan(monkeypatch):
    """`_phrases` re-runs role_of on the growing phrase for every word; a 20,000-word line must never reach it."""
    line = words.Line(0, [words.Word("x", 0.0, 1.0, 10.0, 20.0, 0, i) for i in range(15)])
    monkeypatch.setattr(layout, "_phrases", lambda ln: pytest.fail("_phrases ran on a 15-word line"))
    assert layout.header_columns(line) is None


def test_a_header_phrase_is_matched_on_a_bounded_prefix(monkeypatch):
    """Joining the whole growing phrase for every word was O(words x phrase); role_of reads at most 200 characters."""
    seen: list[str] = []
    real = layout.role_of
    monkeypatch.setattr(layout, "role_of", lambda phrase: seen.append(phrase) or real(phrase))
    line = words.Line(0, [words.Word("(" * 200, 0.0, 1.0, 10.0, 20.0, 0, i) for i in range(14)])
    assert layout._phrases(line)                                   # the words merge into one phrase
    assert seen and max(len(p) for p in seen) <= 200


def test_build_lines_keeps_a_running_mean_not_a_recomputed_one():
    """The mean of the line was recomputed for every word (O(words^2)); it runs on every parse and every AI try.

    CPU, not wall: 0.01 s here and 0.413 s on a CI runner for the same build, so wall time on a loaded runner is the
    runner's load, not this loop (same reason the round-3 money-words test bounds `process_time`).
    """
    page = [{"text": "a", "x0": float(i), "x1": float(i) + 1.0, "top": 10.0, "bottom": 20.0} for i in range(20_000)]
    started = time.process_time()
    lines = words.build_lines([page])
    assert len(lines) == 1 and len(lines[0].words) == 20_000
    assert time.process_time() - started < 1.0


def test_a_million_character_word_is_refused_by_the_child_read():
    """The caps counted words, never characters: this is a 1.1 KB file with one 1,000,000-character word."""
    started = time.monotonic()
    with pytest.raises(words.TooComplex):
        words.read(long_word_pdf(1_000_000))
    assert time.monotonic() - started < 5


def test_the_word_character_cap_is_a_read_argument():
    with pytest.raises(words.TooComplex):
        words.read(long_word_pdf(1_000, glyphs=1), max_word_chars=200)


def test_the_total_character_cap_is_a_read_argument():
    with pytest.raises(words.TooComplex):
        words.read(statement(GOOD), max_chars=50)


def test_the_default_character_caps_are_the_documented_numbers():
    assert (words.MAX_WORD_CHARS, words.MAX_CHARS) == (200, 2_000_000)


# ---------------------------------------------------------------- 5. the review's two small Lows (L1, L2)

def test_non_posix_reads_warn_once_about_the_missing_memory_ceiling(monkeypatch, caplog):
    """L2: on a platform without the RSS sampler nothing enforced the ceiling and nothing said so."""
    monkeypatch.setattr(guard, "_has_memory_sampler", lambda: False)
    monkeypatch.setattr(guard, "_warned_no_ceiling", False)
    with caplog.at_level(logging.WARNING, logger="hermes_finance.pdfimport.guard"):
        guard._warn_without_ceiling()
        guard._warn_without_ceiling()
        guard._warn_without_ceiling()
    assert len([r for r in caplog.records if "memory ceiling" in r.getMessage()]) == 1
    assert guard._warned_no_ceiling is True


def test_only_a_few_guard_children_run_at_once(monkeypatch):
    """L1: six uploads started six children at ~340 MB each; a read holds one of SLOTS slots."""
    live = 0
    peak = 0
    lock = threading.Lock()

    def fake_read_now(raw, password, limits):
        nonlocal live, peak
        with lock:
            live += 1
            peak = max(peak, live)
        time.sleep(0.2)
        with lock:
            live -= 1
        raise words.WordReadError()

    monkeypatch.setattr(guard, "_read_now", fake_read_now)
    errors: list[BaseException] = []

    def worker():
        try:
            guard.read(b"%PDF-1.7")
        except words.WordReadError:
            pass
        except BaseException as exc:        # noqa: BLE001 - a slot bug fails the test instead of a dead thread
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not errors, errors
    assert not any(t.is_alive() for t in threads)
    assert guard.SLOTS == 2
    assert peak == guard.SLOTS


# ---------------------------------------------------------------- 6. L3: the child's reply is read in chunks and
# killed at its process group once it passes MAX_OUT (round 6)

_OVERSIZED_REPLY_CHILD = r'''
import os, sys, time
sys.stdin.buffer.read()                      # the writer thread delivers the request; this stub ignores it
log = os.environ["GUARD_STUB_LOG"]
chunk = b"x" * 65536
sent = 0
with open(log, "a", encoding="ascii") as fh:
    while sent < 96 * 1024 * 1024:           # 1.5 x MAX_OUT
        try:
            os.write(1, chunk)
        except OSError:
            break                            # the parent killed us: that is what this test is about
        sent += len(chunk)
        if sent % (1024 * 1024) == 0:
            fh.write("x")
            fh.flush()
time.sleep(60)                               # hold the pipe open: the old read would wait for the clock
'''

_FOREVER_REPLY_CHILD = r'''
import os, subprocess, sys, time
sys.stdin.buffer.read()
helper = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"])
with open(os.environ["GUARD_STUB_PIDS"], "w", encoding="ascii") as fh:
    fh.write(f"{os.getpid()} {helper.pid}")
chunk = b"x" * 65536
while True:
    try:
        os.write(1, chunk)
    except OSError:
        break
    time.sleep(0.005)                        # ~13 MB/s: 3 s at the old read is ~40 MB buffered, not a GB
'''

_ECHO_LENGTH_CHILD = r'''
import json, sys
body = sys.stdin.buffer.read()
sys.stdout.write(json.dumps({"pages": [], "sizes": [], "producer": str(len(body))}))
sys.stdout.flush()
'''

_TAIL_REPLY_CHILD = r'''
import os, sys, time
sys.stdin.buffer.read()
view = memoryview(b"x" * (1024 * 1024 + 100))    # just past MAX_OUT, then silence: no EOF, no further byte
while view:
    view = view[os.write(1, view):]
time.sleep(60)                                   # hold the pipe open: only the cap can end this read
'''


def test_an_oversized_reply_is_killed_while_it_is_read(monkeypatch, tmp_path):
    """L3: `MAX_OUT` was checked only after `communicate()` had buffered the whole reply, so the child's own RSS was
    the only ceiling during the read. 96 MiB (1.5x MAX_OUT) is now refused in well under the clock, and the child
    never finishes writing: the parent stops it at the cap, not after the whole answer is in memory."""
    log = tmp_path / "oversized.log"
    monkeypatch.setenv("GUARD_STUB_LOG", str(log))
    monkeypatch.setattr(guard, "CHILD", _OVERSIZED_REPLY_CHILD)
    started = time.monotonic()
    with pytest.raises(words.TooComplex):
        guard.read(b"%PDF-1.7", limits=dataclasses.replace(guard.LIMITS, seconds=8.0))
    elapsed = time.monotonic() - started
    assert elapsed < 4.0, f"the read waited {elapsed:.1f} s for a reply it should have killed at MAX_OUT"
    written = len(log.read_text(encoding="ascii")) if log.exists() else 0
    assert written < 96, f"the child wrote the whole 96 MiB ({written} MiB) before it was stopped"


@pytest.mark.skipif(os.name != "posix", reason="process-group kill and os.kill are POSIX")
def test_a_child_that_writes_forever_leaves_nothing_behind(monkeypatch, tmp_path):
    """The card's L3 test: a stub that writes forever is refused with the typed error and no child is left behind.

    MAX_OUT is 1 MiB here so the kill is quick; the stub also starts a helper in the same process group, which the
    group kill has to take down with it. On the old read this ran to the whole 3 s clock (~40 MB buffered).
    """
    pids = tmp_path / "pids"
    monkeypatch.setenv("GUARD_STUB_PIDS", str(pids))
    monkeypatch.setattr(guard, "CHILD", _FOREVER_REPLY_CHILD)
    monkeypatch.setattr(guard, "MAX_OUT", 1 << 20)
    started = time.monotonic()
    with pytest.raises(words.TooComplex):
        guard.read(b"%PDF-1.7", limits=dataclasses.replace(guard.LIMITS, seconds=8.0))
    elapsed = time.monotonic() - started
    assert elapsed < 4.0, f"the read ran for {elapsed:.1f} s: it waited for the clock, not for MAX_OUT"
    assert pids.exists(), "the stub child never started"
    child, helper = (int(p) for p in pids.read_text(encoding="ascii").split())
    assert _gone(child) and _gone(helper), (child, helper)


def test_a_reply_that_passes_the_cap_and_goes_quiet_is_killed_at_the_cap(monkeypatch):
    """The cap is enforced on the bytes read, not on the chunks: a child that writes MAX_OUT + 100 bytes and then
    holds the pipe open without a further byte, or an EOF, must be killed when the cap is passed. A reader that
    waits for a full 64 KiB block would sit here until the clock instead (4 s here, vs the 8 s clock)."""
    monkeypatch.setattr(guard, "CHILD", _TAIL_REPLY_CHILD)
    monkeypatch.setattr(guard, "MAX_OUT", 1 << 20)
    started = time.monotonic()
    with pytest.raises(words.TooComplex):
        guard.read(b"%PDF-1.7", limits=dataclasses.replace(guard.LIMITS, seconds=8.0))
    elapsed = time.monotonic() - started
    assert elapsed < 4.0, f"the read ran for {elapsed:.1f} s: it waited on a full chunk or the clock, not on the cap"


def _gone(pid: int) -> bool:
    """Whether `pid` is gone, polling briefly: a killed grandchild can still be a zombie when it is reparented."""
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        time.sleep(0.02)
    return False


def test_a_ten_megabyte_request_reaches_the_child(monkeypatch):
    """The request can be ~13 MB, so the chunked read needs its writer thread: the body goes out while the reply is
    read, and the child sees every byte instead of both sides deadlocking on full pipes."""
    monkeypatch.setattr(guard, "CHILD", _ECHO_LENGTH_CHILD)
    raw = b"x" * (10 * 1024 * 1024)
    pages, sizes, producer = guard.read(raw, limits=dataclasses.replace(guard.LIMITS, seconds=30.0))
    assert (pages, sizes) == ([], [])
    assert int(producer) > 13_000_000            # base64 of 10 MiB is 13,981,016 bytes, plus the JSON around it


def test_the_mask_guard_still_covers_a_name_on_an_opening_balance_line():
    """The fix round dropped header and balance lines from the guard's word list whole, so it went blind there.

    The view keeps only the generic lexicon on those lines, so that is all the guard may exempt; a merchant name or
    a number printed on the same line is still checked.
    """
    cells = [("Opening", 40), ("balance", 95), ("Zelle", 160), ("100.00", 500)]
    pages = [[{"text": t, "x0": x, "x1": x + 40, "top": 30, "bottom": 40} for t, x in cells]]
    sensitive = ai._sensitive_words(pages)
    assert "Zelle" in sensitive and "100.00" in sensitive
    assert "Opening" not in sensitive and "balance" not in sensitive
    with pytest.raises(PermissionError):
        ai.assert_masked("y30: 1@40-80:Opening 2@95-135:balance 3@160-200:Zelle 4@500-540:99.99", sensitive)


@pytest.mark.parametrize("pattern", [r"\d", r"\w", r"\S", r"^opening\sbalance$"])
def test_a_backslash_before_a_letter_is_refused(pattern):
    """`\\d` used to become the literal letter "d": the pattern silently meant something the caller never asked for."""
    with pytest.raises(ValueError, match="plain text"):
        templates.clean_config({**CFG, "skip_pattern": pattern})


def test_an_escaped_punctuation_character_is_still_plain_text():
    for pattern, line in ((r"total\ \(net\)", "Total (net)"), (r"1\+1", "1+1"), (r"a\.b", "a.b")):
        cleaned = templates.clean_config({**CFG, "skip_pattern": pattern})["skip_pattern"]
        assert re.search(cleaned, line, re.I), pattern


# ---------------------------------------------------------------- 7. the time limit is CPU time, with a wall clock
# behind it (Nightly 45902688036: a runner 3.3x slower than usual refused a realistic statement on a 10 s wall clock)

_CHILD_CALL = "guard._child(int(sys.argv[4]), int(sys.argv[5]))\n"


def _child_with(body: str) -> str:
    """The real CHILD (its rlimits and its alarm, set exactly as for a read) with `guard._child` swapped for `body`."""
    assert guard.CHILD.endswith(_CHILD_CALL)
    return guard.CHILD[: -len(_CHILD_CALL)] + body


def test_the_time_limit_is_ten_cpu_seconds_with_a_thirty_second_wall_clock(monkeypatch):
    assert guard.LIMITS.seconds == 10.0
    if os.name == "posix":
        assert guard.wall_clock(guard.LIMITS) == 30.0
    monkeypatch.setattr(guard, "_has_cpu_limit", lambda: False)     # Windows: no RLIMIT_CPU, so the old wall clock
    assert guard.wall_clock(guard.LIMITS) == 10.0


@pytest.mark.skipif(os.name != "posix", reason="RLIMIT_CPU / RLIMIT_CORE are POSIX")
def test_the_child_holds_itself_to_the_cpu_budget_and_writes_no_core_file(monkeypatch):
    """The budget is the child's own RLIMIT_CPU, set before pdfplumber is imported. SIGXCPU, its normal end on macOS,
    dumps core by default, and a core of this process holds the statement: RLIMIT_CORE is 0."""
    monkeypatch.setattr(guard, "CHILD", _child_with(
        "import json, resource\n"
        "sys.stdin.buffer.read()\n"
        "limits = [resource.getrlimit(resource.RLIMIT_CORE), resource.getrlimit(resource.RLIMIT_CPU)]\n"
        "sys.stdout.write(json.dumps({'pages': [], 'sizes': [], 'producer': json.dumps(limits)}))\n"))
    _pages, _sizes, producer = guard.read(b"%PDF-1.7")
    assert json.loads(producer) == [[0, 0], [10, 10]]


_NO_CPU_BUDGET_CHILD = r'''
import json, resource, sys
from datetime import date
from hermes_finance.pdfimport import PdfRefused, guard, parse_statement

# The read asks for 10 CPU seconds; this process's hard limit is 5, and the read's child inherits it, so the child's
# own setrlimit(RLIMIT_CPU, (10, 10)) raises ValueError -- as it does on a host (a container, a sandbox) whose hard
# RLIMIT_CPU is already below the read's budget. The read must answer a refusal, not read the file unbounded.
resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
guard.LIMITS = guard.Limits(seconds=10.0)
raw = open(sys.argv[1], "rb").read()
try:
    parse_statement(None, raw, today=date(2026, 9, 28))
    outcome = "ok"
except PdfRefused as exc:
    outcome = exc.code
except Exception as exc:            # noqa: BLE001 - the test must see it, and it must not look like a refusal
    outcome = "error:" + type(exc).__name__
print(json.dumps({"outcome": outcome}))
'''


@pytest.mark.skipif(os.name != "posix", reason="RLIMIT_CPU is POSIX")
def test_a_child_that_cannot_set_its_cpu_budget_refuses_the_read(tmp_path):
    """L2: a failed `setrlimit(RLIMIT_CPU)` was swallowed, and that read then had only the 30 s wall clock.

    The failure is forced the way a host forces it, through the real prelude: this process (the read's parent) drops
    its hard RLIMIT_CPU below the read's budget, the read's child inherits that hard limit, and the child's own
    setrlimit(RLIMIT_CPU, (10, 10)) raises ValueError. The child must answer the refusal the parent already maps
    (`pdf_unreadable`, logged as NoCpuBudget) and exit non-zero, not read the file without a CPU budget. On 4df64ec
    the same read answers "ok".
    """
    answer = _in_child(tmp_path, _NO_CPU_BUDGET_CHILD, statement(GOOD), "no_cpu_budget", 60)
    assert answer is not None, "the read never returned"
    assert answer["outcome"] == "pdf_unreadable", answer["outcome"]


# RLIMIT_CORE cannot be failed the way RLIMIT_CPU can: lowering it to 0 is always allowed, whatever the hard limit, so
# a sandbox that refuses the call cannot be simulated through this process's own limits. This preamble is prepended to
# the module's own prelude inside the child, and refuses only RLIMIT_CORE.
_CORE_REFUSED = (
    "import resource as _resource\n"
    "_real_setrlimit = _resource.setrlimit\n"
    "def _setrlimit(_name, _value):\n"
    "    if _name == _resource.RLIMIT_CORE:\n"
    "        raise ValueError('RLIMIT_CORE refused')\n"
    "    _real_setrlimit(_name, _value)\n"
    "_resource.setrlimit = _setrlimit\n"
)


@pytest.mark.skipif(os.name != "posix", reason="RLIMIT_CORE is POSIX")
def test_a_child_that_cannot_disable_core_dumps_refuses_the_read(monkeypatch, caplog):
    """L2 (PR #43 security review, finding 2): `RLIMIT_CORE` was best effort. When that call fails while RLIMIT_CPU
    succeeds, SIGXCPU -- the budget's normal end on macOS -- dumps core by default, and the core holds the statement.

    The failure is forced inside the real prelude (the module's `guard.CHILD` verbatim, with `resource.setrlimit`
    refusing only RLIMIT_CORE): a host's own hard RLIMIT_CORE cannot make the call fail, because 0 is always allowed.
    The child must answer the refusal the parent already maps (`pdf_unreadable`, logged as NoCoreLimit) and exit
    non-zero, not read the file with core dumps on. On a3bdcd7 the same read answers with the statement.
    """
    real_popen = subprocess.Popen

    class RefusingCore(real_popen):
        def __init__(self, args, *a, **kw):
            if isinstance(args, list) and len(args) > 3 and args[1:3] == ["-I", "-c"] and args[3] == guard.CHILD:
                args = [*args]
                args[3] = _CORE_REFUSED + args[3]
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(guard.subprocess, "Popen", RefusingCore)
    with caplog.at_level(logging.WARNING, logger="hermes_finance.pdfimport.words"):
        with pytest.raises(words.WordReadError) as caught:
            guard.read(statement(GOOD))
    assert type(caught.value) is words.WordReadError, repr(caught.value)      # the refusal, not a limit kill
    logged = " ".join(record.getMessage() for record in caplog.records)
    assert "NoCoreLimit" in logged, logged


@pytest.mark.skipif(os.name != "posix", reason="RLIMIT_CPU is POSIX")
def test_a_read_over_its_cpu_budget_is_ended_by_the_kernel_and_refused(monkeypatch):
    """A child that spins is ended by its RLIMIT_CPU (SIGXCPU / SIGKILL), with no kill from the parent, and that death
    is the typed refusal, not `WordReadError`. The wall clock is moved out of the way so only the CPU budget can end
    it, however loaded the machine is; on the old guard the parent's clock killed it first."""
    monkeypatch.setattr(guard, "CHILD", _child_with("sys.stdin.buffer.read()\nwhile True:\n    pass\n"))
    monkeypatch.setattr(guard, "WALL_FACTOR", 60.0)
    kills: list = []
    real_kill = guard._kill
    monkeypatch.setattr(guard, "_kill", lambda proc: kills.append(proc.pid) or real_kill(proc))
    limits = dataclasses.replace(guard.LIMITS, seconds=1.0)
    _wall, exc = _within(lambda: guard.read(b"%PDF-1.7", limits=limits), 2 * guard.wall_clock(limits))
    assert isinstance(exc, words.TooComplex), repr(exc)
    assert kills == [], "the parent killed the child: it was not its CPU budget that ended it"


@pytest.mark.skipif(os.name != "posix", reason="process groups and os.kill are POSIX")
def test_a_child_that_stops_using_cpu_is_killed_at_the_wall_clock(monkeypatch):
    """A CPU budget never ends a child that sleeps or blocks: the wall clock does, and nothing is left behind.

    The pid is the one the guard's own `Popen` started, not one a file the child writes: a child writes nothing until
    its prelude is done (`python -I`, the rlimits, `import guard`), and on a loaded machine the 3 s clock fired first,
    so the old shape failed with `FileNotFoundError: .../pid` instead of checking the kill.
    """
    started: list[int] = []
    real_popen = subprocess.Popen

    class Recorded(real_popen):
        def __init__(self, args, *a, **kw):
            super().__init__(args, *a, **kw)
            if isinstance(args, list) and guard.CHILD in args:
                started.append(self.pid)

    monkeypatch.setattr(guard.subprocess, "Popen", Recorded)
    monkeypatch.setattr(guard, "CHILD", _child_with("import time\ntime.sleep(600)\n"))
    limits = dataclasses.replace(guard.LIMITS, seconds=1.0)     # a 3 s clock: room for a starved child to start
    wall, exc = _within(lambda: guard.read(b"%PDF-1.7", limits=limits), 10 * guard.wall_clock(limits))
    assert isinstance(exc, words.TooComplex), repr(exc)
    assert wall >= guard.wall_clock(limits) - 0.05          # it ran to the clock: nothing else could end it
    assert started, "the guard never started a child: nothing was checked"
    assert _gone(started[0])


@pytest.mark.skipif(os.name != "posix", reason="SIGSTOP / SIGCONT are POSIX")
def test_a_read_the_machine_slows_down_is_not_refused_under_its_cpu_budget(monkeypatch):
    """The child is stopped for longer than the CPU budget, as a starved runner stops it (its CPU time does not move),
    then let go: the read answers, because the budget is CPU, and the wall clock is 3x that. The old 10 s wall clock
    refused a realistic 41-page statement this way on a Nightly runner 3.3x slower than usual."""
    limits = dataclasses.replace(guard.LIMITS, seconds=3.0)     # a 9 s clock: the read (~0.3 s CPU) has 5.5 s of it
    pause = limits.seconds + 0.5
    real_popen = subprocess.Popen
    paused: list[Paused] = []

    class Paused(real_popen):
        def __init__(self, args, *a, **kw):
            super().__init__(args, *a, **kw)
            if isinstance(args, list) and guard.CHILD in args:
                self._let_go = threading.Event()
                os.kill(self.pid, signal.SIGSTOP)
                self._resumer = threading.Thread(target=self._resume, daemon=True)
                self._resumer.start()
                paused.append(self)

        def _resume(self):
            """Let the stopped child go after `pause`, through this handle and only while it is un-reaped.

            A timer holding `os.kill(pid, SIGCONT)` outlived the child: if `guard.read` had already waited it, the
            number could belong to another process. `send_signal` polls the handle first and does nothing once the
            child is gone, and the test cancels and joins this thread in a `finally` before returning.
            """
            if self._let_go.wait(pause):
                return
            with contextlib.suppress(OSError):
                self.send_signal(signal.SIGCONT)

    monkeypatch.setattr(guard.subprocess, "Popen", Paused)
    try:
        wall, exc = _within(lambda: guard.read(statement(GOOD), limits=limits), 2 * guard.wall_clock(limits))
    finally:
        for child in paused:            # no SIGCONT in flight once the test returns: cancel, then join
            child._let_go.set()
            child._resumer.join(5)
    assert exc is None, repr(exc)
    assert wall >= pause - 0.05, f"{wall:.2f} s: the child was never held, so this proved nothing"


# ------------------------------------------------------------------ 8. one lifecycle owner (signalling vs reaping)

class _Sink:
    """The child's stdin for the lifecycle test: the request goes nowhere, and no OS pipe is involved."""

    def write(self, data: bytes) -> None:
        pass

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


class _Reply:
    """The child's stdout for the lifecycle test: the scripted answer once, then EOF, and no OS pipe."""

    def __init__(self, answer: bytes) -> None:
        self._answer = [answer] if answer else []

    def read1(self, size: int) -> bytes:
        return self._answer.pop(0) if self._answer else b""

    def close(self) -> None:
        pass


class _InertChild:
    """A `Popen` double for the lifecycle test: no OS process, no real pipes, and a group signal changes only this.

    The read's owner `wait()`s (the child is reaped, `returncode` answers); `finish()` is the child ending by itself;
    `signal()` is a recorded group signal taking effect; `mark_reaped()` is a `wait()` that already returned. Every
    `returncode` read and every RSS sample is recorded with the thread that made it, so a control can assert that the
    monitor took part instead of inferring its part from a silence.
    """

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self._status: int | None = None
        self._ended_code = 0
        self.ended = threading.Event()
        self.reaped = threading.Event()
        self.sampled = threading.Event()
        self.checked_after_reap = threading.Event()
        self.script = None                    # run once, inside the owner's first wait()
        self.owner: threading.Thread | None = None
        self.checks: list[tuple[threading.Thread, bool]] = []
        self.samples: list[tuple[threading.Thread, bool]] = []
        self.stdin = _Sink()
        self.stdout = _Reply(b"")

    @property
    def returncode(self) -> int | None:
        thread = threading.current_thread()
        reaped = self.reaped.is_set()
        self.checks.append((thread, reaped))
        if reaped and thread is not self.owner:
            self.checked_after_reap.set()
        return self._status

    @returncode.setter
    def returncode(self, code: int | None) -> None:
        self._status = code

    def finish(self, code: int = 0) -> None:
        """The child ended by itself: the owner's `wait()` reaps it."""
        self._ended_code = code
        self.ended.set()

    def kill(self, sig: int) -> None:
        """A recorded group signal took effect: the owner's `wait()` sees this death."""
        self._ended_code = -int(sig)
        self.ended.set()

    def mark_reaped(self, code: int = 0) -> None:
        """A `wait()` has returned: the child is gone and its status is reaped.

        `poll()` still answers None after this (the stale view a `_kill` must not trust, as in the old race), so the
        read's cleanup reaches `_kill` with a reaped child and only its `returncode` check keeps the signal in.
        """
        self._status = code
        self.reaped.set()

    def wait(self, timeout: float | None = None):
        if self.script is not None:
            script, self.script = self.script, None
            script(self)
        if self.reaped.is_set():
            return self._status
        if not self.ended.wait(timeout):
            raise subprocess.TimeoutExpired("inert child", timeout)
        self._status = self._ended_code
        self.reaped.set()
        return self._status

    def poll(self):
        if self.ended.is_set():
            self._status = self._ended_code
            self.reaped.set()
            return self._status
        return None


@pytest.mark.skipif(os.name != "posix", reason="process groups and os.killpg are POSIX")
def test_a_monitor_never_signals_the_group_after_the_child_was_reaped(monkeypatch):
    """L1 (PR #43 security review, finding 1): the RSS sampler signalled the child's group from its own thread.

    The old sampler `poll()`ed, sampled, `poll()`ed again, then `os.killpg`ped: between its last check and its signal
    the read's thread could reap the child, and a reaped pid (and its process-group id) may belong to an unrelated
    process. With one lifecycle owner the monitors only report (`over`, `aborted`) and `_kill`, guarded by
    `returncode`, is the only signal.

    The child is a `Popen` double (no OS process, no real pipes, a recorded group signal), and every `returncode` read
    and RSS sample is tagged with the thread that made it, so each control asserts what it proves:

    1. normal completion: the monitor takes an under-ceiling sample, the child ends by itself, the read answers, and
       nothing signals;
    2. pre-reap abort: the monitor takes an over-ceiling sample while the child is alive, reports it, and the read's
       owner -- and only the owner -- signals the group once and reaps it;
    3. post-reap: the child is already reaped when the monitor's turn comes; the monitor checks the status, stops
       before sampling, and neither it nor the owner's cleanup signals.

    Control 2 is the positive one: the same double shows the monitor's report reaching the owner that signals, so
    control 3's silence is the ownership rule, not a monitor that never ran. No fixed sleep: each interleaving is an
    event the double waits on, bounded so a stuck run fails instead of hanging. On a3bdcd7 the sampler signals the
    reaped child here; with one lifecycle owner it never does.
    """
    children: dict[int, _InertChild] = {}
    memory: dict[int, int] = {}
    signals: list[tuple[int, int, threading.Thread]] = []
    kills: list[tuple[threading.Thread, bool]] = []
    current: dict[str, _InertChild] = {}
    ceiling = guard.LIMITS.memory_mb * 1024

    def popen(args, *a, **kw):
        return current["child"]

    def rss_kb(pid: int) -> int:
        child = children[pid]
        child.samples.append((threading.current_thread(), child.reaped.is_set()))
        child.sampled.set()
        return memory[pid]

    def killpg(pgid: int, sig: int) -> None:
        child = children[pgid]
        signals.append((pgid, sig, threading.current_thread()))
        child.kill(sig)

    real_kill = guard._kill

    def kill(proc) -> None:
        kills.append((threading.current_thread(), proc.returncode is not None))
        real_kill(proc)

    monkeypatch.setattr(guard.subprocess, "Popen", popen)
    monkeypatch.setattr(guard, "_rss_kb", rss_kb)
    monkeypatch.setattr(guard, "_kill", kill)
    monkeypatch.setattr(os, "killpg", killpg)
    limits = dataclasses.replace(guard.LIMITS, seconds=1.0)     # a 3 s wall clock: a stuck control fails fast

    def read(child: _InertChild, rss: int, answer: bytes = b"", script=None):
        children[child.pid] = child
        memory[child.pid] = rss
        child.stdout = _Reply(answer)
        child.script = script
        child.owner = threading.current_thread()
        current["child"] = child
        try:
            return guard.read(b"%PDF-1.7", limits=limits), None
        except BaseException as exc:        # noqa: BLE001 - the caller asserts on it
            return None, exc

    # 1. normal completion control: a live monitor, a child that ends by itself, and no signal
    done = _InertChild(pid=424_201)

    def finishes(child: _InertChild) -> None:
        assert child.sampled.wait(10), "the monitor never sampled: this control proved nothing"
        child.finish(0)

    answer, exc = read(done, ceiling - 1, b'{"pages": [], "sizes": [], "producer": "inert"}', finishes)
    assert exc is None, repr(exc)
    assert answer == ([], [], "inert"), answer
    assert done.samples and done.samples[0][0] is not done.owner, done.samples     # the monitor sampled it
    assert not done.samples[0][1], "the monitor sampled a reaped child in the completion control"
    assert kills == [] and signals == [], (kills, signals)

    # 2. pre-reap abort control: the monitor reports over the ceiling, and only the owner signals
    aborted = _InertChild(pid=424_202)
    started = time.monotonic()
    _answer, exc = read(aborted, ceiling + 1)
    elapsed = time.monotonic() - started
    assert isinstance(exc, words.TooComplex), repr(exc)
    assert aborted.samples and aborted.samples[0][0] is not aborted.owner, aborted.samples
    assert not aborted.samples[0][1], "the monitor sampled a reaped child in the abort control"
    # The monitor's report is what ended it: a read that only the wall clock ended would take the whole 3 s, while the
    # report lands one sample (50 ms) after the start.
    assert elapsed < guard.wall_clock(limits) - 0.25, f"{elapsed:.2f} s: the read waited for the wall clock"
    assert [(pid, sig) for pid, sig, _ in signals] == [(aborted.pid, signal.SIGKILL)], signals
    assert [thread for _, _, thread in signals] == [aborted.owner], "a monitor signalled; only the owner may"
    assert kills == [(aborted.owner, False)], kills       # the owner signalled while the child was still unreaped

    # 3. post-reap control: the child is reaped first; the monitor checks it, stops, and nothing signals
    kills.clear()
    signals.clear()
    gone = _InertChild(pid=424_203)

    def already_reaped(child: _InertChild) -> None:
        child.mark_reaped(0)
        assert child.checked_after_reap.wait(10), "the monitor never checked the reaped child: window not driven"

    answer, exc = read(gone, ceiling + 1, b'{"pages": [], "sizes": [], "producer": "inert"}', already_reaped)
    assert exc is None, repr(exc)
    assert answer == ([], [], "inert"), answer
    assert any(thread is not gone.owner and reaped for thread, reaped in gone.checks), gone.checks
    assert gone.samples == [], "the monitor sampled a reaped child"
    assert kills == [(gone.owner, True)], "the owner's cleanup did not run after the reap"
    assert signals == [], signals
