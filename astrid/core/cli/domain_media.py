"""Product media family CLI.

This module is the product parser for the ``media`` family: every verb is
**argument parsing plus delegation** through the composed
:class:`~astrid.sdk.client.AstridClient` (stamped onto every subparser by
:func:`astrid.core.cli.registration.register_product_commands`), and every
handler renders through the shared product output layer
(:mod:`astrid.core.cli.domain_output`) so the exact five-key JSON envelope,
concise human output, and stable exit codes stay aligned with the frozen SDK
contract.

Core media verbs include:

- ``import <path>`` — accepts **only files and folders**: a regular file routes
  to ``client.media.import_media_file`` (a decodable image, video or audio file
  imports through ``media-imports`` and returns the ``generation_id`` and
  ``variant_id`` it is placed by; any other file keeps the objects import and is
  reported **not placeable**) and a directory routes to
  ``client.media.import_directory`` (each file commits its own receipt and child
  key). A surrounding pair of quotes from a Windows "Copy as path" paste is
  stripped; any other path is a usage error before any SDK call;
- ``list`` — ``client.media.list`` (project-scoped, created_at then id);
- ``show <ref>`` — ``client.media.show`` by exact project-scoped media id
  (aliases resolve through the repository; cross-project ids are
  indistinguishable from missing);
- ``verify <ref>`` — ``client.media.verify`` with the required managed
  ``--realm managed_local`` (runtime-CAS verification; unsupported
  path-backed realms are rejected before any SDK call);
- ``relate`` — ``client.media.relate`` with ``--from``/``--to``/``--kind``
  restricted to the frozen five media relation kinds (``derived_from``,
  ``variant_of``, ``uses_as_input``, ``mask_for``, ``audio_for``) plus
  optional ``--ordinal``/``--metadata``.

- ``listen <ref>`` — ``GeminiClient.describe_media`` on one managed audio
  item's bytes with a blind, non-leading default QA prompt, paired with
  objective DSP telemetry (integrated loudness, loudness range, true peak,
  RMS envelope and spectral onset flux). Read-only: nothing is imported,
  moved or related.

The parser also mounts the reviewed runtime-owned nested ``references`` family
beneath ``media`` (``references: media references``): ``astrid media references <verb>``
embeds the references product parser (``astrid/core/cli/domain_references.py``)
so reference ``create/update/archive/associate/link/set-primary/list/show`` are
executable only beneath media. There is **no
top-level references family** (sense check SC30).

Handlers parse argv, delegate to the SDK or media service, and render the
returned envelope.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from astrid.core.cli.domain_output import print_result
from astrid.core.cli.registration import CommandSpec, register_product_commands
from astrid.core.contracts.errors import AstridError
from astrid.core.media import MediaProbeError, ffprobe_metadata_strict
from astrid.core.media_crop import DEFAULT_BAR_THRESHOLD
from astrid.core.media_trim import media_kind
from astrid.sdk.contracts import DomainResult, ErrorObject
from astrid.sdk.exceptions import ServiceError

__all__ = ["COMMANDS", "build_parser", "listen_media", "listen_telemetry"]

_FAMILY = "media"

REALMS: tuple[str, ...] = ("managed_local",)
"""The sole supported local media realm.

