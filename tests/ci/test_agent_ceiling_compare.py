"""scripts/ci/agent_ceiling_compare.py: the Agent's ceiling comparison fails closed.

Each case builds a small log archive (one `<N>_<job>.txt` per job, GitHub timestamps on every line) and compares it
with a ceiling and a baseline pass list.
"""
import datetime as _dt
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("agent_ceiling_compare", ROOT / "scripts/ci/agent_ceiling_compare.py")
cmp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cmp)

EXPECT = "unit:2,opt-in"
SPACED = "tests/t_params.py::test_map[z-image-{'prompt': 'a b'}-x - y]"
SUB = "tests/t_sub.py::TestS::test_each"
BASE_PASSED = {
    "unit shard 1 _ 2 (ubuntu-latest)": ["tests/a.py::test_one", "tests/a.py::test_two", SUB],
    "unit shard 2 _ 2 (ubuntu-latest)": ["tests/b.py::test_one"],
    "opt-in": ["tests/o.py::test_one"],
}
BASE_FAILED = {
    "unit shard 1 _ 2 (ubuntu-latest)": [(SPACED, "AssertionError: boom"), (f"{SUB} SUBFAILED(i=2)", "")],
    "unit shard 2 _ 2 (ubuntu-latest)": [("tests/b.py::test_red", "ValueError: red")],
    "opt-in": [],
}
# An inner run as real logs show it: a test's captured output, in the outer run's PASSES section, with its own header.
INNER = (
    "=========== PASSES ===========\n"
    "____ test_runs_pytest ____\n"
    "=========== test session starts ===========\n"
    "=========== short test summary info ===========\n"
    "FAILED test_case.py::test_printed_by_a_test - inner run\n"
    "= 1 failed in 0.1s =\n"
)


def job_log(passed, failed, *, final=True, rows_drop=0, inner=False):
    """One job's log as pytest -rA prints it, with GitHub's timestamp on each line."""
    lines = ["tests/x.py::test_progress PASSED [  1%]"]
    if inner:
        lines += INNER.splitlines()
    lines += [f"{nid} [ 50%]" for nid, _ in failed if " SUBFAILED(" in nid]
    lines.append("=========== short test summary info ===========")
    lines += [f"PASSED {nid}" for nid in passed]
    summary_failed = [(n, m) for n, m in failed if " SUBFAILED(" not in n]
    rows = [f"FAILED {n}" + (f" - {m}" if m else "") for n, m in summary_failed]
    lines += rows[:len(rows) - rows_drop] if rows_drop else rows
    n_failed = len(failed)
    if final:
        lines.append(f"= {n_failed} failed, {len(passed)} passed, 5 deselected in 3.00s =" if (n_failed or passed)
                     else "= no tests ran in 0.01s =")
    lines.append("Post job cleanup.")
    return "\n".join(f"2026-11-24T08:00:{i % 60:02d}.1234567Z {line}" for i, line in enumerate(lines)) + "\n"


def write_archive(root, passed=None, failed=None, **per_job):
    """per_job maps a job name to kwargs for job_log; a job mapped to None is left out of the archive."""
    passed = BASE_PASSED if passed is None else passed
    failed = BASE_FAILED if failed is None else failed
    root.mkdir(parents=True, exist_ok=True)
    for index, name in enumerate(passed):
        if per_job.get(name, {}) is None:
            continue
        (root / f"{index}_{name}.txt").write_text(job_log(passed[name], failed.get(name, []), **per_job.get(name, {})))
    (root / "9_unit.txt").write_text("2026-11-24T08:00:00.1Z the aggregate job runs no tests\n")
    return root


def tsv(path, header, rows, comment="# a comment\n"):
    path.write_text(comment + "\t".join(header) + "\n" + "".join("\t".join(r) + "\n" for r in rows))
    return path


@pytest.fixture
def files(tmp_path):
    family = lambda job: "opt-in" if job == "opt-in" else "unit"  # noqa: E731
    ceiling = [(family(j), n) for j, ids in BASE_FAILED.items() for n, _ in ids]
    baseline = sorted((family(j), n) for j, ids in BASE_PASSED.items() for n in ids)
    return {
        "ceiling": tsv(tmp_path / "ceiling.tsv", ("job", "id"), sorted(ceiling)),
        "baseline": tsv(tmp_path / "baseline.tsv", ("job", "id"), baseline),
        "tmp": tmp_path,
    }


def run(files, archive, capsys, *extra):
    argv = [str(archive), "--ceiling", str(files["ceiling"]), "--baseline", str(files["baseline"]),
            "--expect-jobs", EXPECT, *extra]
    code = cmp.main(argv)
    return code, capsys.readouterr().out


def test_an_unchanged_tree_passes(files, capsys):
    code, out = run(files, write_archive(files["tmp"] / "cand"), capsys)
    assert code == 0, out
    assert "RESULT: PASS" in out and "new failures: 0" in out and "lost ids" in out
    assert "expected jobs: unit (2 shards), opt-in" in out


def test_inner_pytest_output_spaces_and_subtests_are_read_correctly(files, capsys):
    archive = write_archive(files["tmp"] / "cand", **{"unit shard 1 _ 2 (ubuntu-latest)": {"inner": True}})
    code, out = run(files, archive, capsys)
    assert code == 0, out  # test_printed_by_a_test is not counted; the spaced id and the SUBFAILED id are on the ceiling
    assert "test_printed_by_a_test" not in out


def test_one_passing_test_turning_red_fails(files, capsys):
    failed = {**BASE_FAILED, "opt-in": [("tests/o.py::test_one", "AssertionError: now red")]}
    passed = {**BASE_PASSED, "opt-in": ["tests/o.py::test_other"]}
    archive = write_archive(files["tmp"] / "cand", passed=passed, failed=failed)
    code, out = run(files, archive, capsys)
    assert code == 1
    assert "FAIL opt-in | tests/o.py::test_one | AssertionError: now red" in out


def test_a_new_failing_subtest_fails(files, capsys):
    failed = {**BASE_FAILED}
    failed["unit shard 1 _ 2 (ubuntu-latest)"] = BASE_FAILED["unit shard 1 _ 2 (ubuntu-latest)"] + [(f"{SUB} SUBFAILED(i=3)", "")]
    code, out = run(files, write_archive(files["tmp"] / "cand", failed=failed), capsys)
    assert code == 1 and f"{SUB} SUBFAILED(i=3)" in out


def test_a_lost_id_fails(files, capsys):
    passed = {**BASE_PASSED, "unit shard 2 _ 2 (ubuntu-latest)": ["tests/b.py::test_new_name"]}  # test_one is gone
    code, out = run(files, write_archive(files["tmp"] / "cand", passed=passed), capsys)
    assert code == 1
    assert "FAIL unit | tests/b.py::test_one" in out


def test_a_cancelled_shard_fails(files, capsys):
    archive = write_archive(files["tmp"] / "cand", **{"unit shard 2 _ 2 (ubuntu-latest)": {"final": False}})
    code, out = run(files, archive, capsys)
    assert code == 1
    assert "no final pytest result line" in out


def test_a_shard_missing_from_the_archive_fails(files, capsys):
    archive = write_archive(files["tmp"] / "cand", **{"unit shard 2 _ 2 (ubuntu-latest)": None})
    code, out = run(files, archive, capsys)
    assert code == 1
    assert "unit shard 2 of 2: absent from the archive" in out


def test_a_truncated_summary_fails(files, capsys):
    archive = write_archive(files["tmp"] / "cand", **{"unit shard 1 _ 2 (ubuntu-latest)": {"rows_drop": 1}})
    code, out = run(files, archive, capsys)
    assert code == 1
    assert "truncated or misread summary" in out


