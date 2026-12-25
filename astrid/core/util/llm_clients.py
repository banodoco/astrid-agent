#!/usr/bin/env python3
"""Lazy SDK wrappers for Claude and Gemini JSON calls."""

from __future__ import annotations

import base64
import inspect
import json
import math
import mimetypes
import os
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from astrid.core.contracts.errors import AstridError
from astrid.core.util.credentials_scope import CredentialsScope
from astrid.core.util.time import utc_now_seconds

_IMAGE_BLOCK_ALLOWED_KEYS = frozenset({"type", "source", "cache_control"})
_LLM_DEBUG_LOCK = threading.Lock()


def _materialize_image_source(block: dict[str, Any]) -> dict[str, Any]:
    # Claude's vision API accepts source types `base64` and `url` only.
    # Callers often pass `{"type": "path", "path": "/abs/foo.jpg"}` for
    # ergonomics — transform those to base64 here so call sites don't
    # have to duplicate the encoding boilerplate. Also strip any caller
    # metadata (e.g. `label`) the API rejects as unknown fields.
    if block.get("type") != "image":
        return block
    source = block.get("source") or {}
    new_block = {k: v for k, v in block.items() if k in _IMAGE_BLOCK_ALLOWED_KEYS}
    if source.get("type") == "path":
        path = Path(source["path"])
        data = path.read_bytes()
        media_type = source.get("media_type") or mimetypes.guess_type(path.name)[0] or "image/jpeg"
        new_block["source"] = {
            "type": "base64",
            "media_type": media_type,
            "data": base64.b64encode(data).decode("ascii"),
        }
    return new_block


def _materialize_message_images(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            new_content = [_materialize_image_source(block) if isinstance(block, dict) else block for block in content]
            out.append({**message, "content": new_content})
        else:
            out.append(message)
    return out


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _jsonable(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(child) for child in value]
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        for kwargs in ({"mode": "json"}, {}):
            try:
                return _jsonable(model_dump(**kwargs))
            except TypeError:
                continue
            except Exception:
                break
    return str(value)


def _candidate_output_paths(frame_locals: dict[str, Any]) -> list[Path]:
    candidates: list[Path] = []
    args = frame_locals.get("args")
    if args is not None:
        for attr in ("out", "brief_out"):
            value = getattr(args, attr, None)
            if value is not None:
                candidates.append(Path(value))
    for key in ("out_dir", "out", "brief_out"):
        value = frame_locals.get(key)
        if value is not None:
            candidates.append(Path(value))
    video_path = frame_locals.get("video_path")
    if video_path is not None:
        candidates.append(Path(video_path).resolve().parent)
    return candidates


def _run_root_for_path(path: Path) -> Path:
    resolved = path.resolve()
    if resolved.name == "briefs":
        return resolved.parent
    for ancestor in resolved.parents:
        if ancestor.name == "briefs":
            return ancestor.parent
    return resolved if resolved.is_dir() else resolved.parent


def _llm_debug_context() -> tuple[Path, str] | None:
    for frame_info in inspect.stack()[2:]:
        frame_path = Path(frame_info.filename)
        stage = frame_path.stem
        if stage == Path(__file__).stem:
            continue
        for candidate in _candidate_output_paths(frame_info.frame.f_locals):
            run_root = _run_root_for_path(candidate)
            debug_dir = run_root / "_llm_debug"
            return debug_dir, stage
    return None


def _next_debug_sequence(debug_dir: Path, stage: str) -> int:
    highest = 0
    for path in debug_dir.glob(f"{stage}.*.request.json"):
        parts = path.name.split(".")
        if len(parts) < 4:
            continue
        try:
            highest = max(highest, int(parts[1]))
        except ValueError:
            continue
    return highest + 1


def _start_debug_log(provider: str, payload: dict[str, Any]) -> tuple[Path, Path, int, str] | None:
    context = _llm_debug_context()
    if context is None:
        return None
    debug_dir, stage = context
    debug_dir.mkdir(parents=True, exist_ok=True)
    with _LLM_DEBUG_LOCK:
        seq = _next_debug_sequence(debug_dir, stage)
        request_path = debug_dir / f"{stage}.{seq:04d}.request.json"
        response_path = debug_dir / f"{stage}.{seq:04d}.response.json"
        request_path.write_text(json.dumps({"provider": provider, **payload}, indent=2) + "\n", encoding="utf-8")
    return request_path, response_path, seq, stage


def _finish_debug_log(
    context: tuple[Path, Path, int, str] | None,
    *,
    provider: str,
    model: str,
    status: str,
    payload: dict[str, Any],
) -> None:
    if context is None:
        return
    request_path, response_path, seq, stage = context
    response_path.write_text(json.dumps({"provider": provider, **payload}, indent=2) + "\n", encoding="utf-8")
    summary = {
        "ts": utc_now_seconds(),
        "provider": provider,
        "stage": stage,
        "seq": seq,
        "model": model,
        "status": status,
        "request_file": request_path.name,
        "response_file": response_path.name,
    }
    with _LLM_DEBUG_LOCK:
        index_path = request_path.parent / "index.jsonl"
        with index_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(summary) + "\n")


