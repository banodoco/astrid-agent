"""CR-3 copy lookup over the real Runtime task/attempt/object ledger."""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from runtime_protocol.errors import LeaseError
from runtime_protocol.service import RuntimeService
from runtime_protocol.store import RealmStore

from astrid.packs.rendering.actions.render.task_adapter import (
    CLIP_CHECK_CAPABILITY,
    CLIP_COPY_CAPABILITY,
    RenderExportRefused,
    select_clip,
)
from astrid.sdk.invocation import lookup_clip_copy


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@pytest.fixture
def ledger(tmp_path):
    root = tmp_path / "realm"
    RealmStore.initialize(root).close()
    service = RuntimeService(root)
    project = service.create_project({"slug": "clip-fixture", "name": "Clip Fixture"}, idempotency_key="project")["id"]
    capability_digest = _digest(CLIP_COPY_CAPABILITY.encode())
    service.register_capability({"capability_id": CLIP_COPY_CAPABILITY, "definition_digest": capability_digest})
    for worker in ("a", "b"):
        service.register_executor({"executor_id": worker, "capabilities": [CLIP_COPY_CAPABILITY]},
                                  idempotency_key="worker-" + worker)

    def tasks(project, **kwargs):
        page = service.list_project_tasks(project, **kwargs)
        return page["items"], page.get("next_cursor")

    client = SimpleNamespace(tasks=SimpleNamespace(list=tasks, list_managed_outputs=service.managed_outputs),
                             media=SimpleNamespace(read_bytes=lambda digest: service.object(digest)[1]))

    def admit(key, identity, version, worker="a", quality=None):
        values = {"clip": "clip-1", "expected_identity": identity,
                  **({"quality": quality} if quality is not None else {}),
                  "timeline_authority": {"timeline_id": "timeline-1", "config_version": version}}
        created = service.create_task({"project": project, "capability_id": CLIP_COPY_CAPABILITY,
                                       "capability_digest": capability_digest, "input_object_ids": [],
                                       "idempotency_key": key, "spec": {"inputs": values}})
        attempt = service.claim_next({"executor_id": worker, "capability_ids": [CLIP_COPY_CAPABILITY],
                                      "runtime_epoch": service.health()["runtime_epoch"]},
                                     idempotency_key=key + "-claim")
        assert attempt["task_id"] == created["task"]["id"]
        return created["task"]["id"], attempt

    def lookup(identity, quality="full"):
        return lookup_clip_copy(client, project=project, timeline_id="timeline-1",
                                clip_id="clip-1", render_identity=identity, quality=quality)

    try:
        yield service, admit, lookup
    finally:
        service.close()


def _output(port, data, filename, media_type, ordinal):
    return {"name": port, "output_port": port, "filename": filename, "kind": "object",
            "digest": _digest(data), "media_type": media_type, "size": len(data),
            "data_base64": base64.b64encode(data).decode("ascii"),
            "role": "result", "durability": "durable", "ordinal": ordinal}


def _outputs(key):
    return [_output("clip_copy", (key + "-video").encode(), "clip.webm", "video/webm", 0),
            _output("contact_sheet", (key + "-sheet").encode(), "contact-sheet.png", "image/png", 1)]


def _lease(attempt):
    return {key: attempt[key] for key in ("lease_id", "fence", "runtime_epoch")}


def _settle(service, attempt, key):
    service.settle_attempt(attempt["attempt_id"], {**_lease(attempt), "outputs": _outputs(key)},
                           idempotency_key=key + "-settle")


def test_fenced_copy_lookup_stale_and_missing(ledger):
    service, admit, lookup = ledger
    task, attempt = admit("first", "a" * 64, 1)
    assert lookup("a" * 64) is None
    with pytest.raises(LeaseError):
        service.settle_attempt(attempt["attempt_id"],
                               {**_lease(attempt), "fence": attempt["fence"] + 1,
                                "outputs": _outputs("first")}, idempotency_key="wrong-fence")
    assert lookup("a" * 64) is None
    _settle(service, attempt, "first")
    found = lookup("a" * 64)
    assert found["current"] is True
    assert found["task"]["task_id"] == task
    assert set(found["outputs"]) == {"clip_copy", "contact_sheet"}
    assert lookup("b" * 64)["current"] is False
    service.cas.path_for(_digest(b"first-sheet").removeprefix("sha256:")).unlink()
    assert lookup("a" * 64) is None


