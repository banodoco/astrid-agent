"""RS1.4: SDK and host claim use the same project-local source context."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from astrid.core.execution.generic_host import GenericPackHost
from astrid.core.execution.host_errors import HostError
from astrid.core.foundation.paths import PACKAGE_ROOT
from astrid.core.pack.identity import pack_digest
from astrid.packs.rendering.actions.render import managed_timeline
from astrid.packs.rendering.actions.render.task_adapter import (
    CLIP_CHECK_CAPABILITY,
    CLIP_COPY_CAPABILITY,
)
from astrid.sdk import invocation
from astrid.sdk.exceptions import CapabilityValidationError
from astrid.sdk.results import InvocationResult
from tests.packs.rendering.test_python_element_adapter import _write_pack


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@pytest.fixture
def local_project(tmp_path, monkeypatch):
    project = tmp_path / "project"
    pack = _write_pack(project / "astrid" / "packs")
    local = pack.with_name("local")
    pack.rename(local)
    manifest = json.loads((local / "pack.yaml").read_text())
    manifest["id"] = "local"
    (local / "pack.yaml").write_text(json.dumps(manifest))
    for path in local.rglob("element.yaml"):
        path.write_text(path.read_text().replace("pack_id: py_fixture", "pack_id: local"))
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    monkeypatch.delenv("ASTRID_SELECTED_PACK_MAP", raising=False)
    monkeypatch.delenv("ASTRID_VERIFIED_PACK_RELOCATIONS", raising=False)
    # Neither the install root nor the current working directory is the project.
    monkeypatch.chdir(tmp_path)
    authority = {"project_id": "project-1", "timeline_id": "timeline-1",
                 "parent_revision_id": "revision-1", "config_version": 1}
    snapshot = SimpleNamespace(
        config={"clips": [{"id": "clip-1", "clipType": "py-square",
                           "elementRef": {"packId": "local", "kind": "effect", "id": "py-square"}}]},
        registry={"assets": {}},
        authority=lambda: authority,
    )
    monkeypatch.setattr(managed_timeline, "resolve_managed_render_snapshot", lambda **_: snapshot)
    client = SimpleNamespace(timelines=SimpleNamespace(resolve_scope=lambda *_: SimpleNamespace(
        ok=True, data={"project_ref": "project-1", "timeline_ref": "timeline-1"},
    )))
    objects = {}
    host_client = SimpleNamespace(
        get_object=lambda digest: objects[digest],
        **{name: lambda *_, **__: None for name in ("heartbeat", "task", "settle", "fail", "upload_object")},
    )
    host = GenericPackHost(pack_roots=[project, PACKAGE_ROOT / "packs"], client=host_client)
    host.discover()
    assert host._pack_source_roots["local"] == local.resolve()
    assert "local" in host._admitted_pack_ids
    assert str(local.resolve()) in host._discovered_source_inventory
    return SimpleNamespace(project=project, pack=local, client=client, host=host, objects=objects)


def _claim(world, values, capability=CLIP_CHECK_CAPABILITY):
    values = dict(values)
    payload = json.dumps(values.pop("timeline_snapshot"), sort_keys=True).encode()
    digest = _digest(payload)
    world.objects[digest[7:]] = payload
    values["timeline_snapshot_ref"] = {"digest": digest, "source_kind": "revision"}
    return {"id": capability, "capability": capability, "attempt_id": "attempt-1", "fence": 1,
            "input_object_ids": [digest], "spec": {"spec": {"inputs": values}}}


def _sdk_inputs(world, *, project_root=None):
    return invocation._prepare_clip_render_inputs(
        {"clip": "clip-1", "timeline_ref": "timeline-1"},
        project="project-1", client=world.client,
        project_root=world.project if project_root is None else project_root,
    )[0]


def test_project_local_pack_passes_sdk_check_and_host_claim(local_project, monkeypatch, tmp_path):
    world = local_project
    selected = {}
    select = world.host._selected_pack_map

    class ClaimAdmitted(BaseException):
        """Stop at the real claim selection boundary, before any renderer starts."""

    def observe_claim(record, *, task_data=None):
        assert task_data is not None
        selected[record.id] = select(record, task_data=task_data)
        raise ClaimAdmitted

    monkeypatch.setattr(world.host, "_selected_pack_map", observe_claim)
    identity = "a" * 64
    identity_bytes = json.dumps({"identity": identity}).encode()
    identity_digest = _digest(identity_bytes)
    world.client.tasks = SimpleNamespace(
        show=lambda _: {"task_id": "check-task", "attempt_id": "check-attempt", "state": "completed"},
        list_managed_outputs=lambda _: [{"output_port": "clip_identity", "attempt_id": "check-attempt",
                                        "digest": identity_digest, "size": len(identity_bytes)}],
        list=lambda *_, **__: ([], None),
    )
    world.client.media = SimpleNamespace(read_bytes=lambda digest: {identity_digest: identity_bytes}[digest])

    def admit(capability, **kwargs):
        assert kwargs["project_root"] == world.project
        values = kwargs["inputs"]
        assert values["renderer_pack"] == "local"
        assert values["renderer_pack_digest"] == pack_digest(world.pack)
        # The transport fixture freezes the SDK snapshot as Runtime does. The
        # real host path must forward it into discovery/origin/digest selection.
        claim = _claim(world, values, capability)
        with pytest.raises(ClaimAdmitted):
            world.host._run_task_impl(
                claim, lease_token="lease-1",
                _terminal={"root": tmp_path / "attempt",
                           "completion_call": lambda call, *args, **kw: call(*args, **kw)},
            )
        return InvocationResult(capability_id=capability, capability_type="executor", native_kind="executor",
                                ok=True, kernel_task_id="check-task" if capability == CLIP_CHECK_CAPABILITY else "copy-task")

    monkeypatch.setattr(invocation, "_invoke_internal_result", admit)
    result = invocation.invoke(
        "rendering.render", kind="executor", project_root=world.project,
        project="project-1", client=world.client,
        inputs={"clip": "clip-1", "timeline_ref": "timeline-1"}, wait=False,
    )
    assert result.ok and result.kernel_task_id == "copy-task"
    assert set(selected) == {CLIP_CHECK_CAPABILITY, CLIP_COPY_CAPABILITY}
    for selection in selected.values():
        assert set(selection) == {"rendering", "local"}
        assert selection["local"] == {"root": str(world.pack.resolve()), "source_digest": pack_digest(world.pack)}


def test_sdk_clip_check_refuses_another_project_root(local_project, tmp_path):
    with pytest.raises(CapabilityValidationError, match="not an admitted source pack"):
        _sdk_inputs(local_project, project_root=tmp_path / "other-project")


def test_project_local_clip_claim_requires_host_discovery(local_project, tmp_path):
    world = local_project
    claim = _claim(world, _sdk_inputs(world))
    host = GenericPackHost(pack_roots=[tmp_path / "other-project", PACKAGE_ROOT / "packs"],
                           client=world.host.client)
    host.discover()
    with pytest.raises(HostError, match="not discovered"):
        host._selected_pack_map(host.capabilities[CLIP_CHECK_CAPABILITY], task_data=claim)


def test_project_local_clip_claim_refuses_changed_source(local_project):
    world = local_project
    claim = _claim(world, _sdk_inputs(world))
    entry = world.pack / "rendering/python/square.py"
    entry.write_text(entry.read_text() + "\n# Changed after SDK admission.\n")
    with pytest.raises(HostError, match="source digest mismatch"):
        world.host._selected_pack_map(world.host.capabilities[CLIP_CHECK_CAPABILITY], task_data=claim)
