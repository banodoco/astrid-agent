"""133/M9: the build-time ``/object_info`` projection sealed into the Modal image.

Offline: no GPU, no ComfyUI boot, no network.  The tests pin the four
guarantees M9 promises: the projection is normalized and stable, its digest is
sealed into both the manifest and the build commitment, model-filename parity is
``live == sealed + inventory``, and a CPU import failure is a structured,
fail-closed refusal.

133/R1.1b: the seal a build commitment binds is the *selected deployment's*,
read from its own image manifest and handed off by the machine that resolved
it.  A submitting host has no ``/astrid-baked`` to speak for the deployment,
so the last test drives the ordinary H3 proposal and the paid request on such
a host against two deployments that differ only in what they sealed.
"""

import json
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.generation import baked_object_info
from astrid.core.generation.baked_object_info import (
    BakedManifestError,
    MANIFEST_NAME,
    MODEL_DROPDOWN_INPUTS,
    OBJECT_INFO_NAME,
    PLACEHOLDER,
    SCHEMA,
    bind_object_info,
    cpu_import_failed,
    is_seal,
    normalize_object_info,
    object_info_sha256,
    parity_holds,
    read_baked_manifest,
    read_sealed_object_info,
    sealed_object_info_sha256,
    write_baked_manifest,
)
from astrid.packs.cloud_tools import modal_worker
from astrid.packs.h3_av.shared import stages
from tests.packs.cloud_tools.test_modal_worker import (  # noqa: E402
    _baked_dir,
    graph_report,
    stub,  # noqa: F401, F811 - fixture: the deployment the pin names
)
from tests.packs.cloud_tools.test_submit import (  # noqa: E402
    pin,  # noqa: F401, F811 - fixture: the modal price card
    setup,  # noqa: F401, F811 - fixture: an admitted attempt with a current approval
)
from tests.packs.h3_av.test_rs1_custody import (
    admitted_build,  # noqa: E402, F401 - fixture: an honest H3 build
)

SEAL = "sha256:" + "ab" * 32


def _object_info(**dropdowns):
    """A minimal object_info: one loader class whose inputs may hold filenames."""
    required = {name: [[value], {"tooltip": name}] for name, value in dropdowns.items()}
    required["steps"] = [20, {"min": 1, "max": 100}]
    return {"CheckpointLoaderSimple": {"input": {"required": required},
                                       "output": ["MODEL"], "output_name": ["MODEL"]}}


def test_normalize_collapses_loader_filenames_and_records_provenance():
    objects = _object_info(ckpt_name="sd_xl.safetensors", lora_name="detail.safetensors")

    normalized, provenance = normalize_object_info(objects)

    required = normalized["CheckpointLoaderSimple"]["input"]["required"]
    assert required["ckpt_name"] == [[PLACEHOLDER], {"tooltip": "ckpt_name"}]
    assert required["lora_name"] == [[PLACEHOLDER], {"tooltip": "lora_name"}]
    # A non-dropdown input keeps its value verbatim.
    assert required["steps"] == [20, {"min": 1, "max": 100}]
    assert provenance == {"CheckpointLoaderSimple": 2}
    # The caller's mapping is untouched.
    assert objects["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"][0] == ["sd_xl.safetensors"]


def test_only_declared_dropdown_inputs_are_normalized():
    objects = _object_info(ckpt_name="a.safetensors", sampler_name="euler")

    normalized, _ = normalize_object_info(objects)

    required = normalized["CheckpointLoaderSimple"]["input"]["required"]
    assert required["ckpt_name"][0] == [PLACEHOLDER]
    # `sampler_name` is not a model filename: it is left exactly as built.
    assert required["sampler_name"][0] == ["euler"]
    assert "sampler_name" not in MODEL_DROPDOWN_INPUTS


