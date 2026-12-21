"""Plan 133 M5 — the ordinary H3 path through the Modal machine via the public facade and host.

M5 review findings 1 and 2 (Lead review #860/7881385797): the earlier attempt
(``tests/integrations/test_modal_generation_cpu.py``) built a ``MachineJob`` by hand and called
``run_per_call`` directly, so the SDK's H3 build and the Runtime host's admission were both
bypassed, and its CPU preflight was vacuous (a request document with no graph nodes).

This test drives the same journey the way a creator does —
``GenerationFacade().video(entry="h3", request=..., placement="modal")`` — against a real Runtime
daemon and ``GenericPackHost``, mirroring ``tests/integrations/test_machine_provider_contract_cpu.py``
(Plan 32 F3: a v3 ``generation.machine`` provider through the real facade and host). The Modal
control plane is the same ``H3WorkerStub`` the direct test uses: the SDK is intercepted, so there
is no network, no real credential and no paid GPU.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.execution.generic_host import GenericPackHost, RuntimeProtocolClient
from astrid.core.generation.delivery import deliver_generation
from astrid.sdk import AstridClient
from astrid.sdk.generation import GenerationFacade
from astrid.sdk.remote import RemoteAstridClient
from astrid.sdk.workspace_client import WorkspaceClient
from tests.integrations.test_modal_generation_cpu import (
    H3_REQUEST_BYTES,
    H3_REQUEST_SHA256,
    OUTPUT_NAME,
    H3WorkerStub,
    _generate_clip,
    _probe,
    _sha256,
)
from astrid.core.execution import machine_run
from tests.core.generation.test_placement_refused import OfflineApprover
from tests.packs.cloud_tools.test_submit import pin  # noqa: F401  (pin fixture: the modal price card)

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def modal_journey(tmp_path, monkeypatch, real_runtime):
    """A real Runtime + generic host serving the cloud_tools Modal machine; SDK intercepted."""
    import modal.client
    import modal_proto.api_pb2 as pb

    generated = _generate_clip(tmp_path / "generated-input.mp4")
    stand_in = H3WorkerStub(worker_root=tmp_path / "worker-home", generated=generated)
    sdk_client = modal.client._Client("https://fake.invalid", pb.CLIENT_TYPE_CLIENT, ("id", "secret"))
    sdk_client._control_plane_stub = stand_in
    sdk_client.close = lambda: None  # the SDK's close is synchronous; this raw client's is not
    monkeypatch.setattr(
        modal.client.Client, "from_credentials", classmethod(lambda cls, token_id, token_secret: sdk_client))

    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "machine"))

    daemon = real_runtime(support_root=tmp_path / "machine" / "runtime")
    owner = WorkspaceClient(daemon.endpoint, daemon.token)
    client = AstridClient(remote=RemoteAstridClient(owner))
    project = client.projects.create(name="Modal H3", slug="modal-h3", idempotency_key="project")
    assert project.ok, project.error
    project_id = project.data["project_id"]
    owner.select_project(project_id, idempotency_key="select")

    packs = REPO / "astrid" / "packs"
    host = GenericPackHost(
        pack_roots=[packs / "vibecomfy", packs / "generation", packs / "cloud_tools", packs / "h3_av"],
        client=RuntimeProtocolClient(daemon.endpoint, daemon.worker_token),
        attempt_base=tmp_path / "attempts",
        credential_source={"MODAL_TOKEN_ID": "id", "MODAL_TOKEN_SECRET": "secret"})
    host.discover()
    host.preflight()
    host.register()
    worker = threading.Thread(target=host.run, kwargs={"poll_seconds": 0.02}, daemon=True)
    worker.start()
    state = SimpleNamespace(client=client, project=project_id, host=host, worker=worker,
                            daemon=daemon, stub=stand_in, generated=generated, tmp=tmp_path)
    try:
        yield state
    finally:
        host._shutdown.set()
        worker.join(timeout=35)
        assert not worker.is_alive()
        host.shutdown()
        daemon.stop()


def test_ordinary_h3_path_runs_through_the_host_and_imports_once(  # noqa: F811 - the pin fixture
        modal_journey, tmp_path, monkeypatch, pin):
    """facade.video(entry='h3', placement='modal') builds the graph, the host admits it, media imports once."""
    s = modal_journey
    request = tmp_path / "request.json"
    request.write_bytes(H3_REQUEST_BYTES)
    assert len(H3_REQUEST_BYTES) == 128 and _sha256(request.read_bytes()) == H3_REQUEST_SHA256

    # The modal machine is a paid per-call placement: only the host's approval of this exact
    # call authorises spending, so the creator quotes it first (the one dry run that ends in a
    # real request digest). The quote names the admitted machine binding and the request digest
    # the host rechecks; a rolled seed is part of that digest, so the quote's own binding is
    # replayed into the paid call.
    selected = machine_run.resolve_machine("modal")
    owner = selected.binding(
        pack_roots=(), holds={}, environ={},
        credentials=lambda name: {"MODAL_TOKEN_ID": "id", "MODAL_TOKEN_SECRET": "secret"}.get(name))
    approver = OfflineApprover(tmp_path, monkeypatch, account_id=owner.provider_account_ref)
    facade = GenerationFacade()
    options = dict(entry="h3", request=str(request), client=s.client, project=s.project)
    quote = facade.video(placement="modal", wait=False, dry_run=True, **options)["target"]
    assert quote["paid"] is True and quote["lifecycle"] == "per_call"
    if "seed" in quote["bound_inputs"]:
        options["seed"] = quote["bound_inputs"]["seed"]
    reference = approver.issue(project_id=s.project, provider_binding=quote["provider_binding"],
                               request_sha256=quote["request_sha256"])

    result = facade.video(placement={"kind": "modal", "approval_ref": reference}, wait=True, **options)

    assert result.ok, json.dumps(result.to_dict(), default=str)[:2000]
    # One intercepted spawn per function: the CPU preflight, then the GPU job.
    assert s.stub.maps == ["fu-check", "fu-job"]
    assert [json.loads(payload)["job"]["entry"] for payload in s.stub.payloads] == ["h3", "h3"]
    # The preflight is no longer vacuous: it ran against a built graph and refused nothing.
    assert s.stub.check_reports and s.stub.check_reports[0]["checked"] is True
    assert s.stub.check_reports[0]["problems"] == []

    # The generated clip is imported once, by digest and probe, from the manifest the worker published.
    # A managed (machine) result keeps durable Runtime references, never caller-local paths, so the
    # ``deliver_generation`` boundary materialises the one verified copy — the same accessor the
    # Plan 32 F3 contract test uses.
    delivered = deliver_generation(result, client=s.client, out=tmp_path / "delivered", project=s.project)
    assert [Path(p).name for p in delivered["image_paths"]] == [Path(OUTPUT_NAME).name]
    imported_path = Path(delivered["image_paths"][0])
    imported = imported_path.read_bytes()
    assert imported == s.generated["bytes"]
    assert _sha256(imported) == s.generated["sha256"]
    probed = _probe(imported_path)
    assert (probed["video"], probed["audio"]) == ("h264", "aac")
    assert (probed["width"], probed["height"], probed["fps"]) == (608, 352, 24)
    # Producer staging was deleted before the host fetched: only manifest-listed bytes could import.
    assert not s.stub.worker_root.exists()