def test_zero_tests_fails(files, capsys):
    passed = {**BASE_PASSED, "opt-in": []}
    failed = {**BASE_FAILED, "opt-in": []}
    code, out = run(files, write_archive(files["tmp"] / "cand", passed=passed, failed=failed), capsys)
    assert code == 1
    assert "zero tests ran" in out


def test_a_grown_ceiling_fails_and_a_shrunk_one_does_not(files, capsys):
    archive = write_archive(files["tmp"] / "cand")
    base = files["ceiling"].read_text().splitlines()
    base_file = files["tmp"] / "base-ceiling.tsv"
    base_file.write_text("\n".join(base[:-1]) + "\n")  # the base lacks the last entry: the candidate's ceiling grew
    code, out = run(files, archive, capsys, "--base-ceiling", str(base_file))
    assert code == 1 and "ceiling entries added over the base: 1" in out
    base_file.write_text("\n".join(base) + "\nunit\ttests/gone.py::test_x\n")  # the candidate removed one: fine
    code, out = run(files, archive, capsys, "--base-ceiling", str(base_file))
    assert code == 0, out


def test_a_test_that_moves_between_shards_is_no_change(files, capsys):
    passed = {**BASE_PASSED}
    passed["unit shard 1 _ 2 (ubuntu-latest)"] = [i for i in BASE_PASSED["unit shard 1 _ 2 (ubuntu-latest)"] if i != "tests/a.py::test_two"]
    passed["unit shard 2 _ 2 (ubuntu-latest)"] = BASE_PASSED["unit shard 2 _ 2 (ubuntu-latest)"] + ["tests/a.py::test_two"]
    failed = {**BASE_FAILED}
    moved = BASE_FAILED["unit shard 1 _ 2 (ubuntu-latest)"][0]
    failed["unit shard 1 _ 2 (ubuntu-latest)"] = BASE_FAILED["unit shard 1 _ 2 (ubuntu-latest)"][1:]
    failed["unit shard 2 _ 2 (ubuntu-latest)"] = BASE_FAILED["unit shard 2 _ 2 (ubuntu-latest)"] + [moved]
    code, out = run(files, write_archive(files["tmp"] / "cand", passed=passed, failed=failed), capsys)
    assert code == 0, out


def test_ratchet_candidates_are_reported_and_written_but_do_not_fail(files, capsys):
    failed = {**BASE_FAILED, "unit shard 2 _ 2 (ubuntu-latest)": []}
    passed = {**BASE_PASSED}
    passed["unit shard 2 _ 2 (ubuntu-latest)"] = BASE_PASSED["unit shard 2 _ 2 (ubuntu-latest)"] + ["tests/b.py::test_red"]
    out_dir = files["tmp"] / "out"
    code, out = run(files, write_archive(files["tmp"] / "cand", passed=passed, failed=failed), capsys, "--out", str(out_dir))
    assert code == 0, out
    assert "ratchet candidates (on the ceiling, now passing): 1" in out
    assert (out_dir / "RATCHET.tsv").read_text().splitlines() == ["job\tid", "unit\ttests/b.py::test_red"]


def moving_file(files):
    return tsv(files["tmp"] / "moving.tsv", ("group", "job family", "id", "message regex"),
               [("flaky", "opt-in", "tests/m.py::test_member", "listener owner")], comment="# moving\n")


def test_a_moving_group_member_with_its_message_is_moving_not_new(files, capsys):
    failed = {**BASE_FAILED, "opt-in": [("tests/m.py::test_member", "AdapterError: not the listener owner")]}
    code, out = run(files, write_archive(files["tmp"] / "cand", failed=failed), capsys, "--moving", str(moving_file(files)))
    assert code == 0, out
    assert "moving opt-in | tests/m.py::test_member | moving group flaky" in out


def test_a_moving_group_member_with_another_message_is_new(files, capsys):
    failed = {**BASE_FAILED, "opt-in": [("tests/m.py::test_member", "KeyError: something else")]}
    code, out = run(files, write_archive(files["tmp"] / "cand", failed=failed), capsys, "--moving", str(moving_file(files)))
    assert code == 1
    assert "member of moving group flaky failed with another message" in out


def test_unreadable_inputs_exit_2(files, capsys):
    assert cmp.main([str(files["tmp"] / "nope"), "--ceiling", str(files["ceiling"])]) == 2
    capsys.readouterr()


def test_write_passed_lists_only_ids_that_passed_and_did_not_fail(files, capsys):
    archive = write_archive(files["tmp"] / "cand")
    target = files["tmp"] / "passed.tsv"
    assert cmp.main([str(archive), "--ceiling", str(files["ceiling"]), "--expect-jobs", EXPECT, "--write-passed", str(target)]) == 0
    rows = target.read_text().splitlines()
    assert rows[0] == "job\tid" and "unit\ttests/a.py::test_one" in rows and "opt-in\ttests/o.py::test_one" in rows


def test_a_passing_test_turned_xfail_fails(files, capsys):
    archive = write_archive(files["tmp"] / "cand")
    log = next(archive.glob("*_opt-in.txt"))
    log.write_text(log.read_text().replace("PASSED tests/o.py::test_one", "XFAIL tests/o.py::test_one - hidden"))
    code, out = run(files, archive, capsys)
    assert code == 1, out
    assert "tests/o.py::test_one | passed on the baseline, now XFAIL" in out


def test_a_deselected_or_skipped_test_is_a_lost_id(files, capsys):
    archive = write_archive(files["tmp"] / "cand")
    log = next(archive.glob("*_opt-in.txt"))
    log.write_text(log.read_text().replace("PASSED tests/o.py::test_one", "SKIPPED [1] tests/o.py:3: skipped"))
    code, out = run(files, archive, capsys)
    assert code == 1, out
    assert "FAIL opt-in | tests/o.py::test_one" in out


def _stamp(text):
    return "".join(f"2026-11-24T09:00:{i % 60:02d}.1Z {line}\n" for i, line in enumerate(text.splitlines()))


def _session(rows, final):
    return ("============================= test session starts ==============================\n"
            "tests/x.py::test_progress PASSED\n"
            "=========================== short test summary info ============================\n"
            + "".join(r + "\n" for r in rows) + final + "\n")


def _two_run_files(files, first_run_failure):
    """Baseline: a::one, a::two, b::three pass in one opt-in job. Candidate: the same job runs pytest twice."""
    tsv(files["baseline"], ("job", "id"), [("opt-in", "tests/a.py::test_one"), ("opt-in", "tests/a.py::test_two"),
                                           ("opt-in", "tests/b.py::test_three")])
    tsv(files["ceiling"], ("job", "id"), [])
    run1 = ["PASSED tests/a.py::test_one",
            "FAILED tests/a.py::test_two - boom" if first_run_failure else "PASSED tests/a.py::test_two"]
    final1 = "= 1 failed, 1 passed in 0.10s =" if first_run_failure else "= 2 passed in 0.10s ="
    return run1, final1


def test_a_failure_in_the_first_of_two_sequential_runs_counts(files, capsys):
    # The Release 16 Lead's probe: run 1 (PASSED a::one, FAILED a::two), then run 2 (PASSED b::three).
    run1, final1 = _two_run_files(files, first_run_failure=True)
    archive = files["tmp"] / "cand"
    archive.mkdir()
    log = _session(run1, final1) + _session(["PASSED tests/b.py::test_three"], "= 1 passed in 0.10s =")
    (archive / "0_opt-in.txt").write_text(_stamp(log))
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
    assert code == 1, out
    assert "FAIL opt-in | tests/a.py::test_two | boom" in out
    assert "1 failed, 0 errors, 2 passed" in out  # both runs' result lines are summed


