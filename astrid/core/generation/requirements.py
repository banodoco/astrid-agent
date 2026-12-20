"""Public requirements preview for the RS1.4 JSON-FILE contract.

VibeComfy owns the public representation and digest. Agent chooses the target,
checks P56 confirmation, and transports the exact plan; the preview never
applies it. ``--apply DIGEST`` is handed to ``requirements_apply_io``, which
recomputes this same public plan through ``apply_snapshot`` before anything
else and refuses unless the digest matches exactly, then binds RS1.5's
``OperationRunner`` over the owner-enrolled custody home (WS-3d).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, cast

from astrid.core.contracts.errors import redact_credential_data

from .interfaces import ReadinessEnvelope, RequirementsPlan
from .preflight import GenerationReadinessError, generation_error, readiness_envelope

_PUBLIC_SCHEMA = "vibecomfy.public-workflow-counts.v1"
_PLAN_SCHEMA = "vibecomfy.requirements-plan.v1"
_SHA = re.compile(r"[0-9a-f]{64}")
_CODE = re.compile(r"code=[0-9a-f]{12}")
APPLY_BOUNDARY = ("This preview is read-only. Only --apply with the exact digest of an approved "
                  "plan changes the target, and apply refuses while this issue remains.")
_PUBLIC_REFUSALS = {
    "public_plan_unsupported_mode": "Requirements preview supports only a JSON workflow file; ENTRY and Python or in-memory workflows are not supported.",
    "public_plan_invalid_count": "Public count inputs must be nonnegative JSON-safe integers.",
    "public_plan_credentials": "Requirements preview refuses recognized inline credentials.",
    "public_plan_invalid_data": "Requirements preview could not plan the supplied data.",
    "public_plan_nonpublic_data": "Requirements preview cannot display the supplied data without changing its identity.",
}


def _refuse(code: str, message: str) -> GenerationReadinessError:
    return generation_error(ValueError(message), code=code)


def resolve_source(value: str) -> Path:
    """FILE only. Never resolve an ENTRY through publication or execute Python."""
    if not isinstance(value, str):
        raise _refuse("public_plan_unsupported_mode", _PUBLIC_REFUSALS["public_plan_unsupported_mode"])
    if redact_credential_data(value) != value:
        raise _refuse("public_plan_credentials", _PUBLIC_REFUSALS["public_plan_credentials"])
    try:
        path = Path(value).expanduser()
        if path.suffix.lower() == ".json" and path.name.casefold() != "entry.json" and path.is_file():
            resolved = path.resolve(strict=True)
            if (resolved.suffix.lower() == ".json" and resolved.name.casefold() != "entry.json"
                    and redact_credential_data(str(resolved)) == str(resolved)):
                return resolved
    except (OSError, RuntimeError, ValueError):
        pass
    raise _refuse("public_plan_unsupported_mode", _PUBLIC_REFUSALS["public_plan_unsupported_mode"])


def select_public_producer():
    """Select one explicit reviewed API; never fall back to the raw plan API."""
    try:
        from vibecomfy.requirements import PublicPlanRefused, plan_digest, public_plan
    except ImportError:
        raise _refuse("missing_dependency", "The public requirements producer is not installed.") from None
    if not callable(public_plan) or not callable(plan_digest):
        raise _refuse("missing_dependency", "The public requirements producer is not installed.")
    return _with_disk_evidence(public_plan), plan_digest, PublicPlanRefused


def _with_disk_evidence(public_plan):
    """Bind the transfer owner's measured disk need into every producer read.

    The producer takes ``required_disk_bytes`` on the selected target. The
    Agent, not the producer, owns the fetch staging rule, so measure it from
    the first public plan and let the same producer emit the final plan and
    digest. Preview and apply reads therefore stay byte-identical. The raw
    producer stays reachable as ``__wrapped__``: a resume rereads the plan for
    the approved target, which already carries the measured need (WS-3d).
    """
    from functools import wraps

    @wraps(public_plan)
    def plan(source, **options):
        target = options["target"]
        value = public_plan(source, **options)
        required = _required_disk_bytes(value)
        if required == target.get("required_disk_bytes"):
            return value
        return public_plan(source, **{**options, "target": {**target, "required_disk_bytes": required}})
    return plan


def _placement(selector):
    from astrid.core import user_state
    from . import placement, settings

    class ReadOnlySettings:
        def get_user_app_state(self, key):
            if key != settings.KEY:
                raise ValueError("unexpected settings key")
            try:
                document = user_state.read(key)
            except user_state.UserStateError as exc:
                if selector == "auto" or exc.code != "unavailable":
                    raise _refuse("requirements_target_unavailable",
                                  "Saved placement is unavailable; explicitly select a target.") from None
                # An explicit target remains explicit if Runtime is absent.
                return {"content": settings.empty_document(), "version": 0}
            return {"content": document.content, "version": document.version}

    # Current placement_default uses read_snapshot, not migrating read().
    # Supplying this GET-only store also prevents the default launcher opening.
    with settings.using(ReadOnlySettings()):
        selected = placement.resolve_placement(placement.request_from_selector(selector))
    if selected.kind == "runpod":
        from dataclasses import replace
        # A preview never consults the host's RunPod lease journal; drop any saved
        # machine selector before the read-only admission check.
        placement.validate_placement(replace(selected, machine=None))
        return selected
    # Admit every registered ``generation.machine`` kind (RunPod, Modal, ...) through
    # the one SDK admission; an unknown kind is still refused cleanly.
    return placement.validate_placement(selected)


def _unknown_target(kind, *, owner, location="local", **extra):
    return {"placement_class": kind, "location": location, "owner": owner,
            "root": None, "python": None, "comfyui_root": None, "models_root": None,
            "custom_nodes_root": None, "capacity_bytes": None,
            "required_disk_bytes": None, **extra}


def _capacity(*roots):
    """Only a currently observed single filesystem; never infer staging peak."""
    try:
        paths = [Path(root) for root in roots]
        if not paths or not all(path.is_dir() for path in paths):
            return None
        if len({path.stat().st_dev for path in paths}) != 1:
            return None
        return min(shutil.disk_usage(path).free for path in paths)
    except (OSError, TypeError, ValueError):
        return None


def _required_disk_bytes(plan):
    """Measure the additional disk the transfer owner needs for pending actions.

    Model downloads stage a copy beside the retained partial, so their peak is
    the existing fetch rule plus its fixed free-space margin. A node restore
    has no measured install size, and an unknown destination cannot be measured;
    either keeps the requirement unknown rather than reporting zero.
    """
    from .asset_gaps import DOWNLOAD_MARGIN_BYTES, download_peak_bytes

    target = plan["target"]
    if not (target.get("placement_class") == "local" and target.get("location", "local") == "local"
            and target.get("owner") == "astrid"):
        return None
    files = []
    for item in plan["requirements"]:
        if item["action"]["kind"] == "none":
            continue
        if item["kind"] != "model":
            return None
        size, destination = item.get("size_bytes"), item.get("destination")
        if type(size) is not int or size < 0 or not isinstance(destination, str) or not destination:
            return None
        files.append({"folder": str(Path(destination).parent), "file": Path(destination).name,
                      "bytes": size})
    if not files:
        return 0
    return download_peak_bytes(files) + DOWNLOAD_MARGIN_BYTES


def _attached_target(endpoint):
    from .backends.comfy_target import ComfyTarget, ComfyTargetClient, validate_attached_url
    from .engine_contracts import TransportError
    from astrid.packs.vibecomfy.local import _observed_launch_facts

    endpoint = validate_attached_url(endpoint)
    result = _unknown_target("attached", owner="human", endpoint=endpoint)
    client = ComfyTargetClient(ComfyTarget(endpoint, "attached"))
    try:
        stats = client.request_json("/system_stats", timeout=1.0)
        if not isinstance(stats, dict) or not isinstance(stats.get("system"), dict):
            return result
        folders = client.request_json("/internal/folder_paths", timeout=5.0)
    except (OSError, ValueError, TransportError) as exc:
        current: Any = exc
        seen = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if isinstance(current, TimeoutError):
                return {**result, "selection_state": "timeout"}
            current = getattr(current, "reason", None) or getattr(current, "__cause__", None)
        return result

    def single(value):
        values = [value] if isinstance(value, str) else value
        if (not isinstance(values, list) or len(values) != 1
                or not isinstance(values[0], str) or not Path(values[0]).is_absolute()):
            return None
        return Path(values[0])

    if not isinstance(folders, dict):
        return result
    nodes = single(folders.get("custom_nodes"))
    if nodes is None or nodes.name != "custom_nodes":
        return result
    root = nodes.parent
    facts = _observed_launch_facts({"url": endpoint, "base_dir": str(root)})
    if not facts.get("python"):
        return result
    result.update(root=str(root), python=facts["python"], comfyui_root=str(root),
                  custom_nodes_root=str(nodes))
    # Do not infer one writable models root from HTTP folder lists. Attached
    # targets may have split/extra paths. P32's exact destination mapping is
    # not this preview's authority; model placement stays explicitly unknown.
    return result


def selected_target(selector: str) -> dict[str, Any]:
    """Read the selected target without launching, claiming or installing."""
    from . import asset_alignment
    from .engine_contracts import EngineError
    from .engine_recipe import recipe_digest

    selected = _placement(selector)
    if selected.kind not in ("local", "attached"):
        # Every registered ``generation.machine`` kind is remote: the preview
        # names the selected kind and machine without claiming, launching or
        # consulting any host lease journal.
        return _unknown_target(selected.kind, owner=None, location="remote", machine=selected.machine)
    if selected.kind == "attached":
        return _attached_target(selected.endpoint)
    try:
        actual = asset_alignment.selected_target()
    except (EngineError, OSError, ValueError, KeyError):
        return _unknown_target("local", owner="astrid")
    if actual.recipe is None or actual.receipt_sha256 is None:
        return _unknown_target("local", owner="astrid")
    comfy = actual.root / next(source.relative_path for source in actual.recipe.sources
                               if source.name == "comfyui")
    return {
        "root": str(actual.root), "python": actual.python, "comfyui_root": str(comfy),
        "models_root": str(actual.models_root), "custom_nodes_root": str(actual.custom_nodes_root),
        "placement_class": "local", "location": "local", "owner": "astrid",
        "endpoint": actual.url, "device": selected.device,
        "capacity_bytes": _capacity(actual.root, actual.models_root, actual.custom_nodes_root),
        "required_disk_bytes": None,
        "recipe": {"sha256": recipe_digest(actual.recipe), "receipt_sha256": actual.receipt_sha256,
                   "models_lock_sha256": actual.models_lock_sha256},
    }


def _public_plan(value: Any, digest) -> RequirementsPlan:
    """Validate the selected public view without rewriting it or its digest."""
    if not isinstance(value, dict) or redact_credential_data(value) != value:
        raise ValueError("requirements producer returned non-public plan data")
    try:
        if (value.get("schema") != _PLAN_SCHEMA or not isinstance(value["digest"], str)
                or not _SHA.fullmatch(value["digest"]) or value["digest"] != digest(value)):
            raise ValueError
        binding = value["workflow"]
        if set(binding) != {"kind", "members", "semantic"} or binding["kind"] != "file":
            raise ValueError
        member, = binding["members"]
        if (set(member) != {"name", "sha256", "size_bytes"} or member["name"] != "workflow.json"
                or not _SHA.fullmatch(member["sha256"]) or type(member["size_bytes"]) is not int
                or member["size_bytes"] < 0):
            raise ValueError
        view = binding["semantic"]
        if (set(view) != {"schema", "source_semantic_sha256", "node_count", "nodes"}
                or view["schema"] != _PUBLIC_SCHEMA or not _SHA.fullmatch(view["source_semantic_sha256"])
                or not isinstance(view["nodes"], list) or type(view["node_count"]) is not int
                or view["node_count"] != len(view["nodes"])):
            raise ValueError
        for index, node in enumerate(view["nodes"]):
            if (set(node) != {"index", "public_inputs"} or type(node["index"]) is not int
                    or node["index"] != index or not isinstance(node["public_inputs"], list)):
                raise ValueError
            names = []
            for row in node["public_inputs"]:
                if (set(row) != {"name", "kind", "value"} or row["name"] not in ("max_tokens", "token_count")
                        or row["kind"] != "nonnegative_integer" or type(row["value"]) is not int
                        or not 0 <= row["value"] <= 2**53 - 1):
                    raise ValueError
                names.append(row["name"])
            if names != [n for n in ("max_tokens", "token_count") if n in names]:
                raise ValueError
        if not all(isinstance(value[k], dict) for k in ("target", "target_observed", "inputs", "bytes")):
            raise ValueError
        if not all(isinstance(value[k], list) for k in ("requirements", "gaps", "actions")):
            raise ValueError
        if any(not isinstance(item, dict) for k in ("requirements", "gaps", "actions") for item in value[k]):
            raise ValueError
        if any(g["state"] not in ("blocked", "unknown", "timeout", "unapproved")
               or g["who"] not in ("human", "agent") or not isinstance(g["code"], str)
               or not (g["requirement"] is None or isinstance(g["requirement"], str))
               for g in value["gaps"]):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError("requirements producer returned an invalid public plan") from None
    return cast(RequirementsPlan, value)


def preview_envelope(plan, *, entry, target, issues=(), fixes=()) -> ReadinessEnvelope:
    """Retain the complete producer record through either transport path."""
    envelope = readiness_envelope(entry=entry, target=target, issues=issues, fixes=fixes, plan=plan)
    if redact_credential_data(envelope) != envelope:
        raise ValueError("requirements producer returned non-public plan data")
    if envelope["status"] == "blocked":
        raise GenerationReadinessError(envelope)
    return envelope


def _consent_records(value, supplied):
    """Use existing P56 exact-identity code matching; never persist approval."""
    from .node_approvals import approval_record, consent_matches, consent_token

    choices = [choice for choice in supplied if choice != "user_env"]
    current: dict[str, tuple[dict, dict]] = {}
    placement_class = value["target"]["placement_class"]
    for item in value["requirements"]:
        if item["kind"] != "node":
            continue
        approval = item["approval"]
        if approval["record"] is None:
            continue
        record = approval_record(item["node"], placement_class=placement_class)
        code = consent_token(record)
        if approval["record"] != record or approval["consent_code"] != code:
            raise ValueError("requirements producer returned inconsistent P56 approval evidence")
        previous = current.get("code=" + code)
        if previous is not None and previous[0] != record:
            raise ValueError("ambiguous P56 confirmation code")
        current["code=" + code] = (record, item["node"])
    if any(not _CODE.fullmatch(choice) or choice not in current for choice in choices):
        return [], False
    records = {}
    for choice in choices:
        record, node = current[choice]
        if not consent_matches(choice.removeprefix("code="), node, placement_class=placement_class):
            return [], False
        records[record["approval_sha256"]] = record
    return list(records.values()), True


def _same_retry_evidence(before, after, records):
    """Only transient approval state may change across the two public reads."""
    from copy import deepcopy

    confirmed = {r["approval_sha256"] for r in records}
    expected = deepcopy(before)
    expected["inputs"]["approvals"] = records
    approved_ids = set()
    for item in expected["requirements"]:
        approval = item.get("approval", {})
        record = approval.get("record")
        if item.get("kind") == "node" and record and record["approval_sha256"] in confirmed:
            approval["state"] = "record_matches"
            approved_ids.add(item["id"])
    expected["gaps"] = [gap for gap in expected["gaps"]
                        if not (gap["code"] == "node_code_unapproved" and gap["requirement"] in approved_ids)]
    # Do not hash this comparison object or transport it. Only the producer's
    # newly returned plan/digest is public, if every other bound field agrees.
    expected.pop("digest")
    return expected == {key: value for key, value in after.items() if key != "digest"}


def _retry_argv(args, source, value, *, consent_valid):
    def repo_key(repo):
        return repo.rstrip("/").removesuffix(".git")

    pins = {}
    for row in value["requirements"]:
        if row["kind"] == "node" and row["approval"]["record"] is not None:
            node = row["node"]
            pins.setdefault(repo_key(node["repo"]), []).append(node)

    declarations = [(raw, repo_key(raw.rsplit("@", 1)[0] if "@" in raw else raw))
                    for raw in args.add]
    additions = []
    for raw, key in declarations:
        candidates = pins.get(key, [])
        # Never turn multiple conflicting source declarations into a single
        # approved pin. Preserve ambiguity for the producer to refuse.
        if len(candidates) == 1 and sum(other == key for _, other in declarations) == 1:
            node = candidates[0]
            additions.append(node["repo"] + "@" + node["commit"])
        else:
            additions.append(raw)
    # This is only a recheck, never an apply or installation instruction. The
    # retry must select the same place the plan was read for: an attached
    # endpoint as-is, a local placement as the managed engine, and every
    # registered machine kind (RunPod, Modal, ...) by its own selector.
    target = value["target"]
    placement_class = target["placement_class"]
    placement = target.get("endpoint") if placement_class == "attached" else (
        "managed" if placement_class == "local" else placement_class)
    retry = ["astrid", "generate", "requirements", str(source), "--placement", placement,
             *[part for raw in additions for part in ("--add", raw)],
             *[part for raw in args.add_model for part in ("--add-model", raw)], "--json"]
    if consent_valid:
        for choice in args.consent:
            if choice != "user_env":
                retry.extend(["--consent", choice])
    return retry


def _bound_source(source, value):
    """Provenance is a hint from the very bytes already admitted by WS-9."""
    payload = source.read_bytes()
    member, = value["workflow"]["members"]
    if len(payload) != member["size_bytes"] or hashlib.sha256(payload).hexdigest() != member["sha256"]:
        raise _refuse("requirements_preview_changed", "Source changed during reconciliation; recheck the plan.")
    return payload


def _selected_class_inventory(target, names, deadline):
    """Observe only the selected endpoint; an absent/unavailable reply is not a census."""
    from .backends.comfy_target import ComfyTarget, ComfyTargetClient, MAX_JSON_BYTES
    from .engine_contracts import TransportError

    state = "unknown"
    observed = {}
    kind = {"local": "managed", "attached": "attached"}.get(target["placement_class"])
    endpoint = target.get("endpoint")
    if target.get("selection_state") == "timeout":
        state = "timeout"
    elif kind and target.get("location") == "local" and endpoint:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            state = "timeout"
        else:
            try:
                client = ComfyTargetClient(ComfyTarget(endpoint, kind))
                info = client.request_json("/object_info", timeout=min(2.0, remaining),
                                           response_limit=MAX_JSON_BYTES)
                if (isinstance(info, dict) and info
                        and all(isinstance(name, str) and isinstance(row, dict)
                                for name, row in info.items())):
                    state, observed = "observed", info
                else:
                    state = "unavailable"
            except (OSError, ValueError, TransportError) as exc:
                state = "unavailable"
                current, seen = exc, set()
                while current is not None and id(current) not in seen:
                    seen.add(id(current))
                    if isinstance(current, TimeoutError):
                        state = "timeout"
                        break
                    current = getattr(current, "reason", None) or getattr(current, "__cause__", None)
    return {"state": state, "classes": [
        {"class_type": name, "state": ("advertised" if name in observed else "missing")
         if state == "observed" else state} for name in names]}


def _public_advisory(evidence):
    """Do not publish opaque registry carriers, credentials, or oversized evidence."""
    from vibecomfy.requirements._public import reject_public_credentials

    try:
        reject_public_credentials(evidence)
        if redact_credential_data(evidence) != evidence:
            return False
        return len(json.dumps(evidence, allow_nan=False).encode("utf-8")) <= 512 * 1024
    except (ValueError, TypeError, RecursionError):
        return False


def _reconciliation_scratch_parent(target, source):
    """Choose a scratch parent by read-only checks, never tempfile's probe."""
    protected = [source.parent.resolve()]
    if target.get("location") == "local":
        protected.extend(Path(target[field]).resolve() for field in
                         ("root", "comfyui_root", "models_root", "custom_nodes_root")
                         if target.get(field))
    # gettempdir() may test writability by creating a file in an unchecked
    # environment-selected directory. Inspect each finite candidate first.
    candidates = [Path(value) for name in ("TMPDIR", "TEMP", "TMP")
                  if (value := os.environ.get(name))]
    if os.name == "nt":
        candidates.append(Path.home() / "AppData" / "Local" / "Temp")
    else:
        candidates.extend((Path("/tmp"), Path("/var/tmp")))
    for path in candidates:
        if not path.is_absolute():
            continue
        try:
            resolved = path.resolve(strict=True)
            if resolved.is_dir() and not any(resolved.is_relative_to(root) for root in protected):
                return resolved
        except (OSError, RuntimeError):
            continue
    return None


