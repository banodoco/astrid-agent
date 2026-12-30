"""Final, provider-side validation for a timeline authoring candidate.

Commands are allowed to leave a working copy in a temporarily incomplete state.
This module is deliberately called once, after the command batch has finished,
so only a candidate that can be published is checked here.
"""
from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from fractions import Fraction
from typing import Any, NoReturn, cast

from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.exceptions import Unresolvable

from astrid.core.timeline.authoring_bundle import AuthoringBundleError, _authoring_shot_id
from astrid.core.timeline.parent_registry import ParentRegistryError, effective_parent_registry
from astrid.sdk.timeline._command_state import equal
from astrid.sdk.timeline.compiler import TimingCompileError
from astrid.sdk.timeline.units import _time_fraction


class FinalCandidateError(AuthoringBundleError):
    """The complete candidate cannot be safely published."""


def _fail(path: str, message: str) -> NoReturn:
    raise FinalCandidateError(f"{path}: {message}")


def _validation_number(value: Any, path: str, *, positive: bool = False) -> Fraction:
    if isinstance(value, bool) or not isinstance(value, (int, float, Fraction)):
        _fail(path, "must be a finite number")
    try:
        result = _time_fraction(value, path)
    except (ArithmeticError, TypeError, ValueError) as exc:
        _fail(path, "must be a finite number")
        raise AssertionError from exc
    try:
        finite = math.isfinite(float(result))
    except OverflowError:
        finite = False
    if not finite:
        _fail(path, "must be finite")
    if positive and result <= 0:
        _fail(path, "must be positive")
    return result


def _fps(value: Any, path: str) -> Fraction:
    if isinstance(value, Mapping):
        if set(value) != {"numerator", "denominator"}:
            _fail(path, "rational fps requires numerator and denominator")
        numerator, denominator = value["numerator"], value["denominator"]
    else:
        return _validation_number(value, path, positive=True)
    if (isinstance(numerator, bool) or isinstance(denominator, bool)
            or not isinstance(numerator, int) or not isinstance(denominator, int)):
        _fail(path, "rational fps requires integer numerator/denominator")
    if numerator <= 0 or denominator <= 0:
        _fail(path, "fps rational must be positive")
    return Fraction(numerator, denominator)


def _fps_values(bundle: Mapping[str, Any]) -> list[tuple[str, Fraction]]:
    values: list[tuple[str, Fraction]] = []
    parent_value: Any = bundle.get("parent")
    if not isinstance(parent_value, Mapping):
        _fail("candidate.parent", "must be an object")
    parent: Mapping[str, Any] = parent_value
    config_value: Any = parent.get("config")
    if not isinstance(config_value, Mapping):
        _fail("candidate.parent.config", "must be an object")
    config: Mapping[str, Any] = config_value

    output = config.get("output")
    if isinstance(output, Mapping) and "fps" in output:
        values.append(("candidate.parent.config.output.fps", _fps(output["fps"], "candidate.parent.config.output.fps")))
    for shot_id, shot in (bundle.get("shots") or {}).items():
        if not isinstance(shot, Mapping):
            _fail(f"candidate.shots[{shot_id!r}]", "must be an object")
        internal = shot.get("internal_timeline")
        if not isinstance(internal, Mapping):
            _fail(f"candidate.shots[{shot_id!r}].internal_timeline", "must be an object")
        child_output = internal.get("output")
        if isinstance(child_output, Mapping) and "fps" in child_output:
            values.append((f"candidate.shots[{shot_id!r}].internal_timeline.output.fps",
                           _fps(child_output["fps"], f"candidate.shots[{shot_id!r}].internal_timeline.output.fps")))
    return values


def _typed_fps_paths(bundle: Mapping[str, Any]) -> set[str]:
    """Return the authored locations governed by the strict FPS policy."""
    paths: set[str] = set()
    parent = bundle.get("parent")
    config = parent.get("config") if isinstance(parent, Mapping) else None
    output = config.get("output") if isinstance(config, Mapping) else None
    if isinstance(output, Mapping) and "fps" in output:
        paths.add("parent.config.output.fps")
    for shot_id, shot in (bundle.get("shots") or {}).items():
        internal = shot.get("internal_timeline") if isinstance(shot, Mapping) else None
        child_output = internal.get("output") if isinstance(internal, Mapping) else None
        if isinstance(child_output, Mapping) and "fps" in child_output:
            paths.add(f"shots[{shot_id!r}].internal_timeline.output.fps")
    return paths


_PHYSICAL_SHOT_FIELDS = (
    "shot_id", "revision_id", "content_digest", "internal_timeline_id",
    "internal_timeline_revision_id", "internal_timeline_content_digest",
)


def _canonical_shot_sources(
    bundle: Mapping[str, Any],
) -> dict[tuple[str, ...], list[tuple[str, Mapping[str, Any], set[str]]]]:
    """Group canonical occurrence-local aliases by their exact physical source."""
    origins = bundle.get("source_mapping", {}).get("shots", {})
    placements = bundle.get("placements", [])
    source_counts: dict[str, int] = {}
    owners_by_id: dict[str, list[Mapping[str, Any]]] = {}
    for row in placements:
        local_id = row.get("shot_id")
        if not isinstance(local_id, str):
            continue
        origin = origins.get(local_id)
        physical = origin.get("shot_id") if isinstance(origin, Mapping) else None
        if isinstance(physical, str):
            source_counts[physical] = source_counts.get(physical, 0) + 1
        owners_by_id.setdefault(local_id, []).append(row)
    groups: dict[tuple[str, ...], list[tuple[str, Mapping[str, Any], list[Mapping[str, Any]]]]] = {}
    for local_id, shot in (bundle.get("shots") or {}).items():
        origin = origins.get(local_id)
        if not isinstance(shot, Mapping) or not isinstance(origin, Mapping):
            continue
        identity = tuple(origin.get(key) for key in _PHYSICAL_SHOT_FIELDS)
        if not all(isinstance(value, str) and value for value in identity):
            continue
        groups.setdefault(identity, []).append((local_id, shot, owners_by_id.get(local_id, [])))
    result = {}
    for identity, members in groups.items():
        aliases = []
        for local_id, shot, owners in members:
            if not owners or shot.get("shot_id") != local_id:
                break
            if any(not isinstance(row.get("occurrence_id"), str)
                   or local_id != _authoring_shot_id(
                       bundle["project_id"], bundle["timeline_id"], row["occurrence_id"],
                       identity[0], shared=source_counts[identity[0]] > 1)
                   for row in owners):
                break
            aliases.append((local_id, shot, {row["occurrence_id"] for row in owners}))
        else:
            result[identity] = aliases
    return result


def _canonical_fps_sources(bundle: Mapping[str, Any]) -> dict[tuple[str, ...], list[tuple[str, Any, set[str]]]]:
    """Identify typed declarations behind canonical, occurrence-local shot names."""
    result = {}
    for identity, aliases in _canonical_shot_sources(bundle).items():
        declarations = []
        for local_id, shot, owners in aliases:
            output = shot.get("internal_timeline", {}).get("output", {})
            if not isinstance(output, Mapping) or "fps" not in output:
                break
            declarations.append((local_id, output["fps"], owners))
        else:
            result[identity] = declarations
    return result


