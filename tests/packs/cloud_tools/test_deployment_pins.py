"""Plan 146 DP-1: the runtime-data-root deployment pin registry and the worker-side
manifest/seal/GPU assertion. Offline: no Modal credentials, no GPU, no network reachable.

The deployment a call pays for is no longer a literal in the pack source. An operator records
one approved build per ``build_identity`` in a JSON profile under
``resolve_runtime_data_root()/deployments`` and selects it by an opaque, allowlisted profile
name; the worker then attests the image it really runs against the pinned manifest digest, the
sealed projection digest and the runtime GPU before it does any GPU work or loads a model.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

import astrid.sdk.storage_root as storage_root
from astrid.sdk.storage_root import DATA_ROOT_ENV as STORAGE_ROOT_ENV
from astrid.core.execution.build_commitment import validate_proposal
from astrid.core.execution.host_errors import HostError
from astrid.core.execution.machine_run import MachineJob
from astrid.core.generation.baked_object_info import (
    MANIFEST_NAME,
    OBJECT_INFO_NAME,
    canonical_bytes,
    normalize_object_info,
    object_info_sha256,
    write_baked_manifest,
)
from astrid.core.generation.placement import (
    PRICE_CARD_FIELDS,
    PaidCallApproval,
    compare_pricing,
    paid_request_sha256,
    price_card_ceiling,
)
from astrid.core.pack.identity import pack_digest
from astrid.packs.cloud_tools import cli, deployment_registry, modal_worker, reference_pricing
from astrid.packs.cloud_tools.transport import DEPLOYMENT_FIELDS, check_deployment
from tests.packs.h3_av.test_rs1_custody import (  # noqa: E402, F401 - fixture: an honest H3 build
    admitted_build,
)

PACK_ROOT = Path(modal_worker.__file__).resolve().parent
REPO_ROOT = PACK_ROOT.parents[2]
PROFILE_ENV = deployment_registry.PROFILE_ENV
BAKED_ENGINE_NAME = PurePosixPath(modal_worker.BAKED_MANIFEST_PATH).name


def _seal(seed: str) -> str:
    """A distinct, well-formed sealed digest for ``seed``."""
    return "sha256:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _machine_module(name: str):
    """The shipped machine module, loaded fresh by path: its pin resolves under this test's env."""
    path = PACK_ROOT / "extensions" / "generation.machine" / "machine.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _identity(*, gpu: str = "L40S", overlay: str | None = None,
              base_engine_revision: str = "6bfaacc67c2103481e5f0c84d75257cd0581d86a",
              recipe: str = "linux-x86_64-cu130") -> dict[str, str]:
    return {"base_engine_revision": base_engine_revision, "recipe": recipe,
            "overlay_code_digest": overlay or _seal("overlay-h3"), "gpu": gpu}


def _record(*, identity: dict[str, str], image_id: str, baked_manifest_sha256: str,
            object_info_sha256: str, price_card: dict[str, int] | None = None,
            approved_at: str = "2026-12-26T00:00:00Z",
            source: str = "astrid cloud_tools pin --profile h3") -> dict:
    return {
        "build_identity": dict(identity),
        "image_id": image_id,
        "baked_manifest_sha256": baked_manifest_sha256,
        "object_info_sha256": object_info_sha256,
        "price_card": dict(price_card or {"usd_micros_per_second": 1, "setup_usd_micros": 0,
                                          "storage_usd_micros": 0, "transfer_usd_micros": 0}),
        "approved_at": approved_at,
        "source": source,
    }


def _document(profile: str, *, entries: list[dict], **overrides) -> dict:
    document = {
        "schema": deployment_registry.SCHEMA, "profile": profile,
        "app": "astrid-cloud-tools", "environment": "main", "function": "run_job",
        "cache_volume": "astrid-r18-h3av-weights", "max_run_seconds": 600,
        "deployments": {deployment_registry.identity_key(entry["build_identity"]): entry
                        for entry in entries},
    }
    document.update(overrides)
    return document


def _write_profile(data_root: Path, profile: str, document: dict) -> Path:
    directory = deployment_registry.registry_directory(data_root)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{profile}.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


# -- the allowlisted, opaque profile name ----------------------------------------------------------


@pytest.mark.parametrize("profile", ["h3", "mozart-exp1", "a", "0", "h3_av-r18", "x" * 64])
def test_an_allowlisted_profile_name_resolves_to_one_document(profile, tmp_path):
    directory = deployment_registry.registry_directory(tmp_path)
    assert deployment_registry.profile_path(profile, data_root=tmp_path) == directory / f"{profile}.json"
    assert deployment_registry.PROFILE_NAME.match(profile)


@pytest.mark.parametrize("refused", [
    "/etc/passwd",                    # an absolute path
    "../../outside",                  # a relative escape
    "images/im-1",                    # a path with a separator
    "h3/../mul",                      # a path that normalises elsewhere
    "im-QhGDrXHfYAVzLQlpKMJyWt",      # a raw Modal image id (base62, uppercase)
    "H3",                             # uppercase violates the allowlist
    "h3.overlay",                     # a dot violates the allowlist
    "-leading",                       # must start with [a-z0-9]
    "_leading",
    "",                               # empty
    "x" * 65,                         # longer than 64 characters
])
def test_a_path_or_image_id_or_malformed_name_is_never_a_profile(refused, tmp_path):
    with pytest.raises(deployment_registry.DeploymentPinRefused, match="opaque allowlisted name"):
        deployment_registry.profile_path(refused, data_root=tmp_path)


def test_selecting_by_a_raw_path_or_image_id_is_refused_not_read(tmp_path):
    """A caller that names a path or an ``image_id`` is refused before a file is touched."""
    for refused in ("/etc/passwd", "../../outside", "im-QhGDrXHfYAVzLQlpKMJyWt"):
        with pytest.raises(deployment_registry.DeploymentPinRefused, match="opaque allowlisted name"):
            deployment_registry.active(environ={PROFILE_ENV: refused}, data_root=tmp_path)


# -- the registry lives under the runtime data root, never in the pack ------------------------------


