"""Plan 90 RS1.5: the action record format and the protected receiver.

Format (F01-F12), resource bounds (B01-B22), append-only history (J01-J07),
custody identity (I01-I08), lookup (L01-L09), rollback/loss (R01-R08) and the
issuance crash window (C01) from the custody fixture of astrid-dev
``65b5deba``. Records are synthetic here; the producer-backed path is in
``test_rs15_resume_contract.py``.

The POSIX owner/mode/symlink custody checks are the protected boundary that
is proven on Linux hosted CI only (owner decision B). macOS and Windows run
the remaining tests as a beta and never claim that proof.
"""
from __future__ import annotations

import json
import os
import shutil

import pytest

from astrid.core.generation import requirements_custody as custody
from astrid.core.generation.requirements_admission import AuthenticatedContext, IssuerIdentity
from astrid.core.generation.requirements_custody import OperationHome, request_sha256
from astrid.core.generation.requirements_record import (
    ADMISSION_SCHEMA,
    LIMITS,
    LOOKUP_DOMAIN,
    MAX_COUNTER,
    RecordRefused,
    action_ref,
    canonical,
    check_bounds,
    check_identifier,
    derive_progress,
    domain_sha256,
    header_sha256,
    new_event,
    parse_journal,
    strict_loads,
    validate_event,
    validate_header,
)

# The protected custody boundary is proven on Linux hosted CI only (owner
# decision B); macOS and Windows are a beta (#4680). Declared registry lane.
LINUX_ONLY = pytest.mark.linux_native
ISSUER = IssuerIdentity("astrid-agent.requirements-admission", "rs1.5-draft1", "sha256:" + "f" * 64)
CONTEXT = AuthenticatedContext("realm-1", "actor-1", "session-1")


def _refused(code, call, *args, **kwargs):
    with pytest.raises(RecordRefused) as exc:
        call(*args, **kwargs)
    assert exc.value.code == code, exc.value.code
    return exc.value


def _header(*, actions=2, home_id="c" * 32, operation="a" * 32, request="b" * 32, digest="d" * 64,
            realm="realm-1", actor="actor-1", root="/target/one", entry="mine", plan=None):
    mapping = []
    for index in range(actions):
        descriptor = {"kind": "download_model", "destination": f"/target/one/models/m{index}.bin",
                      "requirement": f"model:{index}", "who": "agent"}
        mapping.append({"action_ref": action_ref(digest, index, f"model:{index}", "download_model", descriptor),
                        "original_index": index, "requirement_id": f"model:{index}",
                        "kind": "download_model", "descriptor": descriptor,
                        "requirement_sha256": "e" * 64, "depends_on": []})
    source = {"kind": "json_file", "members": []}
    target = {"target": {"placement_class": "local", "root": root}, "target_observed": {}}
    entry_binding = {"entries_root": "/entries", "entry_id": entry, "selected": {"state": "absent"}}
    header = {
        "schema": ADMISSION_SCHEMA, "operation_id": operation, "request_id": request,
        "issuer_id": ISSUER.issuer_id, "issuer_policy_version": ISSUER.issuer_policy_version,
        "producer_adapter_identity": ISSUER.producer_adapter_identity,
        "home_id": home_id, "home_epoch": 1, "realm_id": realm, "actor_id": actor,
        "original_plan": plan if plan is not None else {"digest": digest},
        "original_digest": digest, "source_capture": source, "selected_target_binding": target,
        "expected_entry_binding": entry_binding, "authority_basis": {}, "required_grant_bindings": [],
        "action_mapping": mapping,
    }
    header["lookup_binding"] = {
        "home_id": home_id, "home_epoch": 1, "realm_id": realm, "actor_id": actor,
        "original_digest": digest, "source_capture_sha256": domain_sha256(LOOKUP_DOMAIN, source),
        "selected_target_binding_sha256": domain_sha256(LOOKUP_DOMAIN, target),
        "expected_entry_binding_sha256": domain_sha256(LOOKUP_DOMAIN, entry_binding)}
    return header