class ClaudeClient(Protocol):
    def complete_json(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        response_schema: dict[str, Any],
        max_tokens: int,
    ) -> dict[str, Any]: ...


class GeminiClient(Protocol):
    def describe_media(
        self,
        *,
        model: str,
        media_path: Path,
        prompt: str,
        response_schema: dict[str, Any],
        duration_seconds: float | None = None,
    ) -> dict[str, Any]: ...

    def describe_video(
        self,
        *,
        model: str,
        video_path: Path,
        prompt: str,
        response_schema: dict[str, Any],
    ) -> dict[str, Any]: ...


def _load_api_key(env_file: Path | None, key: str) -> str:
    """Resolve *key* via the canonical scoped credentials resolver.

    Thin backward-compatible wrapper around ``CredentialsScope.get_local``.
    Maps env-var *key* → canonical provider name → scope key.
    """
    _ENV_TO_PROVIDER: dict[str, str] = {
        "ANTHROPIC_API_KEY": "anthropic",
        "DEEPSEEK_API_KEY": "deepseek",
        "FAL_KEY": "fal",
        "FIREWORKS_API_KEY": "fireworks",
        "GEMINI_API_KEY": "gemini",
        "OPENAI_API_KEY": "openai",
    }
    provider = _ENV_TO_PROVIDER.get(key)
    if provider is None:
        raise AstridError(
            f"Unknown API key env var: {key!r}",
            recovery_command=f"use one of: {', '.join(sorted(_ENV_TO_PROVIDER))}",
        )
    return CredentialsScope.get_local(provider, env_file=env_file)


def _is_transient_error(exc: Exception) -> bool:
    message = f"{type(exc).__name__}: {exc}".lower()
    markers = ("timeout", "tempor", "connection", "rate limit", "overloaded", "unavailable", "429", "500", "502", "503", "504")
    return any(marker in message for marker in markers)


# --- Gemini multimodal media parts (video and audio) -------------------------

#: Extensions Gemini's audio encoder accepts, mapped to the MIME type it
#: tokenizes them as. ``.opus`` and ``.oga`` are Ogg containers.
AUDIO_MIME_TYPES = {
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".mp3": "audio/mp3",
    ".m4a": "audio/mp4",
    ".mp4a": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
}
VIDEO_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".avi": "video/x-msvideo",
}

#: A clip shorter than this emits too few audio tokens for the model to
#: describe it at all — it reports timestamps it cannot hear — so a short take
#: is repeated into an audition clip of at least ``GEMINI_AUDITION_SECONDS``.
GEMINI_MIN_AUDIO_SECONDS = 2.0
GEMINI_AUDITION_SECONDS = 4.0


def media_mime_type(path: str | Path) -> str:
    """The MIME type of one multimodal part: ``video/*``, ``audio/*`` or a guess."""
    name = str(path)
    suffix = Path(name).suffix.lower()
    if suffix in AUDIO_MIME_TYPES:
        return AUDIO_MIME_TYPES[suffix]
    if suffix in VIDEO_MIME_TYPES:
        return VIDEO_MIME_TYPES[suffix]
    guessed, _encoding = mimetypes.guess_type(name)
    return guessed or "application/octet-stream"


