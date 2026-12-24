"""The generic, host-neutral resource contract for Plan 149.

Plan 149 *Composable signals and modulation* freezes a resource contract
*before* the wire is frozen, so a probe can assert two properties for every
resource: the behaviour is specified, and the core wire format needs **zero**
edits to express it. This module *is* that contract — one small, pure,
host-neutral core the host adapts through *data*. It carries the requirement,
receipt, refusal, arbitration, hold, mask, grouping, composition, dependency,
unit, writer, input-reference, occurrence-identity, override and projection
grammar, and nothing host-specific:

* :data:`CORE_GRAMMAR` — the core vocabulary (the wire's field names and the
  stable refusal codes); :func:`core_grammar_digest` hashes it and
  :func:`blocked_hits` proves it carries no host term.
* :func:`arbitrate` / :func:`compose` — named-policy arbitration over one span
  and target-declared composition of stacked controls.
* :func:`resolve_target` — resolve a requirement's target against the host
  *footprint* (data), refusing an unknown target by name and admitting a plural
  footprint (one target lowering to several host entries).
* :func:`run_steps` — ``scheduled`` versus ``fired`` receipts for a control on a
  step the engine may skip.
* :func:`validate_frame_map` / :func:`project_frames` — the host-supplied
  canvas-to-sampled map, validated *before* any sampling.
* :func:`group_temporally`, :func:`make_hold_claim` / :func:`hold_vector` /
  :func:`combine_holds`, :func:`admit_mask` — temporal grouping, independent
  per-domain holds and mask admission.
* The RS1.1 refusals, each a real validator with a stable refusal code:
  :func:`validate_dependency_graph` (cycles), :func:`validate_units`
  (incompatible units), :func:`check_duplicate_writers` (duplicate writers),
  :func:`validate_input_ref` (bare-name inputs),
  :func:`validate_occurrence_id` (positional occurrence ids) and
  :func:`validate_override` (unexposed overrides).
* :class:`ProjectionIdentity` — the projection identity an ``occurrence``,
  ``axis``, ``origin``, frame map and ``reducer`` together name.

It imports only the Python standard library: no execution, pack or loader
machinery, no runtime protocol, no third-party package, no I/O and no process
state. Its grammar carries no host term, node name or pack identity — the host
vocabulary lives only in adapter *data*.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = [
    "BLOCKED_TERMS",
    "CORE_GRAMMAR",
    "HOLD_DOMAINS",
    "HOLD_TICKS",
    "MASK_KINDS",
    "REDUCERS",
    "STEPWISE_CAPABILITIES",
    "STEPWISE_SIGNAL",
    "SUPPORTED_GROUP_MODES",
    "SUPPORTED_MASK_KINDS",
    "ProjectionIdentity",
    "admit_mask",
    "arbitrate",
    "blocked_hits",
    "check_duplicate_writers",
    "combine_holds",
    "compose",
    "core_grammar_digest",
    "core_term_count",
    "group_temporally",
    "hold_vector",
    "make_hold_claim",
    "project_frames",
    "refuse",
    "resolve_target",
    "run_steps",
    "validate_dependency_graph",
    "validate_frame_map",
    "validate_input_ref",
    "validate_occurrence_id",
    "validate_override",
    "validate_units",
]

# ---------------------------------------------------------------------------
# The core grammar
# ---------------------------------------------------------------------------
# The core owns the requirement, receipt, refusal, arbitration, hold, mask,
# grouping, composition and dependency grammar. It carries NO host term, node
# name or pack identity: those live in the adapter's host footprint (data). It
# is never edited per probe.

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
    "projection": ("occurrence", "axis", "origin", "frame_map", "reducer"),
    "reducer": ("mean", "peak", "center"),
    "footprint": ("target", "entries"),
    "composition": ("op", "order", "reducers", "neutral", "bound", "in", "out"),
    "refusal_code": (
        "unknown_target", "unknown_policy", "conflicting_writers",
        "frame_map_not_one_to_one", "composition_not_declared",
        "unknown_grouping", "multi_domain_hold", "unknown_domain",
        "unknown_mask_kind", "spatial_mask_not_supported",
        # RS1.1 — the six refusal classes the resource contract must reject.
        "dependency_cycle", "incompatible_units", "duplicate_writers",
        "bare_name_input", "positional_occurrence_id", "unexposed_override",
        "unknown_reducer",
    ),
}

# Terms that MUST NOT occur in the core wire format: node classes and the
# host/pack identities the plan names. Adapter *data* may use them; the core
# grammar may not.
BLOCKED_TERMS = (
    "h3", "openh3", "h3av", "minimax", "hunyuan", "kent", "kentskooking",
    "steerable", "lora", "ref2va", "refmod", "contextsmashing", "bfsnodes",
    "wan", "wanvideo", "comfy", "comfyui", "dial", "turbo", "ramp",
)

# The target-owned reducers a projection may declare. The reducer belongs to
# the target, never to the creator, so retargeting cannot carry the wrong one.
REDUCERS = ("mean", "peak", "center")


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


def validate_frame_map(fm_id, mapping, *, holds=()):
    """Validate a host-supplied canvas-to-sampled map *before* any sampling.

    One consistent rule (T33), shared with the two consumers — ``signal_colour`` in
    ``astrid-agent`` and ``h3.timing_fixture`` in ``Steerable-Motion``: a canvas
    frame reads **exactly one** sampled frame, and **many canvas frames may read one
    sampled frame** — the 48-to-24 fps map T04 needs, and the direction a hold runs
    in — so that is accepted. What is refused, by the single code
    ``frame_map_not_one_to_one``, is a canvas frame that reads more than one sampled
    frame **unless** it is a **declared** hold (the HP-4 form), or a map that skips a
    canvas frame.
    """
    held = {int(frame) for frame in holds}
    covered: dict[int, list[int]] = {}
    for canvas in sorted(mapping, key=int):
        sampled = [int(entry) for entry in mapping[canvas]]
        if not sampled:
            return refuse(
                "frame_map_not_one_to_one",
                f"map {fm_id}: canvas frame {canvas} maps to no sampled frame",
                "supply exactly one sampled frame per canvas frame",
            )
        if len(sampled) > 1 and int(canvas) not in held:
            return refuse(
                "frame_map_not_one_to_one",
                f"map {fm_id}: canvas frame {canvas} maps to {len(sampled)} "
                f"sampled frames {sampled}",
                "supply one sampled frame per canvas frame, or declare the repeat "
                "as a hold",
            )
        covered[int(canvas)] = sampled
    frames = sorted(covered)
    if not frames:
        return refuse(
            "malformed_frame_map",
            f"map {fm_id}: no canvas frames are covered",
            "supply one sampled frame per canvas frame",
        )
    if frames != list(range(frames[-1] + 1)):
        return refuse(
            "malformed_frame_map",
            f"map {fm_id}: skips canvas frames; covered={frames}",
            "sweep every canvas frame from 0 to the last one",
        )
    return {"status": "accepted", "map": fm_id,
            "sampled": [covered[canvas][0] for canvas in frames]}


def project_frames(fm_id, mapping, sampler):
    verdict = validate_frame_map(fm_id, mapping)
    if verdict["status"] == "refused":
        return verdict, None
    coefficients = [sampler.sample(int(canvas)) for canvas in sorted(mapping, key=int)]
    return verdict, coefficients


def compose(target, bindings):
    """Apply the target's declared composition to its bound parameters.

    ``bindings``: at most one writer per dynamic axis, ``{"binding", "axis",
    "value"}``. Two writers on one axis are the silent last-writer-wins the
    contract forbids, and are refused by name rather than collapsed; a binding
    on an axis the target's composition does not declare is likewise refused,
    naming both controls. A partial binding is accepted only where the target
    declares a neutral value for every unbound axis — the core never invents a
    value — and each run records which axes were bound.
    """
    name = target.get("target")

    # One writer per axis: a duplicate is exactly the silent last-writer-wins
    # the contract forbids, so it is refused by name rather than collapsed.
    first_writer: dict[str, Mapping[str, Any]] = {}
    for binding in bindings:
        axis = binding["axis"]
        if axis in first_writer:
            return refuse(
                "duplicate_writers",
                f"target {name} has two writers on {axis}: "
                f"{first_writer[axis]['binding']} and {binding['binding']}",
                "bind one writer per axis, or arbitrate the writers under one "
                "named policy",
            )
        first_writer[axis] = binding

    declaration = target.get("composition")
    if declaration is None:
        if len(bindings) > 1:
            axes = sorted(first_writer)
            return refuse(
                "composition_not_declared",
                f"target {name} does not declare a composition for params {axes}",
                "bind one dynamic axis, or use a target that declares the "
                "combination",
            )
        return {"status": "accepted", "target": name,
                "order": [bindings[0]["axis"]], "op": None,
                "effective": bindings[0]["value"], "steps": []}

    order = list(declaration["order"])

    # A binding the target's composition does not cover is refused by name,
    # never silently dropped.
    undeclared = sorted(axis for axis in first_writer if axis not in order)
    if undeclared:
        axis = undeclared[0]
        return refuse(
            "composition_not_declared",
            f"target {name} declares composition over {order}, but writer "
            f"{first_writer[axis]['binding']} binds undeclared axis {axis}",
            "bind only the axes the target declares, or extend the declaration",
        )

    # A partial binding needs the target's declared neutral for every unbound
    # axis; the core never invents a value.
    neutral = declaration.get("neutral", {})
    unbound = [axis for axis in order if axis not in first_writer]
    unneutral = [axis for axis in unbound if axis not in neutral]
    if unneutral:
        return refuse(
            "composition_not_declared",
            f"target {name} declares composition over {order} but supplies no "
            f"binding or neutral value for {unneutral}",
            "bind every declared axis, or declare a neutral value for each "
            "unbound axis",
        )

    effective = 1.0
    steps = []
    for axis in order:
        bound = axis in first_writer
        inbound = first_writer[axis]["value"] if bound else neutral[axis]
        effective = effective * inbound if declaration["op"] == "product" else inbound
        steps.append({"axis": axis, "op": declaration["op"],
                      "reducer": declaration["reducers"].get(axis),
                      "bound": bound, "in": inbound, "out": effective})
    return {"status": "accepted", "target": name, "order": order,
            "op": declaration["op"], "effective": effective, "steps": steps}


def resolve_target(requirement, footprint):
    """Resolve a requirement's target against the host *footprint* (data).

    ``requirement``: ``{"target", ...}``. ``footprint`` maps a target id to the
    host entries that implement it — one or more, because a single core target
    may lower to several host entries. An unknown target is refused by name,
    never resolved to nothing; a known target resolves to *every* entry, so a
    plural footprint is carried as data with no core wire-format edit.
    """
    target_id = requirement.get("target")
    entries = footprint.get(target_id)
    if not entries:
        return refuse(
            "unknown_target",
            f"required resource {target_id!r} is not in the host footprint",
            "register the target in the host footprint, or require a registered "
            "target",
        )
    return {"status": "accepted", "target": target_id, "entries": list(entries)}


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


HOLD_DOMAINS = ("video", "audio")
HOLD_TICKS = tuple(range(0, 12))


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
    """Per-tick hold over :data:`HOLD_TICKS`: ``0.0`` where held, ``1.0`` where free.

    A tick is a unit cell ``[t, t+1)``; a cell that *partly* overlaps the region
    rounds toward protection (held).
    """
    start, end = region
    return [0.0 if (t + 1 > start and t < end) else 1.0 for t in HOLD_TICKS]


def combine_holds(*vectors):
    """Combine hold vectors with an elementwise ``min`` (a hard zero stays zero)."""
    if not vectors:
        return [1.0] * len(HOLD_TICKS)
    return [min(values) for values in zip(*vectors)]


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


# ---------------------------------------------------------------------------
# RS1.1 — the six refusal classes
# ---------------------------------------------------------------------------


def validate_dependency_graph(graph: Mapping[str, Sequence[str]]) -> dict[str, Any]:
    """Reject a cyclic binding/operator dependency graph by name.

    ``graph`` maps each node (a binding or operator name) to the names it
    depends on. Returns an accepted ``order`` with every dependency before its
    dependents, or a ``dependency_cycle`` refusal that names the cycle.
    """
    nodes = {name: list(deps) for name, deps in graph.items()}
    order: list[str] = []
    done: set[str] = set()
    for start in nodes:
        if start in done:
            continue
        stack = [(start, iter(nodes[start]))]
        on_path = [start]
        while stack:
            node, deps = stack[-1]
            descended = False
            for dep in deps:
                if dep in done:
                    continue
                if dep in on_path:
                    cycle = on_path[on_path.index(dep):] + [dep]
                    return refuse(
                        "dependency_cycle",
                        "dependency cycle: " + " -> ".join(cycle),
                        "break the cycle so every dependency is acyclic",
                    )
                stack.append((dep, iter(nodes.get(dep, ()))))
                on_path.append(dep)
                descended = True
                break
            if not descended:
                stack.pop()
                on_path.pop()
                done.add(node)
                order.append(node)
    return {"status": "accepted", "order": order}


def validate_units(quantities: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Reject combining quantities whose units are incompatible.

    ``quantities``: ``{"binding", "unit"}`` records. Every quantity in one
    combination must share a single named unit; a mixture is refused by name,
    never coerced or converted silently.
    """
    items = [{"binding": q["binding"], "unit": q["unit"]} for q in quantities]
    units = sorted({q["unit"] for q in items})
    if len(units) > 1:
        names = ", ".join(f"{q['binding']} ({q['unit']})" for q in items)
        return refuse(
            "incompatible_units",
            f"quantities with incompatible units cannot combine: {names}",
            "combine quantities that share one unit, or convert them first",
        )
    return {"status": "accepted", "unit": units[0] if units else None,
            "bindings": [q["binding"] for q in items]}


