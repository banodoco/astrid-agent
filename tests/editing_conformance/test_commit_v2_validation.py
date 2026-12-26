"""Final-candidate validation stays atomic and leaves authored opaque data alone."""
from __future__ import annotations

import copy

import pytest

from astrid.core.timeline.authoring_bundle import AuthoringBundleError
from astrid.sdk.timeline.commit import bundle_from_document
from astrid.sdk.timeline.validation import validate_final_candidate
from tests.editing_conformance import test_recipe_scalar_commands as scalar_recipes
from tests.sdk.test_timeline_commit_provider_document import document_fixture

admitted_param_revisions = scalar_recipes.admitted_param_revisions
configured_project_pack = scalar_recipes.configured_project_pack


def candidate():
    return bundle_from_document(document_fixture(shared=False))


def shared_candidate():
    return bundle_from_document(document_fixture())


def _placement(value, occurrence_id):
    return next(row for row in value["placements"] if row["occurrence_id"] == occurrence_id)


def _shared_child_clips(value):
    return [clip for shot in value["shots"].values()
            for clip in shot["internal_timeline"]["clips"]]


def test_valid_candidate_keeps_unknown_authored_fields_verbatim():
    value = candidate()
    before = copy.deepcopy(value)
    validate_final_candidate(value)
    assert value == before
    assert value["parent"]["unknown"] == {"opaque": ["parent-1", None]}
    assert value["shots"]["chapter-shot"]["internal_timeline"]["unknown"] == [1, 2]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda value: value["parent"]["config"]["output"].update(
            fps={"numerator": 0, "denominator": 1}), "fps rational must be positive"),
        (lambda value: value["parent"]["clips"][0].update(at=-1), "must not be negative"),
        (lambda value: value["placements"][0].update(duration_ms=500), "half-open bounds"),
        (lambda value: value["parent"]["config"]["tracks"].append(
            {"id": "picture", "kind": "visual"}), "duplicate id"),
        (lambda value: value["parent"]["clips"][0].update(track="missing"), "existing track"),
    ],
)
def test_invalid_final_candidate_is_refused(change, message):
    value = candidate()
    change(value)
    with pytest.raises(AuthoringBundleError, match=message):
        validate_final_candidate(value)


def test_source_interval_is_checked_against_retained_asset_extent():
    value = candidate()
    internal = value["shots"]["chapter-shot"]["internal_timeline"]
    internal["registry"]["assets"]["picture"]["duration"] = 1
    internal["clips"][0].update(**{"from": 0.5, "to": 2})
    with pytest.raises(AuthoringBundleError, match="source interval exceeds"):
        validate_final_candidate(value)


@pytest.mark.parametrize("owner", ["parent", "child"])
def test_explicit_null_source_start_is_zero_for_arithmetic_and_remains_authored(owner):
    value = candidate()
    timeline = (value["parent"] if owner == "parent" else
                value["shots"]["chapter-shot"]["internal_timeline"])
    clip = timeline["clips"][0]
    clip.update(**{"from": None, "to": 2})
    timeline["registry"]["assets"]["picture"]["duration"] = 2
    if owner == "parent":
        timeline["config"]["clips"] = copy.deepcopy(timeline["clips"])
    before = copy.deepcopy(value)
    validate_final_candidate(value)
    assert value == before
    assert clip["from"] is None
    clip["to"] = 3
    with pytest.raises(AuthoringBundleError, match="source interval exceeds"):
        validate_final_candidate(value)


def test_known_element_parameter_uses_declared_value_schema():
    value = candidate()
    clip = value["parent"]["clips"][0]
    clip.update(clipType="am-sprite", params={"scale": 0})
    value["parent"]["config"]["clips"][0].update(clipType="am-sprite", params={"scale": 0})
    with pytest.raises(AuthoringBundleError, match="minimum"):
        validate_final_candidate(value)