def test_newer_identity_fences_late_result_and_preserves_prior_copy_on_failure(ledger):
    service, admit, lookup = ledger
    first, a = admit("first", "a" * 64, 1)
    _settle(service, a, "first")
    time.sleep(0.02)
    _, late = admit("late", "b" * 64, 2)
    time.sleep(0.02)
    _, failed = admit("failed", "c" * 64, 3, worker="b")
    service.fail_attempt(failed["attempt_id"], {**_lease(failed), "error": {"code": "executor_failed", "message": "fixture failure"}},
                         idempotency_key="failed-settle")
    time.sleep(0.02)
    _settle(service, late, "late")
    found = lookup("c" * 64)
    assert found["task"]["task_id"] == first
    assert found["current"] is False
    newest, attempt = admit("newest", "c" * 64, 3, worker="b")
    _settle(service, attempt, "newest")
    assert lookup("c" * 64)["task"]["task_id"] == newest
    assert lookup("c" * 64)["current"] is True


#: The film route's own capability: a clip request registers none of its jobs.
FILM_CAPABILITY = "rendering.render"


def _jobs(service, project, capability=None):
    """The ledger's own jobs for the project, read back per capability."""
    rows = service.list_project_tasks(project, limit=50)["items"]
    return [row for row in rows if capability is None or row.get("capability_id") == capability]


def _observed(lookup, identity="a" * 64):
    """The job one lookup of this identity settles on, as its task and attempt."""
    found = lookup(identity)
    return None if found is None else (found["task"]["task_id"], found["task"]["attempt_id"])


def _admit_check_job(service, project, key, identity):
    """The request's own check stage, admitted and settled as the Runtime admits it."""
    service.register_capability({"capability_id": CLIP_CHECK_CAPABILITY,
                                 "definition_digest": _digest(CLIP_CHECK_CAPABILITY.encode())})
    service.register_executor({"executor_id": "checker", "capabilities": [CLIP_CHECK_CAPABILITY]},
                              idempotency_key="checker")
    service.create_task({"project": project, "capability_id": CLIP_CHECK_CAPABILITY,
                         "capability_digest": _digest(CLIP_CHECK_CAPABILITY.encode()), "input_object_ids": [],
                         "idempotency_key": key,
                         "spec": {"inputs": {"clip": "clip-1", "quality": "full",
                                             "timeline_authority": {"timeline_id": "timeline-1",
                                                                    "config_version": 1}}}})
    attempt = service.claim_next({"executor_id": "checker", "capability_ids": [CLIP_CHECK_CAPABILITY],
                                  "runtime_epoch": service.health()["runtime_epoch"]},
                                 idempotency_key=key + "-claim")
    service.settle_attempt(attempt["attempt_id"], {**_lease(attempt), "outputs": [
        _output("clip_identity", json.dumps({"identity": identity, "quality": "full"}).encode(),
                "clip-identity.json", "application/json", 0)]}, idempotency_key=key + "-settle")
    return attempt["task_id"]


