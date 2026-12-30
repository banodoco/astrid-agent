from __future__ import annotations

import json
from pathlib import Path

import pytest

from astrid.core._shared.result_manifest import harvest_staged_outputs
from astrid.packs.rendering.actions.timeline_transfer_common import decode_manifest
from astrid.packs.rendering.actions.timeline_transfer_common import open_worker_runtime_client
from astrid.packs.rendering.actions.timeline_export_plan.run import (
    _decode_selection,
    _summary,
    build_export_plan_artifacts,
)
from astrid.packs.rendering.actions.timeline_prepare_import.run import build_prepare_import_artifacts


def _empty_source() -> dict:
    return json.loads((Path(__file__).parents[2] / "editing_scenarios" / "fixtures" / "empty.json").read_text())


def _manifest(source: dict) -> dict:
    from astrid.sdk.timeline_export import inventory_elements

    return {"format": "astrid.timeline/1", "name": "Fixture", "elements": inventory_elements(source)}


def test_manifest_json_and_file_fallback_are_exclusive_and_bounded(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text('{"format":"astrid.timeline/1"}', encoding="utf-8")
    assert decode_manifest(None, str(path))["format"] == "astrid.timeline/1"
    assert decode_manifest('{"format":"astrid.timeline/1"}', None)["format"] == "astrid.timeline/1"
    with pytest.raises(ValueError, match="exactly one"):
        decode_manifest(None, None)
    with pytest.raises(ValueError, match="exactly one"):
        decode_manifest("{}", str(path))
    with pytest.raises(ValueError, match="manifest_file"):
        decode_manifest(json.dumps({"data": "x" * (256 * 1024)}), None)


def test_check_only_stages_project_scoped_summary_without_prepared_body(tmp_path):
    summary = build_prepare_import_artifacts(
        project="target-project",
        out_dir=tmp_path / "out",
        manifest_json=json.dumps(_manifest(_empty_source())),
        check_only=True,
    )
    assert summary == {
        "check_only": True,
        "project": "target-project",
        "name": "Fixture",
        "missing_effects": [],
        "different_effects": [],
    }
    root = tmp_path / "out"
    assert not (root / "prepared.json").exists()
    outputs = json.loads((root / "manifest.json").read_text(encoding="utf-8"))["outputs"]
    assert [row["name"] for row in outputs] == ["result"]
    assert json.loads((root / outputs[0]["path"]).read_text(encoding="utf-8")) == summary


def test_prepare_action_stages_complete_commit_body_and_small_summary(tmp_path):
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps({"timeline": _empty_source(), "transcripts": {}}), encoding="utf-8")
    summary = build_prepare_import_artifacts(
        project="target-project",
        out_dir=tmp_path / "out",
        manifest_json=json.dumps(_manifest(_empty_source())),
        payload_file=str(payload),
    )
    root = tmp_path / "out"
    prepared = json.loads((root / "prepared.json").read_text(encoding="utf-8"))
    assert prepared["publication"]["project_id"] == "target-project"
    assert prepared["timeline_id"] == summary["timeline_id"]
    assert summary["project"] == "target-project"
    assert summary["check_only"] is False
    assert summary["shot_count"] >= 1
    outputs = json.loads((root / "manifest.json").read_text(encoding="utf-8"))["outputs"]
    assert [row["name"] for row in outputs] == ["prepared", "result"]


def test_export_summary_is_small_and_scoped_to_the_requested_timeline():
    summary = _summary({
        "manifest": {"name": "Saved edit"},
        "timeline": {"timeline_id": "target"},
        "media": [{"size": 13}, {"size": 7}],
        "transcripts": {"transcripts/a.json": {}, "transcripts/b.json": {}},
    }, project="source-project", timeline="main")
    assert summary == {
        "project": "source-project", "timeline": "main", "name": "Saved edit",
        "media_count": 2, "media_bytes": 20, "transcript_count": 2,
    }


