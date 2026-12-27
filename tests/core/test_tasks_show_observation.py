"""``tasks show`` on a running task shows phase, elapsed and log tail (#3621)."""

from __future__ import annotations

import re
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from astrid.core.cli import domain_output
from astrid.core.cli.domain_output import _identity_summary, render_envelope_json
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


def _tail_block(out: str) -> list[str]:
    lines = out.splitlines()
    assert "log tail:" in lines
    block: list[str] = []
    for line in lines[lines.index("log tail:") + 1:]:
        if not line.startswith("  "):
            break
        block.append(line)
    return block


def _counting_show_args(task, *, progress=None, as_json=False):
    calls: list[str] = []

    def reader(task_id):
        calls.append(task_id)
        return progress

    transport = SimpleNamespace(task_progress=reader)
    tasks = SimpleNamespace(
        show=lambda task_id: DomainResult.success(task),
        list=lambda **kwargs: None,
        _client=transport,
    )
    args = Namespace(
        task_id="task-1", project=None, json=as_json, client=SimpleNamespace(tasks=tasks)
    )
    return args, calls


def test_running_task_elapsed_line_matches_minutes_seconds_format(capsys, monkeypatch):
    fixed_now = datetime(2026, 10, 9, 14, 12, 30, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    monkeypatch.setattr(domain_output, "datetime", FrozenDateTime)
    task = {
        "task_id": "task-1",
        "state": "running",
        "capability_id": "vibecomfy.run",
        "started_at": (fixed_now - timedelta(minutes=12, seconds=30)).isoformat(),
    }
    assert _cmd_show(_show_args(task)) == 0
    out = capsys.readouterr().out
    elapsed_lines = [line for line in out.splitlines() if line.startswith("elapsed:")]
    assert elapsed_lines == ["elapsed: 12m 30s"]


def test_running_task_elapsed_line_seconds_only_and_hours_formats(capsys):
    seconds_task = {
        "task_id": "task-1",
        "state": "running",
        "capability_id": "vibecomfy.run",
        "started_at": _created(minutes=0, seconds=45),
    }
    assert _cmd_show(_show_args(seconds_task)) == 0
    out = capsys.readouterr().out
    elapsed_lines = [line for line in out.splitlines() if line.startswith("elapsed:")]
    assert len(elapsed_lines) == 1
    assert re.fullmatch(r"elapsed: \d{1,2}s", elapsed_lines[0])

    hours_task = {
        "task_id": "task-1",
        "state": "running",
        "capability_id": "vibecomfy.run",
        "started_at": _created(minutes=62, seconds=0),
    }
    assert _cmd_show(_show_args(hours_task)) == 0
    out = capsys.readouterr().out
    elapsed_lines = [line for line in out.splitlines() if line.startswith("elapsed:")]
    assert len(elapsed_lines) == 1
    assert re.fullmatch(r"elapsed: 1h \d+m", elapsed_lines[0])


def test_log_tail_block_has_at_most_five_lines(capsys):
    task = {
        "task_id": "task-1",
        "state": "running",
        "capability_id": "vibecomfy.run",
        "created_at": _created(),
        "progress": {"log_tail": [f"line{i}" for i in range(20)]},
    }
    assert _cmd_show(_show_args(task)) == 0
    out = capsys.readouterr().out
    block = _tail_block(out)
    assert len(block) == 5
    assert block[-1] == "  line19"
    assert "line0" not in out


def test_log_tail_lines_are_capped_at_200_chars_with_ellipsis(capsys):
    task = {
        "task_id": "task-1",
        "state": "running",
        "capability_id": "vibecomfy.run",
        "created_at": _created(),
        "progress": {"log_tail": ["x" * 500]},
    }
    assert _cmd_show(_show_args(task)) == 0
    out = capsys.readouterr().out
    block = _tail_block(out)
    assert len(block) == 1
    content = block[0][2:]
    assert content == "x" * 200 + "…"


def test_log_tail_redacts_before_truncating(capsys):
    line = "x" * 180 + " token=supersecretvalue " + "y" * 50
    task = {
        "task_id": "task-1",
        "state": "running",
        "capability_id": "vibecomfy.run",
        "created_at": _created(),
        "progress": {"log_tail": [line]},
    }
    assert _cmd_show(_show_args(task)) == 0
    out = capsys.readouterr().out
    assert "supersecret" not in out
    block = _tail_block(out)
    assert len(block) == 1
    content = block[0][2:]
    assert "token=<redacted>" in content
    assert len(content) == 201
    assert content.endswith("…")


def test_no_elapsed_line_for_completed_task(capsys):
    task = {
        "task_id": "task-1",
        "state": "completed",
        "capability_id": "vibecomfy.run",
        "started_at": _created(),
        "created_at": _created(),
    }
    assert _cmd_show(_show_args(task)) == 0
    out = capsys.readouterr().out
    assert not any(line.startswith("elapsed:") for line in out.splitlines())


def test_no_elapsed_line_for_missing_or_garbage_start_time(capsys):
    missing = {
        "task_id": "task-1",
        "state": "running",
        "capability_id": "vibecomfy.run",
    }
    assert _cmd_show(_show_args(missing)) == 0
    out = capsys.readouterr().out
    assert not any(line.startswith("elapsed:") for line in out.splitlines())

    garbage = {
        "task_id": "task-1",
        "state": "running",
        "capability_id": "vibecomfy.run",
        "created_at": "not-a-timestamp",
    }
    assert _cmd_show(_show_args(garbage)) == 0
    out = capsys.readouterr().out
    assert not any(line.startswith("elapsed:") for line in out.splitlines())


def test_non_task_project_record_has_no_elapsed_phase_or_log_tail():
    project = {"slug": "p", "state": "active", "created_at": "2020-01-01T00:00:00+00:00"}
    out = _identity_summary(project)
    assert not any(line.startswith("elapsed:") for line in out.splitlines())
    assert not any(line.startswith("phase:") for line in out.splitlines())
    assert "log tail:" not in out.splitlines()


def test_non_task_record_with_progress_has_no_elapsed_phase_or_log_tail_lines():
    record = {
        "slug": "p",
        "state": "running",
        "created_at": _created(),
        "progress": {"phase": "sampling", "log_tail": ["some log line"]},
    }
    out = _identity_summary(record)
    assert not any(line.startswith("elapsed:") for line in out.splitlines())
    assert not any(line.startswith("phase:") for line in out.splitlines())
    assert "log tail:" not in out.splitlines()


def test_no_log_tail_line_when_there_is_no_log(capsys):
    task = {
        "task_id": "task-1",
        "state": "running",
        "capability_id": "vibecomfy.run",
        "created_at": _created(),
    }
    assert _cmd_show(_show_args(task)) == 0
    out = capsys.readouterr().out
    assert "log tail:" not in out.splitlines()


def test_secret_in_log_tail_is_redacted(capsys):
    task = {
        "task_id": "task-1",
        "state": "running",
        "capability_id": "vibecomfy.run",
        "created_at": _created(),
        "progress": {"log_tail": ["token=supersecretvalue step done"]},
    }
    assert _cmd_show(_show_args(task)) == 0
    out = capsys.readouterr().out
    assert "supersecretvalue" not in out
    assert "<redacted>" in out


def test_pem_body_lines_do_not_leak_in_list_log_tail(capsys):
    task = {
        "task_id": "task-1",
        "state": "running",
        "capability_id": "vibecomfy.run",
        "created_at": _created(),
        "progress": {
            "log_tail": [
                "before the key",
                "-----BEGIN PRIVATE KEY-----",
                "PEM_BODY_ALPHA_9f27",
                "PEM_BODY_BETA_41dc",
                "-----END PRIVATE KEY-----",
                "after the key",
            ]
        },
    }
    assert _cmd_show(_show_args(task)) == 0
    out = capsys.readouterr().out
    assert "PEM_BODY_ALPHA_9f27" not in out
    assert "PEM_BODY_BETA_41dc" not in out
    assert _tail_block(out) == ["  before the key", "  <redacted PEM>", "  after the key"]


def test_pem_body_lines_do_not_leak_in_string_log_tail(capsys):
    task = {
        "task_id": "task-1",
        "state": "running",
        "capability_id": "vibecomfy.run",
        "created_at": _created(),
        "progress": {
            "log_tail": "\n".join(
                [
                    "before the key",
                    "-----BEGIN PRIVATE KEY-----",
                    "PEM_BODY_ALPHA_9f27",
                    "PEM_BODY_BETA_41dc",
                    "-----END PRIVATE KEY-----",
                    "after the key",
                ]
            )
        },
    }
    assert _cmd_show(_show_args(task)) == 0
    out = capsys.readouterr().out
    assert "PEM_BODY_ALPHA_9f27" not in out
    assert "PEM_BODY_BETA_41dc" not in out
    assert _tail_block(out) == ["  before the key", "  <redacted PEM>", "  after the key"]


def test_json_log_line_leaves_no_blank_line_in_tail(capsys):
    task = {
        "task_id": "task-1",
        "state": "running",
        "capability_id": "vibecomfy.run",
        "created_at": _created(),
        "progress": {
            "log_tail": [
                '{"token": "supersecretvalue", "msg": "hi"}',
                "plain second line",
            ]
        },
    }
    assert _cmd_show(_show_args(task)) == 0
    out = capsys.readouterr().out
    assert "supersecretvalue" not in out
    block = _tail_block(out)
    assert len(block) == 2
    assert block[1] == "  plain second line"
    assert "" not in out.splitlines()


def test_phase_text_is_redacted(capsys):
    task = {
        "task_id": "task-1",
        "state": "running",
        "capability_id": "vibecomfy.run",
        "created_at": _created(),
        "progress": {"phase": "token=supersecretvalue sampling"},
    }
    assert _cmd_show(_show_args(task)) == 0
    out = capsys.readouterr().out
    assert "supersecretvalue" not in out
    phase_lines = [line for line in out.splitlines() if line.startswith("phase:")]
    assert len(phase_lines) == 1
    assert "sampling" in phase_lines[0]


def test_json_output_byte_identical_even_when_progress_available(capsys):
    task = {
        "task_id": "task-1",
        "state": "running",
        "capability_id": "vibecomfy.run",
        "created_at": _created(),
    }
    progress = {"phase": "sampling 12/30", "log_tail": ["step 12/30 done"]}
    args, calls = _counting_show_args(task, progress=progress, as_json=True)
    assert _cmd_show(args) == 0
    out = capsys.readouterr().out
    assert out == render_envelope_json(DomainResult.success(task)) + "\n"
    assert calls == []


def test_terminal_task_skips_runtime_progress_fetch(capsys):
    task = {
        "task_id": "task-1",
        "state": "completed",
        "capability_id": "vibecomfy.run",
        "created_at": _created(),
    }
    progress = {"phase": "should not be fetched", "log_tail": ["hidden line"]}
    args, calls = _counting_show_args(task, progress=progress)
    assert _cmd_show(args) == 0
    out = capsys.readouterr().out
    assert calls == []
    assert "should not be fetched" not in out


def test_running_task_fetches_runtime_progress_once(capsys):
    task = {
        "task_id": "task-1",
        "state": "running",
        "capability_id": "vibecomfy.run",
        "created_at": _created(),
    }
    args, calls = _counting_show_args(task, progress={"phase": "sampling"})
    assert _cmd_show(args) == 0
    assert calls == ["task-1"]
