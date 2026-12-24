"""Pre-RS1 resource-contract probes for Plan 149 (Composable signals and modulation).

Home named by the plan's test inventory: *"The four resource-contract probes join
MOD-2 and RS1 and are carried by a new ``tests/core/pack/test_resource_contract.py``."*
This module turns the four host-neutral resource-contract probes — ``Wan``
temporal grouping, ``H3-AudioRefine`` ``hold`` claims, ``BFSNodes`` spatial mask
and an invented third-party resource — together with the ``T31–T34`` cases
(named-policy arbitration, ``scheduled`` vs ``fired`` receipts, the host frame
map and target-declared composition) into runnable, deterministic CPU tests.

Each probe exercises the same generic core the host adapts — a requirement, a
receipt, a refusal, arbitration, holds, masks, grouping and composition — now
carried by ``astrid.sdk.resource_contract`` (pure standard library), which the
probes import. The core carries **no** H3 term, node name or pack identity — the
host vocabulary lives only in adapter *data*. Every probe therefore asserts the
two properties the plan requires *before the wire freeze*: the behaviour is
specified, and the core wire format needs **zero** edits to express it. RS1.1
adds the six refusal classes (cycles, incompatible units, duplicate writers,
bare-name inputs, positional occurrence ids, unexposed overrides) and the
projection identity, each exercised below.

CPU only: Python standard library, deterministic, no GPU, no live rendering, no
network, no third-party package.
"""

from __future__ import annotations

import json

from astrid.sdk.resource_contract import (
    CORE_GRAMMAR,
    HOLD_TICKS as _TICKS,
    MASK_KINDS,
    REDUCERS,
    ProjectionIdentity,
    admit_mask,
    arbitrate,
    blocked_hits,
    check_duplicate_writers,
    combine_holds,
    compose,
    core_grammar_digest,
    core_term_count,
    group_temporally,
    hold_vector,
    make_hold_claim,
    project_frames,
    resolve_target,
    run_steps,
    validate_dependency_graph,
    validate_frame_map,
    validate_input_ref,
    validate_occurrence_id,
    validate_override,
    validate_units,
)


# ===========================================================================
# T31 — two attention writers over one span: named-policy arbitration / refusal
# ===========================================================================


def test_t31_writers_share_a_named_policy_and_are_arrival_order_invariant():
    span = "acme.attention@1 :: res:attention.temporal@[0,8)"
    b1 = {"binding": "binding:b1", "policy": "elementwise.min", "value": 0.25}
    b2 = {"binding": "binding:b2", "policy": "elementwise.min", "value": 0.90}

    forward = arbitrate(span, [b1, b2])
    reverse = arbitrate(span, [b2, b1])

    assert forward["status"] == "accepted"
    assert forward["policy"] == "elementwise.min"
    assert forward["order"] == ["binding:b1", "binding:b2"]
    assert forward["value"] == 0.25
    # the arbitrated value is invariant under arrival order ...
    assert forward["value"] == reverse["value"] == 0.25
    # ... while silent last-writer-wins would not be.
    assert [b1, b2][-1]["value"] == 0.90 != forward["value"]
    assert [b2, b1][-1]["value"] == 0.25


def test_t31_conflicting_policies_are_refused_naming_writers_and_policies():
    span = "acme.attention@1 :: res:attention.temporal@[0,8)"
    verdict = arbitrate(span, [
        {"binding": "binding:b1", "policy": "elementwise.min", "value": 0.25},
        {"binding": "binding:b2", "policy": "sum_saturating", "value": 0.90},
    ])
    assert verdict["status"] == "refused"
    assert verdict["code"] == "conflicting_writers"
    for term in ("binding:b1", "binding:b2", "elementwise.min", "sum_saturating"):
        assert term in verdict["detail"]
    assert verdict["remedy"]


def test_t31_unregistered_policy_is_refused_by_name_never_defaulted():
    verdict = arbitrate("acme.attention@1 :: res:attention.temporal@[0,8)", [
        {"binding": "binding:b9", "policy": "pack_alpha.squash@3", "value": 0.5},
    ])
    assert verdict["status"] == "refused"
    assert verdict["code"] == "unknown_policy"
    assert "binding:b9" in verdict["detail"]
    assert "pack_alpha.squash@3" in verdict["detail"]


# ===========================================================================
# T32 — a bound control on a step the engine skips
# ===========================================================================


