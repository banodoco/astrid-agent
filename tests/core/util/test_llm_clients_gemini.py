"""Gemini multimodal parts: ``audio/*`` MIME types, Vertex OAuth and short-take padding.

``F27``: the client is no longer video-only and API-key-only — it uploads a
video or an audio take and can authenticate against Vertex AI with the
deployment's OAuth access token. ``F28``: a take shorter than ~2 s emits too
few audio tokens for the model to hear it at all, so it is repeated into an
audition clip before upload.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from astrid.core.util import llm_clients
from astrid.core.util.llm_clients import (
    audio_audition_args,
    build_gemini_client,
    gemini_vertex_settings,
    is_audio_media,
    media_mime_type,
    short_audio_repeats,
)

FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg/ffprobe not installed")

TOKEN = "fake-access-token"
SCHEMA = {"type": "object", "properties": {"heard": {"type": "string"}}}
VERTEX_ENV = {"GOOGLE_CLOUD_ACCESS_TOKEN": TOKEN, "GOOGLE_CLOUD_PROJECT": "mycelial-prod"}


class _FakeUploaded:
    def __init__(self, name: str) -> None:
        self.name = name
        self.state = "ACTIVE"


class _FakeResponse:
    text = json.dumps({"heard": "a short sigh"})


class _FakeModels:
    def __init__(self, seen: dict[str, Any]) -> None:
        self._seen = seen

    def generate_content(self, *, model: str, contents: list[Any], config: Any) -> _FakeResponse:
        self._seen["generate"] = {"model": model, "contents": contents, "config": config}
        return _FakeResponse()


class _FakeFiles:
    def __init__(self, seen: dict[str, Any]) -> None:
        self._seen = seen

    def upload(self, *, file: str) -> _FakeUploaded:
        uploads = self._seen.setdefault("uploads", [])
        uploads.append({"path": Path(file), "bytes": Path(file).read_bytes()})
        return _FakeUploaded(f"files/{len(uploads)}")

    def get(self, *, name: str) -> _FakeUploaded:
        return _FakeUploaded(name)

    def delete(self, *, name: str) -> None:
        self._seen.setdefault("deletes", []).append(name)


@pytest.fixture
def fake_genai(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    import google.genai as genai

    seen: dict[str, Any] = {}

    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            seen["client_kwargs"] = kwargs
            self.files = _FakeFiles(seen)
            self.models = _FakeModels(seen)

    monkeypatch.setattr(genai, "Client", _FakeClient)
    return seen


def _audio(path: Path, seconds: float) -> Path:
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
        "-i", f"sine=frequency=440:sample_rate=48000:duration={seconds}",
        "-c:a", "flac", str(path),
    ], check=True)
    return path


def _duration(path: Path) -> float:
    return float(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout)


@pytest.mark.parametrize(("filename", "expected"), [
    ("sfx.flac", "audio/flac"),
    ("bed.wav", "audio/wav"),
    ("cue.mp3", "audio/mp3"),
    ("take.m4a", "audio/mp4"),
    ("loop.ogg", "audio/ogg"),
    ("sting.aac", "audio/aac"),
    ("film.mp4", "video/mp4"),
    ("shot.mkv", "video/x-matroska"),
    ("clip.mov", "video/quicktime"),
    ("mystery.zzz", "application/octet-stream"),
])
def test_media_mime_type_names_audio_parts_alongside_video(filename, expected) -> None:
    assert media_mime_type(filename) == expected


def test_is_audio_media_separates_a_take_from_a_picture() -> None:
    assert is_audio_media("sfx.flac") and is_audio_media("bed.wav")
    assert not is_audio_media("film.mp4") and not is_audio_media("mystery.zzz")


@pytest.mark.parametrize(("seconds", "expected"), [
    (None, 1),      # unknown length: upload the take as it is
    (0.0, 1),
    (-1.0, 1),
    (1.99, 3),
    (2.0, 1),       # long enough
    (3.0, 1),
    (1.0, 4),
    (0.85, 5),      # a 0.85 s SFX take -> a 4.25 s audition clip
])
def test_short_audio_repeats_lifts_a_short_take_into_the_audible_range(seconds, expected) -> None:
    assert short_audio_repeats(seconds) == expected


def test_audio_audition_args_repeat_one_take_into_a_single_lossless_clip() -> None:
    argv = audio_audition_args("take.flac", "audition.flac", repeats=5, sample_rate=48000)
    assert argv.count("-i") == 5 and argv.count("take.flac") == 5
    graph = argv[argv.index("-filter_complex") + 1]
    assert graph == "[0:a:0][1:a:0][2:a:0][3:a:0][4:a:0]concat=n=5:v=0:a=1[a]"
    assert argv[argv.index("-map") + 1] == "[a]"
    assert argv[argv.index("-c:a") + 1] == "flac"
    assert argv[-1] == "audition.flac"
    with pytest.raises(ValueError, match="at least 1"):
        audio_audition_args("take.flac", "audition.flac", repeats=0)


@pytest.mark.parametrize("env", [
    {},
    {"GOOGLE_CLOUD_ACCESS_TOKEN": TOKEN},
    {"GOOGLE_CLOUD_PROJECT": "mycelial-prod"},
])
def test_vertex_settings_need_both_a_token_and_a_project(env) -> None:
    assert gemini_vertex_settings(env) is None


def test_vertex_settings_name_the_project_and_location_but_never_the_token() -> None:
    settings = gemini_vertex_settings(VERTEX_ENV)
    assert settings == {"project": "mycelial-prod", "location": "global"}
    assert TOKEN not in json.dumps(settings)
    assert gemini_vertex_settings({**VERTEX_ENV, "GOOGLE_VERTEX_LOCATION": "us-central1"})["location"] == "us-central1"
    # The standard Cloud location variable is honoured too (the R18 EC2 host sets the
    # Astrid-specific one); blank values fall back to the global endpoint.
    assert gemini_vertex_settings({**VERTEX_ENV, "GOOGLE_CLOUD_LOCATION": "europe-west4"})["location"] == "europe-west4"
    assert gemini_vertex_settings({**VERTEX_ENV, "GOOGLE_VERTEX_LOCATION": "  "})["location"] == "global"


def test_build_gemini_client_prefers_vertex_oauth_over_the_api_key(fake_genai) -> None:
    build_gemini_client(env=VERTEX_ENV)
    kwargs = fake_genai["client_kwargs"]
    assert kwargs["vertexai"] is True
    assert kwargs["project"] == "mycelial-prod" and kwargs["location"] == "global"
    # The OAuth token is the credential; no API key is consulted on this path.
    assert kwargs["credentials"].token == TOKEN
    assert "api_key" not in kwargs


def test_build_gemini_client_falls_back_to_the_gemini_api_key(fake_genai, monkeypatch) -> None:
    monkeypatch.setattr(
        llm_clients.CredentialsScope, "get_local",
        classmethod(lambda cls, provider, *, env_var=None, env_file=None, explicit=None: f"key-for-{provider}"),
    )
    build_gemini_client(env={})
    assert fake_genai["client_kwargs"] == {"api_key": "key-for-gemini"}


@needs_ffmpeg
def test_a_short_audio_take_is_repeated_into_an_audition_clip(tmp_path: Path, fake_genai) -> None:
    src = _audio(tmp_path / "sfx.flac", 0.85)
    client = build_gemini_client(env=VERTEX_ENV)

    payload = client.describe_media(model="gemini-3.1-pro-preview", media_path=src,
                                    prompt="What do you hear?", response_schema=SCHEMA)

    assert payload == {"heard": "a short sigh"}
    (upload,) = fake_genai["uploads"]
    assert upload["path"] != src and upload["path"].suffix == ".flac"
    # 0.85 s repeated five times: the model now has ~4.25 s of audio to tokenize.
    captured = tmp_path / "captured.flac"
    captured.write_bytes(upload["bytes"])
    assert abs(_duration(captured) - 4.25) < 0.05
    # The audition copy is scratch, and the upload is always released.
    assert not upload["path"].exists()
    assert fake_genai["deletes"] == ["files/1"]
    assert fake_genai["generate"]["model"] == "gemini-3.1-pro-preview"


@needs_ffmpeg
def test_a_long_audio_take_is_uploaded_unchanged(tmp_path: Path, fake_genai) -> None:
    src = _audio(tmp_path / "bed.flac", 3.0)
    build_gemini_client(env=VERTEX_ENV).describe_media(
        model="gemini-3.1-pro-preview", media_path=src, prompt="What do you hear?", response_schema=SCHEMA,
    )
    (upload,) = fake_genai["uploads"]
    assert upload["path"] == src and upload["bytes"] == src.read_bytes()


@needs_ffmpeg
def test_a_declared_duration_skips_the_probe(tmp_path: Path, fake_genai) -> None:
    src = _audio(tmp_path / "sfx.flac", 1.0)
    build_gemini_client(env=VERTEX_ENV).describe_media(
        model="gemini-3.1-pro-preview", media_path=src, prompt="What do you hear?",
        response_schema=SCHEMA, duration_seconds=3.0,
    )
    (upload,) = fake_genai["uploads"]
    assert upload["path"] == src


@needs_ffmpeg
def test_video_parts_are_never_padded(tmp_path: Path, fake_genai) -> None:
    src = tmp_path / "clip.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
        "-i", "testsrc2=size=64x64:rate=24:duration=0.5", str(src),
    ], check=True)
    build_gemini_client(env=VERTEX_ENV).describe_video(
        model="gemini-3.1-pro-preview", video_path=src, prompt="Describe the shot.", response_schema=SCHEMA,
    )
    (upload,) = fake_genai["uploads"]
    assert upload["path"] == src and upload["bytes"] == src.read_bytes()


def _flaky_client(fake_genai: dict[str, Any], error: Exception):
    class _FlakyFiles:
        def __init__(self) -> None:
            self.seen = fake_genai

        def upload(self, *, file: str) -> _FakeUploaded:
            if not self.seen.get("uploaded_once"):
                self.seen["uploaded_once"] = True
                raise error
            return _FakeFiles(self.seen).upload(file=file)

        def get(self, *, name: str) -> _FakeUploaded:
            return _FakeUploaded(name)

        def delete(self, *, name: str) -> None:
            self.seen.setdefault("deletes", []).append(name)

    class _FlakyClient:
        def __init__(self, **kwargs: Any) -> None:
            fake_genai["client_kwargs"] = kwargs
            self.files = _FlakyFiles()
            self.models = _FakeModels(fake_genai)

    return _FlakyClient


def test_a_transient_upload_failure_is_retried(
    tmp_path: Path, fake_genai, monkeypatch: pytest.MonkeyPatch
) -> None:
    import google.genai as genai

    monkeypatch.setattr(genai, "Client", _flaky_client(fake_genai, RuntimeError("503 Service Unavailable")))
    src = tmp_path / "take.flac"
    src.write_bytes(b"audio")

    payload = build_gemini_client(env=VERTEX_ENV).describe_media(
        model="gemini-3.1-pro-preview", media_path=src, prompt="What do you hear?",
        response_schema=SCHEMA, duration_seconds=3.0,
    )

    assert payload == {"heard": "a short sigh"}
    assert len(fake_genai["uploads"]) == 1


def test_a_permanent_upload_failure_is_not_retried(
    tmp_path: Path, fake_genai, monkeypatch: pytest.MonkeyPatch
) -> None:
    import google.genai as genai

    monkeypatch.setattr(genai, "Client", _flaky_client(fake_genai, ValueError("invalid media part")))
    src = tmp_path / "take.flac"
    src.write_bytes(b"audio")

    with pytest.raises(ValueError, match="invalid media part"):
        build_gemini_client(env=VERTEX_ENV).describe_media(
            model="gemini-3.1-pro-preview", media_path=src, prompt="What do you hear?",
            response_schema=SCHEMA, duration_seconds=3.0,
        )

    assert "uploads" not in fake_genai


@needs_ffmpeg
def test_the_access_token_never_reaches_any_debug_payload(tmp_path: Path, fake_genai, monkeypatch) -> None:
    payloads: list[dict[str, Any]] = []

    def _record(provider: str, payload: dict[str, Any]):
        payloads.append({"provider": provider, **payload})
        return None

    monkeypatch.setattr(llm_clients, "_start_debug_log", _record)
    src = _audio(tmp_path / "sfx.flac", 0.85)

    build_gemini_client(env=VERTEX_ENV).describe_media(
        model="gemini-3.1-pro-preview", media_path=src, prompt="What do you hear?", response_schema=SCHEMA,
    )

    assert payloads and payloads[0]["provider"] == "gemini"
    assert payloads[0]["media_mime_type"] == "audio/flac"
    assert TOKEN not in json.dumps(payloads)
