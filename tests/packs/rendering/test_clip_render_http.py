"""CR-3d joined proof: App-shaped HTTP through actual clip host claims.

Run against the Runtime CR-3d tip. The unchanged runtime.lock.json remains the
orchestrator's integration pin, so the two-tip hosted run is a joined claim.
"""

import copy
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from runtime_protocol import store as runtime_store
from runtime_protocol.daemon import RuntimeDaemon
from runtime_protocol.door import DoorConfig
from runtime_protocol.errors import RuntimeErrorBase
from runtime_protocol.service import RuntimeService
from runtime_protocol.store import RealmStore

from astrid.packs.rendering.actions.render.task_adapter import (
    CLIP_CHECK_CAPABILITY,
    CLIP_COPY_CAPABILITY,
    RenderExportRefused,
)
from tests.helpers.runtime import runtime_checkout
from tests.packs.rendering.test_clip_render import _lease
from tests.packs.rendering.test_clip_render_host import ClipCase
from tests.packs.rendering.test_python_element_adapter import pack


@pytest.fixture
def clip_http(pack, tmp_path, monkeypatch):
    # Real FFmpeg renders make this test multi-minute; the default 30 s attempt
    # lease would expire mid-run and mask the newer-admission fencing under
    # test. Lease length is not what this test proves.
    monkeypatch.setattr(runtime_store, "LEASE_SECONDS", 600)
    # Use the product's actual loopback door and scoped browser credential.
    # Hosted proof installs Runtime into site-packages but checks out the same
    # pinned source separately for fixtures. Locate the Runtime *source tree*
    # (the one locator tests use): on CI `runtime_protocol` may import from
    # site-packages, whose sibling `tests/` holds no `door_helpers`.
    checkout = Path(os.environ.get("ASTRID_RUNTIME_CHECKOUT", str(runtime_checkout())))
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


def _browser_rendered(case):
    """Point the fixture clip at a built-in element no pack runner draws (Remotion)."""
    clip = case.config["clips"][0]
    clip["clipType"] = "text-card"
    clip["elementRef"] = {"packId": "rendering", "kind": "effect", "id": "text-card"}
    clip.pop("params", None)
    case.publish("revision-2")
    return clip


def test_http_browser_rendered_element_is_admitted_then_refused_by_the_unprovisioned_runtime(clip_http):
    world, case = clip_http, clip_http.case
    _browser_rendered(case)
    # The browser-backed Remotion renderer draws a copy on its own runner, so it
    # is an admitted copy runner: both routes schedule its check instead of
    # refusing the element before any task is admitted.
    for key, lookup in (("render", False), ("lookup", True)):
        reply = world.request(key, lookup=lookup,
                              body={"project": case.project, "revision": "revision-2", "clip": "clip-1"})
        assert reply.status == 200, reply.body
        data = reply.json()["data"]
        assert data["phase"] == "check" and data["task"]["state"] == "queued", data
    # The renderer refuses the copy — never a silent draw elsewhere — and only
    # because this host provisions no server-owned Remotion runtime. The refusal
    # still names that missing runtime.
    with pytest.raises(RenderExportRefused, match="server-owned Remotion runtime"):
        case.run(CLIP_CHECK_CAPABILITY)
    # A refused render declares no copy.
    assert world.ok("lookup", lookup=True)["copy"] is None


def test_host_preview_admits_browser_rendered_elements_and_the_renderer_refuses_without_a_runtime(clip_http):
    from astrid.sdk.invocation import host_clip_preview_eligible, invoke_host_clip_preview

    case = clip_http.case

    def eligible():
        config = {key: value for key, value in case.snapshot["config"].items() if key != "clips"}
        config["registry"] = case.snapshot["registry"]
        return host_clip_preview_eligible(clip=case.snapshot["config"]["clips"][0], snapshot=config)

    assert eligible() is True
    config = {key: value for key, value in case.snapshot["config"].items() if key != "clips"}
    config["registry"] = case.snapshot["registry"]
    live = {"id": "clip-1", "clipType": "text-card", "track": "V1", "at": 0, "hold": 1}
    native = {"id": "clip-1", "clipType": "media", "track": "V1", "at": 0, "hold": 1,
              "elementRef": {"packId": "rendering", "kind": "effect", "id": "text-card"}}
    assert host_clip_preview_eligible(clip=live, snapshot=config) is False
    assert host_clip_preview_eligible(clip=native, snapshot=config) is False
    _browser_rendered(case)
    # The browser-backed Remotion renderer draws a copy of its own, so the
    # preview scheduler admits it exactly like an admitted pack renderer.
    assert eligible() is True
    scheduled = invoke_host_clip_preview(
        case.client, snapshot=case.snapshot, authority=case.authority, clip="clip-1",
        quality="preview", admission_key="preview-key", submit=case.submit,
    )
    assert scheduled["phase"] == "check" and scheduled["task"]["state"] == "queued"
    assert case.service.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
    # The renderer, not the scheduler, refuses the copy: never a silent draw
    # elsewhere, and it names the server-owned runtime this host has not provisioned.
    with pytest.raises(RenderExportRefused, match="server-owned Remotion runtime"):
        case.run(CLIP_CHECK_CAPABILITY)