def test_t32_skipped_step_is_scheduled_not_fired_and_claims_no_influence():
    skipped = run_steps(skip_unchanged=True)
    row = skipped[2]
    assert row["scheduled"] is True
    assert row["fired"] is False
    assert row["may_skip_inner"] is True
    assert row["observed"]["influence"] == "none"

    # A receipt that reads influence off *scheduling* is wrong.
    naive = [{"binding": r["binding"], "observed": {"influence": "applied"}}
             for r in skipped]
    assert naive[2]["observed"]["influence"] == "applied"
    assert naive[2]["observed"]["influence"] != row["observed"]["influence"]


def test_t32_stateless_signal_makes_a_skipped_step_equal_a_fired_one():
    skipped = run_steps(skip_unchanged=True)
    full = run_steps(skip_unchanged=False)

    for r in skipped + full:
        assert r["fired"] == (r["observed"]["influence"] == "applied")
        if not r["fired"]:
            assert r["observed"]["influence"] == "none"

    assert [r["value"] for r in skipped] == [r["value"] for r in full]


# ===========================================================================
# T33 — the host-supplied canvas-to-sampled frame map
# ===========================================================================


class _Sampler:
    """Counts calls: a refused map must never reach the sampler."""

    def __init__(self):
        self.calls = 0

    def sample(self, sampled_frame):
        self.calls += 1
        return sampled_frame  # identity sampling: the coefficient is the frame index


def test_t33_one_to_one_map_is_accepted_and_sampled():
    sampler = _Sampler()
    verdict, coefficients = project_frames(
        "host.canvas_to_sampled", {"0": [0], "1": [1], "2": [2], "3": [3]}, sampler)
    assert verdict["status"] == "accepted"
    assert verdict["sampled"] == [0, 1, 2, 3]
    assert coefficients == [0, 1, 2, 3]
    assert sampler.calls == 4


def test_t33_one_to_many_map_is_refused_by_name_before_sampling():
    sampler = _Sampler()
    verdict, coefficients = project_frames(
        "host.canvas_to_sampled", {"0": [0], "1": [1], "2": [2, 3], "3": [4]}, sampler)
    assert verdict["status"] == "refused"
    assert verdict["code"] == "frame_map_not_one_to_one"
    assert coefficients is None
    assert "host.canvas_to_sampled" in verdict["detail"]
    assert "canvas frame 2" in verdict["detail"]
    assert sampler.calls == 0


def test_t33_many_to_one_map_is_accepted_when_each_canvas_frame_reads_one_frame():
    # The 48-to-24 fps map T04 needs: many canvas frames read one sampled frame.
    # The old probe refused this, which rejected the map the colour consumer needs.
    sampler = _Sampler()
    verdict, coefficients = project_frames(
        "host.canvas_to_sampled", {"0": [0], "1": [0], "2": [1], "3": [1]}, sampler)
    assert verdict["status"] == "accepted"
    assert verdict["sampled"] == [0, 0, 1, 1]
    assert coefficients == [0, 1, 2, 3]
    assert sampler.calls == 4


def test_t33_declared_hold_is_accepted_but_an_undeclared_repeat_is_refused():
    # The HP-4 form: canvas frame 1 holds sampled frames 1 and 2. Declared, it is
    # accepted; undeclared, it is refused — with the one stable code, never two.
    declared = validate_frame_map(
        "host.canvas_to_sampled", {"0": [0], "1": [1, 2], "2": [3]}, holds=(1,))
    assert declared["status"] == "accepted"
    assert declared["sampled"] == [0, 1, 3]

    undeclared = validate_frame_map(
        "host.canvas_to_sampled", {"0": [0], "1": [1, 2], "2": [3]})
    assert undeclared["status"] == "refused"
    assert undeclared["code"] == "frame_map_not_one_to_one"
    assert "canvas frame 1" in undeclared["detail"]
    assert undeclared["remedy"]


def test_t33_a_map_that_skips_a_canvas_frame_is_refused_by_the_same_code():
    skipped = validate_frame_map("host.canvas_to_sampled", {"0": [0], "2": [1]})
    assert skipped["status"] == "refused"
    assert skipped["code"] == "malformed_frame_map"
    # The refusal carries exactly one code: no second spelling for one condition.
    assert set(skipped) == {"status", "code", "detail", "remedy"}


# ===========================================================================
# T34 — a timed control stacked with another: target-declared composition
# ===========================================================================

# The pack nouns are an ADAPTER legend (data); the core sees only generic axis
# roles, so the pack nouns never enter the core wire.
ADAPTER_LEGEND = {"dial": "axis_a", "turbo": "axis_b"}