def test_two_github_pytest_steps_are_both_read(files, capsys):
    run1, final1 = _two_run_files(files, first_run_failure=True)
    archive = files["tmp"] / "cand"
    archive.mkdir()
    log = ("##[group]Run python -m pytest -q -m first\n" + _session(run1, final1).split("\n", 1)[1]
           + "##[group]Run python -m pytest -q -m second\n"
           + _session(["PASSED tests/b.py::test_three"], "= 1 passed in 0.10s =").split("\n", 1)[1])
    (archive / "0_opt-in.txt").write_text(_stamp(log))
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
    assert code == 1, out
    assert "FAIL opt-in | tests/a.py::test_two | boom" in out


def test_a_failure_in_an_early_repeat_counts(files, capsys):
    run1, final1 = _two_run_files(files, first_run_failure=True)
    archive = files["tmp"] / "cand"
    archive.mkdir()
    ok = ["PASSED tests/a.py::test_one", "PASSED tests/a.py::test_two", "PASSED tests/b.py::test_three"]
    log = ("##[group]Run set +e\n"
           "repeat=\"${INPUT_REPEAT:-1}\"\n"
           "===== selection 1 of 2: tests='tests/a.py' =====\n" + _session(run1 + ["PASSED tests/b.py::test_three"], final1.replace("1 passed", "2 passed"))
           + "===== selection 2 of 2: tests='tests/a.py' =====\n" + _session(ok, "= 3 passed in 0.10s ="))
    (archive / "0_opt-in.txt").write_text(_stamp(log))
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
    assert code == 1, out
    assert "FAIL opt-in | tests/a.py::test_two | boom" in out


def test_an_inner_run_with_its_own_session_header_is_not_a_run(files, capsys):
    run1, final1 = _two_run_files(files, first_run_failure=False)
    archive = files["tmp"] / "cand"
    archive.mkdir()
    inner = _session(["FAILED tests/inner.py::test_printed - inner"], "= 1 failed in 0.01s =")
    log = ("============================= test session starts ==============================\n"
           + inner + "=========================== short test summary info ============================\n"
           "PASSED tests/a.py::test_one\nPASSED tests/a.py::test_two\nPASSED tests/b.py::test_three\n"
           "= 3 passed in 0.30s =\n")
    (archive / "0_opt-in.txt").write_text(_stamp(log))
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
    assert code == 0, out
    assert "test_printed" not in out


def test_a_session_that_never_ends_or_a_github_cancel_fails(files, capsys):
    run1, final1 = _two_run_files(files, first_run_failure=False)
    for name, tail in (("open", "============================= test session starts ==============================\nPASSED tests/z.py::test_cut\n"),
                       ("cancel", "##[error]The operation was canceled.\n")):
        archive = files["tmp"] / name
        archive.mkdir()
        log = _session(run1 + ["PASSED tests/b.py::test_three"], "= 3 passed in 0.10s =") + tail
        (archive / "0_opt-in.txt").write_text(_stamp(log))
        code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
        assert code == 1, (name, out)
        assert "truncated" in out or "cancelled" in out, out


def test_two_headerless_runs_are_each_read_and_an_inner_one_in_a_report_section_is_not(files, capsys):
    # The Release 16 Lead's follow-up: two concatenated pytest -q runs (no session headers) are both read.
    run1, final1 = _two_run_files(files, first_run_failure=True)
    sumh = "=========================== short test summary info ============================\n"
    two = sumh + "PASSED tests/a.py::test_one\nFAILED tests/a.py::test_two - boom\n" + final1 + "\n" \
        + sumh + "PASSED tests/b.py::test_three\n= 1 passed in 0.10s =\n"
    inner_q = ("=================================== PASSES ===================================\n"
               "____ test_x ____\n" + "FAILED tests/inner.py::test_printed - x\n= 1 failed in 0.01s =\n"
               + sumh + "PASSED tests/a.py::test_one\nPASSED tests/a.py::test_two\nPASSED tests/b.py::test_three\n"
               "= 3 passed in 0.30s =\n")
    for name, log, want in (("two", two, 1), ("inner", inner_q, 0)):
        archive = files["tmp"] / name
        archive.mkdir()
        (archive / "0_opt-in.txt").write_text(_stamp(log))
        code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
        assert code == want, (name, out)
        if name == "two":
            assert "FAIL opt-in | tests/a.py::test_two | boom" in out
        else:
            assert "test_printed" not in out


def test_an_inner_run_printed_outside_report_sections_fails_closed(files, capsys):
    # Without a session header or a report section, an inner -q run looks like a run of its own: its failure is
    # counted (a false red), never hidden.
    archive = files["tmp"] / "cand"
    archive.mkdir()
    sumh = "=========================== short test summary info ============================\n"
    log = (sumh + "FAILED tests/inner.py::test_printed - x\n= 1 failed in 0.01s =\n" + sumh
           + "PASSED tests/o.py::test_one\n= 1 passed in 0.10s =\n")
    (archive / "0_opt-in.txt").write_text(_stamp(log))
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
    assert code == 1 and "tests/inner.py::test_printed" in out, out


def _optin_archive(files, name, rows, final):
    archive = files["tmp"] / name
    archive.mkdir()
    (archive / "0_opt-in.txt").write_text(_stamp(_session(rows, final)))
    return archive


def test_an_inner_run_in_captured_stdout_is_not_a_run(files, capsys):
    # Unit shard 7 at f7efe996: tests/test_focused_proof.py's inner runs print in a failure's Captured stdout
    # block, with no session header of their own, and must not close (or add a pass to) the outer run.
    _two_run_files(files, False)
    tsv(files["ceiling"], ("job", "id"), [("opt-in", "tests/z.py::test_outer")])
    archive = files["tmp"] / "cand"
    archive.mkdir()
    log = ("============================= test session starts ==============================\n"
           "tests/x.py::test_progress PASSED\n"
           "=================================== FAILURES ===================================\n"
           "____ test_outer ____\n"
           "E AssertionError\n"
           "----------------------------- Captured stdout call -----------------------------\n"
           "Running tests/test_example.py\n"
           "1 deselected in 0.01s\n"
           ". [100%]\n"
           "==================================== PASSES ====================================\n"
           "=========================== short test summary info ============================\n"
           "PASSED tests/test_example.py::test_plain\n"
           "1 passed, 3 deselected in 0.01s\n"
           "----------------------------- Captured stderr call -----------------------------\n"
           "tests/test_example.py::test_marked: no test ran\n"
           "____ test_next ____\n"
           "E AssertionError\n"
           "=========================== short test summary info ============================\n"
           "PASSED tests/a.py::test_one\nPASSED tests/a.py::test_two\nPASSED tests/b.py::test_three\n"
           "FAILED tests/z.py::test_outer - boom\n"
           "= 1 failed, 3 passed in 0.30s =\n")
    (archive / "0_opt-in.txt").write_text(_stamp(log))
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
    assert code == 0, out
    assert "1 failed, 0 errors, 3 passed" in out and "bad jobs: 0" in out
    assert "test_plain" not in out


