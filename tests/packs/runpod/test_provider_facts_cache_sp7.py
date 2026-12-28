"""Plan 54 SP-7: provider facts cached per attested claim; one liveness call per job.

A claim's provider facts are recorded once, at the read that attests them. A
later job of the same claim reads the provider exactly once — the exact pod GET
that proves liveness — and reuses the claim's inventory, volume, machine and
rate facts. A read that reports another machine identity drops them.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta

from astrid.packs.runpod import provider as provider_module
from astrid.packs.runpod import target_selection as selection
from astrid.packs.runpod import worker_preparation
from astrid.packs.runpod.target_selection import ClaimedJob
from tests.packs.runpod.test_target_selection import case as case  # noqa: F401  (fixture)


def _warm_job(case, operation_id):
    """The job consent the resident owner builds for one job on a claimed machine."""
    return ClaimedJob("job-2", 1.0, (case.now + timedelta(hours=1)).isoformat(), 60, operation_id)


def _count_provider_calls(case, monkeypatch):
    """Count each provider entry point the job path can reach, by name."""
    from runpod_lifecycle import api

    calls = []

    def counted(name, function):
        def wrapper(*args, **kwargs):
            calls.append(name)
            return function(*args, **kwargs)
        return wrapper

    monkeypatch.setattr(api, "list_pods", counted("list_pods", api.list_pods))
    monkeypatch.setattr(api, "get_network_volumes", counted("get_network_volumes", api.get_network_volumes))
    monkeypatch.setattr(selection, "read_exact_pod", counted("read_exact_pod", selection.read_exact_pod))
    monkeypatch.setattr(worker_preparation, "confirm_acquired_machine", counted(
        "machine", lambda api_key, contract, *, timeout_seconds: (contract.gpu_type, contract.datacenter_id)))
    monkeypatch.setattr(worker_preparation, "read_acquired_gpu_count",
                        counted("gpu_count", lambda api_key, pod_id: 1))
    monkeypatch.setattr(case.owner, "observed_hourly_usd", counted("rate", lambda pod_id: case.rate))
    return calls


def test_warm_job_makes_one_provider_call(case, monkeypatch):
    """The claim's later job reads the provider once: its own exact pod GET."""
    provider_module.PROVIDER_FACTS.clear()
    first = asyncio.run(case.owner._select(case.grant))
    calls = _count_provider_calls(case, monkeypatch)

    second = asyncio.run(case.owner._select(
        _warm_job(case, first["operation_id"]), lease={}, lock_held=True))

    assert calls == ["read_exact_pod"]
    assert second["pod_id"] == first["pod_id"]
    assert second["provider_observation"] == first["provider_observation"]
    assert second["target_identity_verified"] is True
    assert case.creates == 1


def test_changed_machine_identity_invalidates_cached_provider_facts(case, monkeypatch):
    """A read that reports another machine identity re-observes and re-attests."""
    provider_module.PROVIDER_FACTS.clear()
    first = asyncio.run(case.owner._select(case.grant))
    calls = _count_provider_calls(case, monkeypatch)
    read = selection.read_exact_pod

    def moved_machine(key, pod):
        status, record = read(key, pod)
        return status, {**record, "machineId": "another-machine"}

    monkeypatch.setattr(selection, "read_exact_pod", moved_machine)

    second = asyncio.run(case.owner._select(
        _warm_job(case, first["operation_id"]), lease={}, lock_held=True))

    # The claim's own read, then the volume, inventory, machine, count and rate
    # facts observed again for the identity the read now reports.
    assert calls == ["read_exact_pod", "get_network_volumes", "list_pods",
                     "get_network_volumes", "machine", "gpu_count", "rate"]
    assert second["pod_id"] == first["pod_id"]
    assert case.creates == 1


def test_provider_fact_cache_drops_a_changed_identity_and_forgets_the_oldest():
    cache = provider_module.ProviderFactCache(max_claims=2)
    facts = [provider_module.ClaimProviderFacts(
        claim_ref=("acct", f"operation-{index}", "pod-1"), machine_identity=f"witness-{index}",
        observation={}, volume=None, gpu_type="GPU", datacenter_id=None, gpu_count=1, hourly_usd=1.0)
        for index in range(3)]

    for entry in facts:
        cache.attest(entry)

    assert cache.reuse(facts[0].claim_ref, "witness-0") is None
    assert cache.reuse(facts[2].claim_ref, "witness-2") is facts[2]
    assert cache.reuse(facts[1].claim_ref, "another-witness") is None
    assert cache.reuse(facts[1].claim_ref, "witness-1") is None


def test_machine_identity_witness_covers_every_identity_field():
    """A witness that ignored a field would reuse facts no read still attests."""
    base = {"id": "pod-1", "machineId": "machine-a", "imageName": "image@sha256:" + "a" * 64,
            "networkVolumeId": "volume-a", "volumeMountPath": "/workspace",
            "dataCenterId": "EU-RO-1", "gpuCount": 1}
    witness = provider_module.machine_identity(base)
    assert provider_module.machine_identity(dict(base)) == witness
    for field, value in (("machineId", "machine-b"), ("imageName", "image-b"),
                         ("networkVolumeId", "volume-b"), ("volumeMountPath", "/other"),
                         ("dataCenterId", "US-KS-2"), ("gpuCount", 2)):
        assert provider_module.machine_identity({**base, field: value}) != witness, field