def _retained_shared_fps_paths(candidate: Mapping[str, Any], baseline: Mapping[str, Any]) -> set[str]:
    """Recognize the same physical typed slot across canonical alias expansion/collapse."""
    if any(candidate.get(key) != baseline.get(key) for key in ("project_id", "timeline_id")):
        return set()
    before = _canonical_fps_sources(baseline)
    after = _canonical_fps_sources(candidate)
    retained: set[str] = set()
    for identity in before.keys() & after.keys():
        old, new = before[identity], after[identity]
        # At least one existing occurrence must still own this exact source.
        # Aliases of one shared declaration are not separate physical clocks.
        if not (set().union(*(owners for _, _, owners in old))
                & set().union(*(owners for _, _, owners in new))):
            continue
        if all(equal(fps, old[0][1]) for _, fps, _ in old + new):
            retained.update(f"shots[{local_id!r}].internal_timeline.output.fps"
                            for local_id, _, _ in old)
    return retained


def _fps_basis(bundle: Mapping[str, Any]) -> str:
    """Fingerprint authored rates and their physical clock owners, not timing edits."""
    config = bundle["parent"]["config"]
    overrides = config.get("theme_overrides")
    visual = overrides.get("visual") if isinstance(overrides, Mapping) else None
    canvas_value = visual.get("canvas") if isinstance(visual, Mapping) else None
    canvas = canvas_value if isinstance(canvas_value, Mapping) else {}
    source = bundle.get("source_mapping") or {}
    source_shots = source.get("shots") or {}
    shots = {}
    for shot_id, shot in (bundle.get("shots") or {}).items():
        owner = source_shots.get(shot_id) or {}
        output = shot["internal_timeline"].get("output") or {}
        shots[shot_id] = {
            "shot_id": shot.get("shot_id"),
            "owner": {key: owner.get(key) for key in (
                "shot_id", "revision_id", "internal_timeline_id", "internal_timeline_revision_id")},
            "fps": {key: output[key] for key in ("fps",) if key in output},
        }
    return json.dumps({
        "project_id": bundle.get("project_id"), "timeline_id": bundle.get("timeline_id"),
        "parent": bundle.get("base_parent"),
        "output": {key: config.get("output", {})[key] for key in ("fps",)
                   if key in (config.get("output") or {})},
        "canvas": {key: canvas[key] for key in ("fps",) if key in canvas},
        "shots": shots,
        "owners": {row["occurrence_id"]: row.get("shot_id") for row in bundle.get("placements", [])},
    }, sort_keys=True, allow_nan=False)


def _authenticated_initialization_fps_removals(
    candidate: Mapping[str, Any], baseline: Mapping[str, Any] | None,
    restoration_records: Sequence[Mapping[str, Any]], inverse_records: Sequence[Mapping[str, Any]],
) -> set[str]:
    """Allow exact authenticated inverse of initialization or package canvas materialization."""
    allowed: set[str] = set()
    if baseline is None or not inverse_records or not restoration_records:
        return allowed
    parent = candidate.get("parent")
    config = parent.get("config") if isinstance(parent, Mapping) else None
    if isinstance(config, Mapping) and "output" in config:
        return allowed
    output_removed = any(
        record.get("command", {}).get("op") == "timeline.inverse"
        and any(write.get("ref") == "parent"
                and write.get("path") in (["config", "output"], ["config", "output", "fps"])
                and write.get("before", {}).get("state") == "present"
                and write.get("after") == {"state": "absent"}
                for write in record.get("writes", []))
        for record in restoration_records)
    if not output_removed:
        return allowed

    from ._step_undo import entry_records

    for entry in getattr(inverse_records, "entries", ()):
        selected = entry_records(inverse_records, entry)
        if not equal(selected, entry.get("records", {}).get("commands")):
            continue
        def introduced_output(record):
            op = record.get('command', {}).get('op')
            for write in record.get('writes', []):
                after = write.get('after', {})
                if not (write.get('ref') == 'parent' and write.get('path') == ['config', 'output']
                        and write.get('before') == {'state': 'absent'} and after.get('state') == 'present'
                        and isinstance(after.get('value'), Mapping) and 'fps' in after['value']):
                    continue
                if op == 'timeline.init':
                    return True
                for dependency in record.get('dependencies', []):
                    pin = dependency.get('pin', {})
                    if (op in ('clip.set', 'track.set') and dependency.get('key') == 'placement.canvas.materialization'
                            and pin.get('ref') == 'parent' and pin.get('path') == ['config', 'output']
                            and equal(pin.get('after'), after['value'])
                            and equal(baseline.get('parent', {}).get('config', {}).get('output'), after['value'])
                            and equal(pin.get('authored_canvas'), baseline.get('parent', {}).get('config', {})
                                      .get('theme_overrides', {}).get('visual', {}).get('canvas'))
                            and any(w.get('ref') == 'parent' and w.get('path') == ['config', 'output']
                                    and equal(w.get('before'), after) and w.get('after') == {'state': 'absent'}
                                    for inverse in restoration_records for w in inverse.get('writes', []))):
                        return True
            return False
        introduced = any(introduced_output(record) for record in selected)
        if not introduced:
            continue
        candidate_output = candidate.get("parent", {}).get("config", {}).get("output")
        if ("parent.config.output.fps" not in _typed_fps_paths(baseline)
                or candidate_output is not None):
            continue
        allowed.add("parent.config.output.fps")
        break
    return allowed


def _authenticated_config_fps_removals(
    candidate: Mapping[str, Any], baseline: Mapping[str, Any] | None,
    restoration_records: Sequence[Mapping[str, Any]], inverse_records: Sequence[Mapping[str, Any]],
) -> set[str]:
    """Allow the parent FPS to disappear with the exact authenticated write it inverted.

    An authenticated record may replace the whole parent config, introducing
    ``output.fps`` with it (``timeline.duplicate`` copies the source config that
    way). Its exact inverse restores the value that preceded that write, so the
    declaration leaves by authenticated restoration rather than by a silent edit.
    """
    allowed: set[str] = set()
    if baseline is None or not inverse_records or not restoration_records:
        return allowed
    parent = candidate.get("parent")
    config = parent.get("config") if isinstance(parent, Mapping) else None
    if not isinstance(config, Mapping) or "output" in config:
        return allowed
    if "parent.config.output.fps" not in _typed_fps_paths(baseline):
        return allowed

    def declares_fps(value: Any) -> bool:
        output = value.get("output") if isinstance(value, Mapping) else None
        return isinstance(output, Mapping) and "fps" in output

    restorations = [write for record in restoration_records
                    if record.get("command", {}).get("op") == "timeline.inverse"
                    for write in record.get("writes", [])
                    if write.get("ref") == "parent" and write.get("path") == ["config"]]
    for record in inverse_records:
        for write in record.get("writes", []):
            before, after = write.get("before"), write.get("after")
            if not (write.get("ref") == "parent" and write.get("path") == ["config"]
                    and isinstance(before, Mapping) and before.get("state") == "present"
                    and isinstance(after, Mapping) and after.get("state") == "present"
                    and declares_fps(after.get("value"))
                    and not declares_fps(before.get("value"))):
                continue
            if any(restored.get("before") == after and restored.get("after") == before
                   and equal(restored.get("after", {}).get("value"), config)
                   for restored in restorations):
                allowed.add("parent.config.output.fps")
                return allowed
    return allowed