def test_a_bom_prefixed_passed_summary_row_is_counted(files, capsys):
    _two_run_files(files, False)
    archive = files["tmp"] / "cand"
    archive.mkdir()
    rows = ["PASSED tests/a.py::test_one", "PASSED tests/a.py::test_two", "PASSED tests/b.py::test_three"]
    stamped = _stamp(_session(rows, "= 3 passed in 0.10s ="))
    lines = [("\ufeff" + line) if line.endswith("PASSED tests/a.py::test_two") else line
             for line in stamped.splitlines()]
    (archive / "0_opt-in.txt").write_text("\n".join(lines) + "\n")
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
    assert code == 0, out


def test_a_wrapped_summary_message_extends_the_row_message(files, capsys):
    _two_run_files(files, False)
    tsv(files["baseline"], ("job", "id"), [("opt-in", "tests/a.py::test_one")])
    rows = ["PASSED tests/a.py::test_one",
            "FAILED tests/m.py::test_member - AssertionError: Regex pattern did not match.",
            "  Expected regex: 'timeline not found'",
            "  Actual message: 'listener owner'",
            "SKIPPED [1] tests/m.py:9: skipped thing",
            "A skip must come from a lane"]
    archive = _optin_archive(files, "cand", rows, "= 1 failed, 1 passed in 0.10s =")
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in", "--moving", str(moving_file(files)))
    assert code == 0, out
    assert "moving opt-in | tests/m.py::test_member | moving group flaky" in out


def test_a_passes_section_run_without_a_summary_is_read(files, capsys):
    # A header-less -rP step (the Windows step at f7efe996): a PASSES section, then its final result line, and
    # no short summary. The run counts; a failure count with no summary rows is a bad job, never a pass.
    tsv(files["baseline"], ("job", "id"), [])
    tsv(files["ceiling"], ("job", "id"), [])

    def archive_for(name, final):
        archive = files["tmp"] / name
        archive.mkdir()
        log = ("..................... [100%]\n"
               "==================================== PASSES ====================================\n"
               "____ test_x ____\n"
               "----------------------------- Captured stdout call -----------------------------\n"
               "hello\n" + final + "\n")
        (archive / "0_opt-in.txt").write_text(_stamp(log))
        return archive

    code, out = run(files, archive_for("ok", "21 passed in 28.39s"), capsys, "--expect-jobs", "opt-in")
    assert code == 0, out
    assert "0 failed, 0 errors, 21 passed" in out
    code, out = run(files, archive_for("bad", "1 failed, 20 passed in 28.39s"), capsys, "--expect-jobs", "opt-in")
    assert code == 1
    assert "truncated or misread summary" in out


def counts_file(files, rows):
    return tsv(files["tmp"] / "counts.tsv", cmp.COUNTS_HEADER, rows)


def test_a_run_without_summary_rows_is_counted_by_its_result_line(files, capsys):
    # The installed-wheel shape: a -q run with no -rA, so no per-test rows. Its result line is read and held to
    # the baseline counts: a failure count fails the row check, a new skipped/xfailed count fails either with
    # baseline counts (more than the baseline) or without them (any at all), and fewer passed than the baseline
    # fails with baseline counts.
    tsv(files["baseline"], ("job", "id"), [])
    tsv(files["ceiling"], ("job", "id"), [])

    def archive_for(name, final):
        archive = files["tmp"] / name
        archive.mkdir()
        (archive / "0_opt-in.txt").write_text(_stamp("... [100%]\n" + final + "\n"))
        return archive

    code, out = run(files, archive_for("ok", "= 3 passed, 56 deselected in 2.61s ="), capsys, "--expect-jobs", "opt-in")
    assert code == 0, out
    assert "0 failed, 0 errors, 3 passed" in out
    code, out = run(files, archive_for("bad", "= 1 failed, 2 passed in 2.61s ="), capsys, "--expect-jobs", "opt-in")
    assert code == 1
    assert "truncated or misread summary" in out
    code, out = run(files, archive_for("skip", "= 2 passed, 1 skipped, 56 deselected in 2.61s ="), capsys,
                    "--expect-jobs", "opt-in")
    assert code == 1
    assert "without summary rows reports skipped 1" in out
    counts = counts_file(files, [("opt-in", "opt-in", "0", "0", "3", "0", "0", "0", "0", "0", "56", "", "")])
    code, out = run(files, archive_for("ok2", "= 3 passed, 56 deselected in 2.61s ="), capsys,
                    "--expect-jobs", "opt-in", "--baseline-counts", str(counts))
    assert code == 0, out
    code, out = run(files, archive_for("fewer", "= 2 passed, 57 deselected in 2.61s ="), capsys,
                    "--expect-jobs", "opt-in", "--baseline-counts", str(counts))
    assert code == 1
    assert "passed 2 < baseline 3" in out and "result-line counts vs baseline" in out


def _steps_archive(files, name, *, bare_rows=False, drop_first_summary=False, drop_third=False):
    """One GitHub job (`installed wheel` shape) with three pytest steps: a -rA step, a -q step without rows and
    a -rP step (a PASSES section, no summary). bare_rows adds the summary rows those two steps print once they
    gain -rA, with unchanged counts."""
    archive = files["tmp"] / name
    archive.mkdir()
    rows = ["PASSED tests/a.py::test_one", "PASSED tests/a.py::test_two"]
    summary = "=========================== short test summary info ============================\n"
    first = "============================= test session starts ==============================\n" \
        + ("" if drop_first_summary else summary + "".join(r + "\n" for r in rows)) + "= 2 passed in 0.10s =\n"
    second = "... [100%]\n" + (summary + "PASSED tests/i.py::test_one\nPASSED tests/i.py::test_two\n"
                               "PASSED tests/i.py::test_three\n" if bare_rows else "") \
        + "= 3 passed, 56 deselected in 2.61s =\n"
    third = ("..................... [100%]\n==================================== PASSES ====================================\n"
             "____ test_x ____\n----------------------------- Captured stdout call -----------------------------\nhello\n"
             + (summary + "".join(f"PASSED tests/w.py::test_{i}\n" for i in range(21)) if bare_rows else "")
            + "21 passed in 28.39s\n")
    log = "##[group]Run python -m pytest -q -rA\n" + first + "##[group]Run pytest -q -m installed\n" + second
    if not drop_third:
        log += "##[group]Run python -m pytest -q tests/w.py -rP\n" + third
    (archive / "5_installed wheel.txt").write_text(_stamp(log))
    return archive


def _steps_counts(files, second=(0, 3, 0, 0, 0, 0, 56), third=(0, 21, 0, 0, 0, 0, 0)):
    """Baseline counts of _steps_archive: the first step with rows, the other two without."""
    rows = [("installed wheel", "installed wheel", "0", "1", "2", "0", "0", "0", "0", "0", "0", "", "")]
    for index, (summary, passed, failed, errors, skipped, xfailed, deselected) in ((1, second), (2, third)):
        rows.append(("installed wheel", "installed wheel", str(index), str(summary), str(passed), str(failed),
                     str(errors), str(skipped), str(xfailed), "0", str(deselected), "", ""))
    return counts_file(files, rows)


def _run_steps(files, capsys, archive, counts):
    family = "installed wheel"
    baseline = sorted((family, f"tests/a.py::test_{n}") for n in ("one", "two"))
    tsv(files["baseline"], ("job", "id"), baseline)
    tsv(files["ceiling"], ("job", "id"), [])
    code, out = run(files, archive, capsys, "--expect-jobs", "installed wheel", "--baseline-counts", str(counts))
    return code, out


