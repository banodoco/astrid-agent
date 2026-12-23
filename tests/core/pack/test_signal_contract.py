"""Focused contract tests for the Plan 149 signal authoring SDK (MOD-2).

Covers the candidate revision ``astrid.signal/candidate-1`` / ``binding_version:
2``: the ``@signal`` envelope, host-filled fields, lossless canonical
round-trip, and the refusals the contract names (unknown kind, missing/unknown
time authority, non-rational timebase, duplicate/empty event ids, frozen-scalar
out-of-range, dynamic-on-scalar, impure operator, unknown reducer/preset).

CPU only: no host, no engine, no network, no rendering.
"""

from __future__ import annotations

import json

import pytest

from astrid.sdk import signals as sig

# ---------------------------------------------------------------------------
# @signal decorator
# ---------------------------------------------------------------------------


def test_signal_decorator_records_declaration_and_returns_fn_unchanged():
    def producer(frame_range):
        return frame_range

    decorated = sig.signal(
        kind="events",
        quantity="kick_onset",
        time_authority="decoded_audio",
        id="kick_events_v1",
    )(producer)

    assert decorated is producer, "the decorator records a declaration; it never wraps the producer"
    declaration = decorated.astrid_signal_declaration
    assert declaration.id == "kick_events_v1"
    assert declaration.signature() == "events/kick_onset/decoded_audio"
    # uncertainty is a property, never a settable field.
    assert declaration.timing_uncertainty == "unknown"


def test_signal_decorator_defaults_id_to_function_name():
    @sig.signal(kind="curve", quantity="energy", time_authority="decoded_audio")
    def energy_curve_v1():
        return ()

    assert energy_curve_v1.astrid_signal_declaration.id == "energy_curve_v1"


def test_unknown_kind_is_refused_at_decoration_time():
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.signal(kind="beat_grid", quantity="kick", time_authority="decoded_audio")(lambda: None)
    assert excinfo.value.code == sig.UNKNOWN_KIND


def test_missing_time_authority_is_refused():
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.signal(kind="events", quantity="kick", time_authority="   ")(lambda: None)
    assert excinfo.value.code == sig.MISSING_TIME_AUTHORITY


# ---------------------------------------------------------------------------
# Envelope build + the worked example
# ---------------------------------------------------------------------------


def _worked_example_envelope() -> sig.SignalEnvelope:
    declaration = sig.SignalDeclaration(
        id="kick_events_v1",
        kind="events",
        quantity="kick_onset",
        time_authority="decoded_audio",
        unit="normalized",
        normalization_rule="min_max",
        normalization_range=(0, 240000),
        observation_resolution=480,
    )
    host = sig.HostFill(
        source=sig.Source(digest="sha256:abc", stream="a0", decode_policy="pcm_s16le"),
        timebase=sig.Timebase(sig.RationalRate(48000, 1), (0, 240000)),
        made_by=sig.Provenance(
            action="rhythm.detect", digest="sha256:def", settings={"threshold": 0.5}
        ),
        settings={"sensitivity": 0.7},
        parameters=(sig.ParameterControl(name="sensitivity", kind="float", default=0.5),),
    )
    return sig.build_envelope(
        declaration, (sig.SignalEvent(id="k1", at=3000, value=1.0),), host=host
    )


def test_build_envelope_matches_the_candidate_revision():
    envelope = _worked_example_envelope()
    data = envelope.to_dict()

    assert data["schema"] == "astrid.signal/candidate-1"
    assert data["kind"] == "events"
    assert data["time_authority"] == "decoded_audio"
    assert data["timebase"] == {"rate": [48000, 1], "range": [0, 240000]}
    assert data["normalization"] == {"range": [0, 240000], "rule": "min_max"}
    assert data["observation_resolution"] == 480
    # uncertainty is fixed to unknown and never inferred from resolution/authority.
    assert data["timing_uncertainty"] == "unknown"
    assert data["events"] == [{"id": "k1", "at": 3000, "value": 1.0}]
    assert data["made_by"]["action"] == "rhythm.detect"


def test_envelope_round_trips_losslessly_through_canonical_json():
    envelope = _worked_example_envelope()
    text = envelope.to_json()
    assert text == json.dumps(json.loads(text), sort_keys=True, separators=(",", ":")), (
        "canonical form"
    )
    restored = sig.SignalEnvelope.from_json(text)
    assert restored.to_dict() == envelope.to_dict()
    assert restored.to_json() == text


def test_curve_envelope_uses_keys_payload():
    declaration = sig.SignalDeclaration(
        id="energy_curve_v1",
        kind="curve",
        quantity="energy",
        time_authority="decoded_audio",
    )
    host = sig.HostFill(
        source=sig.Source(digest="sha256:abc"),
        timebase=sig.Timebase(sig.RationalRate(48000, 1), (0, 96000)),
        made_by=sig.Provenance(action="rhythm.detect"),
    )
    envelope = sig.build_envelope(
        declaration, (sig.CurveKey(at=0, value=0.0), sig.CurveKey(at=4800, value=1.0)), host=host
    )
    data = envelope.to_dict()
    assert "keys" in data and "events" not in data
    assert data["keys"] == [{"at": 0, "value": 0.0}, {"at": 4800, "value": 1.0}]


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


