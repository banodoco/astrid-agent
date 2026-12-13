from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from pathlib import Path

import pytest

from astrid.pack_api import VERSION as PACK_API_VERSION

from astrid.core.execution.generic_host import GenericPackHost, HostError
from astrid.core.execution.provider_route_grant import (
    ProviderRouteGrantAuthority,
    ProviderRouteGrantError,
)


def test_provider_route_grant_is_opaque_authenticated_and_single_use() -> None:
    now = [100.0]
    authority = ProviderRouteGrantAuthority(secret=b"host-only-secret", clock=lambda: now[0])
    token = authority.issue(
        task_id="task-1",
        capability_id="provider.fetch",
        capability_digest="cap-digest",
        routes=["https://provider.example:443"],
        broker_binding="broker-binding",
    )
    assert token.startswith("provider-route-grant-v1.")
    assert "task-1" not in token
    assert "host-only-secret" not in token

    with pytest.raises(ProviderRouteGrantError, match="binding"):
        authority.consume(
            token,
            task_id="other-task",
            capability_id="provider.fetch",
            capability_digest="cap-digest",
            routes=["https://provider.example:443"],
            broker_binding="broker-binding",
        )
    with pytest.raises(ProviderRouteGrantError, match="binding"):
        authority.consume(
            token,
            task_id="task-1",
            capability_id="provider.fetch",
            capability_digest="cap-digest",
            routes=["https://other.example:443"],
            broker_binding="broker-binding",
        )
    authority.consume(
        token,
        task_id="task-1",
        capability_id="provider.fetch",
        capability_digest="cap-digest",
        routes=["https://provider.example:443"],
        broker_binding="broker-binding",
    )
    with pytest.raises(ProviderRouteGrantError, match="already been consumed"):
        authority.consume(
            token,
            task_id="task-1",
            capability_id="provider.fetch",
            capability_digest="cap-digest",
            routes=["https://provider.example:443"],
            broker_binding="broker-binding",
        )

    forged = token[:-1] + ("0" if token[-1] != "0" else "1")
    with pytest.raises(ProviderRouteGrantError, match="authentication"):
        authority.consume(
            forged,
            task_id="task-1",
            capability_id="provider.fetch",
            capability_digest="cap-digest",
            routes=["https://provider.example:443"],
            broker_binding="broker-binding",
        )


def test_provider_route_grant_expires_and_missing_grant_fails_closed() -> None:
    now = [100.0]
    authority = ProviderRouteGrantAuthority(secret=b"host-only-secret", clock=lambda: now[0])
    token = authority.issue(
        task_id="task-1", capability_id="provider.fetch", capability_digest="cap",
        routes=[], broker_binding="binding", ttl_seconds=1,
    )
    now[0] = 101.0
    with pytest.raises(ProviderRouteGrantError, match="expired"):
        authority.consume(
            token, task_id="task-1", capability_id="provider.fetch", capability_digest="cap",
            routes=[], broker_binding="binding",
        )


@pytest.mark.darwin_native
def test_provider_route_grant_reads_runtime_nested_task_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = GenericPackHost(
        pack_roots=[_pack(tmp_path, protocols=["dns", "tcp"])],
        credential_source={},
    )
    record = host.discover()[0]
    host.preflight()
    assert record.ready or host.capabilities[record.id].ready

    seen: dict[str, object] = {}

    def fake_routes(_record, inputs):
        seen.update(inputs)
        return ("tcp://127.0.0.1:22",)

    monkeypatch.setattr("astrid.core.execution.generic_host._provider_routes", fake_routes)
    task = {
        "task": {
            "id": "nested-runtime-envelope",
            "capability": record.id,
            "spec": {
                "capability_digest": "sha256:" + "a" * 64,
                "schema_version": "1",
                "spec": {
                    "capability_id": record.id,
                    "kind": "executor",
                    "inputs": {"pod_handle": "/tmp/pod-handle.json"},
                },
            },
        }
    }

    token = host.request_provider_route_grant(task)

    assert token.startswith("provider-route-grant-v1.")
    assert seen == {"pod_handle": "/tmp/pod-handle.json"}


def test_provider_route_grant_concurrent_consumers_have_one_winner() -> None:
    authority = ProviderRouteGrantAuthority(secret=b"host-only-secret")
    token = authority.issue(
        task_id="task-1", capability_id="provider.fetch", capability_digest="cap",
        routes=["https://provider.example:443"], broker_binding="binding",
    )
    ready = Barrier(2)

    def consume() -> str:
        ready.wait(timeout=3)
        try:
            authority.consume(
                token, task_id="task-1", capability_id="provider.fetch", capability_digest="cap",
                routes=["https://provider.example:443"], broker_binding="binding",
            )
            return "accepted"
        except ProviderRouteGrantError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _index: consume(), range(2)))
    assert sorted(result for result in results if result == "accepted") == ["accepted"]
    assert sum("already been consumed" in result for result in results) == 1


def _pack(tmp_path: Path, *, protocols: list[str]) -> Path:
    root = tmp_path / "provider_pack"
    executor = root / "executors" / "fetch"
    executor.mkdir(parents=True)
    (root / "pack.yaml").write_text(
        "schema_version: 3\nid: provider_pack\nname: Provider Pack\nversion: 1.0.0\n"
        f'pack_api: "{PACK_API_VERSION[0]}.{PACK_API_VERSION[1]}"\n'
        "documents:\n  note:\n    format_version: 1\n    schema: {type: object}\n"
    )
    (executor / "executor.yaml").write_text(json.dumps({
        "schema_version": 1, "id": "provider_pack.fetch", "name": "Provider Fetch",
        "kind": "external", "version": "1.0",
        "command": {"argv": ["{python_exec}", "-c", "pass"]}, "outputs": [],
        "isolation": {"mode": "subprocess", "network": True},
        "metadata": {"adapter_family": "provider", "network_policy": {
            "allowed_protocols": protocols, "allowed_destinations": ["127.0.0.1:443"],
            "broker": {"host_managed": True},
        }},
    }))
    return root


def test_tcp_only_broker_retires_udp_even_when_manifest_marks_broker_managed(tmp_path: Path) -> None:
    host = GenericPackHost(pack_roots=[_pack(tmp_path, protocols=["dns", "udp"])])
    record = host.discover()[0]
    host.preflight()
    assert host.capabilities[record.id].ready is False
    assert "does not support UDP/QUIC" in host.capabilities[record.id].preflight["network"]["reason"]


@pytest.mark.darwin_native
def test_provider_run_requires_explicit_grant(tmp_path: Path) -> None:
    class _RuntimeClient:
        def heartbeat(self, *_args, **_kwargs):
            pass

        def task(self, *_args, **_kwargs):
            pass

        def settle(self, *_args, **_kwargs):
            pass

        def fail(self, *_args, **_kwargs):
            pass

        def upload_object(self, *_args, **_kwargs):
            pass

    host = GenericPackHost(
        pack_roots=[_pack(tmp_path, protocols=["dns", "tcp"])],
        attempt_root=tmp_path / "attempt",
        client=_RuntimeClient(),
    )
    record = host.discover()[0]
    host.preflight()
    task = {
        "task": {
            "id": "missing-grant",
            "capability": record.id,
            "attempt_id": "attempt-1",
            "fence": 1,
            "spec": {"spec": {"inputs": {}}},
        }
    }
    with pytest.raises(HostError, match="route grant is required"):
        host.run_task(task, lease_token="fixture")
