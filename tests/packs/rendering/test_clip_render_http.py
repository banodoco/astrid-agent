"""CR-3d joined proof: App-shaped HTTP through actual clip host claims.

Run against the Runtime CR-3d tip. The unchanged runtime.lock.json remains the
orchestrator's integration pin, so the two-tip hosted run is a joined claim.
"""

import json
import os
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
    for body, status in (({"project": case.project, "clip": "clip-1"}, 422),
                         ({**selector, "revision": "missing"}, 404)):
        reply = world.request(body=body)
        assert reply.status == status, reply.body
    for field in ("timeline_snapshot", "timeline_snapshot_ref", "timeline_authority", "renderer_pack_digest",
                  "expected_identity", "current", "inputs"):
        reply = world.request(body={**selector, field: "forged"})
        assert reply.status == 422, reply.body
    case.publish("revision-2")
    stale = world.request(body=selector)
    assert stale.status == 409, stale.body
    other = case.service.create_project({"slug": "other", "name": "Other"}, idempotency_key="other")
    foreign = world.request(body={**selector, "project": other["id"], "revision": "revision-2"})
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


def _schedule_preview(case):
    """Run Runtime's own scheduler for the saved revision, as an accepted commit does."""
    service = case.service
    from astrid.sdk.invocation import invoke_host_clip_preview, invoke_host_clip_render
    service.register_clip_hosts(clip=invoke_host_clip_render, preview=invoke_host_clip_preview)
    payload = json.loads(service.store.conn.execute(
        "SELECT payload_json FROM parent_composition_revisions WHERE id=?", (case.revision,)).fetchone()[0])
    [(clip, key)] = service._element_preview_targets(payload)
    service._advance_element_preview(project_id=case.project, timeline_id="timeline-1",
                                     revision_id=case.revision, clip=clip, admission_key=key)
    return key


def _task_count(case):
    return case.service.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


def _preview_body(case):
    return {"project": case.project, "revision": case.revision, "clip": "clip-1", "quality": "preview"}


def test_http_preview_request_follows_scheduled_check_and_copy_without_new_tasks(clip_http):
    world, case = clip_http, clip_http.case
    body = _preview_body(case)
    _schedule_preview(case)
    [scheduled] = case.service.store.conn.execute("SELECT id FROM tasks").fetchall()
    for key, lookup in (("lookup", True), ("explicit", False)):
        seen = world.ok(key, lookup=lookup, body=body)
        assert seen["phase"] == "check" and seen["task"]["task_id"] == scheduled["id"]
    case.run(CLIP_CHECK_CAPABILITY)
    # A settled check completes a lookup even though no copy exists yet.
    looked = world.ok("lookup", lookup=True, body=body)
    assert looked["phase"] == "complete" and looked["copy"] is None
    assert looked["task"]["capability_id"] == CLIP_CHECK_CAPABILITY
    copying = world.ok("explicit", body=body)
    assert copying["phase"] == "copy" and copying["copy"] is None
    assert copying["task"]["capability_id"] == CLIP_COPY_CAPABILITY
    case.run(CLIP_COPY_CAPABILITY)
    for key, lookup in (("lookup", True), ("explicit", False)):
        finished = world.ok(key, lookup=lookup, body=body)
        assert finished["phase"] == "complete" and finished["copy"]["current"] is True
    assert _task_count(case) == 2


@pytest.mark.parametrize("stage", ["check", "copy"])
@pytest.mark.parametrize("ending", ["failed", "cancelled"])
def test_http_preview_request_reports_scheduled_failure_or_cancellation_without_retry(clip_http, stage, ending):
    world, case = clip_http, clip_http.case
    body = _preview_body(case)
    _schedule_preview(case)
    if stage == "copy":
        case.run(CLIP_CHECK_CAPABILITY)
    claim = case.claim(CLIP_CHECK_CAPABILITY if stage == "check" else CLIP_COPY_CAPABILITY)
    if ending == "failed":
        case.service.fail_attempt(claim["attempt_id"], {**_lease(claim),
            "error": {"code": "executor_failed", "message": "fixture failure"}}, idempotency_key="fail-scheduled")
    else:
        case.service.cancel_task_canonical(claim["task_id"], idempotency_key="cancel-scheduled")
    tasks = _task_count(case)
    for key, lookup in (("lookup", True), ("explicit", False), ("explicit", False)):
        seen = world.ok(key, lookup=lookup, body=body)
        if lookup and stage == "copy":
            # The lookup only reads its settled check; the copy's ending is the explicit step's to report.
            assert seen["phase"] == "complete" and seen["copy"] is None
        else:
            assert seen["task"]["task_id"] == claim["task_id"]
            assert seen["phase"] == stage and seen["task"]["state"] == ending
        assert _task_count(case) == tasks