Local-v1 is ingest-only: runnable bytes are owned by the neutral runtime's
CAS.  The former path-backed realm was a persistent path authority and is
intentionally not part of the product parser.
"""

MEDIA_RELATION_KINDS: tuple[str, ...] = (
    "derived_from",
    "variant_of",
    "uses_as_input",
    "mask_for",
    "audio_for",
)
"""The frozen five media relation kinds (m1 decision artifact section 7)."""

DEFAULT_LISTEN_MODEL = "gemini-3.1-pro-preview"
"""The Gemini model ``media listen`` sends audio to by default."""

LISTEN_PROMPT = (
    "Listen to this audio in full, then describe only what you actually hear: "
    "the sound sources and how they are balanced, the texture and dynamics, "
    "and how the sound changes over time. Report what is audible and where, "
    "with timestamps. Do not assume any problem exists and do not judge "
    "quality unless you hear it."
)
"""The default QA prompt: blind and non-leading (no named flaw, no PASS/FAIL)."""

LISTEN_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "sources": {"type": "array", "items": {"type": "string"}},
        "observations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "seconds": {"type": "number"},
                    "note": {"type": "string"},
                },
                "required": ["seconds", "note"],
            },
        },
    },
    "required": ["summary"],
}
"""The JSON shape ``media listen`` asks the model to fill."""

_LISTEN_ANALYSIS_RATE = 48000
"""Mono analysis sample rate for the RMS envelope and onset flux."""

_LISTEN_RMS_WINDOW_SECONDS = 0.5
"""Window of one RMS-envelope sample."""

_LISTEN_FLUX_HOP_SECONDS = 0.05
"""Hop (and frame) of one spectral-onset-flux sample."""


def _parse_json_object(value: str) -> dict[str, Any]:
    """Parse a ``--metadata`` JSON object argument (usage error otherwise)."""
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid JSON object: {exc.msg}"
        ) from exc
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError("must be a JSON object")
    return parsed


def _strip_copy_path_quotes(value: str) -> str:
    """Drop the pair of quotes a Windows "Copy as path" paste wraps a path in."""
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        return value[1:-1]
    return value


def _existing_file_or_directory(value: str) -> str:
    """Accept only an existing regular file or directory (usage error else)."""
    value = _strip_copy_path_quotes(value)
    path = Path(value)
    if path.is_file() or path.is_dir():
        return value
    raise argparse.ArgumentTypeError(
        f"import accepts only an existing file or directory, got {value!r}"
    )


def _add_json_flag(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Print the exact SDK envelope (ok/data/error/receipt/idempotency_key).",
    )


def _add_idempotency_key(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument(
        "--idempotency-key",
        dest="idempotency_key",
        default=None,
        help="Caller idempotency key (a fresh key is generated when absent).",
    )


def _add_project_arg(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument(
        "--project",
        required=True,
        default=None,
        help="Owning project id or immutable slug.",
    )


def _add_realm_arg(
    subparser: argparse.ArgumentParser, *, required: bool, default: str | None
) -> None:
    subparser.add_argument(
        "--realm",
        choices=REALMS,
        required=required,
        default=default,
        help="Media realm to operate on "
        f"(choices: {', '.join(REALMS)}).",
    )


# -- handlers (one SDK call each, no domain rules) -------------------------


def _cmd_import(parsed: argparse.Namespace) -> int:
    path = Path(parsed.path)
    if path.is_dir():
        result = parsed.client.media.import_directory(
            project=parsed.project,
            directory=path,
            realm=parsed.realm,
            idempotency_key=parsed.idempotency_key,
            include=parsed.include,
            recursive=parsed.recursive,
            dry_run=parsed.dry_run,
        )
    else:
        result = parsed.client.media.import_media_file(
            project=parsed.project,
            path=path,
            realm=parsed.realm,
            idempotency_key=parsed.idempotency_key,
        )
    return print_result(result, as_json=parsed.json)


def _cmd_list(parsed: argparse.Namespace) -> int:
    filters = {
        name: value
        for name, value in (
            ("kind", parsed.kind),
            ("model", parsed.model),
            ("target", parsed.target),
            ("tag", parsed.tag),
        )
        if value is not None
    }
    if parsed.all:
        from astrid.sdk.contracts import DomainResult, ErrorObject
        from astrid.sdk.pagination import paged_rows

        rows = paged_rows(parsed.client.media.list, parsed.project, cursor=parsed.cursor, **filters)
        if rows is None:
            result = DomainResult.failure(ErrorObject(
                "unavailable", "Runtime project media listing could not be read to the end",
                {"project": str(parsed.project)}))
        else:
            # Same page shape as one page, with no further cursor.
            result = DomainResult.success([rows, None])
        return print_result(result, as_json=parsed.json)
    if parsed.cursor is not None:
        filters["cursor"] = parsed.cursor
    result = parsed.client.media.list(parsed.project, **filters)
    return print_result(result, as_json=parsed.json)


def _cmd_show(parsed: argparse.Namespace) -> int:
    result = parsed.client.media.show(parsed.project, parsed.ref)
    return print_result(result, as_json=parsed.json)


def _open_ref(value: str) -> object:
    """Decode a structured returned opening action, retaining plain ids."""
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return value
    if not isinstance(parsed, (dict, str)):
        raise argparse.ArgumentTypeError("open reference must be a JSON object or string id")
    return parsed


def _cmd_open(parsed: argparse.Namespace) -> int:
    result = parsed.client.media.open(
        parsed.project,
        parsed.ref,
        materialize=parsed.materialize,
        cache_root=parsed.cache_root,
        preview_bytes=parsed.preview_bytes,
        max_bytes=parsed.max_bytes,
    )
    return print_result(result, as_json=parsed.json)


def _cmd_verify(parsed: argparse.Namespace) -> int:
    kwargs = {
        "realm": parsed.realm,
        "idempotency_key": parsed.idempotency_key,
    }
    if parsed.location_id is not None:
        kwargs["location_id"] = parsed.location_id
    if parsed.locator is not None:
        kwargs["locator"] = parsed.locator
    result = parsed.client.media.verify(parsed.project, parsed.ref, **kwargs)
    return print_result(result, as_json=parsed.json)


def _cmd_relate(parsed: argparse.Namespace) -> int:
    relation: dict[str, Any] = {
        "from_media_id": parsed.from_media,
        "to_media_id": parsed.to_media,
        "kind": parsed.kind,
    }
    if parsed.ordinal is not None:
        relation["ordinal"] = parsed.ordinal
    if parsed.metadata is not None:
        relation["metadata"] = parsed.metadata
    result = parsed.client.media.relate(
        parsed.project,
        relations=[relation],
        idempotency_key=parsed.idempotency_key,
    )
    return print_result(result, as_json=parsed.json)


def _cmd_crop(parsed: argparse.Namespace) -> int:
    from astrid.core.media_crop import DEFAULT_BAR_THRESHOLD, crop_media

    if parsed.box is not None and parsed.bar_threshold is not None:
        print(
            "warning: --bar-threshold is ignored with --box (it only applies to --remove-bars)",
            file=sys.stderr,
        )
    result = crop_media(
        parsed.client,
        project=parsed.project,
        ref=parsed.ref,
        box=parsed.box,
        remove_bars=parsed.remove_bars,
        bar_threshold=DEFAULT_BAR_THRESHOLD if parsed.bar_threshold is None else parsed.bar_threshold,
        even=parsed.even,
        dry_run=parsed.dry_run,
        idempotency_key=parsed.idempotency_key,
        allow_no_bars=parsed.allow_no_bars,
    )
    code = print_result(result, as_json=parsed.json)
    audio = result.data.get("audio") if result.ok and isinstance(result.data, dict) else None
    if not parsed.json and isinstance(audio, dict) and audio.get("action") == "reencode":
        print(
            f"note: source audio codec {audio.get('codec')} cannot be copied into mp4; "
            "audio was re-encoded to AAC",
            file=sys.stderr,
        )
    return code


def _render_mask(result: Any) -> str:
    data = result.data
    lines = [data["object_id"], json.dumps(data["recipe"], ensure_ascii=False, sort_keys=True)]
    for sample in data.get("samples", []):
        changed = sample["changed_fraction"]
        change = "" if changed is None else f" ({changed:.1%} of mask pixels changed)"
        lines.append(f'{sample["seconds"]:.3f}s{change}')
    if "preview_path" in data:
        lines.append(data["preview_path"])
    return "\n".join(lines)


def _cmd_frame(parsed: argparse.Namespace) -> int:
    from astrid.core.media_frame import frame_media

    result = frame_media(
        parsed.client,
        project=parsed.project,
        ref=parsed.ref,
        at=parsed.at,
        dry_run=parsed.dry_run,
        idempotency_key=parsed.idempotency_key,
    )
    return print_result(result, as_json=parsed.json)


def _cmd_mask(parsed: argparse.Namespace) -> int:
    from astrid.core.media_mask import mask_media

    result = mask_media(
        parsed.client, project=parsed.project, name=parsed.name, ellipses=parsed.ellipse,
        boxes=parsed.box, grow=parsed.grow, size=parsed.size, invert=parsed.invert,
        mask_ref=parsed.mask, preview_on=parsed.preview_on, span=parsed.range,
        samples=parsed.samples,
    )
    return print_result(result, as_json=parsed.json, human_renderer=_render_mask)


def _cmd_thumbnail_backfill(parsed: argparse.Namespace) -> int:
    result = parsed.client.media.backfill_thumbnails(
        parsed.project,
        generation_id=parsed.generation_id,
        limit=parsed.limit,
        dry_run=parsed.dry_run,
    )
    return print_result(result, as_json=parsed.json)


def _cmd_variant_thumbnail_backfill(parsed: argparse.Namespace) -> int:
    result = parsed.client.media.backfill_variant_thumbnails(
        parsed.project,
        generation_id=parsed.generation_id,
        limit=parsed.limit,
        dry_run=parsed.dry_run,
    )
    return print_result(result, as_json=parsed.json)


def _cmd_timeline_thumbnail_backfill(parsed: argparse.Namespace) -> int:
    result = parsed.client.media.backfill_timeline_thumbnails(
        parsed.project,
        timeline=parsed.timeline,
        limit=parsed.limit,
        dry_run=parsed.dry_run,
    )
    return print_result(result, as_json=parsed.json)


# -- listen (multimodal audio QA) ------------------------------------------


def _failure(code: str, message: str, **details: Any) -> DomainResult[Any]:
    return DomainResult.failure(ErrorObject(code, message, dict(details)))


def _dbfs(amplitude: float) -> float | None:
    """A linear amplitude as dBFS, or ``None`` for digital silence."""
    if not math.isfinite(amplitude) or amplitude <= 0.0:
        return None
    return round(20.0 * math.log10(amplitude), 2)


def _ebur128_loudness(src: Path) -> dict[str, float | None]:
    """Integrated loudness, loudness range and true peak from ffmpeg's ebur128."""
    proc = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "info", "-i", str(src),
         "-filter_complex", "ebur128=peak=true", "-f", "null", "-"],
        capture_output=True, text=True, timeout=600,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg ebur128 failed: {(proc.stderr or '').strip()[-300:]}")
    summary = (proc.stderr or "").split("Summary:", 1)[-1]

    def _grab(label: str) -> float | None:
        match = re.search(rf"^\s*{label}:\s*(-?\d+(?:\.\d+)?)", summary, re.MULTILINE)
        return float(match.group(1)) if match else None

    return {
        "integrated_lufs": _grab("I"),
        "loudness_range_lu": _grab("LRA"),
        "true_peak_dbfs": _grab("Peak"),
    }


