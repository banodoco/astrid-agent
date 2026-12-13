"""``tasks show`` on a running task shows phase, elapsed and log tail (#3621)."""

from __future__ import annotations

from argparse import Namespace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from astrid.core.cli.domain_tasks import _cmd_show
from astrid.core.cli.task_progress import render_observation_line, task_observation
from astrid.sdk.contracts import DomainResult


def _created(minutes: float = 12, seconds: float = 30) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes, seconds=seconds)).isoformat()


def _show_args(task, *, progress=None):
    transport = SimpleNamespace(task_progress=lambda task_id: progress)
    tasks = SimpleNamespace(
        show=lambda task_id: DomainResult.success(task),
        list=lambda **kwargs: None,
        _client=transport,
    )
    return Namespace(task_id="task-1", project=None, json=False, client=SimpleNamespace(tasks=tasks))


def test_tasks_show_running_task_displays_elapsed(capsys):
    task = {"task_id": "task-1", "state": "running", "capability_id": "vibecomfy.run", "created_at": _created()}
    assert _cmd_show(_show_args(task)) == 0
    out = capsys.readouterr().out
    assert "elapsed" in out
    assert "12m" in out


def test_tasks_show_fetches_reported_progress_phase_and_log_tail(capsys):
    task = {"task_id": "task-1", "state": "running", "capability_id": "vibecomfy.run", "created_at": _created()}
    progress = {
        "phase": "sampling 12/30",
        "percent": 40,
        "current": 12,
        "total": 30,
        "log_tail": ["step 11/30 done", "step 12/30 done"],
    }
    assert _cmd_show(_show_args(task, progress=progress)) == 0
    out = capsys.readouterr().out
    assert "sampling 12/30" in out
    assert "step 12/30 done" in out
    assert "elapsed" in out


def test_tasks_show_inline_progress_log_tail_is_rendered(capsys):
    task = {
        "task_id": "task-1",
        "state": "running",
        "capability_id": "vibecomfy.run",
        "created_at": _created(),
        "progress": {"phase": "sampling 3/30", "log_tail": ["step 3/30 done"]},
    }
    assert _cmd_show(_show_args(task)) == 0
    out = capsys.readouterr().out
    assert "sampling 3/30" in out
    assert "step 3/30 done" in out


def test_follow_piped_line_shows_phase():
    observation = task_observation(
        {
            "task_id": "t1",
            "state": "running",
            "version": 2,
            "created_at": "2026-10-09T14:00:00Z",
            "progress": {"phase": "sampling 12/30", "current": 12, "total": 30},
        },
        kind="observed",
        followed_for_seconds=0,
        now=datetime(2026, 10, 9, 14, 5, tzinfo=timezone.utc),
    )
    assert "sampling 12/30" in render_observation_line(observation)
