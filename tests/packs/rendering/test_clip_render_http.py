"""CR-3d joined proof: App-shaped HTTP through actual clip host claims.

Run against the Runtime CR-3d tip. The unchanged runtime.lock.json remains the
orchestrator's integration pin, so the two-tip hosted run is a joined claim.
"""

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import runtime_protocol

from runtime_protocol.daemon import RuntimeDaemon
from runtime_protocol.door import DoorConfig
from runtime_protocol.store import RealmStore
from tests.packs.rendering.test_clip_render import _lease
from tests.packs.rendering.test_clip_render_host import ClipCase
from tests.packs.rendering.test_python_element_adapter import pack
from astrid.packs.rendering.actions.render.task_adapter import CLIP_CHECK_CAPABILITY, CLIP_COPY_CAPABILITY


@pytest.fixture
def clip_http(pack, tmp_path, monkeypatch):
    # Use the product's actual loopback door and scoped browser credential.
    # Hosted proof installs Runtime into site-packages but checks out the
    # same pinned source separately for fixtures. Use that explicit checkout.
    checkout = Path(os.environ.get("ASTRID_RUNTIME_CHECKOUT", str(Path(runtime_protocol.__file__).resolve().parents[1])))
    monkeypatch.syspath_prepend(str(checkout / "tests"))
    from door_helpers import HOSTED, DoorWorld

    root = tmp_path / "http-realm"
    RealmStore.initialize(root).close()
    credential = tmp_path / "product.json"
    daemon = RuntimeDaemon(root, support_root=tmp_path / "support", authoring_profile="astrid",
                           door=DoorConfig(origin=HOSTED, port=0, credential_file=credential)).start()
    world = DoorWorld(tmp_path, daemon, credential)
    try:
        world.provision()
        case = ClipCase(daemon.service, pack, tmp_path, monkeypatch)

        def request(key="render", *, body=None, lookup=False):
            value = body if body is not None else {"project": case.project, "revision": case.revision, "clip": "clip-1"}
            return world.call("/api/runtime/v1/clip-renders" + ("/lookup" if lookup else ""), "POST",
                headers={"Content-Type": "application/json", "Idempotency-Key": key}, body=json.dumps(value).encode())

        def ok(key="render", *, lookup=False, body=None):
            reply = request(key, lookup=lookup, body=body)
            assert reply.status == 200, reply.body
            value = reply.json()
            assert value["receipt"]["command_kind"] == "task.create"
            return value["data"]

        yield SimpleNamespace(case=case, world=world, request=request, ok=ok)
    finally:
        daemon.stop()


def test_http_clip_request_runs_shared_check_copy_and_returns_managed_objects(clip_http):
    world, case = clip_http, clip_http.case
    pending = world.ok()
    assert pending["phase"] == "check" and pending["task"]["state"] == "queued"
    values = pending["task"]["spec"]["spec"]["inputs"]
    assert "timeline_snapshot" not in values
    assert values["timeline_snapshot_ref"]["source_kind"] == "revision"
    assert values["timeline_authority"]["parent_revision_id"] == "revision-1"
    assert "renderer_pack_digest" in values
    assert world.ok()["task"]["task_id"] == pending["task"]["task_id"]
    case.run(CLIP_CHECK_CAPABILITY)
    queued = world.ok()
    assert queued["phase"] == "copy" and queued["copy"] is None
    assert world.ok()["task"]["task_id"] == queued["task"]["task_id"]
    case.run(CLIP_COPY_CAPABILITY)
    finished = world.ok()
    assert finished["phase"] == "complete" and finished["copy"]["current"] is True
    assert finished["task"]["task_id"] == queued["task"]["task_id"]
    for port, output in finished["copy"]["outputs"].items():
        assert port in {"clip_copy", "contact_sheet"}
        assert output["task_id"] == queued["task"]["task_id"]
        assert output["attempt_id"] == finished["copy"]["attempt_id"]
        assert "path" not in output
        read = world.world.call("/api/runtime/v1/objects/" + output["object_id"])
        assert read.status == 200 and len(read.body) == output["size"]
    assert case.service.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 2


def test_http_missing_stale_revision_and_caller_authority_are_refused(clip_http):
    world, case = clip_http, clip_http.case
    selector = {"project": case.project, "revision": "revision-1", "clip": "clip-1"}
    # Both routes hand the parsed body to the freeze unchanged, so a missing
    # selector field or a caller-supplied authority field is refused before
    # anything indexes or projects it. The render route and the lookup route
    # share one handler, so each refusal is checked on both.
    for lookup in (False, True):
        for missing in ("project", "revision", "clip"):
            reply = world.request(body={k: v for k, v in selector.items() if k != missing}, lookup=lookup)
            assert reply.status == 422, reply.body
        unknown = world.request(body={**selector, "revision": "missing"}, lookup=lookup)
        assert unknown.status == 404, unknown.body
        for field in ("timeline_snapshot", "timeline_snapshot_ref", "timeline_authority", "renderer_pack_digest",
                      "expected_identity", "current", "inputs"):
            reply = world.request(body={**selector, field: "forged"}, lookup=lookup)
            assert reply.status == 422, reply.body
    case.publish("revision-2")
    other = case.service.create_project({"slug": "other", "name": "Other"}, idempotency_key="other")
    for lookup in (False, True):
        stale = world.request(body=selector, lookup=lookup)
        assert stale.status == 409, stale.body
        foreign = world.request(body={**selector, "project": other["id"], "revision": "revision-2"}, lookup=lookup)
        assert foreign.status == 404, foreign.body
    assert case.service.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_http_newer_admission_fences_late_copy_after_newer_failure(clip_http):
    world, case = clip_http, clip_http.case
    world.ok("old")
    case.run(CLIP_CHECK_CAPABILITY)
    world.ok("old")
    late = case.claim(CLIP_COPY_CAPABILITY)
    _, late_outputs = case.execute(late)
    case.config["clips"][0]["params"]["size"] = 21
    case.publish("revision-2")
    world.ok("new")
    checking = case.claim(CLIP_CHECK_CAPABILITY, worker="worker-b")
    _, checked_outputs = case.execute(checking)
    case.settle(checking, checked_outputs)
    newer = world.ok("new")
    assert newer["phase"] == "copy"
    failed = case.claim(CLIP_COPY_CAPABILITY, worker="worker-b")
    case.service.fail_attempt(failed["attempt_id"], {**_lease(failed),
        "error": {"code": "executor_failed", "message": "fixture failure"}}, idempotency_key="fail-new")
    case.settle(late, late_outputs)
    assert world.ok("new")["task"]["state"] == "failed"
    world.ok("lookup", lookup=True)
    case.run(CLIP_CHECK_CAPABILITY)
    found = world.ok("lookup", lookup=True)
    assert found["phase"] == "complete" and found["copy"] is None


