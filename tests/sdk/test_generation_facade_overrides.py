"""Typed dispatch must honor facade overrides on every command."""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from astrid.console import main
from astrid.core.generation import cli
from astrid.sdk.generation import GenerationFacade, generate


def test_cli_explicit_entry_calls_class_override(capsys):
    calls = []

    def custom_image(self, **kwargs):
        calls.append(kwargs["entry"])
        return SimpleNamespace(ok=True, to_dict=lambda: {"entry": kwargs["entry"]})

    with patch.object(type(generate), "image", custom_image), patch.object(
        cli, "_open_client", lambda: nullcontext(object())
    ):
        code = main(["generate", "image", "--entry", "z-image", "--mode", "t2i",
                     "--placement", "managed", "--dry-run", "--json", "a studio test image"])
    assert code == 0
    assert calls == ["z-image"]
    assert '"entry": "z-image"' in capsys.readouterr().out


@pytest.mark.parametrize("modality", ["image", "video", "audio"])
@pytest.mark.parametrize("override", ["class", "subclass", "instance"])
def test_typed_command_respects_alias_overrides(monkeypatch, modality, override):
    calls = []
    def custom(*args, **kwargs):
        calls.append(kwargs)
        return "override"

    if override == "subclass":
        facade_type = type("CustomFacade", (GenerationFacade,), {modality: custom})
        facade = facade_type()
    else:
        facade = GenerationFacade()
        if override == "class":
            monkeypatch.setattr(GenerationFacade, modality, custom)
        else:
            object.__setattr__(facade, modality, custom)
    assert facade._typed_command(modality, object())(entry="chosen") == "override"
    assert calls == [{"entry": "chosen"}]


def test_typed_command_respects_class_media_request_override(monkeypatch):
    calls = []
    def custom(self, modality, **kwargs):
        calls.append((modality, kwargs["entry"]))
        return "override"
    monkeypatch.setattr(GenerationFacade, "_media_request", custom)
    assert GenerationFacade()._typed_command("image", object())(entry="chosen") == "override"
    assert calls == [("image", "chosen")]


# Plan 12 E1: an explicit engine is resolved against the admitted generation.engine contributions.
from pathlib import Path  # noqa: E402

from astrid.core.generation import entries as _entries  # noqa: E402
from astrid.sdk import generation as _sdk_generation  # noqa: E402
from astrid.sdk.generation import GenerationInputError  # noqa: E402

_STUB_PACKS = Path(__file__).resolve().parents[1] / "fixtures" / "engines"


@pytest.fixture
def stub_engine(monkeypatch):
    from astrid.core.pack.discovery import ASTRID_PACKS_PATH_ENV

    monkeypatch.setenv(ASTRID_PACKS_PATH_ENV, str(_STUB_PACKS))
    _entries.engine_table.cache_clear()
    yield _entries.engine_table()["stub"]
    _entries.engine_table.cache_clear()


def test_engine_control_resolves_admitted_contributions_not_a_comfyui_literal(stub_engine):
    assert _sdk_generation._generation_controls(engine="stub", consent=()) == {"engine": "stub"}
    assert _sdk_generation._generation_controls(engine="comfyui", consent=()) == {"engine": "comfyui"}
    with pytest.raises(GenerationInputError, match="no admitted generation.engine contribution implements 'absent'"):
        _sdk_generation._generation_controls(engine="absent", consent=())


def test_engine_override_is_refused_on_comfyui_only_paths(stub_engine):
    """Plan 12 E1: launch, RunPod describe and a workflow with no explicit target
    address ComfyUI directly, so another admitted engine is refused before any
    work rather than silently dropped and run on ComfyUI."""
    facade = GenerationFacade()
    for call in (
        lambda: facade.launch(engine="stub"),
        lambda: facade.describe(placement="runpod", engine="stub"),
        lambda: facade.workflow(engine="stub"),
    ):
        with pytest.raises(GenerationInputError, match=r"implements only 'comfyui'"):
            call()


