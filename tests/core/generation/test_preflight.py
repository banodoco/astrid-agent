"""Read-only local generation readiness checks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from astrid.core.generation.preflight import check_local_generation_readiness
from astrid.core.model_catalog.registry import ModelRegistry


@pytest.fixture
def z_image_entry() -> Any:
    return ModelRegistry.load_default().get("z-image")


@pytest.mark.parametrize('backend', ['cloud', 'local'])
def test_catalog_qualification_follows_matrix_and_input_validation(backend, monkeypatch):
    from tests.core.generation.availability_fixtures import declare_wan_unqualified
    declare_wan_unqualified(monkeypatch)
    from astrid.core.contracts.errors import AstridError
    from astrid.core.generation.preflight import validate_generation_request
    from astrid.sdk.exceptions import CapabilityValidationError, CapabilityMissingInputError
    registry = ModelRegistry.load_default()
    valid = {'prompt': 'a boat', 'image_ref': 'start.png'}
    with pytest.raises(CapabilityValidationError, match='Available backends'):
        validate_generation_request(registry, model='wan-2.2', mode='i2v', execution='invalid', inputs=valid)
    if backend == 'local':
        # 2616bc3cc removed the unqualified local Wan i2v route from the catalog: local is refused
        # as an undeclared backend, before input checks or qualification, naming what remains.
        for inputs in (valid, {'prompt': 'boat'}):
            with pytest.raises(CapabilityValidationError,
                               match=r"Execution 'local' is not available .*Available backends: cloud"):
                validate_generation_request(registry, model='wan-2.2', mode='i2v', execution=backend, inputs=inputs)
        return
    with pytest.raises(CapabilityMissingInputError, match='image_ref'):
        validate_generation_request(registry, model='wan-2.2', mode='i2v', execution=backend, inputs={'prompt': 'boat'})
    with pytest.raises(AstridError) as caught:
        validate_generation_request(registry, model='wan-2.2', mode='i2v', execution=backend, inputs=valid)
    assert caught.value.code == 'generation_route_unqualified'
    assert 'wan-2.2' in str(caught.value) and 'not been qualified' in str(caught.value)
    assert 'qualified' in caught.value.fix


@pytest.mark.parametrize('dry_run', [False, True])
def test_generic_catalog_refuses_before_dispatch(tmp_path, monkeypatch, dry_run):
    import astrid.sdk as sdk
    from astrid.sdk import invocation
    from astrid.core.contracts.errors import AstridError
    from unittest.mock import Mock
    from tests.core.generation.availability_fixtures import declare_wan_unqualified
    declare_wan_unqualified(monkeypatch)
    admitted = Mock(side_effect=AssertionError('unqualified request dispatched'))
    monkeypatch.setattr(invocation, '_kernel_invoke', admitted)
    with pytest.raises(AstridError) as caught:
        sdk.invoke('generation.generate_video', kind='executor', project='demo',
            project_root=tmp_path, dry_run=dry_run,
            inputs={'model': 'wan-2.2', 'mode': 't2v', 'execution': 'cloud', 'prompt': 'boat'})
    assert caught.value.code == 'generation_route_unqualified'
    assert caught.value.fix
    admitted.assert_not_called()
    assert not (tmp_path / '.astrid' / 'astrid.sqlite3').exists()


def test_missing_vibecomfy_is_actionable_and_does_not_probe_comfyui(
    z_image_entry: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from astrid.core.generation import preflight

    checked: list[str] = []

    def fake_module_available(name: str) -> bool:
        checked.append(name)
        return False

    monkeypatch.setattr(preflight, "_module_available", fake_module_available)
    result = check_local_generation_readiness(z_image_entry, "t2i")

    assert result.ready is False
    assert "vibecomfy" in result.reason
    assert "VibeComfy ships with Astrid" in result.recovery_command
    assert "curl -fsSL https://astrid.haus/install | sh -s -- --update" in result.recovery_command
    assert "install.ps1))) --update" in result.recovery_command
    assert "outside chat" in result.recovery_command
    assert "pip" not in result.recovery_command
    assert checked == ["vibecomfy"]


@pytest.mark.parametrize('entry_id', ['z-image', 'qwen-image-2.1-turbo'])
def test_missing_comfyui_runtime_is_actionable(
    entry_id: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from astrid.core.generation import preflight
    entry = ModelRegistry.load_default().get(entry_id)

    monkeypatch.setattr(
        preflight,
        "_module_available",
        lambda name: name == "vibecomfy",
    )
    monkeypatch.setattr(preflight.shutil, "which", lambda name: None)
    import platform
    from astrid.core.generation import engine_local_endpoint
    monkeypatch.setattr(platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(platform, 'machine', lambda: 'x86_64')
    monkeypatch.setattr(engine_local_endpoint, 'default_engine_root', lambda engine: str(tmp_path / engine))

    result = check_local_generation_readiness(entry, "t2i")

    assert result.ready is False
    assert "ComfyUI runtime" in result.reason
    assert "existing ComfyUI" in result.recovery_command
    assert "astrid engines install comfyui --platform linux-x86_64-cu130 --placement local" in result.recovery_command
    assert f"installs Astrid-managed ComfyUI under {tmp_path / 'comfyui'}; user scope; no system changes" in result.recovery_command
    assert "bytes of locked models; additional runtime download size unknown" in result.recovery_command
    assert "astrid generate image --placement http://127.0.0.1:8188" in result.recovery_command
    assert "ComfyUI version provenance is unknown until the selected runtime is observed" in result.recovery_command
    assert "pip" not in result.recovery_command

    # The public blocked envelope must retain both runnable alternatives.
    with pytest.raises(preflight.GenerationReadinessError) as caught:
        preflight.require_generation_target_readiness(entry, "t2i", None)
    fixes = caught.value.to_envelope()['fixes']
    assert fixes[0]['argv'] == ['astrid', 'engines', 'install', 'comfyui',
                               '--platform', 'linux-x86_64-cu130', '--placement', 'local']
    assert fixes[0]['scope'] == 'managed_write'
    from astrid.core.generation.engine_recipe import load_recipe_model_lock
    assert fixes[0]['details']['bytes'] == sum(model.bytes for model in load_recipe_model_lock(
        'comfyui', 'linux-x86_64-cu130').models)
    assert fixes[0]['details']['size_scope'] == 'locked_models'
    assert fixes[0]['details']['additional_bytes'] is None
    assert fixes[0]['details']['scope'] == (
        f"installs Astrid-managed ComfyUI under {tmp_path / 'comfyui'}; user scope; no system changes")
    assert fixes[1]['argv'] == ['astrid', 'generate', 'image', '--placement', 'http://127.0.0.1:8188']
    assert caught.value.recovery_command == ' '.join(fixes[0]['argv'])


def test_managed_install_guidance_uses_host_and_reports_unknown_size(monkeypatch):
    import platform
    from astrid.core.generation import engine_recipe, preflight
    from astrid.core.generation.engine_contracts import EngineError
    monkeypatch.setattr(platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(platform, 'machine', lambda: 'x86_64')
    def missing_lock(*args):
        raise EngineError('no declared size')
    monkeypatch.setattr(engine_recipe, 'load_recipe_model_lock', missing_lock)
    fix = preflight._managed_install_fix()
    assert fix['details']['bytes'] is None
    assert 'size unknown' in fix['details']['guidance']
    monkeypatch.setattr(platform, 'machine', lambda: 'aarch64')
    assert preflight._managed_install_fix() is None
    monkeypatch.setattr(platform, 'system', lambda: 'Darwin')
    assert preflight._managed_install_fix() is None


def test_ready_structural_local_path_requires_no_network_probe(
    z_image_entry: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from astrid.core.generation import preflight

    monkeypatch.setattr(preflight, "_module_available", lambda _name: True)
    monkeypatch.setattr(preflight.shutil, "which", lambda _name: None)
    result = check_local_generation_readiness(z_image_entry, "t2i")

    assert result.ready is True


def test_typed_local_generation_rejects_before_invoke_and_output_staging(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # c5f05bcdf: execution="local" resolves placement "auto" onto the one ComfyUI target path,
    # whose readiness asks for the registered managed engine (not the legacy vibecomfy import).
    import astrid
    import astrid.sdk as sdk
    from astrid.core.generation import preflight

    monkeypatch.setattr(preflight, "_registered_managed_engine", lambda: None)
    invoked = False

    def unexpected_invoke(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal invoked
        invoked = True
        raise AssertionError("local readiness must fail before SDK invoke")

    monkeypatch.setattr(sdk, "invoke", unexpected_invoke)
    out = tmp_path / "out"
    with pytest.raises(preflight.GenerationReadinessError,
                       match="no managed engine is installed or registered") as caught:
        astrid.generate.image(
            model="z-image",
            mode="t2i",
            execution="local",
            project="demo",
            out=out,
            prompt="a red paper boat",
        )

    assert caught.value.code == "engine_not_found"
    assert invoked is False
    assert not out.exists()


def test_typed_local_generation_returns_success_from_target(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # c5f05bcdf routes typed local requests through the ComfyUI target boundary.
    # A successful target result must return through the public facade.
    import astrid
    import astrid.sdk as sdk
    import astrid.sdk.generation as generation
    from astrid.core.generation.backends.base import GenerationResult

    monkeypatch.setattr(sdk, "invoke", lambda *_a, **_k: pytest.fail("the target path never uses SDK invoke"))

    admitted = []

    def generate_on_target(_self: Any, **kwargs: Any) -> GenerationResult:
        admitted.append((kwargs["model"], kwargs["mode"], kwargs["placement"], kwargs["execution"]))
        return GenerationResult(run_dir=tmp_path)

    monkeypatch.setattr(generation.GenerationFacade, "_generate_on_target", generate_on_target)
    result = astrid.generate.image(
        model="z-image",
        mode="t2i",
        execution="local",
        project="demo",
        out=tmp_path,
        prompt="a red paper boat",
    )

    assert result.ok is True
    assert admitted == [("z-image", "t2i", "auto", "local")]


@pytest.mark.parametrize("dry_run", [True, False])
def test_video_flf_missing_end_frame_is_rejected_before_invoke(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    dry_run: bool,
) -> None:
    """FLF's defining end frame has identical dry/live preflight semantics."""

    import astrid
    import astrid.sdk as sdk

    def unexpected_invoke(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("invalid FLF request must not reach invoke")

    monkeypatch.setattr(sdk, "invoke", unexpected_invoke)
    with pytest.raises(astrid.CapabilityMissingInputError, match="image_end_ref"):
        astrid.generate.video(
            model="ltx-2.3",
            mode="flf",
            execution="local",
            project="demo",
            project_root=tmp_path,
            out=tmp_path / "out",
            prompt="a red paper boat",
            image_ref="start.png",
            dry_run=dry_run,
        )
    assert not (tmp_path / "out").exists()


def test_generic_audio_matrix_rejects_local_before_dry_run_runner(
    tmp_path: Path,
) -> None:
    """A cloud-only model/backend cell fails before generic admission too."""

    import astrid.sdk as sdk

    with pytest.raises(sdk.CapabilityValidationError, match="Available backends: cloud"):
        sdk.invoke(
            "generation.generate_audio",
            kind="executor",
            project="demo",
            project_root=tmp_path,
            dry_run=True,
            inputs={
                "model": "stable-audio-3-medium",
                "mode": "music",
                "execution": "local",
                "prompt": "gentle water splash",
            },
        )
    assert not (tmp_path / ".astrid" / "astrid.sqlite3").exists()


def test_audio_facade_is_symmetric_and_forwards_resolved_inputs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # The cloud path resolves its provider credential before dispatch; the mocked
    # invoke below never sends anything, so a dummy key satisfies the precondition
    # without changing any assertion.
    monkeypatch.setenv("FAL_KEY", "test-key")
    import astrid
    import astrid.sdk as sdk
    from astrid.core.generation import GENERATION_RESULT_KEY
    from astrid.core.generation.backends.base import GenerationResult

    seen: dict[str, Any] = {}

    def fake_invoke(capability_id: str, **kwargs: Any) -> Any:
        seen["capability_id"] = capability_id
        seen["kwargs"] = kwargs
        return astrid.InvocationResult(
            capability_id=capability_id,
            capability_type="executor",
            native_kind="built_in",
            ok=True,
            raw_result={
                "payload": {
                    GENERATION_RESULT_KEY: GenerationResult(
                        run_dir=tmp_path,
                    ).to_dict(),
                    "returncode": 0,
                }
            },
        )

    monkeypatch.setattr(sdk, "invoke", fake_invoke)
    result = astrid.generate.audio(
        model="stable-audio-3-medium",
        execution="cloud",
        project="demo",
        out=tmp_path,
        prompt="gentle water splash",
        duration=2.0,
        dry_run=True,
    )
    assert result.ok is True
    assert seen["capability_id"] == "generation.generate_audio"
    assert seen["kwargs"]["inputs"]["mode"] == "music"
    assert seen["kwargs"]["inputs"]["execution"] == "cloud"


def test_per_call_machine_is_never_a_local_or_runpod_probe(monkeypatch):
    from astrid.core.contracts.errors import AstridError
    from astrid.core.generation import placement, preflight, targets

    monkeypatch.setattr(placement, 'registered_machine_kinds', lambda: ('burst',))
    monkeypatch.setattr(targets, 'resolve_target', lambda *args, **kwargs: pytest.fail('local probe'))
    class Owner:
        def validation_target(self):
            pytest.fail('RunPod probe')

    with pytest.raises(AstridError, match='burst'):
        preflight.select_generation_target('burst', runpod_owner=Owner())
    assert '--placement burst' in preflight._gpu_guidance()
    assert 'runpod' not in preflight._gpu_guidance()


def test_machine_work_plan_prices_declared_and_lock_pinned_rows():
    """Plan 54 SP-23: the host states what a job makes its machine download."""
    from astrid.core.generation import preflight

    verified = {"name": "vae.safetensors", "subdir": "vae",
                "url": "https://huggingface.co/org/repo/resolve/" + "a" * 40 + "/vae/vae.safetensors",
                "sha256": "b" * 64, "size": 1024}
    # A row from the shipped model lock carries its own repo/revision and no URL;
    # the machine resolves it through the same packaged lock, so it is priced too.
    pinned = {"name": "minimax_h3_ref2va_pruned_int8_convrot.safetensors", "subdir": "diffusion_models"}
    # A declared URL without a digest or size is still fetchable (ComfyUI/Astrid
    # fetch only verifies a digest when one is declared), so it is priced, not refused.
    mutable = {"name": "unpinned.safetensors", "subdir": "loras",
               "url": "https://huggingface.co/org/repo/resolve/main/loras/unpinned.safetensors"}
    plan = preflight.machine_work_plan(entry=None, engine="comfyui", platform="linux-x86_64-cu130",
                                       assets=[verified, pinned, mutable], installed={"receipt_id": "x"})
    assert [row["destination"] for row in plan["download"]["models"]] == [
        "vae/vae.safetensors", "diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors",
        "loras/unpinned.safetensors"]
    assert plan["download"]["models"][1]["url"] is None and plan["download"]["models"][1]["size"] > 0
    assert plan["download"]["models"][2]["sha256"] is None and plan["download"]["models"][2]["size"] == 0
    assert plan["download"]["bytes"] == sum(row["size"] for row in plan["download"]["models"])
    assert plan["install"]["installed"] is True and "comfyui" in plan["install"]["sources"]
    assert plan["digest"].startswith("sha256:")


def test_machine_work_plan_digest_is_the_statement_not_the_claim_state():
    """A warm job re-reads its claim: only observation differs, never the digest."""
    from astrid.core.generation import preflight

    rows = [{"name": "vae.safetensors", "subdir": "vae",
             "url": "https://huggingface.co/org/repo/resolve/" + "a" * 40 + "/vae/vae.safetensors",
             "sha256": "b" * 64, "size": 1024}]
    before = preflight.machine_work_plan(entry=None, engine="comfyui", platform="linux-x86_64-cu130",
                                         assets=rows)
    after = preflight.machine_work_plan(entry=None, engine="comfyui", platform="linux-x86_64-cu130",
                                        assets=rows, installed={"receipt_id": "x"})
    assert before["install"]["installed"] is False and after["install"]["installed"] is True
    assert before["digest"] == after["digest"]


def test_machine_work_plan_refuses_an_asset_that_names_no_source():
    """A row the declaration and the packaged lock cannot fetch is refused, not priced."""
    from astrid.core.generation import preflight

    asset = {"name": "absent.safetensors", "subdir": "vae"}
    with pytest.raises(preflight.GenerationReadinessError) as caught:
        preflight.machine_work_plan(entry="some-entry", engine="comfyui", platform="linux-x86_64-cu130",
                                    assets=[asset])
    issues = caught.value.readiness["issues"]
    assert [issue["code"] for issue in issues] == ["missing_model"]
    assert issues[0]["details"]["model"] == "vae/absent.safetensors"
    assert "astrid generate align" in issues[0]["message"]