def test_registry_documents_resolve_under_the_runtime_data_root(tmp_path, monkeypatch):
    monkeypatch.setenv(storage_root.DATA_ROOT_ENV, str(tmp_path))
    assert storage_root.resolve_runtime_data_root() == tmp_path

    directory = deployment_registry.registry_directory()
    assert directory == tmp_path / "deployments"
    assert deployment_registry.profile_path("h3") == directory / "h3.json"
    # The pin is kept outside every repository root and outside the pack it configures: recording
    # or redeploying the worker never changes the pack's own identity (``pack_digest``).
    assert not directory.is_relative_to(REPO_ROOT)
    assert not directory.is_relative_to(PACK_ROOT)


def test_switching_overlay_profiles_selects_each_entry_with_an_unchanged_pack_digest(tmp_path):
    """Two overlays, the same recipe and GPU: each profile selects its own approved build."""
    recipe = modal_worker.image_recipe()
    h3 = modal_worker.image_build_identity(recipe, {"name": "h3", "custom_nodes": []})
    mozart = modal_worker.image_build_identity(recipe, {
        "name": "mozart-exp1",
        "custom_nodes": [{"name": "ComfyUI-SYSTMS-Pose",
                          "repository": "https://github.com/systms-ai/ComfyUI-SYSTMS-Pose.git",
                          "revision": "f64d711c6e66c99f6f00d77d4e771ea041e39577",
                          "pip_packages": ["onnxruntime"]}]})
    # Same pinned engine and GPU; the two builds differ only in the overlay's image identity.
    assert h3["overlay_code_digest"] != mozart["overlay_code_digest"]
    assert h3["base_engine_revision"] == mozart["base_engine_revision"] == recipe["comfyui"]["revision"]
    assert h3["gpu"] == mozart["gpu"] == modal_worker.GPU
    assert h3["overlay_code_digest"].startswith("sha256:")

    before = pack_digest(PACK_ROOT)
    _write_profile(tmp_path, "h3", _document("h3", entries=[
        _record(identity=h3, image_id="im-h3", baked_manifest_sha256=_seal("h3-baked"),
                object_info_sha256=_seal("h3-object-info"))]))
    _write_profile(tmp_path, "mozart-exp1", _document("mozart-exp1", entries=[
        _record(identity=mozart, image_id="im-mozart", baked_manifest_sha256=_seal("mozart-baked"),
                object_info_sha256=_seal("mozart-object-info"))]))
    assert pack_digest(PACK_ROOT) == before  # recording a deployment is not a pack change

    picked = {name: deployment_registry.active(environ={PROFILE_ENV: name}, data_root=tmp_path)
              for name in ("h3", "mozart-exp1")}
    assert picked["h3"]["image_id"] == "im-h3"
    assert picked["mozart-exp1"]["image_id"] == "im-mozart"
    assert picked["h3"]["build_identity"]["overlay_code_digest"] == h3["overlay_code_digest"]
    assert picked["mozart-exp1"]["build_identity"]["overlay_code_digest"] == mozart["overlay_code_digest"]
    assert pack_digest(PACK_ROOT) == before
    # The record the machine consumes declares exactly the transport's pin fields and validates.
    for record in picked.values():
        assert set(record) == set(DEPLOYMENT_FIELDS)
        check_deployment(record)


def test_a_profile_with_two_builds_requires_the_expected_build_identity(tmp_path):
    """A profile that approves several builds refuses an unnamed or unknown identity, never a near miss."""
    image_a = _identity(gpu="L40S", overlay=_seal("overlay-a"))
    image_b = _identity(gpu="H100", overlay=_seal("overlay-b"))  # same overlay, a different GPU
    _write_profile(tmp_path, "multi", _document("multi", entries=[
        _record(identity=image_a, image_id="im-a", baked_manifest_sha256=_seal("a-baked"),
                object_info_sha256=_seal("a-oi")),
        _record(identity=image_b, image_id="im-b", baked_manifest_sha256=_seal("b-baked"),
                object_info_sha256=_seal("b-oi"))]))

    with pytest.raises(deployment_registry.DeploymentPinRefused, match="name the build identity"):
        deployment_registry.select("multi", data_root=tmp_path)
    assert deployment_registry.select("multi", build_identity=image_a, data_root=tmp_path)["image_id"] == "im-a"
    assert deployment_registry.select("multi", build_identity=image_b, data_root=tmp_path)["image_id"] == "im-b"
    with pytest.raises(deployment_registry.DeploymentPinRefused, match="no approved build"):
        deployment_registry.select("multi", build_identity=_identity(gpu="T4"), data_root=tmp_path)


def test_no_profile_named_is_the_unpinned_record_every_submission_refuses(tmp_path):
    record = deployment_registry.active(environ={}, data_root=tmp_path)
    assert record == deployment_registry.unpinned()
    assert record["image_id"] is None and record["build_identity"] is None
    check_deployment(record)  # the shipped unpinned record is still a well-formed pin


@pytest.mark.parametrize("change, message", [
    ({"schema": "astrid.cloud_tools.deployment-registry/v2"}, "schema"),
    ({"profile": "other"}, "name its own profile"),
    ({"function": ""}, "lacks function"),
    ({"max_run_seconds": 0}, "positive max_run_seconds"),
    ({"deployments": {}}, "at least one approved build"),
])
def test_a_profile_document_that_is_not_a_valid_pin_is_refused(tmp_path, change, message):
    document = _document("h3", entries=[
        _record(identity=_identity(), image_id="im-h3", baked_manifest_sha256=_seal("b"),
                object_info_sha256=_seal("o"))])
    document.update(change)
    _write_profile(tmp_path, "h3", document)
    with pytest.raises(deployment_registry.DeploymentPinRefused, match=message):
        deployment_registry.read_document("h3", data_root=tmp_path)