def test_seal_is_stable_and_changes_with_the_projection():
    first = object_info_sha256(_object_info(ckpt_name="a.safetensors"))
    again = object_info_sha256(_object_info(ckpt_name="a.safetensors"))
    # Loader filenames are collapsed, so two builds of the same graph seal equal.
    collapsed = object_info_sha256(_object_info(ckpt_name="b.safetensors"))
    # A structural change moves the seal.
    grown = _object_info(ckpt_name="a.safetensors")
    grown["EmptyLatentImage"] = {"input": {"required": {"width": [608, {}]}}, "output": ["LATENT"]}
    other = object_info_sha256(grown)

    assert first == again == collapsed
    assert first != other
    assert first.startswith("sha256:") and len(first) == len("sha256:") + 64


def test_manifest_round_trips_and_refuses_tampering(tmp_path: Path):
    write_baked_manifest(tmp_path / MANIFEST_NAME, object_info_sha256=SEAL,
                         provenance={"CheckpointLoaderSimple": 1}, required_nodes=["H3MotionContext"])

    manifest = read_baked_manifest(tmp_path / MANIFEST_NAME)
    assert manifest["schema"] == SCHEMA
    assert manifest["object_info_sha256"] == SEAL
    assert manifest["object_info_path"] == OBJECT_INFO_NAME
    assert manifest["provenance"] == {"CheckpointLoaderSimple": 1}

    (tmp_path / MANIFEST_NAME).write_text(json.dumps({"schema": SCHEMA, "object_info_path": OBJECT_INFO_NAME,
                                                      "object_info_sha256": "sha256:nothex"}))
    with pytest.raises(BakedManifestError):
        read_baked_manifest(tmp_path / MANIFEST_NAME)


def test_missing_manifest_is_refused(tmp_path: Path):
    with pytest.raises(BakedManifestError):
        read_baked_manifest(tmp_path / "absent.json")


def test_read_sealed_object_info_verifies_projection_against_its_seal(tmp_path: Path):
    objects = _object_info(ckpt_name="sd_xl.safetensors")
    (tmp_path / OBJECT_INFO_NAME).write_text(json.dumps(objects))
    write_baked_manifest(tmp_path / MANIFEST_NAME, object_info_sha256=object_info_sha256(objects))

    _, projection = read_sealed_object_info(tmp_path)
    assert "CheckpointLoaderSimple" in projection

    # A structurally tampered projection no longer matches the manifest seal.
    tampered = _object_info(ckpt_name="sd_xl.safetensors")
    tampered["CheckpointLoaderSimple"]["input"]["required"]["steps"] = [30, {"min": 1, "max": 100}]
    (tmp_path / OBJECT_INFO_NAME).write_text(json.dumps(tampered))
    with pytest.raises(BakedManifestError):
        read_sealed_object_info(tmp_path)


def test_parity_is_live_equals_sealed_plus_inventory():
    sealed = _object_info(ckpt_name="ignored.safetensors")
    live = _object_info(ckpt_name="ignored.safetensors")
    # `live` saw the Volume: it adds the loader filenames the build could not.
    live["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"] = [["sd_xl.safetensors", "extra.safetensors"]]

    assert parity_holds(live=live, sealed=sealed, inventory=["sd_xl.safetensors", "extra.safetensors"])
    # A live filename absent from the inventory is drift.
    assert not parity_holds(live=live, sealed=sealed, inventory=["sd_xl.safetensors"])
    # A sealed input that vanished from the live read is drift too.
    missing = {"CheckpointLoaderSimple": {"input": {"required": {"steps": [20, {}]}}}}
    assert not parity_holds(live=missing, sealed=sealed, inventory=[])


def test_cpu_import_failure_is_a_structured_fail_closed_refusal():
    refusal = cpu_import_failed(node="H3MotionContext", pack="comfyui-h3",
                                error_class="ModuleNotFoundError",
                                then_argv=["astrid", "packs", "install", "comfyui-h3"])

    assert refusal["reason"] == "cpu_import_failed"
    assert refusal["node"] == "H3MotionContext"
    assert refusal["fixes"] == [{"kind": "human",
                                 "then_argv": ["astrid", "packs", "install", "comfyui-h3"]}]
    with pytest.raises(BakedManifestError):
        cpu_import_failed(node="", pack="p", error_class="E", then_argv=["x"])
    with pytest.raises(BakedManifestError):
        cpu_import_failed(node="n", pack="p", error_class="E", then_argv=[])


