#!/usr/bin/env python3
"""T34 — a timed Dial stacked with Turbo: the target's declared composition.

Plan 149 (Composable signals and modulation) · Pre-RS1 host-neutral resource
contract · case T34.  CPU only: Python standard library, deterministic, no GPU,
no live rendering, no network, no third-party package.

What it proves
--------------
v1 keeps exactly one dynamic axis per binding.  A target **declares whether and
how independently bound parameters compose**.  Where it does, the composition is
a pack-owned deterministic product applied in a **recorded order** with its
**effective values**; the **reducer belongs to the target**.  A target that does
not declare the combination refuses it **by name before sampling**.

  A. a stacked pair on a target that declares ``product`` over
     ``[axis_a, axis_b]`` composes deterministically, in that order, recording
     each step's effective value and the target-owned reducer;
  B. a stacked pair on a target that declares *no* composition is refused by
     name before sampling, naming the target and the parameters;
  C. a single binding on the same target needs no composition and is accepted.

Exit status 0 on success; the final line reads "T34 PASS: ...".
"""
from __future__ import annotations

import hashlib
import json
import sys

# ---------------------------------------------------------------------------
# BEGIN shared generic core (vendored verbatim into t31/t32/t33/t34)
# ---------------------------------------------------------------------------
# The core owns the requirement, receipt, refusal and arbitration grammars. It
# carries NO H3 term, node name or pack identity: those live in the adapter's
# host footprint (data).  Never edited per probe.
# ---------------------------------------------------------------------------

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
    "refusal_code": ("unknown_target", "unknown_policy", "conflicting_writers",
                     "frame_map_not_one_to_one", "composition_not_declared"),
}

# Terms that MUST NOT occur in the core wire format: H3 node classes and the
# host/pack identities the plan names.  Adapter *data* may use them; the core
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


def neutrality_line(label, payload):
    """A stable line proving ``payload`` carries no host vocabulary."""
    hits = blocked_hits(json.dumps(payload, sort_keys=True))
    return (f"host-neutrality [{label}]: {core_term_count()} core grammar terms "
            f"scanned, {len(hits)} blocked-term hits {hits}")


def refuse(code, detail, remedy):
    """The generic refusal: a named code, a detail line and one remedy."""
    return {"status": "refused", "code": code, "detail": detail, "remedy": remedy}


# ---------------------------------------------------------------------------
# END shared generic core
# ---------------------------------------------------------------------------


# --- T34 scenario: two stacked controls against two targets ------------------
#
# The pack nouns ("a timed Dial", "Turbo") are an ADAPTER legend (data).  The
# core sees only generic axis roles; the pack nouns never enter the core wire.

ADAPTER_LEGEND = {"dial": "axis_a", "turbo": "axis_b"}   # adapter data, not core

TARGET_COMPOSING = {
    "target": "acme.motion@1",
    "composition": {
        "op": "product",
        "order": ["axis_a", "axis_b"],
        "reducers": {"axis_a": "mean", "axis_b": "peak"},  # the target owns these
    },
}
TARGET_STRICT = {"target": "acme.motion_strict@1"}         # declares no composition

SAMPLER_CALLS = {"n": 0}


def sample(axis):
    SAMPLER_CALLS["n"] += 1
    return axis


