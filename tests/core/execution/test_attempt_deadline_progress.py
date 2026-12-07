"""The attempt deadline slides while the attempt reports advancing progress."""
from __future__ import annotations

import json
import time

from astrid.core.execution import generic_host
from astrid.core.execution.guards import ExecutionGuardPolicy

WINDOW = 0.4


def _lifetime(ceiling: float = 3600.0):
    policy = ExecutionGuardPolicy(deadline_seconds=WINDOW, progress_ceiling_seconds=ceiling)
    return generic_host._AttemptLifetime(policy, time.monotonic(), None)


def test_advancing_progress_outlives_original_deadline():
    life = _lifetime()
    end = time.monotonic() + WINDOW * 3
    units = 0
    while time.monotonic() < end:
        units += 1
        life.note_progress({"phase": "render", "completed_units": units})
        assert not life.expired()
        time.sleep(WINDOW / 8)
    assert time.monotonic() - life.started_at > WINDOW
    time.sleep(WINDOW * 1.3)  # progress stops: now it ends
    assert life.expired()


def test_no_progress_dies_at_original_deadline():
    life = _lifetime()
    assert not life.expired()
    time.sleep(WINDOW * 1.2)
    assert life.expired()


def test_repeated_progress_value_does_not_extend():
    life = _lifetime()
    assert life.note_progress({"phase": "render", "completed_units": 5})
    first = life.deadline()
    time.sleep(WINDOW / 4)
    for payload in ({"phase": "render", "completed_units": 5},
                    {"phase": "render", "completed_units": 3},
                    {"phase": "render", "percent": 10}):
        assert not life.note_progress(payload)
    assert life.deadline() == first
    assert not life.note_progress(None)


def test_new_phase_extends_but_phase_flapping_does_not():
    life = _lifetime()
    assert life.note_progress({"phase": "admit"})
    assert life.note_progress({"phase": "render"})
    assert not life.note_progress({"phase": "admit"})
    assert not life.note_progress({"phase": "render"})


def test_current_counter_from_remotion_relay_counts():
    life = _lifetime()
    assert life.note_progress({"phase": "render", "current": 1, "total": 9})
    assert life.note_progress({"phase": "render", "current": 2, "total": 9})
    assert not life.note_progress({"phase": "render", "current": 2, "total": 9})


def test_ceiling_holds_under_endless_progress():
    life = _lifetime(ceiling=WINDOW * 2)
    for units in range(1, 6):
        life.note_progress({"phase": "render", "completed_units": units}, now=life.started_at + WINDOW * 10)
    assert life.deadline() == life.started_at + WINDOW * 2
    # Never shortens the original allowance.
    short = _lifetime(ceiling=WINDOW / 2)
    short.note_progress({"phase": "render", "completed_units": 1})
    assert short.deadline() == short.started_at + WINDOW


def test_runtime_limit_still_caps():
    life = _lifetime()
    life.runtime_limit = WINDOW * 1.5
    life.note_progress({"phase": "render", "completed_units": 1}, now=life.started_at + WINDOW * 5)
    assert life.deadline() == life.started_at + WINDOW * 1.5


def test_host_read_progress_file_feeds_lifetime(tmp_path):
    life = _lifetime()
    path = tmp_path / ".astrid-progress.json"
    path.write_text(json.dumps({"phase": "render", "completed_units": 4, "total_units": 9}))
    payload = json.loads(path.read_text())
    assert life.note_progress(payload)
