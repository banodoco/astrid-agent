#!/usr/bin/env python3
"""Compare a CI run's job logs with the Agent ceiling. Fails closed. Standard library only (Python 3.11).

  python3 -I scripts/ci/agent_ceiling_compare.py LOGDIR [LOGDIR ...] \
      --ceiling ci/agent-ceiling.tsv --baseline ci/agent-baseline-passed.tsv \
      [--baseline-counts ci/agent-baseline-counts.tsv] \
      [--base-ceiling BASE_CEILING.tsv] [--moving ci/agent-moving-groups.tsv] \
      [--expect-jobs "unit:8,integration:4,darwin native,opt-in,installed wheel,windows-native-and-installer,fast checks,boundary,release wheel _ Python 3.11,release wheel _ Python 3.12"] [--out DIR]

Each LOGDIR is a run's log archive, unpacked (give the CI run's and the Lanes run's): one `<N>_<job name>.txt` per job at its top level (the per-step
sub-directories are ignored). Every line may carry GitHub's timestamp. Jobs are keyed by family, never by shard:
`unit shard 3 / 8` is the family `unit`, `integration shard 2 / 4` is `integration`, and any other job is its name
with the archive's leading `N_` index removed. A test that moves between shards is the same entry.

Every job in the archive that runs pytest is gated, expected or not: a job missing, cancelled, truncated, or
whose summary rows do not match its result line is a bad job. Expected jobs (see --expect-jobs) must also be
present, shard-complete where counted; the expected non-pytest jobs (boundary, the release wheel jobs) must be
present, not cancelled, and have no step that completed with a non-zero exit code. The aggregate `unit` job runs
no tests and is not expected.

It exits 1 (and says why) on any of:
  new failure     a (family, id) failing that is not on the ceiling, and not a member of a moving group failing
                  with that group's message in every run. A member of a moving group failing with another message
                  in any run is new. Moving groups name a job family and exact ids; the message is a regex.
  lost id         an id that passed in the baseline and did not run in the candidate (deleted, skipped,
                  deselected, uncollected).
  bad job         an expected job absent from the archive, a gated job whose log has no final pytest result line
                  (cancelled, timed out, truncated), whose FAILED/ERROR or PASSED/XFAIL/XPASS summary rows do
                  not equal its result line, that ran zero tests, whose pytest invocation without summary rows
                  has result-line counts worse than the baseline counts (more failed/errors/skipped/xfailed/
                  xpassed, or fewer passed), whose pytest invocation exited non-zero with no failing rows and no
                  matching baseline session failure, or whose session-failure lines (the thread/file-descriptor
                  leak guards' "ERROR: the test session leaked ..." reports) differ from the baseline's.
  ceiling growth  with --base-ceiling: an entry in the ceiling that the base does not have.
  new xfail       an id that passed on the baseline and now reports XFAIL (a marker added to hide a failure).
Always pass the BASE branch's ceiling, baseline and moving-groups files (for example `git show <base>:ci/agent-ceiling.tsv`),
never the candidate's: a candidate that edits them would otherwise approve itself.
Ceiling entries that now pass are "ratchet candidates": reported, written to RATCHET.tsv, and not a failure.
Exit 2 is bad input.

Without --baseline-counts (and no agent-baseline-counts.tsv beside --baseline), a run without summary rows must
report no skipped/xfailed/xpassed tests (its failed/error counts already fail the row check); with baseline
counts, its counts are compared with the baseline's per invocation. Dispatch repeat loops (genuine
"===== selection" lines of a dispatch step, identified by the INPUT_REPEAT/INPUT_TESTS preamble the runner
echoes under its "##[group]Run" header) keep every message per id but skip the counts comparison, which is
defined against the repeat=1 baseline. A selection line anywhere else (a test's captured stdout) is not a
repeat and turns nothing off.

A run is matched with the baseline counts row of its own index, and the summary flag decides what is required:
  both without rows   the candidate's result-line counts must not be worse (more failed/errors/skipped/
                      xfailed/xpassed, or fewer passed);
  baseline rows,      the candidate lost them: a bad job, whatever its counts (its ids can no longer be
  candidate none      checked);
  baseline none,      the step gained summary rows (a -rA added to a -q or -rP step): the candidate's counts
  candidate rows      must equal the baseline row exactly, passed, failed, errors, skipped, xfailed, xpassed
                      and deselected. Those ids are not on the baseline pass list, so that counts row is the
                      run's binding check, and the report says so under "COUNTS-BOUND". Once a real run with
                      the rows exists, write the pass list from it so lost-id checks those ids by name.
A baseline counts row with no candidate run is a bad job (a pytest step removed, or its output missing).

Parsing follows evidence/cluster_failures.py of Plan 91 (AG-0): an id ends at the first " - " outside its
[parameters]; a failed subtest has no summary row, so it is read from its SUBFAILED(...) progress line and keyed
"<nodeid> SUBFAILED(<params>)"; the last "short test summary info" section before the final result
line of each of the job's own runs is read, so pytest output that a test prints from an inner run is not counted, and
a job with several sequential runs (several pytest steps, or a dispatch repeat loop) has every run read (see
top_level_runs). A run opened by a "test session starts" banner closes only at a final result line after its own
summary (or outside every report section), never at an inner run's result line inside a report section or a
captured block: a shard killed right after nested inner output is truncated, a bad job. A summary row's message
may wrap onto following lines; they are part of its message. A run with
no summary section (a `-q` step with no `-rA`, a `-rP` step) contributes its result-line counts and no rows: a
failure count there still fails the FAILED/ERROR row check, and its counts are held to the baseline counts row
of the same invocation (see "A run is matched" above).
"""
from __future__ import annotations