def _chain(header, steps):
    digest = header_sha256(header)
    events = [new_event(header, digest, sequence=0, previous=None, kind="admitted")]
    for kind, index, attempt, extra in steps:
        ref = None if index is None else header["action_mapping"][index]["action_ref"]
        events.append(new_event(header, digest, sequence=len(events), previous=events[-1]["event_sha256"],
                                kind=kind, action=ref, attempt=attempt, **extra))
    return events


def _model_evidence(header, index):
    return {"evidence": [{"kind": "model_bytes", "sha256": "1" * 64, "size_bytes": 3,
                          "destination": header["action_mapping"][index]["descriptor"]["destination"]}],
            "effects": ["verified_final_model"], "disposition": "reverify_then_skip"}


# -- strict format (F01-F12) -----------------------------------------------------
@pytest.mark.parametrize("raw,code", [
    (b'{"a":1,"a":2}', "duplicate_key"),                                  # F01
    (b'{"a":{"b":1,"b":1}}', "duplicate_key"),                            # F02
    (b'{"a":NaN}', "nonfinite_number"),                                   # F03
    (b'{"a":Infinity}', "nonfinite_number"),
    (b'{"a":-Infinity}', "nonfinite_number"),
    (b'{"a":1e400}', "nonfinite_number"),
    (b'{"a":"\xff"}', "invalid_record_encoding"),                         # F04
    (b'\xef\xbb\xbf{"a":1}', "invalid_record_encoding"),
    (b'{"a":"\\ud800"}', "invalid_record_encoding"),
    (b'{"a":1} {"b":2}', "invalid_record_frame"),                         # F05
    (b'{"a":1', "invalid_record_frame"),
])
def test_strict_record_encoding_refuses(raw, code):
    _refused(code, strict_loads, raw, limit=LIMITS["event_bytes"])


def test_event_frames_versions_counters_and_identities():
    header = _header()
    events = _chain(header, [("action_started", 0, 1, {})])
    framed = b"".join(canonical(event) + b"\n" for event in events)
    assert parse_journal(framed) == events
    _refused("torn_event_frame", parse_journal, framed[:-1])                          # F06
    _refused("invalid_record_frame", parse_journal,
             framed + json.dumps(events[0], indent=1).replace("\n", "").encode() + b"\n")
    base = dict(events[1])
    cases = [
        ({"schema": "astrid.requirements-event.draft2"}, "unsupported_closed_record"),  # F07
        ({"unknown": 1}, "unsupported_closed_record"),
        ({"attempt": True}, "wrong_counter_type"),                                      # F08
        ({"attempt": 1.0}, "wrong_counter_type"),
        ({"sequence": -1}, "counter_out_of_range"),                                     # F09
        ({"sequence": MAX_COUNTER + 1}, "counter_out_of_range"),
        ({"header_sha256": None}, "invalid_record_shape"),                              # F10
        ({"operation_id": "A" * 32}, "invalid_identity_encoding"),                      # F11
        ({"operation_id": "a" * 31}, "invalid_identity_encoding"),
        ({"header_sha256": "g" * 64}, "invalid_identity_encoding"),
        ({"event": "action_skipped"}, "unsupported_transition"),                        # F12
        ({"event": "recovery_observed", "known_effects": ["assumed_fine"]}, "unsupported_transition"),
    ]
    for change, code in cases:
        _refused(code, validate_event, {**base, **change})
    missing = dict(base)
    missing.pop("writer_ref")
    _refused("invalid_record_shape", validate_event, missing)


# -- resource bounds (B01-B22) ---------------------------------------------------
def test_raw_admission_byte_cap_before_decoding():
    limit = LIMITS["admission_bytes"]
    body = b'["' + b'a' * 1000 + b'"' + b',"' + b'a' * 1000 + b'"' * 0
    value = [("a" * 1000) for _ in range(2000)]
    raw = json.dumps(value, separators=(",", ":")).encode()
    padded = raw + b" " * (limit - len(raw))
    assert len(padded) == limit and strict_loads(padded, limit=limit) == value      # B01
    _refused("record_limit_exceeded", strict_loads, padded + b" ", limit=limit)      # B02
    del body


def _plan_of_size(size):
    plan = {"digest": "d" * 64, "pad": []}
    while len(canonical(plan)) < size:
        missing = size - len(canonical(plan))
        plan["pad"].append("x" * max(0, min(4000, missing - 3)))
    assert len(canonical(plan)) == size
    return plan


