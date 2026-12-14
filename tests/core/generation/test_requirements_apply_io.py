"""WS-3 apply through the composed writers, P56 admission and RS1.5 seam fakes.

The model writer, its byte verification, P56 ``authorize_nodes`` and the
VibeComfy ``plan_digest`` are the real code. The external edges are fakes:
HTTP is an ``httpx.MockTransport`` (no socket), the node installer, pack
state, restart witness and readiness are injected, and the RS1.5 custody,
effect projection and entry publisher are in-memory stand-ins until RS1.5
merges. Every path is a ``pathlib`` path under ``tmp_path``; nothing depends
on POSIX permissions, symlinks or a platform lock, so the same apply,
stale-digest, partial-failure and hash tests run on Linux, macOS and Windows.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import io as textio
import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from astrid.core.generation import node_approvals
from astrid.core.generation.requirements_admission import BETA_NOTICE
from astrid.core.generation.requirements_apply import (
    BETA_REPORT_URL,
    ActionFailed,
    ApplyRefused,
    ApprovedSnapshot,
    Observation,
    StagedEntry,
    _actions,
    apply_envelope,
    apply_platform,
    apply_requirements,
)
from astrid.core.generation.requirements_apply_io import (
    RS15_SEAMS,
    ComposedApplyIO,
    ExactActionWriters,
    P56Authority,
    UnprovenRestartWitness,
    apply_main,
    rs15_custody,
)

NODE = {"repo": "https://example.test/fixture/FixturePack.git", "commit": "c" * 40,
        "requirements_txt": None, "pip_no_deps": []}
BLOBS = {"model:1": b"encoder-bytes-0001", "model:2": b"weights-bytes-000002",
         "model:3": b"decoder-bytes-03", "model:5": b"adapter-bytes-00005"}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False)


def sha(payload):
    return hashlib.sha256(payload).hexdigest()


def digest(plan):
    from vibecomfy.requirements import plan_digest
    return plan_digest(plan)


def seal(plan):
    plan["digest"] = digest(plan)
    return plan


def recompute(plan):
    plan["actions"] = [row["action"] for row in plan["requirements"] if row["action"]["kind"] != "none"]
    remaining = sum(row["size_bytes"] or 0 for row in plan["requirements"]
                    if row["action"]["kind"] != "none")
    plan["bytes"].update(download=remaining, known_download=remaining)
    return seal(plan)


class World:
    """One selected target on disk plus the fakes at its external edges."""

    def __init__(self, tmp_path, *, owner="astrid", node=NODE, models=("model:1", "model:2", "model:3"),
                 tail=("model:5",), with_node=True, grant=None):
        self.root = tmp_path / "target"
        self.models_root = self.root / "models"
        self.comfy = self.root / "ComfyUI"
        self.nodes_root = self.comfy / "custom_nodes"
        for path in (self.models_root, self.nodes_root):
            path.mkdir(parents=True)
        if owner == "human":
            (self.models_root / "checkpoints").mkdir()
        self.source = str(tmp_path / "workflow.json")
        self.blobs = dict(BLOBS)
        self.requests = []
        self.installs = []
        self.instance = 1
        self.ready_flag = True
        self.lock_entries = 0
        self.grant = grant
        self.entries_root = tmp_path / "entries"
        placement = "local" if owner == "astrid" else "attached"
        self.target = {"root": str(self.root), "python": str(self.root / "venv" / "python"),
                       "comfyui_root": str(self.comfy), "models_root": str(self.models_root),
                       "custom_nodes_root": str(self.nodes_root), "owner": owner,
                       "placement_class": placement, "location": "local", "capacity_bytes": 10**9,
                       "recipe": {"sha256": "a" * 64, "receipt_sha256": "b" * 64}}
        self.record = node_approvals.approval_record(node, placement_class=placement)
        rows = [self.model_row(name) for name in models]
        if with_node:
            rows.append(self.node_row(node))
        rows.extend(self.model_row(name) for name in tail)
        self.plan = recompute({
            "schema": "vibecomfy.requirements-plan.v1",
            "workflow": {"kind": "file", "members": [{"name": "workflow.json", "sha256": "e" * 64,
                                                      "size_bytes": 123}],
                         "semantic": {"schema": "vibecomfy.public-workflow-counts.v1",
                                      "source_semantic_sha256": "f" * 64, "node_count": 1,
                                      "nodes": [{"index": 0, "public_inputs": []}]}},
            "target": self.target,
            "target_observed": {"root": {"state": "present"}, "python": {"state": "present"}},
            "inputs": {"add": [], "added_node_refs": [], "add_models": [],
                       "approvals": [self.record] if with_node else []},
            "requirements": rows, "gaps": [], "actions": [],
            "bytes": {"download": 0, "known_download": 0, "unknown": [], "additional_disk": 0,
                      "capacity": 10**9}})
        self.selected = {"id": "mine", "revision": None}
        self.publication = None
        self.receipts = None
        self.publish_count = 0
        self.stage_bytes = None
        self.saved = None
        self.checkpoints = 0
        self.managed = (FakeManaged(self) if owner == "astrid" else None)
        self.http = httpx.Client(transport=httpx.MockTransport(self.serve))

    def model_row(self, name):
        file = name.replace(":", "-") + ".safetensors"
        destination = str(self.models_root / "checkpoints" / file)
        url = "https://models.example.test/" + file
        payload = BLOBS[name]
        model = {"name": file, "subdir": "checkpoints", "url": url, "sha256": sha(payload),
                 "size_bytes": len(payload), "revision": None}
        return {"id": name, "kind": "model", "model": model,
                "source": {"url": url, "sha256": sha(payload), "revision": None},
                "size_bytes": len(payload), "destination": destination,
                "observed": {"state": "missing"},
                "approval": {"state": "not_required", "runtime_grant": "not_observed"},
                "action": {"kind": "download_model", "requirement": name,
                           "destination": destination, "who": "agent"}}

    def node_row(self, node):
        name = node["repo"].rstrip("/").removesuffix(".git").rsplit("/", 1)[-1]
        destination = str(self.nodes_root / name)
        recipe = {"requirements_txt": node["requirements_txt"], "pip_no_deps": list(node["pip_no_deps"])}
        return {"id": "node:" + name, "kind": "node", "node": dict(node),
                "source": {"repo": node["repo"], "commit": node["commit"]}, "recipe": recipe,
                "recipe_sha256": self.record["recipe_sha256"], "packages": [], "size_bytes": None,
                "destination": destination, "observed": {"state": "missing"},
                "approval": {"state": "record_matches", "record": self.record,
                             "consent_code": node_approvals.consent_token(self.record),
                             "runtime_grant": "not_observed"},
                "action": {"kind": "restore_node", "requirement": "node:" + name,
                           "destination": destination, "python": self.target["python"],
                           "who": "agent", "install_py": "never"}}

    @property
    def code(self):
        return "code=" + node_approvals.consent_token(self.record)

    # -- HTTP edge ---------------------------------------------------------------

    def serve(self, request):
        self.requests.append(request.url.path)
        name = "model:" + request.url.path.rsplit("model-", 1)[-1].split(".")[0]
        payload = self.blobs[name]
        return httpx.Response(200, content=payload, headers={"Content-Length": str(len(payload))})

    # -- the fresh public plan (fake producer refresh) -----------------------------

    def project(self, plan, done, conflicts=()):
        plan = copy.deepcopy(plan)
        for row in plan["requirements"]:
            if row["id"] in done:
                row["observed"] = {"state": "present"}
                row["action"]["kind"] = "none"
            elif row["id"] in conflicts:
                row["observed"] = {"state": "conflict"}
                row["action"]["kind"], row["action"]["who"] = "manual", "human"
                plan["gaps"].append({"code": "model_destination_conflict", "state": "blocked",
                                     "who": "human", "requirement": row["id"]})
        return recompute(plan)

    def observe(self, snapshot):
        done, conflicts = set(), set()
        for row in snapshot.plan["requirements"]:
            path = Path(row["destination"])
            if row["kind"] == "model" and path.exists():
                (done if sha(path.read_bytes()) == row["source"]["sha256"] else conflicts).add(row["id"])
            elif row["kind"] == "node" and self.pack_state(None, {"name": path.name,
                                                                   "revision": row["node"]["commit"]}) == "verified":
                done.add(row["id"])
        binding = {"source": self.source, "selected_entry": self.selected, "grant": self.grant}
        return Observation(canonical(self.project(snapshot.plan, done, conflicts)), canonical(binding))

    # -- RS1.5 seam fakes ----------------------------------------------------------

    def load_journal(self, snapshot):
        # Lookup binds the exact approved snapshot; a selected receipt
        # recovers a publication whose journal acknowledgement is missing.
        for journal in (self.publication, self.saved):
            if journal is not None and journal.snapshot == snapshot:
                return journal
        return None

    def checkpoint(self, journal, *, before_write):
        before_write()
        if self.saved is not None and self.saved.snapshot == journal.snapshot:
            assert journal.events[:len(self.saved.events)] == self.saved.events
        self.saved = journal
        self.checkpoints += 1

    def reconcile(self, snapshot, current, journal):
        done = {event.action_id for event in journal.events
                if event.status in {"done", "restart_needed", "restart_observed"}}
        return canonical(self.project(snapshot.plan, done)) == current.plan_json

    def stage(self, snapshot, *, before_write):
        before_write()
        self.stage_bytes = canonical({"workflow": snapshot.plan["workflow"]}).encode()
        return StagedEntry(canonical({"id": "mine", "revision": "r1"}), sha(self.stage_bytes), "{}")

    def finalize_stage(self, snapshot, stage, journal, *, before_write):
        before_write()
        receipts = [json.loads(e.receipt_json) for e in journal.events if e.receipt_json]
        return replace(stage, lock_json=canonical({"observed": receipts}))

    def verify_stage(self, snapshot, stage):
        return self.stage_bytes is not None and sha(self.stage_bytes) == stage.bundle_sha256

    def publish(self, stage, journal, *, expected_selection, before_write):
        before_write()
        assert expected_selection == self.selected
        receipts = json.loads(journal.publication.receipts_json)
        directory = self.entries_root / "mine"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "entry.json").write_text(json.dumps({
            "id": "mine", "kind": "image", "modes": ["t2i"], "bundle": "workflow.py",
            "binds": {}, "defaults": {}, "needs": []}), encoding="utf-8")
        node_approvals.write_entry_approvals(directory, receipts["code_approvals"])
        (directory / "requirements-apply-receipt.json").write_text(journal.publication.receipts_json,
                                                                   encoding="utf-8")
        self.selected = json.loads(stage.selection_json)
        self.receipts = receipts
        self.publication = journal
        self.publish_count += 1

    def verify_publication(self, snapshot, publication):
        return (self.publication is not None and self.publication.publication == publication
                and self.selected == json.loads(publication.selection_json)
                and self.receipts == json.loads(publication.receipts_json))

    # -- node installer, pack state and restart witness fakes ----------------------

    def install(self, target, pack):
        self.installs.append(copy.deepcopy(pack))
        folder = self.nodes_root / pack["name"]
        folder.mkdir()
        (folder / "HEAD").write_text(pack["revision"], encoding="utf-8")

    def pack_state(self, target, pack):
        head = self.nodes_root / pack["name"] / "HEAD"
        if not head.parent.exists():
            return "missing"
        return "verified" if head.is_file() and head.read_text(encoding="utf-8") == pack["revision"] else "mismatch"

    def files(self):
        return sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file())


class FakeManaged:
    """The attributes the writers read from ``ManagedAssetTarget``."""

    def __init__(self, world):
        self.world = world
        self.root, self.models_root = world.root, world.models_root
        self.custom_nodes_root, self.python = world.nodes_root, world.target["python"]

    @contextlib.contextmanager
    def install_lock(self, *, deadline):
        self.world.lock_entries += 1
        yield


class Witness:
    def __init__(self, world):
        self.world = world

    def instance(self, target):
        return {"instance": self.world.instance}

    def ready(self, boundary):
        return self.world.instance != boundary["prior_instance"]["instance"]


def io_for(world, *, entry=None):
    writers = ExactActionWriters(managed_target=world.managed, http_client=world.http,
                                 installer=world.install, pack_state=world.pack_state,
                                 restart_witness=Witness(world))
    return ComposedApplyIO(observer=world.observe, authority=P56Authority(entry=entry),
                           writers=writers, custody=world, projection=world, publisher=world,
                           readiness=lambda snapshot: world.ready_flag)


def capture(world, plan=None):
    return ApprovedSnapshot.capture(plan or world.plan, source=world.source, selected_entry=world.selected,
                                    grant=world.grant, plan_digest=digest)


def run(world, snapshot, *, consent=(), requested=None, entry=None, platform=None):
    return apply_requirements(snapshot, requested_digest=requested or snapshot.digest,
                              plan_digest=digest, io=io_for(world, entry=entry),
                              consent=consent, platform=platform)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(tmp_path / "entries"))
    return World(tmp_path)


def refused(world, snapshot, code, **kwargs):
    before = (world.files(), list(world.requests), len(world.installs), world.checkpoints,
              world.publish_count)
    with pytest.raises(ApplyRefused) as caught:
        run(world, snapshot, **kwargs)
    assert caught.value.code == code
    assert (world.files(), world.requests, len(world.installs), world.checkpoints,
            world.publish_count) == before
    return caught.value


def test_apply_refuses_unapproved_code(world, monkeypatch):
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("installer subprocess"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("installer subprocess"))
    snapshot = capture(world)
    # The plan's record_matches label and approval input grant nothing.
    for consent in ((), ("user_env",), ("code=" + "0" * 12,)):
        refused(world, snapshot, "not_authorized", consent=consent)
    refused(world, snapshot, "needs_code_consent", consent=("code",))
    assert world.files() == [] and world.requests == [] and world.installs == []
    assert world.lock_entries == 0 and not (world.entries_root / "mine").exists()


def test_code_in_the_baked_pins_needs_no_flag(tmp_path, monkeypatch):
    from vibecomfy.node_packs import read_lockfile

    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(tmp_path / "entries"))
    shipped = next(row for row in read_lockfile() if row.name == "ComfyUI-VideoHelperSuite")
    node = {"repo": shipped.url, "commit": shipped.git_commit_sha,
            "requirements_txt": shipped.requirements_txt, "pip_no_deps": list(shipped.pip_no_deps)}
    world = World(tmp_path, node=node, models=(), tail=())
    snapshot = capture(world)
    result = run(world, snapshot)
    assert result.status == "restart_needed"
    assert len(world.installs) == 1 and "code_approvals" not in world.installs[0]
    assert world.installs[0]["revision"] == shipped.git_commit_sha


def test_stale_digest_writes_nothing(world):
    snapshot = capture(world)
    observed = []
    world.observe = lambda snap: observed.append(snap) or pytest.fail("stale digest read the target")
    refused(world, snapshot, "plan_changed", consent=(world.code,), requested="0" * 64)
    assert observed == [] and world.files() == [] and world.requests == []


@pytest.mark.parametrize("field, value, code", [
    ("recipe", {"sha256": "a" * 64, "receipt_sha256": "0" * 64}, "plan_changed"),
    ("models_root", "elsewhere", "not_applicable"),
    ("python", "other-python", "not_applicable"),
])
def test_changed_target_after_approval_writes_nothing(world, field, value, code):
    snapshot = capture(world)
    if field != "recipe":
        value = str(world.root / value)
    real = world.observe

    def changed(snap):
        observation = real(snap)
        plan = json.loads(observation.plan_json)
        plan["target"][field] = value
        if field == "python":
            for row in plan["requirements"]:
                if row["kind"] == "node":
                    row["action"]["python"] = value
        return Observation(canonical(recompute(plan)), observation.binding_json)

    world.observe = changed
    refused(world, snapshot, code, consent=(world.code,))


def test_five_actions_partial_failure_and_exact_resume(world):
    snapshot = capture(world)
    world.blobs["model:3"] = b"decoder-BYTES-03"  # same size, other bytes: the hash refuses it
    first = run(world, snapshot, consent=(world.code,))
    assert first.status == "failed"
    assert first.completed == ("model:1", "model:2")
    assert first.remaining == ("model:3", "node:FixturePack", "model:5")
    envelope = apply_envelope(first)
    assert envelope["actions"] == {"done": ["model:1", "model:2"], "restart_needed": [],
                                   "failed": ["model:3"], "interrupted": [],
                                   "pending": ["node:FixturePack", "model:5"]}
    assert envelope["plan"] == snapshot.plan and envelope["approved_digest"] == snapshot.digest
    assert world.files() == ["models/checkpoints/model-1.safetensors",
                             "models/checkpoints/model-2.safetensors"]
    assert world.installs == [] and world.publish_count == 0 and world.selected["revision"] is None
    for name in ("model:1", "model:2"):
        path = world.models_root / "checkpoints" / (name.replace(":", "-") + ".safetensors")
        assert path.read_bytes() == BLOBS[name]

    # A safe retry reverifies the two finished files from disk, fetches only
    # the failed one, installs the node, and stops for the operator restart.
    world.blobs["model:3"] = BLOBS["model:3"]
    world.requests.clear()
    stopped = run(world, snapshot, consent=(world.code,))
    assert stopped.status == "restart_needed"
    assert world.requests == ["/model-3.safetensors"]
    assert [pack["name"] for pack in world.installs] == ["FixturePack"]
    assert world.installs[0]["code_approvals"] == [world.record]
    assert world.publish_count == 0 and world.selected["revision"] is None
    assert not (world.models_root / "checkpoints" / "model-5.safetensors").exists()

    # No restart observed: nothing more is written.
    before = (world.files(), world.checkpoints)
    world.requests.clear()
    assert run(world, snapshot, consent=(world.code,)).status == "restart_needed"
    assert (world.files(), world.checkpoints, world.requests) == (*before, [])
    assert len(world.installs) == 1

    # After the person restarts ComfyUI, only the dependent model runs.
    world.instance = 2
    final = run(world, snapshot, consent=(world.code,))
    assert final.status == "ready"
    assert world.requests == ["/model-5.safetensors"] and len(world.installs) == 1
    assert world.publish_count == 1 and world.selected == {"id": "mine", "revision": "r1"}
    assert world.receipts["approved_digest"] == snapshot.digest
    assert world.receipts["approved_plan"] == snapshot.plan
    assert world.receipts["code_approvals"] == [world.record]
    observed = {row["action"]["requirement"]: row for row in world.receipts["lock"]["observed"]}
    for name, payload in BLOBS.items():
        assert (observed[name]["sha256"], observed[name]["size_bytes"]) == (sha(payload), len(payload))
    assert observed["node:FixturePack"]["commit"] == NODE["commit"]
    assert node_approvals.read_entry_approvals(world.entries_root / "mine") == [world.record]


def test_second_plan_is_ready_with_no_flag(world):
    from vibecomfy.entries import load_entry

    snapshot = capture(world)
    world.instance = 1
    assert run(world, snapshot, consent=(world.code,)).status == "restart_needed"
    world.instance = 2
    assert run(world, snapshot, consent=(world.code,)).status == "ready"
    before = (world.files(), len(world.requests), len(world.installs), world.checkpoints,
              world.publish_count)
    # The next plan: every requirement present; the saved entry's recorded
    # approval is its input. Admission reads that sidecar; no --consent code.
    second = capture(world, world.project(world.plan, {row["id"] for row in world.plan["requirements"]}))
    saved = dict(load_entry(world.entries_root / "mine"), source="user-entry")
    result = run(world, second, entry=saved)
    assert (result.status, result.reason, result.remaining) == ("ready", "nothing_to_apply", ())
    assert (world.files(), len(world.requests), len(world.installs), world.checkpoints,
            world.publish_count) == before
    # Without that saved record the same plan needs the flag again.
    refused(world, second, "not_authorized")


def test_hash_mismatch_leaves_no_file_and_is_not_done(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(tmp_path / "entries"))
    world = World(tmp_path, models=("model:1",), tail=(), with_node=False)
    world.blobs["model:1"] = b"x" * len(BLOBS["model:1"])
    result = run(world, capture(world))
    assert (result.status, result.completed, result.remaining) == ("failed", (), ("model:1",))
    final = world.models_root / "checkpoints" / "model-1.safetensors"
    assert not final.exists()
    assert [p.name for p in final.parent.iterdir() if not p.name.endswith(".astrid-resume")] == []
    assert world.publish_count == 0


def test_insufficient_space_fails_before_any_transfer_and_can_retry(tmp_path, monkeypatch):
    import shutil

    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(tmp_path / "entries"))
    world = World(tmp_path, models=("model:1",), tail=(), with_node=False)
    snapshot = capture(world)
    real = shutil.disk_usage
    monkeypatch.setattr(shutil, "disk_usage", lambda path: real(path)._replace(free=0))
    result = run(world, snapshot)
    assert (result.status, result.remaining) == ("failed", ("model:1",))
    assert world.requests == [] and world.files() == []
    monkeypatch.setattr(shutil, "disk_usage", real)
    assert run(world, snapshot).status == "ready"
    assert world.requests == ["/model-1.safetensors"]


def test_corrupted_completed_model_refuses_before_any_new_fetch(world):
    snapshot = capture(world)
    world.blobs["model:3"] = b"decoder-BYTES-03"
    run(world, snapshot, consent=(world.code,))
    finished = world.models_root / "checkpoints" / "model-1.safetensors"
    finished.write_bytes(b"replaced-by-someone")
    world.blobs["model:3"] = BLOBS["model:3"]
    refused(world, snapshot, "not_applicable", consent=(world.code,))
    assert finished.read_bytes() == b"replaced-by-someone"


def test_existing_file_is_never_replaced_by_the_model_writer(world):
    snapshot = capture(world)
    destination = world.models_root / "checkpoints" / "model-1.safetensors"
    destination.parent.mkdir()
    destination.write_bytes(b"the person's own file")
    writers = io_for(world).writers
    action = next(a for a in _actions(snapshot.plan) if a.id == "model:1")
    with pytest.raises(ActionFailed):
        writers.execute(snapshot, action, before_write=lambda: None)
    assert destination.read_bytes() == b"the person's own file" and world.requests == []
    # Through apply, the fresh plan reports the conflict and nothing is written.
    refused(world, snapshot, "not_applicable", consent=(world.code,))


def test_without_a_restart_witness_a_node_install_stays_stopped(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(tmp_path / "entries"))
    world = World(tmp_path, models=(), tail=("model:5",))
    snapshot = capture(world)
    io = io_for(world)
    io.writers.restart_witness = UnprovenRestartWitness()
    options = dict(requested_digest=snapshot.digest, plan_digest=digest, io=io, consent=(world.code,))
    assert apply_requirements(snapshot, **options).status == "restart_needed"
    before = (world.files(), world.checkpoints, len(world.installs))
    world.instance = 2  # a new process alone is not the missing same-target witness
    assert apply_requirements(snapshot, **options).status == "restart_needed"
    assert (world.files(), world.checkpoints, len(world.installs), world.requests) == (*before, [])
    assert world.publish_count == 0


def test_failed_node_install_needs_manual_recovery(world):
    def broken(target, pack):
        world.installs.append(pack)
        raise RuntimeError("pip failed: password=never-transport-this")

    snapshot = capture(world)
    io = io_for(world)
    io.writers.installer = broken
    result = apply_requirements(snapshot, requested_digest=snapshot.digest, plan_digest=digest, io=io,
                                consent=(world.code,))
    assert result.status == "failed" and result.reason == "action_failed"
    assert "never-transport" not in json.dumps(apply_envelope(result))
    with pytest.raises(ApplyRefused) as caught:
        apply_requirements(snapshot, requested_digest=snapshot.digest, plan_digest=digest, io=io,
                           consent=(world.code,))
    assert caught.value.code == "manual_recovery"
    assert len(world.installs) == 1


def test_person_owned_target_has_no_node_writer(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(tmp_path / "entries"))
    world = World(tmp_path, owner="human")
    snapshot = capture(world)
    refused(world, snapshot, "not_applicable", consent=(world.code, "user_env"))
    assert world.files() == []


def test_person_owned_target_gets_models_through_the_fetch_models_writer(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(tmp_path / "entries"))
    world = World(tmp_path, owner="human", models=("model:1", "model:2"), tail=(), with_node=False)
    snapshot = capture(world)
    refused(world, snapshot, "needs_user_env_consent")
    result = run(world, snapshot, consent=("user_env",))
    assert result.status == "ready" and world.lock_entries == 0
    assert world.files() == ["models/checkpoints/model-1.safetensors",
                             "models/checkpoints/model-2.safetensors"]


def test_reusable_grant_route_stays_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(tmp_path / "entries"))
    world = World(tmp_path, grant={"id": "grant-1", "generation": 1})
    refused(world, capture(world), "not_authorized", consent=(world.code,))


@pytest.mark.parametrize("system", ["darwin", "win32"])
def test_beta_platform_apply_runs_with_notice(tmp_path, monkeypatch, system):
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(tmp_path / "entries"))
    world = World(tmp_path, models=("model:1",), tail=(), with_node=False)
    result = run(world, capture(world), platform=system)
    assert result.status == "ready"
    assert world.files() == ["models/checkpoints/model-1.safetensors"]
    envelope = apply_envelope(result)
    assert envelope["platform"]["beta"] is True
    # WS-3d: pinned on the one label (RS1.5 boundary_status), which replaced
    # approval_protection == "not_proven_on_this_platform" and "not yet proven".
    assert envelope["platform"]["protected_boundary"] == "not_proven"
    assert BETA_REPORT_URL in envelope["notice"] and "not proven" in envelope["notice"]
    assert envelope["notice"] == BETA_NOTICE


def test_this_runner_applies_and_is_labelled_for_its_platform(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(tmp_path / "entries"))
    world = World(tmp_path, models=("model:1",), tail=(), with_node=False)
    result = run(world, capture(world))
    assert result.status == "ready" and result.platform == apply_platform()
    linux = sys.platform.startswith("linux")
    assert result.platform["beta"] is (not linux)
    assert (apply_envelope(result)["notice"] is None) is linux
    assert apply_envelope(result)["notice"] == (None if linux else BETA_NOTICE)


def test_rs15_seams_are_named_and_custody_is_unbound_until_rs15_merges():
    assert [row["seam"] for row in RS15_SEAMS] == ["OperationCustody", "EffectProjection",
                                                    "EntryPublisher", "RestartWitness", "PlanObserver"]
    with pytest.raises(ApplyRefused) as caught:
        rs15_custody()
    assert caught.value.code == "custody_unavailable"
    assert UnprovenRestartWitness().ready({"prior_instance": None}) is False


@pytest.mark.parametrize("system", ["linux", "darwin", "win32"])
def test_apply_entry_shows_the_notice_and_refuses_until_rs15_custody(world, system, monkeypatch):
    from astrid.core.generation import requirements

    # The fresh public plan stands in for the WS-9 producer read.
    monkeypatch.setattr(requirements, "apply_snapshot",
                        lambda args: (Path(world.source), copy.deepcopy(world.plan), True, digest))
    out, err = textio.StringIO(), textio.StringIO()
    snapshot = capture(world)
    args = SimpleNamespace(apply=snapshot.digest, consent=[world.code])
    assert apply_main(args, output=out, errors=err, platform=system) == 2
    envelope = json.loads(out.getvalue())
    assert (envelope["status"], envelope["reason"]) == ("refused", "custody_unavailable")
    assert envelope["plan"] == world.plan and envelope["approved_digest"] == world.plan["digest"]
    assert world.files() == [] and world.requests == []
    # Before custody, read-only: digest mismatch, then P56 code admission.
    for consent, requested, reason in (([world.code], "0" * 64, "plan_changed"),
                                       ([], snapshot.digest, "not_authorized"),
                                       (["user_env"], snapshot.digest, "not_authorized"),
                                       (["code=000000000000"], snapshot.digest, "not_authorized")):
        out = textio.StringIO()
        args = SimpleNamespace(apply=requested, consent=consent)
        assert apply_main(args, output=out, errors=textio.StringIO(), platform=system) == 2
        assert json.loads(out.getvalue())["reason"] == reason
    assert world.files() == [] and world.requests == [] and world.installs == []
    if system == "linux":
        assert err.getvalue() == "" and envelope["notice"] is None
    else:
        assert BETA_REPORT_URL in err.getvalue() and envelope["notice"] in err.getvalue()
    # WS-3d (Lead ruling #2449 7687896902): Linux is non-beta with no notice;
    # every other platform carries exactly the one BETA_NOTICE.
    assert envelope["platform"]["beta"] is (system != "linux")
    assert envelope["notice"] == (None if system == "linux" else BETA_NOTICE)
    # Bound to the one coordinator (WS-3d: RS1.5's OperationRunner over the
    # enrolled custody home; fake transfer writers here), the same entry
    # applies the plan. Replaces the retired WS-3 build tuple and its "ready".
    from astrid.core.generation.requirements_apply_io import _production_build
    from astrid.core.generation.requirements_enrollment import custody_root, enroll
    from tests.core.generation.test_rs15_resume_contract import _build

    out, err = textio.StringIO(), textio.StringIO()
    case = _build(world.root.parent / "second", monkeypatch, with_node=False)
    monkeypatch.setattr(requirements, "apply_snapshot", lambda args: (
        case.source, copy.deepcopy(case.plan), True, case.producer.plan_digest))
    args = SimpleNamespace(apply=case.plan["digest"], consent=[], entry="mine")
    contexts = []

    def build(a):
        return _production_build(a, live=lambda: contexts.append(1) or case.context, bindings=case.bindings)

    # Same seams, before enrollment: a named refusal, non-zero exit, no
    # Runtime contact and no writes on the target, entry or custody.
    targets = sorted(p for p in Path(case.target["root"]).rglob("*"))
    assert apply_main(args, build=build, output=out, errors=textio.StringIO(), platform=system) == 2
    refused_envelope = json.loads(out.getvalue())
    assert (refused_envelope["status"], refused_envelope["reason"]) == ("refused", "custody_unavailable")
    assert contexts == [] and case.models.calls == [] and case.imports == []
    assert sorted(p for p in Path(case.target["root"]).rglob("*")) == targets
    assert not (case.root / "entries" / "mine").exists() and not custody_root().exists()
    out = textio.StringIO()
    enroll(case.context)
    code = apply_main(args, build=build, output=out, errors=err, platform=system)
    envelope = json.loads(out.getvalue())
    assert (code, envelope["status"], envelope["published"]) == (0, "complete", True)
    assert envelope["plan"] == case.plan and envelope["approved_digest"] == case.plan["digest"]
    assert (BETA_REPORT_URL in err.getvalue()) is (system != "linux")
    assert envelope["platform"]["beta"] is (system != "linux")
    assert envelope["notice"] == (None if system == "linux" else BETA_NOTICE)


def test_apply_entry_refuses_a_malformed_digest_without_reading(world):
    out, err = textio.StringIO(), textio.StringIO()
    args = SimpleNamespace(apply="https://name:secret@example.test/x", consent=[])
    called = []
    assert apply_main(args, build=lambda a: called.append(a), output=out, errors=err) == 2
    envelope = json.loads(out.getvalue())
    assert envelope["reason"] == "confirmation_required" and envelope["plan"] is None
    assert called == [] and "secret" not in out.getvalue() + err.getvalue()
