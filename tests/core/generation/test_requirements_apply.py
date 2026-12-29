"""WS-3 coordinator proof using only in-memory action/authority/entry adapters.

Run with pytest on hosted CI, or stdlib unittest where pytest is unavailable.
These are not a production RS1.4/RS1.5/P32/P35 or CLI integration claim.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sys
import unittest
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import patch

from astrid.core.generation.requirements_admission import BETA_NOTICE, boundary_status
from astrid.core.generation.requirements_apply import (
    BETA_REPORT_URL,
    ActionFailed,
    ActionResult,
    ApplyRefused,
    ApprovedSnapshot,
    Authority,
    Event,
    Journal,
    Observation,
    StagedEntry,
    apply_envelope,
    apply_platform,
    apply_requirements,
)


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False)


def sha(value):
    return hashlib.sha256(value).hexdigest()


def plan_digest(plan):
    # The existing v1 all-fields algorithm, including observations/approvals.
    # This fixture callback is not the final real-producer paired proof.
    body = {key: value for key, value in plan.items() if key != "digest"}
    return sha(("vibecomfy.requirements-plan.v1\0" + encoded(body)).encode())


def seal(plan):
    plan["digest"] = plan_digest(plan)
    return plan


def fixture_plan(*, owner="astrid"):
    target = {"root": "/fake/target", "python": "/fake/target/python",
              "comfyui_root": "/fake/target/comfy", "models_root": "/fake/target/models",
              "custom_nodes_root": "/fake/target/comfy/custom_nodes", "owner": owner,
              "placement_class": "attached" if owner == "human" else "local",
              "location": "local", "capacity_bytes": 1000,
              "recipe": {"sha256": "a" * 64, "receipt_sha256": "b" * 64}}
    record = {"repo": "https://example.test/node.git", "commit": "a" * 40,
              "recipe_sha256": "b" * 64, "placement_class": target["placement_class"],
              "approval_sha256": "c" * 64}
    requirements = []
    for index in range(5):
        identity = "node:first" if index == 0 else f"model:{index}"
        destination = ("/fake/target/comfy/custom_nodes/first" if index == 0 else
                       f"/fake/target/models/model-{index}.safetensors")
        kind = "node" if index == 0 else "model"
        action = {"kind": "restore_node" if index == 0 else "download_model",
                  "requirement": identity, "destination": destination, "who": "agent"}
        source = ({"repo": record["repo"], "commit": record["commit"]} if index == 0 else
                  {"url": f"https://example.test/model-{index}",
                   "sha256": sha(f"bytes:{identity}".encode()), "revision": None})
        item = {"id": identity, "kind": kind, "source": source, "destination": destination,
                "size_bytes": 20, "observed": {"state": "missing"}, "action": action}
        if index == 0:
            recipe = {"requirements_txt": None, "pip_no_deps": []}
            item.update(node={**source, **recipe}, recipe=recipe, recipe_sha256="b" * 64,
                        packages=[], source_tree={"tree": "d" * 40},
                        approval={"state": "record_matches", "record": record,
                                  "consent_code": "c" * 12, "runtime_grant": "not_observed"})
            action.update(python=target["python"], install_py="never")
        else:
            item.update(model={"name": f"model-{index}.safetensors", "subdir": "models",
                               **source, "size_bytes": 20},
                        approval={"state": "not_required", "runtime_grant": "not_observed"})
        requirements.append(item)
    return seal({"schema": "vibecomfy.requirements-plan.v1",
                 "workflow": {"kind": "file", "members": [{"name": "workflow.json",
                               "sha256": "e" * 64, "size_bytes": 123}],
                              "semantic": {"schema": "vibecomfy.public-workflow-counts.v1",
                                           "source_semantic_sha256": "f" * 64,
                                           "node_count": 1,
                                           "nodes": [{"index": 0, "public_inputs": []}]}},
                 "target": target,
                 "target_observed": {"root": {"state": "present"},
                                     "python": {"state": "present", "sha256": "d" * 64}},
                 "inputs": {"add": [], "added_node_refs": [], "add_models": [],
                            "approvals": [record]},
                 "requirements": requirements, "gaps": [],
                 "actions": [r["action"] for r in requirements],
                 "bytes": {"download": 100, "known_download": 100, "unknown": [],
                           "additional_disk": 200, "capacity": 1000}})


def mark_completed(plan, ids):
    for item in plan["requirements"]:
        if item["id"] in ids:
            item["observed"] = {"state": "present", "verified": True}
            item["action"]["kind"] = "none"
    plan["actions"] = [r["action"] for r in plan["requirements"] if r["action"]["kind"] != "none"]
    count = len(plan["actions"])
    plan["bytes"].update(download=count * 20, known_download=count * 20,
                         additional_disk=count * 40)
    return seal(plan)


class MemoryIO:
    """Fake exact source, P56 admission, target bytes, journal and F5 transaction.

    reconcile is a fixture oracle for these five fake effects only. It is not
    a proposed production projection or an alternative policy implementation.
    """

    def __init__(self, snapshot):
        self.admitted_snapshot = snapshot
        self.current = snapshot.plan
        self.binding = snapshot.binding
        self.saved = None
        self.effects = {}
        self.executions = []
        self.verified = []
        self.mutations = []
        self.locked = False
        self.lock_entries = 0
        self.observations = 0
        self.blockers = ()
        self.grant_allowed = True
        self.known_records = []
        self.fail_action = None
        self.bad_receipt = False
        self.restart_action = None
        self.live_instance = "before"
        self.live_schema = "f" * 64
        self.stage_bytes = None
        self.stage_valid = True
        self.ready = True
        self.publication = None
        self.receipt_set = None
        self.publish_count = 0
        self.fail_publish = False
        self.crash_after_swap = False
        self.on_lock = None
        self.on_observe = None
        self.on_execute = None
        self.on_stage = None
        self.before_publish = None
        self.on_verify = None
        self.unsafe_retry = False
        # Opt-in for the second-plan proof: the selected entry's published P56
        # record is saved authority, and custody lookup is keyed by snapshot.
        self.entry_authority = False
        self.journals_by_snapshot = False

    def observe(self, snapshot):
        self.observations += 1
        if self.on_observe:
            self.on_observe(self)
        return Observation(encoded(self.current), encoded(self.binding), self.blockers)

    def authorize(self, snapshot, observation, consent):
        nodes = [r for r in snapshot.plan["requirements"] if r["kind"] == "node"]
        offered = {"code=" + r["approval"]["consent_code"] for r in nodes}
        supplied = {s for s in consent if s != "user_env"}
        records = [r["approval"]["record"] for r in nodes]
        known = list(self.known_records)
        if (self.entry_authority and self.receipt_set is not None
                and self.receipt_set.get("selection") == self.binding["selected_entry"]):
            known.extend(self.receipt_set["code_approvals"])
        allowed = supplied <= offered and all(
            r["approval"]["record"] in known
            or "code=" + r["approval"]["consent_code"] in supplied for r in nodes)
        return Authority(encoded(records), encoded(self.binding["grant"]),
                         allowed and self.grant_allowed and snapshot == self.admitted_snapshot)

    @contextmanager
    def lock(self, snapshot):
        self.lock_entries += 1
        if self.on_lock:
            self.on_lock(self)
        self.locked = True
        try:
            yield
        finally:
            self.locked = False

    def load_journal(self, snapshot):
        # A committed revision receipt recovers a crash after the selection CAS.
        saved = self.publication or self.saved
        if self.journals_by_snapshot and saved is not None and saved.snapshot != snapshot:
            return None  # RS1.5 lookup binds the exact approved snapshot (D0)
        return saved

    def reconcile(self, snapshot, current, journal):
        done = {e.action_id for e in journal.events
                if e.status in {"done", "restart_needed", "restart_observed"}}
        expected = mark_completed(snapshot.plan, done)
        return encoded(expected) == current.plan_json

    def expected_receipt(self, action):
        payload = f"bytes:{action.id}".encode()
        return {"action_id": action.id, "sha256": sha(payload), "size_bytes": len(payload),
                "requirement_sha256": sha(action.requirement_json.encode()),
                "destination": action.requirement["destination"]}

    def verify(self, snapshot, action, receipt):
        self.verified.append(action.id)
        if self.on_verify:
            self.on_verify(self)
        content = self.effects.get(action.id)
        return (content is not None and sha(content) == receipt.get("sha256")
                and len(content) == receipt.get("size_bytes")
                and receipt == self.expected_receipt(action))

    def restart_ready(self, snapshot, boundary):
        return (boundary["target"] == snapshot.plan["target"]
                and self.live_instance != boundary["prior_instance"]
                and self.live_schema == boundary["schema_sha256"])

    def retryable(self, snapshot, action, failed):
        # Only this fake model writer's no-final-bytes failure has a qualified
        # retry. No assumption that a failed node/pip action is safe to repeat.
        return action.requirement["kind"] == "model" and not self.unsafe_retry

    def checkpoint(self, journal, *, before_write):
        before_write()
        assert self.locked
        if self.saved:
            assert journal.events[:len(self.saved.events)] == self.saved.events
        self.mutations.append("journal")
        self.saved = journal

    def execute(self, snapshot, action, *, before_write):
        if self.on_execute:
            self.on_execute(self, action)
        before_write()
        assert self.locked
        self.executions.append(action.id)
        self.mutations.append(action.id)
        if action.id == self.fail_action:
            raise ActionFailed("native output password=never-transport-this")
        receipt = self.expected_receipt(action)
        if self.bad_receipt:
            # Bad staged bytes never become loadable or a verified done effect.
            return ActionResult(encoded({**receipt, "sha256": "0" * 64}))
        self.effects[action.id] = f"bytes:{action.id}".encode()
        mark_completed(self.current, {action.id})
        boundary = None
        if action.id == self.restart_action:
            boundary = encoded({"target": snapshot.plan["target"],
                                "prior_instance": "before", "schema_sha256": "f" * 64})
        return ActionResult(encoded(receipt), boundary)

    def stage(self, snapshot, *, before_write):
        before_write()
        assert self.locked
        self.mutations.append("stage")
        self.stage_bytes = encoded({"workflow": snapshot.plan["workflow"],
                                    "inputs": snapshot.plan["inputs"]}).encode()
        if self.on_stage:
            self.on_stage(self)
        return StagedEntry(encoded({"id": "mine", "revision": "new"}), sha(self.stage_bytes),
                           encoded({}))

    def finalize_stage(self, snapshot, stage, journal, *, before_write):
        before_write()
        assert self.locked
        assert len(self.effects) == len(snapshot.plan["actions"])
        self.mutations.append("lock")
        lock = {"requirements": [r["source"] for r in snapshot.plan["requirements"]],
                "observed": {key: {"sha256": sha(content), "size_bytes": len(content)}
                             for key, content in self.effects.items()}}
        return replace(stage, lock_json=encoded(lock))

    def verify_stage(self, snapshot, stage):
        wanted = encoded({"workflow": snapshot.plan["workflow"],
                          "inputs": snapshot.plan["inputs"]}).encode()
        return self.stage_valid and self.stage_bytes == wanted and sha(wanted) == stage.bundle_sha256

    def verify_readiness(self, snapshot):
        return self.ready

    def publish(self, stage, journal, *, expected_selection, before_write):
        if self.before_publish:
            self.before_publish(self)
        before_write()
        assert self.locked
        assert self.binding["selected_entry"] == expected_selection
        if not self.verify_stage(journal.snapshot, stage):
            raise ApplyRefused("staged_bundle_changed")
        publication = journal.publication
        staged_receipts = json.loads(publication.receipts_json)
        if self.fail_publish:
            raise ActionFailed("injected before selection swap")
        # One fake atomic transaction: readers see all of this, or the old set.
        self.binding["selected_entry"] = json.loads(stage.selection_json)
        self.receipt_set = staged_receipts
        self.publication = journal
        self.publish_count += 1
        self.mutations.append("publish")
        if self.crash_after_swap:
            raise OSError("crash after complete atomic publication")

    def verify_publication(self, snapshot, publication):
        return (self.publication is not None
                and self.publication.snapshot == snapshot
                and self.publication.publication == publication
                and self.binding["selected_entry"] == json.loads(publication.selection_json)
                and self.receipt_set == json.loads(publication.receipts_json)
                and self.stage_bytes is not None
                and sha(self.stage_bytes) == publication.bundle_sha256)


class RequirementsApplyTests(unittest.TestCase):
    def setUp(self):
        self.plan = fixture_plan()
        self.snapshot = self.capture(self.plan)
        self.io = MemoryIO(self.snapshot)
        self.consents = ("code=" + "c" * 12,)

    def capture(self, plan, *, grant=None):
        return ApprovedSnapshot.capture(plan, source="/fake/workflow.json",
                                        selected_entry={"id": "mine", "revision": "old"},
                                        grant=grant, plan_digest=plan_digest)

    def apply(self, *, snapshot=None, digest=None, consent=None, platform=None):
        value = snapshot or self.snapshot
        return apply_requirements(value, requested_digest=digest or value.digest,
                                  plan_digest=plan_digest, io=self.io,
                                  consent=self.consents if consent is None else consent,
                                  platform=platform)

    def refuse(self, code, **kwargs):
        writes = list(self.io.mutations)
        with self.assertRaises(ApplyRefused) as caught:
            self.apply(**kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.io.mutations, writes)
        self.assertEqual(self.io.publish_count, 0)
        return caught.exception

    def partial(self):
        self.io.fail_action = "model:2"
        result = self.apply()
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.completed, ("node:first", "model:1"))
        self.assertEqual(result.remaining, ("model:2", "model:3", "model:4"))
        states = {r["id"]: "pending" for r in self.plan["requirements"]}
        for event in result.journal.events:
            states[event.action_id] = event.status
        self.assertEqual(list(states.values()), ["done", "done", "failed", "pending", "pending"])
        self.assertEqual(self.io.binding["selected_entry"], {"id": "mine", "revision": "old"})
        self.assertIsNone(self.io.receipt_set)
        self.io.fail_action = None
        return result

    def test_apply_refuses_unapproved_code(self):
        # The producer's record_matches label and input records grant nothing.
        self.refuse("not_authorized", consent=())
        self.assertEqual(self.io.lock_entries, 0)

    def test_bare_code_is_not_exact_consent(self):
        self.refuse("needs_code_consent", consent=("code",))

    def test_stale_code_is_not_exact_consent(self):
        self.refuse("not_authorized", consent=("code=" + "d" * 12,))

    def test_user_env_does_not_authorize_code(self):
        self.refuse("not_authorized", consent=("user_env",))

    def test_wrong_digest_performs_no_reads_or_writes(self):
        self.refuse("plan_changed", digest="0" * 64)
        self.assertEqual(self.io.observations, 0)

    def test_tampered_snapshot_is_not_rehashed(self):
        changed = self.snapshot.plan
        changed["target"]["python"] = "/fake/other/python"
        self.refuse("invalid_plan", snapshot=replace(self.snapshot, plan_json=encoded(changed)))

    def test_snapshot_is_immutable_and_does_not_alias_input(self):
        self.plan["requirements"][0]["node"]["commit"] = "0" * 40
        exported = self.snapshot.plan
        exported["inputs"]["approvals"].clear()
        self.assertEqual(self.snapshot.plan["requirements"][0]["node"]["commit"], "a" * 40)
        self.assertEqual(len(self.snapshot.plan["inputs"]["approvals"]), 1)

    def test_same_public_digest_cannot_recapture_an_unapproved_entry_binding(self):
        candidate = replace(self.snapshot, binding_json=encoded({
            **self.snapshot.binding, "selected_entry": {"id": "different", "revision": "old"}}))
        self.io.binding = candidate.binding
        self.assertEqual(candidate.digest, self.snapshot.digest)
        self.refuse("not_authorized", snapshot=candidate)

    def test_recognized_credentials_are_refused_without_redaction(self):
        candidate = fixture_plan()
        candidate["workflow"]["semantic"]["password"] = "private"
        seal(candidate)
        with self.assertRaises(ApplyRefused) as caught:
            self.capture(candidate)
        self.assertEqual(caught.exception.code, "nonpublic_record")

    def test_entry_and_python_modes_are_not_admitted(self):
        for mode in ("entry", "python", "memory"):
            with self.subTest(mode=mode):
                plan = fixture_plan()
                plan["workflow"]["kind"] = mode
                with self.assertRaises(ApplyRefused):
                    self.capture(seal(plan))

    def test_conflicting_pins_write_nothing(self):
        plan = self.snapshot.plan
        duplicate = copy.deepcopy(plan["requirements"][0])
        duplicate.update(id="node:other", destination="/fake/target/comfy/custom_nodes/other")
        duplicate["node"]["commit"] = "b" * 40
        duplicate["action"].update(requirement="node:other", destination=duplicate["destination"])
        plan["requirements"].append(duplicate)
        plan["actions"].append(duplicate["action"])
        self.refuse("conflicting_pins", snapshot=self.capture(seal(plan)))

    def test_conflicting_destinations_write_nothing(self):
        plan = self.snapshot.plan
        plan["requirements"][2]["destination"] = plan["requirements"][1]["destination"]
        self.refuse("conflicting_destination", snapshot=self.capture(seal(plan)))

    def test_action_not_bound_to_requirement_is_refused(self):
        plan = self.snapshot.plan
        plan["actions"][0]["destination"] = "/fake/other"
        self.refuse("conflicting_actions", snapshot=self.capture(seal(plan)))

    def test_install_py_is_never_an_action(self):
        plan = self.snapshot.plan
        plan["requirements"][0]["action"]["install_py"] = "run"
        self.refuse("install_script_refused", snapshot=self.capture(seal(plan)))

    def test_manual_action_is_not_executed(self):
        plan = self.snapshot.plan
        plan["requirements"][0]["action"]["kind"] = "manual"
        self.refuse("unsupported_action", snapshot=self.capture(seal(plan)))

    def test_protected_change_unknown_compute_or_capacity_writes_nothing(self):
        for reason in ("protected_change", "compute_unknown", "capacity_unknown", "path_unsafe"):
            with self.subTest(reason=reason):
                self.io.blockers = (reason,)
                self.refuse("not_applicable")

    def test_human_environment_needs_separate_user_env_consent(self):
        self.snapshot = self.capture(fixture_plan(owner="human"))
        self.io = MemoryIO(self.snapshot)
        self.refuse("needs_user_env_consent")
        result = self.apply(consent=(*self.consents, "user_env"))
        self.assertEqual(result.status, "ready")

    def test_known_exact_p56_record_avoids_a_new_code_flag(self):
        self.io.known_records = self.snapshot.plan["inputs"]["approvals"]
        self.assertEqual(self.apply(consent=()).status, "ready")

    def test_same_digest_resumes_only_three_remaining_actions(self):
        first = self.partial()
        saved_events = first.journal.events
        old_count = len(self.io.executions)
        self.io.verified.clear()
        result = self.apply()
        self.assertEqual(result.status, "ready")
        self.assertEqual(self.io.executions[old_count:], ["model:2", "model:3", "model:4"])
        self.assertIn("node:first", self.io.verified)
        self.assertIn("model:1", self.io.verified)
        self.assertEqual(result.journal.events[:len(saved_events)], saved_events)
        self.assertEqual(result.journal.snapshot, self.snapshot)
        self.assertEqual(self.io.receipt_set["approved_plan"], self.snapshot.plan)
        self.assertEqual(self.io.receipt_set["approved_digest"], self.snapshot.digest)
        self.assertNotEqual(self.io.current["digest"], self.snapshot.digest)

    def test_rs15_five_action_witness_then_a4_restart_runs_only_a5(self):
        # Map RS1.5's symbolic A1..A5 to a frozen fake schedule: three model
        # actions, an empty-recipe node, then its dependent declared model.
        plan = fixture_plan()
        node, one, two, three, five = plan["requirements"]
        plan["requirements"] = [one, two, three, node, five]
        plan["actions"] = [row["action"] for row in plan["requirements"]]
        self.snapshot = self.capture(seal(plan))
        self.io = MemoryIO(self.snapshot)
        self.io.fail_action = "model:3"
        first = self.apply()
        self.assertEqual(first.completed, ("model:1", "model:2"))
        self.assertEqual(first.remaining, ("model:3", "node:first", "model:4"))
        self.assertEqual(first.status, "failed")
        self.assertEqual(self.io.binding["selected_entry"]["revision"], "old")
        self.io.fail_action = None
        self.io.restart_action = "node:first"
        before_retry = len(self.io.executions)
        stopped = self.apply()
        self.assertEqual(stopped.status, "restart_needed")
        self.assertEqual(self.io.executions[before_retry:], ["model:3", "node:first"])
        self.assertNotIn("model:4", self.io.executions)
        self.assertIsNone(self.io.publication)
        self.io.live_instance = "after"
        before_restart = len(self.io.executions)
        final = self.apply()
        self.assertEqual(final.status, "ready")
        self.assertEqual(self.io.executions[before_restart:], ["model:4"])
        self.assertEqual(final.journal.snapshot, self.snapshot)
        for event in final.journal.events:
            ref = json.loads(event.action_ref_json)
            original = self.snapshot.plan["actions"][ref["index"]]
            self.assertEqual(ref["approved_digest"], self.snapshot.digest)
            self.assertEqual((ref["requirement"], ref["kind"]),
                             (original["requirement"], original["kind"]))

    def test_failed_native_output_is_not_returned(self):
        result = self.partial()
        self.assertEqual(result.reason, "action_failed")
        self.assertNotIn("never-transport", repr(result))

    def test_corrupted_completed_bytes_refuse_before_new_writes(self):
        self.partial()
        self.io.effects["model:1"] = b"corrupt"
        self.refuse("completed_bytes_changed")

    def test_missing_completed_bytes_refuse_before_new_writes(self):
        self.partial()
        del self.io.effects["model:1"]
        self.refuse("completed_bytes_changed")

    def test_changed_source_refuses_resume(self):
        self.partial()
        self.io.binding["source"] = "/fake/replaced.json"
        self.refuse("binding_changed")

    def test_changed_source_bytes_refuse_resume(self):
        self.partial()
        self.io.current["workflow"]["members"][0]["sha256"] = "0" * 64
        seal(self.io.current)
        self.refuse("plan_changed")

    def test_changed_recipe_refuses_resume(self):
        self.partial()
        self.io.current["requirements"][0]["recipe"]["pip_no_deps"] = ["new-package==1"]
        seal(self.io.current)
        self.refuse("unexplained_progress")

    def test_changed_destination_refuses_resume(self):
        self.partial()
        item = self.io.current["requirements"][4]
        item["destination"] = item["action"]["destination"] = "/fake/other/model"
        seal(self.io.current)
        self.refuse("unexplained_progress")

    def test_changed_target_refuses_resume(self):
        self.partial()
        self.io.current["target"]["root"] = "/fake/other"
        seal(self.io.current)
        self.refuse("unexplained_progress")

    def test_changed_interpreter_refuses_resume(self):
        self.partial()
        self.io.current["target"]["python"] = "/fake/other/python"
        seal(self.io.current)
        self.refuse("target_changed")

    def test_changed_interpreter_bytes_refuse_resume(self):
        self.partial()
        self.io.current["target_observed"]["python"]["sha256"] = "0" * 64
        seal(self.io.current)
        self.refuse("unexplained_progress")

    def test_changed_grant_generation_refuses_resume(self):
        self.snapshot = self.capture(self.plan, grant={"id": "grant", "generation": 1})
        self.io = MemoryIO(self.snapshot)
        self.partial()
        self.io.binding["grant"]["generation"] = 2
        self.refuse("binding_changed")

    def test_revoked_or_unavailable_authority_cannot_reuse_old_sidecar(self):
        self.partial()
        self.io.known_records = self.snapshot.plan["inputs"]["approvals"]
        self.io.grant_allowed = False
        self.refuse("not_authorized")

    def test_changed_selection_refuses_resume(self):
        self.partial()
        self.io.binding["selected_entry"]["revision"] = "someone-elses"
        self.refuse("binding_changed")

    def test_unexplained_public_field_is_not_dropped_from_comparison(self):
        self.partial()
        self.io.current["unexplained"] = {"new_semantics": True}
        seal(self.io.current)
        self.refuse("unexplained_progress")

    def test_authority_and_applicability_rechecked_after_lock(self):
        self.io.on_lock = lambda io: setattr(io, "grant_allowed", False)
        self.refuse("not_authorized")
        self.assertEqual(self.io.lock_entries, 1)

    def test_progress_is_reloaded_after_waiting_for_the_target_lock(self):
        peer = MemoryIO(self.snapshot)
        peer.fail_action = "model:2"
        apply_requirements(self.snapshot, requested_digest=self.snapshot.digest,
                           plan_digest=plan_digest, io=peer, consent=self.consents)

        def finish_wait(io):
            io.current = copy.deepcopy(peer.current)
            io.effects = dict(peer.effects)
            io.saved = peer.saved

        self.io.on_lock = finish_wait
        self.assertEqual(self.apply().status, "ready")
        self.assertEqual(self.io.executions, ["model:2", "model:3", "model:4"])

    def test_slow_probe_change_refuses_before_any_checkpoint(self):
        def change(io):
            if io.observations == 2:
                io.binding["source"] = "/fake/changed-during-compute.json"
        self.io.on_observe = change
        self.refuse("applicability_changed")

    def test_nested_writer_rechecks_immediately_before_its_write(self):
        self.io.on_execute = lambda io, action: setattr(io, "grant_allowed", False)
        with self.assertRaises(ApplyRefused) as caught:
            self.apply()
        self.assertEqual(caught.exception.code, "not_authorized")
        self.assertEqual(self.io.executions, [])
        self.assertEqual(self.io.mutations, ["journal", "stage", "journal"])
        self.assertEqual(caught.exception.journal.events[-1].status, "started")

    def test_interrupted_started_action_is_not_blindly_replayed(self):
        reference = encoded({"approved_digest": self.snapshot.digest, "index": 0,
                             "requirement": "node:first", "kind": "restore_node"})
        self.io.saved = Journal(self.snapshot, (Event("node:first", "started",
                                                    action_ref_json=reference),))
        self.refuse("interrupted_action")

    def test_journal_from_another_snapshot_is_refused(self):
        other = self.capture(self.plan, grant={"id": "other", "generation": 1})
        self.io.saved = Journal(other)
        self.refuse("journal_binding_changed")

    def test_forged_done_without_started_is_refused(self):
        self.io.saved = Journal(self.snapshot, (Event("node:first", "done", encoded({})),))
        self.refuse("invalid_journal")

    def test_journal_cannot_skip_a_restart_or_pending_predecessor(self):
        self.io.saved = Journal(self.snapshot, (Event("model:1", "started"),))
        self.refuse("invalid_journal")

    def test_authority_is_rechecked_after_slow_completed_byte_verification(self):
        self.partial()
        self.io.on_verify = lambda io: setattr(io, "grant_allowed", False)
        self.refuse("not_authorized")

    def test_source_is_rechecked_after_slow_completed_byte_verification(self):
        self.partial()
        self.io.on_verify = lambda io: io.binding.update(source="/fake/replaced.json")
        self.refuse("applicability_changed")

    def test_authority_must_return_the_exact_p56_records(self):
        self.io.authorize = lambda *args: Authority(encoded([]), encoded(None), True)
        self.refuse("not_authorized")

    def test_completed_action_cannot_be_reopened_by_appended_journal(self):
        self.partial()
        self.io.saved = replace(self.io.saved, events=(*self.io.saved.events,
                                                      Event("node:first", "started")))
        self.refuse("invalid_journal")

    def test_wrong_action_receipt_cannot_skip_work(self):
        self.partial()
        events = list(self.io.saved.events)
        event = events[1]
        receipt = json.loads(event.receipt_json)
        receipt["destination"] = "/fake/elsewhere"
        events[1] = replace(event, receipt_json=encoded(receipt))
        self.io.saved = replace(self.io.saved, events=tuple(events))
        self.refuse("completed_bytes_changed")

    def test_bad_staged_action_bytes_never_become_done_or_selected(self):
        self.io.bad_receipt = True
        result = self.apply()
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.completed, ())
        self.assertEqual(self.io.effects, {})
        self.assertIsNone(self.io.publication)
        self.assertEqual(self.io.current, self.snapshot.plan)

    def test_failed_node_or_pip_is_not_automatically_retried(self):
        self.io.fail_action = "node:first"
        self.assertEqual(self.apply().status, "failed")
        self.io.fail_action = None
        self.refuse("manual_recovery")
        self.assertEqual(self.io.executions, ["node:first"])

    def test_failed_model_with_unverified_partial_custody_is_not_retried(self):
        self.partial()
        self.io.unsafe_retry = True
        self.refuse("manual_recovery")

    def test_restart_stops_following_actions_without_restarting(self):
        self.io.restart_action = "node:first"
        result = self.apply()
        self.assertEqual(result.status, "restart_needed")
        self.assertEqual(self.io.executions, ["node:first"])
        self.assertEqual(self.io.live_instance, "before")
        writes = list(self.io.mutations)
        again = self.apply()
        self.assertEqual(again.status, "restart_needed")
        self.assertEqual(self.io.mutations, writes)
        self.assertIsNone(self.io.publication)

    def test_restart_requires_new_live_instance_and_expected_schema(self):
        self.io.restart_action = "node:first"
        self.apply()
        self.io.live_instance = "after"
        self.io.live_schema = "0" * 64
        self.assertEqual(self.apply().status, "restart_needed")
        self.io.live_schema = "f" * 64
        result = self.apply()
        self.assertEqual(result.status, "ready")
        self.assertEqual(self.io.executions, ["node:first", "model:1", "model:2", "model:3", "model:4"])
        self.assertIn("restart_observed", [e.status for e in result.journal.events])

    def test_restart_resume_reverifies_completed_bytes(self):
        self.io.restart_action = "node:first"
        self.apply()
        self.io.live_instance = "after"
        self.io.effects["node:first"] = b"replaced"
        self.refuse("completed_bytes_changed")

    def test_actual_staged_bundle_is_rechecked_before_publication(self):
        self.io.stage_valid = False
        with self.assertRaises(ApplyRefused) as caught:
            self.apply()
        self.assertEqual(caught.exception.code, "staged_bundle_changed")
        self.assertEqual(self.io.binding["selected_entry"]["revision"], "old")
        self.assertIsNone(self.io.receipt_set)
        self.assertEqual(self.io.executions, [])

    def test_all_receipts_and_selection_publish_together(self):
        result = self.apply()
        receipts = self.io.receipt_set
        self.assertEqual(result.status, "ready")
        self.assertEqual(self.io.publish_count, 1)
        self.assertEqual(receipts["approved_plan"], self.snapshot.plan)
        self.assertEqual(receipts["code_approvals"], self.snapshot.plan["inputs"]["approvals"])
        self.assertEqual(receipts["lock"]["requirements"],
                         [r["source"] for r in self.snapshot.plan["requirements"]])
        self.assertEqual(receipts["bundle_sha256"], sha(self.io.stage_bytes))
        self.assertEqual(receipts["lock"]["observed"],
                         {key: {"sha256": sha(content), "size_bytes": len(content)}
                          for key, content in self.io.effects.items()})
        self.assertEqual(receipts["selection"], self.io.binding["selected_entry"])
        self.assertEqual([r["status"] for r in receipts["actions"]].count("done"), 5)

    def test_failure_before_swap_preserves_prior_working_entry_and_receipts(self):
        old_receipts = {"old": "complete"}
        self.io.receipt_set = old_receipts
        self.io.fail_publish = True
        with self.assertRaises(ApplyRefused) as caught:
            self.apply()
        self.assertEqual(caught.exception.code, "publication_unconfirmed")
        self.assertEqual(self.io.binding["selected_entry"]["revision"], "old")
        self.assertIs(self.io.receipt_set, old_receipts)
        self.assertIsNone(self.io.publication)

    def test_authority_revoked_while_staging_prevents_publication(self):
        self.io.on_stage = lambda io: setattr(io, "grant_allowed", False)
        with self.assertRaises(ApplyRefused) as caught:
            self.apply()
        self.assertEqual(caught.exception.code, "not_authorized")
        self.assertEqual(self.io.binding["selected_entry"]["revision"], "old")
        self.assertIsNone(self.io.receipt_set)

    def test_selection_changed_at_atomic_boundary_is_not_overwritten(self):
        def change(io):
            io.binding["selected_entry"]["revision"] = "concurrent"
        self.io.before_publish = change
        with self.assertRaises(ApplyRefused) as caught:
            self.apply()
        self.assertEqual(caught.exception.code, "binding_changed")
        self.assertEqual(self.io.binding["selected_entry"]["revision"], "concurrent")
        self.assertIsNone(self.io.publication)

    def test_completed_apply_replays_without_any_write(self):
        first = self.apply()
        writes = list(self.io.mutations)
        result = self.apply()
        self.assertEqual(result, first)
        self.assertEqual(self.io.mutations, writes)
        self.assertEqual(self.io.publish_count, 1)

    def test_finished_actions_do_not_imply_target_readiness(self):
        self.io.ready = False
        with self.assertRaises(ApplyRefused) as caught:
            self.apply()
        self.assertEqual(caught.exception.code, "target_not_ready")
        self.assertEqual(len(self.io.executions), 5)
        self.assertIsNone(self.io.publication)
        self.assertEqual(self.io.publish_count, 0)
        self.assertLess(self.io.mutations.index("stage"), self.io.mutations.index("node:first"))

    def test_published_entry_does_not_imply_current_target_readiness(self):
        self.apply()
        self.io.ready = False
        writes = list(self.io.mutations)
        with self.assertRaises(ApplyRefused) as caught:
            self.apply()
        self.assertEqual(caught.exception.code, "target_not_ready")
        self.assertEqual(self.io.mutations, writes)

    def test_crash_after_atomic_swap_recovers_without_second_publication(self):
        self.io.crash_after_swap = True
        with self.assertRaises(ApplyRefused) as caught:
            self.apply()
        self.assertEqual(caught.exception.code, "publication_unconfirmed")
        writes = list(self.io.mutations)
        self.io.crash_after_swap = False
        result = self.apply()
        self.assertEqual(result.status, "ready")
        self.assertEqual(self.io.mutations, writes)
        self.assertEqual(self.io.publish_count, 1)

    def test_published_receipt_tampering_is_not_ready(self):
        self.apply()
        self.io.receipt_set["approved_digest"] = "0" * 64
        writes = list(self.io.mutations)
        with self.assertRaises(ApplyRefused) as caught:
            self.apply()
        self.assertEqual(caught.exception.code, "publication_changed")
        self.assertEqual(self.io.mutations, writes)

    def test_fake_coordinator_does_not_call_files_network_or_subprocess(self):
        with patch("builtins.open", side_effect=AssertionError("file I/O")), \
             patch("socket.socket", side_effect=AssertionError("network I/O")), \
             patch("subprocess.Popen", side_effect=AssertionError("process I/O")):
            self.assertEqual(self.apply().status, "ready")

    # Card WS-3 row proofs added with boundary B (owner, 13 Dec 2026).

    def second_plan(self):
        """The next public plan: all present, the entry's record as input."""
        plan = copy.deepcopy(self.io.current)
        plan["inputs"]["approvals"] = self.io.receipt_set["code_approvals"]
        seal(plan)
        self.assertEqual(plan["actions"], [])
        self.io.current = plan
        second = ApprovedSnapshot.capture(plan, source="/fake/workflow.json",
                                          selected_entry=self.io.binding["selected_entry"],
                                          grant=None, plan_digest=plan_digest)
        self.io.admitted_snapshot = second
        return second

    def test_second_plan_is_ready_with_no_flag(self):
        self.io.entry_authority = True
        self.io.journals_by_snapshot = True
        self.assertEqual(self.apply().status, "ready")
        writes, runs = list(self.io.mutations), list(self.io.executions)
        second = self.second_plan()
        result = self.apply(snapshot=second, consent=())
        self.assertEqual((result.status, result.reason), ("ready", "nothing_to_apply"))
        self.assertEqual((result.completed, result.remaining), ((), ()))
        self.assertEqual(self.io.mutations, writes)
        self.assertEqual(self.io.executions, runs)
        self.assertEqual(self.io.publish_count, 1)
        # Only the selected entry's recorded approval removes the flag.
        self.io.entry_authority = False
        with self.assertRaises(ApplyRefused) as caught:
            self.apply(snapshot=second, consent=())
        self.assertEqual(caught.exception.code, "not_authorized")
        self.assertEqual(self.io.mutations, writes)

    def test_second_plan_still_needs_current_readiness(self):
        self.io.entry_authority = True
        self.io.journals_by_snapshot = True
        self.apply()
        writes = list(self.io.mutations)
        second = self.second_plan()
        self.io.ready = False
        with self.assertRaises(ApplyRefused) as caught:
            self.apply(snapshot=second, consent=())
        self.assertEqual(caught.exception.code, "target_not_ready")
        self.assertEqual(self.io.mutations, writes)

    def test_conflicting_pin_reported_by_the_producer_is_refused(self):
        plan = self.snapshot.plan
        plan["gaps"].append({"code": "conflicting_node_refs", "state": "blocked",
                             "who": "human", "requirement": "node:first"})
        self.refuse("plan_blocked", snapshot=self.capture(seal(plan)))
        self.assertEqual(self.io.observations, 0)

    def test_conflicting_pin_appearing_before_resume_is_refused(self):
        self.partial()
        self.io.current["gaps"].append({"code": "conflicting_node_refs", "state": "blocked",
                                        "who": "human", "requirement": "node:first"})
        seal(self.io.current)
        self.refuse("plan_blocked")

    def test_d1_change_to_a_persons_environment_is_refused(self):
        plan = fixture_plan(owner="human")
        plan["gaps"].append({"code": "human_environment_change", "state": "blocked",
                             "who": "human", "requirement": "node:first"})
        snapshot = self.capture(seal(plan))
        self.io = MemoryIO(snapshot)
        self.refuse("plan_blocked", snapshot=snapshot, consent=(*self.consents, "user_env"))
        self.assertEqual((self.io.observations, self.io.lock_entries), (0, 0))

    def test_every_platform_applies_and_only_linux_is_not_beta(self):
        # WS-3d: the one boundary B label is RS1.5's boundary_status. The
        # retired ApplyPlatform attributes are pinned on it key for key
        # (approval_protection -> protected_boundary, report_url -> report).
        for system, name in (("linux", "linux"), ("darwin", "macos"), ("win32", "windows"),
                             ("freebsd14", "freebsd14")):
            with self.subTest(system=system):
                self.io = MemoryIO(self.snapshot)
                result = self.apply(platform=system)
                self.assertEqual(result.status, "ready")
                self.assertEqual(len(self.io.executions), 5)
                self.assertEqual(self.io.publish_count, 1)
                label = result.platform
                self.assertEqual(label, boundary_status(system))
                self.assertEqual(label["platform"], name)
                envelope = apply_envelope(result)
                self.assertEqual(envelope["platform"], label)
                if name == "linux":
                    self.assertFalse(label["beta"])
                    self.assertEqual(label["protected_boundary"], "qualified_on_linux_hosted_ci")
                    self.assertIsNone(envelope["notice"])
                    self.assertIsNone(label["notice"])
                else:
                    self.assertTrue(label["beta"])
                    self.assertEqual(label["protected_boundary"], "not_proven")
                    self.assertEqual(envelope["notice"], label["notice"])
                    self.assertEqual(label["notice"], BETA_NOTICE)
                    self.assertIn("Beta", label["notice"])
                    self.assertIn("not proven", label["notice"])
                    self.assertIn(BETA_REPORT_URL, label["notice"])
                    self.assertEqual(label["report"],
                                     "https://github.com/banodoco/astrid-dev/issues/4680")

    def test_label_on_this_runner_is_the_one_users_see(self):
        result = self.apply()
        self.assertEqual(result.status, "ready")
        self.assertEqual(result.platform, apply_platform())
        self.assertEqual(result.platform["beta"], not sys.platform.startswith("linux"))
        if result.platform["beta"]:
            self.assertIn(BETA_REPORT_URL, apply_envelope(result)["notice"])
            self.assertEqual(apply_envelope(result)["notice"], BETA_NOTICE)
        else:
            self.assertIsNone(apply_envelope(result)["notice"])

    def test_apply_transport_preserves_public_snapshot(self):
        refused = self.refuse("plan_changed", digest="0" * 64, platform="darwin")
        envelope = apply_envelope(refused, snapshot=self.snapshot)
        self.assertEqual((envelope["status"], envelope["reason"]), ("refused", "plan_changed"))
        self.assertEqual(envelope["plan"], self.snapshot.plan)
        self.assertEqual(envelope["approved_digest"], self.snapshot.digest)
        self.assertIn(BETA_REPORT_URL, envelope["notice"])
        self.io.fail_action = "model:2"
        partial = apply_envelope(self.apply(platform="win32"))
        self.assertEqual(partial["status"], "failed")
        self.assertEqual(partial["actions"], {"done": ["node:first", "model:1"],
                                              "restart_needed": [], "failed": ["model:2"],
                                              "interrupted": [], "pending": ["model:3", "model:4"]})
        self.assertEqual(partial["plan"], self.snapshot.plan)
        self.assertFalse(partial["published"])
        self.assertIn(BETA_REPORT_URL, partial["notice"])
        self.assertNotIn("never-transport", json.dumps(partial))
        self.io.fail_action = None
        self.io.restart_action = "model:2"
        stopped = apply_envelope(self.apply(platform="darwin"))
        self.assertEqual(stopped["status"], "restart_needed")
        self.assertEqual(stopped["actions"]["restart_needed"], ["model:2"])
        self.assertIn("never restarts", stopped["next_step"])
        self.io.live_instance = "after"
        done = apply_envelope(self.apply(platform="linux"))
        self.assertEqual((done["status"], done["published"]), ("ready", True))
        self.assertEqual(done["approved_digest"], self.snapshot.digest)
        self.assertEqual(done["plan"], self.snapshot.plan)
        self.assertIsNone(done["notice"])


if __name__ == "__main__":
    unittest.main()