TARGET_COMPOSING = {
    "target": "acme.motion@1",
    "composition": {
        "op": "product",
        "order": ["axis_a", "axis_b"],
        "reducers": {"axis_a": "mean", "axis_b": "peak"},  # the target owns these
    },
}
TARGET_STRICT = {"target": "acme.motion_strict@1"}         # declares no composition


def test_t34_declared_composition_applies_in_recorded_order():
    stacked = [{"binding": "binding:b1", "axis": "axis_a", "value": 0.50},
               {"binding": "binding:b2", "axis": "axis_b", "value": 2.00}]
    result = compose(TARGET_COMPOSING, stacked)
    assert result["status"] == "accepted"
    assert result["op"] == "product"
    assert result["order"] == ["axis_a", "axis_b"]
    assert result["effective"] == 1.0
    assert [s["reducer"] for s in result["steps"]] == ["mean", "peak"]
    assert [s["out"] for s in result["steps"]] == [0.50, 1.00]


def test_t34_target_without_a_declared_composition_refuses_the_stack_by_name():
    stacked = [{"binding": "binding:b1", "axis": "axis_a", "value": 0.50},
               {"binding": "binding:b2", "axis": "axis_b", "value": 2.00}]
    verdict = compose(TARGET_STRICT, stacked)
    assert verdict["status"] == "refused"
    assert verdict["code"] == "composition_not_declared"
    assert "acme.motion_strict@1" in verdict["detail"]


def test_t34_single_binding_needs_no_composition():
    result = compose(TARGET_STRICT, [{"binding": "binding:b1", "axis": "axis_a",
                                      "value": 0.50}])
    assert result["status"] == "accepted"
    assert result["order"] == ["axis_a"]
    assert result["effective"] == 0.50



# ===========================================================================
# RS1.8 — composition resolves duplicates, undeclared axes, neutrals and the
# footprint; an unknown required target is refused by name
# ===========================================================================

# A composing target that declares a neutral value for its unbound axis.
TARGET_NEUTRAL = {
    "target": "acme.motion_neutral@1",
    "composition": {
        "op": "product",
        "order": ["axis_a", "axis_b"],
        "reducers": {"axis_a": "mean", "axis_b": "peak"},
        "neutral": {"axis_b": 1.0},
    },
}

# The host *footprint* (data): one core target may lower to several host entries.
FOOTPRINT = {
    "acme.motion@1": [
        {"entry": "node:motion.a", "axis": "axis_a"},
        {"entry": "node:motion.b", "axis": "axis_b"},
    ],
}

# A target whose declared composition covers exactly one axis: two writers on
# that axis were collapsed by the old fixture (0.10 winning) — the silent
# last-writer-wins the contract forbids.
TARGET_SINGLE_AXIS = {
    "target": "acme.dial@1",
    "composition": {
        "op": "product",
        "order": ["axis_a"],
        "reducers": {"axis_a": "mean"},
    },
}


def test_rs18_duplicate_axis_is_refused_naming_both_controls():
    verdict = compose(TARGET_SINGLE_AXIS, [
        {"binding": "binding:b1", "axis": "axis_a", "value": 0.50},
        {"binding": "binding:b2", "axis": "axis_a", "value": 0.10},
    ])
    assert verdict["status"] == "refused"
    assert verdict["code"] == "duplicate_writers"
    assert "binding:b1" in verdict["detail"] and "binding:b2" in verdict["detail"]
    assert "axis_a" in verdict["detail"]
    assert "acme.dial@1" in verdict["detail"]
    assert verdict["remedy"]


def test_rs18_undeclared_axis_is_refused_naming_both_controls():
    verdict = compose(TARGET_COMPOSING, [
        {"binding": "binding:b1", "axis": "axis_a", "value": 0.50},
        {"binding": "binding:b2", "axis": "axis_b", "value": 2.00},
        {"binding": "binding:b3", "axis": "axis_z", "value": 0.30},
    ])
    assert verdict["status"] == "refused"
    assert verdict["code"] == "composition_not_declared"
    assert "binding:b3" in verdict["detail"] and "axis_z" in verdict["detail"]
    assert "acme.motion@1" in verdict["detail"]
    assert verdict["remedy"]


