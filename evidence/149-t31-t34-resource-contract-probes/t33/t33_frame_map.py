#!/usr/bin/env python3
"""T33 — a one-to-many canvas-to-sampled frame map: refused by name, pre-sampling.

Plan 149 (Composable signals and modulation) · Pre-RS1 host-neutral resource
contract · case T33.  CPU only: Python standard library, deterministic, no GPU,
no live rendering, no network, no third-party package.

What it proves
--------------
The host supplies the frame map, and a **one-to-many canvas-to-sampled map is
refused by name before sampling**.  The refusal names the map and the offending
canvas frame, and the sampler is never invoked.  A well-formed one-to-one map is
accepted and sampling proceeds.

  A. a one-to-one map (exactly one distinct sampled frame per canvas frame) is
     accepted and sampled;
  B. a one-to-many map is refused by name, naming the map and the canvas frame,
     with the sampler call count still zero;
  C. a many-to-one map is refused by the same rule;
  D. the core wire format carries none of the host's vocabulary.

Exit status 0 on success; the final line reads "T33 PASS: ...".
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


# --- T33 scenario: the host-supplied frame map -------------------------------

SAMPLER_CALLS = {"n": 0}


def validate_frame_map(fm_id, mapping):
    """Validate a host-supplied canvas-to-sampled map *before* any sampling.

    v1 requires a one-to-one map: exactly one sampled frame per covered canvas
    frame, and distinct sampled frames.  Anything else is refused by name.
    """
    ordered = sorted(mapping, key=int)
    for canvas in ordered:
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
    for canvas in ordered:
        sampled = mapping[canvas][0]
        if sampled in seen:
            return refuse(
                "frame_map_not_one_to_one",
                f"map {fm_id}: canvas frames {seen[sampled]} and {canvas} both "
                f"map to sampled frame {sampled}",
                "supply a one-to-one canvas-to-sampled map (distinct sampled "
                "frames)",
            )
        seen[sampled] = canvas
    return {"status": "accepted", "map": fm_id,
            "sampled": [mapping[c][0] for c in ordered]}


def sample(sampled_frame):
    """The sampler.  It must never run for a refused map."""
    SAMPLER_CALLS["n"] += 1
    return sampled_frame  # identity sampling: the coefficient is the frame index


def project(fm_id, mapping):
    """Validate then sample.  A refusal short-circuits before the sampler."""
    verdict = validate_frame_map(fm_id, mapping)
    if verdict["status"] == "refused":
        return verdict, None
    coefficients = [sample(int(canvas)) for canvas in sorted(mapping, key=int)]
    return verdict, coefficients


def build_report():
    lines = []
    lines.append("T33 — a one-to-many canvas-to-sampled frame map (refused by name)")
    lines.append("Plan 149 pre-RS1 host-neutral resource contract · CPU fixture · "
                 f"python {sys.version.split()[0]}")
    lines.append(f"core grammar digest: {core_grammar_digest()}")
    lines.append("")

    fm_id = "host.canvas_to_sampled"

    # --- A. well-formed one-to-one map is accepted --------------------------
    lines.append("== A. one-to-one map -> accepted, then sampled ==")
    before = SAMPLER_CALLS["n"]
    ok_map = {"0": [0], "1": [1], "2": [2], "3": [3]}
    verdict, coefficients = project(fm_id, ok_map)
    assert verdict["status"] == "accepted"
    lines.append(f"ACCEPTED: map={fm_id} shape=1:1 canvas_frames={len(ok_map)} "
                 f"-> sampled={verdict['sampled']}")
    lines.append(f"  coefficients={coefficients} sampler_calls="
                 f"{SAMPLER_CALLS['n'] - before}")
    assert SAMPLER_CALLS["n"] - before == len(ok_map)
    lines.append("")

    # --- B. one-to-many map is refused by name, before sampling -------------
    lines.append("== B. one-to-many map -> refused by name, before sampling ==")
    before = SAMPLER_CALLS["n"]
    bad_map = {"0": [0], "1": [1], "2": [2, 3], "3": [4]}
    verdict, coefficients = project(fm_id, bad_map)
    assert verdict["status"] == "refused"
    assert verdict["code"] == "frame_map_not_one_to_one"
    assert coefficients is None
    lines.append(f"REFUSAL: code={verdict['code']} map={fm_id} canvas_frame=2 "
                 f"sampled=[2, 3]")
    lines.append(f"  detail={verdict['detail']}")
    lines.append(f"  remedy={verdict['remedy']}")
    lines.append(f"  sampler_calls={SAMPLER_CALLS['n'] - before} (refused before sampling)")
    assert SAMPLER_CALLS["n"] - before == 0, "sampler ran on a refused map"
    assert fm_id in verdict["detail"]
    lines.append("")

    # --- C. many-to-one map is refused by the same rule ---------------------
    lines.append("== C. many-to-one map -> refused by the same rule ==")
    before = SAMPLER_CALLS["n"]
    many_to_one = {"0": [0], "1": [1], "2": [1], "3": [3]}
    verdict, coefficients = project(fm_id, many_to_one)
    assert verdict["status"] == "refused"
    assert verdict["code"] == "frame_map_not_one_to_one"
    lines.append(f"REFUSAL: code={verdict['code']} map={fm_id}")
    lines.append(f"  detail={verdict['detail']}")
    lines.append(f"  sampler_calls={SAMPLER_CALLS['n'] - before} (refused before sampling)")
    assert SAMPLER_CALLS["n"] - before == 0
    lines.append("")

    # --- D. host-neutrality -------------------------------------------------
    lines.append("== host-neutrality: no H3 term, node name or pack identity ==")
    wire = {"requirement": {"target": {"namespace": "acme", "name": "sampler",
                                       "version": 1},
                            "capabilities": ["scalar_per_frame"],
                            "parameters": {"frame_map": fm_id}},
            "frame_map": {"id": fm_id, "shape": "1:1"}}
    lines.append(neutrality_line("core grammar", CORE_GRAMMAR))
    lines.append(neutrality_line("case A wire", wire))
    assert blocked_hits(json.dumps(CORE_GRAMMAR, sort_keys=True)) == []
    assert blocked_hits(json.dumps(wire, sort_keys=True)) == []
    lines.append("")

    lines.append(
        "T33 PASS: a one-to-one canvas-to-sampled map is accepted and sampled "
        "(4 calls); a one-to-many map is refused by name "
        "(frame_map_not_one_to_one, canvas_frame=2, sampled=[2, 3]) with 0 "
        "sampler calls, as is a many-to-one map; 0 H3/pack terms in the core "
        "wire format.")
    return lines


def main():
    first = build_report()
    second = build_report()
    assert first == second, "T33 output is not deterministic"
    print("\n".join(first))
    print(f"determinism: two evaluations byte-identical ({len(first)} lines)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