def _decode_mono(src: Path, sample_rate: int) -> Any:
    """Decode one audio stream to mono float32 samples at *sample_rate*."""
    proc = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(src),
         "-map", "0:a:0", "-ac", "1", "-ar", str(sample_rate), "-f", "f32le", "-"],
        capture_output=True, timeout=600,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()[-300:]
        raise RuntimeError(f"ffmpeg could not decode audio: {detail}")
    import numpy as np

    return np.frombuffer(proc.stdout, dtype="<f4")


def _rms_profile(samples: Any, sample_rate: int, window_seconds: float) -> list[dict[str, Any]]:
    """Per-window RMS in dBFS across the clip."""
    import numpy as np

    step = max(1, int(round(window_seconds * sample_rate)))
    profile = []
    for start in range(0, samples.size, step):
        chunk = samples[start:start + step]
        rms = float(np.sqrt(np.mean(np.square(chunk, dtype=np.float64)))) if chunk.size else 0.0
        profile.append({"seconds": round(start / sample_rate, 3), "rms_dbfs": _dbfs(rms)})
    return profile


def _onset_flux(samples: Any, sample_rate: int, hop_seconds: float) -> list[float]:
    """Positive spectral flux between consecutive Hann-windowed frames."""
    import numpy as np

    hop = max(1, int(round(hop_seconds * sample_rate)))
    window = np.hanning(hop)
    flux: list[float] = []
    previous = None
    for start in range(0, max(0, samples.size - hop + 1), hop):
        spectrum = np.abs(np.fft.rfft(samples[start:start + hop] * window))
        if previous is not None:
            flux.append(float(np.sum(np.maximum(spectrum - previous, 0.0))))
        previous = spectrum
    return flux