def _authenticated_deleted_shot_fps_removals(
    candidate: Mapping[str, Any], baseline: Mapping[str, Any] | None,
    restoration_records: Sequence[Mapping[str, Any]], inverse_records: Sequence[Mapping[str, Any]],
) -> set[str]:
    """Allow FPS to disappear with the exact shot root created by that history."""
    allowed: set[str] = set()
    if baseline is None or not inverse_records or not restoration_records:
        return allowed
    before_shots = baseline.get("shots")
    after_shots = candidate.get("shots")
    if not isinstance(before_shots, Mapping) or not isinstance(after_shots, Mapping):
        return allowed
    births = set()
    for source_record in inverse_records:
        for fact in source_record.get("created", []):
            ref = fact.get("ref") if isinstance(fact, Mapping) else None
            if not isinstance(ref, str) or not ref.startswith("shot:"):
                continue
            for write in source_record.get("writes", []):
                value = write.get("after", {}).get("value", {})
                internal = value.get("internal_timeline") if isinstance(value, Mapping) else None
                output = internal.get("output") if isinstance(internal, Mapping) else None
                if (write.get("ref") == ref and write.get("path") == []
                        and write.get("before") == {"state": "absent"}
                        and write.get("after", {}).get("state") == "present"
                        and isinstance(output, Mapping) and "fps" in output):
                    births.add(ref)
    deletions = {
        write["ref"] for record in restoration_records
        if record.get("command", {}).get("op") == "timeline.inverse"
        for write in record.get("writes", [])
        if write.get("ref", "").startswith("shot:") and write.get("path") == []
        and write.get("before", {}).get("state") == "present"
        and write.get("after") == {"state": "absent"}
    }
    for ref in births & deletions:
        shot_id = ref.removeprefix("shot:")
        fps_path = f"shots[{shot_id!r}].internal_timeline.output.fps"
        if fps_path in _typed_fps_paths(baseline) and shot_id not in after_shots:
            allowed.add(fps_path)
    return allowed


def _validate_fps(
    candidate: Mapping[str, Any], baseline: Mapping[str, Any] | None,
    restoration_records: Sequence[Mapping[str, Any]] = (),
    inverse_records: Sequence[Mapping[str, Any]] = (),
) -> None:
    values = _fps_values(candidate)
    # New declarations (including pristine initialization) still pass value and
    # parity validation; every previously authored typed location must survive.
    removed = (_authenticated_initialization_fps_removals(
        candidate, baseline, restoration_records, inverse_records)
        | _authenticated_config_fps_removals(
            candidate, baseline, restoration_records, inverse_records)
        | _authenticated_deleted_shot_fps_removals(
            candidate, baseline, restoration_records, inverse_records))
    if baseline is not None:
        missing = _typed_fps_paths(baseline) - (_typed_fps_paths(candidate) | removed)
        if missing and not missing <= _retained_shared_fps_paths(candidate, baseline):
            _fail("candidate", "all authored fps declarations must retain their typed locations")
    if not values or all(rate == values[0][1] for _, rate in values[1:]):
        return
    # D12 preserves an untouched legacy mismatch without equating its exact
    # fractions. New/changed declarations or clock owners must satisfy parity.
    if baseline is not None:
        try:
            if _fps_basis(candidate) == _fps_basis(baseline):
                return
        except (KeyError, TypeError, ValueError, AttributeError):
            pass
    _fail("candidate", "all authored fps values must be the same rational rate")


def _identity_rows(rows: Any, path: str, key: str) -> dict[str, Mapping[str, Any]]:
    if not isinstance(rows, list):
        _fail(path, "must be a list")
    result: dict[str, Mapping[str, Any]] = {}
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            _fail(f"{path}[{index}]", "must be an object")
        identity = row.get(key)
        if not isinstance(identity, str) or not identity:
            _fail(f"{path}[{index}].{key}", "must be a non-empty string")
        if identity in result:
            _fail(path, f"duplicate {key} {identity!r}")
        result[identity] = row
    return result


def _clip_duration(clip: Mapping[str, Any], path: str) -> tuple[Fraction, Fraction]:
    at = clip.get("at")
    at_ms = clip.get("at_ms")
    if at is not None and at_ms is not None and _validation_number(at, f"{path}.at") != _validation_number(at_ms, f"{path}.at_ms") / 1000:
        _fail(path, "at and at_ms timing codecs disagree")
    if at is None and at_ms is not None:
        at = _validation_number(at_ms, f"{path}.at_ms") / 1000
    if at is None:
        _fail(path, "requires an authored start")
    start = _validation_number(at, f"{path}.at")
    if start < 0:
        _fail(f"{path}.at", "must not be negative")
    speed = _validation_number(1 if clip.get("speed") is None else clip["speed"], f"{path}.speed", positive=True)
    source_start = _validation_number(0 if clip.get("from") is None else clip["from"], f"{path}.from")
    if source_start < 0:
        _fail(f"{path}.from", "must not be negative")
    source_to = clip.get("to")
    if source_to is not None:
        source_end = _validation_number(source_to, f"{path}.to")
        if source_end <= source_start:
            _fail(path, "source interval must be half-open and non-empty")
    hold = clip.get("hold")
    if hold is not None:
        source_length = _validation_number(hold, f"{path}.hold", positive=True)
    else:
        if source_to is None:
            duration = clip.get("duration")
            if duration is None:
                _fail(path, "requires hold or a complete source interval")
            source_length = _validation_number(duration, f"{path}.duration", positive=True)
        else:
            source_length = source_end - source_start
    if source_length <= 0:
        _fail(path, "duration must be positive")
    return start, source_length / speed


def _asset_duration(asset: Mapping[str, Any]) -> Fraction | None:
    for key, scale in (("duration", 1), ("duration_seconds", 1), ("duration_ms", 1000)):
        value = asset.get(key)
        if value is not None:
            return _validation_number(value, f"asset.{key}") / scale
    return None