import argparse
import datetime as _dt
import re
import sys
from pathlib import Path

STAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ?")
FINAL = re.compile(r"^=*\s*((?:\d+ (?:failed|passed|errors?|skipped|deselected|xfailed|xpassed)\b|no tests ran\b).*) in [\d.]+s\b")
SUBFAILED = re.compile(r"^(\S+::\S+) SUBFAILED(\(.*?\))\s+\[\s*\d+%\]$")
SUMMARY_START = re.compile(r"^=+ short test summary info =+$")
ROW = re.compile(r"^(PASSED|FAILED|ERROR|XFAIL|XPASS) (.+)$")
PASSING = {"PASSED", "XFAIL", "XPASS"}
DEFAULT_EXPECT = ("unit:8,integration:4,darwin native,opt-in,installed wheel,windows-native-and-installer,"
                  "fast checks,boundary,release wheel _ Python 3.11,release wheel _ Python 3.12")
CEILING_HEADER = ("job", "id", "note")
PASSED_HEADER = ("job", "id")
COUNTS_HEADER = ("job", "job name", "invocation", "summary", "passed", "failed", "errors", "skipped",
                 "xfailed", "xpassed", "deselected", "exit", "session")
EXIT_CODE = re.compile(r"^##\[error\]Process completed with exit code (\d+)\.?$")
SESSION_FAIL = re.compile(r"^ERROR: the test session leaked .*$")


def split_nodeid(rest: str):
    """Split "<nodeid> - <message>" where the nodeid may hold spaces inside its [parameters]."""
    depth = 0
    for index, char in enumerate(rest):
        if char == "[":
            depth += 1
        elif char == "]":
            depth = max(0, depth - 1)
        elif depth == 0 and rest.startswith(" - ", index):
            return rest[:index], rest[index + 3:]
    return rest, ""


def read_lines(path: Path):
    # A BOM at a line's start (a concatenated log chunk) would otherwise hide that line's row.
    return [STAMP.sub("", raw.lstrip("\ufeff").rstrip("\r\n")) for raw in path.read_text(errors="replace").splitlines()]


HEADER = re.compile(r"^=+ test session starts =+$")
STEP = re.compile(r"^##\[group\]Run ")
SELECTION = re.compile(r"^===== selection \d+ of \d+: ")
CANCELLED = re.compile(r"^##\[error\]The operation was cancell?ed\.")


def dispatch_selections(lines):
    """Indices of the genuine dispatch-repeat lines: a "===== selection" line printed by a dispatch step itself.

    A step is a dispatch step when the preamble the runner echoes under its "##[group]Run" header (the header
    line and the script lines before any pytest output) references the INPUT_REPEAT or INPUT_TESTS inputs.
    A selection line in any other step, or inside a captured block, is a test's own printed output: it bounds
    nothing, splits no piece, and never turns the counts check off. Selection lines of later iterations follow
    the step's own earlier runs, still under the same header."""
    genuine, dispatch, preamble, captured = [], False, False, False
    for index, line in enumerate(lines):
        if STEP.match(line):
            dispatch = "INPUT_REPEAT" in line or "INPUT_TESTS" in line
            preamble, captured = True, False
            continue
        if preamble and ("INPUT_REPEAT" in line or "INPUT_TESTS" in line):
            dispatch = True
        if SELECTION.match(line):
            if dispatch and not captured:
                genuine.append(index)
            preamble = False
            continue
        if CAPTURED.match(line):
            captured, preamble = True, False
        elif HEADER.match(line) or SUMMARY_START.match(line):
            captured, preamble = False, False
        elif preamble and (FINAL.match(line) or SECTION.match(line) or ENTRY.match(line)):
            preamble = False
    return genuine


SECTION = re.compile(r"^=+ (FAILURES|ERRORS|PASSES|warnings summary) =+$")
CAPTURED = re.compile(r"^-+ Captured .* -+$")
ENTRY = re.compile(r"^_+ .* _+$")