def test_http_preview_quality_round_trip_and_full_isolation(clip_http):
    world, case = clip_http, clip_http.case
    body = {"project": case.project, "revision": case.revision, "clip": "clip-1", "quality": "preview"}
    for bad in ("unknown", "", None, 1, True, []):
        response = world.request(body={**body, "quality": bad})
        assert response.status == 422, response.body
    assert case.service.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    checked = world.ok("preview", body=body)
    assert checked["task"]["spec"]["spec"]["inputs"]["quality"] == "preview"
    case.run(CLIP_CHECK_CAPABILITY)
    queued = world.ok("preview", body=body)
    assert queued["phase"] == "copy"
    case.run(CLIP_COPY_CAPABILITY)
    preview = world.ok("preview", body=body)
    assert preview["copy"]["current"] is True
    assert world.ok("preview", body=body)["copy"] == preview["copy"]
    full_check = world.ok("full")
    assert full_check["task"]["spec"]["spec"]["inputs"]["quality"] == "full"
    case.run(CLIP_CHECK_CAPABILITY)
    assert world.ok("full")["phase"] == "copy"
    case.run(CLIP_COPY_CAPABILITY)
    full = world.ok("full")
    assert full["copy"]["current"] is True
    assert full["copy"]["render_identity"] != preview["copy"]["render_identity"]
    assert world.ok("preview", body=body)["copy"] == preview["copy"]


@pytest.fixture
def preview_world(tmp_path, monkeypatch):
    # Runtime's own scheduling fixture, driven here by the actual installed SDK
    # entry instead of its CPU stand-in.
    checkout = Path(os.environ.get("ASTRID_RUNTIME_CHECKOUT", str(Path(runtime_protocol.__file__).resolve().parents[1])))
    monkeypatch.syspath_prepend(str(checkout / "tests"))
    # Runtime's tests name their sibling helper as ``tests.astrid_checkout``;
    # this tree's own ``tests`` package owns that name, so load Runtime's file
    # under it for the imports its fixtures make.
    spec = importlib.util.spec_from_file_location("tests.astrid_checkout", checkout / "tests" / "astrid_checkout.py")
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    monkeypatch.setitem(sys.modules, "tests.astrid_checkout", helper)
    from test_element_preview_tasks import PreviewWorld, _admitted_owner_clip, _element_clip

    world = PreviewWorld(tmp_path)
    # ``py_fixture`` is declared by no source pack in this tree; ``rendering`` is.
    world.clips = [_element_clip("element-a"), _admitted_owner_clip("element-b")]
    try:
        yield world
    finally:
        world.service.close()


def test_installed_preview_refusal_keeps_accepted_edit_and_schedules_eligible_clip(preview_world):
    from astrid.sdk.invocation import invoke_host_clip_preview

    world = preview_world
    world.service.register_clip_hosts(preview=invoke_host_clip_preview)
    outcome = world.commit("edit-1")
    # The SDK refuses the unadmitted owner with CapabilityValidationError, which
    # is not a Runtime error; the commit must still return its receipt and head.
    assert outcome["data"]["status"] == "accepted"
    revision = outcome["data"]["canonical_document"]["parent_revision"]["revision_id"]
    assert world.service.get_project_timeline(world.project, "main")["head_revision_id"] == revision
    previews = {row["clip"]: row for row in world.previews()}
    assert set(previews) == {"element-b"} and previews["element-b"]["stage"] == "check"
    assert world.task_count() == 1
    replay = world.replay()
    assert replay["data"]["canonical_document"]["parent_revision"]["revision_id"] == revision
    assert {row["task_id"] for row in world.previews()} == {previews["element-b"]["task_id"]}
    assert world.task_count() == 1


def test_installed_preview_refusal_after_settlement_keeps_the_settled_attempt(preview_world):
    from astrid.sdk.invocation import invoke_host_clip_preview
    from test_element_preview_tasks import _claim, _identity_output, _settle

    world = preview_world
    world.commit("edit-1")  # the CPU stand-in admits one check per clip
    check = _claim(world.service, CLIP_CHECK_CAPABILITY)
    asked = []

    def installed(**kwargs):
        asked.append(kwargs["clip"])
        return invoke_host_clip_preview(**kwargs)

    world.service.register_clip_hosts(preview=installed)
    record = _settle(world.service, check, _identity_output("a1" * 32), key="settle-check")
    assert asked == ["element-a"]
    assert record["data"]["task_id"] == check["task_id"]
    assert record["data"]["state"] == "succeeded"
    states = {(row["clip"], row["stage"]): row["status"] for row in world.previews()}
    assert states[("element-a", "check")] == "completed"
    assert ("element-a", "copy") not in states