def test_action_client_requires_the_explicit_host_runtime_context(monkeypatch):
    from astrid.sdk import autobootstrap
    from astrid.sdk.workspace_client import WorkspaceClientError

    monkeypatch.delenv("ASTRID_RUNTIME_ENDPOINT", raising=False)
    monkeypatch.delenv("ASTRID_RUNTIME_CREDENTIAL", raising=False)
    calls = []
    monkeypatch.setattr(autobootstrap, "ensure_runtime", lambda **_kwargs: calls.append("launcher"))
    with pytest.raises(WorkspaceClientError, match="runtime endpoint"):
        open_worker_runtime_client()
    assert calls == []


class _FakeWorkspaceClient:
    """A worker connection whose Runtime answers health and the worker handshake."""

    handshake_reply: dict = {}
    calls: list = []

    def __init__(self, endpoint, token):
        self.endpoint, self.token = endpoint, token
        self._health = self._handshake = None

    def health(self):
        from astrid.sdk.client import SCHEMA_DIGEST

        self.calls.append(("health",))
        self._health = {"schema_digest": SCHEMA_DIGEST, "runtime_instance_id": "instance", "runtime_session_id": "boot"}
        return self._health

    def handshake(self, name, version, scopes):
        from astrid.sdk.client import SCHEMA_DIGEST

        self.calls.append(("handshake", tuple(scopes)))
        self._handshake = {"protocol": "workspace.v1", "schema_digest": SCHEMA_DIGEST, "scopes": list(scopes),
                           "actor_id": "worker-1", "realm_id": "realm-1", **self.handshake_reply}
        return self._handshake

    def expected_authority(self):
        if self._health is None or self._handshake is None:
            return None
        return {"actor_id": self._handshake["actor_id"], "realm_id": self._handshake["realm_id"],
                "runtime_instance_id": self._health["runtime_instance_id"],
                "runtime_session_id": self._health["runtime_session_id"]}

    def list_projects(self, *, cursor=None, limit=50):
        self.calls.append(("list_projects", cursor, limit))
        return {"items": [{"project_id": "target-project"}], "next_cursor": None}


def _use_fake_worker(monkeypatch, **handshake_reply):
    import astrid.sdk.workspace_client as workspace_client

    monkeypatch.setenv("ASTRID_RUNTIME_ENDPOINT", "http://127.0.0.1:17341")
    monkeypatch.setenv("ASTRID_RUNTIME_CREDENTIAL", "host-issued-worker-token")
    fake = type("Fake", (_FakeWorkspaceClient,), {"handshake_reply": handshake_reply, "calls": []})
    monkeypatch.setattr(workspace_client, "WorkspaceClient", fake)
    return fake


def test_action_client_uses_the_host_worker_connection_for_runtime_reads(monkeypatch):
    fake = _use_fake_worker(monkeypatch)
    client = open_worker_runtime_client()
    result = client.projects.list()
    assert result.ok and result.data["items"] == [{"project_id": "target-project"}]
    assert client._transport.endpoint == "http://127.0.0.1:17341"
    assert client._transport.token == "host-issued-worker-token"
    # health, then the worker-scoped handshake, on this connection, before any read
    assert fake.calls == [("health",), ("handshake", ("worker:execute",)), ("list_projects", None, 50)]
    # the verified identity the bound timeline enumeration must carry
    assert client._transport.expected_authority() == {
        "actor_id": "worker-1", "realm_id": "realm-1", "runtime_instance_id": "instance", "runtime_session_id": "boot"}


@pytest.mark.parametrize("reply", [{"scopes": ["projects:read"]}, {"protocol": "other"}, {"schema_digest": "sha256:0"}],
                         ids=["wrong-scopes", "wrong-protocol", "wrong-schema"])
def test_action_client_refuses_a_connection_that_cannot_prove_the_worker_scope(monkeypatch, reply):
    _use_fake_worker(monkeypatch, **reply)
    with pytest.raises(ValueError, match="worker scope"):
        open_worker_runtime_client()