def plain_runs(lines, offset=0):
    """Top-level pytest runs of a plain log (no GitHub step lines) as [(start, summary_start or None, end)], plus
    problems. One scan keeps a frame per open session: a "test session starts" line opens a frame and a final result
    line closes it, and a frame is inside a report section (FAILURES, ERRORS, PASSES, warnings) from that heading to
    its own "short test summary info" heading. Output printed in a report section is a test's captured output, so a
    session or result line there is an inner run and is skipped. A result line outside every report section with no
    open session ends a header-less (pytest -q) run. So sequential runs, with headers or not, are each read, and an
    inner run never is. A session that is still open at the end is truncated.

    Captured stdout/stderr/log blocks (the "----- Captured ... -----" headings inside a report entry) are printed
    test output: while one is open, session, section, entry and final lines are inner-run output and are skipped.
    A "short test
    summary info" heading inside a captured block is the outer run's own only when no captured, entry or summary
    heading follows its final result line before the next session header (an inner run's output continues with its
    captured stderr block or the next outer entry), and the piece continues after that final line; a shard killed
    right after the inner final line has neither, so the heading stays inner and the open session is truncated --
    unless the piece ends at that final line with no inner report section in the captured block since its last
    entry or captured heading: then the final line is the last pytest line of the step (a successful step prints
    no "Process completed" line, and a dispatch iteration is followed straight by the next selection), so a
    banner-opened run ending there is complete, whatever followed it in other pieces. A shard killed after an
    inner run that printed its own report section in the captured block, with no outer summary after it, is
    still truncated. A
    final line inside a report section with no later summary heading in this piece ends a header-less run instead:
    that is a header-less run whose report is a PASSES/FAILURES section with no short summary (pytest -rP), not an
    inner run. A run opened by a session banner never ends at a final line inside a report section or a captured
    block before its own summary: that final line is an inner run's, and the still-open session is truncated."""
    runs, problems = [], []
    root = {"start": offset, "summary": None, "section": False, "captured": False, "header": False,
            "entry_in_captured": False, "section_in_captured": False, "inner_summary_seen": False}
    stack = []

    def close(frame, end):
        """Record a finished run unless it is an inner session's frame; return True when recorded."""
        if "inner" in frame and frame["inner"]:
            return False
        runs.append((frame["start"], frame["summary"], end, frame["header"]))
        return True

    def summary_is_inner(at, header=False, entry_seen=False, section_seen=False, inner_seen=False):
        """Whether the summary heading at lines[at] (inside a captured block) belongs to an inner run: a captured,
        entry or summary heading after its final result line, before the next session header, means the block (and
        that inner run) continues; a session header, or any further line of this piece after the final line, means
        the run ended there; the piece ending right at that final line means the heading is inner only when the
        captured block held an inner run's own report section since its last entry or captured heading and no
        inner summary was already passed over in this frame (a shard killed right after that inner final line):
        a banner-opened run whose own final line is simply the last pytest line of its step -- no exit-code line
        after a successful step, no separator before the next dispatch selection -- ends there complete, as does
        a header-less run (the next step's group line is its bound) and an outer summary after a further entry."""
        after_final = False
        for later in lines[at - offset + 1:]:
            if not after_final:
                if FINAL.match(later):
                    after_final = True
            elif HEADER.match(later):
                return False
            elif CAPTURED.match(later) or ENTRY.match(later) or SUMMARY_START.match(later):
                return True
            elif later.strip():
                return False
        return after_final and header and not entry_seen and section_seen and not inner_seen

    def finish(end):
        """Close the top frame (or the root) at a final result line, resetting the root when a run was recorded."""
        nonlocal root
        frame = stack.pop() if stack else root
        if close(frame, end):
            root = {"start": end + 1, "summary": None, "section": False, "captured": False, "header": False,
                    "entry_in_captured": False, "section_in_captured": False, "inner_summary_seen": False}

    for i, line in enumerate(lines, offset):
        top = stack[-1] if stack else root
        if CAPTURED.match(line):
            top["captured"], top["entry_in_captured"], top["section_in_captured"] = True, False, False
            continue
        if top["captured"]:
            if ENTRY.match(line):
                top["entry_in_captured"], top["section_in_captured"] = True, False
            elif SECTION.match(line):
                top["section_in_captured"] = True  # an inner run's report section inside captured output
            elif SUMMARY_START.match(line):
                if summary_is_inner(i, top["header"], top["entry_in_captured"], top["section_in_captured"],
                                    top["inner_summary_seen"]):
                    top["inner_summary_seen"] = True
                else:
                    top["captured"], top["section"], top["summary"] = False, False, i
            elif FINAL.match(line) and not top["header"] and not any(SUMMARY_START.match(later) for later in lines[i - offset + 1:]):
                finish(i)  # a header-less -rP run with no summary: this final line is its own, not an inner run's
            continue
        if HEADER.match(line):
            stack.append({"start": i, "summary": None, "section": False, "captured": False, "header": True,
                          "entry_in_captured": False, "section_in_captured": False, "inner_summary_seen": False,
                          "inner": top["section"] or bool(stack)})
        elif SECTION.match(line):
            top["section"] = True
        elif SUMMARY_START.match(line):
            top["section"], top["summary"] = False, i
        elif FINAL.match(line):
            if top["header"] and top["section"] and top["summary"] is None:
                continue  # an inner run's final line inside a report section; this session has no own summary yet
            if top["section"] and any(SUMMARY_START.match(later) for later in lines[i - offset + 1:]):
                continue  # an inner run's final line; the outer run's summary is still ahead
            finish(i)
    if stack:
        problems.append(f"a pytest session from line {stack[0]['start'] + 1} has no final result line (truncated)")
    elif root["summary"] is not None:
        problems.append(f"a short test summary from line {root['summary'] + 1} has no final result line (truncated)")
    return runs, problems


def top_level_runs(lines):
    """The job's own pytest runs as [(start, summary_start or None, end)], plus problems found.

    A job log can hold several sequential runs (several pytest steps, or a dispatch `repeat` loop), and a test can
    print an inner run's output inside the outer one. A GitHub job log is first cut at each step's "##[group]Run"
    line and each genuine repeat line of a dispatch step (see dispatch_selections; a test's own printed
    "===== selection" line cuts nothing); each piece, or a plain log as a whole, is then read by
    plain_runs. A GitHub "operation was canceled" line is a problem.
    """
    runs, problems = [], []
    if any(CANCELLED.match(line) for line in lines):
        problems.append("the job was cancelled or timed out (GitHub cancel line)")
    if any(STEP.match(line) for line in lines):
        bounds = sorted({i for i, line in enumerate(lines) if STEP.match(line)} | set(dispatch_selections(lines)))
        pieces = list(zip([0] + bounds, bounds + [len(lines)]))
        for a, b in pieces:
            found, more = plain_runs(lines[a:b], offset=a)
            runs += found
            problems += more
        return runs, problems
    found, more = plain_runs(lines)
    return found, problems + more


def normalize_session(message):
    """A session-failure line with its numbers collapsed: leak counts vary between runs of unchanged code."""
    return re.sub(r"\d+", "#", message.strip())