def test_unadmitted_owner_refusal_is_a_capability_error_and_leaves_eligible_clip_admissible(pack, tmp_path, monkeypatch):
    from astrid.sdk.exceptions import CapabilityValidationError
    from astrid.sdk.invocation import invoke_host_clip_preview

    root = tmp_path / "realm"
    RealmStore.initialize(root).close()
    service = RuntimeService(root)
    try:
        case = ClipCase(service, pack, tmp_path, monkeypatch)
        refused = copy.deepcopy(case.config["clips"][0])
        refused.update({"id": "clip-2", "at": 3})
        refused["elementRef"] = {"packId": "py_fixture_unadmitted", "kind": "effect", "id": "py-square", "revision": "r"}
        case.config["clips"].append(refused)
        case.publish("revision-2")

        def preview(clip):
            return invoke_host_clip_preview(case.client, snapshot=case.snapshot, authority=case.authority,
                clip=clip, quality="preview", admission_key=f"preview-{clip}", submit=case.submit)

        with pytest.raises(CapabilityValidationError, match="not an admitted source pack") as caught:
            preview("clip-2")
        # Runtime's commit and settlement paths only isolate RuntimeErrorBase;
        # they must also isolate this installed-SDK refusal, which is not one.
        assert not isinstance(caught.value, RuntimeErrorBase)
        assert service.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        eligible = preview("clip-1")
        assert eligible["phase"] == "check" and eligible["task"]["state"] == "queued"
        assert service.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
    finally:
        service.close()


def _tasks(service):
    return service.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


def _admit_preview(case, *, key="preview-clip-1"):
    """Advance the automatic element preview one accepted commit schedules.

    The pinned Runtime (989517bdc9) predates its per-commit preview scheduler, so
    this calls the installed SDK entry such a commit uses, exactly as the accepted
    R1.1 mitigation drives the real host instead of Runtime's unlanded internals.
    """
    from astrid.sdk.invocation import invoke_host_clip_preview
    return invoke_host_clip_preview(case.client, snapshot=case.snapshot, authority=case.authority,
        clip="clip-1", quality="preview", admission_key=key, submit=case.submit)


def _preview_lookup(case, *, key="preview-clip-1"):
    """Read that scheduled attempt through the shared lookup path, admitting nothing new."""
    from astrid.sdk.invocation import invoke_host_clip_render
    return invoke_host_clip_render(case.client, snapshot=case.snapshot, authority=case.authority,
        clip="clip-1", quality="preview", submit=case.submit, idempotency_key=key, lookup_only=True)


@pytest.fixture
def preview_case(pack, tmp_path, monkeypatch):
    root = tmp_path / "realm"
    RealmStore.initialize(root).close()
    service = RuntimeService(root)
    try:
        yield ClipCase(service, pack, tmp_path, monkeypatch)
    finally:
        service.close()


def test_host_preview_observes_scheduled_check_and_copy_without_new_tasks(preview_case):
    case = preview_case
    # The commit scheduled exactly one preview check. Every later request must
    # observe that durable task rather than launching a separate check and stopping.
    scheduled = _admit_preview(case)
    assert scheduled["phase"] == "check" and scheduled["task"]["state"] == "queued"
    [row] = case.service.store.conn.execute("SELECT id FROM tasks").fetchall()
    for seen in (_admit_preview(case), _preview_lookup(case)):
        assert seen["phase"] == "check" and seen["task"]["task_id"] == row["id"]
    assert _tasks(case.service) == 1
    case.run(CLIP_CHECK_CAPABILITY)
    # A settled check completes a lookup even though no copy exists yet.
    looked = _preview_lookup(case)
    assert looked["phase"] == "complete" and looked["copy"] is None
    assert looked["task"]["capability_id"] == CLIP_CHECK_CAPABILITY
    # The explicit step follows the current automatic attempt into its copy...
    copying = _admit_preview(case)
    assert copying["phase"] == "copy" and copying["copy"] is None
    assert copying["task"]["capability_id"] == CLIP_COPY_CAPABILITY
    assert _admit_preview(case)["task"]["task_id"] == copying["task"]["task_id"]
    assert _tasks(case.service) == 2
    case.run(CLIP_COPY_CAPABILITY)
    # ...and both entries settle on the same current copy without a duplicate.
    for seen in (_preview_lookup(case), _admit_preview(case)):
        assert seen["phase"] == "complete" and seen["copy"]["current"] is True
    assert _tasks(case.service) == 2


@pytest.mark.parametrize("stage", ["check", "copy"])
@pytest.mark.parametrize("ending", ["failed", "cancelled"])
def test_host_preview_follows_scheduled_failure_or_cancellation_without_retry(preview_case, stage, ending):
    case = preview_case
    assert _admit_preview(case)["phase"] == "check"
    if stage == "copy":
        case.run(CLIP_CHECK_CAPABILITY)
        assert _admit_preview(case)["phase"] == "copy"
    claim = case.claim(CLIP_CHECK_CAPABILITY if stage == "check" else CLIP_COPY_CAPABILITY)
    if ending == "failed":
        case.service.fail_attempt(claim["attempt_id"], {**_lease(claim),
            "error": {"code": "executor_failed", "message": "fixture failure"}}, idempotency_key="fail-scheduled")
    else:
        case.service.cancel_task_canonical(claim["task_id"], idempotency_key="cancel-scheduled")
    tasks = _tasks(case.service)
    for lookup_only in (True, False, False):
        seen = _preview_lookup(case) if lookup_only else _admit_preview(case)
        if lookup_only and stage == "copy":
            # The lookup only reads its settled check; the copy's ending is the explicit step's to report.
            assert seen["phase"] == "complete" and seen["copy"] is None
        else:
            assert seen["task"]["task_id"] == claim["task_id"]
            assert seen["phase"] == stage and seen["task"]["state"] == ending
        assert _tasks(case.service) == tasks