def check_duplicate_writers(claims: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Reject two writers claiming one binding identity.

    ``claims``: ``{"binding", "writer"}`` records. A binding identity has at most
    one writer; a second writer is refused by name.
    """
    first_writer: dict[str, str] = {}
    for claim in claims:
        binding, writer = claim["binding"], claim["writer"]
        if binding in first_writer:
            return refuse(
                "duplicate_writers",
                f"binding {binding} is claimed by writers "
                f"{first_writer[binding]} and {writer}",
                "give each binding a single writer, or arbitrate the writers "
                "under one named policy",
            )
        first_writer[binding] = writer
    return {"status": "accepted", "bindings": sorted(first_writer)}


def validate_input_ref(ref: Any) -> dict[str, Any]:
    """Require a namespaced input reference; a bare name is refused.

    A qualified reference is ``family.instance`` — at least one ``.`` separating
    non-empty segments. A bare name like ``foo`` is refused by name.
    """
    parts = ref.split(".") if isinstance(ref, str) else []
    if len(parts) < 2 or not all(part.strip() for part in parts):
        return refuse(
            "bare_name_input",
            f"input reference {ref!r} is not namespaced; expected family.instance",
            "qualify the input as family.instance (a namespace and a name)",
        )
    return {"status": "accepted", "input": ref, "family": parts[0],
            "instance": ".".join(parts[1:])}


def validate_occurrence_id(occurrence: Any) -> dict[str, Any]:
    """Require a durable occurrence id; a positional index is refused.

    A durable occurrence id is a non-empty string that is not a positional
    index. ``0``, ``3`` and ``"-1"`` are positional and refused by name.
    """
    text = occurrence.strip() if isinstance(occurrence, str) else ""
    positional = not text or text.lstrip("+-").isdigit()
    if isinstance(occurrence, bool) or positional:
        return refuse(
            "positional_occurrence_id",
            f"occurrence identity {occurrence!r} is positional; a durable "
            "occurrence id is required",
            "name the occurrence with a durable identity, not a positional index",
        )
    return {"status": "accepted", "occurrence": occurrence}


def validate_override(target: Mapping[str, Any],
                      override: Mapping[str, Any]) -> dict[str, Any]:
    """Reject an override naming a field the target does not expose.

    ``target``: ``{"target", "exposed": [field, ...]}``. ``override``:
    ``{"binding", "field", "value"}``. A field outside the exposed set is
    refused by name.
    """
    exposed = tuple(target.get("exposed", ()))
    field = override["field"]
    if field not in exposed:
        return refuse(
            "unexposed_override",
            f"override for binding {override.get('binding')} names field "
            f"{field!r}, which target {target.get('target')} does not expose "
            f"{list(exposed)}",
            "override an exposed field, or extend the target's exposed fields",
        )
    return {"status": "accepted", "field": field, "value": override.get("value")}


# ---------------------------------------------------------------------------
# RS1.1 — the projection identity
# ---------------------------------------------------------------------------


def _canonical_frame_map(frame_map: Any) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Canonical, hashable ``((canvas, (sampled, ...)), ...)`` view of a frame map.

    Accepts a mapping or an iterable of ``(canvas, sampled)`` pairs; every key
    is rendered as text and every sampled value as a tuple, then the pairs are
    sorted, so two equal maps are equal whichever spelling they arrived in.
    """
    items = frame_map.items() if isinstance(frame_map, Mapping) else frame_map
    canonical = []
    for canvas, sampled in items:
        if isinstance(sampled, (str, bytes)) or not isinstance(sampled, Iterable):
            sampled = (sampled,)
        canonical.append((str(canvas), tuple(str(entry) for entry in sampled)))
    return tuple(sorted(canonical))


@dataclass(frozen=True)
class ProjectionIdentity:
    """The identity of a projection.

    It names *what* is projected (``occurrence``), *along which axis*
    (``axis``), *from which origin* (``origin``), *through which frame map*
    (``frame_map``, canonicalised on construction) and *under which reducer*
    (``reducer``, one of :data:`REDUCERS`). It round-trips through
    :meth:`to_mapping` / :meth:`from_mapping`.
    """

    occurrence: str
    axis: str
    origin: str
    frame_map: Any
    reducer: str

    def __post_init__(self):
        object.__setattr__(self, "frame_map", _canonical_frame_map(self.frame_map))

    def validate(self) -> dict[str, Any]:
        """Accept the identity, or refuse by name: a positional ``occurrence``,
        an unpermitted ``reducer`` or a frame map that is not one-to-one."""
        durable = validate_occurrence_id(self.occurrence)
        if durable["status"] == "refused":
            return durable
        if self.reducer not in REDUCERS:
            return refuse(
                "unknown_reducer",
                f"projection {self.occurrence} declares reducer {self.reducer!r}; "
                f"the permitted reducers are {list(REDUCERS)}",
                "use one of the permitted reducers",
            )
        if self.frame_map:
            verdict = validate_frame_map(
                f"projection:{self.occurrence}", dict(self.frame_map))
            if verdict["status"] == "refused":
                return verdict
        return {"status": "accepted", "projection": self.to_mapping()}

    def to_mapping(self) -> dict[str, Any]:
        return {
            "occurrence": self.occurrence,
            "axis": self.axis,
            "origin": self.origin,
            "frame_map": {canvas: list(sampled) for canvas, sampled in self.frame_map},
            "reducer": self.reducer,
        }

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any]) -> "ProjectionIdentity":
        return cls(
            occurrence=mapping["occurrence"],
            axis=mapping["axis"],
            origin=mapping["origin"],
            frame_map=mapping["frame_map"],
            reducer=mapping["reducer"],
        )
