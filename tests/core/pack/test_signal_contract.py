"""Focused contract tests for the Plan 149 signal authoring SDK (MOD-2).

Covers the candidate revision ``astrid.signal/candidate-1`` / ``binding_version:
2``: the ``@signal`` envelope, host-filled fields, lossless canonical
round-trip, and the refusals the contract names (unknown kind, missing/unknown
time authority, non-rational timebase, duplicate/empty event ids, frozen-scalar
out-of-range, dynamic-on-scalar, impure operator, unknown reducer/preset,
empty sampling cells, unqualified target id and custom lowering). RS1.9 makes
the sampling grouping host data and keeps every H3 term out of the SDK's own
defaults; a scan reads that wire rather than this file's grammar. RS1.11 adds
the strict-parsing refusals: a coerced scalar, a non-finite number, a tick
outside the half-open timebase, an unknown or missing field by name, a
duplicate curve tick and a removed time authority.

CPU only: no host, no engine, no network, no rendering.
"""

from __future__ import annotations

import dataclasses
import json
import re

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
    assert sig.SamplingSpec(cells="group", reduction="peak").reduction == "peak"
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.SamplingSpec(cells="group", reduction="median")
    assert excinfo.value.code == sig.UNKNOWN_REDUCER

    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.SamplingSpec(cells="group", event_assignment="round")
    assert excinfo.value.code == sig.UNKNOWN_REDUCER


def test_sampling_cells_is_required_host_data():
    """RS1.9: the grouping is host data, so the SDK ships no ``cells`` default."""
    with pytest.raises(TypeError):
        sig.SamplingSpec()

    assert sig.SamplingSpec(cells="group").to_dict()["cells"] == "group"
    # A non-media resource groups through the same open field: the grouping is
    # data, so a pack's own temporal grouping needs no core term to express it.
    wan = sig.SamplingSpec(cells="wan_temporal_group")
    assert wan.to_dict()["cells"] == "wan_temporal_group"

    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.SamplingSpec(cells="   ")
    assert excinfo.value.code == sig.EMPTY_CELLS


def test_lowering_preset_is_closed_and_names_no_resource():
    assert sig.Lowering().preset == "scalar_per_group"
    assert sig.Lowering(preset="scalar_per_group").preset == "scalar_per_group"
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.Lowering(preset="tensor_kernel")
    assert excinfo.value.code == sig.UNKNOWN_LOWERING_PRESET


def test_custom_lowering_requires_a_versioned_pack_reference():
    custom = sig.Lowering(preset="custom", custom_ref="my_pack.lowerings@1")
    assert custom.to_dict() == {"preset": "custom", "custom_ref": "my_pack.lowerings@1"}

    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.Lowering(preset="custom")
    assert excinfo.value.code == sig.MISSING_CUSTOM_LOWERING

    for unqualified in ("lowerings@1", "my_pack@1", "my_pack.lowerings", "my_pack.lowerings@"):
        with pytest.raises(sig.SignalContractError) as excinfo:
            sig.Lowering(preset="custom", custom_ref=unqualified)
        assert excinfo.value.code == sig.UNQUALIFIED_CUSTOM_LOWERING

    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.Lowering(preset="scalar_per_frame", custom_ref="my_pack.lowerings@1")
    assert excinfo.value.code == sig.UNEXPECTED_CUSTOM_LOWERING


def test_target_id_must_be_namespaced_and_versioned():
    sig.validate_target_id("acme.dial@1")
    sig.validate_target_id("family.instance@1")
    sig.validate_target_id("camrig.orbit@1")

    for bare in ("foo", "dial@1", "acme.dial", "acme.dial@v1", ""):
        with pytest.raises(sig.SignalContractError) as excinfo:
            sig.validate_target_id(bare)
        assert excinfo.value.code == sig.UNQUALIFIED_TARGET_ID

    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.TargetDescriptor(target="foo", sampling=sig.SamplingSpec(cells="group"))
    assert excinfo.value.code == sig.UNQUALIFIED_TARGET_ID


def test_target_descriptor_serializes_the_worked_example():
    descriptor = sig.TargetDescriptor(
        target="dial.mix@1",
        sampling=sig.SamplingSpec(cells="group"),
        lowering=sig.Lowering(),
    )
    data = descriptor.to_dict()
    assert data["target"] == "dial.mix@1"
    assert data["sampling"]["cells"] == "group"
    assert data["sampling"]["reduction"] == "mean"
    assert data["sampling"]["event_assignment"] == "floor"
    assert data["sampling"]["outside"] == "clamp"
    assert data["lowering"] == {"preset": "scalar_per_group"}


def _h3_terms(text: str) -> list[str]:
    """Whole tokens in ``text`` that carry an H3 term (RS1.9 blocklist scan)."""
    return sorted({part for part in re.split(r"[^A-Za-z0-9]+", text) if "h3" in part.lower()})


