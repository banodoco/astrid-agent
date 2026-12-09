"""The per-shot plan: one validated object at ``payload.metadata.plan`` on a timeline's shot.

A film scene is planned shot by shot (method, inputs, status, takes). The plan lives on the
shot's own payload, so it is saved with every timeline revision, carried in ``.astrid``
archives, and read the same way by every skill:

    astrid timelines shots plan set  <shot> --project P --timeline T --set method=LM,R --set status=planned
    astrid timelines shots plan show <shot> --project P --timeline T
    astrid timelines shots plan convert <shot> --project P --timeline T
    astrid timelines shots plan list        --project P --timeline T
    astrid timelines visualize T --project P --preset overview --shot-plans

Writes go through the ordinary timeline commit (``Timeline.commit``): one guarded ``doc.patch``
of ``metadata.plan`` on the shot revision, so other metadata keys and the rest of the shot are
untouched and the previous plan stays in the earlier revision. There is no other storage.

Shape (``version`` 1; every other key optional; unknown keys are refused)::

    {
      "version": 1,
      "on_screen": ["Morpheus"],                 # who or what is seen
      "line": "You have two options.",           # words heard in this shot, as planned (label only;
                                                 #   the narration itself is the voiceover_script binding)
      "intent": "keep the real performance",     # the shot's overall note: how its inputs fit together
      "method": ["LM", "R"],                     # V LC LM R M E K (the recast skill's codes)
      "check": "mouth matches the voice track",  # what to look at when judging a take
      "steps": [{"name": "redub", "note": "Time the new line."},
                {"name": "finish", "note": "Match the final look."}],
      "inputs": [{"media": "sha256:…", "use": "voice", "range": [5.0, 8.0],
                  "step": "redub", "note": "Use the original delivery."},
                 {"from": {"shot": "intro", "take": "approved"}, "note": "Match the lighting."}],
      "status": "planned",                       # planned | in_progress | take_ready | approved
                                                 #   (take_ready/approved need one fully checked take, except a K shot)
      "takes": [{"generation": "run-…", "media": "sha256:…", "clip": "take-clip", "note": "…", "covers": ["LM", "R"]}]
    }
"""
from __future__ import annotations

import copy
import json
import math
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any

PLAN_KEY = "plan"
PLAN_VERSION = 1
METHOD_CODES = ("V", "LC", "LM", "R", "M", "E", "K")
STATUSES = ("planned", "in_progress", "take_ready", "approved")
FIELDS = ("version", "on_screen", "line", "intent", "method", "check", "inputs", "steps", "status", "takes")
THING_FIELDS = ("media", "clip", "from", "make")
INPUT_FIELDS = (*THING_FIELDS, "note", "use", "for", "at", "range", "step")
TAKE_FIELDS = ("generation", "media", "clip", "note", "range", "covers", "step")
CONVERT_HINT = "plan.inputs uses the old object shape; run timelines shots plan convert"
SET_PATHS = {
    "line": "text", "intent": "text", "check": "text", "status": "status",
    "method": "methods", "on_screen": "list",
    "inputs": "json-list", "steps": "json-list",
}

__all__ = [
    "FIELDS", "METHOD_CODES", "PLAN_KEY", "PLAN_VERSION", "STATUSES", "ShotPlanError",
    "apply_assignments", "convert_plan", "list_plans", "merge_plan", "plan_label", "plan_rows", "read_plan",
    "resolve_shot", "set_plan", "set_plans", "show_plan", "validate_plan",
]


class ShotPlanError(ValueError):
    """A plan, patch, or shot reference that cannot be used, with a message saying why."""


class _ShotGone(ShotPlanError):
    """The shot left the timeline between reading it and committing its plan."""


class _PlanUnchanged(Exception):
    """The guarded revision already contains the requested plan."""

    def __init__(self, plan: dict[str, Any], revision_id: str | None):
        self.plan = plan
        self.revision_id = revision_id


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise ShotPlanError(f"plan.{where} must be a string")
    return value


