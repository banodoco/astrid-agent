"""Read-only public requirements preview for the RS1.4 JSON-FILE contract.

VibeComfy owns the public representation and digest. Agent chooses the target,
checks P56 confirmation, and transports the exact plan; it never applies it.
"""
from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any, cast

from astrid.core.contracts.errors import redact_credential_data

from .interfaces import ReadinessEnvelope, RequirementsPlan
from .preflight import GenerationReadinessError, generation_error, readiness_envelope

_PUBLIC_SCHEMA = "vibecomfy.public-workflow-counts.v1"
_PLAN_SCHEMA = "vibecomfy.requirements-plan.v1"
_SHA = re.compile(r"[0-9a-f]{64}")
_CODE = re.compile(r"code=[0-9a-f]{12}")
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
    return public_plan, plan_digest, PublicPlanRefused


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
        placement.validate_placement(replace(selected, machine=None), machine_kinds=("runpod",))
        return selected
    return placement.validate_placement(selected, machine_kinds=("runpod",))


def _unknown_target(kind, *, owner, location="local", **extra):
    return {"placement_class": kind, "location": location, "owner": owner,
            "root": None, "python": None, "comfyui_root": None, "models_root": None,
            "custom_nodes_root": None, "capacity_bytes": None, **extra}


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
    if selected.kind == "runpod":
        return _unknown_target("runpod", owner=None, location="remote", machine=selected.machine)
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
    # This is only a recheck, never an apply or installation instruction.
    target = value["target"]
    placement = target.get("endpoint") if target["placement_class"] == "attached" else (
        "managed" if target["placement_class"] == "local" else "runpod")
    retry = ["astrid", "generate", "requirements", str(source), "--placement", placement,
             *[part for raw in additions for part in ("--add", raw)],
             *[part for raw in args.add_model for part in ("--add-model", raw)], "--json"]
    if consent_valid:
        for choice in args.consent:
            if choice != "user_env":
                retry.extend(["--consent", choice])
    return retry


def _readiness(value, args, source, *, consent_valid=True):
    issues, fixes = [], []
    rows = {item["id"]: item for item in value["requirements"]}
    gaps = list(value["gaps"])
    if not consent_valid:
        gaps.append({"code": "stale_code_consent", "state": "unapproved",
                     "who": "human", "requirement": None})
    if value["target"].get("selection_state") == "timeout":
        gaps.append({"code": "selected_target_timeout", "state": "timeout",
                     "who": "human", "requirement": None})
    for index, gap in enumerate(gaps):
        code, state, who = gap["code"], gap["state"], gap["who"]
        fix_id = f"requirements-{index + 1}"
        retry = _retry_argv(args, source, value, consent_valid=consent_valid)
        item = rows.get(gap["requirement"])
        if code == "node_code_unapproved":
            if not item or not item["approval"]["consent_code"]:
                raise ValueError("unapproved node lacks its exact public P56 code")
            node = item["node"]
            consent_code = item["approval"]["consent_code"]
            step = (f"Show the person {node['repo']}@{node['commit']} and recipe "
                    f"{item['recipe_sha256']} on the {value['target']['placement_class']} target. "
                    "Third-party code can access that target's files, credentials and network. "
                    "Dependencies are resolved at install time; install.py is never run. "
                    "Preview runs no code. Only after informed approval, recheck with "
                    f"code={consent_code}; this is not a saved approval or Runtime grant.")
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
        issues.append({"code": issue_code, "severity": "error",
                       "message": f"{code}: {state}", "details": {"gap": gap, "state": state},
                       "fix_ids": [fix_id]})
        fixes.append({"id": fix_id, "who": who, "scope": "read_only",
                      "instruction": {"step": step, "then_argv": retry}, "details": {}})
    return issues, fixes


def build_preview(args) -> ReadinessEnvelope:
    """Same public callable and selected target for initial and consent retry."""
    raw = [args.source, args.placement, *args.add, *args.add_model, *args.consent]
    if redact_credential_data(raw) != raw:
        raise _refuse("public_plan_credentials", _PUBLIC_REFUSALS["public_plan_credentials"])
    source = resolve_source(args.source)
    public_plan, digest, refused_type = select_public_producer()
    try:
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
        issues, fixes = _readiness(value, args, source, consent_valid=valid)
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
    envelope = build_preview(args)
    print(json.dumps(envelope, indent=2, sort_keys=True), file=sys.stdout if output is None else output)
    return 0