def test_transfer_action_receipts_harvest_every_staged_json_output(tmp_path, monkeypatch):
    """Exercise each action receipt through Runtime's actual output harvester."""
    from astrid.core.execution.generic_host import GenericPackHost
    from astrid.packs.rendering.actions.timeline_export_plan import run as export_action

    packs_root = Path(__file__).resolve().parents[3] / "astrid" / "packs"
    host = GenericPackHost(pack_roots=[packs_root])
    records = {record.id: record for record in host.discover()}

    def harvest(capability_id, output_root):
        record = records[capability_id]
        descriptors = harvest_staged_outputs(
            output_root,
            definition=record.definition,
            declared_outputs=record.definition.outputs,
            require=True,
        )
        return host._typed_outputs(record, descriptors, tmp_path)

    monkeypatch.setattr(
        export_action,
        "export_plan",
        lambda *_args: {
            "manifest": {"name": "Saved edit"},
            "timeline": {"timeline_id": "main"},
            "media": [{"size": 13}],
            "transcripts": {"transcripts/one.json": {}},
        },
    )

    export_root = tmp_path / "export"
    build_export_plan_artifacts(object(), "source-project", "main", export_root)
    exported = harvest("rendering.timeline_export_plan", export_root)
    assert {item["name"]: item["artifact_type"] for item in exported} == {
        "plan": "timeline/export-plan",
        "result": "application/json",
    }
    export_json = {
        item["name"]: json.loads(Path(item["path"]).read_text(encoding="utf-8"))
        for item in exported
    }
    assert export_json["plan"]["manifest"]["name"] == "Saved edit"
    assert export_json["result"]["media_bytes"] == 13

    manifest_json = json.dumps(_manifest(_empty_source()))
    check_root = tmp_path / "check-only"
    build_prepare_import_artifacts(
        project="target-project", out_dir=check_root, manifest_json=manifest_json, check_only=True,
    )
    checked = harvest("rendering.timeline_prepare_import", check_root)
    assert [(item["name"], item["artifact_type"]) for item in checked] == [
        ("result", "application/json"),
    ]
    assert json.loads(Path(checked[0]["path"]).read_text(encoding="utf-8"))["check_only"] is True

    payload_path = tmp_path / "payload.json"
    payload_path.write_text(json.dumps({"timeline": _empty_source(), "transcripts": {}}), encoding="utf-8")
    prepare_root = tmp_path / "prepare"
    build_prepare_import_artifacts(
        project="target-project", out_dir=prepare_root, manifest_json=manifest_json,
        payload_file=str(payload_path),
    )
    prepared = harvest("rendering.timeline_prepare_import", prepare_root)
    assert {item["name"]: item["artifact_type"] for item in prepared} == {
        "prepared": "timeline/prepared-import",
        "result": "application/json",
    }
    prepare_json = {
        item["name"]: json.loads(Path(item["path"]).read_text(encoding="utf-8"))
        for item in prepared
    }
    assert prepare_json["prepared"]["publication"]["project_id"] == "target-project"
    assert prepare_json["result"]["timeline_id"] == prepare_json["prepared"]["timeline_id"]


def _effective_selection() -> dict:
    return {
        "mode": "referenced",
        "referenced": ["doc-production"],
        "extra": ["doc-draft"],
        "excluded": [],
        "snapshot": {
            "timeline": "timeline-digest",
            "referenced": "references-digest",
            "transcripts": {"transcripts/production.json": "production-digest"},
        },
    }


def _selected_plan() -> dict:
    return {
        "manifest": {"name": "Saved edit"},
        "timeline": {"timeline_id": "main"},
        "media": [{"size": 13}],
        "transcripts": {"transcripts/production.json": {"document_id": "doc-production"}},
        "selection": _effective_selection(),
    }