def parse_job_log(lines):
    """Return a job dict's parse: (counts, rows, problems, invocations, has_pytest, repeat, exit_codes).

    counts is the (failed, errors, passed) sum of the job's own runs' result lines, or None when it has none.
    rows is [(status, id, message)] over those runs, including failed subtests. invocations is one dict per
    pytest run (index, summary flag, passed/failed/errors/skipped/xfailed/xpassed/deselected counts, the exit
    code GitHub printed for its step or None, and its normalized session-failure lines). exit_codes holds every
    "Process completed with exit code N" line in the log. has_pytest says a step ran pytest (a run, a session
    banner, a "Run ... pytest" step line, or a genuine dispatch selection line); repeat says a genuine
    dispatch selection line is present (see dispatch_selections)."""
    runs, problems = top_level_runs(lines)
    genuine = dispatch_selections(lines)
    bounds = sorted({i for i, line in enumerate(lines) if STEP.match(line)} | set(genuine))

    def piece_of(index):
        owner = 0
        for bound in bounds:
            if bound > index:
                break
            owner = bound
        return owner

    exit_codes = []
    exits_at = {}
    for i, line in enumerate(lines):
        match = EXIT_CODE.match(line)
        if match:
            code = int(match.group(1))
            exit_codes.append(code)
            exits_at.setdefault(piece_of(i), []).append((i, code))
    has_pytest = bool(runs) or any(HEADER.match(line) or SUMMARY_START.match(line) or SESSION_FAIL.match(line)
                                   for line in lines) \
        or any(STEP.match(line) and "pytest" in line for line in lines) \
        or bool(genuine)
    repeat = bool(genuine)
    if not runs:
        return None, [], problems, [], has_pytest, repeat, exit_codes
    invocations = []
    total, rows = [0, 0, 0], []
    for index, (begin, summary, end, _header) in enumerate(runs):
        text = FINAL.match(lines[end]).group(1)

        def number(word):
            found = re.search(rf"(\d+) {word}", text)
            return int(found.group(1)) if found else 0

        counts = (number("failed"), number("errors?"), number("passed"))
        run_rows = []
        if summary is not None:
            previous = None  # index into run_rows that a wrapped continuation line extends
            for line in lines[summary + 1:end]:
                match = ROW.match(line)
                if match and "::" in match.group(2):
                    nodeid, message = split_nodeid(match.group(2))
                    run_rows.append((match.group(1), nodeid.strip(), message.strip()))
                    previous = len(run_rows) - 1
                elif match or line.startswith(("SKIPPED", "SUBFAILED", "DESELECTED")):
                    previous = None
                elif previous is not None and line.strip():
                    status, nodeid, message = run_rows[previous]
                    run_rows[previous] = (status, nodeid, (message + " " + line.strip()).strip())
        seen = set()
        for line in lines[begin:end]:
            match = SUBFAILED.match(line)
            if match:
                nodeid = f"{match.group(1)} SUBFAILED{match.group(2)}"
                if nodeid not in seen:
                    seen.add(nodeid)
                    run_rows.append(("FAILED", nodeid, ""))
        got = (sum(1 for r in run_rows if r[0] == "FAILED"), sum(1 for r in run_rows if r[0] == "ERROR"))
        if got != counts[:2]:
            problems.append(f"a run ending at line {end + 1}: result line says {counts[0]} failed, {counts[1]} errors; "
                            f"summary rows are {got[0]} FAILED, {got[1]} ERROR (truncated or misread summary)")
        if summary is not None:
            passing = (sum(1 for r in run_rows if r[0] == "PASSED"), sum(1 for r in run_rows if r[0] == "XFAIL"),
                       sum(1 for r in run_rows if r[0] == "XPASS"))
            wanted = (counts[2], number("xfailed"), number("xpassed"))
            if passing != wanted:
                problems.append(f"a run ending at line {end + 1}: result line says {wanted[0]} passed, {wanted[1]} xfailed, "
                                f"{wanted[2]} xpassed; summary rows are {passing[0]} PASSED, {passing[1]} XFAIL, "
                                f"{passing[2]} XPASS (truncated or misread summary)")
        total = [x + y for x, y in zip(total, counts)]
        rows += run_rows
        piece = piece_of(begin)
        step_exit = None
        for at, code in exits_at.get(piece, []):
            if at > end:
                step_exit = code
        sessions = []
        next_begin = runs[index + 1][0] if index + 1 < len(runs) else len(lines)
        for at in range(begin, min(len(lines), next_begin)):
            if SESSION_FAIL.match(lines[at]):
                sessions.append(normalize_session(lines[at]))
        invocations.append({
            "index": index, "summary": summary is not None, "passed": counts[2], "failed": counts[0],
            "errors": counts[1], "skipped": number("skipped"), "xfailed": number("xfailed"),
            "xpassed": number("xpassed"), "deselected": number("deselected"), "exit": step_exit,
            "session": sessions,
        })
    return tuple(total), rows, problems, invocations, has_pytest, repeat, exit_codes


def job_family(name: str):
    """(family, shard) for a job name with its archive index already removed; shard is (n, total) or None."""
    match = re.match(r"^(unit|integration) shard (\d+) [_/] (\d+)\b", name)
    if match:
        return match.group(1), (int(match.group(2)), int(match.group(3)))
    if name == "unit":
        return "unit (aggregate)", None  # the job that needs the shards; it runs no tests
    return name, None


