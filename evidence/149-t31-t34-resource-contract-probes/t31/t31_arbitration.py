#!/usr/bin/env python3
"""T31 — two attention writers over one span: named-policy arbitration or refusal.

Plan 149 (Composable signals and modulation) · Pre-RS1 host-neutral resource
contract · case T31.  CPU only: Python standard library, deterministic, no GPU,
no live rendering, no network, no third-party package.

What it proves
--------------
A requirement resolves through a host-supplied *plural* footprint; a "span" is
one resolved footprint entry.  Two writers (bindings) over that span must get a
**deterministic, named-policy** result, or an **intelligible refusal that names
the writer and the policy**.  Silent last-writer-wins is forbidden.  On the
generic resource contract this harness shows:

  A. writers that declare the *same* named policy are dispatched to it, in a
     recorded order, producing a defined value that is invariant under the
     writers' arrival order — where last-writer-wins is not;
  B. writers that declare *different* policies are refused by name, naming both
     writers and both policies, with one concrete remedy;
  C. a policy the host does not register is refused **by name** — never
     defaulted or ignored;
  D. the core wire format carries none of the host's vocabulary: an invented
     third-party target (`acme.attention@1`) exercises the same core path with
     zero core wire-format edits.

Exit status 0 on success; the final line reads "T31 PASS: ...".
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


# --- T31 scenario: the invented third-party target and its plural footprint ---

HOST_FOOTPRINT = {
    # The host, not the core, maps a namespaced target to a *plural* footprint.
    # The core never names a concrete resource.
    "acme.attention@1": ["res:attention.temporal@[0,8)",
                         "res:attention.spatial@[0,1)"],
}
TARGET_ID = "acme.attention@1"
SPAN = f"{TARGET_ID} :: res:attention.temporal@[0,8)"


def writer(binding, policy, value):
    return {"binding": binding, "policy": policy, "value": value}


def arbitrate(span, writers):
    """Dispatch two-or-more writers over one span.

    ``writers`` is in arrival order.  Returns a receipt-shaped dict: either an
    accepted arbitration (named policy, recorded order, effective value) or a
    refusal that names the writer(s) and the policy/policies at fault.
    """
    ordered = sorted(writers, key=lambda w: w["binding"])  # deterministic order

    # C. an unknown policy is refused by name, never defaulted or ignored.
    for w in ordered:
        if w["policy"] not in CORE_GRAMMAR["policy"]:
            return refuse(
                "unknown_policy",
                f"writer {w['binding']} over {span} declares policy "
                f"{w['policy']!r}, which the host does not register",
                f"register the policy, or use one of {list(CORE_GRAMMAR['policy'])}",
            )

    # B. writers that disagree on the policy are refused by name.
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


def fmt(value):
    return f"{value:.4f}"


def build_report():
    lines = []
    lines.append("T31 — two attention writers over one span (named-policy arbitration)")
    lines.append("Plan 149 pre-RS1 host-neutral resource contract · CPU fixture · "
                 f"python {sys.version.split()[0]}")
    lines.append(f"core grammar digest: {core_grammar_digest()}")
    lines.append("")

    lines.append("== hosting: the core never names a concrete resource ==")
    lines.append(f"target {TARGET_ID} -> plural footprint")
    for entry in HOST_FOOTPRINT[TARGET_ID]:
        lines.append(f"  {entry}")
    lines.append(f"span under test: {SPAN}")
    lines.append("")

    # --- A. deterministic arbitration to a named policy ---------------------
    lines.append("== A. named-policy arbitration (arrival-order invariant) ==")
    w_b1 = writer("binding:b1", "elementwise.min", 0.25)
    w_b2 = writer("binding:b2", "elementwise.min", 0.90)
    a_fwd = arbitrate(SPAN, [w_b1, w_b2])   # arrival [b1, b2]
    a_rev = arbitrate(SPAN, [w_b2, w_b1])   # arrival [b2, b1]
    lww_fwd = [w_b1, w_b2][-1]["value"]
    lww_rev = [w_b2, w_b1][-1]["value"]
    lines.append(f"writers: binding:b1 policy=elementwise.min value={fmt(0.25)} ; "
                 f"binding:b2 policy=elementwise.min value={fmt(0.90)}")
    lines.append(f"ARBITRATION: span={SPAN} policy={a_fwd['policy']} "
                 f"order={a_fwd['order']} value={fmt(a_fwd['value'])}")
    lines.append(f"  arrival [binding:b1,binding:b2] arbitrated={fmt(a_fwd['value'])} "
                 f"last-writer-wins={fmt(lww_fwd)} differ={a_fwd['value'] != lww_fwd}")
    lines.append(f"  arrival [binding:b2,binding:b1] arbitrated={fmt(a_rev['value'])} "
                 f"last-writer-wins={fmt(lww_rev)} differ={a_rev['value'] != lww_rev}")
    invariant_arb = a_fwd["value"] == a_rev["value"]
    invariant_lww = lww_fwd == lww_rev
    lines.append(f"  arbitrated invariant under arrival order: {invariant_arb} ; "
                 f"last-writer-wins invariant: {invariant_lww}")
    assert a_fwd["status"] == "accepted" and a_fwd["policy"] == "elementwise.min"
    assert a_fwd["order"] == ["binding:b1", "binding:b2"]
    assert a_fwd["value"] == 0.25 and a_fwd["value"] != lww_fwd, "silent last-writer-wins"
    assert invariant_arb and not invariant_lww
    lines.append("")

    # --- B. conflicting policies -> refusal by name -------------------------
    lines.append("== B. conflicting policies -> refusal names writers and policy ==")
    b = arbitrate(SPAN, [writer("binding:b1", "elementwise.min", 0.25),
                         writer("binding:b2", "sum_saturating", 0.90)])
    lines.append(f"writers: binding:b1 policy=elementwise.min ; "
                 f"binding:b2 policy=sum_saturating")
    lines.append(f"REFUSAL: code={b['code']} span={SPAN} "
                 f"writers=[binding:b1, binding:b2] "
                 f"policies=[elementwise.min, sum_saturating]")
    lines.append(f"  detail={b['detail']}")
    lines.append(f"  remedy={b['remedy']}")
    assert b["status"] == "refused" and b["code"] == "conflicting_writers"
    assert "binding:b1" in b["detail"] and "binding:b2" in b["detail"]
    assert "elementwise.min" in b["detail"] and "sum_saturating" in b["detail"]
    lines.append("  refusal names both writers: True ; names both policies: True")
    lines.append("")

    # --- C. unknown policy -> refused by name -------------------------------
    lines.append("== C. unknown policy -> refused by name, never defaulted ==")
    c = arbitrate(SPAN, [writer("binding:b9", "pack_alpha.squash@3", 0.5)])
    lines.append(f"writer: binding:b9 policy=pack_alpha.squash@3")
    lines.append(f"REFUSAL: code={c['code']} writer=binding:b9 policy=pack_alpha.squash@3")
    lines.append(f"  detail={c['detail']}")
    lines.append(f"  remedy={c['remedy']}")
    assert c["status"] == "refused" and c["code"] == "unknown_policy"
    assert "binding:b9" in c["detail"] and "pack_alpha.squash@3" in c["detail"]
    lines.append("")

    # --- D. host-neutrality -------------------------------------------------
    lines.append("== host-neutrality: no H3 term, node name or pack identity ==")
    wire = {"requirement": {"target": {"namespace": "acme", "name": "attention",
                                       "version": 1},
                            "capabilities": ["scalar_per_frame"],
                            "parameters": {"strength": 0.25}},
            "receipt": {"target": TARGET_ID, "policy": a_fwd["policy"],
                        "order": a_fwd["order"], "value": a_fwd["value"]}}
    lines.append(neutrality_line("core grammar", CORE_GRAMMAR))
    lines.append(neutrality_line("case A wire", wire))
    assert blocked_hits(json.dumps(CORE_GRAMMAR, sort_keys=True)) == []
    assert blocked_hits(json.dumps(wire, sort_keys=True)) == []
    lines.append("")

    lines.append(
        f"T31 PASS: two writers over one span -> deterministic named-policy result "
        f"({fmt(a_fwd['value'])}) that differs from last-writer-wins "
        f"({fmt(lww_fwd)}); conflicting ({b['code']}) and unknown ({c['code']}) "
        f"policies refused by name with the writer and the policy; "
        f"0 H3/pack terms in the core wire format.")
    return lines


def main():
    first = build_report()
    second = build_report()
    assert first == second, "T31 output is not deterministic"
    print("\n".join(first))
    print(f"determinism: two evaluations byte-identical ({len(first)} lines)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
