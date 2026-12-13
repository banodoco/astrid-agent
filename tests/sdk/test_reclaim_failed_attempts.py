"""banodoco/astrid-dev#1475: explicit reclaim of failed/cancelled attempt scratch.

The private attempt spool is ``<data root>/attempts/<16-hex>/astrid-attempt-*``.
``astrid dev reclaim-attempts`` lists it (dry run) and removes, with ``--yes``,
only roots whose Runtime ledger task is failed or cancelled, that are not
fresh, and that carry no unresolved marker.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import shlex
from pathlib import Path

import pytest

from astrid.core.gateway import dev_operator
from astrid.sdk import storage_ownership
from astrid.sdk.storage_ownership import (
    FAILED_ATTEMPT_RECLAIM_COMMAND,
    reclaim_failed_attempts,
)

NOW = 2_000_000_000.0
OLD = NOW - 86_400
BASE = "0123456789abcdef"


def _root(attempts: Path, name: str, *, task_id: str | None, size: int = 4096, mtime: float = OLD) -> Path:
    base = attempts / BASE
    base.mkdir(parents=True, exist_ok=True)
    root = base / f"astrid-attempt-{name}"
    (root / "outputs").mkdir(parents=True)
    (root / "outputs" / "scratch.bin").write_bytes(b"x" * size)
    if task_id is not None:
        (root / "result.json").write_text(json.dumps({"status": "failed", "task_id": task_id, "attempt_id": f"att-{name}"}))
    for path in (root / "outputs" / "scratch.bin", root / "outputs", root / "result.json", root):
        if os.path.lexists(path):
            os.utime(path, (mtime, mtime))
    return root


def _ledger(states: dict[str, str | None]):
    asked: list[str] = []

    def lookup(task_id: str) -> str | None:
        asked.append(task_id)
        return states.get(task_id)

    lookup.asked = asked  # type: ignore[attr-defined]
    return lookup


def _rows(report: dict) -> dict[str, dict]:
    return {Path(row["path"]).name: row for row in report["roots"]}


def test_dry_run_lists_roots_task_ids_states_and_bytes_and_deletes_nothing(tmp_path: Path) -> None:
    attempts = tmp_path / "attempts"
    failed = _root(attempts, "failed", task_id="task-failed", size=5000)
    cancelled = _root(attempts, "cancelled", task_id="task-cancelled", size=7000)
    running = _root(attempts, "running", task_id="task-running")

    report = reclaim_failed_attempts(
        attempts, task_state=_ledger({"task-failed": "failed", "task-cancelled": "cancelled", "task-running": "running"}),
        apply=False, now=NOW)

    assert report["dry_run"] is True
    rows = _rows(report)
    assert set(rows) == {failed.name, cancelled.name, running.name}
    assert rows[failed.name]["task_id"] == "task-failed"
    assert rows[failed.name]["ledger_state"] == "failed"
    assert rows[failed.name]["bytes"] >= 5000
    assert rows[failed.name]["eligible"] is True
    assert rows[cancelled.name]["ledger_state"] == "cancelled"
    assert rows[cancelled.name]["eligible"] is True
    assert rows[running.name]["eligible"] is False
    assert all(row["removed"] is False for row in report["roots"])
    assert report["reclaimed_bytes"] == 0
    assert report["reclaimable_bytes"] == rows[failed.name]["bytes"] + rows[cancelled.name]["bytes"]
    assert failed.is_dir() and cancelled.is_dir() and running.is_dir()


def test_yes_removes_only_eligible_roots(tmp_path: Path) -> None:
    attempts = tmp_path / "attempts"
    failed = _root(attempts, "failed", task_id="task-failed")
    cancelled = _root(attempts, "cancelled", task_id="task-cancelled")
    running = _root(attempts, "running", task_id="task-running")
    completed = _root(attempts, "completed", task_id="task-completed")
    unknown = _root(attempts, "unknown", task_id="task-unknown")
    fresh = _root(attempts, "fresh", task_id="task-fresh", mtime=NOW - 5)
    marked = _root(attempts, "marked", task_id="task-marked")
    (marked / "fail-request.json").write_text("{}")

    report = reclaim_failed_attempts(
        attempts,
        task_state=_ledger({"task-failed": "failed", "task-cancelled": "cancelled", "task-running": "running",
                            "task-completed": "completed", "task-fresh": "failed", "task-marked": "failed"}),
        apply=True, now=NOW)

    assert report["dry_run"] is False
    assert not failed.exists() and not cancelled.exists()
    for kept in (running, completed, unknown, fresh, marked):
        assert kept.is_dir(), kept.name
    rows = _rows(report)
    assert {name for name, row in rows.items() if row["removed"]} == {failed.name, cancelled.name}
    assert (attempts / BASE).is_dir()


def test_keeps_root_with_no_ledger_answer(tmp_path: Path) -> None:
    attempts = tmp_path / "attempts"
    root = _root(attempts, "unanswered", task_id="task-x")
    report = reclaim_failed_attempts(attempts, task_state=_ledger({}), apply=True, now=NOW)
    row = _rows(report)[root.name]
    assert root.is_dir()
    assert (row["eligible"], row["removed"], row["ledger_state"], row["decision"]) == (False, False, None, "unknown")


def test_keeps_root_whose_task_identity_is_unknown(tmp_path: Path) -> None:
    attempts = tmp_path / "attempts"
    root = _root(attempts, "noreceipt", task_id=None)
    ledger = _ledger({})
    report = reclaim_failed_attempts(attempts, task_state=ledger, apply=True, now=NOW)
    row = _rows(report)[root.name]
    assert root.is_dir()
    assert (row["eligible"], row["removed"], row["task_id"], row["decision"]) == (False, False, None, "unknown")
    assert ledger.asked == []  # type: ignore[attr-defined]


def test_keeps_root_when_the_ledger_lookup_raises(tmp_path: Path) -> None:
    attempts = tmp_path / "attempts"
    root = _root(attempts, "raises", task_id="task-raises")

    def lookup(task_id: str) -> str | None:
        raise RuntimeError("runtime unavailable")

    report = reclaim_failed_attempts(attempts, task_state=lookup, apply=True, now=NOW)
    assert root.is_dir()
    assert _rows(report)[root.name]["decision"] == "unknown"


@pytest.mark.parametrize("state", ["queued", "running", "cancel_requested"])
def test_keeps_running_root(tmp_path: Path, state: str) -> None:
    attempts = tmp_path / "attempts"
    root = _root(attempts, "live", task_id="task-live")
    report = reclaim_failed_attempts(attempts, task_state=_ledger({"task-live": state}), apply=True, now=NOW)
    row = _rows(report)[root.name]
    assert root.is_dir()
    assert (row["eligible"], row["removed"], row["ledger_state"], row["decision"]) == (False, False, state, "running")


def test_keeps_completed_root(tmp_path: Path) -> None:
    attempts = tmp_path / "attempts"
    root = _root(attempts, "done", task_id="task-done")
    report = reclaim_failed_attempts(attempts, task_state=_ledger({"task-done": "completed"}), apply=True, now=NOW)
    assert root.is_dir()
    assert _rows(report)[root.name]["eligible"] is False


def test_keeps_fresh_failed_root(tmp_path: Path) -> None:
    attempts = tmp_path / "attempts"
    root = _root(attempts, "fresh", task_id="task-fresh", mtime=NOW - 30)
    report = reclaim_failed_attempts(attempts, task_state=_ledger({"task-fresh": "failed"}), apply=True, now=NOW)
    row = _rows(report)[root.name]
    assert root.is_dir()
    assert (row["eligible"], row["removed"], row["ledger_state"], row["decision"]) == (False, False, "failed", "fresh")


@pytest.mark.parametrize("marker", ["fail-request.json", "cancel-request.json", "settle.reconciliation.json"])
def test_keeps_marked_failed_root(tmp_path: Path, marker: str) -> None:
    attempts = tmp_path / "attempts"
    root = _root(attempts, "marked", task_id="task-marked")
    (root / marker).write_text("")
    os.utime(root, (OLD, OLD))
    report = reclaim_failed_attempts(attempts, task_state=_ledger({"task-marked": "failed"}), apply=True, now=NOW)
    row = _rows(report)[root.name]
    assert root.is_dir() and (root / marker).exists()
    assert (row["eligible"], row["removed"], row["decision"]) == (False, False, "marked")


def test_keeps_every_root_under_a_marked_attempt_base(tmp_path: Path) -> None:
    attempts = tmp_path / "attempts"
    root = _root(attempts, "underbase", task_id="task-failed")
    (attempts / BASE / "cancel-request.json").write_text("")
    report = reclaim_failed_attempts(attempts, task_state=_ledger({"task-failed": "failed"}), apply=True, now=NOW)
    assert root.is_dir()
    assert _rows(report)[root.name]["decision"] == "marked"


def _cli(args: list[str], monkeypatch: pytest.MonkeyPatch, data_root: Path, states: dict[str, str | None]) -> dict:
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(data_root))
    ledger = _ledger(states)

    @contextlib.contextmanager
    def opener():
        yield ledger

    monkeypatch.setattr(dev_operator, "_open_task_ledger", opener)
    monkeypatch.setattr(storage_ownership.time, "time", lambda: NOW)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = dev_operator.main([*args, "--json"])
    assert code == 0
    return json.loads(out.getvalue())


def test_cli_without_yes_is_a_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_root = tmp_path / "data"
    root = _root(data_root / "attempts", "failed", task_id="task-failed")
    payload = _cli(["reclaim-attempts"], monkeypatch, data_root, {"task-failed": "failed"})
    assert payload["ok"] is True and payload["dry_run"] is True
    assert [row["task_id"] for row in payload["roots"]] == ["task-failed"]
    assert payload["roots"][0]["eligible"] is True and payload["roots"][0]["removed"] is False
    assert root.is_dir()


def test_cli_yes_removes_the_eligible_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_root = tmp_path / "data"
    root = _root(data_root / "attempts", "failed", task_id="task-failed")
    kept = _root(data_root / "attempts", "running", task_id="task-running")
    payload = _cli(["reclaim-attempts", "--yes"], monkeypatch, data_root,
                   {"task-failed": "failed", "task-running": "running"})
    assert payload["dry_run"] is False
    assert not root.exists() and kept.is_dir()


def test_refusal_command_names_an_existing_dev_verb_that_parses() -> None:
    tokens = shlex.split(FAILED_ATTEMPT_RECLAIM_COMMAND)
    assert tokens[:2] == ["astrid", "dev"]
    from astrid.core.gateway.dispatch import _dispatch_dev  # the `astrid dev` route
    assert callable(_dispatch_dev)
    out = io.StringIO()
    with contextlib.redirect_stdout(out), pytest.raises(SystemExit) as exited:
        dev_operator.main([*tokens[2:], "--help"])
    assert exited.value.code == 0
    assert "--yes" in out.getvalue()
    parser = dev_operator.build_parser()
    parsed = parser.parse_args(tokens[2:])
    assert parsed.command == tokens[2] and parsed.yes is False
    assert parser.parse_args([*tokens[2:], "--yes"]).yes is True


def test_reclaim_failed_attempts_is_only_reached_from_the_explicit_command() -> None:
    package = Path(__file__).resolve().parents[2] / "astrid"
    callers = sorted(
        str(path.relative_to(package))
        for path in package.rglob("*.py")
        if "reclaim_failed_attempts" in path.read_text(encoding="utf-8")
    )
    assert callers == ["core/gateway/dev_operator.py", "sdk/storage_ownership.py"]
    # The general reclaim path (doctor/dev reclaim) never reaches it.
    import inspect
    assert "reclaim_failed_attempts" not in inspect.getsource(storage_ownership.reclaim)
    source = inspect.getsource(dev_operator)
    assert source.count("reclaim_failed_attempts(") == 1
    assert "if parsed.command == \"reclaim-attempts\"" in source


def test_parser_namespace_has_no_implicit_yes() -> None:
    parsed = dev_operator.build_parser().parse_args(["reclaim-attempts"])
    assert isinstance(parsed, argparse.Namespace) and parsed.yes is False


# -- deletion safety (reviewer-pinned) --------------------------------------


def _outside(tmp_path: Path) -> Path:
    target = tmp_path / "outside"
    (target / "astrid-attempt-victim").mkdir(parents=True)
    (target / "keep.bin").write_bytes(b"keep")
    (target / "astrid-attempt-victim" / "result.json").write_text(json.dumps({"task_id": "task-failed"}))
    (target / "astrid-attempt-victim" / "keep.bin").write_bytes(b"keep")
    for path in (target, target / "astrid-attempt-victim"):
        os.utime(path, (OLD, OLD))
    return target


def test_symlinked_spool_is_skipped_and_its_target_survives(tmp_path: Path) -> None:
    real = tmp_path / "real-attempts"
    root = _root(real, "failed", task_id="task-failed")
    spool = tmp_path / "attempts"
    spool.symlink_to(real, target_is_directory=True)
    report = reclaim_failed_attempts(spool, task_state=_ledger({"task-failed": "failed"}), apply=True, now=NOW)
    assert report["roots"] == []
    assert root.is_dir() and (root / "outputs" / "scratch.bin").is_file()


def test_symlinked_attempt_base_is_skipped_and_its_target_survives(tmp_path: Path) -> None:
    attempts = tmp_path / "attempts"
    attempts.mkdir()
    outside = _outside(tmp_path)
    (attempts / BASE).symlink_to(outside, target_is_directory=True)
    report = reclaim_failed_attempts(attempts, task_state=_ledger({"task-failed": "failed"}), apply=True, now=NOW)
    assert report["roots"] == []
    assert (outside / "astrid-attempt-victim" / "keep.bin").is_file() and (outside / "keep.bin").is_file()


def test_symlinked_attempt_root_is_skipped_and_its_outside_target_survives(tmp_path: Path) -> None:
    attempts = tmp_path / "attempts"
    (attempts / BASE).mkdir(parents=True)
    outside = _outside(tmp_path)
    link = attempts / BASE / "astrid-attempt-link"
    link.symlink_to(outside / "astrid-attempt-victim", target_is_directory=True)
    report = reclaim_failed_attempts(attempts, task_state=_ledger({"task-failed": "failed"}), apply=True, now=NOW)
    assert report["roots"] == []
    assert link.is_symlink()
    assert (outside / "astrid-attempt-victim" / "keep.bin").is_file()


def test_symlink_inside_an_eligible_root_is_not_followed_by_deletion(tmp_path: Path) -> None:
    attempts = tmp_path / "attempts"
    outside = _outside(tmp_path)
    root = _root(attempts, "failed", task_id="task-failed")
    (root / "outputs" / "escape").symlink_to(outside, target_is_directory=True)
    os.utime(root, (OLD, OLD))
    report = reclaim_failed_attempts(attempts, task_state=_ledger({"task-failed": "failed"}), apply=True, now=NOW)
    assert _rows(report)[root.name]["removed"] is True and not os.path.lexists(root)
    assert (outside / "keep.bin").read_bytes() == b"keep"
    assert (outside / "astrid-attempt-victim" / "keep.bin").is_file()


@pytest.mark.parametrize("where", ["base", "spool"])
def test_marker_appearing_on_base_or_spool_before_deletion_keeps_the_root(tmp_path: Path, where: str) -> None:
    attempts = tmp_path / "attempts"
    root = _root(attempts, "failed", task_id="task-failed")
    holder = attempts / BASE if where == "base" else attempts

    def lookup(task_id: str) -> str:
        # The marker lands after discovery, between the scan and the removal.
        (holder / "cancel-request.json").write_text("{}")
        return "failed"

    report = reclaim_failed_attempts(attempts, task_state=lookup, apply=True, now=NOW)
    assert root.is_dir()
    assert _rows(report)[root.name]["removed"] is False


def test_down_runtime_keeps_everything_with_yes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from astrid.sdk.client import AstridClient
    from astrid.sdk.exceptions import ServiceUnavailableError

    data_root = tmp_path / "data"
    roots = [_root(data_root / "attempts", name, task_id=f"task-{name}") for name in ("a", "b")]

    def down(*args, **kwargs):
        raise ServiceUnavailableError("Runtime is not running", details={"reason": "runtime_unavailable"})

    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(data_root))
    monkeypatch.setattr(AstridClient, "open_existing_from_launcher", classmethod(down))
    monkeypatch.setattr(storage_ownership.time, "time", lambda: NOW)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert dev_operator.main(["reclaim-attempts", "--yes", "--json"]) == 0
    payload = json.loads(out.getvalue())
    assert payload["dry_run"] is False and payload["reclaimed_bytes"] == 0
    assert [row["decision"] for row in payload["roots"]] == ["unknown", "unknown"]
    assert all(root.is_dir() for root in roots)


@pytest.mark.parametrize("source", ["data_root", "xdg", "home"])
def test_default_attempts_root_matches_the_host_attempt_base_rule(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    import threading
    from types import SimpleNamespace

    from astrid.core.execution.generic_host import GenericPackHost
    from astrid.sdk import storage_root

    data_root, xdg, home = tmp_path / "rule-data", tmp_path / "rule-xdg", tmp_path / "rule-home"
    for path in (data_root, xdg, home):
        path.mkdir(mode=0o700)
    real_resolve = storage_root.resolve_runtime_data_root
    if source == "data_root":
        monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(data_root))
    else:
        monkeypatch.setattr(storage_root, "resolve_runtime_data_root",
                            lambda *, fallback=True: None if not fallback else real_resolve(fallback=fallback))
    if source == "xdg":
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))
    else:
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    host = SimpleNamespace(executor_id="executor-under-test", _process_lock=threading.Lock(),
                           _ensure_private_attempt_directory=GenericPackHost._ensure_private_attempt_directory)
    host_base = GenericPackHost._default_attempt_base(host)
    expected = {"data_root": data_root, "xdg": xdg, "home": home / ".cache" / "astrid"}[source] / "attempts"
    assert host_base.parent == storage_ownership.default_attempts_root() == expected
    assert re.fullmatch(r"[0-9a-f]{16}", host_base.name)