def _texts(value: Any, where: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise ShotPlanError(f"plan.{where} must be a list of non-empty strings")
    return list(value)


def _unknown(value: Mapping[str, Any], allowed: Sequence[str], where: str) -> None:
    extra = sorted(str(key) for key in value if key not in allowed)
    if extra:
        raise ShotPlanError(f"unknown key(s) under {where}: {', '.join(extra)}; allowed: {', '.join(allowed)}")


def _required_text(row: Mapping[str, Any], key: str, where: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ShotPlanError(f"{where}.{key} must be a non-empty string")
    return value


def _note(row: Mapping[str, Any], where: str) -> None:
    note = _required_text(row, "note", where)
    if note.splitlines() != [note]:
        raise ShotPlanError(f"{where}.note must be one line")


def _rows(value: Any, where: str) -> Iterator[tuple[str, Mapping[str, Any]]]:
    if not isinstance(value, list):
        raise ShotPlanError(f"{where} must be a list")
    for index, row in enumerate(value):
        path = f"{where}[{index}]"
        if not isinstance(row, Mapping):
            raise ShotPlanError(f"{path} must be an object")
        yield path, row


def _finite_number(value: Any) -> bool:
    return type(value) is int or (isinstance(value, float) and math.isfinite(value))


def _validate_range(span: Any, where: str, source: str) -> None:
    if (not isinstance(span, list) or len(span) != 2 or not all(_finite_number(t) for t in span)
            or not 0 <= span[0] < span[1]):
        raise ShotPlanError(f"{where}.range must be [start, end] in seconds into {source} "
                            "(not timeline time), with end > start >= 0")


def _step_names(steps: Any) -> set[str]:
    names = set()
    for path, step in _rows(steps, "plan.steps"):
        _unknown(step, ("name", "note"), path)
        name = _required_text(step, "name", path)
        _required_text(step, "note", path)
        if name in names:
            raise ShotPlanError(f"{path}.name duplicates step {name!r}")
        names.add(name)
    return names


def _check_step(row: Mapping[str, Any], path: str, names: set[str]) -> None:
    if "step" in row:
        name = _required_text(row, "step", path)
        if name not in names:
            raise ShotPlanError(f"{path}.step names unknown step {name!r}")


def _has_old_inputs(plan: Any) -> bool:
    return isinstance(plan, Mapping) and isinstance(plan.get("inputs"), Mapping)


def _validate_inputs(inputs: Any, steps: set[str]) -> None:
    for path, row in _rows(inputs, "plan.inputs"):
        _unknown(row, INPUT_FIELDS, path)
        kinds = [key for key in THING_FIELDS if key in row]
        if len(kinds) != 1:
            raise ShotPlanError(f"{path} needs exactly one of media, clip, from or make")
        kind = kinds[0]
        if kind == "from":
            link = row["from"]
            if not isinstance(link, Mapping) or set(link) not in ({"shot", "take"}, {"shot", "step"}):
                raise ShotPlanError(f"{path}.from must be {{shot, take}} or {{shot, step}}")
            for key in link:
                _required_text(link, key, f"{path}.from")
        else:
            _required_text(row, kind, path)
        _note(row, path)
        for key in ("use", "for"):
            if key in row:
                _required_text(row, key, path)
        if "at" in row and not _finite_number(row["at"]):
            raise ShotPlanError(f"{path}.at must be a finite number")
        if "range" in row:
            _validate_range(row["range"], path, "the input source")
        _check_step(row, path, steps)


def _missing_methods(plan: Mapping[str, Any]) -> list[str]:
    return [code for code in plan.get("method", [])
            if not any(code in take.get("covers", []) for take in plan.get("takes", []))]


def _has_complete_take(plan: Mapping[str, Any]) -> bool:
    methods = set(plan.get("method", []))
    return any(methods.issubset(take.get("covers", [])) for take in plan.get("takes", []))


def _legacy_coverage(plan: Mapping[str, Any]) -> bool:
    takes = plan.get("takes", [])
    return bool(takes) and all("covers" not in take for take in takes)


def _coverage_label(plan: Any, problem: str | None) -> str:
    if not plan or problem or plan.get("method") == ["K"]:
        return ""
    if plan.get("status") in ("take_ready", "approved") and _legacy_coverage(plan):
        return "coverage unknown"
    methods = plan.get("method", [])
    missing = _missing_methods(plan)
    parts = [f"{code} {'missing' if code in missing else 'done'}" for code in methods]
    if methods and not missing and not _has_complete_take(plan):
        parts.append("no single take covers all methods")
    return " · ".join(parts)


def validate_plan(plan: Any, *, stored: bool = False) -> dict[str, Any]:
    """Return a checked copy of *plan* (``version`` filled in) or raise :class:`ShotPlanError`."""
    if not isinstance(plan, Mapping):
        raise ShotPlanError("plan must be a JSON object")
    if _has_old_inputs(plan):
        raise ShotPlanError(CONVERT_HINT)
    _unknown(plan, FIELDS, "plan")
    out = copy.deepcopy(dict(plan))
    version = out.setdefault("version", PLAN_VERSION)
    if isinstance(version, bool) or version != PLAN_VERSION:
        raise ShotPlanError(f"plan.version must be {PLAN_VERSION}")
    for key in ("line", "intent", "check"):
        if key in out:
            _text(out[key], key)
    if "on_screen" in out:
        _texts(out["on_screen"], "on_screen")
    if "method" in out:
        methods = _texts(out["method"], "method")
        if not methods:
            raise ShotPlanError(f"plan.method must name at least one code ({' '.join(METHOD_CODES)}); "
                                "unset it instead of leaving it empty")
        bad = [code for code in methods if code not in METHOD_CODES]
        if bad:
            raise ShotPlanError(f"plan.method has unknown code(s) {', '.join(bad)}; use {' '.join(METHOD_CODES)}")
        if len(set(methods)) != len(methods):
            raise ShotPlanError("plan.method lists a code twice")
        if "K" in methods and len(methods) > 1:
            raise ShotPlanError("plan.method K (keep) stands alone: a kept shot has no other method")
    if "status" in out and out["status"] not in STATUSES:
        raise ShotPlanError(f"plan.status must be one of {', '.join(STATUSES)}")
    steps = _step_names(out.get("steps", []))
    if "inputs" in out:
        _validate_inputs(out["inputs"], steps)
        from astrid.core.timeline.use_vocabulary import check_input_use, load_use_vocabulary
        # The open x- namespace needs no declaration for admission. Project
        # and pack declarations add advisory asks in the checklist.
        vocabulary = load_use_vocabulary(packs=())
        for index, entry in enumerate(out["inputs"]):
            try:
                check_input_use(entry, vocabulary, path=f"plan.inputs[{index}]")
            except ValueError as exc:
                raise ShotPlanError(str(exc)) from exc
    if "takes" in out:
        takes = out["takes"]
        if not isinstance(takes, list):
            raise ShotPlanError("plan.takes must be a list")
        clip_ids: set[str] = set()
        for index, take in enumerate(takes):
            if not isinstance(take, Mapping):
                raise ShotPlanError(f"plan.takes[{index}] must be an object")
            _unknown(take, TAKE_FIELDS, f"plan.takes[{index}]")
            _check_step(take, f"plan.takes[{index}]", steps)
            if not take.get("generation") and not take.get("media"):
                raise ShotPlanError(f"plan.takes[{index}] needs a generation or a media id")
            for key in ("generation", "media", "note"):
                if key in take:
                    _text(take[key], f"takes[{index}].{key}")
            if "covers" in take:
                covers = _texts(take["covers"], f"takes[{index}].covers")
                for code in covers:
                    if code not in out.get("method", []):
                        raise ShotPlanError(f"plan.takes[{index}].covers names {code} outside plan.method")
            if "range" in take:
                _validate_range(take["range"], f"plan.takes[{index}]", "that take's media")
            clip_id = _required_text(take, "clip", f"plan.takes[{index}]")
            if clip_id in clip_ids:
                raise ShotPlanError(f"plan.takes[{index}].clip duplicates take clip {clip_id!r}")
            clip_ids.add(clip_id)
    if out.get("status") in ("take_ready", "approved"):
        keep = out.get("method") == ["K"]
        if not out.get("takes") and not (keep and out["status"] == "approved"):
            missing = ", ".join(_missing_methods(out))
            detail = f"; {missing} not covered by any take" if missing and not keep else ""
            raise ShotPlanError(f"plan.status {out['status']} needs at least one take (--add-take){detail}; "
                                "only a K (keep) shot is approved without one")
        if not keep and not _has_complete_take(out) and not (stored and _legacy_coverage(out)):
            missing = ", ".join(_missing_methods(out))
            gap = (f"{missing} not covered by any take" if missing
                   else f"no single take covers {'+'.join(out['method'])}")
            raise ShotPlanError(f"{gap}; leave it in_progress")
    return out


def combine_patches(first: Mapping[str, Any] | None, second: Mapping[str, Any] | None) -> dict[str, Any]:
    """Overlay whole top-level fields, including the complete input and step lists."""
    if _has_old_inputs(first) or _has_old_inputs(second):
        raise ShotPlanError(CONVERT_HINT)
    return copy.deepcopy({**(first or {}), **(second or {})})


def merge_plan(current: Mapping[str, Any] | None, patch: Mapping[str, Any] | None = None, *,
               replace: bool = False, unset: Sequence[str] = (),
               add_takes: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """Replace patched fields, remove unset fields, append takes and validate the resulting plan."""
    if _has_old_inputs(current):
        raise ShotPlanError(CONVERT_HINT)
    if patch is not None and not isinstance(patch, Mapping):
        raise ShotPlanError("plan patch must be a JSON object")
    if patch:
        _unknown(patch, FIELDS, "plan")
    stored_problem = None if replace else plan_problem(current)
    if stored_problem is not None and not isinstance(current, Mapping):
        raise ShotPlanError(f"the stored plan is invalid ({stored_problem}); write a whole plan with --replace")
    plan = combine_patches({} if replace else current, patch)
    for path in unset:
        if path.startswith("inputs."):
            raise ShotPlanError("dotted input paths are retired; replace the list with --set inputs=...")
        if path not in FIELDS or path == "version":
            raise ShotPlanError(f"cannot unset {path!r}; unset one of {', '.join(f for f in FIELDS if f != 'version')}")
        plan.pop(path, None)
    if add_takes:
        existing = plan.get("takes", [])
        if not isinstance(existing, list):
            raise ShotPlanError("plan.takes must be a list")
        plan["takes"] = existing + copy.deepcopy(list(add_takes))
    try:
        return validate_plan(plan)
    except ShotPlanError as exc:
        if stored_problem is not None:
            raise ShotPlanError(f"{exc} (the stored plan was already invalid: {stored_problem}; "
                                "write a whole plan with --replace)") from exc
        raise


def apply_assignments(assignments: Sequence[str]) -> dict[str, Any]:
    """Turn ``--set path=value`` strings into a patch (CSV methods/names, JSON input and step lists)."""
    patch: dict[str, Any] = {}
    for raw in assignments:
        path, sep, value = str(raw).partition("=")
        path = path.strip()
        if path.startswith("inputs."):
            raise ShotPlanError("dotted input paths are retired; replace the list with --set inputs=...")
        if not sep or path not in SET_PATHS:
            raise ShotPlanError(f"--set takes PATH=VALUE with PATH one of {', '.join(SET_PATHS)}; got {raw!r}")
        kind = SET_PATHS[path]
        if kind in ("list", "methods"):
            parsed: Any = [item.strip() for item in value.split(",") if item.strip()]
            if kind == "methods":
                parsed = [item.upper() for item in parsed]
        elif kind == "json-list":
            try:
                parsed = json.loads(value)
            except ValueError as exc:
                raise ShotPlanError(f"--set {path} requires a JSON list: {exc}") from exc
            if not isinstance(parsed, list):
                detail = f"; {CONVERT_HINT}" if path == "inputs" and isinstance(parsed, Mapping) else ""
                raise ShotPlanError(f"--set {path} requires a JSON list{detail}")
        else:
            parsed = value
        patch[path] = parsed
    return patch


def read_plan(shot: Mapping[str, Any]) -> Any:
    """The plan stored on one bundle shot (``{"payload": …}``) exactly as stored, or None.

    A stored value is returned even when it no longer validates (written by hand, or by an older
    shape); :func:`plan_problem` says what is wrong with it."""
    payload = shot.get("payload") if isinstance(shot.get("payload"), Mapping) else {}
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), Mapping) else {}
    plan = metadata.get(PLAN_KEY)
    return copy.deepcopy(plan if not isinstance(plan, Mapping) else dict(plan))


def plan_problem(plan: Any) -> str | None:
    """Why a stored plan is invalid, or None when it validates (or there is none)."""
    if plan is None:
        return None
    try:
        validate_plan(plan, stored=True)
    except ShotPlanError as exc:
        return str(exc)
    return None


def _shot_name(shot_id: str, shot: Mapping[str, Any]) -> str:
    payload = shot.get("payload") if isinstance(shot.get("payload"), Mapping) else {}
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), Mapping) else {}
    return str(metadata.get("name") or metadata.get("title") or payload.get("name") or shot_id)