def test_one_request_counts_one_copy_job_apart_from_its_check_and_no_film_job(ledger):
    """One press is one copy job, counted from the ledger's own rows per capability.

    The request's check stage is a real settled job of another kind beside it, so a check can
    never be counted as the copy, and a clip request registers no film job at all.
    """
    service, admit, lookup = ledger
    copy_job, copy_attempt = admit("request-copy", "a" * 64, 1)
    project = copy_attempt["project_id"]
    _settle(service, copy_attempt, "first")
    _admit_check_job(service, project, "request-check", "a" * 64)

    assert sorted(row["capability_id"] for row in _jobs(service, project)) == [
        CLIP_CHECK_CAPABILITY, CLIP_COPY_CAPABILITY]
    assert _jobs(service, project, FILM_CAPABILITY) == []
    # The check settled a result of its own kind; the one copy job is still the job the request
    # registered, so a settled check is never read back as that copy.
    assert [row["state"] for row in _jobs(service, project, CLIP_CHECK_CAPABILITY)] == ["succeeded"]
    assert _observed(lookup) == (copy_job, copy_attempt["attempt_id"])

    # The repeat press and the reconnect observe that one job again, and register nothing: the
    # Runtime answers a repeated admission key with the job it already has.
    assert {_observed(lookup) for _ in range(3)} == {(copy_job, copy_attempt["attempt_id"])}
    replay = service.create_task({"project": project, "capability_id": CLIP_COPY_CAPABILITY,
                                  "capability_digest": _digest(CLIP_COPY_CAPABILITY.encode()),
                                  "input_object_ids": [], "idempotency_key": "request-copy",
                                  "spec": {"inputs": {"clip": "clip-1", "expected_identity": "a" * 64,
                                                      "timeline_authority": {"timeline_id": "timeline-1",
                                                                             "config_version": 1}}}})
    assert replay["task"]["id"] == copy_job
    assert sorted(row["capability_id"] for row in _jobs(service, project)) == [
        CLIP_CHECK_CAPABILITY, CLIP_COPY_CAPABILITY]

    # A film job of the same timeline is the film route's job: it is no copy of this clip, so it
    # is neither counted as one nor ever the job a lookup settles on.
    service.register_capability({"capability_id": FILM_CAPABILITY,
                                 "definition_digest": _digest(FILM_CAPABILITY.encode())})
    service.create_task({"project": project, "capability_id": FILM_CAPABILITY,
                         "capability_digest": _digest(FILM_CAPABILITY.encode()), "input_object_ids": [],
                         "idempotency_key": "film", "spec": {"inputs": {"timeline_ref": "timeline-1"}}})
    assert _observed(lookup) == (copy_job, copy_attempt["attempt_id"])
    assert [row["capability_id"] for row in _jobs(service, project, CLIP_COPY_CAPABILITY)] == [
        CLIP_COPY_CAPABILITY]


def test_same_producer_returning_on_one_unchanged_revision_settles_a_distinct_fresh_result(ledger):
    """The same producer returning on one unchanged revision settles a distinct fresh result.

    A second job of the same identity, saved revision and quality is not a settled result while
    it runs, and its own settlement — a new task, attempt and bytes — is what the lookup returns
    for that revision afterwards, never the earlier row it succeeded.
    """
    service, admit, lookup = ledger
    first, first_attempt = admit("first", "a" * 64, 1)
    project = first_attempt["project_id"]
    _settle(service, first_attempt, "first")
    settled = lookup("a" * 64)
    assert settled["task"]["task_id"] == first and settled["current"] is True
    assert settled["outputs"]["clip_copy"][1] == b"first-video"

    # The producer returns on the unchanged revision: one more job of the same identity under the
    # revision's own version, admitted later as the ledger orders admissions. While it runs, the
    # settled copy is still what the request observes — a pending job is not a result.
    time.sleep(0.02)
    returned, returned_attempt = admit("returned", "a" * 64, 1)
    assert returned != first
    assert _observed(lookup) == (first, first_attempt["attempt_id"])

    _settle(service, returned_attempt, "second")
    fresh = lookup("a" * 64)
    assert fresh["task"]["task_id"] == returned
    assert fresh["task"]["attempt_id"] == returned_attempt["attempt_id"]
    assert fresh["task"]["attempt_id"] != first_attempt["attempt_id"]
    assert fresh["current"] is True and fresh["render_identity"] == "a" * 64
    assert fresh["outputs"]["clip_copy"][1] == b"second-video"
    assert fresh["outputs"]["contact_sheet"][1] == b"second-sheet"
    # Two presses, one copy job each, no film job, and the lookups themselves registered nothing.
    assert [row["capability_id"] for row in _jobs(service, project)] == [
        CLIP_COPY_CAPABILITY, CLIP_COPY_CAPABILITY]


@pytest.mark.parametrize("kind", ["video", "image", "audio", "text", "shot"])
def test_native_clip_refused_with_inspection_and_range_guidance(kind):
    with pytest.raises(RenderExportRefused, match="timelines show --clip.*timelines render --range"):
        select_clip({"clips": [{"id": "native", "clipType": kind}]}, "native")