def test_binding_the_seal_changes_the_commitment_digest():
    """A rebuilt image cannot reuse a prior approval: a new seal moves the digest."""
    proposal = {"version": 1, "namespace": "h3_av.build.v1", "digest": "sha256:" + "11" * 32,
                "output_roles": ["vibecomfy_run:0"]}

    bound_a = bind_object_info(proposal, object_info_sha256=SEAL)
    bound_b = bind_object_info(proposal, object_info_sha256="sha256:" + "cd" * 32)

    assert bound_a["digest"] != bound_b["digest"]
    assert bound_a["object_info_sha256"] == SEAL
    assert bound_a["namespace"] == proposal["namespace"]
    assert bound_a["output_roles"] == proposal["output_roles"]
    # Same seal, same proposal -> same digest (deterministic).
    assert bind_object_info(proposal, object_info_sha256=SEAL)["digest"] == bound_a["digest"]
    with pytest.raises(BakedManifestError):
        bind_object_info(proposal, object_info_sha256="nope")


def test_binding_the_seal_survives_the_frozen_authority_and_moves_the_digest():
    """R1.1: the production freeze/validate path keeps the seal, so a rebuilt image cannot reuse approval."""
    from astrid.core.execution.build_commitment import (
        freeze_proposal_authority,
        retain_context,
        validate_proposal,
    )

    proposal = {"version": 1, "namespace": "h3_av.build.v1", "digest": "sha256:" + "11" * 32,
                "output_roles": ["vibecomfy_run:0"]}
    other = "sha256:" + "cd" * 32
    auth_a = freeze_proposal_authority(None, bind_object_info(proposal, object_info_sha256=SEAL))
    auth_b = freeze_proposal_authority(None, bind_object_info(proposal, object_info_sha256=other))

    assert auth_a["build_commitment"]["object_info_sha256"] == SEAL
    assert validate_proposal(auth_a["build_commitment"])["object_info_sha256"] == SEAL
    ctx_a = retain_context(auth_a, task_id="t", attempt_id="a")
    ctx_b = retain_context(auth_b, task_id="t", attempt_id="a")
    assert ctx_a is not None and ctx_b is not None
    assert ctx_a.digest != ctx_b.digest


def test_the_sealed_digest_is_read_from_the_baked_dir(tmp_path, monkeypatch):
    write_baked_manifest(tmp_path / MANIFEST_NAME, object_info_sha256=SEAL)
    assert sealed_object_info_sha256(tmp_path) == SEAL
    assert sealed_object_info_sha256(tmp_path / "absent") is None
    # With no directory named, ``BAKED_DIR`` is resolved as of the call: whatever host this is.
    absent = tmp_path / "no-astrid-baked"
    monkeypatch.setattr(baked_object_info, "BAKED_DIR", absent)
    assert sealed_object_info_sha256() is None
    monkeypatch.setattr(baked_object_info, "BAKED_DIR", tmp_path)
    assert sealed_object_info_sha256() == SEAL


def test_a_deployment_seal_is_handed_off_only_while_a_machine_scope_is_in_force(tmp_path):
    """A handed-off deployment seal outranks anything on disk, and never outlives the scope that set it."""
    write_baked_manifest(tmp_path / MANIFEST_NAME, object_info_sha256="sha256:" + "cd" * 32)
    assert baked_object_info.deployment_seal() is None
    with baked_object_info.deployment_seal_handoff(SEAL):
        assert baked_object_info.deployment_seal() == SEAL
        assert sealed_object_info_sha256(tmp_path) == SEAL
    assert baked_object_info.deployment_seal() is None
    # Outside the handoff, the local manifest is read as before.
    assert sealed_object_info_sha256(tmp_path) == "sha256:" + "cd" * 32
    with pytest.raises(BakedManifestError):
        with baked_object_info.deployment_seal_handoff("nope"):
            pass
    assert baked_object_info.deployment_seal() is None