def _flux_summary(flux: list[float], hop_seconds: float) -> dict[str, Any]:
    """Onset count and peak of one flux series, with the times they fall on."""
    import numpy as np

    if not flux:
        return {"frames": 0, "mean": 0.0, "peak": 0.0, "peak_seconds": None, "onsets": []}
    values = np.asarray(flux, dtype=np.float64)
    threshold = float(values.mean() + values.std())
    onsets = [round((index + 1) * hop_seconds, 3)
              for index, value in enumerate(flux) if value > threshold]
    peak_index = int(values.argmax())
    return {
        "frames": len(flux),
        "mean": round(float(values.mean()), 4),
        "peak": round(float(values.max()), 4),
        "peak_seconds": round((peak_index + 1) * hop_seconds, 3),
        "onsets": onsets,
    }


def listen_telemetry(src: Path) -> dict[str, Any]:
    """Objective DSP telemetry for one audio file: loudness, envelope and onsets."""
    import numpy as np

    probe = ffprobe_metadata_strict(src)
    samples = _decode_mono(src, _LISTEN_ANALYSIS_RATE)
    rms = float(np.sqrt(np.mean(np.square(samples, dtype=np.float64)))) if samples.size else 0.0
    peak = float(np.max(np.abs(samples))) if samples.size else 0.0
    return {
        "duration_seconds": probe.duration_seconds,
        "sample_rate": probe.audio_sample_rate,
        "channels": probe.audio_channels,
        "codec": probe.audio_codec,
        "peak_dbfs": _dbfs(peak),
        "rms_dbfs": _dbfs(rms),
        "loudness": _ebur128_loudness(src),
        "rms_profile": _rms_profile(samples, _LISTEN_ANALYSIS_RATE, _LISTEN_RMS_WINDOW_SECONDS),
        "onset_flux": _flux_summary(
            _onset_flux(samples, _LISTEN_ANALYSIS_RATE, _LISTEN_FLUX_HOP_SECONDS),
            _LISTEN_FLUX_HOP_SECONDS,
        ),
    }


def _listen_client() -> Any:
    """The multimodal client ``media listen`` uses (Gemini; Vertex OAuth or API key)."""
    from astrid.core.util.llm_clients import build_gemini_client

    return build_gemini_client()