def test_rs18_partial_binding_uses_the_declared_neutral_value():
    result = compose(TARGET_NEUTRAL, [
        {"binding": "binding:b1", "axis": "axis_a", "value": 0.50},
    ])
    assert result["status"] == "accepted"
    assert result["order"] == ["axis_a", "axis_b"]
    assert [s["axis"] for s in result["steps"]] == ["axis_a", "axis_b"]
    assert [s["bound"] for s in result["steps"]] == [True, False]
    assert result["effective"] == 0.50          # 0.50 * neutral(axis_b = 1.0)
    unbound = result["steps"][1]
    assert unbound["in"] == 1.0 and unbound["reducer"] == "peak"


def test_rs18_partial_binding_without_a_declared_neutral_is_refused():
    verdict = compose(TARGET_COMPOSING, [
        {"binding": "binding:b1", "axis": "axis_a", "value": 0.50},
    ])
    assert verdict["status"] == "refused"
    assert verdict["code"] == "composition_not_declared"
    assert "axis_b" in verdict["detail"]
    assert verdict["remedy"]


def test_rs18_unknown_required_target_is_refused_by_name():
    verdict = resolve_target({"target": "acme.ghost@1"}, FOOTPRINT)
    assert verdict["status"] == "refused"
    assert verdict["code"] == "unknown_target"
    assert "acme.ghost@1" in verdict["detail"]
    assert verdict["remedy"]


def test_rs18_one_target_resolves_to_two_footprint_entries():
    verdict = resolve_target({"target": "acme.motion@1"}, FOOTPRINT)
    assert verdict["status"] == "accepted"
    assert verdict["target"] == "acme.motion@1"
    assert [e["entry"] for e in verdict["entries"]] == ["node:motion.a", "node:motion.b"]
    # a target absent from the footprint is refused, never resolved to nothing.
    assert resolve_target({"target": "acme.absent@1"}, FOOTPRINT)["code"] == "unknown_target"


def test_rs18_core_grammar_carries_the_footprint_vocabulary():
    assert "footprint" in CORE_GRAMMAR
    assert "unknown_target" in CORE_GRAMMAR["refusal_code"]
    assert "duplicate_writers" in CORE_GRAMMAR["refusal_code"]
    assert "composition_not_declared" in CORE_GRAMMAR["refusal_code"]

# ===========================================================================
# RP-1  Wan temporal grouping — a non-H3 resource groups with grouping as data
# ===========================================================================


def test_rp1_non_h3_resource_groups_temporally_with_grouping_as_data():
    verdict = group_temporally(10, {"group_size": 4, "group_mode": "contiguous"})
    assert verdict["status"] == "accepted"
    assert verdict["groups"] == [[0, 1, 2, 3], [4, 5, 6, 7], [8, 9]]

    # the same core path with a different grouping is a different result:
    other = group_temporally(10, {"group_size": 3, "group_mode": "contiguous"})
    assert other["groups"] == [[0, 1, 2], [3, 4, 5], [6, 7, 8], [9]]


def test_rp1_bad_grouping_is_refused_by_name():
    assert group_temporally(4, {"group_size": 0})["code"] == "unknown_grouping"
    assert group_temporally(4, {"group_size": "auto"})["code"] == "unknown_grouping"
    assert group_temporally(4, {"group_size": 2, "group_mode": "strided"})["code"] == "unknown_grouping"


# ===========================================================================
# RP-2  H3-AudioRefine hold claims — independent domains, combine by elementwise min
# ===========================================================================


def test_rp2_video_hold_never_freezes_audio():
    claim = make_hold_claim(["video"], (3, 7))
    assert claim["status"] == "accepted"
    video = hold_vector(claim["region"])
    audio = hold_vector((0, 0))  # no audio claim
    assert video[:3] == [1.0, 1.0, 1.0]
    assert video[3:7] == [0.0, 0.0, 0.0, 0.0]
    assert video[7:] == [1.0] * 5
    # freezing video leaves audio entirely free.
    assert audio == [1.0] * len(_TICKS)


def test_rp2_holds_combine_by_elementwise_min_and_a_hard_zero_stays_zero():
    a = hold_vector((3, 7))
    b = hold_vector((5, 9))
    combined = combine_holds(a, b)
    assert combined[3] == 0.0
    assert combined[5] == 0.0 and combined[8] == 0.0
    assert combined[0] == 1.0
    # a hard zero from either claim survives the combine (no un-holding).
    assert combined[4] == 0.0 and combined[6] == 0.0