def test_an_entry_not_filed_under_its_own_identity_or_missing_a_seal_is_refused(tmp_path):
    entry = _record(identity=_identity(), image_id="im-h3", baked_manifest_sha256=_seal("b"),
                    object_info_sha256=_seal("o"))
    # Filed under the wrong key: the identity a call is bound to would silently not resolve.
    _write_profile(tmp_path, "h3", _document("h3", entries=[entry]) | {"deployments": {"deadbeef": entry}})
    with pytest.raises(deployment_registry.DeploymentPinRefused, match="its own build identity"):
        deployment_registry.read_document("h3", data_root=tmp_path)
    # A bare digest is not the sealed form the worker attests.
    bad = {**entry, "baked_manifest_sha256": hashlib.sha256(b"b").hexdigest()}
    _write_profile(tmp_path, "h3", _document("h3", entries=[bad]))
    with pytest.raises(deployment_registry.DeploymentPinRefused, match="baked_manifest_sha256"):
        deployment_registry.read_document("h3", data_root=tmp_path)


def test_the_machine_selects_its_deployment_from_the_registry():
    from astrid.core.execution import machine_run

    module = sys.modules[type(machine_run.resolve_machine("modal")._entry).__module__]
    assert module.DEPLOYMENT_PROFILE_ENV == deployment_registry.PROFILE_ENV
    # The machine's pin is a registry record, not the old pack literal: it carries every new field.
    assert set(module.DEPLOYMENT) == set(DEPLOYMENT_FIELDS)
    check_deployment(module.DEPLOYMENT)


def test_the_pinned_facts_travel_with_the_shipped_payload(tmp_path):
    """The worker needs the pin in the payload: only the four sealed facts travel, never the price card."""
    entry = next(iter(_document("h3", entries=[_record(
        identity=_identity(), image_id="im-h3", baked_manifest_sha256=_seal("baked"),
        object_info_sha256=_seal("oi"))])["deployments"].values()))
    pin = modal_worker.deployment_pin(entry)
    assert set(pin) == {"image_id", "baked_manifest_sha256", "object_info_sha256", "build_identity"}
    assert pin["image_id"] == "im-h3"
    assert pin["build_identity"] == _identity()
    assert "price_card" not in pin and "usd_micros_per_second" not in pin


# -- the paid request is invalidated by any pinned-fact drift --------------------------------------


FILES = {"python": "a" * 64, "companion": "b" * 64, "source": "c" * 64}
POLICY = {"kind": "modal", "paid": True, "lifecycle": "per_call"}
METADATA = {"model": "h3", "mode": None, "code_approvals": []}


def _proposal(**overrides) -> dict:
    proposal = {"version": 1, "namespace": "h3_av.build.v1", "digest": _seal("payload"),
                "output_roles": ["vibecomfy_run:0"],
                "object_info_sha256": _seal("object-info"), "baked_manifest_sha256": _seal("baked"),
                "image_id": "im-approved", "build_identity": _identity()}
    proposal.update(overrides)
    return validate_proposal(proposal)


def _request(**overrides) -> str:
    return paid_request_sha256(policy=POLICY, metadata=METADATA, files=FILES, execution={},
                               build_commitment=_proposal(**overrides))


def test_paid_request_is_deterministic_and_moves_with_every_pinned_fact():
    base = _request()
    assert base == _request()  # deterministic
    for name, value in {"baked_manifest_sha256": _seal("baked-2"),
                        "object_info_sha256": _seal("object-info-2"),
                        "image_id": "im-other"}.items():
        assert _request(**{name: value}) != base
    # ``gpu`` is part of the build identity: a build that only changes the GPU is a different pin.
    for change in ({"gpu": "H100"}, {"recipe": "linux-x86_64-cu128"},
                   {"base_engine_revision": "0" * 40}, {"overlay_code_digest": _seal("other-overlay")}):
        assert _request(build_identity={**_identity(), **change}) != base


PIN = dict(identity=_identity(), image_id="im-approved",
           baked_manifest_sha256=_seal("baked-approved"), object_info_sha256=_seal("projection-approved"))


@pytest.mark.parametrize("change", [
    {"image_id": "im-rebuilt"},
    {"baked_manifest_sha256": _seal("baked-rebuilt")},
    {"build_identity": _identity(overlay=_seal("overlay-rebuilt"))},
])
def test_a_re_pinned_deployment_moves_the_h3_paid_request_and_stales_the_approval(
        change, admitted_build, tmp_path, monkeypatch):  # noqa: F811 - fixture: an honest H3 build
    """R1.2: the ordinary H3 proposal names the selected profile's pin, so re-pinning the image,
    manifest or build identity under that profile changes ``paid_request_sha256``, and the host's own
    admission refuses the approval an operator minted for the previous pin.

    Nothing here is a hand-built proposal: the state is a real build, the proposal comes from
    :func:`build_commitment_proposal`, and the freeze, retain and comparison steps are the host's own.
    """
    from types import SimpleNamespace

    from astrid.core.execution import machine_host
    from astrid.core.execution.build_commitment import (
        _prepare_build_execution,
        freeze_proposal_authority,
        retain_context,
    )
    from astrid.core.execution.machine_run import MachineAttempt
    from astrid.packs.h3_av.shared import stages
    from tests.core.generation.test_placement_refused import OfflineApprover

    _, state = admitted_build
    approver = OfflineApprover(tmp_path, monkeypatch)  # pins ASTRID_RUNTIME_DATA_ROOT for the approvals
    monkeypatch.setenv(PROFILE_ENV, "h3")

    def admit(record):
        _write_profile(approver.directory.parent, "h3", _document("h3", entries=[record]))
        proposal = stages.build_commitment_proposal(state)
        authority = freeze_proposal_authority(None, proposal)
        retained = retain_context(authority, task_id="t", attempt_id="a")
        request = paid_request_sha256(policy=POLICY, metadata=METADATA, files=FILES, execution={},
                                      build_commitment=authority["build_commitment"])
        return SimpleNamespace(proposal=proposal, authority=authority,
                               inputs=_prepare_build_execution(retained, {}), request=request)

    approved = admit(_record(**PIN))
    # The pin the profile records reaches the ordinary proposal and its frozen authority.
    assert approved.proposal["image_id"] == "im-approved"
    assert approved.proposal["baked_manifest_sha256"] == _seal("baked-approved")
    assert approved.proposal["build_identity"] == _identity()
    assert approved.authority["build_commitment"]["image_id"] == "im-approved"

    # ``_record`` names the registry entry's ``build_identity`` field ``identity``.
    fields = {**PIN, **({"identity": change["build_identity"]} if "build_identity" in change else change)}
    rebuilt = admit(_record(**fields))
    assert {name: rebuilt.proposal[name] for name in change} == change
    assert rebuilt.request != approved.request

    attempt = MachineAttempt(account_id="account", project_id="project", provider_binding="a" * 64,
                             task_id="t", attempt_id="a", approval_sha256="c" * 64, fence=1)

    def job_for(pin, reference):
        return SimpleNamespace(policy={**POLICY, "approval_ref": reference}, inputs=pin.inputs,
                               files=tuple(FILES), input_identity=FILES, require_attempt=lambda: attempt)

    # The approval minted from the same pin is the one admission accepts.
    machine_host._check_paid_job(job_for(approved, approver.issue(request_sha256=approved.request)),
                                 {"spec": {"authority_context": approved.authority}}, METADATA)
    # The approval minted before the re-pin is refused by the host's own admission.
    stale = approver.issue(request_sha256=approved.request)
    with pytest.raises(HostError, match="approved build or inputs"):
        machine_host._check_paid_job(job_for(rebuilt, stale),
                                     {"spec": {"authority_context": rebuilt.authority}}, METADATA)