def is_audio_media(path: str | Path) -> bool:
    return media_mime_type(path).startswith("audio/")


def short_audio_repeats(
    seconds: float | None,
    *,
    minimum: float = GEMINI_MIN_AUDIO_SECONDS,
    target: float = GEMINI_AUDITION_SECONDS,
) -> int:
    """How many times to repeat one take so Gemini's encoder can hear it.

    ``1`` means the clip is already long enough (or its length is unknown). A
    shorter clip is repeated into an audition clip of at least ``target``
    seconds and never fewer than two takes, which keeps the whole take inside
    one encoder window while giving the model enough tokens to describe it.
    """
    if seconds is None or not math.isfinite(seconds) or seconds <= 0 or seconds >= minimum:
        return 1
    return max(2, math.ceil(target / seconds))


def audio_audition_args(
    src: str | Path,
    dst: str | Path,
    *,
    repeats: int,
    sample_rate: int = 48000,
) -> list[str]:
    """ffmpeg argv for one repeat-padded audition clip (lossless FLAC out)."""
    if repeats < 1:
        raise ValueError("a repeat count must be at least 1")
    inputs: list[str] = []
    for _ in range(repeats):
        inputs += ["-i", str(src)]
    graph = "".join(f"[{index}:a:0]" for index in range(repeats)) + f"concat=n={repeats}:v=0:a=1[a]"
    return ["ffmpeg", "-nostdin", "-v", "error", "-y", *inputs, "-filter_complex", graph,
            "-map", "[a]", "-ar", str(sample_rate), "-c:a", "flac", str(dst)]


def gemini_vertex_settings(env: Mapping[str, str] | None = None) -> dict[str, str] | None:
    """The Vertex AI settings a deployment declared, or ``None`` for the API-key path.

    A Vertex deployment authenticates with the OAuth access token in
    ``GOOGLE_CLOUD_ACCESS_TOKEN`` and names its project in ``GOOGLE_CLOUD_PROJECT``;
    the endpoint comes from ``GOOGLE_VERTEX_LOCATION`` (``GOOGLE_CLOUD_LOCATION``
    is honoured too) and defaults to ``global``. The token itself is never
    returned, logged or echoed — callers read it from the environment only at
    the point of use.
    """
    source = os.environ if env is None else env
    token = str(source.get("GOOGLE_CLOUD_ACCESS_TOKEN") or "").strip()
    project = str(source.get("GOOGLE_CLOUD_PROJECT") or "").strip()
    if not token or not project:
        return None
    location = str(
        source.get("GOOGLE_VERTEX_LOCATION") or source.get("GOOGLE_CLOUD_LOCATION") or ""
    ).strip()
    return {"project": project, "location": location or "global"}


def _probe_duration_seconds(path: Path) -> float | None:
    """The media's duration in seconds, or ``None`` when it cannot be probed."""
    try:
        from astrid.core.media import ffprobe_metadata_strict

        return ffprobe_metadata_strict(Path(path)).duration_seconds
    except Exception:  # noqa: BLE001 - an unreadable probe just skips the padding
        return None


def _media_part_for_upload(
    media_path: Path,
    *,
    duration_seconds: float | None = None,
) -> tuple[Path, tempfile.TemporaryDirectory[str] | None]:
    """The file a multimodal request uploads, repeat-padded when it is a short audio take."""
    source = Path(media_path)
    if not is_audio_media(source):
        return source, None
    seconds = duration_seconds if duration_seconds is not None else _probe_duration_seconds(source)
    repeats = short_audio_repeats(seconds)
    if repeats == 1:
        return source, None
    workspace: tempfile.TemporaryDirectory[str] = tempfile.TemporaryDirectory(
        prefix="astrid-gemini-audition-"
    )
    padded = Path(workspace.name) / f"{source.stem}-audition.flac"
    proc = subprocess.run(
        audio_audition_args(source, padded, repeats=repeats),
        capture_output=True, text=True, timeout=600,
    )
    if proc.returncode != 0 or not padded.is_file():
        workspace.cleanup()
        raise AstridError(
            f"could not repeat the {seconds:.3f}s audio take {repeats}x for Gemini: "
            f"{(proc.stderr or '').strip()[-300:]}",
            recovery_command="check that ffmpeg can read the clip, or pass a longer take",
        )
    return padded, workspace