def listen_media(
    client: Any,
    *,
    project: str,
    ref: str,
    model: str = DEFAULT_LISTEN_MODEL,
    prompt: str | None = None,
    client_factory: Any = None,
) -> DomainResult[Any]:
    """Listen to one managed audio item with Gemini, paired with DSP telemetry.

    Read-only over the project: the source bytes are read, never imported,
    moved or related. The default prompt is blind and non-leading; a caller
    may override it with *prompt*. Short takes are padded by the client
    itself (``GeminiClient.describe_media``), so a <2 s SFX clip is audible.
    A missing or timed-out ffmpeg is reported as a structured ``unavailable``
    failure and the provider is never contacted.
    """
    if project is None:
        return _failure("validation_error", "media listen requires a project", field="project")
    shown = client.media.show(project, ref)
    if not shown.ok or not isinstance(shown.data, dict):
        return shown
    source = shown.data
    object_id = source.get("object_id")
    filename = str(source.get("filename") or source.get("stored_filename") or ref)
    if not isinstance(object_id, str):
        return _failure("protocol_error", "media row lacks object_id")
    if media_kind(str(source.get("media_type") or ""), filename) != "audio":
        return _failure("unsupported_operation", "listen supports audio media only",
                        media_type=source.get("media_type"))
    try:
        data = client.media.read_bytes(object_id)
    except (ServiceError, OSError) as exc:
        return _failure("unavailable", f"media bytes are unavailable: {exc}")
    question = prompt or LISTEN_PROMPT
    try:
        with tempfile.TemporaryDirectory(prefix="astrid-listen-") as tmp:
            src = Path(tmp) / f"source{Path(filename).suffix.lower() or '.flac'}"
            src.write_bytes(data)
            telemetry = listen_telemetry(src)
            gemini = (client_factory or _listen_client)()
            listening = gemini.describe_media(
                model=model,
                media_path=src,
                prompt=question,
                response_schema=LISTEN_RESPONSE_SCHEMA,
                duration_seconds=telemetry.get("duration_seconds"),
            )
    except (ValueError, MediaProbeError) as exc:
        return _failure("validation_error", str(exc))
    except (AstridError, RuntimeError) as exc:
        return _failure("unavailable", str(exc))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _failure("unavailable", f"audio measurement is unavailable: {exc}")
    return DomainResult.success({
        "media": {"object_id": object_id, "filename": filename,
                  "media_type": source.get("media_type"), "digest": source.get("digest")},
        "model": model,
        "prompt": question,
        "listening": listening,
        "telemetry": telemetry,
    })


def _render_listen(result: Any) -> str:
    data = result.data
    telemetry = data.get("telemetry") or {}
    loudness = telemetry.get("loudness") or {}
    lines = [
        f'{data["media"]["filename"]} — {data["model"]}',
        f'integrated {loudness.get("integrated_lufs")} LUFS, '
        f'LRA {loudness.get("loudness_range_lu")} LU, '
        f'true peak {loudness.get("true_peak_dbfs")} dBFS',
    ]
    listening = data.get("listening")
    if isinstance(listening, dict) and listening.get("summary"):
        lines.append(str(listening["summary"]))
    return "\n".join(lines)


def _cmd_listen(parsed: argparse.Namespace) -> int:
    result = listen_media(
        parsed.client,
        project=parsed.project,
        ref=parsed.ref,
        model=parsed.model,
        prompt=parsed.prompt,
        client_factory=_listen_client,
    )
    return print_result(result, as_json=parsed.json, human_renderer=_render_listen)


# -- parser ----------------------------------------------------------------


def _configure_import(subparser: argparse.ArgumentParser) -> None:
    _add_project_arg(subparser)
    subparser.add_argument(
        "path",
        type=_existing_file_or_directory,
        help=(
            "Existing file or directory to import (files/folders only); a decodable "
            "image, video or audio file is placed by its returned generation_id and "
            "variant_id, while any other file imports as a not-placeable object. "
            "Windows 'Copy as path' quotes are stripped."
        ),
    )
    _add_realm_arg(subparser, required=False, default="managed_local")
    _add_idempotency_key(subparser)
    subparser.add_argument("--include", action="append", default=None, metavar="GLOB",
                           help="Directory import: only files whose name or relative path matches GLOB (repeatable; default: every file).")
    subparser.add_argument("--dry-run", action="store_true",
                           help="Directory import: list the files and keys that would be imported; write nothing.")
    subparser.add_argument("--no-recursive", action="store_false", dest="recursive", default=True,
                           help="Directory import: do not descend into subdirectories.")
    _add_json_flag(subparser)
    subparser.set_defaults(handler=_cmd_import)


