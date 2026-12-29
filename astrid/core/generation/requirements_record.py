"""RS1.5 action record: closed admission/event records and derived progress.

This module is the data contract of Plan 90 RS1.5 (astrid-dev ``65b5deba``,
sections 3, 5 and 11.3-11.6). It has no I/O and grants no authority:

* ``canonical`` and ``strict_loads`` implement the draft encoding profile:
  sorted keys, compact separators, ASCII escapes, no non-finite numbers, no
  duplicate keys, no BOM or invalid UTF-8, and every section 11.4 limit.
* Header and event integrity hashes are domain separated. They detect altered
  bytes; they never prove who issued a record or that it is current. The
  original producer digest ``D0`` is never replaced or reinterpreted here.
* ``derive_progress`` rebuilds apply progress only from a complete, contiguous,
  hash-chained event history and refuses every transition the contract does
  not name. A ``done`` state means "verified evidence was recorded"; callers
  must still reverify the effect before skipping work.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

ADMISSION_SCHEMA = "astrid.requirements-admission.draft1"
EVENT_SCHEMA = "astrid.requirements-event.draft1"
CUSTODY_SCHEMA = "astrid.requirements-custody.draft1"
LOOKUP_DOMAIN = "astrid.requirements-lookup.draft1"
ACTION_DOMAIN = "astrid.requirements-action.draft1"

LIMITS = {
    "admission_bytes": 2_097_152,
    "original_plan_bytes": 1_048_576,
    "event_bytes": 65_536,
    "journal_bytes": 8_388_608,
    "events": 8_192,
    "actions": 256,
    "attempts_per_action": 16,
    "nesting_depth": 32,
    "container_members": 4_096,
    "string_utf8_bytes": 4_096,
    "identifier_utf8_bytes": 256,
}
MAX_COUNTER = 2**53 - 1

EVENT_KINDS = (
    "admitted", "action_started", "action_verified", "action_failed",
    "action_indeterminate", "restart_required", "restart_observed",
    "recovery_observed", "publication_prepared", "publication_observed",
)
RECOVERY_OUTCOMES = (
    "independently_verified_completion", "independently_established_safe_retry",
    "historic_publication",
)
RETRY_DISPOSITIONS = (
    "not_applicable", "verify_if_interrupted", "reverify_then_skip", "safe_retry",
    "manual_recovery", "await_restart",
)
ACTION_STATES = ("pending", "running", "done", "failed", "blocked", "indeterminate")

HEADER_FIELDS = (
    "schema", "operation_id", "request_id", "issuer_id", "issuer_policy_version",
    "producer_adapter_identity", "home_id", "home_epoch", "realm_id", "actor_id",
    "original_plan", "original_digest", "source_capture", "selected_target_binding",
    "expected_entry_binding", "authority_basis", "required_grant_bindings",
    "action_mapping", "lookup_binding",
)
ENVELOPE_FIELDS = ("header", "header_sha256", "custody_receipt_ref")
EVENT_FIELDS = (
    "schema", "operation_id", "home_id", "home_epoch", "realm_id", "actor_id",
    "header_sha256", "original_digest", "sequence", "previous_event_sha256", "event",
    "action_ref", "attempt", "input_identity_ref", "target_binding_ref", "writer_ref",
    "evidence_refs", "known_effects", "bounded_error_code", "retry_disposition",
    "event_sha256",
)
ACTION_FIELDS = ("action_ref", "original_index", "requirement_id", "kind", "descriptor",
                 "requirement_sha256", "depends_on")
LOOKUP_FIELDS = ("home_id", "home_epoch", "realm_id", "actor_id", "original_digest",
                 "source_capture_sha256", "selected_target_binding_sha256",
                 "expected_entry_binding_sha256")

_HEX32 = re.compile(r"[0-9a-f]{32}")
_SHA = re.compile(r"[0-9a-f]{64}")
_CODE = re.compile(r"[a-z][a-z0-9_]{0,127}")


class RecordRefused(ValueError):
    """A fixed, value-free refusal code. No record content is echoed."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _string_bytes(value: str) -> int:
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError:  # lone surrogate escapes
        raise RecordRefused("invalid_record_encoding") from None