def test_a_step_that_gains_summary_rows_passes_only_on_exactly_unchanged_counts(files, capsys):
    # The f7efe996 logs: the installed-wheel -q step and the Windows -rP step print no rows, and both gain -rA.
    counts = _steps_counts(files)
    code, out = _run_steps(files, capsys, _steps_archive(files, "bare"), counts)
    assert code == 0, out
    assert "COUNTS-BOUND" not in out
    code, out = _run_steps(files, capsys, _steps_archive(files, "rows", bare_rows=True), counts)
    assert code == 0, out  # (a) rows gained, counts unchanged
    assert "runs held to their baseline counts row (they print summary rows the baseline run did not): 2" in out
    assert "COUNTS-BOUND installed wheel: run 2 prints summary rows the baseline run did not" in out
    assert "COUNTS-BOUND installed wheel: run 3 prints summary rows the baseline run did not" in out
    text = next(_steps_archive(files, "skipbase", bare_rows=True).glob("*.txt")).read_text()
    text = text.replace("PASSED tests/i.py::test_three", "SKIPPED [1] tests/i.py:3: no wheel")
    text = text.replace("= 3 passed, 56 deselected in 2.61s =", "= 2 passed, 1 skipped, 56 deselected in 2.61s =")
    archive = files["tmp"] / "skip"
    archive.mkdir()
    (archive / "5_installed wheel.txt").write_text(text)
    code, out = _run_steps(files, capsys, archive, counts)  # the step now skips one test (b)
    assert code == 1
    assert "run 2 prints summary rows the baseline run did not; its result-line counts must match the baseline exactly: "
    assert "skipped 1 != baseline 0" in out and "passed 2 != baseline 3" in out
    deselected = _steps_counts(files, second=(0, 3, 0, 0, 0, 0, 57))  # one more test deselected than at baseline
    code, out = _run_steps(files, capsys, _steps_archive(files, "deselected", bare_rows=True), deselected)
    assert code == 1
    assert "deselected 56 != baseline 57" in out


def test_a_step_that_had_summary_rows_and_loses_them_is_a_bad_job(files, capsys):
    # (c) the counts are unchanged and the ids that passed are still on the baseline, but the rows are gone.
    counts = _steps_counts(files)
    code, out = _run_steps(files, capsys, _steps_archive(files, "lost", drop_first_summary=True), counts)
    assert code == 1
    assert "FAIL installed wheel: run 1 lost the summary rows the baseline run printed (its ids can no longer be checked)" in out


def test_a_baseline_pytest_run_with_no_candidate_run_is_a_bad_job(files, capsys):
    counts = _steps_counts(files)
    code, out = _run_steps(files, capsys, _steps_archive(files, "gone", drop_third=True), counts)
    assert code == 1
    assert "FAIL installed wheel: baseline pytest run 3 has no run in the candidate (a pytest step was removed or its output is missing)" in out


def _fake_selection_archive(files, name, family, *, bare_rows, skipped):
    """A three-step job (a -rA step, a -q step, a -rP step) whose third step's captured stdout prints a fake
    dispatch selection line. Neither job has a dispatch step, so the line is a test's own output."""
    archive = files["tmp"] / name
    archive.mkdir()
    summary = "=========================== short test summary info ============================\n"
    head = "============================= test session starts ==============================\n"
    first = "##[group]Run python -m pytest -q -rA\n" + head + summary \
        + "PASSED tests/a.py::test_one\nPASSED tests/a.py::test_two\n= 2 passed in 0.10s =\n"
    second_rows = summary + "PASSED tests/i.py::test_one\nPASSED tests/i.py::test_two\n" \
        + ("SKIPPED [1] tests/i.py:3: no wheel\n" if skipped else "PASSED tests/i.py::test_three\n") if bare_rows else ""
    second_final = ("= 2 passed, 1 skipped, 56 deselected in 2.61s =\n" if skipped
                    else "= 3 passed, 56 deselected in 2.61s =\n")
    second = "##[group]Run pytest -q\n... [100%]\n" + second_rows + second_final
    third_rows = summary + "".join(f"PASSED tests/w.py::test_{i}\n" for i in range(21)) if bare_rows else ""
    third = ("##[group]Run python -m pytest -q tests/w.py -rP\n... [100%]\n"
             "==================================== PASSES ====================================\n____ test_x ____\n"
             "----------------------------- Captured stdout call -----------------------------\n"
             "===== selection 1 of 1: tests='tests/i.py' =====\nhello\n" + third_rows + "21 passed in 28.39s\n")
    job = "5_installed wheel.txt" if family == "installed wheel" else "1_windows-native-and-installer.txt"
    (archive / job).write_text(_stamp(first + second + third))
    return archive


def test_a_printed_selection_line_does_not_turn_off_the_counts_check(files, capsys):
    # The fake selection line in captured stdout must not exempt the job from its baseline counts: one
    # passed test turning skipped fails under -q (counts not worse) and under -rA (counts exact), in both
    # the installed-wheel and the Windows shapes, while unchanged counts still pass.
    for index, family in enumerate(("installed wheel", "windows-native-and-installer")):
        counts = counts_file(files, [(family, family, "0", "1", "2", "0", "0", "0", "0", "0", "0", "", ""),
                                     (family, family, "1", "0", "3", "0", "0", "0", "0", "0", "56", "", ""),
                                     (family, family, "2", "0", "21", "0", "0", "0", "0", "0", "0", "", "")])
        tsv(files["baseline"], ("job", "id"), [(family, "tests/a.py::test_one"), (family, "tests/a.py::test_two")])
        tsv(files["ceiling"], ("job", "id"), [])
        for bare_rows, want in ((False, "skipped 1 > baseline 0"), (True, "skipped 1 != baseline 0")):
            archive = _fake_selection_archive(files, f"cand{index}{'r' if bare_rows else 'q'}", family,
                                              bare_rows=bare_rows, skipped=True)
            code, out = run(files, archive, capsys, "--expect-jobs", family, "--baseline-counts", str(counts))
            assert code == 1, (family, bare_rows, out)
            assert want in out, (family, bare_rows, out)
        archive = _fake_selection_archive(files, f"ok{index}", family, bare_rows=False, skipped=False)
        code, out = run(files, archive, capsys, "--expect-jobs", family, "--baseline-counts", str(counts))
        assert code == 0, (family, out)


def test_a_dropped_passed_row_fails_closed(files, capsys):
    _two_run_files(files, False)
    rows = ["PASSED tests/a.py::test_one", "PASSED tests/b.py::test_three"]  # test_two's row is gone, count kept
    archive = _optin_archive(files, "cand", rows, "= 3 passed in 0.10s =")
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
    assert code == 1
    assert "truncated or misread summary" in out
    assert "FAIL opt-in | tests/a.py::test_two" in out


def test_injected_new_failure_with_consistent_result_lines_fails(files, capsys):
    _two_run_files(files, False)
    rows = ["PASSED tests/a.py::test_one", "FAILED tests/a.py::test_two - boom", "PASSED tests/b.py::test_three"]
    archive = _optin_archive(files, "cand", rows, "= 1 failed, 2 passed in 0.10s =")
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
    assert code == 1
    assert "bad jobs: 0" in out and "new failures: 1" in out
    assert "FAIL opt-in | tests/a.py::test_two | boom" in out


def test_injected_lost_id_with_consistent_result_lines_fails(files, capsys):
    _two_run_files(files, False)
    rows = ["PASSED tests/a.py::test_one", "PASSED tests/b.py::test_three"]  # test_two deleted, count adjusted
    archive = _optin_archive(files, "cand", rows, "= 2 passed in 0.10s =")
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
    assert code == 1
    assert "bad jobs: 0" in out and "lost ids (passed on the baseline, did not run): 1" in out
    assert "FAIL opt-in | tests/a.py::test_two" in out