def test_a_worker_inside_the_baked_image_recomputes_the_admitted_commitment(
        admitted_build, tmp_path, monkeypatch):  # noqa: F811 - fixture: an honest H3 build
    """The worker must reach the digest the submitting host admitted, from its own image.

    The two sides read different things: the host has the operator's profile and no
    ``/astrid-baked``, the worker has the manifest its own image sealed and no profile at all.
    ``build_commitment_proposal`` keeps image metadata out of ``digest``, so the single fact that
    has to agree is the sealed projection: the host binds the pinned deployment's, the worker the
    one its own image carries. A pinned deployment whose seal the host cannot speak for admits a
    digest no worker reaches, and the paid call dies inside the container.
    """
    from astrid.core.execution.build_commitment import freeze_proposal_authority, retain_context
    from astrid.core.generation import baked_object_info
    from astrid.packs.h3_av.shared import stages
    from tests.packs.cloud_tools.test_modal_worker import _baked_dir, _engine_seal
    from tests.packs.cloud_tools.test_sealed_object_info import FIRST_PROJECTION

    _, state = admitted_build
    image = _baked_dir(tmp_path / "deployment-image", FIRST_PROJECTION)
    seal = baked_object_info.read_baked_manifest(image / MANIFEST_NAME)["object_info_sha256"]

    # The submitting host: the profile an operator approved this deployment under, and no baked
    # directory of its own, exactly as on any host that submits to Modal.
    monkeypatch.setattr(baked_object_info, "BAKED_DIR", tmp_path / "submit-host" / "astrid-baked")
    monkeypatch.setenv(STORAGE_ROOT_ENV, str(tmp_path / "data"))
    monkeypatch.setenv(PROFILE_ENV, "h3")
    _write_profile(tmp_path / "data", "h3", _document("h3", entries=[_record(
        identity=_identity(), image_id="im-deployed", baked_manifest_sha256=_engine_seal(image),
        object_info_sha256=seal)]))
    proposal = stages.build_commitment_proposal(state)
    assert proposal["object_info_sha256"] == seal
    context = retain_context(freeze_proposal_authority(None, proposal),
                             task_id="t", attempt_id="a").for_role("vibecomfy_run:0")

    # The worker: the deployed image's own manifest, and neither the profile nor its data root.
    monkeypatch.delenv(PROFILE_ENV, raising=False)
    monkeypatch.setenv(STORAGE_ROOT_ENV, str(tmp_path / "worker-data"))
    monkeypatch.setattr(baked_object_info, "BAKED_DIR", image)
    verified = stages.verify_build_execution_context(state, context)
    assert verified["computed_digest"] == proposal["digest"]


@pytest.mark.parametrize("identity", [
    {"base_engine_revision": "r", "recipe": "p", "overlay_code_digest": _seal("x")},              # no gpu
    {"base_engine_revision": "r", "recipe": "p", "overlay_code_digest": _seal("x"), "gpu": ""},   # empty gpu
    {"base_engine_revision": "r", "recipe": "p", "overlay_code_digest": "bare", "gpu": "L40S"},   # bare digest
    {"base_engine_revision": "r", "recipe": "p", "gpu": "L40S"},                                   # no overlay digest
])
def test_a_malformed_build_identity_is_refused(identity):
    with pytest.raises(HostError):
        _proposal(build_identity=identity)


@pytest.mark.parametrize("field", ["baked_manifest_sha256", "object_info_sha256"])
def test_a_malformed_seal_is_refused(field):
    with pytest.raises(HostError):
        _proposal(**{field: hashlib.sha256(b"x").hexdigest()})  # a bare digest is not a seal


# -- the worker attests the image it runs, fail-closed ---------------------------------------------


PROJECTION_A = {"CheckpointLoaderSimple": {"input": {"required": {"ckpt_name": [["a.safetensors"], {}]}},
                                           "output": ["MODEL"], "output_name": ["MODEL"]}}
PROJECTION_B = {**PROJECTION_A,
                "KSampler": {"input": {"required": {"steps": [20, {}]}}, "output": ["LATENT"]}}


def _deployment_image(path: Path, identity: dict[str, str], projection: dict, *,
                      manifest: bytes = b"engine-manifest\n") -> dict:
    """A ``/astrid-baked`` directory as one image build leaves it, plus what its pin must state."""
    path.mkdir(parents=True, exist_ok=True)
    sealed, provenance = normalize_object_info(projection)
    (path / OBJECT_INFO_NAME).write_bytes(canonical_bytes(sealed) + b"\n")
    seal = object_info_sha256(sealed)
    write_baked_manifest(path / MANIFEST_NAME, object_info_sha256=seal, provenance=provenance,
                         required_nodes=sorted(sealed))
    (path / BAKED_ENGINE_NAME).write_bytes(manifest)
    (path / modal_worker.DEPLOYMENT_MANIFEST_NAME).write_text(
        json.dumps({"schema": modal_worker.DEPLOYMENT_SCHEMA, "build_identity": dict(identity)}),
        encoding="utf-8")
    return {"build_identity": dict(identity), "object_info_sha256": seal,
            "baked_manifest_sha256": "sha256:" + hashlib.sha256(manifest).hexdigest()}


