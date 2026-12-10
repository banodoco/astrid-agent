"""`astrid tasks show` prints a failed task's reason from its local failure receipt."""
from __future__ import annotations

import json
from argparse import Namespace
from types import SimpleNamespace

import pytest

from astrid.core.cli.domain_tasks import _cmd_show
from astrid.sdk.contracts import DomainResult

TASK = "b0553a5ba49e41f8ad3273d51b6d9d08"
REASON = "prefix continuation generated audio is short; no PCM padding is allowed"


def _show(task: dict, *, as_json: bool = False):
    result = DomainResult.success(task)
    args = Namespace(task_id=task["task_id"], project=None, json=as_json,
                     client=SimpleNamespace(tasks=SimpleNamespace(show=lambda _: result, list=lambda **kw: None)))
    return _cmd_show(args)


@pytest.fixture
def failures(tmp_path, monkeypatch):
    monkeypatch.setattr("astrid.packs.runpod.failure_receipt.failures_root", lambda: tmp_path)
    return tmp_path


def _receipt(root, task_id: str, cause: dict) -> None:
    (root / task_id).mkdir()
    (root / task_id / "failure-receipt.json").write_text(json.dumps({
        "cause": cause, "message": "generation failed on the machine", "identity": {"task_id": task_id}}))


def test_failed_task_prints_the_receipt_issue_message(failures, capsys):
    _receipt(failures, TASK, {"category": "execution", "code": "generation_failed",
                              "exception": "MachineError", "issue_message": REASON})
    assert _show({"task_id": TASK, "state": "failed"}) == 0
    lines = capsys.readouterr().out.splitlines()
    assert f"reason: {REASON}" in lines
    assert f"details: astrid generate failure {TASK} --logs" in lines


def test_failed_task_without_issue_message_falls_back_to_the_receipt_message(failures, capsys):
    _receipt(failures, TASK, {"code": "generation_failed"})
    assert _show({"task_id": TASK, "state": "failed"}) == 0
    assert "reason: generation failed on the machine" in capsys.readouterr().out.splitlines()


@pytest.mark.parametrize("state", ["succeeded", "running"])
def test_only_failed_tasks_read_the_receipt(failures, capsys, state):
    _receipt(failures, TASK, {"issue_message": REASON})
    assert _show({"task_id": TASK, "state": state}) == 0
    assert "reason:" not in capsys.readouterr().out


def test_failed_task_without_receipt_or_with_a_broken_one_prints_only_the_task(failures, capsys):
    assert _show({"task_id": TASK, "state": "failed"}) == 0
    assert "reason:" not in capsys.readouterr().out
    (failures / TASK).mkdir()
    (failures / TASK / "failure-receipt.json").write_text("{not json")
    assert _show({"task_id": TASK, "state": "failed"}) == 0
    out = capsys.readouterr().out
    assert "state: failed" in out and "reason:" not in out


def test_json_view_is_unchanged(failures, capsys):
    _receipt(failures, TASK, {"issue_message": REASON})
    assert _show({"task_id": TASK, "state": "failed"}, as_json=True) == 0
    out = capsys.readouterr().out
    assert "reason:" not in out and json.loads(out)["data"]["state"] == "failed"