def test_injected_truncated_job_without_a_result_line_fails(files, capsys):
    _two_run_files(files, False)
    rows = ["PASSED tests/a.py::test_one"]
    archive = _optin_archive(files, "cand", rows, "")  # the log ends before its result line
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
    assert code == 1
    assert "no final pytest result line" in out


def test_injected_ceiling_growth_over_the_base_fails(files, capsys):
    _two_run_files(files, False)
    rows = ["PASSED tests/a.py::test_one", "PASSED tests/a.py::test_two", "PASSED tests/b.py::test_three"]
    archive = _optin_archive(files, "cand", rows, "= 3 passed in 0.10s =")
    grown = files["tmp"] / "grown.tsv"
    grown.write_text(files["ceiling"].read_text() + "opt-in\ttests/gone.py::test_x\n")
    code = cmp.main([str(archive), "--ceiling", str(grown), "--baseline", str(files["baseline"]),
                     "--expect-jobs", "opt-in", "--base-ceiling", str(files["ceiling"])])
    out = capsys.readouterr().out
    assert code == 1
    assert "ceiling entries added over the base: 1" in out


def test_injected_xfail_with_consistent_result_lines_fails(files, capsys):
    _two_run_files(files, False)
    rows = ["PASSED tests/a.py::test_one", "XFAIL tests/a.py::test_two - hidden", "PASSED tests/b.py::test_three"]
    archive = _optin_archive(files, "cand", rows, "= 2 passed, 1 xfailed in 0.10s =")
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
    assert code == 1
    assert "bad jobs: 0" in out
    assert "tests/a.py::test_two | passed on the baseline, now XFAIL (an xfail marker was added)" in out


def test_a_pytest_job_outside_the_expect_list_is_gated_too(files, capsys):
    _two_run_files(files, False)
    rows = ["PASSED tests/a.py::test_one", "PASSED tests/a.py::test_two", "PASSED tests/b.py::test_three"]
    archive = _optin_archive(files, "cand", rows, "= 3 passed in 0.10s =")
    (archive / "1_windows-native-and-installer.txt").write_text(
        _stamp(_session(["PASSED tests/w.py::test_one"], "")))  # truncated: no final result line
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
    assert code == 1
    assert "no final pytest result line" in out and "windows-native-and-installer" in out
    (archive / "1_windows-native-and-installer.txt").write_text(
        _stamp(_session(["PASSED tests/w.py::test_one"], "= 1 passed in 0.10s =")))
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
    assert code == 0, out


def test_an_expected_non_pytest_job_missing_from_the_archive_fails(files, capsys):
    _two_run_files(files, False)
    archive = _optin_archive(files, "cand", ["PASSED tests/a.py::test_one", "PASSED tests/a.py::test_two",
                                             "PASSED tests/b.py::test_three"], "= 3 passed in 0.10s =")
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in,boundary")
    assert code == 1
    assert "boundary: absent from the archive" in out
    (archive / "2_boundary.txt").write_text(_stamp("ok runtime.lock.json (matches producer manifest)\n"))
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in,boundary")
    assert code == 0, out


def test_write_passed_includes_every_pytest_job(files, capsys):
    _two_run_files(files, False)
    archive = _optin_archive(files, "cand", ["PASSED tests/a.py::test_one", "PASSED tests/a.py::test_two",
                                             "PASSED tests/b.py::test_three"], "= 3 passed in 0.10s =")
    (archive / "1_windows-native-and-installer.txt").write_text(
        _stamp(_session(["PASSED tests/w.py::test_one"], "= 1 passed in 0.10s =")))
    (archive / "2_fast checks.txt").write_text(_stamp(_session(["PASSED tests/f.py::test_one"], "= 1 passed in 0.10s =")))
    (archive / "3_boundary.txt").write_text(_stamp("ok\n"))
    target = files["tmp"] / "passed.tsv"
    assert cmp.main([str(archive), "--ceiling", str(files["ceiling"]), "--expect-jobs", "opt-in",
                     "--write-passed", str(target)]) == 0
    rows = target.read_text().splitlines()
    assert "windows-native-and-installer\ttests/w.py::test_one" in rows
    assert "fast checks\ttests/f.py::test_one" in rows and "opt-in\ttests/a.py::test_one" in rows


def test_a_readiness_id_failing_with_model_unavailable_is_a_new_failure(files, capsys):
    # The whole readiness-under-load group is dropped: its members all passed at f7efe996, so a readiness
    # failure carrying only "unavailable" in its message is new, never moving.
    _two_run_files(files, False)
    moving = tsv(files["tmp"] / "moving.tsv", ("group", "job family", "id", "message regex"),
                 [("shared-redo-archive", "integration",
                   "tests/editing_conformance/test_historical_shared_redo_authority.py::test_shared_redo_rechecks_source_archive_at_acceptance",
                   "history_unavailable")], comment="# moving\n")
    ready = "tests/core/generation/test_readiness_missing_models.py::test_defaults_is_ready_once_the_files_are_listed"
    rows = ["PASSED tests/a.py::test_one", "PASSED tests/a.py::test_two", "PASSED tests/b.py::test_three",
            f"FAILED {ready} - AssertionError: model unavailable"]
    archive = _optin_archive(files, "cand", rows, "= 1 failed, 3 passed in 0.10s =")
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in", "--moving", str(moving))
    assert code == 1
    assert f"FAIL opt-in | {ready} | AssertionError: model unavailable" in out


def test_a_moving_group_requires_the_named_family(files, capsys):
    failed = {**BASE_FAILED}
    failed["unit shard 1 _ 2 (ubuntu-latest)"] = BASE_FAILED["unit shard 1 _ 2 (ubuntu-latest)"] + [
        ("tests/m.py::test_member", "AdapterError: not the listener owner")]
    code, out = run(files, write_archive(files["tmp"] / "cand", failed=failed), capsys,
                    "--moving", str(moving_file(files)))
    assert code == 1
    assert "member of moving group" not in out
    assert "FAIL unit | tests/m.py::test_member | AdapterError: not the listener owner" in out


def test_a_shard_killed_right_after_an_inner_result_line_is_a_bad_job(files, capsys):
    # The unit shard 7 shape at f7efe996: tests/test_focused_proof.py's inner run prints inside a failure's
    # Captured stdout block; the log ends right after the inner final line. The outer session never closed.
    _two_run_files(files, False)
    archive = files["tmp"] / "cand"
    archive.mkdir()
    log = ("============================= test session starts ==============================\n"
           "tests/x.py::test_progress PASSED\n"
           "=================================== FAILURES ===================================\n"
           "____ test_outer ____\n"
           "E AssertionError\n"
           "----------------------------- Captured stdout call -----------------------------\n"
           "Running tests/test_example.py\n"
           "==================================== PASSES ====================================\n"
           "=========================== short test summary info ============================\n"
           "PASSED tests/test_example.py::test_plain\n"
           "1 passed, 3 deselected in 0.01s\n")
    (archive / "0_opt-in.txt").write_text(_stamp(log))
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
    assert code == 1
    assert "truncated" in out or "no final pytest result line" in out, out


def _captured_summary_log(rows, final):
    return ("============================= test session starts ==============================\n"
            "tests/x.py::test_progress PASSED\n"
            "=================================== FAILURES ===================================\n"
            "____ test_two ____\nE AssertionError: boom\n"
            "----------------------------- Captured stdout call -----------------------------\nhello\n"
            "=========================== short test summary info ============================\n"
            + "".join(r + "\n" for r in rows) + final)