def _pin(image: dict, **overrides) -> dict:
    return modal_worker.deployment_pin({**image, "image_id": "im-approved", **overrides})


def test_the_worker_attests_the_image_it_runs(tmp_path):
    image = _deployment_image(tmp_path / "a", _identity(), PROJECTION_A)
    assert modal_worker.attest_deployment({"deployment_pin": _pin(image)}, baked_dir=tmp_path / "a",
                                          gpu_device="NVIDIA L40S") == {
        "build_identity": _identity(), "object_info_sha256": image["object_info_sha256"],
        "baked_manifest_sha256": image["baked_manifest_sha256"], "gpu": "L40S"}


def test_a_redeploy_that_changes_the_baked_manifest_is_refused(tmp_path):
    """Build A was approved; the deployment swapped to B's engine manifest before dispatch."""
    image_b = _deployment_image(tmp_path / "b", _identity(), PROJECTION_A, manifest=b"engine-B\n")
    pin_a = _pin(image_b, baked_manifest_sha256=_seal("engine-A"))
    with pytest.raises(modal_worker.WorkerRefusal, match="baked engine manifest"):
        modal_worker.attest_deployment({"deployment_pin": pin_a}, baked_dir=tmp_path / "b", gpu_device="L40S")


def test_a_redeploy_that_changes_the_sealed_projection_is_refused(tmp_path):
    image_b = _deployment_image(tmp_path / "b", _identity(), PROJECTION_B)
    pin_a = _pin(image_b, object_info_sha256=_seal("projection-A"))
    with pytest.raises(modal_worker.WorkerRefusal, match="sealed"):
        modal_worker.attest_deployment({"deployment_pin": pin_a}, baked_dir=tmp_path / "b", gpu_device="L40S")


def test_a_call_placed_on_another_gpu_is_refused(tmp_path):
    image = _deployment_image(tmp_path / "b", _identity(gpu="L40S"), PROJECTION_A)
    pin = _pin(image)
    with pytest.raises(modal_worker.WorkerRefusal, match="was given H100"):
        modal_worker.attest_deployment({"deployment_pin": pin}, baked_dir=tmp_path / "b",
                                       gpu_device="NVIDIA H100")
    with pytest.raises(modal_worker.WorkerRefusal, match="no GPU"):
        modal_worker.attest_deployment({"deployment_pin": pin}, baked_dir=tmp_path / "b", gpu_device=None)


def test_an_image_whose_build_identity_is_not_the_approved_one_is_refused(tmp_path):
    image = _deployment_image(tmp_path / "b", _identity(), PROJECTION_A)
    pin = _pin(image, build_identity=_identity(overlay=_seal("other-overlay")))
    with pytest.raises(modal_worker.WorkerRefusal, match="build identity"):
        modal_worker.attest_deployment({"deployment_pin": pin}, baked_dir=tmp_path / "b", gpu_device="L40S")


def test_a_job_without_a_pin_or_a_build_identity_is_refused(tmp_path):
    with pytest.raises(modal_worker.WorkerRefusal, match="no pinned deployment"):
        modal_worker.attest_deployment({}, baked_dir=tmp_path)
    with pytest.raises(modal_worker.WorkerRefusal, match="no pinned deployment"):
        modal_worker.attest_deployment({"deployment_pin": None}, baked_dir=tmp_path)
    with pytest.raises(modal_worker.WorkerRefusal, match="names no build identity"):
        modal_worker.attest_deployment({"deployment_pin": {"build_identity": None}}, baked_dir=tmp_path)


def test_a_missing_image_manifest_or_deployment_manifest_is_refused(tmp_path):
    image = _deployment_image(tmp_path / "b", _identity(), PROJECTION_A)
    pin = _pin(image)
    (tmp_path / "b" / BAKED_ENGINE_NAME).unlink()
    with pytest.raises(modal_worker.WorkerRefusal, match="no baked engine manifest"):
        modal_worker.attest_deployment({"deployment_pin": pin}, baked_dir=tmp_path / "b", gpu_device="L40S")
    manifest = _deployment_image(tmp_path / "c", _identity(), PROJECTION_A)
    (tmp_path / "c" / modal_worker.DEPLOYMENT_MANIFEST_NAME).unlink()
    with pytest.raises(modal_worker.WorkerRefusal, match="sealed no deployment manifest"):
        modal_worker.attest_deployment({"deployment_pin": _pin(manifest)}, baked_dir=tmp_path / "c",
                                       gpu_device="L40S")


def test_run_job_attests_the_deployment_before_staging_the_bundle_or_any_gpu_work(tmp_path, monkeypatch):
    """A refused redeploy guarantees zero execution: nothing below the attestation ever runs."""
    image_b = _deployment_image(tmp_path / "b", _identity(), PROJECTION_A)
    pin_a = _pin(image_b, baked_manifest_sha256=_seal("engine-A"))  # approved A, image B is deployed
    job = {"admission": {"file_sha256": {}}, modal_worker.DEPLOYMENT_PIN_KEY: pin_a}
    payload = json.dumps({"schema": modal_worker.PAYLOAD_SCHEMA, "root": str(tmp_path / "job"),
                          "worker_sha256": MachineJob.worker_digest(job), "job": job, "files": {}},
                         sort_keys=True).encode("utf-8")

    monkeypatch.setattr(modal_worker, "JOB_ROOT", str(tmp_path / "job"))
    # Point the worker's own attestation at the redeployed image; the gate under test is unchanged.
    real = modal_worker.attest_deployment

    def attest(job_document, **kwargs):
        kwargs.setdefault("baked_dir", tmp_path / "b")
        kwargs.setdefault("gpu_device", "L40S")
        return real(job_document, **kwargs)

    monkeypatch.setattr(modal_worker, "attest_deployment", attest)

    def no_work(*args, **kwargs):
        raise AssertionError("no bundle staging or GPU process may run after a refused deployment")

    monkeypatch.setattr(modal_worker, "stage_worker_bundle", no_work)
    monkeypatch.setattr(modal_worker.subprocess, "Popen", no_work)
    # The refusal crosses as the versioned envelope: ``run_job`` is the boundary Modal resolves.
    assert json.loads(modal_worker.run_job(payload)) == {
        "schema": modal_worker.REFUSAL_SCHEMA, "code": "worker_refusal",
        "message": (f"the running image's baked engine manifest is {image_b['baked_manifest_sha256']}, "
                    f"not the approved {pin_a['baked_manifest_sha256']}; refusing before any GPU work")}