def _configure_list(subparser: argparse.ArgumentParser) -> None:
    _add_project_arg(subparser)
    subparser.add_argument("--kind", default=None, help="Exact generation kind filter.")
    subparser.add_argument("--model", default=None, help="Exact generation model filter.")
    subparser.add_argument("--placement", dest="target", default=None, help="Exact generation placement filter.")
    subparser.add_argument("--tag", default=None, help="Exact generation tag filter.")
    subparser.add_argument("--cursor", default=None, help="Continue from the next_cursor of a previous page.")
    subparser.add_argument("--all", action="store_true", help="Follow every cursor and print all rows as one page.")
    _add_json_flag(subparser)
    subparser.set_defaults(handler=_cmd_list)


def _configure_show(subparser: argparse.ArgumentParser) -> None:
    _add_project_arg(subparser)
    subparser.add_argument("ref", help="Exact project-scoped media id.")
    _add_json_flag(subparser)
    subparser.set_defaults(handler=_cmd_show)


def _configure_open(subparser: argparse.ArgumentParser) -> None:
    _add_project_arg(subparser)
    subparser.add_argument(
        "ref",
        type=_open_ref,
        help="Returned structured opening reference (JSON object) or exact project media id.",
    )
    subparser.add_argument(
        "--materialize",
        action="store_true",
        help="Write a verified bounded copy to a disposable local path.",
    )
    subparser.add_argument(
        "--cache-root",
        default=None,
        help="Optional directory for explicit materialization.",
    )
    subparser.add_argument(
        "--preview-bytes",
        type=int,
        default=16 * 1024,
        help="Maximum inline preview bytes (default: 16384).",
    )
    subparser.add_argument(
        "--max-bytes",
        type=int,
        default=10 * 1024 * 1024,
        help="Maximum bytes read/materialized (default: 10485760).",
    )
    _add_json_flag(subparser)
    subparser.set_defaults(handler=_cmd_open)


def _configure_verify(subparser: argparse.ArgumentParser) -> None:
    subparser.description = (
        "Verify every local location in the selected realm. Results are "
        "deterministic and per-location; use one selector for a precise retry."
    )
    _add_project_arg(subparser)
    subparser.add_argument("ref", help="Exact project-scoped media id.")
    _add_realm_arg(subparser, required=True, default=None)
    selector = subparser.add_mutually_exclusive_group()
    selector.add_argument(
        "--location-id",
        default=None,
        help="Verify only this exact media-location id.",
    )
    selector.add_argument(
        "--locator",
        default=None,
        help="Verify only this exact realm locator.",
    )
    _add_idempotency_key(subparser)
    _add_json_flag(subparser)
    subparser.set_defaults(handler=_cmd_verify)


def _configure_relate(subparser: argparse.ArgumentParser) -> None:
    _add_project_arg(subparser)
    subparser.add_argument(
        "--from",
        dest="from_media",
        required=True,
        help="Source media id for the relation edge.",
    )
    subparser.add_argument(
        "--to",
        dest="to_media",
        required=True,
        help="Target media id for the relation edge.",
    )
    subparser.add_argument(
        "--kind",
        choices=MEDIA_RELATION_KINDS,
        required=True,
        help="Frozen relation kind "
        f"(choices: {', '.join(MEDIA_RELATION_KINDS)}).",
    )
    subparser.add_argument(
        "--ordinal",
        type=int,
        default=None,
        help="Optional edge ordinal (default: 0).",
    )
    subparser.add_argument(
        "--metadata",
        type=_parse_json_object,
        default=None,
        help="Optional edge metadata as a JSON object.",
    )
    _add_idempotency_key(subparser)
    _add_json_flag(subparser)
    subparser.set_defaults(handler=_cmd_relate)


def _cmd_trim(parsed: argparse.Namespace) -> int:
    from astrid.core.media_trim import parse_range, trim_media

    try:
        start, end = parse_range(parsed.range)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    result = trim_media(
        parsed.client,
        project=parsed.project,
        ref=parsed.ref,
        start=start,
        end=end,
        dry_run=parsed.dry_run,
        idempotency_key=parsed.idempotency_key,
    )
    return print_result(result, as_json=parsed.json)


def _configure_trim(subparser: argparse.ArgumentParser) -> None:
    subparser.description = (
        "Trim one managed video to a time range into a NEW media item. The cut is "
        "frame-exact (video by frame, audio by sample). The source is untouched; the "
        "result is imported like 'media import' and linked to the source by a "
        "derived_from relation carrying the range."
    )
    _add_project_arg(subparser)
    subparser.add_argument("ref", help="Exact project-scoped source media id.")
    subparser.add_argument(
        "--range",
        dest="range",
        required=True,
        metavar="START,END",
        help="Seconds into the source: keep [START, END). END must be after START; "
        "both must fall on a frame at the source's frame rate.",
    )
    subparser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=False,
        help="Print the frame and sample bounds; import nothing.",
    )
    _add_idempotency_key(subparser)
    _add_json_flag(subparser)
    subparser.set_defaults(handler=_cmd_trim)