def _canonical(value: Any) -> Any:
    """Numbers compare by value (2 equals 2.0), so a re-serialised clip is not a changed one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        if isinstance(value, Mapping):
            return {key: _canonical(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [_canonical(item) for item in value]
        return value
    return float(value)


def _same_fields(current: Mapping[str, Any], previous: Mapping[str, Any] | None,
                 fields: Sequence[str]) -> bool:
    if previous is None:
        return False
    return json.dumps(_canonical({key: current[key] for key in fields if key in current}), sort_keys=True) == json.dumps(
        _canonical({key: previous[key] for key in fields if key in previous}), sort_keys=True)


def _retained_sameness(
    clip: Mapping[str, Any], prior: Mapping[str, Any] | None, *,
    assets: Mapping[str, Any], baseline_assets: Mapping[str, Any], path: str,
) -> tuple[Fraction, Fraction, Fraction] | None:
    """Return ``(current_start, prior_start, duration)`` when every authored input but the start is retained.

    Duration, source window, speed, asset selection, registry entry, and every
    other authored clip input remain fixed. Only ``at``/``at_ms`` may differ.
    """
    if prior is None:
        return None
    current_without_start = {key: value for key, value in clip.items()
                             if key not in ("at", "at_ms")}
    prior_without_start = {key: value for key, value in prior.items()
                           if key not in ("at", "at_ms")}
    if not equal(current_without_start, prior_without_start):
        return None
    selector_fields = ("asset", "asset_id")
    current_selector = {key: clip[key] for key in selector_fields if key in clip}
    prior_selector = {key: prior[key] for key in selector_fields if key in prior}
    if not equal(current_selector, prior_selector):
        return None
    asset_key = clip.get("asset", clip.get("asset_id"))
    if asset_key is not None:
        if not isinstance(asset_key, str) or not isinstance(baseline_assets, Mapping):
            return None
        current_entry = assets.get(asset_key)
        prior_entry = baseline_assets.get(asset_key)
        if (not isinstance(current_entry, Mapping) or not isinstance(prior_entry, Mapping)
                or not equal(current_entry, prior_entry)):
            return None
    try:
        current_start, current_duration = _clip_duration(clip, path)
        prior_start, prior_duration = _clip_duration(prior, path)
    except FinalCandidateError:
        return None
    if current_duration != prior_duration:
        return None
    return current_start, prior_start, current_duration


def _retained_overrun_does_not_worsen(
    clip: Mapping[str, Any], prior: Mapping[str, Any] | None, *,
    bound: Fraction | None, baseline_bound: Fraction | None,
    assets: Mapping[str, Any], baseline_assets: Mapping[str, Any], path: str,
) -> bool:
    """Allow a legacy child overrun to survive a pure start shift unchanged.

    Duration, source window, speed, asset selection, registry entry, and every
    other authored clip input remain fixed. Only ``at``/``at_ms`` may move,
    and exact rational overrun may not increase.
    """
    if bound is None or baseline_bound is None:
        return False
    sameness = _retained_sameness(
        clip, prior, assets=assets, baseline_assets=baseline_assets, path=path)
    if sameness is None:
        return False
    current_start, prior_start, duration = sameness
    previous_overrun = max(Fraction(0), prior_start + duration - baseline_bound)
    current_overrun = max(Fraction(0), current_start + duration - bound)
    return current_overrun <= previous_overrun


def _retained_window_cut(
    clip: Mapping[str, Any], prior: Mapping[str, Any] | None, *,
    bound: Fraction | None, baseline_bound: Fraction | None,
    assets: Mapping[str, Any], baseline_assets: Mapping[str, Any], path: str,
) -> bool:
    """Allow an occurrence-window cut over a clip retained exactly, start included.

    A placement-window change is not a child edit when the clip passes every
    sameness test above with an unchanged start. The projections already
    trim or drop the retained clip at the new bound, so a window ending at
    or before its start is accepted like one ending inside it.
    """
    if bound is None or baseline_bound is None:
        return False
    sameness = _retained_sameness(
        clip, prior, assets=assets, baseline_assets=baseline_assets, path=path)
    return sameness is not None and sameness[0] == sameness[1]


def _validate_clip_list(
    clips: Any,
    *,
    path: str,
    tracks: Mapping[str, Mapping[str, Any]],
    registry: Mapping[str, Any],
    bound: Fraction | None = None,
    baseline: Mapping[str, Any] | None = None,
    baseline_bound: Fraction | None = None,
) -> dict[str, Mapping[str, Any]]:
    if not isinstance(registry, Mapping):
        _fail(f"{path.rsplit('.', 1)[0]}.registry", "must be an object")
    by_id = _identity_rows(clips, path, "id")
    assets = registry.get("assets", {})
    if not isinstance(assets, Mapping):
        _fail(f"{path.rsplit('.', 1)[0]}.registry.assets", "must be an object")
    before = {row["id"]: row for row in baseline.get("clips", [])} if baseline else {}
    before_tracks = {row["id"] for row in baseline.get("tracks", [])} if baseline else set()
    before_assets = baseline.get("registry", {}).get("assets", {}) if baseline else {}
    for clip_id, clip in by_id.items():
        clip_path = f"{path}[{clip_id!r}]"
        prior = before.get(clip_id)
        track = clip.get("track")
        if not isinstance(track, str) or track not in tracks:
            if not (isinstance(track, str) and _same_fields(clip, prior, ("track",))
                    and track not in before_tracks):
                _fail(f"{clip_path}.track", "must reference an existing track")
        timing_changed = not _same_fields(
            clip, prior, ("at", "at_ms", "from", "to", "hold", "duration", "speed"))
        # D12a checks the interval of a clip the candidate added or changed, or of any clip when its
        # occurrence bound changes. A retained overrun must pass the provenance check below. On a
        # bound change alone, a clip retained exactly (timing and start unchanged) is a window cut,
        # not a child edit, so the half-open check is skipped for it.
        bound_changed = bound != baseline_bound
        if timing_changed or bound_changed:
            start, duration = _clip_duration(clip, clip_path)
            if bound is not None and start + duration > bound:
                if not _retained_overrun_does_not_worsen(
                        clip, prior, bound=bound, baseline_bound=baseline_bound,
                        assets=assets, baseline_assets=before_assets, path=clip_path) and not (
                        bound_changed and not timing_changed and _retained_window_cut(
                            clip, prior, bound=bound, baseline_bound=baseline_bound,
                            assets=assets, baseline_assets=before_assets, path=clip_path)):
                    _fail(clip_path, "timeline interval must fit the occurrence's half-open bounds")
        asset_key = clip.get("asset", clip.get("asset_id"))
        if asset_key is not None:
            if asset_key not in assets or not isinstance(assets[asset_key], Mapping):
                if (_same_fields(clip, prior, ("asset", "asset_id"))
                        and asset_key not in before_assets):
                    continue
                _fail(f"{clip_path}.asset", f"unknown asset {asset_key!r}")
            if (_same_fields(clip, prior, ("asset", "asset_id", "from", "to", "hold", "duration", "speed"))
                    and _same_fields(assets[asset_key], before_assets.get(asset_key),
                                     ("media_id", "object_id", "type", "duration", "duration_seconds", "duration_ms"))):
                continue
            _, duration = _clip_duration(clip, clip_path)
            source_start = _validation_number(0 if clip.get("from") is None else clip["from"], f"{clip_path}.from")
            source_duration = _asset_duration(assets[asset_key])
            # The authored source window is independent of an image's hold.
            source_end = (_validation_number(clip["to"], f"{clip_path}.to") if clip.get("to") is not None
                          else source_start + duration * _validation_number(
                              1 if clip.get("speed") is None else clip["speed"], f"{clip_path}.speed", positive=True))
            if source_duration is not None and source_end > source_duration:
                _fail(clip_path, "source interval exceeds the retained asset bounds")
    return by_id


def _parent_clips(parent: Mapping[str, Any]) -> list[Any]:
    config = parent.get("config", {})
    rows = [(scope["clips"], path) for scope, path in (
        (parent, "candidate.parent.clips"), (config, "candidate.parent.config.clips"))
        if "clips" in scope]
    lists = [value for value, _ in rows if isinstance(value, list)]
    for value, path in rows:
        if not isinstance(value, list) and not (value is None and lists):
            _fail(path, "must be a list")
    return lists[0] if lists else []


def _baseline_clips(bundle: Mapping[str, Any]) -> dict[tuple[str, str], Mapping[str, Any]]:
    result: dict[tuple[str, str], Mapping[str, Any]] = {}
    parent = bundle.get("parent") or {}
    for clip in _parent_clips(parent) if isinstance(parent, Mapping) else []:
        if isinstance(clip, Mapping) and isinstance(clip.get("id"), str):
            result[("parent", clip["id"])] = clip
    for shot_id, shot in (bundle.get("shots") or {}).items():
        if isinstance(shot, Mapping):
            for clip in (shot.get("internal_timeline") or {}).get("clips", []):
                if isinstance(clip, Mapping) and isinstance(clip.get("id"), str):
                    result[(str(shot_id), clip["id"])] = clip
    return result


def _timing_parent_view(bundle: Mapping[str, Any]) -> Mapping[str, Any]:
    from astrid.sdk.timeline._doc_patch import null_clip_mirror

    parent = bundle["parent"]
    config = parent.get("config")
    timing_config = config
    open_canvas = False
    if isinstance(config, Mapping):
        overrides = config.get("theme_overrides")
        visual = overrides.get("visual") if isinstance(overrides, Mapping) else None
        if isinstance(overrides, Mapping) and isinstance(visual, Mapping) and "canvas" in visual:
            open_canvas = True
            canvas = visual["canvas"]
            if not isinstance(canvas, Mapping) or "fps" not in canvas:
                timing_canvas = dict(canvas) if isinstance(canvas, Mapping) else {}
                timing_canvas["fps"] = None
                timing_visual = {**visual, "canvas": timing_canvas}
                timing_overrides = dict(overrides)
                timing_overrides["visual"] = timing_visual
                timing_config = {**config, "theme_overrides": timing_overrides}
    if not null_clip_mirror(parent) and not open_canvas:
        return bundle
    clips = _parent_clips(parent)
    # The timing kernel consumes one list. Adapt its detached input, never the
    # canonical payload, source images or authenticated restoration records.
    source = bundle.get("source_mapping")
    timing_source = ({**source, "_timing_open_canvas": open_canvas}
                     if isinstance(source, Mapping) else source)
    return {**bundle, "source_mapping": timing_source, "parent": {**parent, "clips": clips,
            "config": {**timing_config, "clips": clips}}}


def _is_shipped_stock_definition(item: Any) -> bool:
    """Return whether *item* ships with Astrid under ``loader.packs_root()``.

    The default registry also covers machine-local roots (the personal
    collection, ``astrid/packs/local``, managed sources and
    ``ASTRID_PACKS_PATH``).  A definition found only through one of those
    roots proves nothing about a shipped pack, so the stock fallback must
    ignore it and leave the reference to its retained project-pack pin.
    """
    from pathlib import Path

    from astrid.core.pack.loader import packs_root

    root_value = getattr(item, "root", None)
    if root_value is None:
        return False
    try:
        stock_root = packs_root().resolve()
        local_root = (stock_root / "local").resolve()
        root = Path(root_value).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    if root == local_root or local_root in root.parents:
        return False
    return root == stock_root or stock_root in root.parents


def _stock_schema_for_selected(reference: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Resolve a stock (shipped-pack) element from the normal registry.

    Stock elements are never retained as project-pack pins, so no retained
    input can carry them.  A reference minted from the registry catalog
    still identifies exactly one shipped definition by pack, kind, id and
    revision; anything else (unknown revision, unreadable registry, a
    definition supplied only by a machine-local pack root, or several
    definitions with different schemas) resolves to no schema here and the
    caller refuses with its retained-schema message.
    """
    from astrid.core.element.registry import lookup_default_registry
    from astrid.core.pack import ELEMENT_KIND_REGISTRY

    try:
        plural = ELEMENT_KIND_REGISTRY.normalize(str(reference.get("kind", "")))
    except ValueError:
        return None

    def find(registry):
        return [item for item in registry.list(kind=plural, include_shadowed=True)
                if item.id == reference.get("id")
                and (item.metadata.get("pack_id") or item.source.removeprefix("pack:"))
                == reference.get("packId")]

    try:
        candidates, _registry = lookup_default_registry(find)
    except Exception:  # noqa: BLE001 - an unreadable registry cannot prove a stock schema
        return None
    candidates = [item for item in candidates if _is_shipped_stock_definition(item)]
    if not candidates:
        return None
    from astrid.core.element.catalog import _element_revision

    revision = reference.get("revision")
    matched = [item for item in candidates
               if revision in (_element_revision(item), item.metadata.get("render_revision"))]
    if not matched:
        return None
    schemas = [item.schema for item in matched]
    if any(not isinstance(schema, Mapping) for schema in schemas):
        return None
    if any(schema != schemas[0] for schema in schemas[1:]):
        _fail("elementRef", "selected project element has ambiguous retained declarations")
    return schemas[0]