def test_a_gpu_device_name_is_normalised_to_the_pin_and_none_is_a_real_value():
    assert modal_worker._normalize_gpu("NVIDIA L40S") == "L40S"
    assert modal_worker._normalize_gpu("Tesla T4") == "T4"
    assert modal_worker._normalize_gpu("NVIDIA H100 80GB HBM3") == "H100"
    # ``longest first`` so ``L40S`` never reads as ``L40``; an unknown device keeps its own name.
    assert modal_worker._normalize_gpu("NVIDIA L40") == "L40"
    assert modal_worker._normalize_gpu("Acme Magic") == "ACME MAGIC"
    # ``None`` (no device) is a real value the pin must attest, never a skipped check.
    assert modal_worker._normalize_gpu(None) is None and modal_worker._normalize_gpu("") is None


# -- DP-2: the operator ``pin`` CLI writes only under the runtime data root -------------------------


def _pin_argv(profile: str, **overrides) -> list[str]:
    """One ``cloud_tools pin`` invocation: every required field, overridable per test."""
    fields: dict[str, Any] = {
        "--profile": profile, "--image-id": "im-pinned",
        "--base-engine-revision": "6bfaacc67c2103481e5f0c84d75257cd0581d86a",
        "--recipe": "linux-x86_64-cu130", "--overlay-code-digest": _seal("overlay-h3"), "--gpu": "L40S",
        "--baked-manifest-sha256": _seal("baked"), "--object-info-sha256": _seal("oi"),
        "--usd-micros-per-second": "1000", "--setup-usd-micros": "5",
        "--storage-usd-micros": "6", "--transfer-usd-micros": "7",
    }
    fields.update(overrides)
    argv = ["pin"]
    for flag, value in fields.items():
        argv.extend([flag] if value is None else [flag, str(value)])
    return argv


def test_pin_writes_only_under_the_runtime_data_root_and_reads_back_valid(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(storage_root.DATA_ROOT_ENV, str(tmp_path))
    assert cli.main(_pin_argv("h3", **{"--json": None})) == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["profile"] == "h3" and payload["written"] is True

    document_path = tmp_path / "deployments" / "h3.json"
    assert document_path.is_file() and Path(payload["path"]) == document_path
    # The one path written is the registry document; nothing else appears under the data root.
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == [document_path]
    record = deployment_registry.select("h3", data_root=tmp_path)
    assert record["image_id"] == "im-pinned" and record["gpu"] == "L40S"
    assert record["usd_micros_per_second"] == 1000 and record["transfer_usd_micros"] == 7
    assert record["build_identity"]["overlay_code_digest"] == _seal("overlay-h3")


def test_pin_merges_a_second_build_without_dropping_the_first(tmp_path, monkeypatch):
    monkeypatch.setenv(storage_root.DATA_ROOT_ENV, str(tmp_path))
    assert cli.main(_pin_argv("h3", **{"--json": None})) == cli.EXIT_OK
    second = _seal("overlay-mozart")
    assert cli.main(_pin_argv("h3", **{"--overlay-code-digest": second, "--image-id": "im-mozart",
                                             "--usd-micros-per-second": "2000", "--json": None})) == 0
    document = deployment_registry.read_document("h3", data_root=tmp_path)
    assert len(document["deployments"]) == 2
    assert deployment_registry.select(
        "h3", build_identity=deployment_registry.build_identity(
            base_engine_revision="6bfaacc67c2103481e5f0c84d75257cd0581d86a",
            recipe="linux-x86_64-cu130", overlay_code_digest=second, gpu="L40S"),
        data_root=tmp_path)["image_id"] == "im-mozart"


@pytest.mark.parametrize("profile", ["H3", "../escape", "images/im-1", "", "x" * 65])
def test_pin_refuses_an_invalid_profile_name_and_writes_nothing(tmp_path, monkeypatch, profile, capsys):
    monkeypatch.setenv(storage_root.DATA_ROOT_ENV, str(tmp_path))
    assert cli.main(_pin_argv(profile, **{"--json": None})) == cli.EXIT_USAGE
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "invalid_profile"
    assert not (tmp_path / "deployments").exists()


def test_pin_dry_run_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(storage_root.DATA_ROOT_ENV, str(tmp_path))
    assert cli.main(_pin_argv("h3", **{"--dry-run": None, "--json": None})) == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True and payload["document"]["profile"] == "h3"
    assert not (tmp_path / "deployments").exists()


def test_pin_refuses_a_bare_digest_and_leaves_no_document(tmp_path, monkeypatch, capsys):
    """A seal that is not ``sha256:<64 hex>`` is refused, and the failed write leaves nothing."""
    monkeypatch.setenv(storage_root.DATA_ROOT_ENV, str(tmp_path))
    bare = hashlib.sha256(b"baked").hexdigest()
    assert cli.main(_pin_argv("h3", **{"--baked-manifest-sha256": bare, "--json": None})) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "invalid_pin"
    assert not (tmp_path / "deployments" / "h3.json").exists()


def test_deploy_never_auto_pins(tmp_path, monkeypatch, capsys):
    """Neither a dry-run nor a real ``deploy`` records a deployment pin."""
    monkeypatch.setenv(storage_root.DATA_ROOT_ENV, str(tmp_path))
    assert cli.main(["deploy", "--dry-run", "--json"]) == cli.EXIT_OK
    assert json.loads(capsys.readouterr().out)["dry_run"] is True
    assert not (tmp_path / "deployments").exists()

    monkeypatch.setenv("MODAL_TOKEN_ID", "tok-id")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "tok-secret")
    monkeypatch.setattr(cli, "run_deploy", lambda command, environment: 0)
    monkeypatch.setattr(cli, "_modal", lambda: object())
    monkeypatch.setattr(cli, "_client", lambda modal, credentials=None: object())
    monkeypatch.setattr(cli, "_function_report", lambda *a, **k: {"image_id": "im-deployed"})
    monkeypatch.setattr(cli, "_autoscaler_report", lambda *a, **k: {})
    monkeypatch.setattr(cli, "deployed_seals", lambda app, environment, *, client=None: {
        "baked_manifest_sha256": "sha256:" + "a" * 64, "object_info_sha256": "sha256:" + "b" * 64})
    assert cli.main(["deploy", "--json"]) == cli.EXIT_OK
    assert json.loads(capsys.readouterr().out)["image_id"] == "im-deployed"
    assert not (tmp_path / "deployments").exists()