def check_bounds(value: Any, *, _depth: int = 1) -> None:
    """Apply type, depth, member and string bounds to a decoded JSON value."""
    if value is None or type(value) in (bool, int):
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise RecordRefused("nonfinite_number")
        return
    if type(value) is str:
        if _string_bytes(value) > LIMITS["string_utf8_bytes"]:
            raise RecordRefused("record_limit_exceeded")
        return
    if type(value) not in (list, dict):
        raise RecordRefused("invalid_record_shape")
    if _depth > LIMITS["nesting_depth"]:
        raise RecordRefused("record_limit_exceeded")
    if len(value) > LIMITS["container_members"]:
        raise RecordRefused("record_limit_exceeded")
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise RecordRefused("invalid_record_shape")
            check_bounds(key)
            check_bounds(item, _depth=_depth + 1)
    else:
        for item in value:
            check_bounds(item, _depth=_depth + 1)


def canonical(value: Any) -> bytes:
    check_bounds(value)
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                          allow_nan=False).encode("ascii")
    except (TypeError, ValueError):
        raise RecordRefused("invalid_record_shape") from None


def domain_sha256(domain: str, value: Any) -> str:
    return hashlib.sha256(domain.encode("ascii") + b"\0" + canonical(value)).hexdigest()


def strict_loads(raw: bytes, *, limit: int) -> Any:
    """Decode one complete JSON value under the draft profile, or refuse."""
    if type(raw) is not bytes:
        raise RecordRefused("invalid_record_encoding")
    if len(raw) > limit:
        raise RecordRefused("record_limit_exceeded")
    if raw.startswith(b"\xef\xbb\xbf"):
        raise RecordRefused("invalid_record_encoding")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise RecordRefused("invalid_record_encoding") from None

    def pairs(items):
        result = {}
        for key, item in items:
            if key in result:
                raise RecordRefused("duplicate_key")
            result[key] = item
        return result

    def nonfinite(_name):
        raise RecordRefused("nonfinite_number")

    def finite(text_value):
        number = float(text_value)
        if not math.isfinite(number):
            raise RecordRefused("nonfinite_number")
        return number

    try:
        value = json.loads(text, object_pairs_hook=pairs, parse_constant=nonfinite,
                           parse_float=finite)
    except RecordRefused:
        raise
    except (ValueError, RecursionError):
        raise RecordRefused("invalid_record_frame") from None
    check_bounds(value)
    return value


def new_hex_id(random_bytes: bytes) -> str:
    if type(random_bytes) is not bytes or len(random_bytes) != 16:
        raise RecordRefused("invalid_identity_encoding")
    return random_bytes.hex()


def check_counter(value: Any, *, minimum: int = 0) -> int:
    if type(value) is not int:
        raise RecordRefused("wrong_counter_type")
    if not minimum <= value <= MAX_COUNTER:
        raise RecordRefused("counter_out_of_range")
    return value


def check_hex32(value: Any) -> str:
    if value is None:
        raise RecordRefused("invalid_record_shape")
    if type(value) is not str or not _HEX32.fullmatch(value):
        raise RecordRefused("invalid_identity_encoding")
    return value


def check_sha(value: Any) -> str:
    if value is None:
        raise RecordRefused("invalid_record_shape")
    if type(value) is not str or not _SHA.fullmatch(value):
        raise RecordRefused("invalid_identity_encoding")
    return value