# Two otherwise identical deployments: the same pin, image and worker. Only what each image
# build sealed into ``/astrid-baked`` differs, and only structurally (loader filenames collapse).
FIRST_PROJECTION = _object_info(ckpt_name="model-a.safetensors")
SECOND_PROJECTION = {**_object_info(ckpt_name="model-a.safetensors"),
                     "KSampler": {"input": {"required": {"steps": [20, {"min": 1, "max": 100}]}},
                                  "output": ["LATENT"]}}
METADATA = {"model": "h3", "mode": None, "code_approvals": []}


def _admit(state, policy, seal, *, task="t", attempt="a"):
    """The host's admitted H3 authority for the selected deployment, and the request an operator approves.

    ``seal`` is what the selected deployment reported; ``None`` is a host that knows of no
    deployment.  The proposal is the ordinary H3 one, computed where a submission computes it: on
    the submitting host, bound to whatever seal a machine handed off.
    """
    from astrid.core.execution.build_commitment import freeze_proposal_authority, retain_context
    from astrid.core.generation.placement import paid_request_sha256

    with nullcontext() if seal is None else baked_object_info.deployment_seal_handoff(seal):
        proposal = stages.build_commitment_proposal(state)
    authority = freeze_proposal_authority(None, proposal)
    context = retain_context(authority, task_id=task, attempt_id=attempt).for_role("vibecomfy_run:0")
    files = {"python": "a" * 64, "companion": "b" * 64, "source": "c" * 64}
    request = paid_request_sha256(policy=policy, metadata=METADATA, files=files, execution={},
                                  build_commitment=authority["build_commitment"])
    return SimpleNamespace(proposal=proposal, authority=authority, context=context, request=request, files=files)