def test_rp2_partly_covered_tick_rounds_toward_protection():
    # region [3.5, 4.0) only partly covers the unit cell [3, 4) — round to held.
    vector = hold_vector((3.5, 4.0))
    assert vector[3] == 0.0
    assert vector[2] == 1.0 and vector[4] == 1.0


def test_rp2_a_claim_freezing_two_domains_is_refused_by_name():
    verdict = make_hold_claim(["video", "audio"], (3, 7))
    assert verdict["status"] == "refused"
    assert verdict["code"] == "multi_domain_hold"
    assert verdict["remedy"]
    assert make_hold_claim(["depth"], (3, 7))["code"] == "unknown_domain"


# ===========================================================================
# RP-3  BFSNodes spatial mask — distinct from a temporal hold, refused in v1
# ===========================================================================


def test_rp3_spatial_mask_is_a_distinct_kind_from_a_temporal_hold():
    assert MASK_KINDS[0] != MASK_KINDS[1]
    accepted = admit_mask("temporal_hold")
    refused = admit_mask("spatial_mask")
    assert accepted["status"] == "accepted"
    assert refused["status"] == "refused"
    # a spatial mask is never silently treated as a temporal hold.
    assert refused["code"] == "spatial_mask_not_supported"
    assert refused["code"] != "unknown_mask_kind"


def test_rp3_unknown_mask_kind_is_refused_by_name():
    assert admit_mask("block_depth")["code"] == "unknown_mask_kind"


# ===========================================================================
# RP-4  an invented third-party resource composes; a second writer is refused
# ===========================================================================


def test_rp4_invented_resource_composes_deterministically():
    span = "acme.flux@1 :: res:flux.channel@[0,4)"
    writers = [
        {"binding": "binding:b1", "policy": "sum_saturating", "value": 0.40},
        {"binding": "binding:b2", "policy": "sum_saturating", "value": 0.30},
    ]
    first = arbitrate(span, writers)
    second = arbitrate(span, list(reversed(writers)))
    assert first["status"] == "accepted"
    assert first["value"] == 0.70
    # deterministic under arrival order.
    assert first == second


def test_rp4_conflicting_second_writer_is_refused_by_name():
    span = "acme.flux@1 :: res:flux.channel@[0,4)"
    verdict = arbitrate(span, [
        {"binding": "binding:b1", "policy": "sum_saturating", "value": 0.40},
        {"binding": "binding:b2", "policy": "elementwise.max", "value": 0.30},
    ])
    assert verdict["status"] == "refused"
    assert verdict["code"] == "conflicting_writers"
    assert "binding:b1" in verdict["detail"] and "binding:b2" in verdict["detail"]


# ===========================================================================
# Host-neutrality — the core wire carries none of the host's vocabulary
# ===========================================================================


def test_core_grammar_carries_no_host_vocabulary():
    assert blocked_hits(json.dumps(CORE_GRAMMAR, sort_keys=True)) == []
    assert core_term_count() > 0
    assert len(core_grammar_digest()) == 64


def test_sample_wires_carry_no_host_vocabulary():
    wires = [
        # RP-1 grouping requirement (an invented resource, grouping as data)
        {"requirement": {"target": {"namespace": "acme", "name": "resource",
                                    "version": 1},
                         "capabilities": ["scalar_per_frame"],
                         "parameters": {"grouping": {"group_size": 4,
                                                     "group_mode": "contiguous"}}}},
        # RP-2 hold claim
        {"requirement": {"target": {"namespace": "acme", "name": "refine",
                                    "version": 1},
                         "capabilities": ["temporal_hold"],
                         "parameters": {"domain": "video", "region": [3, 7]}}},
        # RP-3 mask requirement
        {"requirement": {"target": {"namespace": "acme", "name": "mask",
                                    "version": 1},
                         "capabilities": ["temporal_hold"],
                         "parameters": {"mask_kind": "temporal_hold"}}},
        # T31/T34 receipt
        {"receipt": {"binding": "binding:b1", "target": "acme.attention@1",
                     "scheduled": True, "fired": True, "may_skip_inner": False,
                     "declared": {"influence": "scheduled"},
                     "observed": {"influence": "applied"},
                     "order": ["binding:b1", "binding:b2"],
                     "effective": 1.0, "steps": []}},
    ]
    for wire in wires:
        assert blocked_hits(json.dumps(wire, sort_keys=True)) == []


# ===========================================================================
# RS1.1 — dependency cycles are refused by name
# ===========================================================================