def build_claude_client(env_file: Path | None = None) -> ClaudeClient:
    from anthropic import Anthropic

    sdk_client = Anthropic(api_key=CredentialsScope.get_local("anthropic", env_file=env_file))

    class _ClaudeJSONClient:
        def complete_json(
            self,
            *,
            model: str,
            system: str,
            messages: list[dict[str, Any]],
            response_schema: dict[str, Any],
            max_tokens: int,
        ) -> dict[str, Any]:
            materialized = _materialize_message_images(messages)
            debug_context = _start_debug_log(
                "claude",
                {
                    "model": model,
                    "system": system,
                    "messages": materialized,
                    "response_schema": response_schema,
                    "max_tokens": max_tokens,
                },
            )
            for attempt in range(2):
                try:
                    response = sdk_client.messages.create(
                        model=model,
                        system=system,
                        messages=materialized,
                        max_tokens=max_tokens,
                        tools=[{"name": "return_json", "description": "Return the requested JSON payload.", "input_schema": response_schema}],
                        tool_choice={"type": "tool", "name": "return_json"},
                    )
                    for block in response.content:
                        if getattr(block, "type", None) == "tool_use" and getattr(block, "name", None) == "return_json":
                            payload = getattr(block, "input", None)
                            if isinstance(payload, dict):
                                _finish_debug_log(
                                    debug_context,
                                    provider="claude",
                                    model=model,
                                    status="ok",
                                    payload={
                                        "attempt": attempt + 1,
                                        "sdk_response": _jsonable(response),
                                        "parsed_payload": payload,
                                    },
                                )
                                return payload
                    raise AstridError(
                        "Claude response did not include a return_json tool payload",
                        recovery_command="retry; if the issue persists, verify the model and response format",
                    )
                except Exception as exc:
                    if attempt == 1 or not _is_transient_error(exc):
                        _finish_debug_log(
                            debug_context,
                            provider="claude",
                            model=model,
                            status="error",
                            payload={
                                "attempt": attempt + 1,
                                "error": f"{type(exc).__name__}: {exc}",
                            },
                        )
                    if attempt == 1 or not _is_transient_error(exc):
                        raise
                    time.sleep(1.0)
            raise AstridError(
                "Claude request exhausted retries",
                recovery_command="check your network connection and API key, then retry",
            )

    return _ClaudeJSONClient()


def _sanitize_gemini_schema(node: Any) -> Any:
    # Gemini's SDK parses response_schema through a pydantic model that
    # rejects JSON-Schema keywords it doesn't recognise (e.g.
    # `additionalProperties`). Drop those recursively so shared schemas
    # written for Claude still work when passed to Gemini.
    if isinstance(node, dict):
        return {k: _sanitize_gemini_schema(v) for k, v in node.items() if k != "additionalProperties"}
    if isinstance(node, list):
        return [_sanitize_gemini_schema(v) for v in node]
    return node