def test_the_selected_deployment_seal_binds_the_h3_proposal_and_the_paid_request(
        admitted_build, setup, stub, tmp_path, monkeypatch):  # noqa: F811 - fixtures imported above
    """R1.1b: on a submitting host without ``/astrid-baked``, the H3 build commitment binds the seal of the
    deployment it will pay for, so the paid request does too, and an approval for another image is refused."""
    from astrid.core.execution.host_errors import HostError
    from astrid.core.execution.machine_host import _check_paid_job
    from astrid.packs.h3_av.shared.custody_payload import build_payload, payload_digest

    _, state = admitted_build
    s = setup
    # The submitting host: no baked directory of its own, as on any host that submits to Modal.
    monkeypatch.setattr(baked_object_info, "BAKED_DIR", tmp_path / "submit-host" / "astrid-baked")
    assert not Path(baked_object_info.BAKED_DIR).exists()
    deployed = [_baked_dir(tmp_path / "deployment-a", FIRST_PROJECTION),
                _baked_dir(tmp_path / "deployment-b", SECOND_PROJECTION)]
    # What each deployment's own CPU preflight reports, read from the manifest its image build sealed.
    seals = [modal_worker.report_seal(modal_worker.check_report(b"", baked_dir=image)) for image in deployed]
    assert seals[0] != seals[1] and all(is_seal(seal) for seal in seals)

    bound = [_admit(state, s.policy, seal) for seal in seals]
    unbound = _admit(state, s.policy, None)

    # 1. The deployment's actual seal is folded into the ordinary H3 proposal, so it reaches the
    #    frozen build commitment and therefore the paid request.
    for admitted, seal in zip(bound, seals):
        assert admitted.proposal["object_info_sha256"] == seal
        assert admitted.authority["build_commitment"]["object_info_sha256"] == seal
    assert bound[0].request != bound[1].request
    assert {admitted.request for admitted in bound}.isdisjoint({unbound.request})
    assert len({admitted.proposal["digest"] for admitted in (*bound, unbound)}) == 3
    # Nothing else about the two builds differs: same namespace, same output roles.
    assert {admitted.proposal["namespace"] for admitted in (*bound, unbound)} == {"h3_av.build.v1"}
    assert {tuple(admitted.proposal["output_roles"]) for admitted in (*bound, unbound)} == {("vibecomfy_run:0",)}
    assert all(admitted.context["expected_digest"] == admitted.proposal["digest"] for admitted in bound)

    # 2. The operator approved deployment A. The deployment is then rebuilt with another sealed
    #    projection, so the run's admitted authority binds B's seal. The host's own paid admission
    #    refuses the old approval before the machine is ever asked to submit: nothing is spawned.
    old = s.approver.issue(provider_binding=s.attempt.provider_binding, request_sha256=bound[0].request)
    rebuilt = replace(s.job, policy={**s.policy, "approval_ref": old},
                      inputs={"build_execution_context": bound[1].context}, input_identity=bound[1].files)
    task = {"spec": {"authority_context": bound[1].authority}}
    with pytest.raises(HostError, match="approved build or inputs"):
        _check_paid_job(rebuilt, task, METADATA)
    assert stub.calls == [] and stub.maps == []
    # The approval for the deployment that is actually selected is the one admission accepts.
    current = s.approver.issue(provider_binding=s.attempt.provider_binding, request_sha256=bound[1].request)
    _check_paid_job(replace(rebuilt, policy={**s.policy, "approval_ref": current}), task, METADATA)
    assert stub.calls == [] and stub.maps == []

    # 3. The seal is REQUIRED. A deployment whose preflight reports none is refused by the machine
    #    before the paid boundary is crossed, so no GPU call is ever spawned.
    shippable = replace(s.job, inputs={"build_execution_context": bound[1].context}, input_identity={})
    stub.state = "succeeded"
    stub.result = json.dumps(graph_report()).encode("utf-8")  # a deployment that reports no seal

    def boundary():
        raise AssertionError("the paid boundary must not be crossed without the deployment's seal")

    with pytest.raises(s.pin.SealUnavailableError, match="reported no sealed projection digest"):
        s.host.submit(shippable, cancelled=lambda: False, before_paid_call=boundary)
    assert stub.maps == ["fu-check"]  # the CPU preflight ran to read the seal; no GPU was spawned
    # A deployment that reports its seal crosses the boundary with that seal handed off: an H3
    # build commitment proposed or checked there binds the deployment's seal, not this host's disk.
    stub.result = json.dumps({**graph_report(), "object_info_sha256": seals[1]}).encode("utf-8")
    seen = []
    assert s.host.submit(shippable, cancelled=lambda: False,
                         before_paid_call=lambda: seen.append(baked_object_info.deployment_seal())) == "fc-1"
    # Each submission runs its own CPU preflight: the refused one, then this one, then the GPU call.
    assert seen == [seals[1]] and stub.maps == ["fu-check", "fu-check", "fu-job"]
    assert baked_object_info.deployment_seal() is None  # the handoff never outlives the attempt

    # 4. A genuinely local job is unchanged. With no deployment handed off and no baked directory,
    #    the proposal binds no seal and keeps the shape it had before M9.
    assert unbound.proposal == {
        "version": 1, "namespace": "h3_av.build.v1",
        "digest": payload_digest(build_payload(state, stages._load_compilation(state["preparation"]))),
        "output_roles": ["vibecomfy_run:0"]}
    # A local baked image still binds its own manifest, as before ...
    local = _baked_dir(tmp_path / "submit-host" / "astrid-baked", SECOND_PROJECTION)
    local_seal = read_baked_manifest(local / MANIFEST_NAME)["object_info_sha256"]
    assert local_seal == seals[1]
    assert _admit(state, s.policy, None).proposal["object_info_sha256"] == local_seal
    # ... but it never speaks for a selected deployment: the handed-off seal outranks it.
    assert _admit(state, s.policy, seals[0]).request == bound[0].request
    assert sealed_object_info_sha256() == local_seal
