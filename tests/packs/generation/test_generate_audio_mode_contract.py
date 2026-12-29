"""The audio mode contract behind issue #5334, in both directions.

`astrid generate audio --mode sfx` is advertised, so it must be served; and the
music-only executor must refuse the modes it does not serve with a structured,
catchable refusal instead of a bare ``SystemExit``.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

# Bypass the canonical-entrypoint guard so the module can be imported.
os.environ.setdefault("ASTRID_INTERNAL_INVOCATION", "1")

from astrid.core.contracts.errors import AstridError  # noqa: E402
from astrid.core.generation.preflight import generation_error  # noqa: E402
from astrid.core.model_catalog.registry import ModelRegistry  # noqa: E402
from astrid.packs.generation.actions.generate_audio import run  # noqa: E402


def _argv(mode: str, tmp_path: Path) -> list[str]:
    return ["--mode", mode, "--model", "hunyuan-video-foley", "--execution", "cloud",
            "--out", str(tmp_path), "--prompt", "gravel footsteps"]


def test_every_advertised_audio_mode_is_served():
    """The CLI advertises only modes with a route: the executor, speech, or a built-in default entry."""
    from astrid.core.generation import cli
    from astrid.sdk.generation import _MEDIA_KINDS

    builtin = Path(run.__file__).resolve().parents[2] / "extensions" / "generation.defaults" / "builtin.yaml"
    default_modes = {row["mode"] for row in yaml.safe_load(builtin.read_text())["defaults"]
                     if row["kind"] == "audio"}
    served = set(run._VALID_MODES) | {_MEDIA_KINDS["audio"].speech_mode} | default_modes

    assert set(cli._KIND_SPEC["audio"]["audio_modes"]) == {"music", "tts", "sfx"}
    assert set(cli._KIND_SPEC["audio"]["audio_modes"]) <= served


def test_advertised_sfx_reaches_the_target_route_not_the_music_executor(monkeypatch, tmp_path):
    """With the CLI's ``auto`` placement the facade carries ``sfx`` to the target route as-is."""
    import astrid.sdk.generation as generation
    from astrid.sdk.generation import GenerationFacade

    routed, invoked = [], []
    monkeypatch.setattr(generation, "_load_model_registry", lambda **_: ModelRegistry([]))
    monkeypatch.setattr(GenerationFacade, "_generate_on_target",
                        lambda self, **kwargs: routed.append(kwargs) or {"status": "preview"})
    monkeypatch.setattr(GenerationFacade, "_invoke",
                        lambda self, capability_id, /, **kwargs: invoked.append(capability_id))

    assert GenerationFacade().audio(mode="sfx", placement="auto", prompt="gravel footsteps",
                                    project_root=str(tmp_path), dry_run=True) == {"status": "preview"}
    assert [(row["modality"], row["mode"], row["placement"]) for row in routed] == [("audio", "sfx", "auto")]
    assert invoked == []


@pytest.mark.parametrize(("mode", "runs_through", "recovery"), [
    ("tts", "generation.generate_speech", 'astrid generate audio --mode tts "<text>"'),
    ("sfx", "astrid generate audio --mode sfx",
     'astrid generate audio --mode sfx "<prompt>" --video-ref <clip>'),
])
def test_music_executor_refuses_an_unserved_mode_naming_where_it_runs(mode, runs_through, recovery, tmp_path):
    """A direct executor call refuses ``tts``/``sfx`` as an ``AstridError`` that names the serving route."""
    with pytest.raises(AstridError) as caught:
        run.generate_core(_argv(mode, tmp_path))
    refusal = caught.value

    assert refusal.code == "input_rejected" and refusal.field == "mode"
    assert refusal.valid_options == ("music",)
    assert repr(mode) in refusal.cause and "generation.generate_audio" in refusal.cause
    assert runs_through in refusal.cause and refusal.recovery_command == recovery
    assert "sprint" not in refusal.cause

    # The generation CLI's refusal normalizer keeps the code, the field and the cause.
    issue = generation_error(refusal).to_envelope()["issues"][0]
    assert issue["code"] == "input_rejected" and issue["message"] == refusal.cause
    assert issue["details"]["field"] == "mode" and issue["details"]["constraint"] == refusal.cause


@pytest.mark.parametrize("mode", ["tts", "sfx"])
def test_in_process_entrypoint_reports_the_refusal_as_an_astrid_error(mode, tmp_path):
    """``run_sdk`` returns the executor's ``AstridError`` diagnostic, never a ``SystemExit`` one."""
    payload = run.run_sdk(_argv(mode, tmp_path))

    assert payload["returncode"] == 1
    assert payload["error"]["type"] == "AstridError"
    assert repr(mode) in payload["error"]["cause"]
    assert payload["error"]["recovery_command"] and tuple(payload["error"]["valid_options"]) == ("music",)


@pytest.mark.parametrize("mode", ["tts", "sfx"])
def test_module_cli_renders_the_refusal_without_a_traceback(mode, tmp_path, capsys):
    """The subprocess entrypoint prints the structured refusal and exits 2; no ``SystemExit`` escapes."""
    assert run.main(_argv(mode, tmp_path)) == 2

    err = capsys.readouterr().err
    assert "Traceback" not in err and "Traceback" not in capsys.readouterr().out
    assert "code: input_rejected\nfield: mode\n" in err
    assert repr(mode) in err and "valid options: music" in err
    assert "recovery: astrid generate audio --mode" in err


def test_music_executor_refuses_an_unknown_mode_the_same_way(tmp_path):
    with pytest.raises(AstridError) as caught:
        run.generate_core(_argv("dub", tmp_path))
    refusal = caught.value

    assert refusal.code == "input_rejected" and refusal.field == "mode"
    assert refusal.valid_options == ("music",)
    assert "Unknown mode 'dub'" in refusal.cause and "sprint" not in refusal.cause


def test_music_mode_passes_mode_validation(tmp_path, monkeypatch):
    """The refusal must not touch the one mode the executor serves."""
    def registry_reached():
        raise RuntimeError("backend registry reached")

    monkeypatch.setattr(run, "load_default_generation_backend_registry", registry_reached)

    with pytest.raises(RuntimeError, match="backend registry reached"):
        run.generate_core(["--mode", "music", "--model", "minimax-music-3", "--execution", "cloud",
                           "--out", str(tmp_path)])
