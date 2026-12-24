"""Plan 149 MOD-10 — the constant-frame-rate movement analyser, on its own.

The analyser lives at ``tests/fixtures/authoring_packs/rehearsal_motion/motion.py``.
It is the small, independent, host-neutral, CPU-only module the
rehearsal-video swap uses: it admits a **constant-frame-rate** movement curve
whose **time authority is the frame index**, and it refuses VFR, optical flow
and MIDI **by name** rather than approximating them on a frame index. It makes
no onset-accuracy claim, and this test holds it to that.

CPU only: no host, no engine, no network, no rendering.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

from astrid.sdk import signals as sig

MOTION_PY = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "authoring_packs"
    / "rehearsal_motion"
    / "motion.py"
)


def _motion() -> ModuleType:
    spec = importlib.util.spec_from_file_location("rehearsal_motion", MOTION_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


LEVELS = (0.0, 1.0, 1.0, 2.0)


def test_admits_a_constant_frame_rate_curve_indexed_by_frame() -> None:
    m = _motion()
    keys = m.analyse_movement(LEVELS)
    assert [key.to_dict() for key in keys] == [
        {"at": 0, "value": 0.0},
        {"at": 1, "value": 1.0},
        {"at": 2, "value": 0.0},
        {"at": 3, "value": 1.0},
    ]


def test_a_skipped_or_repeated_step_reads_the_value_a_full_run_would_have() -> None:
    m = _motion()
    # Deterministic: the same frames always produce the same curve.
    assert m.analyse_movement(LEVELS) == m.analyse_movement(LEVELS)
    # A value depends only on its frame and its predecessor, never on call order.
    keys = m.analyse_movement(LEVELS)
    for frame in range(1, len(LEVELS)):
        assert keys[frame].value == abs(LEVELS[frame] - LEVELS[frame - 1])


@pytest.mark.parametrize(
    ("authority", "code"),
    [
        ("vfr_video_frames", "vfr_video_frames_not_supported"),
        ("optical_flow", "optical_flow_not_supported"),
        ("midi", "midi_not_supported"),
    ],
)
def test_refuses_vfr_optical_flow_and_midi_by_name(authority: str, code: str) -> None:
    m = _motion()
    with pytest.raises(m.MotionRefusal) as refusal:
        m.analyse_movement(LEVELS, time_authority=authority)
    assert refusal.value.code == code
    assert authority in str(refusal.value)


def test_refuses_a_presentation_timestamp_table_as_vfr() -> None:
    m = _motion()
    with pytest.raises(m.MotionRefusal) as refusal:
        m.analyse_movement(LEVELS, timestamps=[0.0, 0.5, 1.25, 2.0])
    assert refusal.value.code == "vfr_not_supported"


def test_refuses_an_unknown_authority_with_the_contracts_own_code() -> None:
    m = _motion()
    with pytest.raises(m.MotionRefusal) as refusal:
        m.analyse_movement(LEVELS, time_authority="live_osc")
    assert refusal.value.code == "unknown_time_authority"


def test_refuses_an_empty_curve() -> None:
    m = _motion()
    with pytest.raises(m.MotionRefusal) as refusal:
        m.analyse_movement([])
    assert refusal.value.code == "empty_movement_curve"


def test_envelope_is_a_frame_index_curve_and_claims_no_onset_accuracy() -> None:
    m = _motion()
    assert m.ONSET_ACCURACY_CLAIMED is False
    host = sig.HostFill(
        source=sig.Source(digest="sha256:" + "0" * 64),
        timebase=sig.Timebase(rate=sig.RationalRate(numerator=24), range=(0, len(LEVELS))),
        made_by=sig.Provenance(action="rehearsal.movement"),
    )
    envelope = m.build_movement_envelope(LEVELS, host=host)
    assert envelope.kind == "curve"
    assert envelope.time_authority == "cfr_video_frames"
    assert envelope.quantity == "movement"
    # Never inferred: the analyser claims no onset accuracy, so uncertainty stays unknown.
    assert envelope.timing_uncertainty == "unknown"
    assert sig.SignalEnvelope.from_json(envelope.to_json()) == envelope