def test_original_plan_bound():
    limit = LIMITS["original_plan_bytes"]
    validate_header(_header(plan=_plan_of_size(limit)))                               # B03
    _refused("record_limit_exceeded", validate_header, _header(plan=_plan_of_size(limit + 1)))  # B04


def test_event_journal_and_count_bounds():
    header = _header()
    digest = header_sha256(header)

    def sized(target):
        evidence = []
        event = new_event(header, digest, sequence=0, previous=None, kind="admitted")
        while len(canonical(event)) < target:
            missing = target - len(canonical(event))
            evidence.append({"p": "x" * max(0, min(4000, missing - 9))})
            event = {**event, "evidence_refs": evidence}
            event["event_sha256"] = "0" * 64
            from astrid.core.generation.requirements_record import event_sha256
            event["event_sha256"] = event_sha256(event)
        return event

    at_limit = sized(LIMITS["event_bytes"])
    assert len(canonical(at_limit)) == LIMITS["event_bytes"] and validate_event(at_limit)   # B05
    _refused("record_limit_exceeded", validate_event, sized(LIMITS["event_bytes"] + 1))     # B06
    big = b"x" * LIMITS["journal_bytes"]
    with pytest.raises(RecordRefused) as within:                                            # B07
        parse_journal(big)
    assert within.value.code != "record_limit_exceeded"
    _refused("record_limit_exceeded", parse_journal, big + b"x")                            # B08
    with pytest.raises(RecordRefused) as count:                                             # B09
        parse_journal(b"{}\n" * LIMITS["events"])
    assert count.value.code != "record_limit_exceeded"
    _refused("record_limit_exceeded", parse_journal, b"{}\n" * (LIMITS["events"] + 1))       # B10


def test_action_and_attempt_bounds():
    validate_header(_header(actions=LIMITS["actions"]))                                     # B11
    _refused("record_limit_exceeded", validate_header, _header(actions=LIMITS["actions"] + 1))  # B12
    header = _header(actions=1)
    steps = []
    for attempt in range(1, LIMITS["attempts_per_action"] + 1):
        steps.append(("action_started", 0, attempt, {"disposition": "verify_if_interrupted"}))
        steps.append(("action_failed", 0, attempt, {"disposition": "safe_retry"}))
    progress = derive_progress(header, _chain(header, steps))                               # B13
    assert progress.attempts[header["action_mapping"][0]["action_ref"]] == 16
    steps.append(("action_started", 0, LIMITS["attempts_per_action"] + 1, {}))
    _refused("record_limit_exceeded", derive_progress, header, _chain(header, steps))       # B14