# Reuse the trusted source-tree fixture, including its discovery and origin
# gate. No production pack selection or origin check is mocked.
from tests.packs.rendering.test_python_element_adapter import (
    H,
    W,
    _clip,
    _element_only_timeline,
    _load,
    pack,
)


def _host_selection(pack, payload):
    from astrid.core.execution.generic_host import GenericPackHost
    from astrid.packs.rendering.actions.render import task_adapter

    root = Path(task_adapter.__file__).resolve().parents[2]
    host = object.__new__(GenericPackHost)
    host.pack_roots = ()
    host._pack_source_roots = {"rendering": root, "py_fixture": pack.resolve()}
    host.client = SimpleNamespace(get_object=lambda digest: payload)
    record = SimpleNamespace(id=CLIP_COPY_CAPABILITY, definition=SimpleNamespace(
        metadata={"source_pack": "rendering", "pack_root": str(root), "action_invocation": True},
    ))
    return host, record


def _frozen_claim(pack, *, owner="py_fixture", expected=None):
    from astrid.core.pack.identity import pack_digest

    payload = json.dumps({"config": {"clips": [{"id": "clip-1",
        "elementRef": {"packId": owner, "kind": "effect", "id": "py-square"}}]},
        "registry": {"assets": {}}}, sort_keys=True).encode()
    digest = _digest(payload)
    values = {"clip": "clip-1", "renderer_pack": owner,
              "renderer_pack_digest": expected if expected is not None else pack_digest(pack),
              "timeline_snapshot_ref": {"digest": digest, "source_kind": "revision"}}
    return payload, {"input_object_ids": [digest], "spec": {"spec": {"inputs": values}}}


def test_clip_claim_selects_only_discovered_owner_without_changing_other_selection(pack):
    payload, claim = _frozen_claim(pack)
    host, record = _host_selection(pack, payload)
    selected = host._selected_pack_map(record, task_data=claim)
    assert set(selected) == {"rendering", "py_fixture"}
    assert selected["py_fixture"]["root"] == str(pack.resolve())
    film = SimpleNamespace(id="rendering.render", definition=record.definition)
    assert host._selected_pack_map(film, task_data=claim) == host._selected_pack_map(film)
    assert set(host._selected_pack_map(film)) == {"rendering"}


def test_clip_claim_refuses_undiscovered_owner(pack):
    from astrid.core.execution.host_errors import HostError

    payload, claim = _frozen_claim(pack, owner="undiscovered")
    host, record = _host_selection(pack, payload)
    with pytest.raises(HostError, match="not discovered"):
        host._selected_pack_map(record, task_data=claim)


def test_clip_claim_refuses_wrong_owner_digest(pack):
    from astrid.core.execution.host_errors import HostError

    payload, claim = _frozen_claim(pack, expected="0" * 64)
    host, record = _host_selection(pack, payload)
    with pytest.raises(HostError, match="source digest mismatch"):
        host._selected_pack_map(record, task_data=claim)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg unavailable")
