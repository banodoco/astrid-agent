"""CR-3d: SDK orchestration exposed to the host without browser authority."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from runtime_protocol.errors import LeaseError
from runtime_protocol.service import RuntimeService
from runtime_protocol.store import RealmStore
from runtime_protocol.timeline_commit_store import TimelineCommitStore, digest, request_identity
from runtime_protocol.timeline_commit_validation import validate_commit_value

from astrid.core.element.catalog import _element_revision
from astrid.core.element.registry import load_default_registry
from astrid.core.rendering.verified_source import SOURCE_ENV, PreparedTimelineInputs
from astrid.packs.rendering.actions.render.task_adapter import (
    CLIP_CHECK_CAPABILITY,
    CLIP_COPY_CAPABILITY,
    execute_clip_task,
)
from astrid.sdk.invocation import invoke_host_clip_render
from tests.packs.rendering.test_clip_render import _digest, _host_selection, _lease, _output
from tests.packs.rendering.test_python_element_adapter import (
    _clip,
    _element_only_timeline,
    _load,
    pack,
)


class ClipCase:
    def __init__(self, service, pack, tmp_path, monkeypatch):
        self.service, self.pack, self.tmp_path, self.monkeypatch = service, pack, tmp_path, monkeypatch
        self.project = service.create_project({"slug": "clip-http", "name": "Clip HTTP"}, idempotency_key="project")["id"]
        service.create_timeline(self.project, "timeline-1", idempotency_key="timeline")
        self.commits = TimelineCommitStore(service.store, validate_prepared=lambda value: validate_commit_value(value, "PreparedCommit"))
        self.commits.bootstrap(self.project, "timeline-1", authorize=lambda: None)
        _load(pack)
        definition = load_default_registry().get("effect", "py-square", pack_id="py_fixture")
        clip = _clip("clip-1", 2, track="video")
        clip.pop("hold")
        clip.update({"from": .2, "to": .6, "elementRef": {
            "packId": "py_fixture", "kind": "effect", "id": "py-square", "revision": _element_revision(definition),
        }})
        self.config = _element_only_timeline(clip)
        self.publish("revision-1")
        for cap in (CLIP_CHECK_CAPABILITY, CLIP_COPY_CAPABILITY):
            service.register_capability({"capability_id": cap, "definition_digest": _digest(cap.encode())})
        for worker in ("worker-a", "worker-b"):
            service.register_executor({"executor_id": worker, "capabilities": [CLIP_CHECK_CAPABILITY, CLIP_COPY_CAPABILITY]},
                                      idempotency_key=worker)
        self.host, self.record = _host_selection(pack, b"")
        self.host.client = SimpleNamespace(get_object=lambda digest: service.object(digest)[1])
        self.client = SimpleNamespace(
            tasks=SimpleNamespace(show=lambda task: service._task_resource(service.task(task)),
                list=lambda project, **kw: (lambda p: (p["items"], p.get("next_cursor")))(service.list_project_tasks(project, **kw)),
                list_managed_outputs=service.managed_outputs),
            media=SimpleNamespace(read_bytes=lambda digest: service.object(digest)[1]),
        )

    def publish(self, revision):
        head = self.commits.head(self.project, "timeline-1")
        document = self.commits.revision_closure(self.project, "timeline-1", head["revision_id"])
        before = copy.deepcopy(document["parent_revision"]["payload"])
        payload = {"config": copy.deepcopy(self.config), "registry": {"assets": {}},
                   "clips": copy.deepcopy(self.config["clips"]), "occurrences": []}
        document["parent_revision"] = {"revision_id": revision, "payload": payload, "content_digest": digest(payload)}
        command = {"schema_version": 1, "op": "fixture.clip-source", "version": "1", "select": None, "args": {}}
        request = {"api_version": 1, "project_id": self.project, "timeline_id": "timeline-1",
                   "base_revision_id": head["revision_id"], "base_publication_id": head["publication_id"], "commands": [command]}
        context = {"request": request, "invocation": {"operation": "commitTimeline",
                   "path": f"/v1/projects/{self.project}/timelines/timeline-1/commit", "body": copy.deepcopy(request)},
                   "idempotency_key": revision, "realm_id": self.service.realm["id"], "publisher": "clip-http-fixture"}
        context["request_hash"] = request_identity(context)
        record = {"ordinal": 0, "command": command, "writes": [
            {"ref": "parent", "path": [key], "before": {"state": "present", "value": before[key]},
             "after": {"state": "present", "value": value}} for key, value in payload.items()],
            "reads": [], "selections": [], "bindings": [], "created": [], "dependencies": [], "derived_writes": []}
        accepted = self.commits.accept(context, {
            "expected_head": head, "canonical_document": document, "document_digest": digest(document),
            "records": {"schema_version": 1, "commands": [record], "undo_of": [], "restored_from": None},
            "id_map": {}, "semantic_events": [], "provider_version": "clip-http-fixture", "compiler_version": "clip-http-fixture",
        }, authorize=lambda: None)
        assert accepted["data"]["status"] == "accepted"
        self.revision = revision
        self.snapshot = {"config": copy.deepcopy(self.config), "registry": {"assets": {}}}
        self.authority = {"project_id": self.project, "timeline_id": "timeline-1",
                          "parent_revision_id": revision, "parent_content_digest": digest(payload),
                          "config_version": self.service.get_project_timeline(self.project, "timeline-1")["version"]}

    def submit(self, capability, inputs, key):
        value = self.service.create_task({"project": self.project, "capability_id": capability,
            "capability_digest": _digest(capability.encode()), "input_object_ids": [],
            "idempotency_key": key, "spec": {"inputs": inputs}}, enforce_readiness=True)
        return self.service._task_resource(value)

    def request(self, key="request", *, lookup=False):
        return invoke_host_clip_render(self.client, snapshot=self.snapshot, authority=self.authority,
            clip="clip-1", submit=self.submit, idempotency_key=key, lookup_only=lookup)

    def claim(self, capability, *, worker="worker-a"):
        claim = self.service.claim_next({"executor_id": worker, "capability_ids": [capability],
            "runtime_epoch": self.service.health()["runtime_epoch"]})
        assert claim is not None and claim.get("attempt_id"), claim
        return claim

    def execute(self, claim):
        task = self.service._task_resource(self.service.task(claim["task_id"]))
        capability = task["capability_id"]
        record = SimpleNamespace(id=capability, definition=self.record.definition)
        # Actual claim-owned frozen reference crosses the unchanged source,
        # origin, digest and materialization gates before the real renderer.
        selected = self.host._selected_pack_map(record, task_data=claim)
        attempt = self.tmp_path / claim["attempt_id"]
        attempt.mkdir()
        with self.monkeypatch.context() as environment:
            environment.setenv("ASTRID_SELECTED_PACK_MAP", json.dumps(selected))
            prepared = self.host._materialize_inputs(claim["spec"], attempt,
                                                    authorized_input_object_ids=claim["input_object_ids"])
            values = claim["spec"]["spec"]["inputs"]
            env = {}
            PreparedTimelineInputs.handoff_source(prepared, env)
            environment.setenv(SOURCE_ENV, env[SOURCE_ENV])
            out = attempt / "outputs"
            identity = execute_clip_task(timeline=Path(prepared["timeline"]),
                assets_registry=Path(prepared["assets_registry"]), clip_id=values["clip"], out=out,
                mode="check" if capability == CLIP_CHECK_CAPABILITY else "render",
                expected_identity=values.get("expected_identity"))
            manifest = json.loads((out / "manifest.json").read_text())
            types = {"clip_identity": "application/json", "clip_copy": "video/webm", "contact_sheet": "image/png"}
            outputs = [_output(row["name"], (out / row["path"]).read_bytes(), row["path"], types[row["name"]], i)
                       for i, row in enumerate(manifest["outputs"])]
        return identity, outputs

    def settle(self, claim, outputs):
        return self.service.settle_attempt(claim["attempt_id"], {**_lease(claim), "outputs": outputs},
                                          idempotency_key=claim["attempt_id"] + "-settle")

    def run(self, capability):
        claim = self.claim(capability)
        identity, outputs = self.execute(claim)
        self.settle(claim, outputs)
        return identity, claim


@pytest.fixture
def clip_case(pack, tmp_path, monkeypatch):
    root = tmp_path / "realm"
    RealmStore.initialize(root).close()
    service = RuntimeService(root)
    try:
        yield ClipCase(service, pack, tmp_path, monkeypatch)
    finally:
        service.close()


def test_host_orchestration_replays_check_and_copy_without_local_output_paths(clip_case):
    case = clip_case
    pending = case.request()
    assert pending["phase"] == "check" and pending["task"]["state"] == "queued"
    assert pending["copy"] is None
    assert case.request()["task"]["task_id"] == pending["task"]["task_id"]
    identity, _ = case.run(CLIP_CHECK_CAPABILITY)
    rendering = case.request()
    assert rendering["phase"] == "copy" and rendering["task"]["state"] == "queued"
    assert case.request()["task"]["task_id"] == rendering["task"]["task_id"]
    checked, _ = case.run(CLIP_COPY_CAPABILITY)
    complete = case.request()
    assert checked == identity == complete["copy"]["render_identity"]
    assert complete["phase"] == "complete" and complete["copy"]["current"] is True
    assert set(complete["copy"]["outputs"]) == {"clip_copy", "contact_sheet"}
    assert all("path" not in value and value["object_id"].startswith("sha256:")
               for value in complete["copy"]["outputs"].values())
    assert case.service.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 2


def test_host_lookup_checks_but_never_admits_copy_and_preserves_settlement_refusal(clip_case):
    case = clip_case
    assert case.request(lookup=True)["phase"] == "check"
    claim = case.claim(CLIP_CHECK_CAPABILITY)
    _, outputs = case.execute(claim)
    with pytest.raises(LeaseError):
        case.service.settle_attempt(claim["attempt_id"], {**_lease(claim), "fence": claim["fence"] + 1,
            "outputs": outputs}, idempotency_key="wrong-fence")
    assert case.request(lookup=True)["phase"] == "check"
    case.settle(claim, outputs)
    found = case.request(lookup=True)
    assert found["phase"] == "complete" and found["copy"] is None
    assert case.service.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