def test_decode_selection_is_optional_bounded_and_exclusive(tmp_path):
    assert _decode_selection(None, None) is None
    inline = '{"mode":"referenced","extra":["doc-draft"]}'
    assert _decode_selection(inline, None) == {"mode": "referenced", "extra": ["doc-draft"]}
    path = tmp_path / "selection.json"
    path.write_text('{"mode":"backup"}', encoding="utf-8")
    assert _decode_selection(None, str(path)) == {"mode": "backup"}
    with pytest.raises(ValueError, match="at most one"):
        _decode_selection(inline, str(path))
    with pytest.raises(ValueError, match="selection_file"):
        _decode_selection(json.dumps({"mode": "referenced", "extra": ["x" * (256 * 1024)]}), None)
    with pytest.raises(ValueError, match="selection must be a JSON object"):
        _decode_selection('["doc-draft"]', None)


def test_export_action_carries_reviewed_selection_into_plan_and_receipt(tmp_path, monkeypatch):
    from astrid.packs.rendering.actions.timeline_export_plan import run as export_action

    calls = []

    def fake_export_plan(client, project, timeline, *, selection=None):
        calls.append((project, timeline, selection))
        return _selected_plan()

    monkeypatch.setattr(export_action, "export_plan", fake_export_plan)
    requested = {
        "mode": "referenced",
        "extra": ["doc-draft"],
        "snapshot": _effective_selection()["snapshot"],
    }
    root = tmp_path / "selected"
    summary = build_export_plan_artifacts(object(), "source-project", "main", root, selection=requested)

    assert calls == [("source-project", "main", requested)]
    plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    assert plan == _selected_plan()
    assert plan["selection"] == _effective_selection()
    assert summary == {
        "project": "source-project", "timeline": "main", "name": "Saved edit",
        "media_count": 1, "media_bytes": 13, "transcript_count": 1,
    }
    assert json.loads((root / "result.json").read_text(encoding="utf-8")) == summary
    receipt = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assert receipt["kind"] == "rendering.timeline_export_plan"
    assert receipt["inputs"] == {
        "project": "source-project", "timeline": "main", "selection": _effective_selection(),
    }
    assert [row["name"] for row in receipt["outputs"]] == ["plan", "result"]


def test_export_action_without_selection_keeps_legacy_call_and_receipt(tmp_path, monkeypatch):
    from astrid.packs.rendering.actions.timeline_export_plan import run as export_action

    calls = []

    def fake_export_plan(*args, **kwargs):
        calls.append((args, kwargs))
        return {
            "manifest": {"name": "Saved edit"},
            "timeline": {"timeline_id": "main"},
            "media": [{"size": 13}],
            "transcripts": {"transcripts/one.json": {}},
        }

    monkeypatch.setattr(export_action, "export_plan", fake_export_plan)
    root = tmp_path / "unselected"
    summary = build_export_plan_artifacts(object(), "source-project", "main", root)

    assert len(calls) == 1
    assert calls[0][1] == {}
    assert summary == {
        "project": "source-project", "timeline": "main", "name": "Saved edit",
        "media_count": 1, "media_bytes": 13, "transcript_count": 1,
    }
    receipt = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assert receipt["inputs"] == {"project": "source-project", "timeline": "main"}
    assert "selection" not in json.loads((root / "plan.json").read_text(encoding="utf-8"))


def test_export_action_rejected_selection_leaves_no_usable_export(tmp_path, monkeypatch):
    from astrid.packs.rendering.actions.timeline_export_plan import run as export_action

    calls = []

    def stale_export_plan(client, project, timeline, *, selection=None):
        calls.append(selection)
        raise ValueError(
            "export selection is stale: timeline changed since it was previewed; "
            "preview the export again to choose what to share"
        )

    monkeypatch.setattr(export_action, "export_plan", stale_export_plan)
    stale_root = tmp_path / "stale"
    with pytest.raises(ValueError, match="stale: timeline changed"):
        build_export_plan_artifacts(
            object(), "source-project", "main", stale_root, selection=_effective_selection(),
        )
    assert calls == [_effective_selection()]
    for name in ("plan.json", "result.json", "manifest.json"):
        assert not (stale_root / name).exists()

    calls.clear()
    malformed_root = tmp_path / "malformed"
    with pytest.raises(ValueError, match="must be a mapping"):
        build_export_plan_artifacts(object(), "source-project", "main", malformed_root, selection="referenced")
    assert calls == []
    assert not (malformed_root / "plan.json").exists()
    assert not (malformed_root / "manifest.json").exists()

    whole_plan = {**_selected_plan(), "transcripts": {}}
    with pytest.raises(ValueError, match="selection block from a previewed plan"):
        build_export_plan_artifacts(
            object(), "source-project", "main", tmp_path / "whole-plan", selection=whole_plan,
        )
    assert calls == []
    assert not (tmp_path / "whole-plan" / "plan.json").exists()
    assert not (tmp_path / "whole-plan" / "manifest.json").exists()