def test_duplicate_event_ids_are_refused_naming_both_controls():
    declaration = sig.SignalDeclaration(
        id="kick_events_v1", kind="events", quantity="kick_onset", time_authority="decoded_audio"
    )
    host = sig.HostFill(
        source=sig.Source(digest="sha256:abc"),
        timebase=sig.Timebase(sig.RationalRate(48000), (0, 240000)),
        made_by=sig.Provenance(action="rhythm.detect"),
    )
    events = (
        sig.SignalEvent(id="k1", at=3000, value=1.0),
        sig.SignalEvent(id="k1", at=8000, value=1.0),
    )
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.build_envelope(declaration, events, host=host)
    assert excinfo.value.code == sig.DUPLICATE_EVENT_ID
    assert excinfo.value.controls == ("events[0]", "events[1]")
    assert excinfo.value.fix


def test_empty_event_id_is_refused():
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.validate_events((sig.SignalEvent(id="", at=0, value=1.0),))
    assert excinfo.value.code == sig.EMPTY_EVENT_ID


def test_non_rational_timebase_is_refused():
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.RationalRate(48000, 0)
    assert excinfo.value.code == sig.NON_RATIONAL_TIMEBASE

    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.Timebase(sig.RationalRate(48000), (240000, 240000))
    assert excinfo.value.code == sig.NON_RATIONAL_TIMEBASE


def test_unknown_time_authority_is_refused_by_name():
    sig.validate_time_authority("decoded_audio", supported=sig.NAMED_TIME_AUTHORITIES)
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.validate_time_authority("optical_flow", supported=sig.NAMED_TIME_AUTHORITIES)
    assert excinfo.value.code == sig.UNKNOWN_TIME_AUTHORITY
    assert "optical_flow" in excinfo.value.controls


@pytest.mark.parametrize(
    "value",
    [
        {"range": [0, 1]},  # an object
        "0.5",  # a numeric string
        True,  # a boolean
        1.5,  # out of range high
        -0.1,  # out of range low
        None,  # unpermitted null
    ],
)
def test_frozen_scalar_operation_never_defaults_or_coerces(value):
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.validate_scalar_operation(value, operation="reference.strength@1")
    assert excinfo.value.code == sig.SCALAR_OPERATION_OUT_OF_RANGE


def test_frozen_scalar_operation_admits_in_range_number():
    assert sig.validate_scalar_operation(0.5, operation="reference.strength@1") == 0.5
    assert sig.validate_scalar_operation(0, operation="reference.strength@1") == 0.0
    assert sig.validate_scalar_operation(1, operation="reference.strength@1") == 1.0


def test_dynamic_binding_on_scalar_operation_is_refused():
    sig.require_static_binding("reference.strength@1", is_dynamic=False)
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.require_static_binding("reference.strength@1", is_dynamic=True)
    assert excinfo.value.code == sig.DYNAMIC_BINDING_ON_SCALAR


# ---------------------------------------------------------------------------
# Operator + target descriptor
# ---------------------------------------------------------------------------


def test_operator_refuses_io_and_undeclared_randomness():
    @sig.operator(name="rhythm.scurve", version="1", inputs=("sidechain",))
    def scurve(sidechain):
        return sidechain

    assert scurve.astrid_operator_declaration.ref == "rhythm.scurve@1"
    assert scurve.astrid_operator_declaration.inputs == ("sidechain",)

    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.operator(name="bad.io", io=True)(lambda: None)
    assert excinfo.value.code == sig.OPERATOR_IO_DECLARED

    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.operator(name="bad.rand", randomness="os.urandom")(lambda: None)
    assert excinfo.value.code == sig.OPERATOR_UNDECLARED_RANDOMNESS


def test_sampling_spec_reduction_and_event_assignment_are_closed():
    assert sig.SamplingSpec(reduction="peak").reduction == "peak"
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.SamplingSpec(reduction="median")
    assert excinfo.value.code == sig.UNKNOWN_REDUCER

    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.SamplingSpec(event_assignment="round")
    assert excinfo.value.code == sig.UNKNOWN_REDUCER


def test_lowering_preset_is_closed():
    assert sig.Lowering(preset="scalar_per_h3_group").preset == "scalar_per_h3_group"
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.Lowering(preset="tensor_kernel")
    assert excinfo.value.code == sig.UNKNOWN_LOWERING_PRESET


def test_target_descriptor_serializes_the_worked_example():
    descriptor = sig.TargetDescriptor(
        target="dial.mix@1",
        sampling=sig.SamplingSpec(),
        lowering=sig.Lowering(preset="scalar_per_h3_group"),
    )
    data = descriptor.to_dict()
    assert data["target"] == "dial.mix@1"
    assert data["sampling"]["reduction"] == "mean"
    assert data["sampling"]["event_assignment"] == "floor"
    assert data["sampling"]["outside"] == "clamp"
    assert data["lowering"] == {"preset": "scalar_per_h3_group"}