def test_engine_mismatch_fails_before_provisioning(stub_engine, monkeypatch):
    provisioned = []
    monkeypatch.setattr(_sdk_generation, "_admit_generation_placement",
                        lambda *a, **k: provisioned.append(1) or pytest.fail("provisioned"))
    with pytest.raises(GenerationInputError, match="has no 'stub' implementation; nothing was provisioned"):
        GenerationFacade().image(entry="z-image", mode="t2i", placement="managed", engine="stub",
                                 dry_run=True, prompt="a studio test image")
    assert provisioned == []


def test_explicit_engine_survives_describe_preview_and_execute(stub_engine, monkeypatch):
    """describe validates the engine; the preview target carries it; execute refuses any other engine."""
    controls = _sdk_generation._modality_controls(engine="comfyui", consent=(), align=None)
    assert controls["engine"] == "comfyui"
    preview = {"target": {"engine": "comfyui"}, "entry": {"id": "z-image"}}
    seen = []
    monkeypatch.setattr(_sdk_generation, "_admit_generation_placement",
                        lambda *a, **k: seen.append(1) or pytest.fail("provisioned"))
    with pytest.raises(GenerationInputError, match="engine changed after preview"):
        GenerationFacade()._generate_on_target_impl(
            _job_dirs=[], registry=None, model="z-image", mode="t2i", modality="image", placement="managed",
            execution=None, inputs={}, dry_run=False, _preview=preview, engine="stub")
    assert seen == []


def test_unpinned_default_video_stays_h3_beside_a_second_engine(stub_engine):
    from astrid.core.generation import defaults, settings

    snapshot = settings.Snapshot(content={}, version=0, source="unavailable")
    for mode in ("i2v", "v2v"):
        pinned, preferred = defaults.dispatch_ids("video", mode, snapshot, discovery=_entries._EntryDiscovery(),
                                                  automatic=True)
        assert pinned is None and preferred[0] == "h3"


# F3: two contributions that claim one engine name are refused at each boundary, by name, before any
# claim or execution. The registry yields both, so the refusal is the table's, not a caller's.
def _duplicate_engine_packs(root: Path) -> Path:
    """Two admitted packs whose generation.engine contributions claim one engine name.

    Each is a copy of the stub fixture pack, renamed so both are admitted, with the engine's own
    ``name`` set to one shared value: the registry admits two contributions that claim it, which is
    exactly the duplicate :func:`entries.engine_table` refuses.
    """
    import shutil

    source = _STUB_PACKS / "stub_engine"
    env_root = root / "dupe-packs"
    for pack_id in ("dupe_alpha", "dupe_beta"):
        pack = env_root / pack_id
        shutil.copytree(source, pack)
        (pack / "pack.yaml").write_text(
            (pack / "pack.yaml").read_text().replace("id: stub_engine", f"id: {pack_id}"))
        engine_dir = pack / "extensions" / "generation.engine"
        (engine_dir / "stub.yaml").rename(engine_dir / f"{pack_id}.yaml")
        (engine_dir / "stub_engine.py").rename(engine_dir / f"{pack_id}.py")
        manifest = engine_dir / f"{pack_id}.yaml"
        manifest.write_text(manifest.read_text().replace("stub_engine.py:ENGINE", f"{pack_id}.py:ENGINE"))
        module = engine_dir / f"{pack_id}.py"
        module.write_text(module.read_text().replace('name = "stub"', 'name = "dupe"'))
    return env_root


@pytest.fixture
def duplicate_engine_registry(monkeypatch, tmp_path):
    from astrid.core.pack.discovery import ASTRID_PACKS_PATH_ENV

    monkeypatch.setenv(ASTRID_PACKS_PATH_ENV, str(_duplicate_engine_packs(tmp_path)))
    _entries.engine_table.cache_clear()
    yield
    _entries.engine_table.cache_clear()


def test_duplicate_engine_name_is_refused_through_the_sdk(duplicate_engine_registry):
    """F3: SDK validation names the duplicated engine instead of leaking the registry refusal."""
    with pytest.raises(GenerationInputError,
                       match="two generation.engine contributions claim engine 'dupe'"):
        _sdk_generation._generation_controls(engine="dupe", consent=())