# -- DP-2: ``status`` reports the resolved pin beside the pricing reference -------------------------


def _reference_pricing(ceiling: int | None = 660_000) -> dict[str, Any]:
    """The shape ``deployment_pricing()`` returns: priced with a ceiling, or honestly unpriced."""
    if ceiling is None:
        return {"priced": False, "conservative_ceiling_usd_micros": None,
                "conservative_ceiling_usd": None, "max_run_seconds": 600}
    return {"priced": True, "conservative_ceiling_usd_micros": ceiling,
            "conservative_ceiling_usd": round(ceiling / 1_000_000, 6), "max_run_seconds": 600}


def test_status_reports_the_resolved_pin_beside_the_reference(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(storage_root.DATA_ROOT_ENV, str(tmp_path))
    monkeypatch.setenv(PROFILE_ENV, "h3")
    assert cli.main(_pin_argv("h3", **{"--usd-micros-per-second": "1000", "--json": None})) == 0
    capsys.readouterr()  # drop the pin output

    report = cli.pin_report()
    assert report["pinned"] is True and report["profile"] == "h3"
    assert report["image_id"] == "im-pinned" and report["source"].startswith("astrid cloud_tools pin")
    assert report["surface"]["pinned_usd_micros"] == 1000 * 600 + 5 + 6 + 7
    # The reference is the pack's own price for the pinned GPU, never the machine's
    # environment-resolved profile.
    assert report["reference"] == reference_pricing.reference_summary("L40S", max_run_seconds=600)
    assert report["surface"]["reference_usd_micros"] == 542 * 600
    assert report["surface"]["effective_usd_micros"] == 1000 * 600 + 5 + 6 + 7
    assert report["surface"]["diverges"] is True and report["surface"]["source"] == report["source"]


def test_status_prices_the_reference_from_the_requested_profile_not_the_environment(tmp_path, monkeypatch):
    """R1.3: ``--profile`` alone decides the reported pin *and* its reference.

    The reference for ``--profile h3`` comes from the pack's own source priced for h3's GPU, so a
    priced profile is never reported ``unpriced`` just because ``ASTRID_MODAL_DEPLOYMENT_PROFILE``
    is unset or names another profile. Fetching it through the machine — which resolves the
    profile from the environment — is exactly the defect.
    """
    _write_profile(tmp_path, "h3", _document("h3", entries=[
        _record(identity=_identity(gpu="L40S"), image_id="im-l40s",
                baked_manifest_sha256=_seal("baked"), object_info_sha256=_seal("oi"))]))
    monkeypatch.delenv(PROFILE_ENV, raising=False)

    report = cli.pin_report("h3", data_root=tmp_path)

    assert report["pinned"] is True and report["profile"] == "h3" and report["gpu"] == "L40S"
    assert report["reference"]["priced"] is True
    assert report["reference"] == reference_pricing.reference_summary("L40S", max_run_seconds=600)
    assert report["surface"]["reference_usd_micros"] == 542 * 600
    assert "reference_missing" not in report["surface"]

    monkeypatch.setenv(PROFILE_ENV, "ghost")  # a profile the pack prices nothing for
    assert cli.pin_report("h3", data_root=tmp_path)["reference"]["priced"] is True


def test_status_reports_an_unpinned_profile_honestly(tmp_path, monkeypatch):
    monkeypatch.setenv(storage_root.DATA_ROOT_ENV, str(tmp_path))
    monkeypatch.delenv(PROFILE_ENV, raising=False)
    report = cli.pin_report(reference=_reference_pricing(660_000))
    assert report["pinned"] is False and report["profile"] is None
    assert PROFILE_ENV in report["reason"] and "reason" in report


def test_status_reports_a_profile_that_is_not_recorded(tmp_path):
    report = cli.pin_report("ghost", reference=_reference_pricing(660_000), data_root=tmp_path)
    assert report["pinned"] is False and report["profile"] == "ghost"
    assert "no deployment profile" in report["reason"]


def test_status_envelope_carries_the_pin_when_credentials_are_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(storage_root.DATA_ROOT_ENV, str(tmp_path))
    monkeypatch.setenv(PROFILE_ENV, "h3")
    assert cli.main(_pin_argv("h3", **{"--json": None})) == 0
    capsys.readouterr()

    def refuse():
        raise cli.CliRefusal("no credentials", code="credentials_missing")

    monkeypatch.setattr(cli, "_credentials", refuse)
    status = cli.main(["status", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert status == cli.EXIT_FAILED and payload["error"]["code"] == "credentials_missing"
    assert payload["pricing"] == reference_pricing.reference_summary("L40S", max_run_seconds=600)
    assert payload["pin"]["pinned"] is True and payload["pin"]["surface"]["diverges"] is True


# -- DP-2: the budget-safe approval surface enforces ``max(pinned, reference)`` --------------------


def _approval(max_usd_micros: int) -> PaidCallApproval:
    return PaidCallApproval(account_id="account", project_id="project", provider_binding="a" * 64,
                            request_sha256="b" * 64, expires_at=10_000, max_usd_micros=max_usd_micros,
                            compute_usd_micros=0, setup_usd_micros=0, storage_usd_micros=0,
                            transfer_usd_micros=0)


CARD = {"usd_micros_per_second": 1000, "setup_usd_micros": 5, "storage_usd_micros": 6,
        "transfer_usd_micros": 7}


def test_a_price_card_ceiling_is_the_pinned_seconds_plus_setup_storage_transfer():
    assert price_card_ceiling(CARD, 600) == 600_000 + 18
    with pytest.raises(ValueError, match="non-negative integer"):
        price_card_ceiling({**CARD, "setup_usd_micros": -1}, 600)
    with pytest.raises(ValueError, match="declares exactly"):
        price_card_ceiling({"usd_micros_per_second": 1}, 600)


def test_paid_call_approval_renders_pinned_beside_reference_and_flags_divergence():
    equal = _approval(10_000_000).price_surface(
        profile="h3", gpu="L40S", source="astrid cloud_tools pin --profile h3",
        pinned_price_card=CARD, reference=_reference_pricing(600_018), max_run_seconds=600)
    assert equal["diverges"] is False and equal["effective_usd_micros"] == 600_018
    assert equal["source"] == "astrid cloud_tools pin --profile h3"

    diverged = _approval(10_000_000).price_surface(
        profile="h3", gpu="L40S", source="astrid cloud_tools pin --profile h3",
        pinned_price_card=CARD, reference=_reference_pricing(660_000), max_run_seconds=600)
    assert diverged["diverges"] is True
    assert diverged["pinned_usd_micros"] == 600_018 and diverged["reference_usd_micros"] == 660_000
    assert diverged["effective_usd_micros"] == 660_000


def test_a_forged_low_pinned_price_still_trips_the_budget_cap_via_the_reference():
    """An agent that understates the pinned card cannot slip beneath the cap: the reference holds."""
    forged = {"usd_micros_per_second": 0, "setup_usd_micros": 0, "storage_usd_micros": 0,
              "transfer_usd_micros": 0}  # an agent wrote a zero price into the registry
    with pytest.raises(ValueError, match="above the approved 650000"):
        _approval(650_000).price_surface(
            profile="h3", gpu="L40S", source="forged", pinned_price_card=forged,
            reference=_reference_pricing(660_000), max_run_seconds=600)
    # The same forged card passes only because the reference itself fits the cap.
    surface = _approval(660_000).price_surface(
        profile="h3", gpu="L40S", source="forged", pinned_price_card=forged,
        reference=_reference_pricing(660_000), max_run_seconds=600)
    assert surface["pinned_usd_micros"] == 0 and surface["effective_usd_micros"] == 660_000


def test_a_profile_with_no_reference_price_fails_closed():
    """``deployment_pricing()`` with no entry for the profile/GPU refuses; the pin is never trusted alone."""
    with pytest.raises(ValueError, match="no reference price"):
        compare_pricing(profile="h3", gpu="L40S", source="s", pinned_price_card=CARD,
                        reference=_reference_pricing(None), max_run_seconds=600)
    with pytest.raises(ValueError, match="no reference price"):
        _approval(10_000_000).price_surface(
            profile="h3", gpu="L40S", source="s", pinned_price_card=CARD, reference=None,
            max_run_seconds=600)


# -- DP-2 F9/RS1.2: the reference is pack source, never the runtime-data-root card ------------------


def test_a_zeroed_registry_card_cannot_lower_the_pack_reference(tmp_path, monkeypatch, capsys):
    """RS1.2: an agent writing a zero price card under the runtime data root lowers only its own operand.

    The pin's card reads back zero — the forged-price attack F9 names — and the machine's reference,
    the pack's own table for that GPU, is unchanged, so the enforced ceiling stays the reference.
    """
    monkeypatch.setenv(storage_root.DATA_ROOT_ENV, str(tmp_path))
    monkeypatch.setenv(PROFILE_ENV, "h3")
    zeroed = {"--usd-micros-per-second": "0", "--setup-usd-micros": "0",
              "--storage-usd-micros": "0", "--transfer-usd-micros": "0", "--json": None}
    assert cli.main(_pin_argv("h3", **zeroed)) == cli.EXIT_OK
    capsys.readouterr()

    module = _machine_module("cloud_tools_machine_reference_under_test")
    pinned = deployment_registry.active()
    assert pinned["image_id"] == "im-pinned" and pinned["gpu"] == "L40S"
    # The agent-written card is the pin's own operand, and it bounds nothing.
    assert module.conservative_ceiling(pinned) == 0
    # The reference is the pack's table for the same GPU: pack source, which the data root cannot write.
    card = reference_pricing.PRICE_CARDS["L40S"]
    ceiling = price_card_ceiling(card, reference_pricing.MAX_RUN_SECONDS)
    reference = module.deployment_pricing(pinned)
    assert reference == {"priced": True, "conservative_ceiling_usd_micros": ceiling,
                         "conservative_ceiling_usd": round(ceiling / 1_000_000, 6),
                         "max_run_seconds": reference_pricing.MAX_RUN_SECONDS}
    assert ceiling > 0

    surface = compare_pricing(
        profile="h3", gpu=pinned["gpu"], source="forged",
        pinned_price_card={name: pinned[name] for name in PRICE_CARD_FIELDS},
        reference=reference, max_run_seconds=pinned["max_run_seconds"]).as_dict()
    assert surface["pinned_usd_micros"] == 0 and surface["diverges"] is True
    assert surface["reference_usd_micros"] == surface["effective_usd_micros"] == ceiling

    # The CLI reports the same enforced ceiling for the pinned profile, and no card edit moves it.
    cli._machine.cache_clear()
    try:
        report = cli.pin_report("h3", data_root=tmp_path)
    finally:
        cli._machine.cache_clear()
    assert report["reference"] == reference
    assert report["price_card"] == dict.fromkeys(PRICE_CARD_FIELDS, 0)
    assert report["surface"]["pinned_usd_micros"] == 0
    assert report["surface"]["reference_usd_micros"] == ceiling
    assert report["surface"]["effective_usd_micros"] == ceiling
    assert report["surface"]["diverges"] is True

    assert cli.main(_pin_argv("h3", **{"--usd-micros-per-second": "999999", "--json": None})) == cli.EXIT_OK
    capsys.readouterr()
    assert module.deployment_pricing(deployment_registry.active()) == reference