def test_sealed_builtin_rejects_new_undeclared_parameter_but_retains_opaque_history():
    before = candidate()
    value = copy.deepcopy(before)
    clip = value["parent"]["clips"][0]
    clip.update(clipType="am-flap", params={"legacy": {"keep": [None, False]}})
    value["parent"]["config"]["clips"][0].update(
        clipType="am-flap", params={"legacy": {"keep": [None, False]}})
    with pytest.raises(AuthoringBundleError, match="not declared"):
        validate_final_candidate(value, baseline=before)

    clip["params"]["opaque"] = {"keep": [None, False, {}]}
    value["parent"]["config"]["clips"][0]["params"]["opaque"] = copy.deepcopy(
        clip["params"]["opaque"])
    # Existing opaque values remain eligible for round-trip retention.
    baseline = copy.deepcopy(value)
    clip["params"]["opaque"] = {"keep": [None, False, {}, "changed"]}
    value["parent"]["config"]["clips"][0]["params"]["opaque"] = copy.deepcopy(
        clip["params"]["opaque"])
    validate_final_candidate(value, baseline=baseline)


def test_production_validation_always_invokes_the_real_timing_adapter(monkeypatch):
    from astrid.sdk.timeline import _commit_timing_validation as timing

    value = candidate()
    before = copy.deepcopy(value)
    calls = []
    compile_candidate = timing.validate_candidate_timing

    def validate(bundle, *, baseline=None):
        calls.append(bundle)
        compile_candidate(bundle, baseline=baseline)

    monkeypatch.setattr(timing, "validate_candidate_timing", validate)
    validate_final_candidate(value)
    assert calls == [value]
    assert calls[0] is value
    assert value == before


@pytest.mark.parametrize(("owner", "field", "declaration"), [
    ("parent", "for", 0), ("parent", "for", -1),
    ("parent", "on", "c999"), ("parent", "until", "c999"),
    ("child", "for", -1), ("child", "on", "c999"), ("child", "until", "c999"),
    ("parent", "at_ms", 1000), ("parent", "from_ms", 0),
    ("parent", "to_ms", 2000), ("parent", "time_map", {}),
])
def test_production_validation_refuses_all_timing_probes(owner, field, declaration):
    value = candidate()
    rows = (value["parent"]["clips"] if owner == "parent" else
            value["shots"]["chapter-shot"]["internal_timeline"]["clips"])
    if field in ("for", "on", "until"):
        rows[0].setdefault("app", {}).setdefault("astrid", {})[field] = declaration
    else:
        rows[0][field] = declaration
        if field == "at_ms":
            rows[0].pop("at")
    if owner == "parent":
        value["parent"]["config"]["clips"] = copy.deepcopy(rows)
    before = copy.deepcopy(value)
    with pytest.raises(AuthoringBundleError, match="candidate.timing"):
        validate_final_candidate(value)
    assert value == before


def test_unchanged_selected_known_params_use_only_consumed_retained_schema(
        admitted_param_revisions, configured_project_pack):
    _, selected = admitted_param_revisions
    options = scalar_recipes.schema_options(configured_project_pack, selected)
    value = candidate()
    clip = value["parent"]["clips"][0]
    clip.update(clipType=selected["id"], elementRef=selected,
                params={"seed": 16, "opaque": {"keep": [None, False]}})
    value["parent"]["config"]["clips"] = copy.deepcopy(value["parent"]["clips"])
    baseline = copy.deepcopy(value)
    # An unrelated edit retains the authored literal without guessing a schema.
    validate_final_candidate(value, baseline=baseline)
    verified, _ = options["schema_inputs"][0]
    validate_final_candidate(value, baseline=baseline, realm_id="realm",
                             schema_inputs=[(verified, {})])
    # A consumed portable declaration is authority even for an unchanged field.
    with pytest.raises(AuthoringBundleError, match="16|10"):
        validate_final_candidate(value, baseline=baseline, **{
            key: options[key] for key in ("realm_id", "schema_inputs")})
    assert value == baseline
    clip["params"]["seed"] = 8
    value["parent"]["config"]["clips"] = copy.deepcopy(value["parent"]["clips"])
    with pytest.raises(AuthoringBundleError, match="declaration is unavailable"):
        validate_final_candidate(value, baseline=baseline, realm_id="realm",
                                 schema_inputs=[(verified, {})])
    validate_final_candidate(value, baseline=baseline, **{
        key: options[key] for key in ("realm_id", "schema_inputs")})


