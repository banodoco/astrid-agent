"""RS1.5 issuer: admit exactly one verified public plan as an immutable record.

The issuer is the named ``requirements-admission`` component (contract
section 11.2). It verifies the original RS1.4 public plan ``P0`` with the
unchanged producer digest, the existing P56 exact-code consent, the selected
target, the expected entry and the action set, then builds the closed
admission header. It derives authority from those checks only: a caller's
``issuer_id`` string, a saved approval or a journal never supplies it.

Boundary (owner decision B, 13 Dec 2026): the protected issuer/receiver
boundary is qualified on Linux by hosted CI. macOS and Windows run the same
code as a beta that reports :data:`BETA_NOTICE`; nobody may claim the
protected-boundary proof for them. Grant-dependent routes stay fail-closed
until the P35/TR-1 revoke-versus-write linearization is proven.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from astrid.core.contracts.errors import redact_credential_data

from .requirements_record import (
    ADMISSION_SCHEMA,
    LIMITS,
    LOOKUP_DOMAIN,
    RecordRefused,
    action_ref,
    check_identifier,
    domain_sha256,
    validate_header,
)

ISSUER_ROLE = "requirements-admission"
ISSUER_POLICY_VERSION = "rs1.5-draft1"
BETA_ISSUE_URL = "https://github.com/banodoco/astrid-dev/issues/4680"
BETA_NOTICE = ("Beta: the approval protection is not proven on this platform yet. "
               f"Please report anything wrong on {BETA_ISSUE_URL}.")
# D12: install-time dependency resolution is disclosed, not a blocking gap.
# Every other producer gap (unknown capacity included) stops admission.
DISCLOSED_GAPS = frozenset({"package_resolution_unknown", "package_observation_unknown",
                            "dependency_tree_incomplete"})
_ENTRY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_CODE = re.compile(r"code=[0-9a-f]{12}")

AdmissionRefused = RecordRefused


def boundary_status(platform: str | None = None) -> dict[str, Any]:
    """What this platform may claim about the protected boundary."""
    name = sys.platform if platform is None else platform
    if name.startswith("linux"):
        return {"platform": "linux", "protected_boundary": "qualified_on_linux_hosted_ci",
                "beta": False, "notice": None}
    return {"platform": "macos" if name == "darwin" else "windows" if name.startswith("win") else name,
            "protected_boundary": "not_proven", "beta": True, "notice": BETA_NOTICE,
            "report": BETA_ISSUE_URL}


@dataclass(frozen=True)
class AuthenticatedContext:
    """Realm and actor from a verified Runtime handshake, never workflow JSON."""

    realm_id: str
    actor_id: str
    session_id: str

    def __post_init__(self):
        for value in (self.realm_id, self.actor_id, self.session_id):
            check_identifier(value)


@dataclass(frozen=True)
class IssuerIdentity:
    issuer_id: str
    issuer_policy_version: str
    producer_adapter_identity: str
    issuer_role: str = ISSUER_ROLE

    def as_dict(self) -> dict[str, str]:
        return {"issuer_id": self.issuer_id, "issuer_role": self.issuer_role,
                "issuer_policy_version": self.issuer_policy_version,
                "producer_adapter_identity": self.producer_adapter_identity}


def _measured_files() -> list[Path]:
    here = Path(__file__).resolve().parent
    files = [here / name for name in ("requirements.py", "requirements_record.py",
                                      "requirements_admission.py", "requirements_resume.py")]
    try:
        import vibecomfy.requirements as producer
    except ImportError:
        raise RecordRefused("missing_dependency") from None
    package = Path(producer.__file__).resolve().parent
    files.extend(package / name for name in ("_plan.py", "_public.py", "_observe.py"))
    return files


def producer_adapter_identity() -> str:
    """Measure the exact Agent admission and VibeComfy producer code bytes."""
    digest = hashlib.sha256(b"astrid.requirements-issuer-measurement.draft1\0")
    for path in _measured_files():
        try:
            payload = path.read_bytes()
        except OSError:
            raise RecordRefused("untrusted_issuer") from None
        digest.update(path.name.encode("ascii") + b"\0" + hashlib.sha256(payload).digest())
    return "sha256:" + digest.hexdigest()


def current_issuer(issuer_id: str = "astrid-agent.requirements-admission") -> IssuerIdentity:
    return IssuerIdentity(check_identifier(issuer_id), ISSUER_POLICY_VERSION,
                          producer_adapter_identity())


def binding_sha256(value: Any) -> str:
    return domain_sha256(LOOKUP_DOMAIN, value)


def verify_public_plan(plan: Any, plan_digest: Callable[[Mapping], str]) -> dict:
    """The unchanged public validator and the producer's own v1 digest."""
    from .requirements import _public_plan

    try:
        return dict(_public_plan(plan, plan_digest))
    except (ValueError, TypeError, KeyError):
        raise RecordRefused("original_plan_integrity_mismatch") from None