def resolve_shot(bundle: Mapping[str, Any], ref: str) -> str:
    """A shot id from a shot id, an occurrence id, or an exact (unique) shot name."""
    shots = bundle.get("shots") or {}
    if ref in shots:
        return ref
    for row in bundle.get("placements") or []:
        if row.get("occurrence_id") == ref:
            return str(row["shot_id"])
    named = sorted(sid for sid, shot in shots.items() if _shot_name(sid, shot) == ref)
    if len(named) == 1:
        return named[0]
    if named:
        raise ShotPlanError(f"shot name {ref!r} is ambiguous; use a shot id: {', '.join(named)}")
    names = ", ".join(f"{sid} ({_shot_name(sid, shot)})" for sid, shot in sorted(shots.items()))
    raise ShotPlanError(f"no shot {ref!r} on this timeline; shots: {names or 'none'}")


def _linked_takes(bundle: Mapping[str, Any], link: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Resolve the declared shot/take or shot/step without guessing a take."""
    try:
        sid = resolve_shot(bundle, link["shot"])
    except ShotPlanError:
        return []
    plan = read_plan(bundle["shots"][sid])
    if not isinstance(plan, Mapping) or plan_problem(plan):
        return []
    takes = plan.get("takes", [])
    if "step" in link:
        return [take for take in takes if take.get("step") == link["step"]]
    if link["take"] == "approved":
        if plan.get("status") != "approved":
            return []
        clips = (bundle["shots"][sid].get("internal_timeline") or {}).get("clips", [])
        output = {clip["id"] for clip in clips if clip.get("status") == "output"}
        return [take for take in takes if take["clip"] in output]
    return [take for take in takes if link["take"] in (take.get("media"), take.get("generation"), take.get("clip"))]


def _bundle_config(bundle: Mapping[str, Any]) -> Mapping[str, Any]:
    return bundle.get("base_config") or bundle.get("config") or {}


def asset_checklist(bundle: Mapping[str, Any], shot_id: str, plan: Mapping[str, Any]) -> dict[str, Any]:
    """Derive, never store, material availability and ordered step readiness."""
    from astrid.core.timeline.use_vocabulary import check_input_use, load_use_vocabulary
    from astrid.packs.h3_av.shared.use_tags import method_warnings

    config = _bundle_config(bundle)
    vocabulary = load_use_vocabulary(config.get("meta", bundle.get("meta")))
    warnings = method_warnings(plan)
    clip_ids = {row.get("id") for row in config.get("clips", []) if isinstance(row, Mapping)}
    for shot in (bundle.get("shots") or {}).values():
        internal = shot.get("internal_timeline") or shot.get("base_internal_timeline") or {}
        clip_ids.update(row.get("id") for row in internal.get("clips", []) if isinstance(row, Mapping))
    inputs = []
    for index, entry in enumerate(plan.get("inputs", [])):
        row = copy.deepcopy(dict(entry))
        warnings.extend(check_input_use(row, vocabulary, path=f"plan.inputs[{index}]"))
        if "from" in row:
            linked = _linked_takes(bundle, row["from"])
            row["linked_takes"] = copy.deepcopy(linked)
            have = bool(linked)
        elif "clip" in row:
            have = row["clip"] in clip_ids
        else:
            have = "media" in row
        row["status"] = "have" if have else "make"
        inputs.append(row)

    steps = []
    prior_done = True
    takes = plan.get("takes", [])
    for step in plan.get("steps", []):
        name = step["name"]
        relevant = [index for index, row in enumerate(inputs) if row.get("step") in (None, name)]
        done = any(take.get("step") == name for take in takes)
        ready = prior_done and all(inputs[index]["status"] == "have" for index in relevant)
        steps.append({**step, "status": "done" if done else "ready" if ready else "waiting",
                      "inputs": relevant})
        prior_done = prior_done and done
    return {"inputs": inputs, "steps": steps, "takes": copy.deepcopy(takes), "warnings": warnings}


def plan_rows(bundle: Mapping[str, Any], *, assets: bool = False) -> list[dict[str, Any]]:
    """One row per shot in time order: placement, name, whether it has a voiceover_script, and its plan."""
    shots = bundle.get("shots") or {}
    rows, seen = [], set()
    placements = sorted(bundle.get("placements") or [],
                        key=lambda r: (float((r.get("placement") or {}).get("start_ms") or 0), str(r.get("occurrence_id"))))
    for row in placements:
        sid = str(row.get("shot_id"))
        shot = shots.get(sid) or {}
        start = float((row.get("placement") or {}).get("start_ms") or 0) / 1000.0
        bindings = (shot.get("payload") or {}).get("text_bindings") or []
        plan = read_plan(shot)
        problem = plan_problem(plan)
        rows.append({"shot_id": sid, "occurrence_id": row.get("occurrence_id"), "name": _shot_name(sid, shot),
                     "start": start, "end": start + float(row.get("duration_ms") or 0) / 1000.0,
                     "shared": sid in seen,
                     "voiceover_script": any(b.get("kind") == "voiceover_script" for b in bindings
                                             if isinstance(b, Mapping)),
                     "plan": plan, "invalid": problem, "coverage": _coverage_label(plan, problem)})
        if assets and plan is not None and problem is None:
            rows[-1]["assets"] = asset_checklist(bundle, sid, plan)
        seen.add(sid)
    return rows


def plan_label(plan: Mapping[str, Any] | None, *, words: int = 8) -> str:
    """``LM+R · planned · "You have two options."``; ``no plan`` when there is none."""
    if plan is None:
        return "no plan"
    problem = plan_problem(plan)
    if _has_old_inputs(plan):
        return f"invalid plan ({CONVERT_HINT})"
    if problem is not None:
        return f"invalid plan ({problem}); fix with plan set --replace"
    if not plan:
        return "no plan"
    parts = ["+".join(plan.get("method") or []) or "no method", str(plan.get("status") or "no status")]
    takes = plan.get("takes") or []
    if takes:
        parts.append(f"{len(takes)} take{'s' if len(takes) != 1 else ''}")
    line = " ".join(str(plan.get("line") or "").split())
    if line:
        head = line.split(" ")
        parts.append('"' + " ".join(head[:words]) + ("…" if len(head) > words else "") + '"')
    return " · ".join(parts)


# -- client paths (CLI and SDK) ------------------------------------------------


def _failure(code: str, message: str, details: Mapping[str, Any] | None = None):
    from astrid.sdk.contracts import DomainResult, ErrorObject

    return DomainResult.failure(ErrorObject(code, message, dict(details or {})))


def _open(client: Any, project: str, timeline: str, revision_id: str | None = None) -> dict[str, Any]:
    from astrid.sdk.timeline.store import _error_text

    opened = client.timelines.open_bundle(project, timeline, **({"revision_id": revision_id} if revision_id else {}))
    if not opened.ok or not isinstance(opened.data, Mapping):
        raise ShotPlanError(f"could not open timeline {timeline!r} in {project!r}: {_error_text(opened.error)}")
    return dict(opened.data["bundle"])


def _drop_saved_edits(tl: Any, pending_id: str | None, verb: str) -> list[str]:
    """Drop the saved (pending) copy of a failed plan write from the session outbox; its id, if any."""
    if tl is None or not pending_id:
        return []
    try:
        tl.pending_drop(pending_id, reason=f"shot plan write: re-run plan {verb} instead of retrying")
    except Exception:  # noqa: BLE001 - best effort: the failure itself is what gets reported
        return []
    return [pending_id]


def show_plan(client: Any, project: str, timeline: str, shot: str, *, revision_id: str | None = None):
    """``DomainResult`` with ``{shot_id, name, occurrences, voiceover_script, plan}`` for one shot."""
    from astrid.sdk.contracts import DomainResult

    try:
        bundle = _open(client, project, timeline, revision_id)
        sid = resolve_shot(bundle, shot)
    except ShotPlanError as exc:
        return _failure("validation_error", str(exc), {"shot": shot})
    rows = [row for row in plan_rows(bundle) if row["shot_id"] == sid]
    shot_row = bundle["shots"][sid]
    plan = read_plan(shot_row)
    if _has_old_inputs(plan):
        return _failure("validation_error", f"shot {sid}: {CONVERT_HINT}", {"shot": sid})
    problem = plan_problem(plan)
    return DomainResult.success({
        "shot_id": sid, "name": _shot_name(sid, shot_row),
        "occurrences": [{"occurrence_id": r["occurrence_id"], "start": r["start"], "end": r["end"]} for r in rows],
        "voiceover_script": any(r["voiceover_script"] for r in rows),
        "revision_id": (bundle.get("base_parent") or {}).get("revision_id"),
        "plan": plan, "invalid": problem, "coverage": _coverage_label(plan, problem)})


def list_plans(client: Any, project: str, timeline: str, *, revision_id: str | None = None,
               assets: bool = False):
    """``DomainResult`` with ``{revision_id, shots: [row…], unplanned, not_approved}`` in time order."""
    from astrid.sdk.contracts import DomainResult

    try:
        bundle = _open(client, project, timeline, revision_id)
    except ShotPlanError as exc:
        return _failure("validation_error", str(exc), {"timeline": timeline})
    rows = plan_rows(bundle, assets=assets)
    unique = [row for row in rows if not row["shared"]]
    for row in unique:
        if _has_old_inputs(row["plan"]):
            sid = row["shot_id"]
            return _failure("validation_error", f"shot {sid}: {CONVERT_HINT}", {"shot": sid})
    return DomainResult.success({
        "revision_id": (bundle.get("base_parent") or {}).get("revision_id"),
        "shots": rows,
        "unplanned": [row["shot_id"] for row in unique if row["plan"] is None],
        "invalid": [row["shot_id"] for row in unique if row["invalid"]],
        "not_approved": [row["shot_id"] for row in unique
                         if row["plan"] is not None and not row["invalid"]
                         and row["plan"].get("status") != "approved"
                         and row["plan"].get("method") != ["K"]],
    })


def _canonical_media(client: Any, project: str, value: Any) -> Any:
    """One media id in canonical form. A full digest (bare or labelled) needs no lookup; a prefix is
    resolved in *project* by the shared resolver and refused when it names nothing or is ambiguous."""
    from astrid.sdk.media_ids import MediaIdError, resolve_media_id

    if not isinstance(value, str):
        return value  # validate_plan refuses a non-string id
    try:
        return resolve_media_id(client, project, value)
    except MediaIdError as exc:
        raise ShotPlanError(exc.message) from exc


def canonical_plan_media(client: Any, project: str, plan: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of *plan* with every media id in ``inputs`` and ``takes`` in canonical ``sha256:`` form."""

    if _has_old_inputs(plan):
        raise ShotPlanError(CONVERT_HINT)
    out = copy.deepcopy(dict(plan))
    for key in ("inputs", "takes"):
        rows = out.get(key)
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and "media" in row:
                    row["media"] = _canonical_media(client, project, row["media"])
    return out


def _approval_updates(shot: Mapping[str, Any], plan: Mapping[str, Any], *,
                      selected: str | None = None, explicit: bool = False) -> list[tuple[dict[str, Any], str]]:
    """Validate all take identities in this shot before returning any status edits."""
    if plan.get("status") != "approved":
        return []
    takes = plan.get("takes", [])
    if not takes and plan.get("method") == ["K"] and selected is None:
        return []
    clips = (shot.get("internal_timeline") or {}).get("clips", [])
    bound = {}
    for take in takes:
        cid = take["clip"]
        matches = [clip for clip in clips if clip.get("id") == cid]
        if len(matches) != 1:
            raise ShotPlanError(f"take clip {cid!r} is missing or ambiguous in this shot")
        bound[cid] = matches[0]
    eligible = [take["clip"] for take in takes
                if set(plan.get("method", [])).issubset(take.get("covers", []))]
    if selected is None:
        # An unrelated edit to an already-approved plan must retain the choice.
        existing = [cid for cid in eligible if bound[cid].get("status") == "output"]
        choices = existing if not explicit and existing else eligible
        if len(choices) != 1:
            raise ShotPlanError("approval needs one eligible take; select its clip with --approve-take CLIP")
        selected = choices[0]
    if selected not in bound:
        raise ShotPlanError(f"take clip {selected!r} is not recorded on this shot")
    if selected not in eligible:
        raise ShotPlanError(f"take clip {selected!r} does not cover every planned method")
    return [(clip, "output" if cid == selected else "draft") for cid, clip in bound.items()
            if clip.get("status") != ("output" if cid == selected else "draft")]


def _stage_requested_takes(bundle, sid, takes, allocated, *, working=None, selections=None):
    """Check exact shot-local bindings; stage only newly allocated clips in the commit."""
    shot = bundle["shots"][sid]
    clips = (shot.get("internal_timeline") or {}).get("clips", [])
    current = read_plan(shot)
    recorded = current.get("takes", []) if isinstance(current, Mapping) else []
    recorded = [row for row in recorded if isinstance(row, Mapping)] if isinstance(recorded, list) else []
    pending = []
    for take in takes:
        cid = take["clip"]
        matches = [clip for clip in clips if clip.get("id") == cid]
        if cid not in allocated:
            if len(matches) != 1:
                raise ShotPlanError(f"take clip {cid!r} is missing or ambiguous in this shot")
            continue
        prior = [row for row in recorded if row.get("clip") == cid]
        if prior:
            if prior != [take] or len(matches) != 1:
                raise ShotPlanError(f"take clip {cid!r} differs from its recorded placement")
        elif matches:
            raise ShotPlanError(f"new take clip {cid!r} already exists without its record")
        else:
            pending.append(take)
    if working is None or not pending:
        return bool(pending)

    from astrid.sdk.pagination import paged_rows
    from astrid.sdk.timeline_media_replacement import _plain

    transport = working.session.client._remote._transport
    project = working.session.project_id
    for take in pending:
        cid = take["clip"]
        if cid not in selections:
            # Generation and media are exact catalog constraints, not guesses
            # about a run's first output. Multiple variants require a media ID.
            generations = paged_rows(transport.list_generations, project)
            if generations is None:
                raise ShotPlanError("could not read the project's generation catalog")
            matches = []
            for generation in generations:
                gid = generation["generation_id"]
                if take.get("generation") and gid != take["generation"]:
                    continue
                variants = paged_rows(transport.list_variants, gid)
                if variants is None:
                    raise ShotPlanError(f"could not read variants of generation {gid!r}")
                for variant in variants:
                    if not variant.get("object_id") or (take.get("media") and variant["object_id"] != take["media"]):
                        continue
                    matches.append((gid, variant["variant_id"], variant["object_id"]))
            if len(matches) != 1:
                raise ShotPlanError("take needs one exact project catalog variant; give its generation and media IDs")
            gid, vid, digest = matches[0]
            pin = _plain(transport.get_project_media_selection(project, {
                "asset": vid, "generation_id": gid, "variant_id": vid}))
            if not isinstance(pin, Mapping) or any(pin.get(k) != v for k, v in (
                    ("generation_id", gid), ("variant_id", vid), ("object_id", digest), ("asset", vid))):
                raise ShotPlanError("take catalog selection changed its identity")
            # Retain this immutable selection through guarded callback reruns.
            selections[cid] = pin
        working.add_shot_material(sid, selections[cid], status="draft", at=0,
                                  range=take.get("range"), id=cid)
    return bool(pending)


def set_plan(client: Any, project: str, timeline: str, shot: str, *, patch: Mapping[str, Any] | None = None,
             replace: bool = False, unset: Sequence[str] = (), add_takes: Sequence[Mapping[str, Any]] = (),
             message: str | None = None, idempotency_key: str | None = None, outbox_path: Any = None,
             approve_take: str | None = None, place_takes: bool = False):
    """Merge a shot plan; CLI --add-take requests native placement for records without a clip."""
    allocated: set[str] = set()
    try:
        if approve_take is not None:
            if patch and patch.get("status", "approved") != "approved" or "status" in unset:
                raise ShotPlanError("--approve-take requires status=approved")
            patch = {**(patch or {}), "status": "approved"}
        if patch:
            patch = canonical_plan_media(client, project, patch)
        takes = canonical_plan_media(client, project, {"takes": list(add_takes)})["takes"]
        if place_takes:
            idempotency_key = idempotency_key or f"shot-plan-{uuid.uuid4().hex}"
            for index, take in enumerate(takes):
                if isinstance(take, dict) and "clip" not in take:
                    cid = "clip-" + uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(
                        [project, timeline, shot, idempotency_key, index])).hex
                    take["clip"] = cid
                    allocated.add(cid)
    except ShotPlanError as exc:
        return _failure("validation_error", f"shot {shot}: {exc}", {"shot": shot})

    def apply(current: Any) -> dict[str, Any]:
        # A retry with the same key can already have landed. Only automatically
        # allocated records are deduplicated; explicit append validation stays.
        existing = current.get("takes", []) if isinstance(current, Mapping) else []
        existing = existing if isinstance(existing, list) else []
        append = [take for take in takes if not (
            isinstance(take, Mapping) and take.get("clip") in allocated and take in existing
            and not replace and "takes" not in (patch or {}) and "takes" not in unset)]
        return merge_plan(current, patch, replace=replace, unset=unset, add_takes=append)

    return _write_plan(client, project, timeline, shot, apply, "set", message, idempotency_key, outbox_path,
                       approve_take=approve_take, explicit=bool(patch and patch.get("status") == "approved"),
                       requested_takes=takes if place_takes else (), allocated=allocated)


