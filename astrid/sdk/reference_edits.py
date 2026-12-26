"""Edit shot reference strength using the public capability contract and the timeline outbox.

Only host preflight runs. A client chooses an offered provider, never the contribution digest,
the compiler's slots, or evidence of execution. A reset requires neither media nor a provider.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Mapping

from astrid.core.pack import capabilities
from astrid.core.pack.relationships import SHARED_CALLER_FIXTURE as OPERATION
from astrid.core.pack.relationships import SHARED_CALLER_SCHEMA
from astrid.sdk.contracts import DomainResult
from astrid.sdk.shot_plan import ShotPlanError, _drop_saved_edits, _failure, _open, validate_plan
from astrid.sdk.timeline import Timeline, TimelineEditError
from astrid.sdk.timeline._shot_commands import reference_plan_target
from astrid.sdk.timeline.sync import CommitConflict, CommitOutcomeUnknown

_COMPONENTS = ("image", "video", "audio", "soundtrack")
_COMMON = {"shot_occurrence", "input_id", "component", "operation", "version", "expected_revision", "request_id"}


class _Conflict(ShotPlanError):
    """The shot or admitted choice changed after a preview."""


class _Unavailable(ShotPlanError):
    """No managed host can admit a new choice. Existing intent is still readable."""


class _Unchanged(Exception):
    """The requested neutral state already holds."""


def _inventory():
    """Rebuild the public snapshot and read the managed group containing its host."""
    from astrid.core.extensions.registry import ExtensionRegistry
    from astrid.core.pack.transaction import read_group

    registry = ExtensionRegistry().load()
    roots = {point.path.parents[2].resolve() for point in registry.points()
             if point.owner == OPERATION.host and point.path is not None}
    if len(roots) != 1:
        raise _Unavailable("install or restore the reference host before choosing a provider")
    root, = roots
    group = read_group(root.parent)
    if (group.paths.get(OPERATION.host) != root or group.refresh_pending
            or OPERATION.host not in group.admissions):
        raise _Unavailable("the installed host is unavailable or refreshing, preview again")
    return {"registry": registry, "group": group}


def _query(occurrence, revision, input_id, component):
    if component not in _COMPONENTS or not isinstance(input_id, str) or not input_id.strip():
        raise ShotPlanError("choose a reference placement and a supported component")
    return {"host": OPERATION.host, "entry": OPERATION.entry, "operation": OPERATION.operation,
            "version": OPERATION.version, "shot_occurrence": occurrence, "expected_revision": revision,
            "input_id": input_id, "component": component}


def _row(plan, input_id):
    row = next((item for item in plan["inputs"] if item["input_id"] == input_id), None)
    if row is None or "media" not in row:
        raise ShotPlanError(f"{input_id!r} is missing or unresolved, select an imported reference")
    return row


def _has_soundtrack(client, project, digest):
    """Inspect only the digest-verified local source. MIME identifies video, not an audio stream."""
    from astrid.core.media import MediaProbeError, ffprobe_metadata_strict

    opened = client.media.open(project, digest, materialize=True)
    data = opened.data if opened.ok else None
    if not isinstance(data, Mapping) or data.get("content_identity") != digest or not data.get("local_path"):
        return False
    try:
        probe = ffprobe_metadata_strict(data["local_path"], local_only=True)
    except MediaProbeError:
        return False
    return probe.has_video_stream and probe.has_audio_stream


def _media_context(client, project, row, component, *, as_reference):
    # A guide is never rewritten into a reference behind the caller's back.
    if row.get("use") in ("motion", "layout") and (not as_reference or component not in ("video", "soundtrack")):
        raise ShotPlanError("guide is unchanged, explicitly choose --as-reference for a blockout video")
    if row.get("use") in ("source", "mask", "start", "end", "keyframe"):
        raise ShotPlanError("this input is not a soft reference")
    result = client.media.show(project, row["media"])
    data = result.data if result.ok else None
    if not isinstance(data, Mapping) or data.get("digest") != row["media"]:
        raise ShotPlanError(f"unresolved project media for {row['input_id']!r}")
    kind = str(data.get("media_type") or data.get("mime_type") or "").split("/")[0]
    if kind != ("video" if component == "soundtrack" else component):
        raise ShotPlanError(f"{row['input_id']!r} does not carry {component}")
    if component == "soundtrack" and not _has_soundtrack(client, project, row["media"]):
        raise ShotPlanError("the reference has no verified soundtrack")
    return {"input_id": row["input_id"], "component": component, "media": row["media"]}


def _offer(client, project, plan, query, inventory, *, as_reference):
    row = _row(plan, query["input_id"])
    item = _media_context(client, project, row, query["component"], as_reference=as_reference)
    shot = {"occurrence": query["shot_occurrence"], "revision": query["expected_revision"], "inputs": [item]}
    answer = capabilities.preflight(query, shot=shot, **inventory)
    group = inventory["group"]
    compatible = []
    for option in answer["choices"]:
        limits = (option["components"], answer["applicability"]["components"])
        if any(allowed and query["component"] not in allowed for allowed in limits):
            continue
        # A local contribution shadowing a managed provider must not borrow
        # its installed pack's admission under the same name.
        pack = option["pack"]
        if pack not in group.admissions or pack not in group.paths:
            continue
        records = inventory["registry"].contributions(option["point"], include_experimental=True)
        owners = [c for c in records if c.id == option["provider"] and c.digest == option["digest"]]
        if len(owners) == 1 and owners[0].path.parents[2].resolve() == group.paths[pack].resolve():
            compatible.append(option)
    if answer["status"] in (capabilities.OK, capabilities.CHOOSE):
        answer["choices"] = compatible
        answer["status"] = (capabilities.CHOOSE if len(compatible) > 1 else
                            capabilities.OK if compatible else capabilities.UNAVAILABLE)
    return answer, shot


def _recheck(client, project, plan, query, inventory, provider, *, selection=None, digest=None, as_reference=True):
    answer, shot = _offer(client, project, plan, query, inventory, as_reference=as_reference)
    if selection is not None and selection != answer["selection_revision"]:
        raise _Conflict("selection changed, preview again")
    matches = [item for item in answer["choices"] if item["provider"] == provider]
    if answer["status"] not in (capabilities.OK, capabilities.CHOOSE) or len(matches) != 1:
        raise ShotPlanError("choose one compatible admitted provider or restore the saved provider")
    if answer["schema"] != SHARED_CALLER_SCHEMA:
        raise ShotPlanError("the host's strength value contract is unavailable or incompatible")
    checked = capabilities.recheck_selection(
        {**query, "provider": provider, "selection_revision": answer["selection_revision"],
         "digest": digest or matches[0]["digest"]}, shot=shot, **inventory)
    if checked["status"] != capabilities.OK:
        raise _Conflict("the installed provider changed, preview again")
    return checked["binding"]


def preview_reference(client, project, timeline, occurrence, input_id, component, *,
                      expected_revision=None, as_reference=False):
    """Preview a shot revision, supported implementations and every value affected by a switch."""
    try:
        _, revision, plan = reference_plan_target(_open(client, project, timeline), occurrence)
        if expected_revision is not None and revision != expected_revision:
            raise _Conflict("shot changed, read the current revision")
        query = _query(occurrence, revision, input_id, component)
        saved = next(iter(plan.get("controls", [])), None)
        try:
            answer, _ = _offer(client, project, plan, query, _inventory(), as_reference=as_reference)
        except _Unavailable as exc:
            answer = {"status": capabilities.UNAVAILABLE, "choices": [], "selection_revision": "",
                      "remedies": [{"reason": str(exc), "fix": "restore the host or reset the reference"}]}
        if saved:
            pinned = saved["binding"]
            answer["choices"].sort(key=lambda row: (row["provider"], row["digest"]) !=
                                    (pinned["provider"], pinned["digest"]))
        return DomainResult.success({**answer, "query": query, "saved": saved})
    except _Conflict as exc:
        return _failure("conflict", str(exc))
    except (ValueError, OSError) as exc:
        return _failure("validation_error", str(exc))


def _validate_edit(edit, reset):
    required = _COMMON if reset else _COMMON | {"provider", "selection_revision", "value"}
    if not isinstance(edit, Mapping) or set(edit) != required:
        raise ShotPlanError(f"reference edit requires exactly {', '.join(sorted(required))}")
    for field in required - {"value", "version"}:
        if not isinstance(edit[field], str) or not edit[field].strip():
            raise ShotPlanError(f"reference edit needs a nonempty {field}")
    if (edit["operation"] != OPERATION.operation or type(edit["version"]) is not int
            or edit["version"] != OPERATION.version):
        raise ShotPlanError("unsupported operation or version")
    if not reset:
        value = edit["value"]
        if type(value) not in (int, float) or not 0 <= value <= 1 or not math.isfinite(value):
            raise ShotPlanError("strength must be a finite number from 0 to 1")
    return _query(edit["shot_occurrence"], edit["expected_revision"], edit["input_id"], edit["component"])


def _updated(client, project, plan, edit, query, *, reset, as_reference, replace_provider):
    target = edit["input_id"], edit["component"]
    _row(plan, target[0])
    saved = next(iter(plan.get("controls", [])), None)
    values = list(saved["values"]) if saved else []
    kept = [v for v in values if (v["input_id"], v["component"]) != target]
    binding = saved["binding"] if saved else None
    if not reset:
        inventory = _inventory()
        choice = _recheck(client, project, plan, query, inventory, edit["provider"],
                          selection=edit["selection_revision"], as_reference=as_reference)
        if binding and choice != binding:
            if not replace_provider:
                raise _Conflict("provider or pin changed, preview affected values and explicitly replace the provider")
            for value in kept:
                other = {**query, "input_id": value["input_id"], "component": value["component"]}
                _recheck(client, project, plan, other, inventory, choice["provider"], digest=choice["digest"])
        binding = choice
        if edit["value"] != SHARED_CALLER_SCHEMA["default"]:
            replacement = {"input_id": target[0], "component": target[1], "value": edit["value"]}
            previous = next((i for i, row in enumerate(values)
                             if (row["input_id"], row["component"]) == target), len(kept))
            kept.insert(previous, replacement)
    updated = copy.deepcopy(plan)
    if kept:
        updated["controls"] = [{"binding": binding, "values": kept}]
    else:
        updated.pop("controls", None)
    return validate_plan(updated, stored=True)


def edit_reference(client, project, timeline, edit, *, reset=False, as_reference=False,
                   replace_provider=False, outbox_path=None):
    """Commit one guarded edit. Retry the identical request after an unknown outcome."""
    tl = None
    accepted = None
    try:
        if reset and (replace_provider or as_reference):
            raise ShotPlanError("reset never changes the provider or role")
        query = _validate_edit(edit, reset)
        body = json.dumps([edit, reset, as_reference, replace_provider], sort_keys=True, allow_nan=False)
        # Bind the outbox key to both request ID and intent. A reused ID with a
        # changed value must never replay another function's acknowledged write.
        key = "reference-" + hashlib.sha256(body.encode()).hexdigest()
        occurrence = query["shot_occurrence"]
        tl = Timeline.open(project, timeline, client=client, outbox_path=outbox_path)

        def change(session):
            sid, revision, plan = reference_plan_target(session.bundle, occurrence)
            if revision != query["expected_revision"]:
                raise _Conflict("shot changed, read the current revision and preview again")
            updated = _updated(client, project, plan, edit, query, reset=reset,
                               as_reference=as_reference, replace_provider=replace_provider)
            if updated == plan:
                raise _Unchanged(plan)
            session.bundle["shots"][sid]["payload"]["metadata"]["plan"] = updated

        result = tl.commit(change, merge="atomic", label="Reset reference" if reset else "Edit reference", key=key)
        accepted = (result.get("data") or {}).get("accepted_revision_id")
        if not accepted:
            return _failure("outcome_unknown", "missing the accepted revision, retry the identical edit",
                            {"request_id": edit["request_id"], "idempotency_key": key})
        _, revision, plan = reference_plan_target(_open(client, project, timeline, accepted), occurrence)
        if revision != accepted:
            raise ShotPlanError("the returned revision differs from the accepted revision")
        return DomainResult.success({"revision": revision, "request_id": edit["request_id"],
                                     "publication_id": (result.get("receipt") or {}).get("receipt_id"),
                                     "controls": plan.get("controls", [])})
    except _Unchanged as done:
        return DomainResult.success({"revision": query["expected_revision"], "request_id": edit["request_id"],
                                     "controls": done.args[0].get("controls", []), "unchanged": True})
    except CommitOutcomeUnknown as exc:
        return _failure("outcome_unknown", "retry the identical reference edit to confirm its outcome",
                        {"request_id": edit["request_id"], "idempotency_key": key, "cause": str(exc)})
    except (_Conflict, CommitConflict) as exc:
        _drop_saved_edits(tl, getattr(exc, "pending_id", None), "reference")
        return _failure("conflict", str(exc))
    except (ValueError, OSError, TimelineEditError) as exc:
        if accepted:
            return _failure("read_failed", f"edit accepted at {accepted}, unable to reopen it: {exc}",
                            {"request_id": edit["request_id"], "revision": accepted})
        _drop_saved_edits(tl, getattr(exc, "pending_id", None), "reference")
        return _failure("commit_failed" if isinstance(exc, TimelineEditError) else "validation_error", str(exc))


def project_controls(client, project, timeline, occurrence, revision, request):
    """Recheck the authored bindings against the same shot and the recipe's resolved references."""
    _, current, plan = reference_plan_target(_open(client, project, timeline), occurrence)
    if current != revision:
        raise _Conflict("shot changed, preview the current revision before generating")
    result = copy.deepcopy(request)
    if not plan.get("controls"):
        return result
    if "controls" in result:
        raise ShotPlanError("a recipe cannot override the shot's reference controls")
    inventory = _inventory()
    if not isinstance(result.get("media"), list) or not all(isinstance(row, Mapping) for row in result["media"]):
        raise ShotPlanError("a bound shot requires the recipe's resolved media list")
    for control in plan["controls"]:
        binding = control["binding"]
        for value in control["values"]:
            identifier, component = value["input_id"], value["component"]
            query = _query(occurrence, current, identifier, component)
            _recheck(client, project, plan, query, inventory, binding["provider"], digest=binding["digest"])
            matches = [row for row in result.get("media", []) if row.get("id") == identifier]
            if len(matches) != 1 or matches[0].get("role") != "reference":
                raise ShotPlanError(f"{identifier!r} needs exactly one explicit reference in the recipe")
            media = matches[0]
            source = _row(plan, identifier)
            if media.get("asset") != source["media"] or media.get("range") != source.get("range"):
                raise ShotPlanError(f"{identifier!r} no longer points to the approved source or range")
            if media.get("modality") != ("video" if component == "soundtrack" else component):
                raise ShotPlanError(f"{identifier!r} no longer addresses its saved component")
            if component == "soundtrack" and media.get("audio") is not True:
                raise ShotPlanError(f"{identifier!r} soundtrack is disabled, reset it or enable its audio")
    result["controls"] = copy.deepcopy(plan["controls"])
    return result