def capture_source(source: str | os.PathLike, plan: dict) -> dict:
    """Bind the exact JSON FILE bytes and the plan's displayed source facts."""
    path = Path(source)
    try:
        resolved = path.resolve(strict=True)
        payload = resolved.read_bytes()
    except (OSError, RuntimeError):
        raise RecordRefused("source_capture_unverified") from None
    member, = plan["workflow"]["members"]
    if (len(payload) != member["size_bytes"]
            or hashlib.sha256(payload).hexdigest() != member["sha256"]):
        raise RecordRefused("source_capture_unverified")
    nodes, models = [], []
    for row in plan["requirements"]:
        if row["kind"] == "node":
            nodes.append({"requirement": row["id"], "repo": row["node"]["repo"],
                          "commit": row["node"]["commit"], "recipe_sha256": row["recipe_sha256"],
                          "tree": (row.get("source_tree") or {}).get("tree")})
        elif row["kind"] == "model":
            models.append({"requirement": row["id"], "url": row["source"]["url"],
                           "sha256": row["source"]["sha256"], "size_bytes": row["size_bytes"],
                           "destination": row["destination"]})
    return {"kind": "json_file", "locator": str(resolved), "members": plan["workflow"]["members"],
            "semantic_sha256": plan["workflow"]["semantic"]["source_semantic_sha256"],
            "inputs": plan["inputs"], "node_sources": nodes, "models": models}


def recheck_source(capture: dict) -> None:
    """Re-read the captured locator; a changed live source is never self-progress."""
    try:
        payload = Path(capture["locator"]).read_bytes()
    except (OSError, KeyError, TypeError):
        raise RecordRefused("source_capture_unverified") from None
    member, = capture["members"]
    if len(payload) != member["size_bytes"] or hashlib.sha256(payload).hexdigest() != member["sha256"]:
        raise RecordRefused("source_capture_unverified")


def target_binding(plan: dict) -> dict:
    """Only facts already displayed in the approved plan; nothing is added."""
    target, observed = plan["target"], plan["target_observed"]
    if (target.get("placement_class") not in ("local", "attached")
            or target.get("location", "local") != "local"):
        raise RecordRefused("missing_approved_public_binding")
    for field in ("root", "python", "comfyui_root", "models_root", "custom_nodes_root"):
        if not isinstance(target.get(field), str) or not target[field]:
            raise RecordRefused("missing_approved_public_binding")
    python = observed.get("python")
    if (not isinstance(python, dict) or python.get("state") != "present"
            or not isinstance(python.get("sha256"), str) or type(python.get("size_bytes")) is not int
            or observed.get("root", {}).get("state") != "present"):
        raise RecordRefused("missing_approved_public_binding")
    return {"target": target, "target_observed": observed}


def entry_selection(entries_root: str | os.PathLike, entry_id: str) -> dict:
    """Read the selected entry manifest bytes, or explicit absence."""
    directory = Path(entries_root) / entry_id
    manifest = directory / "entry.json"
    try:
        if not directory.exists() and not directory.is_symlink():
            return {"state": "absent"}
        if directory.is_symlink() or not directory.is_dir() or manifest.is_symlink() or not manifest.is_file():
            raise RecordRefused("entry_binding_mismatch")
        payload = manifest.read_bytes()
        bundle = json.loads(payload)["bundle"]
    except RecordRefused:
        raise
    except (OSError, ValueError, KeyError, TypeError):
        raise RecordRefused("entry_binding_mismatch") from None
    if not isinstance(bundle, str):
        raise RecordRefused("entry_binding_mismatch")
    return {"state": "present", "manifest_sha256": hashlib.sha256(payload).hexdigest(), "bundle": bundle}