def _converted_plan(current: Any) -> dict[str, Any]:
    """Convert only the stored input object. Other plan fields retain their stored semantics."""
    if current is None:
        raise ShotPlanError("shot has no stored plan to convert")
    if not _has_old_inputs(current):
        validate_plan(current, stored=True)
        return copy.deepcopy(dict(current))
    old = current["inputs"]
    _unknown(old, ("references", "masks", "voice"), "plan.inputs")
    inputs = []
    for media in _texts(old.get("references", []), "inputs.references"):
        inputs.append({"media": media, "note": "Carried over from references."})
    for media in _texts(old.get("masks", []), "inputs.masks"):
        inputs.append({"media": media, "use": "mask", "note": "Carried over from masks."})
    if "voice" in old:
        voice = old["voice"]
        if not isinstance(voice, Mapping):
            raise ShotPlanError("plan.inputs.voice must be an object")
        _unknown(voice, ("media", "range"), "plan.inputs.voice")
        if voice:
            media = _required_text(voice, "media", "plan.inputs.voice")
            entry: dict[str, Any] = {"media": media, "use": "voice", "note": "Carried over from voice."}
            if "range" in voice:
                entry["range"] = voice["range"]
            inputs.append(entry)
    return validate_plan({**current, "inputs": inputs}, stored=True)