def _schema_for_selected(
    clip: Mapping[str, Any], *, schema_inputs: Sequence[Any], realm_id: str | None, project: str,
    required: bool = True, identity_only: bool = False,
    snapshot_loader: Any = None,
) -> Mapping[str, Any] | None:
    reference = clip.get("elementRef") or clip.get("element_ref")
    if not isinstance(reference, Mapping) or not reference.get("packId"):
        return None
    # The retained closure may contain more than one admission for the same
    # pack owner.  Select the immutable element identity first; pack_id alone
    # is only a namespace and must never choose the declaration or pin.
    matches = []
    for item in schema_inputs:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            continue
        verified, objects = item
        if not isinstance(verified, Mapping) or not isinstance(objects, Mapping):
            continue
        document = verified.get("document")
        content = document.get("content") if isinstance(document, Mapping) else None
        if not isinstance(content, Mapping) or content.get("pack_id") != reference.get("packId"):
            continue
        admissions = content.get("admissions")
        if not isinstance(admissions, list):
            continue
        exact = [admission for admission in admissions
                 if isinstance(admission, Mapping) and all(
                     admission.get(key) == reference.get(key)
                     for key in ("id", "kind", "revision"))]
        if len(exact) == 1:
            matches.append((verified, objects, exact[0]))
    if not matches:
        if not required:
            return None
        stock_schema = _stock_schema_for_selected(reference)
        if stock_schema is not None:
            return stock_schema
        _fail("elementRef", "selected project element has no unique retained schema")
    from astrid.core.element.project_packs import admitted_element_snapshot_descriptor

    # A commit may retain several exact DocumentPins for equal immutable
    # element identities.  Only the pin whose portable object was consumed by
    # this candidate can qualify; other retained pins may intentionally have
    # no object in this provider invocation.
    declarations = []
    consumed = any(isinstance(admission.get('snapshot_object'), Mapping)
                   and admission['snapshot_object'].get('object_id') in objects
                   for _, objects, admission in matches)
    try:
        from runtime_protocol.errors import ConflictError, NotFoundError
        runtime_document_errors = (ConflictError, NotFoundError)
    except ImportError:
        runtime_document_errors = ()
    for verified, objects, admission in matches:
        admission_map = cast(Mapping[str, Any], admission)
        descriptor_ref = admission_map.get("snapshot_object")
        object_id = descriptor_ref.get("object_id") if isinstance(descriptor_ref, Mapping) else None
        snapshot = objects.get(object_id) if isinstance(object_id, str) else None
        if snapshot is None and not consumed and required and not identity_only and snapshot_loader is not None:
            try:
                snapshot = snapshot_loader(verified, objects, admission_map)
            except (KeyError, StopIteration, TypeError, ValueError, *runtime_document_errors):
                continue
        if snapshot is None:
            continue
        if not isinstance(realm_id, str) or not realm_id:
            _fail("elementRef", "selected project elements require retained schema authority")
        try:
            descriptor = admitted_element_snapshot_descriptor(
                realm_id, project, dict(reference), verified,
                snapshot,
            )
        except (KeyError, StopIteration, TypeError, ValueError) as exc:
            _fail("elementRef", f"retained element declaration is unavailable: {exc}")
        if isinstance(descriptor, Mapping):
            declarations.append(descriptor)
    if not declarations:
        # An element-only inverse can restore an authenticated retained
        # admission without consuming that revision's portable params schema.
        if not required or identity_only:
            return None
        _fail("elementRef", "retained element declaration is unavailable")
    schemas = [declaration.get("schema") for declaration in declarations]
    if any(schema != schemas[0] for schema in schemas[1:]):
        _fail("elementRef", "selected project element has ambiguous retained declarations")
    if not isinstance(schemas[0], Mapping):
        _fail("elementRef", "retained element schema is unavailable")
    return schemas[0]


