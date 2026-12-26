"""``astrid media listen``: multimodal audio QA with objective DSP telemetry.

The verb reads one managed audio item's bytes (read-only: nothing is
imported, moved or related), measures them with ffmpeg (integrated loudness,
loudness range, true peak, RMS envelope, spectral onset flux) and asks
``GeminiClient.describe_media`` to describe what is audible under a blind,
non-leading default prompt. The provider call is stubbed here; the DSP
telemetry runs on real ffmpeg.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from astrid.core.cli import domain_media
from astrid.core.cli.domain_media import (
    DEFAULT_LISTEN_MODEL,
    LISTEN_PROMPT,
    LISTEN_RESPONSE_SCHEMA,
    listen_telemetry,
)
from astrid.core.cli.domain_product import run_product_family
from tests.v10.test_media_crop import _FakeClient, _verbs

FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg/ffprobe not installed")


def _audio(path: Path, *, seconds: float = 3.0, frequency: int = 440) -> Path:
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
        "-i", f"sine=frequency={frequency}:duration={seconds}:sample_rate=48000",
        "-c:a", "flac", str(path),
    ], check=True)
    return path


def _audio_row(path: Path, object_id: str = "O-aud") -> tuple[dict[str, Any], bytes]:
    data = path.read_bytes()
    return (
        {"object_id": object_id, "digest": hashlib.sha256(data).hexdigest(),
         "filename": path.name, "media_type": "audio/flac"},
        data,
    )


class _FakeGemini:
    """Records every ``describe_media`` call and returns one canned payload."""

    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        self.payload = payload or {"summary": "a steady 440 Hz tone throughout"}
        self.calls: list[dict[str, Any]] = []

    def describe_media(self, *, model, media_path, prompt, response_schema, duration_seconds=None):
        self.calls.append({
            "model": model,
            "media_path": Path(media_path),
            "media_bytes": Path(media_path).read_bytes(),
            "prompt": prompt,
            "response_schema": response_schema,
            "duration_seconds": duration_seconds,
        })
        return self.payload


def _run_listen(client: _FakeClient, gemini: _FakeGemini, args: list[str], capsys, monkeypatch):
    monkeypatch.setattr(domain_media, "_listen_client", lambda: gemini)
    rc = run_product_family("media", args, client=client)
    return rc, capsys.readouterr().out


# -- the default prompt is blind and non-leading -----------------------------


def test_the_default_prompt_is_blind_and_non_leading() -> None:
    lowered = LISTEN_PROMPT.lower()
    assert "pass" not in lowered and "fail" not in lowered
    for named_flaw in ("clash", "polytempo", "collision", "artefact", "artifact", "distortion"):
        assert named_flaw not in lowered
    assert "do not assume any problem exists" in lowered
    assert "describe only what you actually hear" in lowered


def test_the_response_schema_asks_for_a_summary() -> None:
    assert LISTEN_RESPONSE_SCHEMA["type"] == "object"
    assert "summary" in LISTEN_RESPONSE_SCHEMA["required"]


# -- DSP telemetry -----------------------------------------------------------


@needs_ffmpeg
def test_telemetry_measures_loudness_envelope_and_onsets(tmp_path: Path) -> None:
    src = _audio(tmp_path / "sfx.flac")
    telemetry = listen_telemetry(src)
    assert telemetry["duration_seconds"] == pytest.approx(3.0, abs=0.05)
    assert telemetry["sample_rate"] == 48000 and telemetry["channels"] == 1
    assert telemetry["codec"] == "flac"
    assert telemetry["peak_dbfs"] < 0 and telemetry["rms_dbfs"] < 0
    assert telemetry["loudness"]["integrated_lufs"] < 0
    assert telemetry["loudness"]["true_peak_dbfs"] < 0
    assert telemetry["rms_profile"][0]["seconds"] == 0.0
    assert len(telemetry["rms_profile"]) >= 6
    assert telemetry["onset_flux"]["frames"] > 0


# -- the verb wires describe_media with the default prompt -------------------


@needs_ffmpeg
def test_listen_calls_describe_media_with_the_default_prompt(tmp_path: Path, capsys, monkeypatch) -> None:
    src = _audio(tmp_path / "sfx.flac")
    data = src.read_bytes()
    client = _FakeClient({"M-aud": _audio_row(src)})
    gemini = _FakeGemini()

    rc, out = _run_listen(client, gemini, ["listen", "--project", "P", "M-aud", "--json"],
                          capsys, monkeypatch)
    envelope = json.loads(out)

    assert rc == 0 and envelope["ok"] is True
    (call,) = gemini.calls
    assert call["model"] == DEFAULT_LISTEN_MODEL
    assert call["prompt"] == LISTEN_PROMPT
    assert call["response_schema"] == LISTEN_RESPONSE_SCHEMA
    assert call["duration_seconds"] == pytest.approx(3.0, abs=0.05)
    assert call["media_bytes"] == data  # the real source bytes reached the client
    assert envelope["data"]["listening"] == gemini.payload
    assert envelope["data"]["telemetry"]["loudness"]["integrated_lufs"] < 0
    # Read-only over the project: the source is shown and read, never written.
    assert _verbs(client) == ["show", "read_bytes"]


@needs_ffmpeg
def test_listen_accepts_a_prompt_override(tmp_path: Path, capsys, monkeypatch) -> None:
    src = _audio(tmp_path / "sfx.flac")
    client = _FakeClient({"M-aud": _audio_row(src)})
    gemini = _FakeGemini()

    rc, out = _run_listen(
        client, gemini,
        ["listen", "--project", "P", "M-aud", "--prompt", "Any clicks?", "--json"], capsys, monkeypatch,
    )
    envelope = json.loads(out)

    assert rc == 0
    (call,) = gemini.calls
    assert call["prompt"] == "Any clicks?"
    assert envelope["data"]["prompt"] == "Any clicks?"


@needs_ffmpeg
def test_listen_human_output_names_the_loudness(tmp_path: Path, capsys, monkeypatch) -> None:
    src = _audio(tmp_path / "sfx.flac")
    client = _FakeClient({"M-aud": _audio_row(src)})
    gemini = _FakeGemini()

    rc, out = _run_listen(client, gemini, ["listen", "--project", "P", "M-aud"], capsys, monkeypatch)

    assert rc == 0
    assert "LUFS" in out and gemini.payload["summary"] in out


# -- refusals ----------------------------------------------------------------


@needs_ffmpeg
def test_listen_refuses_non_audio_media(tmp_path: Path, capsys, monkeypatch) -> None:
    clip = tmp_path / "clip.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
        "-i", "testsrc2=size=64x48:rate=24:duration=1", "-pix_fmt", "yuv420p", str(clip),
    ], check=True)
    row = {"object_id": "O-vid", "digest": hashlib.sha256(clip.read_bytes()).hexdigest(),
           "filename": "clip.mp4", "media_type": "video/mp4"}
    client = _FakeClient({"M-vid": (row, clip.read_bytes())})
    gemini = _FakeGemini()

    rc, out = _run_listen(client, gemini, ["listen", "--project", "P", "M-vid", "--json"],
                          capsys, monkeypatch)
    envelope = json.loads(out)

    assert rc == 1 and envelope["ok"] is False
    assert envelope["error"]["code"] == "unsupported_operation"
    assert gemini.calls == []
    assert _verbs(client) == ["show"]


def test_listen_propagates_a_missing_row(capsys, monkeypatch) -> None:
    client = _FakeClient({})
    gemini = _FakeGemini()

    rc, out = _run_listen(client, gemini, ["listen", "--project", "P", "M-nope", "--json"],
                          capsys, monkeypatch)
    envelope = json.loads(out)

    assert rc == 1 and envelope["ok"] is False
    assert envelope["error"]["code"] == "not_found"
    assert gemini.calls == []


def _failing_ffmpeg(failure: Exception) -> Any:
    """A ``subprocess.run`` stand-in that fails ffmpeg but lets ffprobe through."""
    real_run = subprocess.run

    def run(argv, *args, **kwargs):
        if Path(argv[0]).name == "ffmpeg":
            raise failure
        return real_run(argv, *args, **kwargs)

    return run


@needs_ffmpeg
def test_listen_reports_unavailable_when_ffmpeg_cannot_start(tmp_path: Path, capsys, monkeypatch) -> None:
    src = _audio(tmp_path / "sfx.flac")
    client = _FakeClient({"M-aud": _audio_row(src)})
    gemini = _FakeGemini()
    monkeypatch.setattr(
        domain_media.subprocess, "run",
        _failing_ffmpeg(FileNotFoundError(2, "No such file or directory", "ffmpeg")),
    )

    rc, out = _run_listen(client, gemini, ["listen", "--project", "P", "M-aud", "--json"],
                          capsys, monkeypatch)
    envelope = json.loads(out)

    assert rc == 1 and envelope["ok"] is False
    assert envelope["error"]["code"] == "unavailable"
    assert gemini.calls == []
    assert _verbs(client) == ["show", "read_bytes"]


@needs_ffmpeg
def test_listen_reports_unavailable_when_ffmpeg_times_out(tmp_path: Path, capsys, monkeypatch) -> None:
    src = _audio(tmp_path / "sfx.flac")
    client = _FakeClient({"M-aud": _audio_row(src)})
    gemini = _FakeGemini()
    monkeypatch.setattr(
        domain_media.subprocess, "run",
        _failing_ffmpeg(subprocess.TimeoutExpired(["ffmpeg"], 600)),
    )

    rc, out = _run_listen(client, gemini, ["listen", "--project", "P", "M-aud", "--json"],
                          capsys, monkeypatch)
    envelope = json.loads(out)

    assert rc == 1 and envelope["ok"] is False
    assert envelope["error"]["code"] == "unavailable"
    assert gemini.calls == []
    assert _verbs(client) == ["show", "read_bytes"]


def test_listen_requires_a_ref(capsys) -> None:
    client = _FakeClient({})
    with pytest.raises(SystemExit) as excinfo:
        run_product_family("media", ["listen", "--project", "P"], client=client)
    assert excinfo.value.code == 2
    assert client.media.calls == []