def test_depth_member_string_and_identifier_bounds():
    def nested(depth):
        value = []
        for _ in range(depth - 1):
            value = [value]
        return value
    check_bounds(nested(LIMITS["nesting_depth"]))                                           # B15
    _refused("record_limit_exceeded", check_bounds, nested(LIMITS["nesting_depth"] + 1))    # B16
    check_bounds(list(range(LIMITS["container_members"])))                                  # B17
    _refused("record_limit_exceeded", check_bounds, list(range(LIMITS["container_members"] + 1)))  # B18
    check_bounds("é" * (LIMITS["string_utf8_bytes"] // 2))                             # B19
    _refused("record_limit_exceeded", check_bounds, "é" * (LIMITS["string_utf8_bytes"] // 2) + "x")  # B20
    check_identifier("i" * LIMITS["identifier_utf8_bytes"])                                 # B21
    _refused("record_limit_exceeded", check_identifier, "i" * (LIMITS["identifier_utf8_bytes"] + 1))  # B22


# -- append-only history (J01-J07) -----------------------------------------------
def test_history_refuses_illegal_transitions():
    header = _header()
    ok = _chain(header, [("action_started", 0, 1, {}), ("action_verified", 0, 1, _model_evidence(header, 0))])
    progress = derive_progress(header, ok)
    assert progress.states[header["action_mapping"][0]["action_ref"]] == "done"
    assert progress.states[header["action_mapping"][1]["action_ref"]] == "pending"
    _refused("noncontiguous_history", derive_progress, header, [ok[0], ok[2], ok[1]])     # J01
    _refused("noncontiguous_history", derive_progress, header, [ok[0], ok[1], ok[1]])
    wrong = _header(operation="9" * 32)
    _refused("chain_binding_mismatch", derive_progress, wrong, ok)                         # J02
    foreign = [*ok[:2], new_event(_header(realm="realm-2"), header_sha256(header), sequence=2,
                                  previous=ok[1]["event_sha256"], kind="action_verified",
                                  action=header["action_mapping"][0]["action_ref"], attempt=1,
                                  **_model_evidence(header, 0))]
    _refused("event_context_mismatch", derive_progress, header, foreign)                   # J03
    _refused("missing_durable_intent", derive_progress, header,                            # J04
             _chain(header, [("action_verified", 0, 1, _model_evidence(header, 0))]))
    _refused("missing_durable_intent", derive_progress, header,
             _chain(header, [("action_verified", 0, 0, _model_evidence(header, 0))]))
    _refused("invalid_attempt_transition", derive_progress, header,
             _chain(header, [("action_started", 0, 1, {}), ("action_verified", 0, 2, _model_evidence(header, 0))]))
    _refused("postcondition_unverified", derive_progress, header,                          # J05
             _chain(header, [("action_started", 0, 1, {}), ("action_verified", 0, 1, {"effects": ["done"]})]))
    elsewhere = _model_evidence(header, 0)
    elsewhere["evidence"][0]["destination"] = "/elsewhere/m0.bin"
    _refused("postcondition_unverified", derive_progress, header,
             _chain(header, [("action_started", 0, 1, {}), ("action_verified", 0, 1, elsewhere)]))
    _refused("invalid_attempt_transition", derive_progress, header,                        # J06
             _chain(header, [("action_started", 0, 2, {})]))
    _refused("invalid_attempt_transition", derive_progress, header,
             _chain(header, [("action_started", 0, 1, {}),
                             ("action_failed", 0, 1, {"disposition": "manual_recovery"}),
                             ("action_started", 0, 2, {})]))
    done = [("action_started", 0, 1, {}), ("action_verified", 0, 1, _model_evidence(header, 0)),
            ("action_started", 1, 1, {}), ("action_verified", 1, 1, _model_evidence(header, 1))]
    ref = {"evidence": [{"kind": "publication", "receipt_sha256": "2" * 64}]}
    _refused("postcondition_unverified", derive_progress, header,
             _chain(header, [*done[:2], ("publication_prepared", None, 0, ref)]))
    published = [*done, ("publication_prepared", None, 0, ref), ("publication_observed", None, 0, ref)]
    assert derive_progress(header, _chain(header, published)).phase == "terminal"
    _refused("terminal_operation_replay", derive_progress, header,                         # J07
             _chain(header, [*published, ("action_started", 1, 2, {})]))
    _refused("restart_not_verified", derive_progress, header,
             _chain(header, [("action_started", 0, 1, {}), ("restart_required", 0, 1, {})]))
    barrier = {"evidence": [{"kind": "restart", "prior_process": "p1"}], "disposition": "await_restart"}
    _refused("invalid_attempt_transition", derive_progress, header,
             _chain(header, [*done[:2], ("restart_required", 0, 1, barrier), ("action_started", 1, 1, {})]))


# -- the receiver ----------------------------------------------------------------
@pytest.fixture
def home(tmp_path):
    root = tmp_path.resolve()
    (root / "custody").mkdir()
    (root / "witness-parent").mkdir()
    home_root, witness_root = root / "custody" / "home", root / "witness-parent" / "witness"
    home_id = OperationHome.enroll(home_root, witness_root, issuer=ISSUER)
    opened = OperationHome.open(home_root, witness_root, home_id=home_id, home_epoch=1,
                                context=CONTEXT, issuer=ISSUER)
    opened.test_root = root
    return opened


def _reopen(home, **changes):
    options = {"home_id": home.home_id, "home_epoch": 1, "context": CONTEXT, "issuer": ISSUER, **changes}
    return OperationHome.open(home.home_root, home.witness_root, **options)


def _issue(home, **kwargs):
    header = _header(home_id=home.home_id, **kwargs)
    return home.issue(header), header


def test_enrollment_is_explicit_and_never_automatic(home, tmp_path):
    root = home.test_root
    _refused("home_already_provisioned", OperationHome.enroll, home.home_root, home.witness_root, issuer=ISSUER)
    _refused("untrusted_home", OperationHome.enroll, root / "a", root / "a" / "witness", issuer=ISSUER)
    _refused("untrusted_home", OperationHome.open, root / "never", home.witness_root, home_id=home.home_id,
             home_epoch=1, context=CONTEXT, issuer=ISSUER)
    assert not (root / "never").exists()
    view = home.custody_view(None)
    assert view["issuance_state"] == "never_issued" and view["operation_id"] is None


def test_issuance_lookup_replay_and_resource_conflicts(home):
    envelope, header = _issue(home)
    operation = header["operation_id"]
    loaded = home.load(operation)
    assert loaded.envelope == envelope and loaded.progress.phase == "admitted"
    assert home.lookup("resume", lookup_binding=header["lookup_binding"]) == ("resume", operation)
    replay = home.lookup("initial", lookup_binding=header["lookup_binding"], request_id=header["request_id"],
                         request_hash=request_sha256(header))
    assert replay == ("replay", operation)                                                   # P03
    _refused("request_conflict", home.lookup, "initial", lookup_binding=header["lookup_binding"],
             request_id=header["request_id"], request_hash="0" * 64)
    _refused("fresh_reset_forbidden", home.lookup, "initial", lookup_binding=header["lookup_binding"],
             request_id="e" * 32, request_hash="0" * 64)                                     # L05
    other = _header(home_id=home.home_id, operation="7" * 32, request="8" * 32, digest="9" * 64)
    _refused("operation_already_claimed", home.issue, other)                                 # L07
    _refused("missing_resume_never_fresh", home.lookup, "resume",                            # L01
             lookup_binding=other["lookup_binding"])
    collision = _header(home_id=home.home_id, request="6" * 32, digest="5" * 64, root="/target/two",
                        entry="other")
    _refused("operation_id_collision", home.issue, collision)
    assert home.operations_for_digest(header["original_digest"]) == [operation]


def test_terminal_operation_is_historical_not_new(home):
    _, header = _issue(home, actions=1)
    operation = header["operation_id"]
    evidence = _model_evidence(header, 0)
    ref = [{"kind": "publication", "receipt_sha256": "2" * 64}]
    home.append(operation, "action_started", action=header["action_mapping"][0]["action_ref"], attempt=1)
    home.append(operation, "action_verified", action=header["action_mapping"][0]["action_ref"], attempt=1,
                **evidence)
    home.append(operation, "publication_prepared", evidence=ref)
    home.append(operation, "publication_observed", evidence=ref)
    assert home.custody_view(operation)["issuance_state"] == "terminal"
    _refused("completed_operation_not_new", home.lookup, "initial",                           # L06
             lookup_binding=header["lookup_binding"], request_id="e" * 32, request_hash="0" * 64)
    _refused("terminal_operation_replay", home.append, operation, "action_started",
             action=header["action_mapping"][0]["action_ref"], attempt=2)
    # A terminal claim releases the resources for a new, separately admitted request.
    home.issue(_header(home_id=home.home_id, operation="7" * 32, request="8" * 32, digest="9" * 64))


def test_issuer_home_realm_and_actor_must_match(home):
    _, header = _issue(home)
    operation = header["operation_id"]
    other_issuer = IssuerIdentity(ISSUER.issuer_id, ISSUER.issuer_policy_version, "sha256:" + "0" * 64)
    _refused("untrusted_issuer", _reopen, home, issuer=other_issuer)                         # I01
    claimed = _header(home_id=home.home_id, operation="7" * 32, request="8" * 32, digest="9" * 64,
                      root="/target/two", entry="other")
    claimed["issuer_id"] = "someone-else"
    _refused("untrusted_issuer", home.issue, claimed)
    _refused("untrusted_home", _reopen, home, home_id="0" * 32)                              # I02
    _refused("untrusted_home", _reopen, home, home_epoch=2)                                  # R08
    _refused("foreign_realm", _reopen(home, context=AuthenticatedContext(                    # I04
        "realm-2", "actor-1", "s")).load, operation)
    _refused("foreign_actor", _reopen(home, context=AuthenticatedContext(                    # I05
        "realm-1", "actor-2", "s")).load, operation)
    same = _reopen(home, context=AuthenticatedContext("realm-1", "actor-1", "new-session"))
    assert same.load(operation).header == header
    _refused("loss_reset_forbidden", home.lookup, "resume",
             lookup_binding={**header["lookup_binding"], "home_epoch": 2})


def test_copied_or_source_authored_records_never_authorize(home, tmp_path):
    _, header = _issue(home)
    operation = header["operation_id"]
    second_home = tmp_path.resolve() / "second"
    second_home.mkdir()
    other_id = OperationHome.enroll(second_home / "home", second_home / "witness", issuer=ISSUER)
    other = OperationHome.open(second_home / "home", second_home / "witness", home_id=other_id,
                               home_epoch=1, context=CONTEXT, issuer=ISSUER)
    shutil.copytree(home.home_root / "operations" / operation, other.home_root / "operations" / operation)
    _refused("foreign_home", other.load, operation)                                          # I03
    directory = home.home_root / "operations" / operation
    receipt = json.loads((directory / "receipt.json").read_bytes())
    receipt["mac"] = "0" * 64
    forged = canonical(receipt)
    (directory / "receipt.json").write_bytes(forged)
    _refused("not_typed_issuance_authority", home.load, operation)                           # I08
    envelope = json.loads((directory / "admission.json").read_bytes())
    envelope["header"]["authority_basis"] = {"origin": "source_authored"}
    envelope["header_sha256"] = header_sha256(envelope["header"])
    (directory / "admission.json").write_bytes(canonical(envelope))
    _refused("immutable_issuance_mismatch", home.load, operation)                            # H02/H03


def _append_one(home, header):
    return home.append(header["operation_id"], "action_started",
                       action=header["action_mapping"][0]["action_ref"], attempt=1)


def test_rollback_and_loss_are_refused_against_the_witness(home):
    _, header = _issue(home)
    operation = header["operation_id"]
    journal = home.home_root / "operations" / operation / "journal.jsonl"
    before = journal.read_bytes()
    index_before = (home.home_root / "index.json").read_bytes()
    _append_one(home, header)
    after = journal.read_bytes()
    journal.write_bytes(before)
    _refused("history_rollback", home.load, operation)                                       # R01/R02/R04
    journal.write_bytes(after + after.splitlines(keepends=True)[-1])
    _refused("uncommitted_or_forged_tail", home.load, operation)                             # R05
    journal.write_bytes(after[:-1])
    _refused("torn_event_frame", home.load, operation)
    journal.write_bytes(after)
    assert home.load(operation).progress.phase == "uncertain"
    (home.home_root / "index.json").write_bytes(json.dumps(
        {**json.loads(index_before), "lookups": {}}).encode())
    _refused("rollback_not_absence", home.lookup, "initial",                                 # L08
             lookup_binding=header["lookup_binding"], request_id="e" * 32, request_hash="0" * 64)
    (home.home_root / "index.json").unlink()
    _refused("lost_index", home.lookup, "resume", lookup_binding=header["lookup_binding"])   # L02
    (home.home_root / "index.json").write_bytes(index_before)
    (home.witness_root / "witness.json").unlink()
    _refused("currentness_unproved", home.lookup, "initial",                                 # R03/L09
             lookup_binding=header["lookup_binding"], request_id="e" * 32, request_hash="0" * 64)
    _refused("currentness_unproved", home.load, operation)


def test_lost_or_reinitialized_keys_are_not_a_new_home(home):
    _, header = _issue(home)
    (home.witness_root / "witness.key").unlink()
    _refused("lost_custody_not_new_home", _reopen, home)
    os.chmod(home.witness_root, 0o700)
    payload = os.urandom(32)
    fd = os.open(home.witness_root / "witness.key", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.write(fd, payload)
    os.close(fd)
    _refused("lost_custody_not_new_home", _reopen, home)                                     # R06


def test_issuance_crash_windows_stay_frozen_until_explicit_recovery(home, monkeypatch):
    header = _header(home_id=home.home_id)
    real = custody._write_new
    calls = []

    def crash_after_prepare(path, data):
        calls.append(path.name)
        if path.name == "admission.json":
            raise KeyboardInterrupt
        return real(path, data)

    with pytest.MonkeyPatch.context() as faults:
        faults.setattr(custody, "_write_new", crash_after_prepare)
        with pytest.raises(KeyboardInterrupt):
            home.issue(header)
    _refused("reserved_incomplete_admission", home.lookup, "initial",                         # C01
             lookup_binding=header["lookup_binding"], request_id=header["request_id"],
             request_hash=request_sha256(header))
    _refused("custody_transition_pending", home.finalize_pending, recovery_authorized=False)
    _refused("reserved_incomplete_admission", home.finalize_pending, recovery_authorized=True)
    _refused("reserved_incomplete_admission", home.issue, header)


def test_commit_before_finalize_needs_explicit_bookkeeping(home):
    _, header = _issue(home)
    operation = header["operation_id"]
    real = OperationHome._write_witness
    seen = []

    def crash_on_finalize(self, state):
        seen.append(state["pending"])
        if state["pending"] is None:
            raise KeyboardInterrupt
        return real(self, state)

    with pytest.MonkeyPatch.context() as faults:
        faults.setattr(OperationHome, "_write_witness", crash_on_finalize)
        with pytest.raises(KeyboardInterrupt):
            _append_one(home, header)
    _refused("custody_transition_pending", home.load, operation)
    _refused("custody_transition_pending", home.finalize_pending, recovery_authorized=False)
    assert home.finalize_pending(recovery_authorized=True) == "finalized"
    assert home.load(operation).progress.committed_sequence == 1


# -- protected boundary (Linux hosted CI only) --------------------------------------
@LINUX_ONLY
def test_linux_custody_is_owner_only_and_never_follows_symlinks(home, monkeypatch):
    _, header = _issue(home)
    operation = header["operation_id"]
    for path in (home.home_root, home.witness_root, home.home_root / "operations" / operation):
        assert os.stat(path).st_mode & 0o777 == 0o700
    for path in (home.witness_root / "witness.key", home.witness_root / "receipt.key",
                 home.home_root / "home.json", home.witness_root / "witness.json"):
        assert os.stat(path).st_mode & 0o777 == 0o600
    os.chmod(home.home_root, 0o770)
    _refused("untrusted_home", _reopen, home)
    os.chmod(home.home_root, 0o700)
    os.chmod(home.witness_root / "receipt.key", 0o644)
    _refused("untrusted_home", _reopen, home)
    os.chmod(home.witness_root / "receipt.key", 0o600)
    admission = home.home_root / "operations" / operation / "admission.json"
    os.chmod(admission, 0o640)
    _refused("untrusted_home", home.load, operation)
    os.chmod(admission, 0o600)
    alias = home.test_root / "alias"
    alias.symlink_to(home.home_root.parent, target_is_directory=True)
    _refused("untrusted_home", OperationHome.open, alias / "home", home.witness_root,
             home_id=home.home_id, home_epoch=1, context=CONTEXT, issuer=ISSUER)
    real_key = home.witness_root / "witness.key"
    moved = home.test_root / "moved.key"
    os.replace(real_key, moved)
    real_key.symlink_to(moved)
    _refused("untrusted_home", _reopen, home)
    os.replace(moved, real_key)
    real_uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)
    _refused("untrusted_home", _reopen, home)


@LINUX_ONLY
def test_linux_witness_and_home_are_separate_roots(tmp_path):
    root = tmp_path.resolve()
    _refused("untrusted_home", OperationHome.enroll, root / "home", root / "home" / "witness", issuer=ISSUER)
    _refused("untrusted_home", OperationHome.enroll, root / "witness" / "home", root / "witness", issuer=ISSUER)
    _refused("untrusted_home", OperationHome.enroll, root / "same", root / "same", issuer=ISSUER)
    # Nothing was provisioned by a refused enrollment.
    for path in (root / "home" / "witness", root / "witness", root / "same"):
        assert not path.exists()