def _text_reference_basis(bundle: Mapping[str, Any], shot_id: str, reference: Mapping[str, Any]) -> Any:
    shots = bundle.get("shots", {})
    owners = sorted(shots) if shot_id == "parent" else [shot_id]
    bindings: list[tuple[str, Mapping[str, Any]]] = []
    for owner in owners:
        rows = shots.get(owner, {}).get("payload", {}).get("text_bindings", [])
        if not isinstance(rows, list):
            _fail("text_bindings", "must be a list")
        bindings.extend((owner, row) for row in rows if isinstance(row, Mapping)
                        and row.get("binding_id") == reference["binding_id"])
    source = bundle.get("source_mapping", {})
    documents = [row for row in source.get("pinned_documents", [])
                 if row.get("pin", {}).get("document_id") == reference["anchor"]["document_id"]]
    return (bundle.get("project_id"), bundle.get("timeline_id"),
            {owner: source.get("shots", {}).get(owner) for owner in owners}, bindings, documents)


def _validate_element_reference(
    clip: Mapping[str, Any], *, path: str, baseline: Mapping[str, Any] | None,
    candidate: Mapping[str, Any], baseline_bundle: Mapping[str, Any] | None, shot_id: str,
) -> bool:
    """Retain historical text bindings without treating them as element selections."""
    from astrid.sdk.timeline.commands import _SCHEMA, _VALIDATOR

    references = {key: clip[key] for key in ("elementRef", "element_ref") if key in clip}
    if not references:
        return False
    text = False
    for key, reference in references.items():
        if isinstance(reference, Mapping) and reference.get("kind") == "text" and "binding_id" in reference:
            anchor = reference.get("anchor")
            if (set(reference) != {"kind", "binding_id", "anchor"}
                    or not isinstance(reference["binding_id"], str) or not reference["binding_id"].strip()
                    or not isinstance(anchor, Mapping) or set(anchor) != {"document_id", "word_id"}
                    or any(not isinstance(anchor[field], str) or not anchor[field].strip()
                           for field in ("document_id", "word_id"))):
                _fail(f"{path}.{key}", "invalid historical text binding reference")
            # This historical form has no immutable transcript pin with which
            # the native word-reference validator could authorize a new choice.
            # D12 permits only its exact retained declaration and source basis.
            from astrid.sdk.timeline.commit import _json

            previous = {name: baseline[name] for name in ("elementRef", "element_ref")
                        if baseline is not None and name in baseline}
            if (baseline is None or baseline_bundle is None
                    or _json(references) != _json(previous)
                    or clip.get("clipType") != baseline.get("clipType")
                    or _json(_text_reference_basis(candidate, shot_id, reference))
                    != _json(_text_reference_basis(baseline_bundle, shot_id, reference))):
                _fail(f"{path}.{key}", "historical text binding requires an unchanged declaration and source")
            text = True
        else:
            errors = list(_VALIDATOR.evolve(schema=_SCHEMA["$defs"]["ElementRef"]).iter_errors(reference))
            if errors:
                _fail(f"{path}.{key}", errors[0].message)
    if text and len(references) != 1:
        _fail(path, "historical text binding has ambiguous reference aliases")
    return text


def _validate_params(
    clip: Mapping[str, Any], *, path: str, baseline: Mapping[str, Any] | None,
    schema_inputs: Sequence[Any], realm_id: str | None, project: str,
    text_reference: bool = False,
    snapshot_loader: Any = None,
) -> None:
    params = clip.get("params", {})
    # Guarded inverse may restore this literal container after a PARAM write.
    if params is None:
        params = {}
    if not isinstance(params, Mapping):
        _fail(f"{path}.params", "must be an object")
    previous = baseline.get("params", {}) if isinstance(baseline, Mapping) else {}
    previous = previous if isinstance(previous, Mapping) else {}
    changed = {key: value for key, value in params.items()
               if key not in previous or not equal(previous[key], value)}
    element_ref = clip.get("elementRef") or clip.get("element_ref")
    element = (element_ref.get("id") if isinstance(element_ref, Mapping) and not text_reference
               else clip.get("clipType", "media"))
    if not isinstance(element, str):
        _fail(f"{path}.clipType", "must identify an element")
    selected = isinstance(element_ref, Mapping) and element_ref.get("packId")
    # Native creation retains opaque literals until a separate selection
    # supplies authority; preserve that existing command lifecycle.
    if selected and baseline is None:
        return
    if selected:
        previous_ref = (baseline.get("elementRef") or baseline.get("element_ref")) if baseline else None
        schema = _schema_for_selected(
            clip, schema_inputs=schema_inputs, realm_id=realm_id, project=project,
            required=bool(changed) or not equal(element_ref, previous_ref),
            identity_only=not changed, snapshot_loader=snapshot_loader)
        if schema is None:
            return
    else:
        from astrid.sdk.timeline_address import ElementSchemaUnavailable, element_schema

        try:
            schema = element_schema(element)
        except ElementSchemaUnavailable as exc:
            # Values carried unchanged from the baseline were admitted earlier; anything new
            # cannot be checked against an element no installed pack declares, so it is refused.
            if not params and not previous:
                return  # creating a clip with no params does not write element parameters
            if baseline is not None and equal(params, previous):
                return
            _fail(f"{path}.clipType", str(exc))
    properties = schema.get("properties", {}) if isinstance(schema, Mapping) else {}
    if not isinstance(properties, Mapping):
        properties = {}
    validator = Draft202012Validator(dict(schema), registry=Registry())
    # Sealed built-in manifests are normalized by element_schema under the
    # short ``additional`` key; retained project JSON Schemas use the standard
    # ``additionalProperties`` spelling.  Keep their policies separate.
    if selected:
        # Project declarations validate known fields only; unknown authored
        # values remain opaque by the retained-parameter compatibility rule.
        additional = True
    elif isinstance(schema, Mapping):
        additional = schema.get("additional", schema.get("additionalProperties", True))
    else:
        additional = True
    for key, value in params.items():
        if key in properties:
            try:
                errors = list(validator.evolve(schema=properties[key]).iter_errors(value))
            except Unresolvable as exc:
                _fail(f"{path}.params.{key}", f"parameter schema reference is unavailable: {exc}")
            if errors:
                _fail(f"{path}.params.{key}", errors[0].message)
        elif key in changed and key not in previous and additional is False:
            _fail(f"{path}.params.{key}", "is not declared by the retained element schema")