def test_selection_plan_harvests_through_the_managed_artifact(tmp_path, monkeypatch):
    """Stage a selected plan and harvest it through Runtime's output harvester."""
    from astrid.core.execution.generic_host import GenericPackHost
    from astrid.packs.rendering.actions.timeline_export_plan import run as export_action

    packs_root = Path(__file__).resolve().parents[3] / "astrid" / "packs"
    host = GenericPackHost(pack_roots=[packs_root])
    records = {record.id: record for record in host.discover()}
    monkeypatch.setattr(
        export_action, "export_plan", lambda *_args, **_kwargs: _selected_plan(),
    )

    root = tmp_path / "export"
    build_export_plan_artifacts(
        object(), "source-project", "main", root,
        selection={"mode": "referenced", "extra": ["doc-draft"], "snapshot": _effective_selection()["snapshot"]},
    )
    record = records["rendering.timeline_export_plan"]
    descriptors = harvest_staged_outputs(
        root,
        definition=record.definition,
        declared_outputs=record.definition.outputs,
        require=True,
    )
    exported = host._typed_outputs(record, descriptors, tmp_path)
    assert {item["name"]: item["artifact_type"] for item in exported} == {
        "plan": "timeline/export-plan",
        "result": "application/json",
    }
    exported_json = {
        item["name"]: json.loads(Path(item["path"]).read_text(encoding="utf-8"))
        for item in exported
    }
    assert exported_json["plan"]["selection"] == _effective_selection()
    assert exported_json["plan"]["selection"]["excluded"] == []
    assert exported_json["result"]["media_bytes"] == 13
    receipt = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assert receipt["inputs"]["selection"] == _effective_selection()


def test_export_action_binds_plan_to_the_previewed_snapshot(tmp_path, monkeypatch):
    """Drive the real SDK planner through the action, preview to export."""
    from tests.sdk.test_timeline_export import (
        _ARC3_PRODUCTION_ENTRY,
        _arc1_bundle,
        _arc1_client,
        _Arc1Transport,
        _arc3_compile,
        _arc3_documents,
    )

    _arc3_compile(monkeypatch)
    transport = _Arc1Transport(_arc3_documents())
    client = _arc1_client(_arc1_bundle([{"documentId": "doc-production"}]), transport, [])

    preview_root = tmp_path / "preview"
    build_export_plan_artifacts(client, "slug", "main", preview_root, selection={"mode": "referenced"})
    preview_plan = json.loads((preview_root / "plan.json").read_text(encoding="utf-8"))
    assert set(preview_plan["transcripts"]) == {_ARC3_PRODUCTION_ENTRY}
    assert preview_plan["selection"]["mode"] == "referenced"
    assert preview_plan["selection"]["excluded"] == ["doc-draft"]
    preview_receipt = json.loads((preview_root / "manifest.json").read_text(encoding="utf-8"))
    assert preview_receipt["inputs"]["selection"] == preview_plan["selection"]

    confirmed_root = tmp_path / "confirmed"
    build_export_plan_artifacts(
        client, "slug", "main", confirmed_root, selection=preview_plan["selection"],
    )
    confirmed_plan = json.loads((confirmed_root / "plan.json").read_text(encoding="utf-8"))
    assert set(confirmed_plan["transcripts"]) == {_ARC3_PRODUCTION_ENTRY}
    assert confirmed_plan["selection"] == preview_plan["selection"]

    # The saved head holds, but the selected transcript changes on its own:
    # the carried snapshot refuses the export and leaves nothing usable.
    next(row for row in transport.documents if row["document_id"] == "doc-production")["content"]["marker"] = "edited-body"
    stale_root = tmp_path / "stale"
    with pytest.raises(ValueError, match="stale: transcript " + _ARC3_PRODUCTION_ENTRY + " changed"):
        build_export_plan_artifacts(
            client, "slug", "main", stale_root, selection=preview_plan["selection"],
        )
    for name in ("plan.json", "result.json", "manifest.json"):
        assert not (stale_root / name).exists()