def test_sdk_default_wire_carries_no_h3_term():
    """RS1.9: the SDK's own defaults name no H3 term.

    The scan reads the wire the SDK produces from its own defaults, not this
    file's grammar — scanning the test's own text is how the previous scan
    reported zero hits while the descriptor carried ``h3``.
    """
    descriptor = sig.TargetDescriptor(
        target="acme.dial@1",
        sampling=sig.SamplingSpec(cells="group"),
        lowering=sig.Lowering(),
    )
    assert _h3_terms(json.dumps(descriptor.to_dict())) == []

    # A closed vocabulary or a dataclass default is the SDK's own text, never
    # host data, so none of them may name a term either.
    shipped = " ".join((*sig.LOWERING_PRESETS, *sig.REDUCERS, *sig.SIGNAL_KINDS))
    assert _h3_terms(shipped) == []
    for owner in (sig.SamplingSpec, sig.Lowering, sig.TargetDescriptor):
        for spec_field in dataclasses.fields(owner):
            if spec_field.default is dataclasses.MISSING:
                continue
            where = f"{owner.__name__}.{spec_field.name}"
            assert _h3_terms(str(spec_field.default)) == [], where


# ---------------------------------------------------------------------------
# RS1.11 — the parser never coerces a value and never drops a field (Finding 11)
# ---------------------------------------------------------------------------


def _envelope_dict() -> dict:
    """A fresh, mutable copy of the worked-example envelope's serialized form."""
    return _worked_example_envelope().to_dict()


def _curve_envelope() -> sig.SignalEnvelope:
    declaration = sig.SignalDeclaration(
        id="energy_curve_v1", kind="curve", quantity="energy", time_authority="decoded_audio"
    )
    host = sig.HostFill(
        source=sig.Source(digest="sha256:abc"),
        timebase=sig.Timebase(sig.RationalRate(48000, 1), (0, 96000)),
        made_by=sig.Provenance(action="rhythm.detect"),
    )
    return sig.build_envelope(
        declaration, (sig.CurveKey(at=0, value=0.0), sig.CurveKey(at=4800, value=1.0)), host=host
    )


def test_rate_must_be_exact_integers_not_a_truncated_float():
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.RationalRate.from_pair([29.97, 1])
    assert excinfo.value.code == sig.COERCION_REFUSED


def test_tick_must_be_an_exact_integer_not_a_truncated_float():
    data = _envelope_dict()
    data["events"][0]["at"] = 3000.9
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.SignalEnvelope.from_dict(data)
    assert excinfo.value.code == sig.COERCION_REFUSED


def test_scalar_value_must_be_a_number_not_a_numeric_string():
    data = _envelope_dict()
    data["events"][0]["value"] = "0.5"
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.SignalEnvelope.from_dict(data)
    assert excinfo.value.code == sig.COERCION_REFUSED


def test_non_finite_scalar_value_is_refused():
    data = _envelope_dict()
    data["events"][0]["value"] = float("nan")
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.SignalEnvelope.from_dict(data)
    assert excinfo.value.code == sig.NON_FINITE_NUMBER


@pytest.mark.parametrize("at", [-1, 240000])
def test_event_outside_the_timebase_is_refused(at):
    data = _envelope_dict()
    data["events"][0]["at"] = at
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.SignalEnvelope.from_dict(data)
    assert excinfo.value.code == sig.EVENT_OUT_OF_TIMEBASE


def test_unknown_field_is_refused_by_name():
    data = _envelope_dict()
    data["mystery"] = 1
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.SignalEnvelope.from_dict(data)
    assert excinfo.value.code == sig.UNKNOWN_FIELD
    assert "mystery" in excinfo.value.controls


def test_duplicate_curve_ticks_are_refused_naming_both_keys():
    declaration = sig.SignalDeclaration(
        id="energy_curve_v1", kind="curve", quantity="energy", time_authority="decoded_audio"
    )
    host = sig.HostFill(
        source=sig.Source(digest="sha256:abc"),
        timebase=sig.Timebase(sig.RationalRate(48000, 1), (0, 96000)),
        made_by=sig.Provenance(action="rhythm.detect"),
    )
    keys = (sig.CurveKey(at=4800, value=0.0), sig.CurveKey(at=4800, value=1.0))
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.build_envelope(declaration, keys, host=host)
    assert excinfo.value.code == sig.DUPLICATE_CURVE_TICK
    assert excinfo.value.controls == ("keys[0]", "keys[1]")


def test_event_object_inside_a_curve_is_refused():
    data = _curve_envelope().to_dict()
    data["keys"] = [{"id": "k1", "at": 0, "value": 1.0}]
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.SignalEnvelope.from_dict(data)
    assert excinfo.value.code == sig.UNKNOWN_FIELD
    assert "id" in excinfo.value.controls


def test_missing_normalization_range_is_refused_not_defaulted():
    data = _envelope_dict()
    del data["normalization"]["range"]
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.SignalEnvelope.from_dict(data)
    assert excinfo.value.code == sig.MISSING_NORMALIZATION_RANGE


def test_removed_time_authority_is_refused_by_name():
    with pytest.raises(sig.SignalContractError) as excinfo:
        sig.SignalDeclaration(
            id="s", kind="events", quantity="q", time_authority="reference_media_time"
        )
    assert excinfo.value.code == sig.REMOVED_TIME_AUTHORITY
