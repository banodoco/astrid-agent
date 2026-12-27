"""The attempt deadline slides while the attempt reports advancing progress."""
from __future__ import annotations

import json
import time

from astrid.core.execution import generic_host
from astrid.core.execution.guards import ExecutionGuardPolicy

WINDOW = 0.4


def _lifetime(**policy_kwargs):
    policy = ExecutionGuardPolicy(deadline_seconds=WINDOW, **policy_kwargs)
    return generic_host._AttemptLifetime(policy, time.monotonic(), None)


def _report(life, payload, **kwargs):
    """Report progress; a no-op on hosts without sliding so tests fail on behaviour."""
    note = getattr(life, "note_progress", None)
    return bool(note(payload, **kwargs)) if note is not None else False


def test_advancing_progress_outlives_original_deadline():
    life = _lifetime()
    end = time.monotonic() + WINDOW * 3
    units = 0
    while time.monotonic() < end:
        units += 1
        _report(life, {"phase": "render", "completed_units": units})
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
    assert _report(life, {"phase": "render", "completed_units": 5})
    first = life.deadline()
    time.sleep(WINDOW / 4)
    for payload in ({"phase": "render", "completed_units": 5},
                    {"phase": "render", "completed_units": 3},
                    {"phase": "render", "percent": 10}):
        assert not _report(life, payload)
    assert life.deadline() == first
    assert not _report(life, None)


def test_new_phase_extends_but_phase_flapping_does_not():
    life = _lifetime()
    assert _report(life, {"phase": "admit"})
    assert _report(life, {"phase": "render"})
    assert not _report(life, {"phase": "admit"})
    assert not _report(life, {"phase": "render"})


def test_current_counter_from_remotion_relay_counts():
    life = _lifetime()
    assert _report(life, {"phase": "render", "current": 1, "total": 9})
    assert _report(life, {"phase": "render", "current": 2, "total": 9})
    assert not _report(life, {"phase": "render", "current": 2, "total": 9})


def test_ceiling_holds_under_endless_progress():
    life = _lifetime(progress_ceiling_seconds=WINDOW * 2)
    for units in range(1, 6):
        _report(life, {"phase": "render", "completed_units": units}, now=life.started_at + WINDOW * 10)
    assert life.deadline() == life.started_at + WINDOW * 2
    # Never shortens the original allowance.
    short = _lifetime(progress_ceiling_seconds=WINDOW / 2)
    _report(short, {"phase": "render", "completed_units": 1})
    assert short.deadline() == short.started_at + WINDOW


def test_runtime_limit_still_caps():
    life = _lifetime()
    life.runtime_limit = WINDOW * 1.5
    _report(life, {"phase": "render", "completed_units": 1}, now=life.started_at + WINDOW * 5)
    assert life.deadline() == life.started_at + WINDOW * 1.5


def test_host_read_progress_file_feeds_lifetime(tmp_path):
    life = _lifetime()
    path = tmp_path / ".astrid-progress.json"
    path.write_text(json.dumps({"phase": "render", "completed_units": 4, "total_units": 9}))
    payload = json.loads(path.read_text())
    assert _report(life, payload)


def test_observed_progress_reports_known_fields_and_slides_the_deadline():
    life = _lifetime()
    before = life.deadline()
    payload = {"phase": "render", "percent": 10, "current": 1, "total": 9, "extra": "x"}
    later = time.monotonic() + WINDOW / 2
    view = life.observe_progress(payload, None)
    assert view == {"phase": "render", "percent": 10, "current": 1, "total": 9}
    assert life.observe_progress(["not", "a", "mapping"], view) is view
    assert life.observe_progress(json.loads("null"), None) is None
    assert life.progress_deadline is not None and life.deadline() >= before
    assert life.note_progress({"phase": "render", "current": 2}, now=later)
    assert life.deadline() >= later + WINDOW - 1e-9