def test_real_python_clip_copy_from_frozen_runtime_snapshot(pack, tmp_path, monkeypatch):
    from PIL import Image

    from astrid.core.element.catalog import _element_revision
    from astrid.core.pack.identity import pack_digest
    from astrid.core.rendering.verified_source import SOURCE_ENV, PreparedTimelineInputs
    from astrid.packs.rendering.actions.render.task_adapter import (
        CLIP_CHECK_CAPABILITY,
        execute_clip_task,
    )

    _load(pack)
    # Pin the discovered definition, including its registry priority and
    # manifest-declared resource closure, not the direct fixture loader DTO.
    from astrid.core.element.registry import load_default_registry
    definition = load_default_registry().get("effect", "py-square", pack_id="py_fixture")
    clip = _clip("clip-1", 2, track="video")
    clip.pop("hold")
    clip.update({"from": .2, "to": .6, "elementRef": {
        "packId": "py_fixture", "kind": "effect", "id": "py-square",
        "revision": _element_revision(definition),
    }})
    config = _element_only_timeline(clip)
    snapshot = {"config": config, "registry": {"assets": {}}}
    # The fixture submits the projected snapshot to the real generic Runtime
    # admission path (SDK resolution is tested separately). Runtime stores and
    # validates the revision reference; the real host hydrates and verifies it.
    root = tmp_path / "clip-realm"
    RealmStore.initialize(root).close()
    service = RuntimeService(root)
    try:
        project = service.create_project({"slug": "clip-project", "name": "Clip Project"},
                                         idempotency_key="project")["id"]
        service.create_timeline(project, "timeline-1", idempotency_key="timeline")
        # Use the same real acceptance-store seam as Runtime's direct-render
        # fixture: no competing SQLite writer installs authored rows.
        import copy

        from runtime_protocol.timeline_commit_store import (
            TimelineCommitStore,
            digest,
            request_identity,
        )
        from runtime_protocol.timeline_commit_validation import validate_commit_value

        commits = TimelineCommitStore(service.store, validate_prepared=lambda value: validate_commit_value(value, "PreparedCommit"))
        head = commits.bootstrap(project, "timeline-1", authorize=lambda: None)
        document = commits.revision_closure(project, "timeline-1", head["revision_id"])
        parent = document["parent_revision"]
        before = copy.deepcopy(parent["payload"])
        parent["payload"] = {**copy.deepcopy(snapshot), "clips": copy.deepcopy(config["clips"]), "occurrences": []}
        parent["revision_id"] = "clip-source-revision"
        parent["content_digest"] = digest(parent["payload"])
        command = {"schema_version": 1, "op": "fixture.clip-render-source", "version": "1", "select": None, "args": {}}
        request = {"api_version": 1, "project_id": project, "timeline_id": "timeline-1",
                   "base_revision_id": head["revision_id"], "base_publication_id": head["publication_id"],
                   "commands": [command]}
        context = {"request": request, "invocation": {"operation": "commitTimeline",
                   "path": f"/v1/projects/{project}/timelines/timeline-1/commit", "body": copy.deepcopy(request)},
                   "idempotency_key": "clip-source", "realm_id": service.realm["id"], "publisher": "host-render-fixture"}
        context["request_hash"] = request_identity(context)
        record = {"ordinal": 0, "command": command, "writes": [
            {"ref": "parent", "path": [key], "before": {"state": "present", "value": before[key]},
             "after": {"state": "present", "value": value}} for key, value in parent["payload"].items()
        ], "reads": [], "selections": [], "bindings": [], "created": [], "dependencies": [], "derived_writes": []}
        accepted = commits.accept(context, {
            "expected_head": head, "canonical_document": document, "document_digest": digest(document),
            "records": {"schema_version": 1, "commands": [record], "undo_of": [], "restored_from": None},
            "id_map": {}, "semantic_events": [], "provider_version": "host-render-fixture",
            "compiler_version": "host-render-fixture",
        }, authorize=lambda: None)
        assert accepted["data"]["status"] == "accepted"
        revision = service.get_project_parent_composition_revision(project, "timeline-1", accepted["data"]["accepted_revision_id"])
        assert revision["payload"]["config"] == snapshot["config"]
        authority = {"project_id": project, "timeline_id": "timeline-1",
                     "parent_revision_id": revision["revision_id"],
                     "parent_content_digest": revision["content_digest"],
                     "config_version": service.get_project_timeline(project, "timeline-1")["version"]}
        for cap in (CLIP_CHECK_CAPABILITY, CLIP_COPY_CAPABILITY):
            service.register_capability({"capability_id": cap, "definition_digest": _digest(cap.encode())})
        service.register_executor({"executor_id": "worker", "capabilities": [
            CLIP_CHECK_CAPABILITY, CLIP_COPY_CAPABILITY]}, idempotency_key="worker")
        host, record = _host_selection(pack, b"")
        host.client = SimpleNamespace(get_object=lambda digest: service.object(digest)[1])
        values = {"clip": "clip-1", "renderer_pack": "py_fixture",
                  "renderer_pack_digest": pack_digest(pack),
                  "timeline_snapshot": snapshot, "timeline_authority": authority}

        def run(cap, key, *, identity=None):
            admitted = service.create_task({"project": project, "capability_id": cap,
                "capability_digest": _digest(cap.encode()), "input_object_ids": [],
                "idempotency_key": key, "spec": {"inputs": {
                    **values, **({"expected_identity": identity} if identity else {}),
                }}})
            claim = service.claim_next({"executor_id": "worker", "capability_ids": [cap],
                "runtime_epoch": service.health()["runtime_epoch"]}, idempotency_key=key + "-claim")
            assert claim["task_id"] == admitted["task"]["id"]
            selection = host._selected_pack_map(SimpleNamespace(id=cap, definition=record.definition),
                                               task_data=claim)
            monkeypatch.setenv("ASTRID_SELECTED_PACK_MAP", json.dumps(selection))
            attempt = tmp_path / key
            attempt.mkdir()
            prepared = host._materialize_inputs(claim["spec"], attempt)
            env = {}
            PreparedTimelineInputs.handoff_source(prepared, env)
            assert SOURCE_ENV in env
            monkeypatch.setenv(SOURCE_ENV, env[SOURCE_ENV])
            out = attempt / "outputs"
            actual_identity = execute_clip_task(timeline=Path(prepared["timeline"]),
                assets_registry=Path(prepared["assets_registry"]), clip_id="clip-1",
                out=out, mode="check" if identity is None else "render", expected_identity=identity)
            manifest = json.loads((out / "manifest.json").read_text())
            outputs = []
            for ordinal, row in enumerate(manifest["outputs"]):
                name = row["name"]
                data = (out / row["path"]).read_bytes()
                media_type = {"clip_copy": "video/webm", "contact_sheet": "image/png",
                              "clip_identity": "application/json"}[name]
                outputs.append(_output(name, data, row["path"], media_type, ordinal))
            service.settle_attempt(claim["attempt_id"], {**_lease(claim), "outputs": outputs},
                                   idempotency_key=key + "-settle")
            return actual_identity, out

        identity, checked = run(CLIP_CHECK_CAPABILITY, "check")
        assert json.loads((checked / "clip-identity.json").read_text())["identity"] == identity
        verified, out = run(CLIP_COPY_CAPABILITY, "copy", identity=identity)
        assert verified == identity
        video = out / "clip.webm"
        frames = subprocess.run(["ffmpeg", "-v", "error", "-c:v", "libvpx-vp9", "-i", str(video),
                                 "-f", "rawvideo", "-pix_fmt", "rgba", "-"], check=True,
                                capture_output=True).stdout
        assert len(frames) == 4 * W * H * 4
        def alpha(frame, x, y):
            return frames[((frame * H + y) * W + x) * 4 + 3]
        assert alpha(0, 14, 15) > 100  # source frame two, not zero
        assert alpha(3, 14, 15) < 10
        assert alpha(0, 0, 0) < 10
        with Image.open(out / "contact-sheet.png") as sheet:
            assert sheet.size == (W * 3, H)
            assert sheet.convert("RGBA").getpixel((14, 15))[3] > 100
            assert sheet.convert("RGBA").getpixel((2 * W + 14, 15))[3] < 10
        page = lambda project, **kwargs: (lambda p: (p["items"], p.get("next_cursor")))(
            service.list_project_tasks(project, **kwargs))
        client = SimpleNamespace(tasks=SimpleNamespace(list=page, list_managed_outputs=service.managed_outputs),
                                 media=SimpleNamespace(read_bytes=lambda digest: service.object(digest)[1]))
        found = lookup_clip_copy(client, project=project, timeline_id="timeline-1",
                                 clip_id="clip-1", render_identity=identity)
        assert found["current"] is True
        assert found["outputs"]["clip_copy"][1] == video.read_bytes()
    finally:
        service.close()