def test_rs11_acyclic_dependency_graph_is_accepted_in_dependency_order():
    verdict = validate_dependency_graph({
        "binding:b3": ["operator:o1"],
        "operator:o1": ["binding:b2"],
        "binding:b2": [],
    })
    assert verdict["status"] == "accepted"
    order = verdict["order"]
    assert order.index("binding:b2") < order.index("operator:o1")
    assert order.index("operator:o1") < order.index("binding:b3")


def test_rs11_cyclic_dependency_graph_is_refused_naming_the_cycle():
    verdict = validate_dependency_graph({
        "binding:b1": ["operator:o1"],
        "operator:o1": ["binding:b1"],
    })
    assert verdict["status"] == "refused"
    assert verdict["code"] == "dependency_cycle"
    assert "binding:b1" in verdict["detail"] and "operator:o1" in verdict["detail"]
    assert verdict["remedy"]


def test_rs11_self_dependency_is_a_cycle():
    verdict = validate_dependency_graph({"binding:b1": ["binding:b1"]})
    assert verdict["status"] == "refused"
    assert verdict["code"] == "dependency_cycle"


# ===========================================================================
# RS1.1 — incompatible units are refused by name
# ===========================================================================


def test_rs11_same_unit_quantities_combine():
    verdict = validate_units([
        {"binding": "binding:b1", "unit": "scalar"},
        {"binding": "binding:b2", "unit": "scalar"},
    ])
    assert verdict["status"] == "accepted"
    assert verdict["unit"] == "scalar"
    assert verdict["bindings"] == ["binding:b1", "binding:b2"]


def test_rs11_incompatible_units_are_refused_naming_each_quantity():
    verdict = validate_units([
        {"binding": "binding:b1", "unit": "scalar"},
        {"binding": "binding:b2", "unit": "seconds"},
    ])
    assert verdict["status"] == "refused"
    assert verdict["code"] == "incompatible_units"
    assert "binding:b1 (scalar)" in verdict["detail"]
    assert "binding:b2 (seconds)" in verdict["detail"]
    assert verdict["remedy"]


# ===========================================================================
# RS1.1 — duplicate writers are refused by name
# ===========================================================================


def test_rs11_one_writer_per_binding_is_accepted():
    verdict = check_duplicate_writers([
        {"binding": "binding:b1", "writer": "writer:w1"},
        {"binding": "binding:b2", "writer": "writer:w1"},  # one writer, two bindings
    ])
    assert verdict["status"] == "accepted"
    assert verdict["bindings"] == ["binding:b1", "binding:b2"]


def test_rs11_two_writers_on_one_binding_are_refused_by_name():
    verdict = check_duplicate_writers([
        {"binding": "binding:b1", "writer": "writer:w1"},
        {"binding": "binding:b1", "writer": "writer:w2"},
    ])
    assert verdict["status"] == "refused"
    assert verdict["code"] == "duplicate_writers"
    assert "binding:b1" in verdict["detail"]
    assert "writer:w1" in verdict["detail"] and "writer:w2" in verdict["detail"]
    assert verdict["remedy"]


# ===========================================================================
# RS1.1 — bare-name inputs are refused by name
# ===========================================================================


def test_rs11_qualified_input_reference_is_accepted():
    verdict = validate_input_ref("family.instance")
    assert verdict["status"] == "accepted"
    assert verdict["family"] == "family"
    assert verdict["instance"] == "instance"


def test_rs11_bare_name_input_is_refused_by_name():
    for bare in ("foo", "", "foo.", ".foo"):
        verdict = validate_input_ref(bare)
        assert verdict["status"] == "refused"
        assert verdict["code"] == "bare_name_input"
        assert verdict["remedy"]


# ===========================================================================
# RS1.1 — positional occurrence ids are refused by name
# ===========================================================================


def test_rs11_durable_occurrence_id_is_accepted():
    verdict = validate_occurrence_id("occ:clip-3#layer-2")
    assert verdict["status"] == "accepted"
    assert verdict["occurrence"] == "occ:clip-3#layer-2"


def test_rs11_positional_occurrence_id_is_refused_by_name():
    for positional in (0, 3, "3", "-1", ""):
        verdict = validate_occurrence_id(positional)
        assert verdict["status"] == "refused"
        assert verdict["code"] == "positional_occurrence_id"
        assert verdict["remedy"]


# ===========================================================================
# RS1.1 — unexposed overrides are refused by name
# ===========================================================================

_TARGET_EXPOSED = {"target": "acme.surface@1", "exposed": ["strength", "seed"]}


