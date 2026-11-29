"""`tasks follow` shows the progress a running task reports (SM-17)."""

from __future__ import annotations

import io
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from astrid.core.cli.task_progress import follow_task, task_observation
from astrid.sdk.contracts import DomainResult

_RUNNING = {
    "task_id": "t1",
    "run_id": "r1",
    "state": "running",
    "version": 2,
    "attempt_id": "a1",
    "created_at": "2026-10-09T14:00:00Z",
    "updated_at": "2026-10-09T14:05:00Z",
}


def test_observation_reads_runtime_current_and_total() -> None:
    observation = task_observation(
        {**_RUNNING, "progress": {"phase": "rendered 2175/4977 frames · ETA 6m 3s", "percent": 42, "current": 2175, "total": 4977}},
        kind="observed",
        followed_for_seconds=0,
        now=datetime(2026, 10, 9, 14, 5, tzinfo=timezone.utc),
    )
    assert observation["phase"] == "rendered 2175/4977 frames · ETA 6m 3s"
    assert observation["progress_percent"] == 42
    assert observation["completed_units"] == 2175
    assert observation["total_units"] == 4977


def test_follow_fills_progress_the_generated_task_model_drops() -> None:
    states = iter([dict(_RUNNING), {**_RUNNING, "state": "succeeded", "version": 3}])
    progress = {"phase": "rendered 2175/4977 frames · ETA 6m 3s", "percent": 42, "current": 2175, "total": 4977}
    transport = SimpleNamespace(task_progress=lambda task_id: progress if task_id == "t1" else None)
    tasks = SimpleNamespace(show=lambda task_id: DomainResult.success(next(states)), _client=transport)
    stream = io.StringIO()
    result = follow_task(
        SimpleNamespace(tasks=tasks),
        "t1",
        project="p",
        poll_seconds=0,
        timeout_seconds=60,
        stream=stream,
        sleep=lambda _seconds: None,
    )
    assert result.ok
    assert "phase=rendered 2175/4977 frames · ETA 6m 3s" in stream.getvalue()
    assert "progress=42%" in stream.getvalue()


def test_follow_without_a_progress_reader_is_unchanged() -> None:
    states = iter([dict(_RUNNING), {**_RUNNING, "state": "succeeded", "version": 3}])
    tasks = SimpleNamespace(show=lambda task_id: DomainResult.success(next(states)))
    stream = io.StringIO()
    result = follow_task(
        SimpleNamespace(tasks=tasks),
        "t1",
        project="p",
        poll_seconds=0,
        timeout_seconds=60,
        stream=stream,
        sleep=lambda _seconds: None,
    )
    assert result.ok
    assert "phase=running" in stream.getvalue()


def _eta_at(completed: int, total: int, *, seconds_in: int, speed: float = 15.0) -> dict:
    progress = {"phase": f"rendered {completed}/{total} frames", "current": completed, "total": total,
                "current_speed": speed}
    return task_observation(
        {**_RUNNING, "progress": progress},
        kind="observed",
        followed_for_seconds=seconds_in,
        now=datetime(2026, 10, 9, 14, 0, tzinfo=timezone.utc) + timedelta(seconds=seconds_in),
    )


def test_eta_is_withheld_during_render_warm_up() -> None:
    # frame 16 of 2500 three seconds in: a speed-derived ETA here would be bogus
    early = _eta_at(16, 2500, seconds_in=3)
    assert early["eta_seconds"] is None
    assert early["eta_unavailable_reason"].startswith("warming up")
    # 8% done but only 2 s of rendering: still too early to extrapolate
    assert _eta_at(200, 2500, seconds_in=2)["eta_seconds"] is None


def test_eta_appears_once_a_render_has_a_sample() -> None:
    later = _eta_at(500, 2500, seconds_in=120)
    assert later["eta_seconds"] == 133  # (2500 - 500) / 15 units/s
    assert later["eta_source"] == "remaining/current_speed"
    assert later["eta_unavailable_reason"] is None