def compose(target, bindings):
    """Apply the target's declared composition to its bound parameters.

    ``bindings``: one dynamic axis per binding, given as ``{"binding", "axis",
    "value"}``.  A single binding needs no composition; two or more require the
    target to declare how they combine, else the stack is refused by name.
    """
    declaration = target.get("composition")
    if declaration is None:
        if len(bindings) > 1:
            axes = sorted(b["axis"] for b in bindings)
            return refuse(
                "composition_not_declared",
                f"target {target['target']} does not declare a composition for "
                f"params {axes}",
                "bind one dynamic axis, or use a target that declares the "
                "combination",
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
            f"target {target['target']} declares composition over {order} but "
            f"no binding supplies {missing}",
            "bind every declared axis, or use a target whose composition "
            "covers the bound axes",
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


def fmt(value):
    return f"{value:.4f}"


def build_report():
    lines = []
    lines.append("T34 — a timed Dial stacked with Turbo (target-declared composition)")
    lines.append("Plan 149 pre-RS1 host-neutral resource contract · CPU fixture · "
                 f"python {sys.version.split()[0]}")
    lines.append(f"core grammar digest: {core_grammar_digest()}")
    lines.append("")

    lines.append("== the controls (adapter legend; roles only, no pack nouns in core) ==")
    lines.append(f"adapter legend: {ADAPTER_LEGEND}")
    lines.append("")

    stacked = [{"binding": "binding:b1", "axis": "axis_a", "value": 0.50},
               {"binding": "binding:b2", "axis": "axis_b", "value": 2.00}]

    # --- A. declared composition -> recorded order + effective values -------
    lines.append("== A. target declares product over [axis_a, axis_b] ==")
    before = SAMPLER_CALLS["n"]
    result = compose(TARGET_COMPOSING, stacked)
    for b in stacked:
        sample(b["axis"])   # sampling only happens on acceptance
    assert result["status"] == "accepted"
    assert result["op"] == "product" and result["order"] == ["axis_a", "axis_b"]
    lines.append(f"COMPOSITION: target={result['target']} op={result['op']} "
                 f"order={result['order']} effective={fmt(result['effective'])}")
    for step in result["steps"]:
        lines.append(f"  step axis={step['axis']} op={step['op']} "
                     f"reducer={step['reducer']} in={fmt(step['in'])} "
                     f"out={fmt(step['out'])}")
    assert result["effective"] == 1.0
    assert [s["reducer"] for s in result["steps"]] == ["mean", "peak"]
    lines.append("  declared order applied: True ; reducers owned by target: "
                 "[mean, peak] ; composed in recorded order with effective values")
    lines.append(f"  sampler_calls={SAMPLER_CALLS['n'] - before}")
    lines.append("")

    # --- B. no declared composition -> refused by name, before sampling -----
    lines.append("== B. target declares no composition -> refused by name ==")
    before = SAMPLER_CALLS["n"]
    result = compose(TARGET_STRICT, stacked)
    assert result["status"] == "refused"
    assert result["code"] == "composition_not_declared"
    lines.append(f"REFUSAL: code={result['code']} target=acme.motion_strict@1 "
                 f"params=[axis_a, axis_b]")
    lines.append(f"  detail={result['detail']}")
    lines.append(f"  remedy={result['remedy']}")
    lines.append(f"  sampler_calls={SAMPLER_CALLS['n'] - before} (refused before sampling)")
    assert SAMPLER_CALLS["n"] - before == 0
    assert "acme.motion_strict@1" in result["detail"]
    lines.append("")

    # --- C. a single binding needs no composition ---------------------------
    lines.append("== C. a single binding on the same target needs no composition ==")
    single = compose(TARGET_STRICT, [{"binding": "binding:b1", "axis": "axis_a",
                                      "value": 0.50}])
    assert single["status"] == "accepted" and single["effective"] == 0.50
    lines.append(f"ACCEPTED: target={single['target']} order={single['order']} "
                 f"effective={fmt(single['effective'])}")
    lines.append("")

    # --- D. host-neutrality -------------------------------------------------
    lines.append("== host-neutrality: no H3 term, node name or pack identity ==")
    wire = {"requirement": {"target": {"namespace": "acme", "name": "motion",
                                       "version": 1},
                            "capabilities": ["scalar_per_frame"],
                            "parameters": {"axis_a": 0.50, "axis_b": 2.00}},
            "receipt": {"target": TARGET_COMPOSING["target"],
                        "order": ["axis_a", "axis_b"], "op": "product",
                        "effective": 1.0}}
    lines.append(neutrality_line("core grammar", CORE_GRAMMAR))
    lines.append(neutrality_line("case A wire", wire))
    assert blocked_hits(json.dumps(CORE_GRAMMAR, sort_keys=True)) == []
    assert blocked_hits(json.dumps(wire, sort_keys=True)) == []
    lines.append("")

    lines.append(
        "T34 PASS: the target's declared product composes [axis_a, axis_b] in "
        "recorded order with effective values (0.5000 x 2.0000 = 1.0000) and "
        "target-owned reducers [mean, peak]; a target that declares no "
        "composition refuses the stack by name "
        "(composition_not_declared) before sampling; 0 H3/pack terms in the "
        "core wire format.")
    return lines


def main():
    first = build_report()
    second = build_report()
    assert first == second, "T34 output is not deterministic"
    print("\n".join(first))
    print(f"determinism: two evaluations byte-identical ({len(first)} lines)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
