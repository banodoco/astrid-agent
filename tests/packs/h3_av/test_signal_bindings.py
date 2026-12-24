"""Plan 149 MOD-5: resolve one request's bindings, and replay them.

Two observable properties are proved here.

* The canonical provider schema admits **exactly one** new ``projection``
  input-binding source — the pack's preset lowering into a scalar, a string or a
  typed asset — and every source it already admitted still validates.
* ``providers/reference_contract.py`` resolves every operation from the pack
  **descriptors** it is handed (``HOST_OPERATIONS`` is empty: no single
  operation is hard-coded), admits a non-media target whose ``occurrence``
  omits ``components``, and refuses by stable, named code.

The frozen SDK vocabulary the contract mirrors is pinned here rather than
imported there, because ``h3_av`` runs where Astrid is not importable
(``test_no_astrid_imports.py``): if either side drifts, this file fails.
"""
from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from astrid.packs.h3_av.providers import reference_contract as rc
from astrid.sdk import signals as sdk_signals
from astrid.sdk.resource_contract import CORE_GRAMMAR, refuse as sdk_refuse, validate_occurrence_id

ROOT = Path(__file__).resolve().parents[3]
SCHEMA_PATH = ROOT / "astrid/packs/h3_av/extensions/points/provider.schema.json"

NUMBER = {"type": "number", "minimum": 0, "maximum": 1}
LOADER = {"repository": "https://example.invalid/nodes.git", "commit": "0" * 40,
          "class": "Loader", "input": "in", "output": "out"}

#: One projected binding per representation the preset can lower into.
PROJECTIONS = [
    {"projection": {"signal": "kick_events_v1", "follow": "song_occurrence_2",
                    "preset": "scalar_per_frame", "output": "scalar"}},
    {"projection": {"signal": "kick_events_v1", "pinned": "a" * 64,
                    "preset": "constant_only", "output": "string"}},
    {"projection": {"signal": "kick_events_v1", "follow": "song_occurrence_2",
                    "preset": "custom", "output": "asset", "asset_type": "CURVE"}},
]

#: Every source the schema admitted BEFORE MOD-5; each must still validate.
LEGACY_SOURCES = [
    {"value": 0.5},
    {"source": "model"},
    {"source": "length"},
    {"parameter": "strength", "index": 0},
    {"audio_occurrence": "occ_chorus_2"},
    {"admitted_asset": "curve", "expected_type": "CURVE", "loader": LOADER},
]


def _schema():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    definition = {"$ref": "#/$defs/input_binding", "$defs": schema["$defs"]}
    return jsonschema.Draft202012Validator(definition), schema


def _declaration(operation, kind, *, version=1, components=("video",), schema=None, **extra):
    row = {"operation": operation, "version": version, "kind": kind, "schema": schema or dict(NUMBER)}
    if components is not None:
        row["components"] = list(components)
    row.update(extra)
    return row


def _provider(identifier, kind, declarations, capabilities):
    return {"id": identifier, "api": 1,
            "provenance": {"pack": identifier.split(".", 1)[0], "version": "1", "digest": "a" * 12},
            "fields": {"capabilities": capabilities, "occurrences": list(declarations)}}


def _document(providers, capabilities):
    return {"capabilities": capabilities, "providers": list(providers)}


def _dial_document(*, schema=None, components=("video",)):
    capabilities = {"dial.mix": {"family": "Context"}}
    row = _declaration("dial.mix", "dial.mix", schema=schema, components=components)
    return _document([_provider("dial.pack", "dial.mix", [row], capabilities)], capabilities)


# ---------------------------------------------------------------------------
# The canonical schema admits exactly one new projection source
# ---------------------------------------------------------------------------


def test_a_projection_sourced_binding_validates():
    validator, _ = _schema()
    for binding in PROJECTIONS:
        assert validator.is_valid(binding), binding


def test_every_source_the_schema_already_admitted_still_validates():
    validator, _ = _schema()
    for binding in LEGACY_SOURCES:
        assert validator.is_valid(binding), binding


def test_the_schema_gains_exactly_one_projection_branch():
    _, schema = _schema()
    branches = schema["$defs"]["input_binding"]["oneOf"]
    assert len(branches) == 6
    projected = [branch for branch in branches if "projection" in branch.get("properties", {})]
    assert len(projected) == 1
    # The other five keep their original shapes, which is what the ledger records.
    assert [sorted(branch["properties"]) for branch in branches] == [
        ["admitted_asset", "expected_type", "loader"],
        ["audio_occurrence"],
        ["source"],
        ["index", "parameter"],
        ["value"],
        ["projection"],
    ]


def test_a_bare_projection_shorthand_is_refused():
    validator, _ = _schema()
    # The enum spelling carries no reference; the object form is the source.
    assert not validator.is_valid({"source": "projection"})
    assert not validator.is_valid({"projection": "kick_events_v1"})
    assert not validator.is_valid({"projection": {"signal": "kick_events_v1"}})