def test_default_host_approves_only_explicit_clip_capabilities(tmp_path, monkeypatch):
    from astrid.core.execution.generic_host import GenericPackHost
    from astrid.core.execution.host_errors import HostError

    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    root = tmp_path / "clip_unapproved"
    root.mkdir()
    (root / "action.py").write_text("def run():\n    return {}\n")
    (root / "docs").mkdir()
    (root / "docs/SKILL.md").write_text("# Unapproved clip fixture\n")
    (root / "pack.yaml").write_text(json.dumps({
        "schema_version": 3, "id": "clip_unapproved", "name": "Unapproved clip fixture",
        "version": "1.0.0", "pack_api": "2.0",
        "status": "experimental", "domain": "media", "stability": "experimental",
        "support": "project", "visibility": "visible",
        "description": "Unapproved clip fixture.", "keywords": ["fixture"],
        "permissions": [{"id": "project_files", "reason": "fixture"}],
        "documentation": {"kind": "skill", "path": "docs/SKILL.md"},
        "agent": {"purpose": "fixture", "do_not_use_for": "anything",
                  "normal_entrypoints": ["clip_unapproved.execute"]},
        "actions": {"execute": {
            "name": "Unapproved test action", "version": "1.0",
            "short_description": "Unapproved test action.",
            "description": "Unapproved test action.",
            "invocation": {"kind": "command",
                           "command": {"argv": ["{python_exec}", "-m", "clip_unapproved.action"]}},
            "inputs": [], "outputs": [],
            "cache": {"mode": "none"},
            "isolation": {"mode": "subprocess", "network": False},
            "metadata": {"adapter_family": "cpu", "resource_keys": ["cpu"],
                         "output_result_manifest": True},
            "resources": [{"kind": "implementation", "path": "action.py"}],
        }},
    }))
    host = GenericPackHost(pack_roots=[Path("astrid/packs"), root])
    host.discover()
    assert {key for key in host.matrix if key.startswith("rendering.clip_")} == {
        "rendering.clip_check", "rendering.clip_copy",
    }
    for capability in ("rendering.clip_check", "rendering.clip_copy"):
        record = host.capabilities[capability]
        assert not record.approval_reason
        assert record.adapter.family == "cpu"
        assert record.matrix["resource_keys"] == ["cpu"]
        assert record.matrix["required_binaries"] == ["ffmpeg"]
        assert record.adapter.remotion == "never"
        host.admit("executor", capability)
    assert "clip_unapproved.execute" not in host.matrix
    with pytest.raises(HostError, match="no approved capability-matrix row"):
        host.admit("executor", "clip_unapproved.execute")


