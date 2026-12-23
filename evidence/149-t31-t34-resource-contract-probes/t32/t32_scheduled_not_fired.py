#!/usr/bin/env python3
"""T32 — a bound control on a step the engine skips: scheduled, not fired.

Plan 149 (Composable signals and modulation) · Pre-RS1 host-neutral resource
contract · case T32.  CPU only: Python standard library, deterministic, no GPU,
no live rendering, no network, no third-party package.

What it proves
--------------
A provider that can skip an inner call declares ``may_skip_inner: true``.  When
the engine schedules a step and then skips its inner call, the receipt must
record the step as **scheduled and not fired**, and must claim **no influence**
for it.  The receipt keeps ``scheduled`` apart from ``fired`` and ``declared``
apart from ``observed``.  Because a signal is a stateless pure function of the
step, the skipped step evaluates to exactly the value a full run would have
produced — so a skipped step is harmless and there is no per-step call counting
to keep in sync.

  A. a scheduled step whose inner call is skipped -> receipt
     ``scheduled=True fired=False may_skip_inner=True observed.influence=none``;
  B. the naive receipt that reads influence off *scheduling* wrongly claims
     influence for the skipped step;
  C. statelessness: the skipped step's value equals the value the same step
     takes when the engine does run it;
  D. the core wire format carries none of the host's vocabulary.

Exit status 0 on success; the final line reads "T32 PASS: ...".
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


# --- T32 scenario: a provider that may skip its inner call -------------------

TARGET_ID = "acme.stepwise@1"
CAPABILITIES = ("may_skip_inner",)
# The signal is a *stateless pure function* of the step index: the same step
# evaluates to the same value whether it runs once, is repeated or is skipped.
SIGNAL = (0.00, 0.50, 0.50)


def signal_value(step):
    return SIGNAL[step]


def run_engine(skip_unchanged):
    """Run three scheduled steps; skip the inner call of a step whose bound
    value is unchanged from the previous step.  Returns one receipt per step."""
    rows = []
    previous = None
    for step in range(len(SIGNAL)):
        value = signal_value(step)                      # stateless: no call counting
        scheduled = True
        skip = skip_unchanged and previous is not None and value == previous
        fired = not skip
        rows.append({
            "binding": f"binding:s{step}",
            "target": TARGET_ID,
            "scheduled": scheduled,
            "fired": fired,
            "may_skip_inner": "may_skip_inner" in CAPABILITIES,
            "declared": {"influence": "scheduled"},
            "observed": {"influence": "applied" if fired else "none", "value": value},
            "value": value,
        })
        previous = value
    return rows


def naive_receipt(rows):
    """The wrong receipt: it reads influence off *scheduling*, not off *firing*."""
    return [{"binding": r["binding"], "scheduled": r["scheduled"],
             "observed": {"influence": "applied"}} for r in rows]


def fmt(value):
    return f"{value:.4f}"


def build_report():
    lines = []
    lines.append("T32 — a bound control on a step the engine skips")
    lines.append("Plan 149 pre-RS1 host-neutral resource contract · CPU fixture · "
                 f"python {sys.version.split()[0]}")
    lines.append(f"core grammar digest: {core_grammar_digest()}")
    lines.append("")

    lines.append("== the provider ==")
    lines.append(f"target {TARGET_ID} capabilities={list(CAPABILITIES)}")
    lines.append(f"signal (stateless pure function of step) = {[fmt(v) for v in SIGNAL]}")
    lines.append("")

    skipped = run_engine(skip_unchanged=True)
    full = run_engine(skip_unchanged=False)

    # --- A. the skipped step's receipt --------------------------------------
    lines.append("== A. receipt: scheduled, not fired, no influence ==")
    for r in skipped:
        lines.append(
            f"RECEIPT: step={r['binding'].split(':')[1]} scheduled={r['scheduled']} "
            f"fired={r['fired']} may_skip_inner={r['may_skip_inner']} "
            f"declared.influence={r['declared']['influence']} "
            f"observed.influence={r['observed']['influence']} "
            f"value={fmt(r['value'])}")
    skip_row = skipped[2]
    assert skip_row["scheduled"] is True
    assert skip_row["fired"] is False
    assert skip_row["may_skip_inner"] is True
    assert skip_row["observed"]["influence"] == "none"
    lines.append("")

    # --- B. the naive receipt is wrong --------------------------------------
    lines.append("== B. a receipt that reads influence off scheduling is wrong ==")
    naive = naive_receipt(skipped)
    naive_skip = [r for r in naive if r["binding"] == "binding:s2"][0]
    lines.append(f"naive claim for step=s2: observed.influence="
                 f"{naive_skip['observed']['influence']} (wrong)")
    lines.append(f"correct claim for step=s2: observed.influence="
                 f"{skip_row['observed']['influence']}")
    assert naive_skip["observed"]["influence"] == "applied"
    assert naive_skip["observed"]["influence"] != skip_row["observed"]["influence"]
    lines.append("")

    # --- invariant: fired <-> influence, and not-fired => none --------------
    for r in skipped + full:
        assert r["fired"] == (r["observed"]["influence"] == "applied")
        if not r["fired"]:
            assert r["observed"]["influence"] == "none"
    lines.append("== invariant ==")
    lines.append("for every row: fired == (observed.influence == 'applied'); "
                 "not fired => observed.influence == 'none'  [holds]")
    lines.append("")

    # --- C. statelessness: the skipped step's value is unchanged ------------
    lines.append("== C. statelessness: the skipped step equals the fired step ==")
    for i, (s, f) in enumerate(zip(skipped, full)):
        lines.append(f"step=s{i}: skipped-run value={fmt(s['value'])} "
                     f"fired-run value={fmt(f['value'])} "
                     f"equal={s['value'] == f['value']}")
    assert [r["value"] for r in skipped] == [r["value"] for r in full]
    lines.append("no per-step call counting; the value is a function of the step, "
                 "so a skipped step is harmless")
    lines.append("")

    # --- D. host-neutrality -------------------------------------------------
    lines.append("== host-neutrality: no H3 term, node name or pack identity ==")
    wire = {"requirement": {"target": {"namespace": "acme", "name": "stepwise",
                                       "version": 1},
                            "capabilities": list(CAPABILITIES),
                            "parameters": {}},
            "receipt": {"binding": "binding:s2", "target": TARGET_ID,
                        "scheduled": True, "fired": False,
                        "may_skip_inner": True,
                        "declared": {"influence": "scheduled"},
                        "observed": {"influence": "none"}}}
    lines.append(neutrality_line("core grammar", CORE_GRAMMAR))
    lines.append(neutrality_line("case A wire", wire))
    assert blocked_hits(json.dumps(CORE_GRAMMAR, sort_keys=True)) == []
    assert blocked_hits(json.dumps(wire, sort_keys=True)) == []
    lines.append("")

    lines.append(
        "T32 PASS: a scheduled step whose inner call was skipped is recorded "
        "scheduled=True fired=False may_skip_inner=True observed.influence=none; "
        "the naive scheduling-derived receipt wrongly claims influence; the "
        "skipped step evaluates to the value a full run would produce; "
        "0 H3/pack terms in the core wire format.")
    return lines


def main():
    first = build_report()
    second = build_report()
    assert first == second, "T32 output is not deterministic"
    print("\n".join(first))
    print(f"determinism: two evaluations byte-identical ({len(first)} lines)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