def test_a_projection_needs_exactly_one_primary_reference():
    validator, _ = _schema()
    base = {"signal": "kick_events_v1", "preset": "scalar_per_frame", "output": "scalar"}
    assert not validator.is_valid({"projection": base})
    both = {**base, "follow": "song_occurrence_2", "pinned": "a" * 64}
    assert not validator.is_valid({"projection": both})
    assert validator.is_valid({"projection": {**base, "follow": "song_occurrence_2"}})
    assert validator.is_valid({"projection": {**base, "pinned": "a" * 64}})


def test_a_typed_asset_projection_declares_its_asset_type():
    validator, _ = _schema()
    asset = {"signal": "s", "pinned": "a" * 64, "preset": "custom", "output": "asset"}
    assert not validator.is_valid({"projection": asset})
    assert validator.is_valid({"projection": {**asset, "asset_type": "CURVE"}})
    scalar = {"signal": "s", "follow": "occ", "preset": "constant_only", "output": "scalar"}
    assert not validator.is_valid({"projection": {**scalar, "asset_type": "CURVE"}})


def test_the_schema_vocabulary_is_the_module_vocabulary():
    _, schema = _schema()
    projection = next(branch for branch in schema["$defs"]["input_binding"]["oneOf"]
                      if "projection" in branch["properties"])["properties"]["projection"]
    assert projection["properties"]["preset"]["enum"] == list(rc.LOWERING_PRESETS)
    assert projection["properties"]["output"]["enum"] == list(rc.PROJECTION_OUTPUTS)
    assert projection["required"] == ["signal", "preset", "output"]


# ---------------------------------------------------------------------------
# The frozen SDK vocabulary is mirrored, not forked
# ---------------------------------------------------------------------------


def test_the_projection_vocabulary_matches_the_frozen_sdk():
    assert rc.LOWERING_PRESETS == sdk_signals.LOWERING_PRESETS
    assert rc.DYNAMIC_BINDING_ON_SCALAR == sdk_signals.DYNAMIC_BINDING_ON_SCALAR


def test_the_refusal_shape_matches_the_frozen_sdk():
    assert rc.refusal(rc.UNKNOWN_OPERATION, "detail", "remedy") == sdk_refuse(
        rc.UNKNOWN_OPERATION, "detail", "remedy")


def test_the_positional_occurrence_code_matches_the_frozen_sdk():
    refused = validate_occurrence_id(0)
    assert refused["status"] == "refused"
    assert refused["code"] == rc.POSITIONAL_OCCURRENCE_ID
    assert refused["code"] in CORE_GRAMMAR["refusal_code"]


# ---------------------------------------------------------------------------
# Operations resolve from the descriptors — never from a hard-coded slot
# ---------------------------------------------------------------------------


def test_no_operation_is_hard_coded_in_the_contract():
    assert rc.HOST_OPERATIONS == {}
    operations = rc.operation_index(_dial_document())
    assert sorted(operations) == ["dial.mix@1"]
    assert operations["dial.mix@1"]["choices"][0]["owner"] == "dial.pack"


def test_a_non_media_target_may_omit_its_components():
    capabilities = {"camrig.orbit": {"family": "Process"}}
    row = _declaration("camrig.orbit", "camrig.orbit", components=None)
    index = rc.operation_index(_document([_provider("camrig.pack", "camrig.orbit", [row], capabilities)],
                                         capabilities))
    assert index["camrig.orbit@1"]["components"] == []
    admitted = rc.validate_occurrence_declaration("camrig.pack", row)
    assert "components" not in admitted


def test_a_media_target_must_name_a_real_component():
    capabilities = {"dial.mix": {"family": "Context"}}
    for components in (["depth"], [], ["video", "video"]):
        row = _declaration("dial.mix", "dial.mix", components=components)
        with pytest.raises(rc.ReferenceContractError) as caught:
            rc.validate_occurrence_declaration("dial.pack", row)
        assert caught.value.code == rc.INVALID_COMPONENTS


def test_a_provider_that_declares_no_occurrences_is_admitted():
    assert rc.validate_provider_occurrences("dial.pack", {"capabilities": {}}) == ()


def test_a_duplicate_media_source_is_refused_by_name():
    capabilities = {"dial.mix": {"family": "Context"}}
    row = _declaration("dial.mix", "dial.mix")
    fields = {"capabilities": capabilities, "occurrences": [row, dict(row)]}
    with pytest.raises(rc.ReferenceContractError) as caught:
        rc.validate_provider_occurrences("dial.pack", fields)
    assert caught.value.code == rc.DUPLICATE_OCCURRENCE
    assert "duplicate occurrence" in str(caught.value)