def test_quality_domains_keep_legacy_full_and_preview_copies_independent(ledger):
    service, admit, lookup = ledger
    old, full = admit("manual", "a" * 64, 1)
    preview, proxy = admit("preview", "b" * 64, 1, worker="b", quality="preview")
    _settle(service, proxy, "preview")
    assert lookup("b" * 64, "preview")["task"]["task_id"] == preview
    assert lookup("a" * 64) is None
    _settle(service, full, "manual")
    assert lookup("a" * 64)["task"]["task_id"] == old
    assert lookup("a" * 64)["current"] is True
    assert lookup("b" * 64, "preview")["current"] is True
    assert lookup("a" * 64, "preview")["current"] is False


def test_element_window_quality_is_explicit_without_changing_film_default():
    from astrid.packs.rendering.rendering.renderers.ffmpeg.elements import window_cache_key

    args = dict(asset_digests={}, element_digests={}, theme_digest=None, renderer_digest="renderer")
    full = window_cache_key({}, **args)
    assert window_cache_key({}, quality="full", **args) == full
    preview = window_cache_key({}, quality="preview", **args)
    assert preview != full
    assert window_cache_key({}, quality="preview", **args) == preview
    with pytest.raises(ValueError, match="quality"):
        window_cache_key({}, quality="unknown", **args)


@pytest.mark.parametrize("quality", [None, "preview", "full"])
def test_clip_command_passes_checked_quality_to_existing_task(monkeypatch, tmp_path, quality):
    from astrid.packs.rendering.actions.render import task_adapter

    captured = {}
    monkeypatch.setattr(task_adapter, "execute_clip_task", lambda **kwargs: captured.update(kwargs))
    args = ["--clip-mode", "render", "--timeline", str(tmp_path / "timeline.json"),
            "--assets", str(tmp_path / "assets.json"), "--clip", "clip-1",
            "--expected-identity", "a" * 64, "--out", str(tmp_path / "out")]
    if quality is not None:
        args += ["--quality", quality]
    assert task_adapter._clip_task_main(args) == 0
    assert captured["quality"] == (quality or "full")
    assert captured["expected_identity"] == "a" * 64
    assert captured["mode"] == "render"
    with pytest.raises(SystemExit) as exc:
        task_adapter._clip_task_main([*args, "--quality", "unknown"])
    assert exc.value.code == 2
