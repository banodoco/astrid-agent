"""A sealed worker's pack inventory, not the host's, decides what preparation admits.

A ``per_call`` machine runs exactly one operator-pinned image, so the only packs its worker can
admit are the built-in ones that image baked. A host that prepares against its ambient inventory
also reads ``~/Astrid/packs``: an installed metadata provider there (``h3_nkd_steering``) entered
every Modal proposal, and no worker could recompute the commitment the host approved — the paid
call then died inside the container on a commitment mismatch after attestation.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.extensions.registry import ExtensionRegistry, built_in_pack_registry
from astrid.core.generation import entries
from astrid.core.generation.engine_facts import (
    _facts_cache_key,
    comfyui_facts,
    current_extension_facts,
)
from astrid.packs.h3_av.shared import stages
from astrid.packs.h3_av.shared.contributions import assemble_snapshot, host_provider_inputs
from astrid.packs.h3_av.shared.generation import LIMITS
from astrid.sdk.generation import sealed_worker_pack_registry
from tests.core.generation.test_extension_facts import installed_provider  # noqa: F401 - shared fixture

REQUEST = Path(__file__).resolve().parents[2] / "fixtures" / "h3_cpu" / "request.v2.json"
PERSONAL = "fixture.palette"


def _request_inputs(tmp_path):
    """One real H3 request and its real source bytes, admitted through the ordinary entry."""
    source = tmp_path / "source.mp4"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "color=c=blue:s=1024x576:r=24:d=3",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
         "-frames:v", "57", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
         "-shortest", str(source)], check=True, timeout=120)
    request = json.loads(REQUEST.read_text())
    del request["continuation"]  # the timeline prefix selects continuation
    request_path = tmp_path / "request.json"
    request_path.write_text(json.dumps(request))
    asset = request["media"][0]["asset"]["id"]
    return {"request": str(request_path), "asset_map": {asset: str(source), "source": str(source)}}


def _build(inputs, job_dir, registry):
    built = entries.build_entry(entries.find_entry("h3"), inputs, job_dir, registry=registry)
    assert built is not None and built["transport"].build_commitment is not None
    return built


def _snapshot(built):
    return built["plan"]["resolved_job"]["contribution_snapshot"]


def _provider_ids(snapshot):
    return [row["id"] for row in snapshot["document"]["providers"]]


def test_a_sealed_worker_admits_the_image_inventory_and_nothing_the_host_installed(
        installed_provider, tmp_path, monkeypatch):  # noqa: F811 - shared fixture
    """The host's prepared commitment must be the worker's, byte for byte.

    The host's personal collection holds an unrelated installed provider that this request never
    selects. Preparation for a sealed single-call worker must still produce exactly the snapshot a
    worker inside the pinned image produces, while ordinary local preparation keeps discovering it.
    """
    inputs = _request_inputs(tmp_path)
    # Local preparation is unchanged: the personal provider is still discovered here.
    assert PERSONAL in current_extension_facts(ExtensionRegistry().load())

    ambient = _build(inputs, tmp_path / "job-ambient", ExtensionRegistry().load())
    scoped = _build(inputs, tmp_path / "job-scoped", sealed_worker_pack_registry(
        SimpleNamespace(contribution=object(), identity={"lifecycle": "per_call", "paid": True})))
    # The worker image itself: a home with no pack collection at all, so its ambient inventory is
    # only what the image baked.
    worker_home = tmp_path / "worker-home"
    worker_home.mkdir()
    monkeypatch.setenv("HOME", str(worker_home))
    worker = _build(inputs, tmp_path / "job-worker", ExtensionRegistry().load())

    assert PERSONAL in _provider_ids(_snapshot(ambient))  # the defect this test pins
    assert PERSONAL not in _provider_ids(_snapshot(scoped))
    assert _snapshot(scoped) == _snapshot(worker)
    assert json.dumps(_snapshot(scoped), sort_keys=True) == json.dumps(_snapshot(worker), sort_keys=True)
    assert scoped["transport"].build_commitment == worker["transport"].build_commitment
    assert scoped["plan"]["contribution_snapshot_digest"] == worker["plan"]["contribution_snapshot_digest"]
    # The leak is real, and it is exactly what the scoping removes.
    assert _snapshot(ambient) != _snapshot(worker)


def test_a_host_that_admitted_a_personal_provider_is_refused_by_the_workers_own_check(
        installed_provider, tmp_path):  # noqa: F811 - shared fixture
    """The sealed scope does not weaken the commitment gate; it is what lets the gate pass.

    A worker recomputes the proposal from its own bytes and refuses any other admitted digest, so
    a host carrying the personal provider it can never ship is refused — and a deployment seal the
    operator did not pin is a different commitment rather than a fallback.
    """
    from astrid.core.execution.build_commitment import freeze_proposal_authority, retain_context

    inputs = _request_inputs(tmp_path)
    _build(inputs, tmp_path / "job-scoped", built_in_pack_registry())
    _build(inputs, tmp_path / "job-ambient", ExtensionRegistry().load())
    root = tmp_path / "job-scoped" / "h3"
    state = stages.load_build_state(root)
    proposal = stages.build_commitment_proposal(state)

    def context_for(proposal):
        return retain_context(freeze_proposal_authority(None, proposal), task_id="task-1",
                              attempt_id="attempt-1").for_role("vibecomfy_run:0")

    context = context_for(proposal)
    assert stages.load_build_state(root, execution_context=context)[
        "verified_build_commitment"]["computed_digest"] == proposal["digest"]

    # The host that admitted the personal provider called a different build. The worker
    # recomputes its own bytes and refuses that admission instead of falling back to it.
    leaked = stages.build_commitment_proposal(
        stages.load_build_state(tmp_path / "job-ambient" / "h3"))
    assert leaked["digest"] != proposal["digest"]
    with pytest.raises(ValueError, match="admitted build commitment"):
        stages.verify_build_execution_context(state, context_for(leaked))

    # A rebuilt image cannot reuse the approval either: the deployment's seal is folded in.
    rebuilt_seal = "sha256:" + "0" * 64
    assert stages.build_commitment_proposal(
        state, object_info_sha256=rebuilt_seal)["digest"] != proposal["digest"]


def test_local_and_deployment_discovery_never_share_cached_facts(installed_provider):  # noqa: F811
    """Alternating local, deployment and local again in one process keeps every answer its own.

    Cache identity names the discovery as well as the roots, because a root list only *scopes* the
    walk: two registries handed the same built-in roots still read different packs when one of them
    keeps the ambient walk above them.
    """
    local = ExtensionRegistry().load()
    deployment = built_in_pack_registry()
    # Identical declared roots, different inventory: the walk above them is what differs.
    same_roots = ExtensionRegistry(roots=deployment._current_roots()).load()
    assert [(root.scope, str(root.path), root.origin) for root in same_roots._current_roots()] == \
        [(root.scope, str(root.path), root.origin) for root in deployment._current_roots()]
    assert _facts_cache_key(same_roots) != _facts_cache_key(deployment)

    local_facts = current_extension_facts(local)
    assert PERSONAL in local_facts
    assert PERSONAL not in current_extension_facts(deployment)
    assert PERSONAL in current_extension_facts(same_roots)
    assert current_extension_facts(local) == local_facts
    assert PERSONAL in current_extension_facts(local)
    assert PERSONAL not in current_extension_facts(deployment)


def test_an_undeployed_provider_is_refused_rather_than_substituted(installed_provider):  # noqa: F811
    """A request naming a provider the deployment does not ship stops preparation, with no fallback."""
    scoped = host_provider_inputs(comfyui_facts(built_in_pack_registry()))
    assert PERSONAL not in {provider.id for provider in scoped.contributions}
    with pytest.raises(ValueError, match=rf"{PERSONAL}.*provider is absent"):
        assemble_snapshot(LIMITS, scoped.contributions, selected=(PERSONAL,),
                          admitted_actions=scoped.admitted_actions,
                          available_requirements=scoped.available_requirements)
    # The same selection is admitted where the pack really is installed, so the refusal is the
    # deployment's inventory rather than an unusable request.
    local = host_provider_inputs(comfyui_facts(ExtensionRegistry().load()))
    admitted = assemble_snapshot(LIMITS, local.contributions, selected=(PERSONAL,),
                                 admitted_actions=local.admitted_actions,
                                 available_requirements=local.available_requirements)
    assert PERSONAL in admitted.document["selected"]


def test_only_a_sealed_per_call_target_narrows_the_inventory():
    """A lease-backed or local target keeps the host's own inventory; only a pinned image narrows it."""
    sealed = SimpleNamespace(contribution=object(), identity={"lifecycle": "per_call", "paid": True})
    leased = SimpleNamespace(contribution=object(), identity={"lifecycle": "retained", "paid": True})
    local = SimpleNamespace(contribution=None, identity={})
    assert [root.scope for root in sealed_worker_pack_registry(sealed)._current_roots()] == \
        ["built-in", "built-in"]
    assert sealed_worker_pack_registry(leased) is None
    assert sealed_worker_pack_registry(local) is None
    assert sealed_worker_pack_registry(None) is None