def capture_entry(entry_id: str, *, entries_root: str | os.PathLike | None = None) -> dict:
    """Capture the expected selection through the configured entries root."""
    if not isinstance(entry_id, str) or not _ENTRY_ID.fullmatch(entry_id):
        raise RecordRefused("entry_binding_mismatch")
    if entries_root is None:
        from vibecomfy.entries import entries_dir
        entries_root = entries_dir()
    root = Path(entries_root).expanduser().absolute()
    return {"entries_root": str(root), "entry_id": entry_id,
            "selected": entry_selection(root, entry_id)}


def authority_basis(plan: dict, consent: Sequence[str]) -> dict:
    """Exact current P56 consent; the plan digest never replaces it (D7/D8)."""
    from .requirements import _consent_records

    if any(not isinstance(choice, str) or choice != "user_env" and not _CODE.fullmatch(choice)
           for choice in consent):
        raise RecordRefused("needs_code_consent")
    try:
        records, valid = _consent_records(plan, list(consent))
    except (ValueError, KeyError, TypeError):
        raise RecordRefused("needs_code_consent") from None
    if not valid:
        raise RecordRefused("needs_code_consent")
    supplied = plan["inputs"]["approvals"]
    by_hash = {row["approval_sha256"]: row for row in records}
    if (len(supplied) != len(by_hash) or any(type(row) is not dict or by_hash.get(row.get("approval_sha256")) != row
                                              for row in supplied)):
        raise RecordRefused("needs_code_consent")
    reviewed = []
    for row in plan["requirements"]:
        if row["kind"] != "node":
            continue
        approval = row["approval"]
        if approval.get("runtime_grant") != "not_observed":
            # A reusable grant route needs the unproven revoke/write fence.
            raise RecordRefused("grant_linearization_unproved")
        if approval["state"] == "record_matches":
            if approval["record"]["approval_sha256"] not in by_hash:
                raise RecordRefused("needs_code_consent")
        elif approval["state"] == "reviewed":
            reviewed.append(approval["record"])
        else:
            raise RecordRefused("needs_code_consent")
    user_env = "user_env" in consent
    if plan["target"].get("owner") != "astrid" and not user_env:
        raise RecordRefused("needs_user_env_consent")
    return {"origin": "exact_current_consent", "p56_records": supplied,
            "consent_codes": sorted({c for c in consent if c != "user_env"}),
            "reviewed_records": reviewed, "user_env": user_env, "runtime_grant": "not_used"}


def action_mapping(plan: dict) -> list[dict]:
    """One-to-one frozen mapping from every executable intent in P0."""
    digest = plan["digest"]
    rows = {row["id"]: row for row in plan["requirements"]}
    if len(rows) != len(plan["requirements"]):
        raise RecordRefused("action_set_mismatch")
    if len(plan["actions"]) > LIMITS["actions"]:
        raise RecordRefused("record_limit_exceeded")
    executable = {row["id"] for row in plan["requirements"] if row["action"]["kind"] != "none"}
    mapping, seen = [], set()
    for index, action in enumerate(plan["actions"]):
        requirement = action.get("requirement")
        row = rows.get(requirement)
        if row is None or requirement in seen or row["action"] != action:
            raise RecordRefused("action_set_mismatch")
        seen.add(requirement)
        kind = action.get("kind")
        if action.get("who") != "agent" or kind not in ("download_model", "restore_node"):
            raise RecordRefused("plan_not_applicable")
        if not isinstance(action.get("destination"), str) or action["destination"] != row["destination"]:
            raise RecordRefused("missing_approved_public_binding")
        if kind == "download_model":
            if (row["kind"] != "model" or not row["source"]["url"] or not row["source"]["sha256"]
                    or type(row["size_bytes"]) is not int):
                raise RecordRefused("missing_approved_public_binding")
        elif (row["kind"] != "node" or action.get("install_py") != "never"
              or action.get("python") != plan["target"]["python"]):
            raise RecordRefused("install_script_refused" if action.get("install_py") != "never"
                                else "missing_approved_public_binding")
        mapping.append({"action_ref": action_ref(digest, index, requirement, kind, action),
                        "original_index": index, "requirement_id": requirement, "kind": kind,
                        "descriptor": action,
                        "requirement_sha256": domain_sha256("astrid.requirements-row.draft1", row),
                        "depends_on": []})
    if seen != executable:
        raise RecordRefused("action_set_mismatch")
    # A model placed inside a node pack destination waits for that node.
    for row in mapping:
        if row["kind"] != "download_model":
            continue
        destination = Path(row["descriptor"]["destination"])
        row["depends_on"] = [other["action_ref"] for other in mapping
                             if other["kind"] == "restore_node"
                             and Path(other["descriptor"]["destination"]) in destination.parents]
    return mapping