def test_a_header_run_ending_at_its_result_line_without_an_exit_line_passes(files, capsys):
    # A successful step prints no "Process completed" line: with that line removed, a banner-opened run whose
    # own final line is the last pytest line of its step is complete, not truncated.
    _two_run_files(files, False)
    tsv(files["ceiling"], ("job", "id"), [("opt-in", "tests/a.py::test_two")])
    rows = ["PASSED tests/a.py::test_one", "FAILED tests/a.py::test_two - boom", "PASSED tests/b.py::test_three"]
    for name, tail in (("noexit", ""), ("exitline", "##[error]Process completed with exit code 1.\n")):
        archive = files["tmp"] / name
        archive.mkdir()
        (archive / "0_opt-in.txt").write_text(_stamp(_captured_summary_log(rows, "= 1 failed, 2 passed in 0.10s =\n") + tail))
        code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
        assert code == 0, (name, out)
        assert "bad jobs: 0" in out and "truncated" not in out


def test_a_header_run_cut_before_its_result_line_still_fails(files, capsys):
    _two_run_files(files, False)
    archive = files["tmp"] / "cand"
    archive.mkdir()
    log = _captured_summary_log(["PASSED tests/a.py::test_one", "PASSED tests/a.py::test_two",
                                 "PASSED tests/b.py::test_three"], "")
    (archive / "0_opt-in.txt").write_text(_stamp(log))
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
    assert code == 1
    assert "has no final result line (truncated)" in out


def test_a_two_iteration_dispatch_repeat_ending_at_its_result_lines_passes(files, capsys):
    # Neither iteration is followed by an exit-code line (the loop continues; a successful step prints none):
    # each piece ends at its own final line, with unchanged contents.
    _two_run_files(files, False)
    tsv(files["ceiling"], ("job", "id"), [])
    iteration = ("============================= test session starts ==============================\n"
                 "tests/x.py::test_progress PASSED\n"
                 "==================================== PASSES ====================================\n"
                 "____ test_x ____\n"
                 "----------------------------- Captured stdout call -----------------------------\nhello\n"
                 "=========================== short test summary info ============================\n"
                 "PASSED tests/a.py::test_one\nPASSED tests/a.py::test_two\nPASSED tests/b.py::test_three\n"
                 "= 3 passed in 0.10s =\n")
    log = ("##[group]Run set +e\n"
           "repeat=\"${INPUT_REPEAT:-1}\"\n"
           "===== selection 1 of 2: tests='tests/a.py' =====\n" + iteration
           + "===== selection 2 of 2: tests='tests/a.py' =====\n" + iteration)
    archive = files["tmp"] / "cand"
    archive.mkdir()
    (archive / "0_opt-in.txt").write_text(_stamp(log))
    code, out = run(files, archive, capsys, "--expect-jobs", "opt-in")
    assert code == 0, out
    assert "bad jobs: 0" in out and "truncated" not in out


def _leak_archive(files, name, leak_line, exit_code):
    rows = ["PASSED tests/a.py::test_one", "PASSED tests/a.py::test_two", "PASSED tests/b.py::test_three"]
    log = ("============================= test session starts ==============================\n"
           "tests/x.py::test_progress PASSED\n")
    if leak_line:
        log += leak_line + "\n"
    log += ("=========================== short test summary info ============================\n"
            + "".join(r + "\n" for r in rows) + "= 3 passed in 0.10s =\n")
    if exit_code:
        log += f"##[error]Process completed with exit code {exit_code}.\n"
    archive = files["tmp"] / name
    archive.mkdir()
    (archive / "0_opt-in.txt").write_text(_stamp(log))
    return archive


def test_a_nonzero_pytest_exit_with_no_failing_rows_is_a_bad_job(files, capsys):
    _two_run_files(files, False)
    code, out = run(files, _leak_archive(files, "cand", "", 1), capsys, "--expect-jobs", "opt-in")
    assert code == 1
    assert "pytest exited 1 with no failing rows" in out
    leak = "ERROR: the test session leaked 85 file descriptors (12 -> 97)"
    code, out = run(files, _leak_archive(files, "cand2", leak, 0), capsys, "--expect-jobs", "opt-in")
    assert code == 1
    assert "session failures" in out and "with no failing rows" in out


def test_a_session_failure_matching_the_baseline_counts_is_not_a_bad_job(files, capsys):
    # Unit shard 6 at f7efe996 has 243 failing rows and this leak; here the same leak is the baseline's own
    # session failure, so a non-zero exit with no failing rows is explained by it and by nothing else.
    _two_run_files(files, False)
    leak = "ERROR: the test session leaked 85 file descriptors (12 -> 97)"
    normalized = "ERROR: the test session leaked # file descriptors (# -> #)"
    counts = counts_file(files, [("opt-in", "opt-in", "0", "1", "3", "0", "0", "0", "0", "0", "0", "1", normalized)])
    code, out = run(files, _leak_archive(files, "ok", leak, 1), capsys, "--expect-jobs", "opt-in",
                    "--baseline-counts", str(counts))
    assert code == 0, out
    other = "ERROR: the test session leaked non-daemon threads: Thread-1"
    code, out = run(files, _leak_archive(files, "bad", other, 1), capsys, "--expect-jobs", "opt-in",
                    "--baseline-counts", str(counts))
    assert code == 1
    assert "session failures" in out and "pytest exited 1 with no failing rows" in out


def test_the_committed_baseline_counts_name_the_unit_shard_6_leak(files):
    path = ROOT / "ci" / "agent-baseline-counts.tsv"
    rows = [r.split("\t") for r in path.read_text().splitlines()
            if r and not r.startswith("#") and not r.startswith("job\t")]
    shard6 = [r for r in rows if r[0] == "unit" and "shard 6" in r[1]]
    assert shard6 and any("the test session leaked" in r[12] for r in shard6), shard6


def test_a_repeat_member_is_moving_only_if_every_iteration_matches(files, capsys):
    _two_run_files(files, False)

    def repeat_archive(name, second_message):
        archive = files["tmp"] / name
        archive.mkdir()
        rows1 = ["PASSED tests/a.py::test_one", "PASSED tests/a.py::test_two",
                 "FAILED tests/m.py::test_member - AdapterError: not the listener owner",
                 "PASSED tests/b.py::test_three"]
        rows2 = ["PASSED tests/a.py::test_one", "PASSED tests/a.py::test_two",
                 f"FAILED tests/m.py::test_member - {second_message}", "PASSED tests/b.py::test_three"]
        log = ("##[group]Run set +e\n"
               "repeat=\"${INPUT_REPEAT:-1}\"\n"
               "===== selection 1 of 2: tests='tests/a.py' =====\n"
               + _session(rows1, "= 1 failed, 3 passed in 0.10s =")
               + "===== selection 2 of 2: tests='tests/a.py' =====\n"
               + _session(rows2, "= 1 failed, 3 passed in 0.10s ="))
        (archive / "0_opt-in.txt").write_text(_stamp(log))
        return archive

    code, out = run(files, repeat_archive("mixed", "KeyError: something else"), capsys,
                    "--expect-jobs", "opt-in", "--moving", str(moving_file(files)))
    assert code == 1
    assert "member of moving group flaky failed with another message" in out
    code, out = run(files, repeat_archive("same", "AdapterError: not the listener owner"), capsys,
                    "--expect-jobs", "opt-in", "--moving", str(moving_file(files)))
    assert code == 0, out
    assert "moving opt-in | tests/m.py::test_member | moving group flaky" in out


