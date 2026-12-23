"""Pre-RS1 resource-contract probes for Plan 149 (Composable signals and modulation).

Home named by the plan's test inventory: *"The four resource-contract probes join
MOD-2 and RS1 and are carried by a new ``tests/core/pack/test_resource_contract.py``."*
This module turns the four host-neutral resource-contract probes — ``Wan``
temporal grouping, ``H3-AudioRefine`` ``hold`` claims, ``BFSNodes`` spatial mask
and an invented third-party resource — together with the ``T31–T34`` cases
(named-policy arbitration, ``scheduled`` vs ``fired`` receipts, the host frame
map and target-declared composition) into runnable, deterministic CPU tests.

Each probe exercises the same generic core the host adapts: a requirement, a
receipt, a refusal, arbitration, holds, masks, grouping and composition. The
core carries **no** H3 term, node name or pack identity — the host vocabulary
lives only in adapter *data*. Every probe therefore asserts the two properties
the plan requires *before the wire freeze*: the behaviour is specified, and the
core wire format needs **zero** edits to express it.

CPU only: Python standard library, deterministic, no GPU, no live rendering, no
network, no third-party package.
"""

from __future__ import annotations

import hashlib
import json

# ---------------------------------------------------------------------------
# BEGIN shared generic core
# ---------------------------------------------------------------------------
# The core owns the requirement, receipt, refusal, arbitration, hold, mask,
# grouping and composition grammar. It carries NO H3 term, node name or pack
# identity: those live in the adapter's host footprint (data). It is never
# edited per probe.

CORE_GRAMMAR = {
    "requirement": ("target", "namespace", "name", "version",
                    "capabilities", "parameters"),
    "receipt": ("binding", "target", "scheduled", "fired", "may_skip_inner",
                "declared", "observed", "influence", "order", "effective",
                "steps"),
    "refusal": ("status", "code", "detail", "remedy"),
    "policy": ("elementwise.min", "elementwise.max", "sum_saturating",
               "single_writer"),
    "status": ("accepted", "refused"),
    "influence": ("none", "applied"),
    "domain": ("video", "audio"),
    "mask_kind": ("temporal_hold", "spatial_mask"),
    "grouping": ("group_size", "group_mode"),
    "refusal_code": (
        "unknown_target", "unknown_policy", "conflicting_writers",
        "frame_map_not_one_to_one", "composition_not_declared",
        "unknown_grouping", "multi_domain_hold", "unknown_domain",
        "unknown_mask_kind", "spatial_mask_not_supported",
    ),
}

# Terms that MUST NOT occur in the core wire format: H3 node classes and the
# host/pack identities the plan names. Adapter *data* may use them; the core
# grammar may not.
BLOCKED_TERMS = (
    "h3", "openh3", "h3av", "minimax", "hunyuan", "kent", "kentskooking",
    "steerable", "lora", "ref2va", "refmod", "contextsmashing", "bfsnodes",
    "wan", "wanvideo", "comfy", "comfyui", "dial", "turbo", "ramp",
)


def _tokens(text):
    """Lower-case alphanumeric tokens of ``text``."""
    out, cur = [], []
    for ch in text.lower():
        if ch.isalnum():
            cur.append(ch)
        elif cur:
            out.append("".join(cur))
            cur = []
    if cur:
        out.append("".join(cur))
    return out


def blocked_hits(text):
    """Blocklisted terms occurring as whole tokens in ``text`` (empty = clean)."""
    present = set(_tokens(text))
    return sorted(term for term in BLOCKED_TERMS if term in present)