def check_identifier(value: Any) -> str:
    if value is None:
        raise RecordRefused("invalid_record_shape")
    if (type(value) is not str or not value or value != value.strip()
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise RecordRefused("invalid_identity_encoding")
    if _string_bytes(value) > LIMITS["identifier_utf8_bytes"]:
        raise RecordRefused("record_limit_exceeded")
    return value


def check_code(value: Any) -> str:
    if value is None:
        raise RecordRefused("invalid_record_shape")
    if type(value) is not str or not _CODE.fullmatch(value):
        raise RecordRefused("invalid_identity_encoding")
    return value


def _closed(value: Any, fields: tuple[str, ...], *, schema: str | None = None) -> dict:
    if type(value) is not dict:
        raise RecordRefused("invalid_record_shape")
    if schema is not None and value.get("schema") != schema:
        raise RecordRefused("unsupported_closed_record")
    if set(value) != set(fields):
        missing = set(fields) - set(value)
        raise RecordRefused("invalid_record_shape" if missing else "unsupported_closed_record")
    return value


def action_ref(original_digest: str, index: int, requirement_id: str, kind: str,
               descriptor: dict) -> str:
    """Stable original-intent reference; it never changes across attempts."""
    return domain_sha256(ACTION_DOMAIN, {"approved_digest": original_digest, "index": index,
                                         "requirement": requirement_id, "kind": kind,
                                         "descriptor": descriptor})


def schedule(mapping: list[dict]) -> list[str]:
    """Frozen deterministic order: original index order, after dependencies.

    The schedule only orders the admitted intents. It cannot add, drop or
    rewrite an action, and a dependency cycle or unknown reference refuses.
    """
    refs = [row["action_ref"] for row in mapping]
    known = set(refs)
    for row in mapping:
        if (len(set(row["depends_on"])) != len(row["depends_on"])
                or any(check_sha(dep) not in known or dep == row["action_ref"] for dep in row["depends_on"])):
            raise RecordRefused("original_action_mapping_mismatch")
    placed: list[str] = []
    remaining = list(mapping)
    while remaining:
        ready = next((row for row in remaining if all(dep in placed for dep in row["depends_on"])), None)
        if ready is None:
            raise RecordRefused("original_action_mapping_mismatch")
        placed.append(ready["action_ref"])
        remaining.remove(ready)
    return placed


def header_sha256(header: dict) -> str:
    return domain_sha256(ADMISSION_SCHEMA, header)


def lookup_key(lookup_binding: dict) -> str:
    return domain_sha256(LOOKUP_DOMAIN, lookup_binding)


def validate_header(header: Any) -> dict:
    """Closed admission header shape and bounds; authority is checked elsewhere."""
    _closed(header, HEADER_FIELDS, schema=ADMISSION_SCHEMA)
    check_hex32(header["operation_id"])
    check_hex32(header["request_id"])
    check_hex32(header["home_id"])
    check_counter(header["home_epoch"], minimum=1)
    for name in ("issuer_id", "issuer_policy_version", "producer_adapter_identity",
                 "realm_id", "actor_id"):
        check_identifier(header[name])
    check_sha(header["original_digest"])
    for name in ("original_plan", "source_capture", "selected_target_binding",
                 "expected_entry_binding", "authority_basis", "lookup_binding"):
        if type(header[name]) is not dict:
            raise RecordRefused("invalid_record_shape")
    if len(canonical(header["original_plan"])) > LIMITS["original_plan_bytes"]:
        raise RecordRefused("record_limit_exceeded")
    if type(header["required_grant_bindings"]) is not list:
        raise RecordRefused("invalid_record_shape")
    mapping = header["action_mapping"]
    if type(mapping) is not list:
        raise RecordRefused("invalid_record_shape")
    if len(mapping) > LIMITS["actions"]:
        raise RecordRefused("record_limit_exceeded")
    refs = set()
    for index, row in enumerate(mapping):
        _closed(row, ACTION_FIELDS)
        check_sha(row["action_ref"])
        check_sha(row["requirement_sha256"])
        if check_counter(row["original_index"]) != index:
            raise RecordRefused("original_action_mapping_mismatch")
        check_identifier(row["requirement_id"])
        if row["kind"] not in ("download_model", "restore_node") or type(row["descriptor"]) is not dict:
            raise RecordRefused("original_action_mapping_mismatch")
        if type(row["depends_on"]) is not list:
            raise RecordRefused("original_action_mapping_mismatch")
        if row["action_ref"] in refs:
            raise RecordRefused("action_set_mismatch")
        refs.add(row["action_ref"])
    schedule(mapping)
    lookup = _closed(header["lookup_binding"], LOOKUP_FIELDS)
    for name in ("home_id",):
        check_hex32(lookup[name])
    check_counter(lookup["home_epoch"], minimum=1)
    for name in ("realm_id", "actor_id"):
        check_identifier(lookup[name])
    for name in ("original_digest", "source_capture_sha256", "selected_target_binding_sha256",
                 "expected_entry_binding_sha256"):
        check_sha(lookup[name])
    expected_lookup = {
        "home_id": header["home_id"], "home_epoch": header["home_epoch"],
        "realm_id": header["realm_id"], "actor_id": header["actor_id"],
        "original_digest": header["original_digest"],
        "source_capture_sha256": domain_sha256(LOOKUP_DOMAIN, header["source_capture"]),
        "selected_target_binding_sha256": domain_sha256(LOOKUP_DOMAIN, header["selected_target_binding"]),
        "expected_entry_binding_sha256": domain_sha256(LOOKUP_DOMAIN, header["expected_entry_binding"]),
    }
    if lookup != expected_lookup:
        raise RecordRefused("immutable_header_mismatch")
    canonical(header)
    return header


def validate_envelope(envelope: Any) -> dict:
    _closed(envelope, ENVELOPE_FIELDS)
    validate_header(envelope["header"])
    if check_sha(envelope["header_sha256"]) != header_sha256(envelope["header"]):
        raise RecordRefused("immutable_header_mismatch")
    check_sha(envelope["custody_receipt_ref"])
    if len(canonical(envelope)) > LIMITS["admission_bytes"]:
        raise RecordRefused("record_limit_exceeded")
    return envelope


def event_sha256(event: dict) -> str:
    return domain_sha256(EVENT_SCHEMA, {key: value for key, value in event.items()
                                        if key != "event_sha256"})


def validate_event(event: Any) -> dict:
    _closed(event, EVENT_FIELDS, schema=EVENT_SCHEMA)
    check_hex32(event["operation_id"])
    check_hex32(event["home_id"])
    check_counter(event["home_epoch"], minimum=1)
    check_identifier(event["realm_id"])
    check_identifier(event["actor_id"])
    check_sha(event["header_sha256"])
    check_sha(event["original_digest"])
    check_counter(event["sequence"])
    if event["sequence"] == 0:
        if event["previous_event_sha256"] is not None:
            raise RecordRefused("chain_binding_mismatch")
    else:
        check_sha(event["previous_event_sha256"])
    if event["event"] not in EVENT_KINDS:
        raise RecordRefused("unsupported_transition")
    if event["action_ref"] is not None:
        check_sha(event["action_ref"])
    check_counter(event["attempt"])
    check_sha(event["input_identity_ref"])
    check_sha(event["target_binding_ref"])
    if event["writer_ref"] is not None:
        check_identifier(event["writer_ref"])
    if type(event["evidence_refs"]) is not list or any(type(row) is not dict for row in event["evidence_refs"]):
        raise RecordRefused("invalid_record_shape")
    if type(event["known_effects"]) is not list:
        raise RecordRefused("invalid_record_shape")
    for effect in event["known_effects"]:
        check_code(effect)
    if event["bounded_error_code"] is not None:
        check_code(event["bounded_error_code"])
    if event["retry_disposition"] not in RETRY_DISPOSITIONS:
        raise RecordRefused("unsupported_transition")
    if event["event"] == "recovery_observed" and (
            len(event["known_effects"]) != 1 or event["known_effects"][0] not in RECOVERY_OUTCOMES):
        raise RecordRefused("unsupported_transition")
    if check_sha(event["event_sha256"]) != event_sha256(event):
        raise RecordRefused("chain_binding_mismatch")
    if len(canonical(event)) > LIMITS["event_bytes"]:
        raise RecordRefused("record_limit_exceeded")
    return event


def new_event(header: dict, header_hash: str, *, sequence: int, previous: str | None,
              kind: str, action: str | None = None, attempt: int = 0,
              writer: str | None = None, evidence: list | None = None,
              effects: list | None = None, error: str | None = None,
              disposition: str = "not_applicable") -> dict:
    """Build one complete event bound to the immutable header and its target."""
    target_ref = domain_sha256(LOOKUP_DOMAIN, header["selected_target_binding"])
    event = {
        "schema": EVENT_SCHEMA, "operation_id": header["operation_id"],
        "home_id": header["home_id"], "home_epoch": header["home_epoch"],
        "realm_id": header["realm_id"], "actor_id": header["actor_id"],
        "header_sha256": header_hash, "original_digest": header["original_digest"],
        "sequence": sequence, "previous_event_sha256": previous, "event": kind,
        "action_ref": action, "attempt": attempt,
        "input_identity_ref": action if action is not None else header_hash,
        "target_binding_ref": target_ref, "writer_ref": writer,
        "evidence_refs": list(evidence or []), "known_effects": list(effects or []),
        "bounded_error_code": error, "retry_disposition": disposition,
    }
    event["event_sha256"] = event_sha256(event)
    return validate_event(event)


def frame_event(event: dict) -> bytes:
    return canonical(validate_event(event)) + b"\n"


def parse_journal(raw: bytes) -> list[dict]:
    """Exact LF-framed canonical events. A torn or non-canonical frame refuses."""
    if type(raw) is not bytes:
        raise RecordRefused("invalid_record_encoding")
    if len(raw) > LIMITS["journal_bytes"]:
        raise RecordRefused("record_limit_exceeded")
    if not raw:
        return []
    if not raw.endswith(b"\n"):
        raise RecordRefused("torn_event_frame")
    lines = raw[:-1].split(b"\n")
    if len(lines) > LIMITS["events"]:
        raise RecordRefused("record_limit_exceeded")
    events = []
    for line in lines:
        if len(line) > LIMITS["event_bytes"]:
            raise RecordRefused("record_limit_exceeded")
        event = validate_event(strict_loads(line, limit=LIMITS["event_bytes"]))
        if canonical(event) != line:
            raise RecordRefused("invalid_record_frame")
        events.append(event)
    return events


@dataclass
class Progress:
    """Derived apply progress. It is never approval or effect evidence."""

    states: dict[str, str]
    attempts: dict[str, int]
    dispositions: dict[str, str]
    evidence: dict[str, list]
    barrier: dict | None
    publication: dict | None
    committed_sequence: int
    committed_event_sha256: str
    phase: str
    restart_evidence: dict[str, list] = field(default_factory=dict)

    def refs(self, *states: str) -> list[str]:
        return [ref for ref, state in self.states.items() if state in states]


def _evidence_matches(row: dict, evidence: list) -> bool:
    """Completion evidence must name the exact approved destination and bytes."""
    if not evidence or type(evidence[0]) is not dict:
        return False
    item = evidence[0]
    descriptor = row["descriptor"]
    if row["kind"] == "download_model":
        return (item.get("kind") == "model_bytes" and item.get("destination") == descriptor.get("destination")
                and type(item.get("size_bytes")) is int and isinstance(item.get("sha256"), str)
                and _SHA.fullmatch(item["sha256"]) is not None)
    return (item.get("kind") == "node_checkout" and item.get("destination") == descriptor.get("destination")
            and type(item.get("observation")) is dict and item["observation"].get("state") == "present")


def derive_progress(header: dict, events: list[dict]) -> Progress:
    """Rebuild progress from the complete history, refusing any illegal step."""
    validate_header(header)
    header_hash = header_sha256(header)
    mapping = {row["action_ref"]: row for row in header["action_mapping"]}
    states = {ref: "pending" for ref in mapping}
    attempts = {ref: 0 for ref in mapping}
    dispositions: dict[str, str] = {}
    evidence: dict[str, list] = {}
    restart_evidence: dict[str, list] = {}
    barrier = None
    publication = None
    if not events:
        raise RecordRefused("missing_resume_never_fresh")
    previous = None
    for sequence, event in enumerate(events):
        validate_event(event)
        if event["sequence"] != sequence:
            raise RecordRefused("noncontiguous_history")
        if event["previous_event_sha256"] != previous or event["header_sha256"] != header_hash:
            raise RecordRefused("chain_binding_mismatch")
        for name in ("operation_id", "home_id", "home_epoch", "realm_id", "actor_id", "original_digest"):
            if event[name] != header[name]:
                raise RecordRefused("event_context_mismatch")
        if event["target_binding_ref"] != domain_sha256(LOOKUP_DOMAIN, header["selected_target_binding"]):
            raise RecordRefused("event_context_mismatch")
        previous = event["event_sha256"]
        kind, ref, attempt = event["event"], event["action_ref"], event["attempt"]
        if sequence == 0:
            if kind != "admitted" or ref is not None or attempt != 0:
                raise RecordRefused("chain_binding_mismatch")
            continue
        if publication is not None and publication["state"] == "observed":
            raise RecordRefused("terminal_operation_replay")
        if kind in ("admitted",):
            raise RecordRefused("chain_binding_mismatch")
        if kind in ("publication_prepared", "publication_observed") or (
                kind == "recovery_observed" and ref is None):
            if ref is not None or attempt != 0:
                raise RecordRefused("invalid_attempt_transition")
            if kind == "publication_prepared":
                if barrier is not None or any(state != "done" for state in states.values()):
                    raise RecordRefused("postcondition_unverified")
                if len(event["evidence_refs"]) != 1:
                    raise RecordRefused("postcondition_unverified")
                publication = {"state": "prepared", "ref": event["evidence_refs"][0],
                               "sequence": sequence}
            else:
                if kind == "recovery_observed" and event["known_effects"] != ["historic_publication"]:
                    raise RecordRefused("unsupported_transition")
                if publication is None or event["evidence_refs"] != [publication["ref"]]:
                    raise RecordRefused("publication_unverifiable")
                publication = {**publication, "state": "observed", "sequence": sequence}
            continue
        if ref not in mapping:
            raise RecordRefused("action_set_mismatch")
        if publication is not None:
            raise RecordRefused("terminal_operation_replay")
        row, state = mapping[ref], states[ref]
        if kind == "action_started":
            retry = state == "failed" and dispositions.get(ref) == "safe_retry"
            if state != "pending" and not retry:
                raise RecordRefused("invalid_attempt_transition")
            if attempt != attempts[ref] + 1:
                raise RecordRefused("invalid_attempt_transition")
            if attempt > LIMITS["attempts_per_action"]:
                raise RecordRefused("record_limit_exceeded")
            if barrier is not None or any(states[dep] != "done" for dep in row["depends_on"]):
                raise RecordRefused("invalid_attempt_transition")
            states[ref], attempts[ref] = "running", attempt
            dispositions.pop(ref, None)
            continue
        if kind in ("action_verified", "action_failed", "action_indeterminate") and state != "running":
            raise RecordRefused("missing_durable_intent")
        if attempt != attempts[ref] or attempt == 0:
            raise RecordRefused("invalid_attempt_transition")
        if kind == "action_verified":
            if not _evidence_matches(row, event["evidence_refs"]) or not event["known_effects"]:
                raise RecordRefused("postcondition_unverified")
            states[ref], evidence[ref] = "done", event["evidence_refs"]
        elif kind in ("action_failed", "action_indeterminate"):
            if kind == "action_failed" and event["retry_disposition"] not in ("safe_retry", "manual_recovery"):
                raise RecordRefused("invalid_attempt_transition")
            if kind == "action_indeterminate" and event["retry_disposition"] != "manual_recovery":
                raise RecordRefused("invalid_attempt_transition")
            states[ref] = "failed" if kind == "action_failed" else "indeterminate"
            dispositions[ref] = event["retry_disposition"]
        elif kind == "restart_required":
            if state != "done" or barrier is not None or len(event["evidence_refs"]) != 1:
                raise RecordRefused("restart_not_verified")
            barrier = {"action_ref": ref, "attempt": attempt, "barrier": event["evidence_refs"][0],
                       "sequence": sequence}
        elif kind == "restart_observed":
            if barrier is None or barrier["action_ref"] != ref or not event["evidence_refs"]:
                raise RecordRefused("restart_not_verified")
            restart_evidence[ref] = event["evidence_refs"]
            barrier = None
        elif kind == "recovery_observed":
            if state not in ("running", "indeterminate"):
                raise RecordRefused("unsupported_transition")
            outcome = event["known_effects"][0]
            if outcome == "independently_verified_completion":
                if not _evidence_matches(row, event["evidence_refs"]):
                    raise RecordRefused("postcondition_unverified")
                states[ref], evidence[ref] = "done", event["evidence_refs"]
            elif outcome == "independently_established_safe_retry":
                states[ref], dispositions[ref] = "failed", "safe_retry"
            else:
                raise RecordRefused("unsupported_transition")
        else:  # pragma: no cover - EVENT_KINDS is closed above
            raise RecordRefused("unsupported_transition")
    if publication is not None and publication["state"] == "observed":
        phase = "terminal"
    elif publication is not None:
        phase = "publication_prepared"
    elif barrier is not None:
        phase = "restart_required"
    elif any(state in ("running", "indeterminate") for state in states.values()):
        phase = "uncertain"
    elif len(events) == 1:
        phase = "admitted"
    else:
        phase = "in_progress"
    return Progress(states=states, attempts=attempts, dispositions=dispositions,
                    evidence=evidence, barrier=barrier, publication=publication,
                    committed_sequence=len(events) - 1, committed_event_sha256=previous,
                    phase=phase, restart_evidence=restart_evidence)