def _configure_crop(subparser: argparse.ArgumentParser) -> None:
    subparser.description = (
        "Crop one managed still image or video into a NEW media item. The source "
        "is untouched; the result is imported like 'media import' and linked to "
        "the source by a derived_from relation carrying the exact box."
    )
    _add_project_arg(subparser)
    subparser.add_argument("ref", help="Exact project-scoped source media id.")
    mode = subparser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--box",
        default=None,
        help="Crop rectangle X,Y,W,H in source pixels.",
    )
    mode.add_argument(
        "--remove-bars",
        dest="remove_bars",
        action="store_true",
        default=False,
        help="Detect near-black uniform bands on any edge and crop them away.",
    )
    subparser.add_argument(
        "--bar-threshold",
        dest="bar_threshold",
        type=int,
        default=None,
        metavar="0..255",
        help="Max channel value still counted as black for --remove-bars "
        f"(default: {DEFAULT_BAR_THRESHOLD}; ignored with --box).",
    )
    subparser.add_argument(
        "--allow-no-bars",
        dest="allow_no_bars",
        action="store_true",
        default=False,
        help="With --remove-bars: import an uncropped copy when no bars are found "
        "(otherwise nothing is imported and the command says so).",
    )
    subparser.add_argument(
        "--even",
        action="store_true",
        default=False,
        help="Round width and height down to even values (video encoders).",
    )
    subparser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=False,
        help="Print the box and output size; import nothing.",
    )
    _add_idempotency_key(subparser)
    _add_json_flag(subparser)
    subparser.set_defaults(handler=_cmd_crop)


def _configure_frame(subparser: argparse.ArgumentParser) -> None:
    subparser.description = (
        "Export one plain still frame of a managed media item at a time into a "
        "NEW media item, on the media's own clock (no timeline placement needed). "
        "The source is untouched; the result is imported and linked to the source "
        "by a derived_from relation carrying the time."
    )
    _add_project_arg(subparser)
    subparser.add_argument("ref", help="Exact project-scoped source media id.")
    subparser.add_argument(
        "--at",
        dest="at",
        required=True,
        type=float,
        metavar="SECONDS",
        help="Seconds into the source media at which to take the frame.",
    )
    subparser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=False,
        help="Validate the time and report the output size; import nothing.",
    )
    _add_idempotency_key(subparser)
    _add_json_flag(subparser)
    subparser.set_defaults(handler=_cmd_frame)


def _configure_listen(subparser: argparse.ArgumentParser) -> None:
    subparser.description = (
        "Listen to one managed audio item with Gemini and report what is "
        "audible, paired with objective DSP telemetry (integrated loudness, "
        "loudness range, true peak, RMS envelope and spectral onset flux). "
        "The default prompt is blind and non-leading; the source is never "
        "modified."
    )
    _add_project_arg(subparser)
    subparser.add_argument("ref", help="Exact project-scoped audio media id.")
    subparser.add_argument("--model", default=DEFAULT_LISTEN_MODEL,
                           help=f"Gemini model to listen with (default: {DEFAULT_LISTEN_MODEL}).")
    subparser.add_argument("--prompt", default=None,
                           help="Override the default blind, non-leading QA prompt.")
    _add_json_flag(subparser)
    subparser.set_defaults(handler=_cmd_listen)


def _configure_mask(subparser: argparse.ArgumentParser) -> None:
    _add_project_arg(subparser)
    subparser.add_argument("--name", help="Name to store in the mask recipe.")
    subparser.add_argument("--ellipse", action="append", default=[], metavar="CX,CY,RX,RY[,ROT_DEG]",
                           help="Fill an ellipse in working-frame pixels. Repeat for more shapes.")
    subparser.add_argument("--box", action="append", default=[], metavar="X,Y,W,H",
                           help="Fill a box in working-frame pixels. Repeat for more shapes.")
    subparser.add_argument("--grow", type=int, metavar="PX", help="Expand each shape by this margin.")
    subparser.add_argument("--size", metavar="WIDTHxHEIGHT", help="Working frame (default: 1024x576).")
    subparser.add_argument("--invert", action="store_true", help="Swap the white and black regions.")
    subparser.add_argument("--mask", metavar="MEDIA", help="Show the recipe for a stored mask, with an optional preview.")
    subparser.add_argument("--preview-on", metavar="MEDIA", help="Preview the mask over this image or video.")
    subparser.add_argument("--range", metavar="A,B", help="Video preview range in seconds.")
    subparser.add_argument("--samples", type=int, metavar="N", help="Number of video preview frames (default: 6).")
    _add_json_flag(subparser)
    subparser.set_defaults(handler=_cmd_mask)