def _retained_shared_marker_sources(
    candidate: Mapping[str, Any], baseline: Mapping[str, Any],
) -> dict[str, Mapping[str, Any]]:
    """Find the raw prior child when a physical source gains or loses aliases."""
    before = _canonical_shot_sources(baseline)
    after = _canonical_shot_sources(candidate)
    retained = {}
    for identity in before.keys() & after.keys():
        old, new = before[identity], after[identity]
        if not (set().union(*(owners for _, _, owners in old))
                & set().union(*(owners for _, _, owners in new))):
            continue
        original = old[0][1].get("internal_timeline")
        if not isinstance(original, Mapping):
            continue
        # All baseline aliases of the physical revision must describe the same raw image.
        if all(_same_fields(shot, old[0][1], ("internal_timeline",)) for _, shot, _ in old):
            retained.update({local_id: original for local_id, _, _ in new})
    return retained


def _validate_legacy_placement_markers(
    config: Mapping[str, Any], previous: Mapping[str, Any], *, path: str,
) -> None:
    from astrid.core.timeline.track_appearance import (
        CLIP_PLACEMENT_VERSION,
        CLIP_PLACEMENT_VERSION_CURRENT,
        SCALE_APPLIES_TO_POSITIONED_CLIPS,
        is_legacy_clip_placement_version,
    )

    def rows_by_id(source: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
        rows = source.get("tracks")
        if not isinstance(rows, list):
            return {}
        return {row["id"]: row for row in rows
                if isinstance(row, Mapping) and isinstance(row.get("id"), str)}

    def track_app(row: Mapping[str, Any]) -> Mapping[str, Any]:
        app = row.get("app")
        return app if isinstance(app, Mapping) else {}

    old_tracks = rows_by_id(previous)
    for track_id, track in rows_by_id(config).items():
        old_track = old_tracks.get(track_id, {})
        app, old_app = track_app(track), track_app(old_track)
        marker = app.get(CLIP_PLACEMENT_VERSION)
        legacy_marker = is_legacy_clip_placement_version(marker)
        inherited = is_legacy_clip_placement_version(old_app.get(CLIP_PLACEMENT_VERSION))
        if (legacy_marker and inherited and _same_fields(track, old_track, ("fit", "scale"))
                and _same_fields(app, old_app, (SCALE_APPLIES_TO_POSITIONED_CLIPS,))):
            continue
        canonical = type(marker) is int and marker == CLIP_PLACEMENT_VERSION_CURRENT
        if legacy_marker or (inherited and not canonical):
            _fail(f"{path}[{track_id!r}].app.{CLIP_PLACEMENT_VERSION}", "is invalid for authored placement")


def validate_final_candidate(
    candidate: Mapping[str, Any], *,
    baseline: Mapping[str, Any] | None = None,
    schema_inputs: Sequence[Any] = (),
    realm_id: str | None = None,
    source_bundles: Sequence[Mapping[str, Any]] = (),
    restoration_records: Sequence[Mapping[str, Any]] = (),
    inverse_records: Sequence[Mapping[str, Any]] = (),
    authenticated_copy: bool = False,
    snapshot_loader: Any = None,
    before_canonical_reopen: Mapping[str, Any] | None = None,
) -> None:
    """Validate one complete candidate without changing it.

    A rule refuses only what the change introduces or touches: what ``baseline`` already
    had, unchanged, passes.
    ``authenticated_copy`` is for ``timeline.duplicate`` alone: its content is the
    Runtime-authenticated source closure, copied as it is, so nothing authored is
    re-judged by rules the source may already fail. Only its shape is checked.

    ``baseline`` distinguishes newly authored declarations from unchanged
    legacy declarations that must survive a round trip.  ``schema_inputs``
    are the exact retained Runtime captures collected for this commit; this
    helper never resolves a mutable project-pack source.
    ``source_bundles`` are authenticated history boundaries and restore closures,
    also used for immutable child reuse when a source is absent from the head.
    ``restoration_records`` are provider-executed guarded history writes; only
    their exact restored declarations may use those authenticated boundaries.
    ``before_canonical_reopen`` supplies the original parent basis when the
    provider reopens a shared physical closure under the new candidate head.
    """
    if not isinstance(candidate, Mapping):
        _fail("candidate", "must be an object")
    try:
        json.dumps(candidate, allow_nan=False)
    except (TypeError, ValueError) as exc:
        _fail("candidate", f"must be finite JSON: {exc}")
    if authenticated_copy:
        shots_in_copy = candidate.get("shots")
        for row in candidate.get("placements") or []:
            if not isinstance(shots_in_copy, Mapping) or row.get("shot_id") not in shots_in_copy:
                _fail(f"candidate.placements[{row.get('occurrence_id')!r}].shot_id", "references a missing shot")
        return
    _validate_fps(candidate, baseline, restoration_records, inverse_records)
    parent_value: Any = candidate.get("parent")
    if not isinstance(parent_value, Mapping):
        _fail("candidate.parent", "must be an object")
    parent: Mapping[str, Any] = parent_value
    config_value: Any = parent.get("config")
    if not isinstance(config_value, Mapping):
        _fail("candidate.parent.config", "must be an object")
    config: Mapping[str, Any] = config_value
    tracks = _identity_rows(config.get("tracks", []), "candidate.parent.config.tracks", "id")
    try:
        registry = effective_parent_registry(parent)
    except ParentRegistryError as exc:
        _fail("candidate.parent.registry", str(exc))
    if "registry" in parent and "registry" in config and not equal(parent["registry"], config["registry"]):
        _fail("candidate.parent.config.registry", "does not match parent.registry")
    baseline_parent = (baseline or {}).get("parent", {})
    if not _same_fields(candidate, baseline, ("project_id", "timeline_id", "base_parent")):
        baseline_parent = {}
    # Reopening shared sources derives a candidate parent pin. The provider's
    # pre-reopen bundle still contains the authenticated source pin.
    marker_parent = baseline_parent
    if (before_canonical_reopen is not None
            and _same_fields(candidate, before_canonical_reopen, ("project_id", "timeline_id"))
            and _same_fields(before_canonical_reopen, baseline, ("project_id", "timeline_id", "base_parent"))):
        marker_parent = (baseline or {}).get("parent", {})
    _validate_legacy_placement_markers(
        config, marker_parent.get("config", {}), path="candidate.parent.config.tracks",
    )
    # An explicit null mirror is legacy storage, never a newly authored list.
    for scope, previous, path in (
        (parent, baseline_parent, "candidate.parent.clips"),
        (config, baseline_parent.get("config", {}), "candidate.parent.config.clips"),
    ):
        if "clips" in scope and scope["clips"] is None and (
                "clips" not in previous or previous["clips"] is not None):
            _fail(path, "must be a list")
    clips = _validate_clip_list(
        _parent_clips(parent), path="candidate.parent.clips",
        tracks=tracks, registry=registry,
        baseline={"clips": _parent_clips(baseline_parent),
                  "tracks": baseline_parent.get("config", {}).get("tracks", []),
                  "registry": effective_parent_registry(baseline_parent)} if baseline_parent else None,
    )
    mirror = config.get("clips")
    if isinstance(mirror, list) and isinstance(parent.get("clips"), list) and not equal(mirror, parent["clips"]):
        _fail("candidate.parent.config.clips", "does not match parent.clips")

    placements = _identity_rows(candidate.get("placements", []), "candidate.placements", "occurrence_id")
    shots_value: Any = candidate.get("shots")
    if not isinstance(shots_value, Mapping):
        _fail("candidate.shots", "must be an object")
    shots: Mapping[str, Any] = shots_value
    # The commit provider opens both images through the same realm-bound Runtime port.
    marker_baseline = (baseline or {}) if _same_fields(candidate, baseline, ("project_id", "timeline_id")) else {}
    baseline_shots = marker_baseline.get("shots", {})
    baseline_sources = marker_baseline.get("source_mapping", {}).get("shots", {})
    candidate_sources = candidate.get("source_mapping", {}).get("shots", {})
    shared_marker_sources = None
    for shot_id, shot in shots.items():
        internal = shot.get("internal_timeline") if isinstance(shot, Mapping) else None
        if not isinstance(internal, Mapping):
            continue
        source = candidate_sources.get(shot_id)
        previous_source = baseline_sources.get(shot_id)
        if (isinstance(source, Mapping) and isinstance(previous_source, Mapping)
                and all(key in previous_source for key in _PHYSICAL_SHOT_FIELDS)
                and _same_fields(source, previous_source, _PHYSICAL_SHOT_FIELDS)):
            previous = baseline_shots.get(shot_id, {}).get("internal_timeline", {})
        elif marker_baseline:
            if shared_marker_sources is None:
                shared_marker_sources = _retained_shared_marker_sources(candidate, marker_baseline)
            previous = shared_marker_sources.get(shot_id, {})
        else:
            previous = {}
        path = f"candidate.shots[{shot_id!r}].internal_timeline.tracks"
        _validate_legacy_placement_markers(internal, previous, path=path)
    for occurrence_id, placement in placements.items():
        shot_id_value = placement.get("shot_id")
        if not isinstance(shot_id_value, str):
            _fail(f"candidate.placements[{occurrence_id!r}].shot_id", "must be a string")
        shot_id = cast(str, shot_id_value)
        if shot_id not in shots:
            _fail(f"candidate.placements[{occurrence_id!r}].shot_id", "references a missing shot")
        duration_ms = _validation_number(placement.get("duration_ms"), f"candidate.placements[{occurrence_id!r}].duration_ms", positive=True)
        if duration_ms.denominator != 1:
            _fail(f"candidate.placements[{occurrence_id!r}].duration_ms", "must be an integer")
        start_ms = (placement.get("placement") or {}).get("start_ms", placement.get("at_ms", 0))
        start = _validation_number(start_ms, f"candidate.placements[{occurrence_id!r}].placement.start_ms") / 1000
        if start < 0:
            _fail(f"candidate.placements[{occurrence_id!r}].placement.start_ms", "must not be negative")
        bound = duration_ms / 1000
        shot_value: Any = shots[shot_id]
        internal_value = shot_value.get("internal_timeline") if isinstance(shot_value, Mapping) else None
        if not isinstance(internal_value, Mapping):
            _fail(f"candidate.shots[{shot_id!r}].internal_timeline", "must be an object")
        child_config = cast(Mapping[str, Any], internal_value)
        child_tracks = _identity_rows(child_config.get("tracks", []), f"candidate.shots[{shot_id!r}].internal_timeline.tracks", "id")
        baseline_shot = ((baseline or {}).get("shots") or {}).get(shot_id, {})
        baseline_internal = baseline_shot.get("internal_timeline", {}) if isinstance(baseline_shot, Mapping) else {}
        source = candidate.get("source_mapping", {}).get("shots", {}).get(shot_id, {})
        previous_source = (baseline or {}).get("source_mapping", {}).get("shots", {}).get(shot_id)
        previous_placement = next((row for row in (baseline or {}).get("placements", [])
                                   if row.get("occurrence_id") == occurrence_id), None)
        # A new revision of the same shot and internal timeline is the ordinary edit: its clips are
        # judged against the previous revision. Revision ids are content addresses, so every edit of a
        # shot's internal timeline also gives the shot a new revision_id; only another shot or another
        # internal timeline is a different declaration, so nothing of the baseline carries over.
        if (not _same_fields(source, previous_source, ("shot_id", "internal_timeline_id"))
                or not _same_fields(placement, previous_placement, ("shot_id",))
                or not _same_fields(candidate, baseline, ("project_id", "timeline_id"))):
            baseline_internal = {}
        previous_bound = None
        if baseline_internal and isinstance(previous_placement, Mapping):
            try:
                previous_bound = _validation_number(
                    previous_placement.get("duration_ms"),
                    f"baseline.placements[{occurrence_id!r}].duration_ms", positive=True,
                ) / 1000
            except FinalCandidateError:
                previous_bound = None
        child_clips = _validate_clip_list(
            child_config.get("clips", []), path=f"candidate.shots[{shot_id!r}].internal_timeline.clips",
            tracks=child_tracks, registry=child_config.get("registry", {}), bound=bound,
            baseline=baseline_internal, baseline_bound=previous_bound,
        )
        before_child = _identity_rows(baseline_internal.get("clips", []), "baseline.clips", "id") if isinstance(baseline_internal, Mapping) and isinstance(baseline_internal.get("clips"), list) else {}
        for clip_id, clip in child_clips.items():
            clip_path = f"candidate.shots[{shot_id!r}].internal_timeline.clips[{clip_id!r}]"
            text_reference = _validate_element_reference(
                clip, path=clip_path, baseline=before_child.get(clip_id),
                candidate=candidate, baseline_bundle=baseline, shot_id=shot_id,
            )
            _validate_params(
                clip, path=clip_path, text_reference=text_reference,
                baseline=before_child.get(clip_id), schema_inputs=schema_inputs,
                realm_id=realm_id, project=str(candidate.get("project_id", "")),
                snapshot_loader=snapshot_loader,
            )
    for clip_id, clip in clips.items():
        prior = _baseline_clips(baseline or {}).get(("parent", clip_id))
        clip_path = f"candidate.parent.clips[{clip_id!r}]"
        text_reference = _validate_element_reference(
            clip, path=clip_path, baseline=prior, candidate=candidate,
            baseline_bundle=baseline, shot_id="parent",
        )
        _validate_params(
            clip, path=clip_path, baseline=prior, text_reference=text_reference,
            schema_inputs=schema_inputs, realm_id=realm_id, project=str(candidate.get("project_id", "")),
            snapshot_loader=snapshot_loader,
        )

    from astrid.sdk.timeline._commit_timing_validation import validate_candidate_timing

    try:
        view = _timing_parent_view(candidate)
        before = _timing_parent_view(baseline) if baseline else None
        if source_bundles:
            validate_candidate_timing(
                view, baseline=before, restoration_records=restoration_records,
                source_bundles=[_timing_parent_view(source) for source in source_bundles])
        else:
            validate_candidate_timing(view, baseline=before)
    except (TimingCompileError, KeyError, TypeError, ValueError) as exc:
        _fail("candidate.timing", str(exc))


__all__ = ["FinalCandidateError", "validate_final_candidate"]