def build_gemini_client(
    env_file: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> GeminiClient:
    """A Gemini client that describes one media part (video or audio) as JSON.

    A deployment that declares a project and an OAuth access token
    (``GOOGLE_CLOUD_PROJECT`` + ``GOOGLE_CLOUD_ACCESS_TOKEN``) is served by
    Vertex AI; otherwise the API-key path (``GEMINI_API_KEY``, or the shared
    ``astrid.env``) is used. The token is read from the environment where it is
    used and is never logged, returned or placed in a debug payload.
    """
    from google import genai
    from google.genai import types

    environ = dict(os.environ if env is None else env)
    vertex = gemini_vertex_settings(environ)
    if vertex is None:
        sdk_client = genai.Client(api_key=CredentialsScope.get_local("gemini", env_file=env_file))
    else:
        from google.oauth2.credentials import Credentials

        sdk_client = genai.Client(
            vertexai=True,
            project=vertex["project"],
            location=vertex["location"],
            credentials=Credentials(token=environ["GOOGLE_CLOUD_ACCESS_TOKEN"].strip()),
        )

    class _GeminiVideoClient:
        def describe_video(
            self,
            *,
            model: str,
            video_path: Path,
            prompt: str,
            response_schema: dict[str, Any],
        ) -> dict[str, Any]:
            return self.describe_media(
                model=model,
                media_path=video_path,
                prompt=prompt,
                response_schema=response_schema,
            )

        def describe_media(
            self,
            *,
            model: str,
            media_path: Path,
            prompt: str,
            response_schema: dict[str, Any],
            duration_seconds: float | None = None,
        ) -> dict[str, Any]:
            sanitized_schema = _sanitize_gemini_schema(response_schema)
            debug_context = _start_debug_log(
                "gemini",
                {
                    "model": model,
                    "media_path": str(media_path),
                    "media_mime_type": media_mime_type(media_path),
                    "prompt": prompt,
                    "response_schema": sanitized_schema,
                },
            )
            for attempt in range(2):
                upload_name: str | None = None
                audition: tempfile.TemporaryDirectory[str] | None = None
                try:
                    # A short audio take is repeated into an audition clip: below
                    # ~2 s Gemini's encoder emits too few tokens and the model
                    # reports timestamps it cannot hear at all.
                    part_path, audition = _media_part_for_upload(
                        Path(media_path), duration_seconds=duration_seconds
                    )
                    uploaded = sdk_client.files.upload(file=str(part_path))
                    upload_name = getattr(uploaded, "name", None)
                    # Uploads are async — the file stays in PROCESSING for up
                    # to a minute on longer clips and generate_content rejects
                    # any file not yet ACTIVE. Poll until it transitions.
                    deadline = time.monotonic() + 180.0
                    while True:
                        state = str(getattr(uploaded, "state", "")).upper()
                        if state.endswith("ACTIVE"):
                            break
                        if state.endswith("FAILED"):
                            raise AstridError(
                                f"Gemini upload entered FAILED state: {upload_name}",
                                recovery_command="retry the upload; verify the media file is valid and accessible",
                            )
                        if time.monotonic() > deadline:
                            raise AstridError(
                                f"Gemini upload {upload_name} did not become ACTIVE within 180s (state={state!r})",
                                recovery_command="retry; if the issue persists, check the Gemini API status",
                            )
                        time.sleep(2.0)
                        uploaded = sdk_client.files.get(name=upload_name)
                    response = sdk_client.models.generate_content(
                        model=model,
                        contents=[uploaded, prompt],
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            response_schema=sanitized_schema,
                        ),
                    )
                    payload = json.loads(response.text)
                    _finish_debug_log(
                        debug_context,
                        provider="gemini",
                        model=model,
                        status="ok",
                        payload={
                            "attempt": attempt + 1,
                            "upload_name": upload_name,
                            "uploaded_media_mime_type": media_mime_type(part_path),
                            "sdk_response": _jsonable(response),
                            "parsed_payload": payload,
                        },
                    )
                    return payload
                except Exception as exc:
                    if attempt == 1 or not _is_transient_error(exc):
                        _finish_debug_log(
                            debug_context,
                            provider="gemini",
                            model=model,
                            status="error",
                            payload={
                                "attempt": attempt + 1,
                                "upload_name": upload_name,
                                "error": f"{type(exc).__name__}: {exc}",
                            },
                        )
                    if attempt == 1 or not _is_transient_error(exc):
                        raise
                    time.sleep(1.0)
                finally:
                    if upload_name:
                        try:
                            sdk_client.files.delete(name=upload_name)
                        except Exception:
                            pass
                    if audition is not None:
                        audition.cleanup()
            raise AstridError(
                "Gemini request exhausted retries",
                recovery_command="check your network connection and API key, then retry",
            )

    return _GeminiVideoClient()