def test_rs11_override_of_an_exposed_field_is_accepted():
    verdict = validate_override(_TARGET_EXPOSED, {"binding": "binding:b1",
                                                  "field": "strength", "value": 0.5})
    assert verdict["status"] == "accepted"
    assert verdict["field"] == "strength"
    assert verdict["value"] == 0.5


def test_rs11_override_of_an_unexposed_field_is_refused_by_name():
    verdict = validate_override(_TARGET_EXPOSED, {"binding": "binding:b1",
                                                  "field": "hidden", "value": 0.5})
    assert verdict["status"] == "refused"
    assert verdict["code"] == "unexposed_override"
    assert "hidden" in verdict["detail"]
    assert "acme.surface@1" in verdict["detail"]
    assert "binding:b1" in verdict["detail"]


# ===========================================================================
# RS1.1 — the projection identity (occurrence, axis, origin, frame map, reducer)
# ===========================================================================


def test_rs11_projection_identity_round_trips_through_its_mapping():
    identity = ProjectionIdentity(
        occurrence="occ:clip-3#layer-2",
        axis="axis_a",
        origin="canvas",
        frame_map={"0": [0], "1": [1], "2": [2], "3": [3]},
        reducer="mean",
    )
    mapping = identity.to_mapping()
    assert set(mapping) == {"occurrence", "axis", "origin", "frame_map", "reducer"}
    assert mapping["reducer"] == "mean"
    assert ProjectionIdentity.from_mapping(mapping) == identity
    # the wire spelling (JSON) round-trips too: lists decode to equal maps.
    assert ProjectionIdentity.from_mapping(json.loads(json.dumps(mapping))) == identity


def test_rs11_projection_identity_validates_its_reducer_and_occurrence():
    accepted = ProjectionIdentity("occ:clip-3", "axis_a", "canvas", {}, "peak")
    assert accepted.reducer in REDUCERS
    assert accepted.validate()["status"] == "accepted"

    bad_reducer = ProjectionIdentity("occ:clip-3", "axis_a", "canvas", {}, "median")
    verdict = bad_reducer.validate()
    assert verdict["status"] == "refused"
    assert verdict["code"] == "unknown_reducer"
    assert "median" in verdict["detail"]

    positional = ProjectionIdentity("2", "axis_a", "canvas", {}, "mean")
    assert positional.validate()["code"] == "positional_occurrence_id"

def test_rs11_projection_identity_refuses_a_one_to_many_frame_map():
    # One canvas frame that reads two sampled frames has no single colour to emit.
    # A *many*-to-one map (the 48-to-24 fps case) is accepted by the same rule.
    identity = ProjectionIdentity("occ:clip-3", "axis_a", "canvas",
                                  {"0": [0], "1": [1, 2], "2": [3]}, "mean")
    verdict = identity.validate()
    assert verdict["status"] == "refused"
    assert verdict["code"] == "frame_map_not_one_to_one"

    many_to_one = ProjectionIdentity("occ:clip-3", "axis_a", "canvas",
                                     {"0": [0], "1": [0], "2": [1]}, "mean")
    assert many_to_one.validate()["status"] == "accepted"


def test_rs11_core_grammar_carries_the_six_rs11_refusal_classes():
    codes = CORE_GRAMMAR["refusal_code"]
    for code in ("dependency_cycle", "incompatible_units", "duplicate_writers",
                 "bare_name_input", "positional_occurrence_id",
                 "unexposed_override"):
        assert code in codes


# ===========================================================================
# T01–T03 — one asset placed twice, two rows over one target, two assets
# lowered through one target: the identity, occurrence and materialization
# cases the pre-freeze bar names (RS1.2)
# ===========================================================================


def test_t01_two_occurrences_of_one_asset_are_two_distinct_projections():
    # One asset placed twice is two occurrences, and the projection identity names
    # the occurrence — so selecting the same asset a second time never collapses to
    # asset-only resolution.
    asset = "clip:song.wav"
    first = ProjectionIdentity(f"{asset}#occ-1", "axis_a", "decoded_audio",
                               {"0": [0]}, "peak")
    second = ProjectionIdentity(f"{asset}#occ-2", "axis_a", "decoded_audio",
                                {"0": [0]}, "peak")
    assert first != second
    assert first.validate()["status"] == "accepted"
    assert second.validate()["status"] == "accepted"

    # An asset-only (positional) identity is refused by name, so the second
    # placement can never be resolved as the first.
    asset_only = ProjectionIdentity("0", "axis_a", "decoded_audio", {"0": [0]}, "peak")
    assert asset_only.validate()["code"] == "positional_occurrence_id"