def parse_expect(spec: str):
    """{family: shard count or None}, in the order given."""
    out = {}
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        name, sep, count = part.rpartition(":")
        if sep and count.isdigit():
            out[name.strip()] = int(count)
        else:
            out[part] = None
    return out


def load_jobs(logdirs):
    """{family: [job]} for each job log at the top level of the archives. A job is a dict."""
    families = {}
    for path in sorted(p for d in logdirs for p in d.glob("*.txt")):
        name = re.sub(r"^\d+_", "", path.stem)
        family, shard = job_family(name)
        counts, rows, problems, invocations, has_pytest, repeat, exit_codes = parse_job_log(read_lines(path))
        families.setdefault(family, []).append({"name": name, "family": family, "shard": shard, "counts": counts,
                                                "rows": rows, "problems": problems, "invocations": invocations,
                                                "has_pytest": has_pytest, "repeat": repeat,
                                                "exit_codes": exit_codes})
    return families


def check_jobs(families, expect, baseline_counts=None, notes=None):
    """Problems for the expected jobs and for every other job in the archive that ran pytest, as strings.
    Notes (runs whose baseline counts row is their binding check) are appended to `notes`."""
    problems, checked = [], set()
    for family, shards in expect.items():
        jobs = families.get(family, [])
        if shards is not None:
            by_shard = {}
            for job in jobs:
                by_shard.setdefault(job["shard"][0] if job["shard"] else None, []).append(job)
            for number in range(1, shards + 1):
                if number not in by_shard:
                    problems.append(f"{family} shard {number} of {shards}: absent from the archive")
                elif len(by_shard[number]) > 1:
                    problems.append(f"{family} shard {number} of {shards}: {len(by_shard[number])} logs for one job")
            for number in by_shard:
                if number is None or number > shards:
                    problems.append(f"{family}: a shard outside 1..{shards}: {[j['name'] for j in by_shard[number]]}")
            jobs = [j for j in jobs if j["shard"] and j["shard"][0] <= shards]
        elif not jobs:
            problems.append(f"{family}: absent from the archive")
        elif len(jobs) > 1:
            problems.append(f"{family}: {len(jobs)} logs for one job")
        for job in jobs:
            checked.add(id(job))
            problems.extend(check_one(job, True, baseline_counts, notes))
    for family, jobs in sorted(families.items()):
        for job in jobs:
            if id(job) not in checked:
                problems.extend(check_one(job, False, baseline_counts, notes))
    return problems


COUNT_FIELDS = ("passed", "failed", "errors", "skipped", "xfailed", "xpassed", "deselected")


def counts_differ(run, brow):
    """Why a run's result-line counts are not exactly the baseline run's, as strings; empty when they are equal."""
    return [f"{k} {run[k]} != baseline {brow[k]}" for k in COUNT_FIELDS if run[k] != brow[k]]


def invocation_problems(job, baseline_counts, notes=None):
    """Per-invocation problems: result-line counts for runs without summary rows, exit codes, session failures.

    Each candidate run is matched with the baseline counts row of its own index. A run without summary rows is
    held to its baseline row: not worse when the baseline run had no rows either, and exactly equal when the
    baseline run printed rows and the candidate lost them. A run that prints summary rows where the baseline run
    had none (a step that gained -rA) must match that row exactly; its ids are not on the baseline pass list,
    so those counts are its binding check, and a note says so. A baseline row with no candidate run is a
    problem: a pytest step was removed, or its output is gone."""
    name, out = job["name"], []
    base = baseline_counts.get((job["family"], name)) if baseline_counts is not None else None
    if baseline_counts is not None and not job["repeat"]:
        for index, brow in enumerate(base or []):
            if index >= len(job["invocations"]):
                out.append(f"{name}: baseline pytest run {index + 1} has no run in the candidate "
                           f"(a pytest step was removed or its output is missing)")
        for run in job["invocations"]:
            brow = base[run["index"]] if run["index"] < len(base or []) else None
            if run["summary"]:
                if brow is not None and not brow["summary"]:
                    differ = counts_differ(run, brow)
                    if differ:
                        out.append(f"{name}: run {run['index'] + 1} prints summary rows the baseline run did not; "
                                   f"its result-line counts must match the baseline exactly: " + ", ".join(differ))
                    elif notes is not None:
                        notes.append(f"{name}: run {run['index'] + 1} prints summary rows the baseline run did not; "
                                     f"its result-line counts match the baseline row exactly and are its binding check "
                                     f"(its ids are not on the baseline pass list)")
                continue
            if brow is None:
                out.append(f"{name}: run {run['index'] + 1} without summary rows has no baseline counts row")
            elif brow["summary"]:
                out.append(f"{name}: run {run['index'] + 1} lost the summary rows the baseline run printed "
                           f"(its ids can no longer be checked)")
            else:
                worse = [f"{k} {run[k]} > baseline {brow[k]}" for k in ("failed", "errors", "skipped", "xfailed", "xpassed")
                         if run[k] > brow[k]]
                if run["passed"] < brow["passed"]:
                    worse.append(f"passed {run['passed']} < baseline {brow['passed']}")
                if worse:
                    out.append(f"{name}: run {run['index'] + 1} without summary rows: " + ", ".join(worse)
                               + " (result-line counts vs baseline)")
    elif not job["repeat"]:
        for run in job["invocations"]:
            if not run["summary"]:
                extra = [f"{k} {run[k]}" for k in ("skipped", "xfailed", "xpassed") if run[k]]
                if extra:
                    out.append(f"{name}: run {run['index'] + 1} without summary rows reports " + ", ".join(extra)
                               + " and no baseline counts were given to compare them with")
    for run in job["invocations"]:
        brow = base[run["index"]] if base is not None and not job["repeat"] and run["index"] < len(base) else None
        if baseline_counts is not None and not job["repeat"]:
            if set(run["session"]) != set(brow["session"] if brow else []):
                out.append(f"{name}: run {run['index'] + 1}: session failures {sorted(set(run['session']))} "
                           f"differ from the baseline {sorted(set(brow['session'] if brow else []))}")
        elif baseline_counts is not None:
            known = {s for b in (base or []) for s in b["session"]}
            fresh = sorted(set(run["session"]) - known)
            if fresh:
                out.append(f"{name}: run {run['index'] + 1}: session failures {fresh} are not in the baseline")
        elif run["session"] and run["failed"] == 0 and run["errors"] == 0:
            out.append(f"{name}: run {run['index'] + 1}: session failures {sorted(set(run['session']))} "
                       f"with no failing rows and no baseline counts to match them against")
        if run["exit"] not in (None, 0) and run["failed"] == 0 and run["errors"] == 0:
            explained = brow is not None and brow["exit"] not in (None, 0) and brow["failed"] == 0 \
                and brow["errors"] == 0 and set(run["session"]) == set(brow["session"]) and bool(run["session"])
            if not explained:
                out.append(f"{name}: run {run['index'] + 1}: pytest exited {run['exit']} with no failing rows "
                           f"and no matching baseline session failure ({sorted(set(run['session']))})")
    return out