def _node_reconciliation(value, source):
    from vibecomfy.porting.provenance import extract_provenance
    from vibecomfy.registry.pack_resolver import resolve_missing_nodes

    names = sorted({gap["requirement"] for gap in value["gaps"]
                    if gap["code"] == "node_class_unresolved" and isinstance(gap["requirement"], str)})
    if not names:
        return None
    deadline = time.monotonic() + 30.0
    target = value["target"]
    inventory = _selected_class_inventory(target, names, deadline)
    remaining = {row["class_type"] for row in inventory["classes"] if row["state"] != "advertised"}
    raw = json.loads(_bound_source(source, value))
    # The provenance reader consumes UI node records. For API JSON, expose the
    # already admitted nodes as records, never their inputs as search terms.
    if "nodes" not in raw and all(isinstance(row, dict) and "class_type" in row
                                  for row in raw.values()):
        raw = {"nodes": [{"id": node_id, **row} for node_id, row in raw.items()]}
    provenance = extract_provenance(raw)
    conflicts = {name for conflict in provenance.conflicts for name in conflict.class_types}
    manual = []
    records = []
    by_class = {}
    for record in provenance.records:
        if record.class_type in remaining and record.execution_looking:
            by_class.setdefault(record.class_type, []).append(record)
    # Only bounded class identifiers and explicit registry/provenance IDs may
    # leave the process. URLs, paths and free-form input values are not queries.
    class_name = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_ .()+:-]{0,127}")
    locator = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}(?:/[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?")
    for name in sorted(remaining):
        if name in conflicts or not class_name.fullmatch(name) or name != name.strip():
            manual.append({"class_type": name, "reason": "conflicting_or_unsafe_query_hint"})
            continue
        hints = []
        invalid = False
        for record in by_class.get(name, ()):
            hint = {"class_type": name}
            for field in ("cnr_id", "aux_id"):
                val = getattr(record, field)
                if val is not None:
                    if not locator.fullmatch(val):
                        invalid = True
                    else:
                        hint[field] = val
            if hint not in hints:
                hints.append(hint)
        if invalid:
            manual.append({"class_type": name, "reason": "conflicting_or_unsafe_query_hint"})
        else:
            records.extend(hints or [{"class_type": name}])

    registry = {"state": "not_searched", "reason": "no_remaining_safe_queries"}
    if records:
        # A fresh, owned scratch cache cannot turn a previous target's result
        # into current evidence. Never put it under a selected target root.
        scratch = _reconciliation_scratch_parent(target, source)
        if scratch is None:
            registry = {"state": "unavailable", "reason": "no_safe_scratch_cache"}
        else:
            try:
                with tempfile.TemporaryDirectory(prefix="astrid-ws4-", dir=scratch) as cache:
                    result = resolve_missing_nodes(records, cache_root=Path(cache), deadline=deadline)
                if _public_advisory(result):
                    registry = {"state": "searched", "result": result}
                else:
                    registry = {"state": "unavailable", "reason": "nonpublic_or_oversized_evidence"}
            except OSError:
                registry = {"state": "unavailable", "reason": "registry_or_scratch_unavailable"}
    _bound_source(source, value)
    return {"kind": "node_packs", "inventory": inventory, "registry": registry,
            "manual_classes": manual, "runnable": False, "selection_required": True}


def _model_reconciliation(value):
    """Reuse only exact requirements, packaged declarations and bound observations."""
    from vibecomfy.fetch import _relative_asset_path
    from vibecomfy.model_assets import reconcile_model_requirements
    from .asset_alignment import _locked_models
    from .engine_contracts import EngineError

    items = [item for item in value["requirements"] if item["kind"] == "model"]
    ids = {item["id"] for item in items}
    if not any(gap["requirement"] in ids for gap in value["gaps"]):
        return None
    models = [item["model"] for item in items]
    target = value["target"]
    declarations = list(models)
    locked_state = "not_needed"
    # The reviewed packaged lock is a bounded source, not a discovery search.
    # Match the entire relative destination; never fill a partial identity
    # by combining unrelated URL/hash/size fields.
    unbound = [model for model in models if not any(model.get(field) is not None
               for field in ("url", "sha256", "size_bytes")) and "target_path" not in model]
    if unbound:
        try:
            locked = _locked_models()
            locked_state = "observed"
            for model in unbound:
                try:
                    relative = (_relative_asset_path(model.get("subdir"), field="subdir") /
                                _relative_asset_path(model.get("name"), field="name")).as_posix()
                except (ValueError, KeyError, TypeError):
                    continue
                spec = locked.get(relative)
                if spec is not None and spec.url:
                    declarations.append({"subdir": model["subdir"], "name": model["name"],
                                         "url": spec.url, "sha256": spec.sha256,
                                         "size_bytes": spec.bytes, "revision": spec.revision})
        except (EngineError, OSError, ValueError, KeyError):
            locked_state = "unavailable"
    receipts = [{"target": target, "destination": item["destination"], "observed": item["observed"]}
                for item in items if item["destination"] is not None]
    rows = reconcile_model_requirements(declarations, models, evidence_only=True,
                                        target=target, observations=receipts)
    conflicts = set()
    for gap in value["gaps"]:
        if gap["code"].startswith("conflicting_") or gap["code"].endswith("_conflict"):
            conflicts.add(gap["requirement"])
            if isinstance(gap.get("detail"), dict):
                conflicts.add(gap["detail"].get("other"))
    for row in rows:
        bound = [item for item in items if item["model"] in row["requirements"]]
        row["plan_requirement_ids"] = [item["id"] for item in bound]
        if (any(item["id"] in conflicts for item in bound)
                or any(item["destination"] != row["destination"] for item in bound)):
            row["candidate"] = None
            row["plan_conflict"] = True
            row["next_step"] = "Resolve the exact destination or source conflict, then replan."
    report = {"kind": "models", "rows": rows, "locked_source_state": locked_state,
              "runnable": False, "selection_required": True}
    if not _public_advisory(report):
        return {"kind": "models", "state": "unavailable", "reason": "nonpublic_or_oversized_evidence",
                "runnable": False, "selection_required": True}
    return report


def _gap_subject(gap, rows):
    """Name the non-secret thing a person must act on for this gap, or None.

    The producer admits the whole plan as public before the preview reads it,
    so a node class name or a model filename is safe to name here. A
    ``requirement`` that is not a plan id (a node class or a source slug) names
    itself; a plan id is resolved back to its row so a reviewer reads a repo
    pin or a filename instead of an opaque ``model=<hash>`` id. A value that
    redaction would change is never surfaced.
    """
    requirement = gap.get("requirement")
    if not isinstance(requirement, str) or not requirement:
        return None
    item = rows.get(requirement)
    if item is None:
        subject = requirement
    elif item["kind"] == "node":
        node = item.get("node") or {}
        repo, commit = node.get("repo"), node.get("commit")
        subject = f"{repo}@{commit}" if repo and commit else requirement
    else:
        name = (item.get("model") or {}).get("name")
        if not isinstance(name, str) or not name:
            subject = requirement
        else:
            destination = item.get("destination")
            subject = (f"{name} -> {destination}" if isinstance(destination, str) and destination
                       else name)
    return subject if redact_credential_data(subject) == subject else None


def _readiness(value, args, source, *, consent_valid=True, node_evidence=None, model_evidence=None):
    issues, fixes = [], []
    rows = {item["id"]: item for item in value["requirements"]}
    gaps = list(value["gaps"])
    if not consent_valid:
        gaps.append({"code": "stale_code_consent", "state": "unapproved",
                     "who": "human", "requirement": None})
    if value["target"].get("selection_state") == "timeout":
        gaps.append({"code": "selected_target_timeout", "state": "timeout",
                     "who": "human", "requirement": None})
    evidence_fixes = {}
    for index, gap in enumerate(gaps):
        code, state, who = gap["code"], gap["state"], gap["who"]
        # Name the unresolved node class or model file, never a bare code and
        # state: a person cannot act on "node_class_unresolved: unknown".
        subject = _gap_subject(gap, rows)
        message = f"{code}: {state}" + (f" ({subject})" if subject is not None else "")
        fix_id = f"requirements-{index + 1}"
        retry = _retry_argv(args, source, value, consent_valid=consent_valid)
        item = rows.get(gap["requirement"])
        if code == "node_code_unapproved":
            if not item or not item["approval"]["consent_code"]:
                raise ValueError("unapproved node lacks its exact public P56 code")
            node = item["node"]
            consent_code = item["approval"]["consent_code"]
            message = "No matching reviewed pin or approval is shown for this exact node pack."
            step = ("Approval is required before installing or loading this code. "
                    f"Show the person {node['repo']}@{node['commit']} and recipe "
                    f"{item['recipe_sha256']} on the {value['target']['placement_class']} target. "
                    "Review the declared dependencies. If installed or loaded, third-party code can "
                    "access files, credentials and network available to the target process. "
                    "Dependencies may be resolved at install time. Astrid will not run install.py, "
                    "even with a matching code. Review any extra setup separately. "
                    "Only after informed approval, recheck the preview with "
                    f"code={consent_code}; matching the code is not proof of human approval, "
                    "a saved approval or a Runtime grant. Otherwise stop.")
            retry.extend(["--consent", "code=" + consent_code])
            issue_code = "needs_consent"
        elif code == "stale_code_consent":
            step = "The supplied code is bare, stale or does not match the displayed node identity. Recheck the current plan; do not save or reuse that code."
            issue_code = "needs_consent"
        elif code in ("target_capacity_unknown", "required_disk_unknown", "insufficient_capacity", "disk_budget_incomplete"):
            step = "Obtain actual selected destination capacity and the transfer owner's measured disk budget; unknown is not zero. Recheck the plan."
            issue_code = "unknown_input"
        else:
            step = f"Resolve the reported {code} ({state}) for this workflow and target, then recheck. Preview cannot repair it or authorize apply."
            issue_code = ("protected_change" if code == "human_environment_change" else
                          "pin_conflict" if code.startswith("conflicting_") or code.endswith("_conflict") else
                          "source_unreachable" if code in ("source_ref_unresolved", "source_tree_unavailable") else
                          "unknown_input")
        details = {"gap": gap, "state": state}
        fix_details = {}
        evidence = (node_evidence if code == "node_class_unresolved" else
                    model_evidence if item is not None and item["kind"] == "model" else None)
        if evidence is not None:
            # One evidence report for the grouped pack/model requirements.
            # Keep each original gap and fix link for WS-9 transport consumers.
            kind = evidence["kind"]
            previous = evidence_fixes.get(kind)
            if previous is None:
                details["reconciliation"] = evidence
                evidence_fixes[kind] = fix_id
            else:
                details["reconciliation_ref"] = previous
            who = "human"
            fix_details = {"selection_required": True, "runnable": False,
                           "reconciliation_ref": evidence_fixes[kind]}
            retry = _retry_argv(args, source, value, consent_valid=False)
            if kind == "node_packs":
                step = ("Choose the explicit pack repository and full commit for each remaining class. "
                        "A name or registry/schema match is advisory, not a verified source or approval. "
                        "Replan with explicit --add URL@COMMIT choices; remove any unwanted --add from "
                        "the retry and do not carry consent across a changed declaration.")
            else:
                step = ("Identify or explicitly choose the exact model destination and source, then "
                        "replan with --add-model DEST=URL#sha256 or place the exact file manually. "
                        "Unknown, conflicting and unavailable observations are not proof of presence. "
                        "Do not carry consent across a changed declaration.")
        if issue_code == "protected_change" or code == "node_target_conflict":
            # Only these completed checkout observations establish a checkout.
            # A conflict by itself may instead be a non-Git destination.
            observed = (item or {}).get("observed")
            observed_checkout = isinstance(observed, dict) and (
                observed.get("state") == "present"
                or (observed.get("state") == "conflict"
                    and observed.get("reason") in ("repository_mismatch", "commit_mismatch", "dirty_checkout"))
            )
        if issue_code == "protected_change":
            if observed_checkout and value["target"].get("owner") == "human":
                message = "A potential change affecting the observed checkout on the user-owned target is blocked."
                step = "Keep the observed checkout intact and leave any existing dependencies unchanged."
            else:
                message = "A potential change to a protected or unverified environment is blocked."
                step = ("Verify the target and its ownership. "
                        "Leave any existing node pack and dependencies intact.")
            step += (" Review the change manually or choose a separate suitable target, then preview again. "
                     "This is not permission to override protection.")
        elif issue_code == "pin_conflict":
            if code == "conflicting_node_refs":
                message = "Node pack source declarations conflict or are invalid."
                step = "Choose one compatible source pin and recipe per node pack."
            elif code == "node_target_conflict":
                message = "The selected target has a node pack conflict."
                if observed_checkout:
                    step = ("Keep the observed checkout intact. Resolve the conflict manually, "
                            "or choose a separate suitable target.")
                else:
                    step = ("Leave the conflicting destination intact. Check whether it is a checkout "
                            "before resolving the conflict manually, or choose a separate suitable target.")
            else:
                message = "Source or destination requirements conflict."
                step = "Resolve the conflicting source or destination."
                if evidence is not None:
                    step += (" Do not replace existing files automatically. Choose the exact compatible "
                             "model source and destination with --add-model DEST=URL#sha256.")
            step += " Preview again; do not reuse consent after changes."
        if code == "node_code_unapproved" or issue_code in ("pin_conflict", "protected_change"):
            step += " " + APPLY_BOUNDARY
        issues.append({"code": issue_code, "severity": "error",
                       "message": message, "details": details,
                       "fix_ids": [fix_id]})
        fixes.append({"id": fix_id, "who": who, "scope": "read_only",
                      "instruction": {"step": step, "then_argv": retry}, "details": fix_details})
    return issues, fixes


def _public_value(args, source, public_plan, digest):
    """One public read, then the exact P56 consent retry; shared with apply."""
    target = selected_target(args.placement)
    options = {"target": target, "add": args.add, "add_models": args.add_model}
    value = _public_plan(public_plan(source, approvals=[], **options), digest)
    records, valid = _consent_records(value, args.consent)
    if valid and records:
        if selected_target(args.placement) != target:
            raise _refuse("requirements_preview_changed", "Selected target changed during confirmation; recheck the plan.")
        updated = _public_plan(public_plan(source, approvals=records, **options), digest)
        if not _same_retry_evidence(value, updated, records):
            raise _refuse("requirements_preview_changed", "Source, selected target or requirement evidence changed during confirmation; recheck the plan.")
        value = updated
    return value, valid


def apply_snapshot(args):
    """The fresh public plan an ``--apply DIGEST`` must match, read-only.

    Same producer, options and consent retry as the preview. Returns the
    resolved source, the exact public plan, whether supplied consent was
    well formed and current, and the producer's digest function.
    """
    raw = [args.source, args.placement, *args.add, *args.add_model, *args.consent]
    if redact_credential_data(raw) != raw:
        raise _refuse("public_plan_credentials", _PUBLIC_REFUSALS["public_plan_credentials"])
    source = resolve_source(args.source)
    public_plan, digest, refused_type = select_public_producer()
    try:
        value, valid = _public_value(args, source, public_plan, digest)
    except refused_type as exc:
        code = exc.code if exc.code in _PUBLIC_REFUSALS else "public_plan_invalid_data"
        raise _refuse(code, _PUBLIC_REFUSALS[code]) from None
    except GenerationReadinessError:
        raise
    except (ValueError, RuntimeError, OSError, KeyError, TypeError, ImportError):
        raise _refuse("public_plan_invalid_data", _PUBLIC_REFUSALS["public_plan_invalid_data"]) from None
    return source, value, valid, digest


def build_preview(args) -> ReadinessEnvelope:
    """Same public callable and selected target for initial and consent retry."""
    raw = [args.source, args.placement, *args.add, *args.add_model, *args.consent]
    if redact_credential_data(raw) != raw:
        raise _refuse("public_plan_credentials", _PUBLIC_REFUSALS["public_plan_credentials"])
    source = resolve_source(args.source)
    public_plan, digest, refused_type = select_public_producer()
    try:
        value, valid = _public_value(args, source, public_plan, digest)
        # Reconciliation is advisory envelope evidence, never part of the
        # producer plan/digest or the consent retry identity.
        node_evidence = _node_reconciliation(value, source)
        model_evidence = _model_reconciliation(value)
        issues, fixes = _readiness(value, args, source, consent_valid=valid,
                                   node_evidence=node_evidence, model_evidence=model_evidence)
        return preview_envelope(value, entry=None, target=value["target"], issues=issues, fixes=fixes)
    except refused_type as exc:
        code = exc.code if exc.code in _PUBLIC_REFUSALS else "public_plan_invalid_data"
        raise _refuse(code, _PUBLIC_REFUSALS[code]) from None
    except GenerationReadinessError:
        raise
    except (ValueError, RuntimeError, OSError, KeyError, TypeError, ImportError):
        # Never pass source payloads, untrusted filenames, traceback or raw
        # producer exceptions into generic error serialization.
        raise _refuse("public_plan_invalid_data", _PUBLIC_REFUSALS["public_plan_invalid_data"]) from None


def main(args, *, output=None) -> int:
    requested = getattr(args, "apply", None)
    if requested is None and any(getattr(args, name, None) for name in ("entry", "resume", "inspect", "recover")):
        # Apply-only options never turn a read-only preview into anything else.
        raise _refuse("input_rejected", "--entry, --resume, --inspect and --recover need --apply DIGEST.")
    if requested is not None:
        # Never echo an unadmitted value: a malformed digest is a plain
        # argument refusal, before any source, producer or target read.
        if not isinstance(requested, str) or not _SHA.fullmatch(requested) or args.dry_run:
            raise _refuse("input_rejected", "Use --apply with the exact 64-character plan digest "
                                            "and without --dry-run.")
        from .requirements_apply_io import apply_main
        return apply_main(args, output=output)
    envelope = build_preview(args)
    print(json.dumps(envelope, indent=2, sort_keys=True), file=sys.stdout if output is None else output)
    return 0