def convert_plan(client: Any, project: str, timeline: str, shot: str, *,
                 message: str | None = None, idempotency_key: str | None = None, outbox_path: Any = None):
    """Rewrite one stored legacy plan at the guarded head. An already-current plan is a no-op."""
    return _write_plan(client, project, timeline, shot, _converted_plan, "convert", message, idempotency_key, outbox_path)


def _write_plan(client: Any, project: str, timeline: str, shot: str, transform: Callable[[Any], dict[str, Any]], verb: str,
                message: str | None, idempotency_key: str | None, outbox_path: Any, *,
                approve_take: str | None = None, explicit: bool = False,
                requested_takes=(), allocated=()):
    from astrid.sdk.contracts import DomainResult
    from astrid.sdk.timeline import Timeline, TimelineEditError

    try:
        bundle = _open(client, project, timeline)
        sid = resolve_shot(bundle, shot)
        current = read_plan(bundle["shots"][sid])
        preview = transform(current)
        pending = _stage_requested_takes(bundle, sid, requested_takes, allocated) if requested_takes else False
        # The new clip identities cannot be approved against the old snapshot.
        # All of TS-17's checks run against the staged bundle below instead.
        updates = (_approval_updates(bundle["shots"][sid], preview, selected=approve_take, explicit=explicit)
                   if verb == "set" and not pending else [])
    except ShotPlanError as exc:
        return _failure("validation_error", f"shot {shot}: {exc}", {"shot": shot})

    def unchanged(plan: dict[str, Any], revision: str | None):
        return DomainResult.success({"shot_id": sid, "revision_id": revision, "label": None,
                                     "unchanged": True, "plan": plan})

    no_change = preview == current and not updates and not pending
    if no_change and not allocated:
        return unchanged(preview, (bundle.get("base_parent") or {}).get("revision_id"))

    written: dict[str, Any] = {}
    selections: dict[str, Any] = {}

    def edit(t: Any) -> None:
        if sid not in (t.bundle.get("shots") or {}):
            raise _ShotGone(f"shot {sid} is no longer on timeline {timeline!r} (it changed while the plan "
                            "was being written)")
        current = read_plan(t.bundle["shots"][sid])
        plan = transform(current)
        staged = (_stage_requested_takes(t.bundle, sid, requested_takes, allocated,
                                         working=t, selections=selections) if requested_takes else False)
        updates = (_approval_updates(t.bundle["shots"][sid], plan, selected=approve_take, explicit=explicit)
                   if verb == "set" else [])
        if current == plan and not updates and not staged:
            raise _PlanUnchanged(plan, (t.bundle.get("base_parent") or {}).get("revision_id"))
        for clip, status in updates:
            clip["status"] = status
        # Native staging replaces the bundle; obtain metadata from the new
        # working image, never from a pre-placement reference.
        payload = t.bundle["shots"][sid].setdefault("payload", {})
        metadata = payload.get("metadata")
        if not isinstance(metadata, dict):
            metadata = payload["metadata"] = {}
        metadata[PLAN_KEY] = plan
        written.clear()
        written.update(plan)

    action = "Convert plan for shot" if verb == "convert" else "Plan shot"
    label = message or f"{action} {_shot_name(sid, bundle['shots'][sid])}"
    from astrid.sdk.timeline.sync import CommitConflict, CommitOutcomeUnknown

    # A key is always sent, so a write whose outcome is unknown can be confirmed by re-running it.
    key = idempotency_key or f"shot-plan-{uuid.uuid4().hex}"
    tl = None
    try:
        tl = Timeline.open(project, timeline, client=client, outbox_path=outbox_path)
        result = tl.commit(edit, label=label, key=key)
    except _PlanUnchanged as done:
        return unchanged(done.plan, done.revision_id)
    except CommitOutcomeUnknown as exc:
        # The request was sent: it may have landed. Keep its record so the same key reconciles it.
        return _failure("outcome_unknown", (
            f"the plan write for shot {sid} was sent but its outcome is unknown: it may or may not have landed. "
            f"Re-run the same `timelines shots plan {verb}` command with `--idempotency-key {key}` to confirm."),
            {"shot": sid, "idempotency_key": key, "cause": str(exc)})
    except (ShotPlanError, TimelineEditError) as exc:
        # A plan write is recomputed from the head every time, so a saved retry of it is never
        # wanted: drop it, and tell the user to run the same command again.
        dropped = _drop_saved_edits(tl, getattr(exc, "pending_id", None), verb)
        again = f"Nothing was committed; run the same `timelines shots plan {verb}` command again."
        if isinstance(exc, _ShotGone):
            return _failure("conflict", f"{exc}. {again}", {"shot": sid, "dropped_saved_edits": dropped})
        if isinstance(exc, ShotPlanError):
            return _failure("validation_error", f"shot {shot}: {exc}", {"shot": sid})
        if isinstance(exc, CommitConflict):
            return _failure("conflict", f"timeline {timeline!r} changed while the plan for shot {sid} was being "
                            f"written. {again}", {"shot": sid, "dropped_saved_edits": dropped})
        headline = getattr(exc, "headline", None) or str(exc)
        return _failure("commit_failed", f"{str(headline).rstrip('.')}. {again}",
                        {"shot": sid, "dropped_saved_edits": dropped})
    data = result.get("data") if isinstance(result, Mapping) else None
    revision = data.get("accepted_revision_id") if isinstance(data, Mapping) else None
    if allocated and not written:
        # A durable replay can acknowledge the original request without
        # executing its callback. Report the accepted plan, not an empty dict.
        if no_change:
            return unchanged(preview, (bundle.get("base_parent") or {}).get("revision_id"))
        from astrid.sdk.timeline.commit import bundle_from_document
        written = read_plan(bundle_from_document(data["canonical_document"])["shots"][sid])
    return DomainResult.success({"shot_id": sid, "revision_id": revision, "label": label,
                                 "idempotency_key": key, "plan": json.loads(json.dumps(written))})