def _configure_thumbnails(subparser: argparse.ArgumentParser) -> None:
    nested = subparser.add_subparsers(dest="thumbnail_command", required=True)
    backfill = nested.add_parser(
        "backfill",
        help="Extract missing Runtime Generation thumbnails through managed custody.",
    )
    _add_project_arg(backfill)
    backfill.add_argument(
        "--generation-id",
        default=None,
        help="Restrict the bounded scan to one Generation.",
    )
    backfill.add_argument(
        "--limit",
        type=int,
        default=50,
        choices=range(1, 101),
        metavar="1..100",
        help="Maximum Generations to scan (default: 50).",
    )
    backfill.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and extract eligibility without Runtime mutations.",
    )
    _add_json_flag(backfill)
    backfill.set_defaults(handler=_cmd_thumbnail_backfill)
    variants = nested.add_parser(
        "backfill-variants",
        help="Extract and attach source-correct posters for every visual variant.",
    )
    _add_project_arg(variants)
    variants.add_argument("--generation-id", default=None, help="Restrict the scan to one Generation.")
    variants.add_argument("--limit", type=int, default=100, choices=range(1, 501), metavar="1..500")
    variants.add_argument("--dry-run", action="store_true")
    _add_json_flag(variants)
    variants.set_defaults(handler=_cmd_variant_thumbnail_backfill)
    timeline = nested.add_parser(
        "backfill-timeline",
        help="Ensure missing source-frame thumbnails for a pinned canonical timeline.",
    )
    _add_project_arg(timeline)
    timeline.add_argument("--timeline", required=True, help="Canonical timeline id or slug.")
    timeline.add_argument("--limit", type=int, default=100, choices=range(1, 101), metavar="1..100")
    timeline.add_argument("--dry-run", action="store_true")
    _add_json_flag(timeline)
    timeline.set_defaults(handler=_cmd_timeline_thumbnail_backfill)


COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec(
        "import",
        help="Import one existing file or directory "
        "(files/folders only; one exact-media result per file).",
        configure=_configure_import,
    ),
    CommandSpec(
        "list",
        help="List every media row in a project (created_at then id).",
        configure=_configure_list,
    ),
    CommandSpec(
        "show",
        help="Show one media read model by exact project-scoped media id.",
        configure=_configure_show,
    ),
    CommandSpec(
        "open",
        help="Open one returned source, text, view, artifact, or definition reference.",
        configure=_configure_open,
    ),
    CommandSpec(
        "verify",
        help="Fingerprint-verify one realm location "
        "(missing/mutated bytes change zero rows).",
        configure=_configure_verify,
    ),
    CommandSpec(
        "relate",
        help="Materialize one media relation edge "
        "(frozen five kinds; constraints delegated to the service).",
        configure=_configure_relate,
    ),
    CommandSpec(
        "crop",
        help="Crop one still image or video into a new media item "
        "(--box X,Y,W,H or --remove-bars; source untouched).",
        configure=_configure_crop,
    ),
    CommandSpec(
        "trim",
        help="Trim one video to a frame-exact time range into a new media item "
        "(--range START,END; source untouched).",
        configure=_configure_trim,
    ),
    CommandSpec(
        "frame",
        help="Export one plain still frame of a media item at a time into a new "
        "media item (--at SECONDS; source untouched).",
        configure=_configure_frame,
    ),
    CommandSpec(
        "listen",
        help="Listen to one audio item with Gemini and report what is audible, "
        "with objective DSP telemetry (source untouched).",
        configure=_configure_listen,
    ),
    CommandSpec(
        "mask",
        help="Create a binary edit mask and preview its fit over project media.",
        configure=_configure_mask,
    ),
    CommandSpec(
        "thumbnails",
        help="Runtime-owned Generation thumbnail operations.",
        configure=_configure_thumbnails,
    ),
)


def build_parser(
    client: Any,
    *,
    reference_commands: Sequence[CommandSpec] = (),
) -> argparse.ArgumentParser:
    """Build the ``media`` product-family parser stamped with *client*.

    Register the media verbs and the manifest-declared
    nested ``references`` mount (``astrid media references <verb>``)
    embedded from the references product parser. There is no top-level
    references family.
    """
    def _configure_references(subparser: argparse.ArgumentParser) -> None:
        nested = subparser.add_subparsers(dest="reference_command", required=True)
        register_product_commands(
            nested, reference_commands, family="references", client=client
        )

    parser = argparse.ArgumentParser(
        prog="astrid media",
        description=(
            "Media import/list/show/verify/relate (product family); "
            "nested references beneath 'media references'."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    commands: tuple[CommandSpec, ...] = COMMANDS
    if reference_commands:
        commands = (
            *commands,
            CommandSpec(
                "references",
                help="Nested reference create/update/archive/associate/link/"
                "set-primary/list/show (manifest-owned mount).",
                configure=_configure_references,
            ),
        )
    register_product_commands(
        subparsers, commands, family=_FAMILY, client=client
    )
    return parser