def test_dispatch_blocks_reject_options_and_fail_when_nothing_is_selected():
    for name in ("ci.yml", "lanes.yml"):
        text = (ROOT / ".github" / "workflows" / name).read_text()
        assert text.count('case "$tok" in') == 2, name
        assert "accepts only test node ids or paths" in text, name
        assert "is not a failure" not in text, name
        assert text.count("rc=5") == 2, name


def test_dispatch_blocks_refuse_at_file_tokens():
    refusal = "@*) echo \"::error::tests input accepts only test node ids or paths"
    for name in ("ci.yml", "lanes.yml"):
        text = (ROOT / ".github" / "workflows" / name).read_text()
        assert text.count(refusal) == 2, name


def test_counted_jobs_emit_summary_rows():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    lanes = (ROOT / ".github" / "workflows" / "lanes.yml").read_text()
    assert "-rP" not in ci
    assert ci.count("python -m pytest -q -rA tests/test_installer_windows_tasks.py") == 1
    assert '"$RUNNER_TEMP/installed-venv/bin/pytest" -q -rA -m installed' in lanes


# --- moving-group expiry (fifth column): a row is valid strictly before its expiry, then fails closed ---------

NOW = _dt.datetime(2026, 6, 1, 12, 0, tzinfo=_dt.timezone.utc)
MEMBER = "tests/m.py::test_member"


def expiry_file(tmp_path, *cells):
    path = tmp_path / "moving_exp.tsv"
    path.write_text("group\tjob family\tid\tmessage regex\texpiry\n" + "\t".join(("flaky", "opt-in", MEMBER, "listener owner", *cells)) + "\n")
    return path


def test_moving_row_without_expiry_is_kept_and_unchanged(tmp_path):
    path = tmp_path / "m.tsv"
    path.write_text(f"flaky\topt-in\t{MEMBER}\tlistener owner\n")
    rows, expired = cmp.read_moving(path, now=NOW)
    assert len(rows) == 1 and rows[0][3].search("the listener owner left") and expired == []


def test_moving_row_with_future_expiry_is_kept(tmp_path):
    rows, expired = cmp.read_moving(expiry_file(tmp_path, "2026-06-01T12:01Z"), now=NOW)
    assert len(rows) == 1 and expired == []


def test_moving_row_past_expiry_is_dropped_and_reported(tmp_path):
    rows, expired = cmp.read_moving(expiry_file(tmp_path, "2026-06-01T11:59Z"), now=NOW)
    assert rows == [] and expired == [("flaky", "opt-in", MEMBER, "2026-06-01T11:59Z")]


def test_moving_row_at_exact_expiry_is_expired(tmp_path):
    rows, expired = cmp.read_moving(expiry_file(tmp_path, "2026-06-01T12:00Z"), now=NOW)
    assert rows == [] and len(expired) == 1


@pytest.mark.parametrize("bad", ["2026-13-01T00:00Z", "2026-06-01T12:00", "2026-06-01 12:00Z", "2026-06-01T12:00:00Z",
                                 "2026-06-01T12:00+00:00", "2026-6-1T12:0Z", "2026-06-01t12:00z",
                                 " 2026-06-01T12:00Z", "   ", "", "garbage"])
def test_moving_row_malformed_expiry_is_an_error(tmp_path, bad):
    with pytest.raises(ValueError, match="bad expiry"):
        cmp.read_moving(expiry_file(tmp_path, bad), now=NOW)


def test_moving_row_with_a_sixth_column_is_an_error(tmp_path):
    with pytest.raises(ValueError, match="4 or 5 columns"):
        cmp.read_moving(expiry_file(tmp_path, "2026-06-02T00:00Z", "extra"), now=NOW)


def test_moving_header_with_expiry_column_is_skipped(tmp_path):
    rows, _ = cmp.read_moving(expiry_file(tmp_path, "2999-01-01T00:00Z"), now=NOW)
    assert [r[0] for r in rows] == ["flaky"]


def test_a_naive_now_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="timezone-aware"):
        cmp.read_moving(expiry_file(tmp_path, "2999-01-01T00:00Z"), now=_dt.datetime(2026, 6, 1))


def _member_failed():
    return dict(BASE_FAILED, **{"opt-in": [(MEMBER, "RuntimeError: listener owner vanished")]})


def test_an_expired_moving_member_with_its_message_is_new(files, capsys):
    code, out = run(files, write_archive(files["tmp"] / "cand", failed=_member_failed()), capsys,
                    "--moving", str(expiry_file(files["tmp"], "2000-01-01T00:00Z")))
    assert code == 1 and f"FAIL opt-in | {MEMBER}" in out and "EXPIRED moving group flaky" in out and "RESULT: FAIL" in out


def test_an_unexpired_moving_member_with_its_message_is_moving(files, capsys):
    code, out = run(files, write_archive(files["tmp"] / "cand", failed=_member_failed()), capsys,
                    "--moving", str(expiry_file(files["tmp"], "2999-01-01T00:00Z")))
    assert code == 0 and f"moving opt-in | {MEMBER}" in out and "RESULT: PASS" in out and "EXPIRED" not in out


def test_an_expired_moving_member_on_the_ceiling_is_new_not_known(files, capsys):
    with files["ceiling"].open("a") as handle:
        handle.write(f"opt-in\t{MEMBER}\n")
    code, out = run(files, write_archive(files["tmp"] / "cand", failed=_member_failed()), capsys,
                    "--moving", str(expiry_file(files["tmp"], "2000-01-01T00:00Z")))
    assert code == 1 and f"FAIL opt-in | {MEMBER}" in out and "expired 2000-01-01T00:00Z" in out


def test_a_malformed_expiry_exits_2(files, capsys):
    code = cmp.main([str(write_archive(files["tmp"] / "cand")), "--ceiling", str(files["ceiling"]),
                     "--baseline", str(files["baseline"]), "--expect-jobs", EXPECT,
                     "--moving", str(expiry_file(files["tmp"], "2999-01-01T00:00"))])
    assert code == 2 and "bad expiry" in capsys.readouterr().err


def test_expired_report_does_not_leak_between_runs(files, capsys):
    run(files, write_archive(files["tmp"] / "cand", failed=_member_failed()), capsys,
        "--moving", str(expiry_file(files["tmp"], "2000-01-01T00:00Z")))
    _, out = run(files, write_archive(files["tmp"] / "cand2"), capsys)
    assert "EXPIRED" not in out


def test_repo_darwin_render_group_is_exact_and_time_boxed():
    """DECISION #4341 7670892715: exactly 2 darwin ids, one message, expiring 2026-12-16T23:59Z."""
    rows, expired = cmp.read_moving(ROOT / "ci" / "agent-moving-groups.tsv",
                                    now=_dt.datetime(2026, 12, 13, tzinfo=_dt.timezone.utc))
    group = [r for r in rows if r[0] == "darwin-render-custody"]
    assert sorted(r[2] for r in group) == [
        "tests/packs/test_audio_render.py::AudioRenderTest::test_rendered_mp4_contains_audio_stream",
        "tests/packs/test_text_card_render.py::TextCardRenderTest::test_text_card_render_smoke"]
    assert {r[1] for r in group} == {"darwin native"}
    assert all(r[3].pattern == "render service failed: candidate reconciliation budget ran out" for r in group)
    _, later = cmp.read_moving(ROOT / "ci" / "agent-moving-groups.tsv",
                               now=_dt.datetime(2026, 12, 16, 23, 59, tzinfo=_dt.timezone.utc))
    assert sorted(e[0] for e in later if e[0] == "darwin-render-custody") == ["darwin-render-custody"] * 2