def set_plans(client: Any, project: str, timeline: str, plans: Mapping[str, Mapping[str, Any]], *,
              message: str | None = None, idempotency_key: str | None = None, outbox_path: Any = None):
    """Merge plans for multiple shot names/ids and publish them in one timeline commit."""
    from astrid.sdk.contracts import DomainResult
    from astrid.sdk.timeline import Timeline, TimelineEditError
    from astrid.sdk.timeline.sync import CommitConflict, CommitOutcomeUnknown

    if not isinstance(plans, Mapping) or not plans:
        return _failure("validation_error", "--json-file must hold a nonempty object keyed by shot name or id", {})
    try:
        bundle = _open(client, project, timeline)
        resolved: dict[str, tuple[str, dict[str, Any], dict[str, Any]]] = {}
        for selector, patch in plans.items():
            sid = resolve_shot(bundle, str(selector))
            if sid in (entry[0] for entry in resolved.values()):
                raise ShotPlanError(f"shot {selector!r} is listed more than once")
            if not isinstance(patch, Mapping):
                raise ShotPlanError(f"plan for shot {selector!r} must be a JSON object")
            canonical = canonical_plan_media(client, project, patch)
            current = read_plan(bundle["shots"][sid])
            plan = merge_plan(current, canonical)
            _approval_updates(bundle["shots"][sid], plan, explicit=canonical.get("status") == "approved")
            resolved[str(selector)] = (sid, canonical, plan)
    except ShotPlanError as exc:
        return _failure("validation_error", str(exc), {})
    if all(plan == read_plan(bundle["shots"][sid]) and
           not _approval_updates(bundle["shots"][sid], plan, explicit=patch.get("status") == "approved")
           for sid, patch, plan in resolved.values()):
        return DomainResult.success({"revision_id": (bundle.get("base_parent") or {}).get("revision_id"),
                                     "unchanged": True,
                                     "plans": {selector: plan for selector, (_, _, plan) in resolved.items()}})

    final: dict[str, dict[str, Any]] = {}

    def edit(t: Any) -> None:
        final.clear()
        for selector, (sid, patch, _) in resolved.items():
            if sid not in (t.bundle.get("shots") or {}):
                raise _ShotGone(f"shot {sid} is no longer on timeline {timeline!r}")
            payload = t.bundle["shots"][sid].setdefault("payload", {})
            metadata = payload.get("metadata")
            if not isinstance(metadata, dict):
                metadata = payload["metadata"] = {}
            plan = merge_plan(metadata.get(PLAN_KEY), patch)
            for clip, status in _approval_updates(t.bundle["shots"][sid], plan,
                                                  explicit=patch.get("status") == "approved"):
                clip["status"] = status
            metadata[PLAN_KEY] = plan
            final[selector] = plan

    label = message or f"Plan {len(resolved)} shots"
    key = idempotency_key or f"shot-plans-{uuid.uuid4().hex}"
    tl = None
    try:
        tl = Timeline.open(project, timeline, client=client, outbox_path=outbox_path)
        result = tl.commit(edit, label=label, key=key)
    except CommitOutcomeUnknown as exc:
        return _failure("outcome_unknown", f"the plan write was sent but its outcome is unknown; re-run with `--idempotency-key {key}` to confirm",
                        {"idempotency_key": key, "cause": str(exc)})
    except (ShotPlanError, TimelineEditError, CommitConflict) as exc:
        dropped = _drop_saved_edits(tl, getattr(exc, "pending_id", None), "set")
        code = "conflict" if isinstance(exc, (CommitConflict, _ShotGone)) else "validation_error" if isinstance(exc, ShotPlanError) else "commit_failed"
        return _failure(code, f"{exc}. Nothing was committed; run the same plan set command again.",
                        {"dropped_saved_edits": dropped})
    data = result.get("data") if isinstance(result, Mapping) else None
    revision = data.get("accepted_revision_id") if isinstance(data, Mapping) else None
    return DomainResult.success({"revision_id": revision, "label": label, "idempotency_key": key,
                                 "plans": json.loads(json.dumps(final))})