def check_one(job, expected, baseline_counts=None, notes=None):
    name, counts = job["name"], job["counts"]
    out = [f"{name}: {p}" for p in job["problems"]]
    if not job["has_pytest"]:
        if expected:
            for code in job["exit_codes"]:
                if code != 0:
                    out.append(f"{name}: a step completed with exit code {code}")
        return out
    if counts is None:
        return out + [f"{name}: no final pytest result line (cancelled, timed out or truncated)"]
    if sum(counts) == 0:
        out.append(f"{name}: zero tests ran")
    return out + invocation_problems(job, baseline_counts, notes)


def read_tsv(path: Path, header):
    """Rows of a TSV as tuples of len(header) (missing trailing columns are ''); comments and the header skipped."""
    rows = []
    for number, raw in enumerate(path.read_text().splitlines(), 1):
        if not raw.strip() or raw.startswith("#"):
            continue
        cols = raw.split("\t")
        if tuple(cols[:len(header)]) == header or (cols[0], cols[1]) == header[:2]:
            continue
        if len(cols) < 2 or not cols[0] or not cols[1]:
            raise ValueError(f"{path}:{number}: expected job<TAB>id, got {raw!r}")
        rows.append(tuple((cols + [""] * len(header))[:len(header)]))
    return rows


def read_moving(path: Path, now=None):
    """(rows, expired). rows: [(group, job family, exact id, compiled message regex)]; an id holding a glob is
    rejected. A row has 4 columns, or 5 with an expiry (UTC, exactly ``YYYY-MM-DDTHH:MMZ``). A row is valid
    strictly before its expiry; from the expiry minute on it is dropped from rows and listed in ``expired``
    as (group, job family, exact id, expiry), and ``classify`` then counts its member as a new failure even
    when the id is on the ceiling (fail closed). A malformed or blank expiry, or a sixth column, is an error."""
    if now is None:
        now = _dt.datetime.now(_dt.timezone.utc)
    elif now.tzinfo is None:
        raise ValueError("read_moving: now must be timezone-aware")
    rows, expired = [], []
    for number, raw in enumerate(path.read_text().splitlines(), 1):
        if not raw.strip() or raw.startswith("#"):
            continue
        cols = raw.split("\t")
        if cols[0] == "group":
            continue
        if len(cols) < 4 or not all(cols[:4]):
            raise ValueError(f"{path}:{number}: expected group<TAB>job family<TAB>exact id<TAB>message regex, got {raw!r}")
        if len(cols) > 5:
            raise ValueError(f"{path}:{number}: expected 4 or 5 columns, got {len(cols)}")
        if any(char in cols[2] for char in "*?"):
            raise ValueError(f"{path}:{number}: moving-group id must be exact, got a pattern {cols[2]!r}")
        try:
            pattern = re.compile(cols[3])
        except re.error as error:
            raise ValueError(f"{path}:{number}: bad message regex {cols[3]!r}: {error}") from error
        if len(cols) == 5:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}Z", cols[4]):
                raise ValueError(f"{path}:{number}: bad expiry {cols[4]!r}, want YYYY-MM-DDTHH:MMZ")
            try:
                expiry = _dt.datetime.strptime(cols[4], "%Y-%m-%dT%H:%MZ").replace(tzinfo=_dt.timezone.utc)
            except ValueError as error:
                raise ValueError(f"{path}:{number}: bad expiry {cols[4]!r}, want YYYY-MM-DDTHH:MMZ") from error
            if now >= expiry:
                expired.append((cols[0], cols[1], cols[2], cols[4]))
                continue
        rows.append((cols[0], cols[1], cols[2], pattern))
    return rows, expired


def moving_verdict(family, nodeid, messages, moving):
    """None if (family, nodeid) is in no moving group; else (group, True) when every failing message matches
    one of that group's regexes, or (groups, False) when it is a member but some message differs."""
    members = [(group, pattern) for group, fam, exact, pattern in moving if fam == family and exact == nodeid]
    if not members:
        return None
    for group in sorted({g for g, _ in members}):
        patterns = [p for g, p in members if g == group]
        if all(any(p.search(message) for p in patterns) for message in messages):
            return group, True
    return ",".join(sorted({g for g, _ in members})), False