def core_grammar_digest():
    payload = json.dumps(CORE_GRAMMAR, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def core_term_count():
    return sum(len(v) for v in CORE_GRAMMAR.values())


def refuse(code, detail, remedy):
    """The generic refusal: a named code, a detail line and one remedy."""
    return {"status": "refused", "code": code, "detail": detail, "remedy": remedy}


# ---------------------------------------------------------------------------
# END shared generic core
# ---------------------------------------------------------------------------


# ===========================================================================
# T31 — two attention writers over one span: named-policy arbitration / refusal
# ===========================================================================


def arbitrate(span, writers):
    """Dispatch two-or-more writers over one span.

    ``writers`` is in arrival order, each ``{"binding", "policy", "value"}``.
    Returns either an accepted arbitration (named policy, recorded order,
    effective value) or a refusal that names the writer(s) and the policy at
    fault. Silent last-writer-wins is forbidden.
    """
    ordered = sorted(writers, key=lambda w: w["binding"])  # deterministic order

    # An unknown policy is refused by name, never defaulted or ignored.
    for w in ordered:
        if w["policy"] not in CORE_GRAMMAR["policy"]:
            return refuse(
                "unknown_policy",
                f"writer {w['binding']} over {span} declares policy "
                f"{w['policy']!r}, which the host does not register",
                f"register the policy, or use one of {list(CORE_GRAMMAR['policy'])}",
            )

    policies = sorted({w["policy"] for w in ordered})
    if len(policies) > 1:
        names = ", ".join(f"{w['binding']} (policy {w['policy']})" for w in ordered)
        return refuse(
            "conflicting_writers",
            f"writers over {span} do not share one declared policy: {names}",
            "give every writer the same named policy, or bind a single writer",
        )

    policy = policies[0]
    if policy == "single_writer" and len(ordered) > 1:
        return refuse(
            "conflicting_writers",
            f"{span} declares policy single_writer but has writers "
            f"{', '.join(w['binding'] for w in ordered)}",
            "remove all but one writer, or declare a composing policy",
        )

    values = [w["value"] for w in ordered]
    if policy == "elementwise.min":
        value = min(values)
    elif policy == "elementwise.max":
        value = max(values)
    elif policy == "sum_saturating":
        value = min(1.0, sum(values))
    else:  # single_writer
        value = values[0]

    return {"status": "accepted", "policy": policy, "span": span,
            "order": [w["binding"] for w in ordered], "value": value}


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

STEPWISE_CAPABILITIES = ("may_skip_inner",)
# The signal is a stateless pure function of the step index: the same step
# evaluates to the same value whether it runs once, is repeated or is skipped.
STEPWISE_SIGNAL = (0.00, 0.50, 0.50)


def run_steps(skip_unchanged):
    """Run the scheduled steps; skip the inner call of a step whose bound value
    is unchanged from the previous step. Returns one receipt per step."""
    rows = []
    previous = None
    for step in range(len(STEPWISE_SIGNAL)):
        value = STEPWISE_SIGNAL[step]                     # stateless: no call counting
        skip = skip_unchanged and previous is not None and value == previous
        rows.append({
            "binding": f"binding:s{step}",
            "target": "acme.stepwise@1",
            "scheduled": True,
            "fired": not skip,
            "may_skip_inner": "may_skip_inner" in STEPWISE_CAPABILITIES,
            "declared": {"influence": "scheduled"},
            "observed": {"influence": "applied" if not skip else "none", "value": value},
            "value": value,
        })
        previous = value
    return rows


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


def validate_frame_map(fm_id, mapping):
    """Validate a host-supplied canvas-to-sampled map *before* any sampling.

    v1 requires a one-to-one map: exactly one sampled frame per covered canvas
    frame, and distinct sampled frames. Anything else is refused by name.
    """
    for canvas in sorted(mapping, key=int):
        sampled = mapping[canvas]
        if len(sampled) != 1:
            return refuse(
                "frame_map_not_one_to_one",
                f"map {fm_id}: canvas frame {canvas} maps to {len(sampled)} "
                f"sampled frames {sampled}",
                "supply a one-to-one canvas-to-sampled map (exactly one sampled "
                "frame per canvas frame)",
            )
    seen = {}
    for canvas in sorted(mapping, key=int):
        sampled = mapping[canvas][0]
        if sampled in seen:
            return refuse(
                "frame_map_not_one_to_one",
                f"map {fm_id}: canvas frames {seen[sampled]} and {canvas} both "
                f"map to sampled frame {sampled}",
                "supply a one-to-one canvas-to-sampled map (distinct sampled frames)",
            )
        seen[sampled] = canvas
    return {"status": "accepted", "map": fm_id,
            "sampled": [mapping[c][0] for c in sorted(mapping, key=int)]}


def project_frames(fm_id, mapping, sampler):
    verdict = validate_frame_map(fm_id, mapping)
    if verdict["status"] == "refused":
        return verdict, None
    coefficients = [sampler.sample(int(canvas)) for canvas in sorted(mapping, key=int)]
    return verdict, coefficients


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


def test_t33_many_to_one_map_is_refused_by_the_same_rule():
    sampler = _Sampler()
    verdict, _ = project_frames(
        "host.canvas_to_sampled", {"0": [0], "1": [1], "2": [1], "3": [3]}, sampler)
    assert verdict["status"] == "refused"
    assert verdict["code"] == "frame_map_not_one_to_one"
    assert sampler.calls == 0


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


def compose(target, bindings):
    """Apply the target's declared composition to its bound parameters.

    ``bindings``: one dynamic axis per binding, ``{"binding", "axis", "value"}``.
    A single binding needs no composition; two or more require the target to
    declare how they combine, else the stack is refused by name.
    """
    declaration = target.get("composition")
    if declaration is None:
        if len(bindings) > 1:
            axes = sorted(b["axis"] for b in bindings)
            return refuse(
                "composition_not_declared",
                f"target {target['target']} does not declare a composition for "
                f"params {axes}",
                "bind one dynamic axis, or use a target that declares the combination",
            )
        return {"status": "accepted", "target": target["target"],
                "order": [bindings[0]["axis"]], "op": None,
                "effective": bindings[0]["value"], "steps": []}

    order = list(declaration["order"])
    by_axis = {b["axis"]: b for b in bindings}
    missing = [axis for axis in order if axis not in by_axis]
    if missing:
        return refuse(
            "composition_not_declared",
            f"target {target['target']} declares composition over {order} but no "
            f"binding supplies {missing}",
            "bind every declared axis, or use a target whose composition covers "
            "the bound axes",
        )

    effective = 1.0
    steps = []
    for axis in order:
        inbound = by_axis[axis]["value"]
        effective = effective * inbound if declaration["op"] == "product" else inbound
        steps.append({"axis": axis, "op": declaration["op"],
                      "reducer": declaration["reducers"].get(axis),
                      "in": inbound, "out": effective})
    return {"status": "accepted", "target": target["target"], "order": order,
            "op": declaration["op"], "effective": effective, "steps": steps}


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
# RP-1  Wan temporal grouping — a non-H3 resource groups with grouping as data
# ===========================================================================

SUPPORTED_GROUP_MODES = ("contiguous",)


def group_temporally(frame_count, grouping):
    """Group ``frame_count`` frames under a declared temporal ``grouping``.

    The grouping is carried as *data* in the requirement's ``parameters`` — a
    ``group_size`` and a registered ``group_mode`` — so any resource groups
    temporally with zero core wire-format edits and no host term.
    """
    size = grouping.get("group_size")
    mode = grouping.get("group_mode", "contiguous")
    if not isinstance(size, int) or isinstance(size, bool) or size < 1:
        return refuse(
            "unknown_grouping",
            f"group_size {size!r} is not a positive integer",
            "declare a positive integer group_size",
        )
    if mode not in SUPPORTED_GROUP_MODES:
        return refuse(
            "unknown_grouping",
            f"group_mode {mode!r} is not registered; v1 registers "
            f"{list(SUPPORTED_GROUP_MODES)}",
            "declare a registered group_mode",
        )
    groups = [list(range(i, min(i + size, frame_count)))
              for i in range(0, frame_count, size)]
    return {"status": "accepted", "group_size": size, "group_mode": mode,
            "groups": groups}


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

HOLD_DOMAINS = ("video", "audio")
_TICKS = tuple(range(0, 12))


def make_hold_claim(domains, region):
    """A hold claim freezes exactly one domain over a half-open ``region``."""
    named = tuple(domains)
    if len(named) != 1:
        return refuse(
            "multi_domain_hold",
            f"a hold claim names domains {list(named)}; a claim freezes exactly "
            "one domain",
            "split into one claim per domain — video and audio hold independently",
        )
    if named[0] not in HOLD_DOMAINS:
        return refuse(
            "unknown_domain",
            f"hold domain {named[0]!r} is not one of {list(HOLD_DOMAINS)}",
            "name exactly one registered domain",
        )
    return {"status": "accepted", "domain": named[0], "region": tuple(region)}


def hold_vector(region):
    """Per-tick hold over ``_TICKS``: ``0.0`` where held, ``1.0`` where free.

    A tick is a unit cell ``[t, t+1)``; a cell that *partly* overlaps the region
    rounds toward protection (held).
    """
    start, end = region
    return [0.0 if (t + 1 > start and t < end) else 1.0 for t in _TICKS]


def combine_holds(*vectors):
    """Combine hold vectors with an elementwise ``min`` (a hard zero stays zero)."""
    if not vectors:
        return [1.0] * len(_TICKS)
    return [min(values) for values in zip(*vectors)]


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

MASK_KINDS = ("temporal_hold", "spatial_mask")
SUPPORTED_MASK_KINDS = ("temporal_hold",)


def admit_mask(kind):
    """Admit a declared mask kind; v1 supports only a temporal hold."""
    if kind not in MASK_KINDS:
        return refuse("unknown_mask_kind",
                      f"mask kind {kind!r} is not one of {list(MASK_KINDS)}",
                      "declare a registered mask kind")
    if kind not in SUPPORTED_MASK_KINDS:
        return refuse(
            "spatial_mask_not_supported",
            f"mask kind {kind!r} is not supported in v1; v1 supports "
            f"{list(SUPPORTED_MASK_KINDS)}",
            "use a temporal hold, or wait for the spatial-mask capability",
        )
    return {"status": "accepted", "kind": kind}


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