@pytest.mark.integration
def test_real_pack_host_invokes_timeline_transfer_actions_read_only(tmp_path, real_runtime, monkeypatch):
    """Discover and execute all action modes through the real Runtime/pack host."""
    from tests.timeline.test_authoring_bundle import AUDIO, OLD, _closure, _digest, _replace_values

    from astrid.core.execution.generic_host import GenericPackHost, RuntimeProtocolClient
    from astrid.sdk import AstridClient, observe_task_invocation
    from astrid.sdk.pagination import paged_rows

    packs_root = Path(__file__).resolve().parents[3] / "astrid" / "packs"
    daemon = real_runtime()
    host = GenericPackHost(
        pack_roots=[packs_root],
        client=RuntimeProtocolClient(daemon.endpoint, daemon.worker_token),
        executor_id="astrid-pack-host",
        attempt_base=tmp_path / "attempts",
    )
    records = {record.id: record for record in host.discover()}
    host.preflight("rendering.timeline_export_plan")
    host.preflight("rendering.timeline_prepare_import")
    host.register(deliberate=True)
    service = daemon.service

    with AstridClient.open(
        endpoint=daemon.endpoint,
        credential=daemon.credential_path,
        realm_id=service.realm["id"],
        actor_id="owner",
        client_name="timeline-transfer-action-test",
        client_version="stage1",
        protocol_version="workspace.v1",
    ) as client:
        try:
            registered_rows = paged_rows(client._remote._transport.list_capabilities, limit=50)
            assert registered_rows is not None
            registered_capabilities = {
                row["capability_id"]: row for row in registered_rows
            }

            created = client.projects.create(
                slug="timeline-action-test", name="Timeline Action Test", idempotency_key="timeline-action-project",
            )
            assert created.ok, created.error
            project = created.data["project_id"]
            second_created = client.projects.create(
                slug="timeline-action-test-second", name="Timeline Action Test Second",
                idempotency_key="timeline-action-project-second",
            )
            assert second_created.ok, second_created.error
            second_project = second_created.data["project_id"]
            created_timeline = client.timelines.create_empty(
                project=project, timeline_id="main", config={"tracks": []},
                idempotency_key="timeline-action-timeline",
            )
            assert created_timeline.ok, created_timeline.error

            image_id = service.ingest(project, b"timeline-action-picture", media_type="image/png", idempotency_key="timeline-action-image")["data"]["object_id"]
            audio_id = service.ingest(project, b"timeline-action-audio", media_type="audio/wav", idempotency_key="timeline-action-audio")["data"]["object_id"]
            parent, shots, internals = _closure(shared=True)
            service.create_project_shot(project, {"shot_id": shots[0]["shot_id"], "name": "Opening"}, idempotency_key="timeline-action-shot")
            binding_text = "Narration"
            binding = service.set_project_shot_text_binding(project, {
                "shot_id": shots[0]["shot_id"], "kind": "voiceover_script", "text": binding_text,
                "expected_head": 0,
            }, idempotency_key="timeline-action-binding")["data"]
            shots[0]["payload"]["text_bindings"] = [{**binding, "text": binding_text}]
            replacements = {OLD: image_id, AUDIO: audio_id, "project-1": project}
            parent = _replace_values(parent, replacements)
            shots = _replace_values(shots, replacements)
            internals = _replace_values(internals, replacements)
            parent["content_digest"] = _digest(parent["payload"])
            shots[0]["content_digest"] = _digest(shots[0]["payload"])
            internals[0]["content_digest"] = _digest(internals[0]["payload"])
            current = next(
                (row for row in service.list_project_parent_composition_revisions(project, "main")["items"]
                 if row.get("is_current_head")),
                None,
            )
            service.publish_parent_composition(project, "main", {
                "project_id": project,
                "timeline_id": "main",
                "expected_head": current["revision_id"] if current else None,
                "parent_revision_id": "timeline-action-parent",
                "parent_composition": parent["payload"],
                "shot_revisions": shots,
                "internal_timeline_revisions": internals,
            }, idempotency_key="timeline-action-publish")

            payload_path = tmp_path / "import-payload.json"
            payload_path.write_text(json.dumps({"timeline": _empty_source(), "transcripts": {}}), encoding="utf-8")
            imported_payload = client.media.import_file(project=project, path=payload_path, idempotency_key="timeline-action-payload")
            assert imported_payload.ok, imported_payload.error
            payload_digest = imported_payload.data["object_id"]
            manifest = {**_manifest(_empty_source()), "name": "Import fixture"}

            before_objects_by_project = {
                owner_project: service.list_project_objects(owner_project)["items"]
                for owner_project in (project, second_project)
            }
            before_head = service.get_project_timeline(project, "main")
            before_relations = service.list_media_relations(project)["items"]
            before_shots = service.list_project_shots(project)["items"]
            before_parent_revisions = service.list_project_parent_composition_revisions(project, "main")["items"]
            before_timelines = service.list_timelines(project)["items"]
            task_outputs = []

            def invoke(capability: str, inputs: dict):
                record = records[capability]
                registered = registered_capabilities[capability]
                spec = {
                    "capability_id": capability,
                    "kind": "action",
                    "inputs": inputs,
                    "outputs": {},
                    "extra_pack_roots": [],
                }
                input_manifest = []
                if "payload" in inputs:
                    input_manifest.append(inputs["payload"])
                    spec["input_digests"] = [{"name": "payload", "digest": inputs["payload"]}]
                pending = client.tasks.create(
                    project_id=inputs["project"],
                    capability=capability,
                    capability_digest=registered["definition_digest"],
                    spec=spec,
                    input_manifest=input_manifest,
                    storage_estimate={
                        "scratch_bytes": registered["estimated_scratch_bytes"],
                        "output_bytes": registered["estimated_output_bytes"],
                    },
                    idempotency_key=f"timeline-action-{len(task_outputs)}",
                )
                assert pending.ok, pending.error
                task_id = pending.data["task_id"]
                shown = client.tasks.show(task_id)
                assert shown.ok, shown.error
                task = shown.data
                run_id = task["run_id"]
                assert len(host.run(once=True)) == 1
                observed = observe_task_invocation(
                    client,
                    capability_id=capability,
                    capability_type="executor",
                    native_kind=record.definition.kind,
                    task_id=task_id,
                    run_id=run_id,
                    read_managed_outputs=True,
                ).raise_for_error()
                task_outputs.append({
                    "task_id": task_id,
                    "run_id": run_id,
                    "project_id": inputs["project"],
                    "outputs": observed.outputs["managed_outputs"],
                })
                return observed

            exported = invoke("rendering.timeline_export_plan", {"project": project, "timeline": "main"})
            plan_output = exported.output("plan")
            plan = json.loads(client.media.read_bytes(plan_output["digest"]))
            assert plan["manifest"]["name"]
            assert plan["timeline"]["timeline_id"] == "main"
            assert plan["manifest"]["media"]
            export_summary = json.loads(client.media.read_bytes(exported.output("result")["digest"]))
            assert export_summary["project"] == project
            assert export_summary["timeline"] == "main"

            checked = invoke("rendering.timeline_prepare_import", {
                "project": project, "manifest": manifest, "check_only": True,
            })
            assert checked.ok
            checked_summary = json.loads(client.media.read_bytes(checked.output("result")["digest"]))
            assert checked_summary["check_only"] is True
            assert checked_summary["project"] == project
            with pytest.raises(LookupError):
                checked.output("prepared")

            checked_other_project = invoke("rendering.timeline_prepare_import", {
                "project": second_project, "manifest": manifest, "check_only": True,
            })
            assert checked_other_project.ok
            other_summary = json.loads(
                client.media.read_bytes(checked_other_project.output("result")["digest"])
            )
            assert other_summary["check_only"] is True
            assert other_summary["project"] == second_project
            assert checked.output("result")["digest"] != checked_other_project.output("result")["digest"]
            with pytest.raises(LookupError):
                checked_other_project.output("prepared")

            prepared = invoke("rendering.timeline_prepare_import", {
                "project": project, "manifest": manifest, "payload": payload_digest,
            })
            prepared_output = prepared.output("prepared")
            prepared_body = json.loads(client.media.read_bytes(prepared_output["digest"]))
            assert prepared_body["publication"]["project_id"] == project
            assert prepared_body["publication"]["expected_head"] is None
            summary = json.loads(client.media.read_bytes(prepared.output("result")["digest"]))
            assert summary["project"] == project
            assert summary["timeline_id"] == prepared_body["timeline_id"]

            after_objects_by_project = {
                owner_project: service.list_project_objects(owner_project)["items"]
                for owner_project in (project, second_project)
            }
            assert len(task_outputs) == 4
            declared_outputs = [output for invocation in task_outputs for output in invocation["outputs"]]
            declared_digests = [output["digest"] for output in declared_outputs]
            assert len(declared_digests) == 6
            assert len(set(declared_digests)) == len(declared_digests)
            after_objects_by_digest_by_project = {}
            for owner_project in (project, second_project):
                before_objects = before_objects_by_project[owner_project]
                before_objects_by_digest = {row["digest"]: row for row in before_objects}
                before_object_digests = set(before_objects_by_digest)
                after_objects = after_objects_by_project[owner_project]
                after_objects_by_digest = {row["digest"]: row for row in after_objects}
                after_objects_by_digest_by_project[owner_project] = after_objects_by_digest
                added_digests = set(after_objects_by_digest) - before_object_digests
                expected_digests = {
                    output["digest"]
                    for invocation in task_outputs if invocation["project_id"] == owner_project
                    for output in invocation["outputs"]
                }
                assert added_digests == expected_digests
                assert {
                    digest: after_objects_by_digest[digest] for digest in before_object_digests
                } == before_objects_by_digest
            for invocation in task_outputs:
                for output in invocation["outputs"]:
                    digest = output["digest"]
                    assert output["project_id"] == invocation["project_id"]
                    assert output["task_id"] == invocation["task_id"]
                    assert output["run_id"] == invocation["run_id"]
                    assert output["media_type"] == "application/json"
                    object_row = after_objects_by_digest_by_project[invocation["project_id"]][digest]
                    assert object_row["media_type"] == output["media_type"]
                    assert object_row["size"] == output["size"]
                    assert object_row["filename"] == output["filename"]
                    assert object_row["relation"] == "managed"
                    associations = service.managed_outputs(invocation["task_id"])
                    assert [row["association_id"] for row in associations].count(output["association_id"]) == 1
                    association = next(row for row in associations if row["association_id"] == output["association_id"])
                    assert association["run_id"] == invocation["run_id"]
                    assert association["digest"] == digest
                    assert association["output_port"] == output["output_port"]
            assert service.list_media_relations(project)["items"] == before_relations
            assert service.list_project_shots(project)["items"] == before_shots
            assert service.list_project_parent_composition_revisions(project, "main")["items"] == before_parent_revisions
            assert service.list_timelines(project)["items"] == before_timelines
            assert service.get_project_timeline(project, "main") == before_head
            published_timeline_ids = {row["timeline_id"] for row in service.list_timelines(project)["items"]}
            assert prepared_body["timeline_id"] not in published_timeline_ids
        finally:
            host.shutdown()