def test_a_changed_value_source_is_refused_by_name():
    capabilities = {"dial.mix": {"family": "Context"}}
    first = _provider("dial.a", "dial.mix", [_declaration("dial.mix", "dial.mix")], capabilities)
    changed = _declaration("dial.mix", "dial.mix", schema={"type": "string"})
    second = _provider("dial.b", "dial.mix", [changed], capabilities)
    with pytest.raises(rc.ReferenceContractError) as caught:
        rc.operation_index(_document([first, second], capabilities))
    assert caught.value.code == rc.EQUIVALENCE_MISMATCH


def test_a_source_changed_against_the_host_contract_is_refused_by_name(monkeypatch):
    monkeypatch.setitem(rc.HOST_OPERATIONS, "dial.mix@1", {"schema": dict(NUMBER), "default": 1})
    capabilities = {"dial.mix": {"family": "Context"}}
    row = _declaration("dial.mix", "dial.mix", schema={"type": "string"})
    with pytest.raises(rc.ReferenceContractError) as caught:
        rc.operation_index(_document([_provider("dial.pack", "dial.mix", [row], capabilities)],
                                     capabilities))
    assert caught.value.code == rc.HOST_OPERATION_MISMATCH


def test_a_withdrawn_provider_is_refused_by_name():
    served = rc.operation_index(_dial_document())
    assert rc.resolve_operation(served, "dial.mix", 1)["operation"] == "dial.mix"
    withdrawn = rc.operation_index(_document([], {"dial.mix": {"family": "Context"}}))
    with pytest.raises(rc.ReferenceContractError) as caught:
        rc.resolve_operation(withdrawn, "dial.mix", 1)
    assert caught.value.code == rc.UNKNOWN_OPERATION


# ---------------------------------------------------------------------------
# The projection binding, and the scalar-only refusal
# ---------------------------------------------------------------------------


def test_a_projection_binding_is_admitted():
    for binding in PROJECTIONS:
        admitted = rc.admit_projection_binding("dial.pack", binding)
        assert admitted["status"] == "accepted"
        assert admitted["output"] == binding["projection"]["output"]


def test_a_projection_with_a_missing_pin_is_refused_by_name():
    with pytest.raises(rc.ReferenceContractError) as caught:
        rc.admit_projection_binding(
            "dial.pack", {"projection": {"signal": "s", "preset": "scalar_per_frame", "output": "scalar"}})
    assert caught.value.code == rc.MISSING_PRIMARY_REFERENCE
    with pytest.raises(rc.ReferenceContractError) as caught:
        rc.admit_projection_binding(
            "dial.pack",
            {"projection": {"signal": "s", "pinned": "not-a-digest", "preset": "constant_only",
                            "output": "scalar"}})
    assert caught.value.code == rc.MISSING_PRIMARY_REFERENCE


def test_a_projection_with_a_positional_occurrence_is_refused_by_name():
    with pytest.raises(rc.ReferenceContractError) as caught:
        rc.admit_projection_binding(
            "dial.pack",
            {"projection": {"signal": "s", "follow": "2", "preset": "scalar_per_frame", "output": "scalar"}})
    assert caught.value.code == rc.POSITIONAL_OCCURRENCE_ID
    assert caught.value.code == validate_occurrence_id(2)["code"]


def test_a_dynamic_binding_on_a_scalar_only_target_is_refused_by_name():
    # camrig.orbit is a non-media target: no components, numeric value.
    capabilities = {"camrig.orbit": {"family": "Process"}}
    row = _declaration("camrig.orbit", "camrig.orbit", components=None)
    target = rc.operation_index(_document([_provider("camrig.pack", "camrig.orbit", [row], capabilities)],
                                          capabilities))["camrig.orbit@1"]
    with pytest.raises(rc.ReferenceContractError) as caught:
        rc.require_static_target("camrig.orbit@1", target, is_dynamic=True)
    assert caught.value.code == rc.DYNAMIC_BINDING_ON_SCALAR
    assert "scalar-only" in caught.value.detail
    # A static value on the same target is admitted...
    assert rc.require_static_target("camrig.orbit@1", target, is_dynamic=False)["status"] == "accepted"
    # ...and a dynamic binding on a media target is admitted too.
    with pytest.raises(rc.ReferenceContractError) as caught:
        rc.admit_projection_binding("camrig.pack", PROJECTIONS[0], target=target, is_dynamic=True)
    assert caught.value.code == rc.DYNAMIC_BINDING_ON_SCALAR
    media = rc.operation_index(_dial_document())["dial.mix@1"]
    assert rc.admit_projection_binding("dial.pack", PROJECTIONS[0], target=media, is_dynamic=True)["status"] == "accepted"


def test_a_projection_into_the_wrong_port_representation_is_refused_by_name():
    asset = {"projection": PROJECTIONS[2]["projection"]}
    with pytest.raises(rc.ReferenceContractError) as caught:
        rc.mismatched_projection_port("dial.pack", asset["projection"], "FLOAT")
    assert caught.value.code == rc.MISMATCHED_PROJECTION_PORT
    assert rc.mismatched_projection_port("dial.pack", asset["projection"], "CURVE")["status"] == "accepted"