def read_counts(path: Path):
    """{(family, job name): [invocation dicts by index]} from a baseline counts TSV."""
    out = {}
    for number, raw in enumerate(path.read_text().splitlines(), 1):
        if not raw.strip() or raw.startswith("#"):
            continue
        cols = (raw.split("\t") + [""] * len(COUNTS_HEADER))[:len(COUNTS_HEADER)]
        if tuple(cols[:len(COUNTS_HEADER)]) == COUNTS_HEADER or cols[0] == "job":
            continue
        try:
            run = {"index": int(cols[2]), "summary": cols[3] == "1", "passed": int(cols[4]), "failed": int(cols[5]),
                   "errors": int(cols[6]), "skipped": int(cols[7]), "xfailed": int(cols[8]),
                   "xpassed": int(cols[9]), "deselected": int(cols[10]),
                   "exit": int(cols[11]) if cols[11] else None,
                   "session": [s.strip() for s in cols[12].split(";") if s.strip()]}
        except ValueError as error:
            raise ValueError(f"{path}:{number}: bad baseline counts row {raw!r}: {error}") from error
        out.setdefault((cols[0], cols[1]), []).append(run)
    for runs in out.values():
        runs.sort(key=lambda r: r["index"])
    return out


def counts_rows(families):
    """Baseline counts rows for every pytest invocation of every job in the archive."""
    rows = []
    for family, jobs in sorted(families.items()):
        for job in sorted(jobs, key=lambda j: j["name"]):
            for run in job["invocations"]:
                rows.append((family, job["name"], str(run["index"]), "1" if run["summary"] else "0",
                             str(run["passed"]), str(run["failed"]), str(run["errors"]), str(run["skipped"]),
                             str(run["xfailed"]), str(run["xpassed"]), str(run["deselected"]),
                             "" if run["exit"] is None else str(run["exit"]), ";".join(run["session"])))
    return rows


def classify(families, expect, ceiling, baseline_passed, moving, expired=()):
    """Compare candidate results, keyed (family, id). Returns a dict of result lists."""
    ran_failed, ran_passed, ran_xfail, messages = {}, set(), set(), {}
    for family, jobs in families.items():
        for job in jobs:
            for status, nodeid, message in job["rows"]:
                key = (family, nodeid)
                if status in PASSING:
                    ran_passed.add(key)
                    if status == "XFAIL":
                        ran_xfail.add(key)
                else:
                    ran_failed[key] = status
                    messages.setdefault(key, []).append(message)
    ran_passed -= set(ran_failed)  # a teardown error after a pass is a failure
    result = {"new": [], "moving": [], "lost": [], "ratchet": [], "known": 0}
    expired_keys = {(f, n): (g, e) for g, f, n, e in expired}
    for key in sorted(ran_failed):
        verdict = moving_verdict(key[0], key[1], messages[key], moving)
        if verdict is not None:
            group, matched = verdict
            (result["moving"] if matched else result["new"]).append(
                key + ((f"moving group {group}",) if matched else (f"member of moving group {group} failed with another message: {messages[key][0][:120]!r}",)))
        elif key in expired_keys:
            group, until = expired_keys[key]
            result["new"].append(key + (f"member of moving group {group} expired {until}: {messages[key][0][:120]!r}",))
        elif key in ceiling:
            result["known"] += 1
        else:
            result["new"].append(key + (messages[key][0][:120],))
    for key in sorted((ran_xfail - set(ran_failed)) & baseline_passed):
        # It passed on the baseline and is now expected to fail: an xfail marker added to hide a failure.
        result["new"].append(key + ("passed on the baseline, now XFAIL (an xfail marker was added)",))
    for key in sorted(ceiling):
        if key in ran_passed and key not in ran_xfail:
            result["ratchet"].append(key)
    present = {family for family in expect if families.get(family)} | {f for f in families if f not in expect}
    for key in sorted(baseline_passed - ran_passed - set(ran_failed)):
        if key[0] in present:
            result["lost"].append(key)
    return result