def test_t02_two_rows_over_one_target_keep_two_authored_identities():
    # Two independent rows over one target are two authored binding identities, each
    # with its own effective application; a repeated claim on one identity is the
    # silent collapse the contract forbids, and is refused by name.
    rows = [{"binding": "binding:row-a", "axis": "axis_a", "value": 0.50},
            {"binding": "binding:row-b", "axis": "axis_b", "value": 2.00}]
    verdict = compose(TARGET_COMPOSING, rows)
    assert verdict["status"] == "accepted"
    assert [(s["axis"], s["out"]) for s in verdict["steps"]] == [
        ("axis_a", 0.50), ("axis_b", 1.00)]

    collapsed = check_duplicate_writers([
        {"binding": "binding:row-a", "writer": "row-a"},
        {"binding": "binding:row-a", "writer": "row-b"},
    ])
    assert collapsed["status"] == "refused"
    assert collapsed["code"] == "duplicate_writers"


def test_t03_two_assets_keep_two_materializations():
    # A repeated lowering must not write two assets into one materialization slot:
    # the host footprint carries one entry per occurrence, and the identity naming
    # each entry is durable, never positional.
    footprint = {"acme.motion@1": ["mat:occ:clip-a#layer-1", "mat:occ:clip-b#layer-1"]}
    verdict = resolve_target({"target": "acme.motion@1"}, footprint)
    assert verdict["status"] == "accepted"
    assert verdict["entries"] == ["mat:occ:clip-a#layer-1", "mat:occ:clip-b#layer-1"]
    assert len(set(verdict["entries"])) == 2
    for entry in verdict["entries"]:
        assert validate_occurrence_id(entry.split("mat:", 1)[1])["status"] == "accepted"

    # An asset the host has never seen is refused by name, never silently mapped
    # onto another asset's materialization.
    assert resolve_target({"target": "acme.motion@9"}, footprint)["code"] == "unknown_target"


# ===========================================================================
# T13 — a constant scalar against an equivalent constant signal
# ===========================================================================


class _ConstantSignal:
    """A constant signal: every cell reduces to the same value."""

    def sample(self, canvas_frame: int) -> float:
        return 0.25


def test_t13_a_constant_signal_and_a_constant_scalar_agree_on_the_coefficient():
    # A constant signal lowers to the same coefficient through the host frame map
    # that a constant scalar binding carries directly; both are supported forms of
    # the same effective coefficient.
    verdict, coefficients = project_frames(
        "host.canvas_to_sampled", {0: [0], 1: [1], 2: [2]}, _ConstantSignal())
    assert verdict["status"] == "accepted"
    assert coefficients == [0.25, 0.25, 0.25]

    scalar = compose(TARGET_STRICT, [{"binding": "binding:scalar",
                                      "axis": "axis_a", "value": 0.25}])
    assert scalar["status"] == "accepted"
    assert scalar["effective"] == 0.25


# ===========================================================================
# T23 — two blend fields with an ordered A/B swap
# ===========================================================================

# Two blend fields under **one** reducer, and the target (never arrival order)
# fixes the order in which they apply.
TARGET_TWO_BLEND = {
    "target": "acme.blend@1",
    "composition": {
        "op": "product",
        "order": ["axis_a", "axis_b"],
        "reducers": {"axis_a": "mean", "axis_b": "mean"},
    },
}


def test_t23_two_blend_fields_keep_one_reducer_and_distinct_identities():
    fields = [{"binding": "binding:mix", "axis": "axis_a", "value": 0.50},
              {"binding": "binding:latent", "axis": "axis_b", "value": 0.80}]

    a_then_b = compose(TARGET_TWO_BLEND, fields)
    b_then_a = compose(TARGET_TWO_BLEND, list(reversed(fields)))

    assert a_then_b["status"] == "accepted"
    # One reducer over both blend fields, and each field keeps its own axis identity.
    assert {step["reducer"] for step in a_then_b["steps"]} == {"mean"}
    assert [step["axis"] for step in a_then_b["steps"]] == ["axis_a", "axis_b"]
    # The A/B swap changes arrival order only: the target's declared order and the
    # effective coefficient are the same, and the report is byte-identical.
    assert a_then_b == b_then_a
    assert a_then_b["effective"] == 0.40