# SWN-1 recorded the boundary; SWN-3 saves the chosen window: in the shared
# fixture both uses (occ-a, occ-b) place the same shot whose retained child
# ends at 7s (clip-b at 5 + hold 2). Shortening a use to exactly that end, one
# ms short of it, or 500 ms below it all pass, although the retained child
# overruns the new bound, because only the placement window changed. A window
# ending at the retained clip's start (5000 ms) or before it (4000 ms) passes
# too, provided duration_ms stays positive.
@pytest.mark.parametrize(("occurrence_id", "duration_ms", "accepted"), [
    ("occ-b", 7000, True),
    ("occ-b", 6999, True),
    ("occ-b", 6500, True),
    ("occ-b", 5000, True),
    ("occ-b", 4000, True),
    # Wrong-use control: the first use is bounded by the same retained child end.
    ("occ-a", 7000, True),
    ("occ-a", 6500, True),
])
def test_second_use_cut_records_retained_child_end_boundary(occurrence_id, duration_ms, accepted):
    baseline = shared_candidate()
    value = copy.deepcopy(baseline)
    _placement(value, occurrence_id)["duration_ms"] = duration_ms
    before = copy.deepcopy(value)
    if accepted:
        validate_final_candidate(value, baseline=baseline)
    else:
        with pytest.raises(AuthoringBundleError, match="half-open bounds"):
            validate_final_candidate(value, baseline=baseline)
    assert value == before
    other = "occ-a" if occurrence_id == "occ-b" else "occ-b"
    assert _placement(value, other) == _placement(baseline, other)
    assert value["shots"] == baseline["shots"]


@pytest.mark.parametrize(("hold", "accepted"), [(1.5, True), (2, True)])
def test_second_use_cut_boundary_tracks_retained_child_end(hold, accepted):
    # Fixed 6500 ms cut (the 3000 -> 2500 shape): accepted when the retained
    # child ends at 6500 and when it ends at 7000 alike.
    baseline = shared_candidate()
    for clip in _shared_child_clips(baseline):
        if clip["id"] == "clip-b":
            clip["hold"] = hold
    value = copy.deepcopy(baseline)
    _placement(value, "occ-b")["duration_ms"] = 6500
    before = copy.deepcopy(value)
    if accepted:
        validate_final_candidate(value, baseline=baseline)
    else:
        with pytest.raises(AuthoringBundleError, match="half-open bounds"):
            validate_final_candidate(value, baseline=baseline)
    assert value == before
    assert _placement(value, "occ-a") == _placement(baseline, "occ-a")
    assert value["shots"] == baseline["shots"]


def test_fractional_duration_ms_is_refused():
    baseline = shared_candidate()
    value = copy.deepcopy(baseline)
    _placement(value, "occ-b")["duration_ms"] = 2500.5
    before = copy.deepcopy(value)
    with pytest.raises(AuthoringBundleError, match="must be an integer"):
        validate_final_candidate(value, baseline=baseline)
    assert value == before


def test_newly_overlong_child_is_refused_even_at_the_exact_boundary():
    # Guard SWN-3 must keep: extending the child itself past the window is a
    # child edit, not a placement cut, and stays refused at the exact boundary.
    baseline = shared_candidate()
    value = copy.deepcopy(baseline)
    _placement(value, "occ-b")["duration_ms"] = 7000
    for clip in _shared_child_clips(value):
        if clip["id"] == "clip-b":
            clip["hold"] = 2.5
    before = copy.deepcopy(value)
    with pytest.raises(AuthoringBundleError, match="half-open bounds"):
        validate_final_candidate(value, baseline=baseline)
    assert value == before