def _check_applicable(plan: dict) -> None:
    if plan["workflow"].get("kind") != "file":
        raise RecordRefused("public_plan_unsupported_mode")
    for gap in plan["gaps"]:
        if gap["code"] == "node_code_unapproved":
            raise RecordRefused("needs_code_consent")
        if gap["code"] not in DISCLOSED_GAPS:
            raise RecordRefused("plan_blocked")
    if not plan["actions"]:
        raise RecordRefused("nothing_to_apply")


def build_header(plan: Any, *, plan_digest: Callable[[Mapping], str], requested_digest: str,
                 consent: Sequence[str], source: str | os.PathLike, entry_binding: dict,
                 context: AuthenticatedContext, issuer: IssuerIdentity, home_id: str,
                 home_epoch: int, request_id: str, operation_id: str) -> dict:
    """Admit one exact fresh plan. Every refusal happens before any write."""
    plan = verify_public_plan(plan, plan_digest)
    if requested_digest != plan["digest"]:
        raise RecordRefused("plan_changed")
    _check_applicable(plan)
    basis = authority_basis(plan, consent)
    capture = capture_source(source, plan)
    target = target_binding(plan)
    mapping = action_mapping(plan)
    lookup = {"home_id": home_id, "home_epoch": home_epoch, "realm_id": context.realm_id,
              "actor_id": context.actor_id, "original_digest": plan["digest"],
              "source_capture_sha256": binding_sha256(capture),
              "selected_target_binding_sha256": binding_sha256(target),
              "expected_entry_binding_sha256": binding_sha256(entry_binding)}
    header = {
        "schema": ADMISSION_SCHEMA, "operation_id": operation_id, "request_id": request_id,
        "issuer_id": issuer.issuer_id, "issuer_policy_version": issuer.issuer_policy_version,
        "producer_adapter_identity": issuer.producer_adapter_identity,
        "home_id": home_id, "home_epoch": home_epoch,
        "realm_id": context.realm_id, "actor_id": context.actor_id,
        "original_plan": plan, "original_digest": plan["digest"],
        "source_capture": capture, "selected_target_binding": target,
        "expected_entry_binding": entry_binding, "authority_basis": basis,
        "required_grant_bindings": [], "action_mapping": mapping, "lookup_binding": lookup,
    }
    if redact_credential_data(header) != header:
        raise RecordRefused("nonpublic_record")
    return validate_header(header)


def verify_admitted_header(header: dict, *, plan_digest: Callable[[Mapping], str]) -> dict:
    """Re-derive what the issuer must have derived; any substitution refuses."""
    validate_header(header)
    plan = header["original_plan"]
    try:
        actual = plan_digest(plan)
    except (ValueError, TypeError):
        raise RecordRefused("original_plan_integrity_mismatch") from None
    if actual != plan.get("digest") or actual != header["original_digest"]:
        raise RecordRefused("original_plan_integrity_mismatch")
    verify_public_plan(plan, plan_digest)
    if action_mapping(plan) != header["action_mapping"]:
        raise RecordRefused("original_action_mapping_mismatch")
    if target_binding(plan) != header["selected_target_binding"]:
        raise RecordRefused("immutable_header_mismatch")
    if header["required_grant_bindings"] != []:
        raise RecordRefused("grant_linearization_unproved")
    if header["authority_basis"].get("p56_records") != plan["inputs"]["approvals"]:
        raise RecordRefused("authority_origin_substitution")
    return header
