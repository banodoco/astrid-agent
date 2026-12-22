"""Lossless workflow facade and prepared-client delegation."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from astrid.packs.runpod.prepared_task import PreparedRunPodTaskClient
from astrid.sdk.generation import GenerationFacade, GenerationInputError
from astrid.sdk.results import InvocationResult
from tests.core.generation.test_placement_refused import OfflineApprover
from tests.core.generation.test_runpod_engine_selection import NoPodClient, burst_pack  # noqa: F401

RUNPOD = {
    "target": {"kind": "runpod", "pod_id": "original-pod", "provider_account_ref": "account",
               "storage": {"network_volume_id": "volume"}},
    "remote_activation_required": True,
}


def result(ok=True):
    return InvocationResult("vibecomfy.run", "executor", "command", ok,
                            kernel_run_id="run-1", kernel_task_id="task-1")


@pytest.mark.parametrize("ok,wait,dry_run,resume", [
    (True, True, False, False), (False, True, False, False),
    (True, False, False, False), (True, True, True, False),
    (True, True, False, True),
])
def test_exact_domain_and_controls_use_supplied_client_once(tmp_path, ok, wait, dry_run, resume):
    expected = result(ok)
    client = SimpleNamespace(invoke_result=Mock(return_value=expected))
    domain = {
        "workflow": "", "python": {"object_id": "py", "digest": "sha256:" + "a" * 64,
                                     "filename": "workflow.py", "required": True},
        "companion": {"object_id": "pair", "filename": "workflow.vibe.json"},
        "source": {"object_id": "source", "filename": "source.json"},
        "source_video": "", "source_video_node": "", "source_video_widget": "video",
        "managed_assets": {"object_id": "assets", "filename": "managed-assets.zip"},
        "workflow_inputs": ' { "prompt" : "exact\\ntext", "seed": 0 } ',
        "comfy_url": "", "comfy_output_dir": "",
        "generation_intent": {"version": 1, "metadata": {"exact": [1, False]}},
    }
    controls = dict(
        out=tmp_path / "out", project="project", execution_request=RUNPOD,
        idempotency_context={"operation": "same"}, idempotency_key="same-key",
        recovery_path=tmp_path / "receipt", resume=resume, wait=wait,
        read_managed_outputs=False, timeout_seconds=17.5, poll_seconds=0.25,
        project_root=tmp_path, extra_pack_roots=("pack",), banodoco_config={"a": 1},
        active_theme="theme", include_missing_roots=True, brief=tmp_path / "brief",
        dry_run=dry_run, check_binaries=True, python_exec="python", verbose=True,
        argv=("literal",),
    )
    returned = GenerationFacade().workflow(client=client, **domain, **controls)
    assert returned is expected
    client.invoke_result.assert_called_once_with(
        "vibecomfy.run", kind="executor", client=client, inputs=domain, **controls,
    )
    actual = client.invoke_result.call_args.kwargs
    assert actual["execution_request"] is RUNPOD
    assert actual["inputs"]["python"] is domain["python"]
    assert actual["inputs"]["generation_intent"] is domain["generation_intent"]
    assert "placement" not in actual["inputs"]


def test_omitted_domain_fields_add_no_creative_defaults():
    client = SimpleNamespace(invoke_result=Mock(return_value=result()))
    GenerationFacade().workflow(client=client, project="project", workflow_inputs="")
    args = client.invoke_result.call_args.kwargs
    assert args["inputs"] == {"workflow_inputs": ""}
    assert args["wait"] is True
    assert args["read_managed_outputs"] is True
    assert args["timeout_seconds"] == 3600.0


def test_paid_preview_binds_exact_files_and_checks_account_before_import(burst_pack, tmp_path, monkeypatch):  # noqa: F811
    from astrid.sdk.exceptions import CapabilityValidationError

    manifest = burst_pack / "extensions/generation.machine/burst.yaml"
    manifest.write_text(manifest.read_text().replace("paid: false", "paid: true"))
    host = OfflineApprover(tmp_path, monkeypatch)
    imports = Mock(wraps=NoPodClient().media.import_file)
    client = SimpleNamespace(media=SimpleNamespace(import_file=imports),
                             invoke_result=Mock(return_value=result()))
    facade = GenerationFacade()
    options = dict(entry="z-image", prompt="a boat", seed=41, project="project", client=client, wait=False)
    target = facade.image(placement="burst", **options, dry_run=True)["target"]
    assert target["paid"] and target["lifecycle"] == "per_call"
    binding = target["provider_binding"]

    def issue(**changes):
        return host.issue(provider_binding=binding, request_sha256=target["request_sha256"], **changes)

    reference = issue()
    placement = {"kind": "burst", "approval_ref": reference}
    for bad in (None, "0" * 64, issue(max_usd_micros=99), issue(expires_at=host.now)):
        with pytest.raises(GenerationInputError):
            facade.image(placement={**placement, "approval_ref": bad}, **options)
    host.write(f"{binding}.account.json", {"account_id": "another-account"})
    with pytest.raises(GenerationInputError, match="provider account"):
        facade.image(placement=placement, **options)
    host.write(f"{binding}.account.json", {"account_id": "account"})
    with pytest.raises(CapabilityValidationError, match="approved project"):
        facade.image(placement=placement, **{**options, "project": "another"})
    with pytest.raises(CapabilityValidationError, match="build or inputs"):
        facade.image(placement=placement, **{**options, "seed": 42})

    def change_account(ref):
        host.write(f"{binding}.account.json", {"account_id": "changed-during-preparation"})
        return SimpleNamespace(ok=True, data={"project_id": "project"})

    client.projects = SimpleNamespace(show=change_account)
    with pytest.raises(CapabilityValidationError, match="provider account"):
        facade.image(placement=placement, **options)
    host.write(f"{binding}.account.json", {"account_id": "account"})
    client.projects.show = lambda ref: SimpleNamespace(ok=True, data=SimpleNamespace(project_id="project"))
    original = manifest.read_text()
    manifest.write_text(original.replace("Run one call", "Different source"))
    with pytest.raises(GenerationInputError, match="machine or pack pin"):
        facade.image(placement=placement, **options)
    imports.assert_not_called()
    client.invoke_result.assert_not_called()

    manifest.write_text(original)
    facade.image(placement=placement, **{**options, "project": "project-slug"})
    assert imports.call_count == 4
    client.invoke_result.assert_called_once()
    call = client.invoke_result.call_args
    assert call.args == ("vibecomfy.run",)
    assert call.kwargs["project"] == "project"
    assert call.kwargs["idempotency_key"] == f"machine-call-{reference}"
    policy = json.loads(call.kwargs["inputs"]["placement_policy"])
    assert policy["approval_ref"] == reference and policy["pack_digest"] == target["pack_digest"]
    assert "account_id" not in policy and "max_usd_micros" not in policy


def test_paid_prepared_workflow_cannot_supply_its_own_authority(tmp_path, monkeypatch):
    from astrid.sdk.exceptions import CapabilityValidationError

    OfflineApprover(tmp_path, monkeypatch)
    client = SimpleNamespace(invoke_result=Mock())
    forged = {"kind": "burst", "lifecycle": "per_call", "paid": True, "approval_ref": "a" * 64}
    with pytest.raises(CapabilityValidationError, match="approved paid execution"):
        GenerationFacade().workflow(client=client, project="project", placement_policy=forged,
                                    idempotency_context={"approval": {"max_usd_micros": 100}})
    client.invoke_result.assert_not_called()


def test_without_client_uses_public_invoke_result(monkeypatch):
    import astrid.sdk as sdk
    expected = result()
    invoke_result = Mock(return_value=expected)
    monkeypatch.setattr(sdk, "invoke_result", invoke_result)
    monkeypatch.setattr(GenerationFacade, "_invoke", Mock(side_effect=AssertionError("private bypass")))
    assert GenerationFacade().workflow(workflow="ui.json", project="project") is expected
    invoke_result.assert_called_once()
    assert invoke_result.call_args.kwargs["inputs"] == {"workflow": "ui.json"}


def test_real_prepared_wrapper_keeps_two_phase_single_task_semantics(tmp_path):
    final = result()
    underlying = SimpleNamespace(invoke_result=Mock(side_effect=[result(), final]))
    def show(task_id):
        assert task_id == "task-1"
        return {"task_id": task_id, "run_id": "run-1", "capability_id": "vibecomfy.run",
                "state": "queued" if underlying.invoke_result.call_count == 1 else "succeeded",
                "execution_binding": {"effective_target": RUNPOD["target"]}}
    underlying.tasks = SimpleNamespace(show=show)
    runtime = SimpleNamespace(ensure_for_task=Mock(), retire_after_task=Mock())
    prepared = PreparedRunPodTaskClient(underlying, runtime)
    wrapper_invoke = Mock(wraps=prepared.invoke_result)
    prepared.invoke_result = wrapper_invoke
    domain = {"python": {"object_id": "py", "filename": "workflow.py"},
              "workflow_inputs": '{"seed":0}'}
    actual = GenerationFacade().workflow(
        client=prepared, project="project", execution_request=RUNPOD,
        recovery_path=tmp_path / "ordinary-receipt", **domain,
    )
    assert actual is final
    wrapper_invoke.assert_called_once()
    assert underlying.invoke_result.call_count == 2
    first, second = underlying.invoke_result.call_args_list
    assert first.kwargs["wait"] is False
    assert second.kwargs["wait"] is True and second.kwargs["resume"] is True
    assert first.kwargs["inputs"] == second.kwargs["inputs"] == domain
    runtime.ensure_for_task.assert_called_once()
    runtime.retire_after_task.assert_called_once()


@pytest.mark.parametrize("unknown", ["prompt", "model", "rerun", "readiness_profile_path", "endpoint_checkout"])
def test_unknown_or_host_owned_inputs_are_not_accepted(unknown):
    with pytest.raises(TypeError):
        GenerationFacade().workflow(**{unknown: "value"})


def test_target_workflow_does_not_read_preferences_or_forward_job_controls(monkeypatch, tmp_path):
    from contextlib import contextmanager
    import astrid.core.generation.entries as entries
    import astrid.core.generation.availability as availability
    import astrid.sdk.generation as generation

    path = tmp_path / 'workflow.json'
    path.write_text('{}')
    @contextmanager
    def snapshot(path):
        yield path
    monkeypatch.setattr(generation, '_snapshot_generation_workflow', snapshot)
    monkeypatch.setattr(availability, 'require_bundled_workflow_available', lambda *a, **k: None)
    monkeypatch.setattr(entries, 'resolve_workflow_inputs', lambda *a, **k: (
        {'id': 'workflow', 'kind': 'image', 'mode': 't2i'}, {}))
    monkeypatch.setattr(generation, '_load_model_registry', lambda **kwargs: {})
    calls = []
    monkeypatch.setattr(GenerationFacade, '_generate_on_target', lambda self, **kwargs: calls.append(kwargs))
    monkeypatch.setattr(generation, '_runpod_preferences',
                        lambda *a, **k: pytest.fail('generate read saved machine preferences'))
    placement = {'kind': 'runpod'}
    GenerationFacade().workflow(workflow=path, placement=placement, dry_run=True)
    assert calls[0]['placement'] == placement
    assert 'datacenter' not in calls[0] and 'offer_digest' not in calls[0]


@pytest.mark.parametrize('field', [
    'max_usd', 'deadline', 'max_hourly_usd', 'offer_digest', 'preparation_seconds',
    'execution_seconds', 'idle_seconds', 'capacity_timeout_seconds', 'wait_for_capacity',
    'gpu', 'gpu_types', 'datacenter',
])
def test_workflow_rejects_removed_job_selection_controls(field):
    with pytest.raises(TypeError):
        GenerationFacade().workflow(**{field: 'removed'})


@pytest.fixture
def no_generation_preparation(monkeypatch):
    import astrid.sdk as sdk
    monkeypatch.setattr(sdk, '_load_model_registry',
                        lambda **kwargs: pytest.fail('rejected controls reached model discovery'))
    monkeypatch.setattr(GenerationFacade, '_invoke',
                        lambda *a, **k: pytest.fail('rejected controls reached admission'))


@pytest.mark.parametrize('method', ['image', 'video', 'audio'])
@pytest.mark.parametrize('field', [
    'consent', 'max_usd', 'deadline', 'max_hourly_usd', 'offer_digest',
    'preparation_seconds', 'execution_seconds', 'idle_seconds',
    'capacity_timeout_seconds', 'wait_for_capacity', 'gpu', 'gpu_types', 'datacenter',
])
def test_media_generate_rejects_removed_paid_and_job_selection_controls(method, field, no_generation_preparation):
    with pytest.raises(GenerationInputError, match='astrid machines claim'):
        getattr(GenerationFacade(), method)(**{field: 'removed'})


@pytest.mark.parametrize('method', ['workflow', 'image', 'video', 'audio'])
@pytest.mark.parametrize('field', ['datacenter', 'gpu_types', 'max_usd', 'offer_digest'])
def test_generate_rejects_removed_controls_nested_in_inputs(method, field, no_generation_preparation):
    with pytest.raises(GenerationInputError, match='astrid machines claim'):
        getattr(GenerationFacade(), method)(inputs={field: 'removed'})


@pytest.mark.parametrize('method', ['workflow', 'image', 'video', 'audio'])
def test_generate_rejects_paid_consent(method, no_generation_preparation):
    with pytest.raises(GenerationInputError, match='astrid machines claim'):
        getattr(GenerationFacade(), method)(consent=('paid',))


def test_claimed_machine_policy_has_no_paid_controls_or_preferences(monkeypatch):
    import astrid.sdk.generation as generation
    monkeypatch.setattr(generation, '_runpod_preferences',
                        lambda *a, **k: pytest.fail('job read claim preferences'))
    assert generation._runpod_placement_policy(engine='comfyui', machine='pod-a') == {
        'kind': 'runpod', 'engine': 'comfyui', 'machine': 'pod-a',
    }


PER_CALL = {"kind": "burst", "lifecycle": "per_call", "paid": False}
TARGET = {"target": {"kind": "default"}}
KEEP_WARM = {**TARGET, "lifecycle": {"mode": "keep_warm", "idle_timeout_seconds": 60}}


@pytest.mark.parametrize("lifecycle", [
    {"mode": "keep_warm"}, {"mode": "keep_warm", "idle_timeout_seconds": 60},
    {"mode": "leave_running"}, {"mode": "reuse_or_start_owned"},
])
def test_prepared_workflow_refuses_a_lease_for_a_per_call_machine_before_invocation(lifecycle):
    from astrid.sdk.exceptions import CapabilityValidationError

    client = SimpleNamespace(invoke_result=Mock())
    with pytest.raises(CapabilityValidationError, match="per-call machines refuse"):
        GenerationFacade().workflow(client=client, project="project", placement_policy=PER_CALL,
                                    execution_request={**TARGET, "lifecycle": lifecycle})
    client.invoke_result.assert_not_called()


@pytest.mark.parametrize("policy", [
    None,
    {"kind": "local", "device": None, "idle_timeout_s": 30},
    {"kind": "runpod", "engine": "comfyui"},
    {"kind": "rented", "lifecycle": "retained", "paid": False},
    PER_CALL,
])
def test_prepared_workflow_keeps_valid_lease_and_lifecycle_controls(policy):
    client = SimpleNamespace(invoke_result=Mock(return_value=result()))
    request = KEEP_WARM if policy is not PER_CALL else {**TARGET, "lifecycle": {"mode": "terminate"}}
    GenerationFacade().workflow(client=client, project="project", placement_policy=policy,
                                execution_request=request)
    kwargs = client.invoke_result.call_args.kwargs
    assert kwargs["execution_request"] is request
    assert kwargs["inputs"].get("placement_policy") == (
        json.dumps(policy, sort_keys=True, separators=(',', ':')) if policy is not None else None)


def test_kernel_invoke_refuses_a_per_call_lease_before_task_admission():
    from astrid.sdk import invocation
    from astrid.sdk.exceptions import CapabilityValidationError

    capability = SimpleNamespace(id="vibecomfy.run", capability_type="executor", native_kind="built_in", inputs=())
    create = Mock(side_effect=AssertionError("a refused lease reached task admission"))
    client = SimpleNamespace(tasks=SimpleNamespace(create=create))
    with pytest.raises(CapabilityValidationError, match="per-call machines refuse"):
        invocation._kernel_invoke(
            capability, kind="executor", project="project",
            inputs={"placement_policy": json.dumps(PER_CALL)}, outputs={},
            execution_request=KEEP_WARM, _client=client)
    create.assert_not_called()