def write_tsv(path: Path, header, rows):
    path.write_text("\n".join(["\t".join(header)] + ["\t".join(r) for r in rows]) + "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("logdir", nargs="+", help="a run's log archive, unpacked (the CI run's and the Lanes run's)")
    ap.add_argument("--ceiling", required=True, help="ci/agent-ceiling.tsv: job<TAB>id[<TAB>note]")
    ap.add_argument("--baseline", help="ci/agent-baseline-passed.tsv: job<TAB>id of tests that passed on the baseline run")
    ap.add_argument("--base-ceiling", help="the base branch's ceiling; any entry the ceiling has and this lacks fails")
    ap.add_argument("--moving", help="ci/agent-moving-groups.tsv: group<TAB>job family<TAB>exact id<TAB>message regex")
    ap.add_argument("--baseline-counts", metavar="FILE",
                    help="ci/agent-baseline-counts.tsv: per-invocation result-line counts of the baseline run "
                         "(default: agent-baseline-counts.tsv beside --baseline, when it exists)")
    ap.add_argument("--expect-jobs", default=DEFAULT_EXPECT,
                    help=f"families that must be present and sound; NAME:N is N shards (default: {DEFAULT_EXPECT}). "
                         "Every other job in the archive that ran pytest is gated too")
    ap.add_argument("--out", help="directory for report.txt, new.tsv, lost.tsv and RATCHET.tsv")
    ap.add_argument("--write-passed", metavar="FILE", help="write the passed list of these logs (a baseline) and exit")
    ap.add_argument("--write-counts", metavar="FILE",
                    help="with --write-passed, also write per-invocation baseline counts to this file")
    a = ap.parse_args(argv)
    logdirs = [Path(d) for d in a.logdir]
    try:
        for logdir in logdirs:
            if not logdir.is_dir():
                raise OSError(f"{logdir} is not a directory")
        families = load_jobs(logdirs)
        expect = parse_expect(a.expect_jobs)
        if a.write_passed:
            failing = {(f, n) for f, jobs in families.items() for j in jobs for s, n, _ in j["rows"] if s not in PASSING}
            passed = sorted({(f, n) for f, jobs in families.items() for j in jobs for s, n, _ in j["rows"]
                             if s == "PASSED" and (f, n) not in failing})
            write_tsv(Path(a.write_passed), PASSED_HEADER, passed)
            print(f"wrote {len(passed)} passed ids to {a.write_passed}")
            if a.write_counts:
                rows = counts_rows(families)
                write_tsv(Path(a.write_counts), COUNTS_HEADER, rows)
                print(f"wrote {len(rows)} invocation counts to {a.write_counts}")
            return 0
        ceiling_rows = read_tsv(Path(a.ceiling), CEILING_HEADER)
        ceiling = {(r[0], r[1]) for r in ceiling_rows}
        baseline = {(r[0], r[1]) for r in read_tsv(Path(a.baseline), PASSED_HEADER)} if a.baseline else set()
        counts_path = Path(a.baseline_counts) if a.baseline_counts else None
        if counts_path is None and a.baseline:
            sibling = Path(a.baseline).parent / Path(a.baseline).name.replace("passed", "counts")
            if sibling.name != Path(a.baseline).name and sibling.is_file():
                counts_path = sibling
        baseline_counts = read_counts(counts_path) if counts_path else None
        base_ceiling = ({(r[0], r[1]) for r in read_tsv(Path(a.base_ceiling), CEILING_HEADER)}
                        if a.base_ceiling else None)
        moving, expired = read_moving(Path(a.moving)) if a.moving else ([], [])
    except (OSError, ValueError) as e:
        print(f"agent-ceiling-compare: {e}", file=sys.stderr)
        return 2
    if not a.baseline:
        print("agent-ceiling-compare: no --baseline given; lost ids are NOT checked", file=sys.stderr)
    if baseline_counts is None:
        print("agent-ceiling-compare: no baseline counts given; runs without summary rows must report "
              "no skipped/xfailed/xpassed tests", file=sys.stderr)

    out = []
    out.append("expected jobs: " + ", ".join(f"{f} ({n} shards)" if n else f for f, n in expect.items()))
    for family, jobs in sorted(families.items()):
        for job in sorted(jobs, key=lambda j: j["name"]):
            gated = "gated" if family in expect or job["has_pytest"] else "not gated"
            c = job["counts"]
            line = "NO RESULT LINE" if c is None else f"{c[0]} failed, {c[1]} errors, {c[2]} passed; {len(job['rows'])} rows"
            out.append(f"  {family} | {job['name']} | {gated} | {line}")
    notes = []
    problems = check_jobs(families, expect, baseline_counts, notes)
    result = classify(families, expect, ceiling, baseline, moving, expired)
    grown = sorted(ceiling - base_ceiling) if base_ceiling is not None else []

    out.append("")
    out.append(f"bad jobs: {len(problems)}")
    out += [f"  FAIL {p}" for p in problems]
    out.append(f"new failures: {len(result['new'])}")
    out += [f"  FAIL {f} | {n} | {why}" for f, n, why in result["new"][:200]]
    out.append(f"lost ids (passed on the baseline, did not run): {len(result['lost'])}")
    out += [f"  FAIL {f} | {n}" for f, n in result["lost"][:50]]
    if len(result["lost"]) > 50:
        out.append(f"  ... {len(result['lost']) - 50} more in lost.tsv")
    if a.base_ceiling:
        out.append(f"ceiling entries added over the base: {len(grown)}")
        out += [f"  FAIL {f} | {n}" for f, n in grown[:50]]
    else:
        out.append("ceiling growth: not checked (no --base-ceiling)")
    out.append(f"failing on the ceiling (known): {result['known']}")
    out += [f"EXPIRED moving group {g} ({f} | {n}) expired {e}: its members fail as new failures" for g, f, n, e in sorted(set(expired))]
    out.append(f"moving-group members failing with their group's message: {len(result['moving'])}")
    out += [f"  moving {f} | {n} | {why}" for f, n, why in result["moving"]]
    out.append(f"ratchet candidates (on the ceiling, now passing): {len(result['ratchet'])}")
    out += [f"  ratchet {f} | {n}" for f, n in result["ratchet"][:50]]
    out.append(f"runs held to their baseline counts row (they print summary rows the baseline run did not): {len(notes)}")
    out += [f"  COUNTS-BOUND {n}" for n in notes]
    failed = bool(problems or result["new"] or result["lost"] or grown)
    out.append("")
    out.append("RESULT: FAIL" if failed else "RESULT: PASS")
    text = "\n".join(out) + "\n"
    if a.out:
        d = Path(a.out)
        d.mkdir(parents=True, exist_ok=True)
        (d / "report.txt").write_text(text)
        write_tsv(d / "new.tsv", ("job", "id", "why"), [tuple(r) for r in result["new"]])
        write_tsv(d / "lost.tsv", PASSED_HEADER, result["lost"])
        write_tsv(d / "RATCHET.tsv", PASSED_HEADER, result["ratchet"])
    sys.stdout.write(text)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
