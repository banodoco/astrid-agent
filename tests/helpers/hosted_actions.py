"""Run a pack action the way a deployment does: queued by an owner, executed by the pack host on the worker credential.

The owner client creates the task; ``GenericPackHost`` leases it with ``daemon.worker_token`` (never the owner
credential) and runs the action in a host attempt, whose own Runtime connection the host hands the action. The
caller reads the action's managed outputs back through the owner client.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

PACKS_ROOT = Path(__file__).resolve().parents[2] / "astrid" / "packs"


@contextmanager
def hosted_actions(daemon: Any, workdir: Path, *capabilities: str, client_name: str = "hosted-action-test") -> Iterator[SimpleNamespace]:
    """Yield ``client`` (the owner's), ``host`` and ``invoke(capability, inputs, ...)`` for the given actions."""
    from astrid.core.execution.generic_host import GenericPackHost, RuntimeProtocolClient
    from astrid.sdk import AstridClient, observe_task_invocation
    from astrid.sdk.pagination import paged_rows

    host = GenericPackHost(
        pack_roots=[PACKS_ROOT],
        client=RuntimeProtocolClient(daemon.endpoint, daemon.worker_token),
        executor_id="astrid-pack-host",
        attempt_base=workdir / "attempts",
    )
    records = {record.id: record for record in host.discover()}
    for capability in capabilities:
        host.preflight(capability)
    host.register(deliberate=True)
    with AstridClient.open(
        endpoint=daemon.endpoint,
        credential=daemon.credential_path,
        realm_id=daemon.service.realm["id"],
        actor_id="owner",
        client_name=client_name,
        client_version="stage1",
        protocol_version="workspace.v1",
    ) as client:
        try:
            rows = paged_rows(client._remote._transport.list_capabilities, limit=50)
            assert rows is not None
            registered = {row["capability_id"]: row for row in rows}
            invoked: list[dict[str, Any]] = []

            def invoke(capability: str, inputs: dict[str, Any]):
                spec = {"capability_id": capability, "kind": "action", "inputs": inputs, "outputs": {}, "extra_pack_roots": []}
                input_manifest = []
                if "payload" in inputs:
                    input_manifest.append(inputs["payload"])
                    spec["input_digests"] = [{"name": "payload", "digest": inputs["payload"]}]
                pending = client.tasks.create(
                    project_id=inputs["project"],
                    capability=capability,
                    capability_digest=registered[capability]["definition_digest"],
                    spec=spec,
                    input_manifest=input_manifest,
                    storage_estimate={
                        "scratch_bytes": registered[capability]["estimated_scratch_bytes"],
                        "output_bytes": registered[capability]["estimated_output_bytes"],
                    },
                    idempotency_key=f"hosted-action-{len(invoked)}",
                )
                assert pending.ok, pending.error
                task_id = pending.data["task_id"]
                shown = client.tasks.show(task_id)
                assert shown.ok, shown.error
                run_id = shown.data["run_id"]
                assert len(host.run(once=True)) == 1
                observed = observe_task_invocation(
                    client,
                    capability_id=capability,
                    capability_type="executor",
                    native_kind=records[capability].definition.kind,
                    task_id=task_id,
                    run_id=run_id,
                    read_managed_outputs=True,
                ).raise_for_error()
                invoked.append({"task_id": task_id, "run_id": run_id, "project_id": inputs["project"],
                                "outputs": observed.outputs["managed_outputs"]})
                return observed

            yield SimpleNamespace(client=client, host=host, invoke=invoke, invoked=invoked)
        finally:
            host.shutdown()
