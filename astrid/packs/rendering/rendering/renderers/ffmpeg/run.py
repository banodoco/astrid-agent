#!/usr/bin/env python3
"""FFmpeg renderer and raw rendering-protocol v1 command adapter."""

from __future__ import annotations

from astrid.pack_api import checkout_root

CHECKOUT_ROOT = checkout_root()

import argparse
import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack  # noqa: E402
from dataclasses import asdict, replace
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from astrid.pack_api import load_registry
from astrid.pack_api import write_json_atomic
from astrid.core.media import MediaProbe, MediaProbeError, ffprobe_metadata_strict
from astrid.core.rendering.artifacts import validate_render_result
from astrid.core.rendering.assets import AssetMaterializer, managed_asset_digest  # noqa: E402
from astrid.core.rendering.contracts import SCHEMA_VERSION
from astrid.core.rendering.contracts import AudioOwnership, RenderProfile, RenderRequest, RenderResult, SupportReport, VideoArtifact
from astrid.core.rendering.errors import (
    RendererException,
    make_renderer_error,
    raise_invalid_artifact_error,
    raise_unsupported_error,
)
from astrid.packs.rendering.rendering.renderers.ffmpeg import audio_reactive_colour
from astrid.packs.rendering.rendering.renderers.ffmpeg import elements as element_pass
from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter
from astrid.packs.rendering.rendering.renderers.ffmpeg.command import (
    TextOverlaySpec,
    build_render_command,
    timeline_canvas,
)
from astrid.packs.rendering.rendering.renderers.ffmpeg.support import (
    ALTERNATIVE_BACKENDS,
    BACKEND_ID,
    BACKEND_VERSION,
)
from astrid.packs.rendering.rendering.renderers.ffmpeg.support import (
    support as strict_support,
)
from astrid.packs.rendering.rendering.renderers.remotion import run as remotion_backend
from astrid.packs.rendering.rendering.renderers.ffmpeg.text import (
    _parse_fades,
    _text_window,
    rasterize_text_clip,
)

def _input_path(raw_path: str, workspace: Path) -> Path:
    candidate = Path(raw_path).expanduser()
    return (candidate if candidate.is_absolute() else workspace / candidate).resolve()


def _window_for_assembly(timeline_data: dict[str, Any], request: RenderRequest) -> dict[str, Any]:
    """Apply the former three.js window algebra before assembling its clips.

    The derived clip times are already local. Source-window metadata belongs
    in provenance, not in this compositor's input (which must not apply it a
    second time). Keep the declared duration for empty and trailing gaps.
    """
    from astrid.packs.rendering.rendering.renderers.threejs.run import _window_timeline

    result = _window_timeline(timeline_data, request)
    if request.window is not None:
        result["metadata"] = {key: value for key, value in result["metadata"].items()
                              if not key.startswith("source_window_")}
    return result


def _file_registry(materializer: AssetMaterializer) -> dict[str, Any]:
    """Project verified managed objects into the assembler's local-file input.

    Keep the managed identity beside the private path so an element adapter
    can verify the same bytes. This registry is never a published source of
    timeline authority; the original request remains the provenance input.
    """
    from astrid.core.timeline import _ASSET_ENTRY_ALLOWED

    assets = {}
    for key, asset in materializer.assets.items():
        metadata = asset.metadata
        entry = {field: value for field, value in metadata.items() if field in _ASSET_ENTRY_ALLOWED}
        entry.update(file=str(asset.local_path),
                     media_id=metadata.get("object_id") or metadata.get("media_id"),
                     content_sha256=managed_asset_digest(metadata).removeprefix("sha256:"))
        media_type = metadata.get("media_type") or metadata.get("mime_type") or metadata.get("content_type")
        if media_type is not None:
            entry["type"] = media_type
        assets[key] = entry
    return {"assets": assets}


def _text_overlay_specs(
    timeline_data: Mapping[str, Any],
    *,
    rasterize_dir: Path,
) -> tuple[TextOverlaySpec, ...]:
    """Rasterize every text clip and return the caller-ordered overlay specs.

    Ordering follows TextOverlaySpec's contract: track array order, then
    ``at``, then clip index; later entries composite on top. Fades come from
    ``_parse_fades`` — the same reader strict support already ran — and
    windows from ``_text_window``. No text clips -> ``()``.
    """
    if not any(
        isinstance(clip, Mapping) and clip.get("clipType") == "text"
        for clip in timeline_data.get("clips", [])
    ):
        return ()
    width, height, _fps = timeline_canvas(timeline_data)
    track_order = {
        str(track.get("id")): index
        for index, track in enumerate(timeline_data.get("tracks", []))
        if isinstance(track, Mapping)
    }
    text_clips = sorted(
        (
            (index, clip)
            for index, clip in enumerate(timeline_data.get("clips", []))
            if isinstance(clip, Mapping) and clip.get("clipType") == "text"
        ),
        key=lambda item: (
            track_order.get(str(item[1].get("track")), len(track_order)),
            float(item[1].get("at", 0) or 0),
            item[0],
        ),
    )
    specs: list[TextOverlaySpec] = []
    for order, (_index, clip) in enumerate(text_clips):
        dest = rasterize_dir / f"text-{order}.png"
        rasterize_text_clip(clip, width, height, dest)
        at, end = _text_window(clip)
        fade_in, fade_out = _parse_fades(clip.get("effects"))
        specs.append(
            TextOverlaySpec(
                path=str(dest),
                at=at,
                end=end,
                fade_in=fade_in,
                fade_out=fade_out,
            )
        )
    return tuple(specs)


def support(request: RenderRequest, *, workspace: Path) -> SupportReport:
    """Load request files and delegate to the fail-closed evaluator."""

    evidence: list[dict[str, Any]] = []

    def record_probe(path: Path) -> MediaProbe:
        resolved = Path(path).resolve()
        before = _probe_identity(resolved)
        result = ffprobe_metadata_strict(resolved)
        if before == _probe_identity(resolved):
            evidence.append({"identity": before, "probe": asdict(result)})
        return result

    report = _support_with_probe(request, workspace=workspace, probe=record_probe)
    return replace(report, features={**report.features, "input_probes_json": json.dumps(evidence, separators=(",", ":"))})


def _probe_identity(path: Path) -> list[Any]:
    stat = path.stat()
    return [str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_dev, stat.st_ino]



def _support_with_probe(request: RenderRequest, *, workspace: Path, probe) -> SupportReport:
    if "review" in request.metadata:
        try:
            review = json.loads(request.metadata["review"])
            if not isinstance(review, dict):
                raise ValueError("review must contain a JSON object")
            if not isinstance(review.get("shots", []), list):
                raise ValueError("review shots must be an array")
            speech = review.get("speech") or {}
            if not isinstance(speech, dict) or not isinstance(speech.get("phrases", []), list):
                raise ValueError("review speech phrases must be an array")
            from astrid.packs.rendering.rendering.renderers.ffmpeg.command import _review_intervals

            _review_intervals(review, 1, 1)
        except (ValueError, TypeError, OverflowError) as exc:
            return _support_load_failure(f"Invalid review overlay: {exc}")
    timeline_path = _input_path(request.timeline_path, workspace)
    assets_path = (_input_path(request.assets_registry_path, workspace)
                   if request.assets_registry_path is not None else timeline_path.parent / "assets.json")
    try:
        timeline_data = json.loads(timeline_path.read_text(encoding="utf-8"))
        if not isinstance(timeline_data, dict):
            raise ValueError("timeline must contain a JSON object")
        if request.materialized_root is not None and request.assets_registry_path is not None:
            with AssetMaterializer(
                assets_path, materialized_root=request.materialized_root,
                materialized_objects=request.materialized_objects,
                allow_derived_files=True, reuse_materialized_paths=True,
            ) as materializer:
                assets = _file_registry(materializer)
        else:
            assets = load_registry(assets_path) if request.assets_registry_path is not None else {"assets": {}}
        timeline_data = _window_for_assembly(timeline_data, request)
    except Exception as exc:  # noqa: BLE001
        return _support_load_failure(str(exc) or type(exc).__name__)
    config = dict(request.backend_config.get(BACKEND_ID, {}))
    config.pop("input_probes_json", None)
    config.pop("active_pack_order", None)  # Service-supplied provenance, not a render option.
    try:
        remotion = element_pass.remotion_config(config)
    except (TypeError, ValueError) as exc:
        return _support_load_failure(str(exc))
    config.pop("remotion", None)  # Host-supplied settings for the element pass.
    localized = replace(request, timeline_path=str(timeline_path), assets_registry_path=str(assets_path), window=None,
                        materialized_root=None, materialized_objects={},
                        backend_config={**request.backend_config, BACKEND_ID: config,
                                        **({remotion_backend.BACKEND_ID: remotion} if remotion else {})})
    element_claim, element_resolution_problem = _element_claim_of()
    return strict_support(
        localized,
        timeline_data,
        assets,
        probe=probe,
        element_runtime_problem=_element_runtime_problem,
        element_claim=element_claim,
        element_resolution_problem=element_resolution_problem,
        python_runtime_problem=python_adapter.runtime_problem,
    )


def _element_claim_of() -> tuple[Callable[[Mapping[str, Any]], Any], Callable[[Mapping[str, Any]], str | None]]:
    """A clip's renderer claim and resolution problem, resolving the registry once per support check."""
    lookup = element_pass._ElementLookup(None)
    return (lambda clip: element_pass.renderer_for(clip, lookup=lookup),
            lambda clip: element_pass.clip_resolution_problem(clip, lookup=lookup))


def _element_runtime_problem() -> str | None:
    """Why the element pass cannot start Remotion here; ``None`` when it can."""
    from astrid.core.rendering.remotion_runtime import remotion_runtime_status

    status = remotion_runtime_status()
    return None if status.available else (status.reason or "the Remotion runtime is unavailable")


def _support_load_failure(reason: str) -> SupportReport:
    return SupportReport(
        schema_version=SCHEMA_VERSION,
        supported=False,
        reasons=[reason],
        features={
            "media_only": False,
            "full_timeline": True,
            "windows": False,
            "sequential_audio": True,
            "audio_reactive_colour": False,
            "text_overlay": False,
            "fade_envelope": False,
            "whole_media": False,
            "whole_media_optimization": False,
            "stream_copy": False,
            "concat_copy": False,
            "static_image_overlay": False,
            "element_pass": False,
            "audio_ownership": AudioOwnership.NONE.value,
        },
        alternatives=list(ALTERNATIVE_BACKENDS),
        backend=BACKEND_ID,
        backend_version=BACKEND_VERSION,
    )


def _required(value: Any, label: str) -> Any:
    if value is None:
        raise RuntimeError(f"ffprobe did not report {label}")
    return value


def _profile_from_probe(
    probe: MediaProbe,
    ownership: AudioOwnership,
    *,
    requested: RenderProfile | None = None,
) -> RenderProfile:
    """The profile an output declares: the requested one for a bounce, else the probed picture's."""

    if requested is not None and requested.is_audio_only:
        # A bounce has no picture stream to read a profile from; it is the mix
        # the request asked for, and nothing else.
        if probe.has_video_stream or not probe.has_audio_stream:
            raise RuntimeError(
                "the audio-only bounce did not contain exactly its rendered audio stream"
            )
        return requested
    if not probe.has_video_stream:
        raise RuntimeError("ffprobe did not report a video stream")
    if ownership is AudioOwnership.RENDERED and not probe.has_audio_stream:
        raise RuntimeError("rendering.ffmpeg media output did not contain its rendered audio")
    if ownership is not AudioOwnership.RENDERED and probe.has_audio_stream:
        raise RuntimeError("rendering.ffmpeg visual-only output unexpectedly contained audio")
    audio_layout = probe.audio_channel_layout
    if audio_layout is None and probe.audio_channels == 2:
        audio_layout = "stereo"
    elif audio_layout is None and probe.audio_channels == 1:
        audio_layout = "mono"
    return RenderProfile(
        width=_required(probe.width, "video width"),
        height=_required(probe.height, "video height"),
        fps_rational=_required(probe.fps_rational, "video frame rate"),
        time_base=_required(probe.time_base, "video time base"),
        container=_required(probe.container, "container"),
        video_codec=_required(probe.video_codec, "video codec"),
        video_profile=probe.video_profile,
        video_level=probe.video_level,
        pixel_format=_required(probe.pixel_format, "pixel format"),
        audio_codec=(
            _required(probe.audio_codec, "audio codec")
            if ownership is AudioOwnership.RENDERED
            else None
        ),
        audio_sample_rate=(
            _required(probe.audio_sample_rate, "audio sample rate")
            if ownership is AudioOwnership.RENDERED
            else None
        ),
        audio_channel_layout=(
            _required(audio_layout, "audio channel layout")
            if ownership is AudioOwnership.RENDERED
            else None
        ),
        duration_tolerance=1,
    )


def _duration_frames(probe: MediaProbe, profile: RenderProfile) -> int:
    if probe.duration_rational is not None:
        duration = Fraction(*probe.duration_rational)
    elif probe.duration_seconds is not None:
        duration = Fraction(str(probe.duration_seconds))
    else:
        raise RuntimeError("ffprobe did not report a video duration")
    frames = duration * Fraction(*profile.fps_rational)
    return max(1, int(frames + Fraction(1, 2)))


def _protocol_render(request: RenderRequest, *, workspace: Path) -> RenderResult:
    from astrid.core.pack.discovery import pack_discovery_scope

    with pack_discovery_scope(), ExitStack() as lifecycle:
        source_window = request.window
        slice_origins: dict[str, Mapping[str, Any]] = {}
        if source_window is not None or request.assets_registry_path is None or request.materialized_root is not None:
            # Validate the original request before writing invocation-private
            # inputs. A missing registry means an empty registry, never a
            # search for mutable ambient project assets.
            report = support(request, workspace=workspace)
            if not report.supported:
                raise_unsupported_error(
                    backend=BACKEND_ID, message="FFmpeg does not support this render request",
                    recovery_command="resolve the reported support reasons and retry",
                    details={"reasons": report.reasons, "features": report.features},
                )
            private = Path(lifecycle.enter_context(TemporaryDirectory(prefix=".ffmpeg-inputs-", dir=workspace)))
            if source_window is not None:
                timeline = json.loads(_input_path(request.timeline_path, workspace).read_text(encoding="utf-8"))
                write_json_atomic(private / "timeline.json", _window_for_assembly(timeline, request))
                # The clips this slice cut are known here and only here.
                from astrid.core.rendering.service import RenderService

                slice_origins = RenderService._window_origins(timeline, source_window)
                request = replace(request, timeline_path=str(private / "timeline.json"), window=None)
            if request.assets_registry_path is None:
                write_json_atomic(private / "assets.json", {"assets": {}})
                request = replace(request, assets_registry_path=str(private / "assets.json"))
            elif request.materialized_root is not None:
                materializer = lifecycle.enter_context(AssetMaterializer(
                    _input_path(request.assets_registry_path, workspace),
                    materialized_root=request.materialized_root,
                    materialized_objects=request.materialized_objects,
                    allow_derived_files=True, staging_parent=private,
                ))
                write_json_atomic(private / "assets.json", _file_registry(materializer))
                request = replace(request, assets_registry_path=str(private / "assets.json"),
                                  materialized_root=str(materializer.staging_dir), materialized_objects={})
        result = _render_in_discovery_scope(request, workspace=workspace, slice_origins=slice_origins)
        if source_window is not None:
            result.backend_fragments[BACKEND_ID]["source_window"] = source_window.to_dict()
        return result


def _render_in_discovery_scope(
    request: RenderRequest,
    *,
    workspace: Path,
    slice_origins: Mapping[str, Mapping[str, Any]] | None = None,
) -> RenderResult:
    # Probe evidence is scoped to this render. File identity includes resolved
    # path and stat metadata so edits between renders cannot reuse stale data.
    probe_cache: dict[tuple[Any, ...], MediaProbe] = {}
    # The service hands off only probe observations, never a support decision.
    # Re-evaluate the timeline and registry; changed inputs miss this cache.
    try:
        evidence = json.loads(request.backend_config.get(BACKEND_ID, {}).get("input_probes_json", "[]"))
        if not isinstance(evidence, list):
            evidence = []
    except (TypeError, ValueError):
        evidence = []
    for entry in evidence:
        try:
            identity = entry["identity"]
            path = Path(identity[0])
            if identity != _probe_identity(path.resolve()):
                continue
            values = dict(entry["probe"])
            for name in ("fps_rational", "time_base", "duration_rational"):
                if values.get(name) is not None:
                    values[name] = tuple(values[name])
            probe_cache[tuple(identity)] = MediaProbe(**values)
        except (IndexError, KeyError, TypeError, ValueError, OSError):
            continue  # Missing/stale observations always fall back to a fresh probe.

    def probe_once(path: Path) -> MediaProbe:
        resolved = Path(path).resolve()
        key = tuple(_probe_identity(resolved))
        if key not in probe_cache:
            probe_cache[key] = ffprobe_metadata_strict(resolved)
        return probe_cache[key]

    report = _support_with_probe(request, workspace=workspace, probe=probe_once)
    if not report.supported:
        raise_unsupported_error(
            backend=BACKEND_ID,
            message="FFmpeg does not support this render request",
            recovery_command="resolve the reported support reasons and retry",
            details={"reasons": report.reasons, "features": report.features},
        )
    element_windows: list[dict[str, Any]] = []
    if report.features.get("element_pass") is True:
        # Remotion renders the element clips into alpha intermediates; the
        # rest of this render composes a media-only timeline that uses them.
        timeline_data = json.loads(_input_path(request.timeline_path, workspace).read_text(encoding="utf-8"))
        assets_file = _input_path(str(request.assets_registry_path), workspace)
        request, element_windows = element_pass.resolve_element_clips(
            replace(request, timeline_path=str(_input_path(request.timeline_path, workspace)),
                    assets_registry_path=str(assets_file)),
            workspace=workspace,
            timeline_data=timeline_data,
            assets=load_registry(assets_file),
            config=element_pass.remotion_config(request.backend_config.get(BACKEND_ID, {})),
        )
        report = _support_with_probe(request, workspace=workspace, probe=probe_once)
        if not report.supported:
            raise_unsupported_error(
                backend=BACKEND_ID,
                message="FFmpeg does not support the timeline after its element pass",
                recovery_command="resolve the reported support reasons and retry",
                details={"reasons": report.reasons, "features": report.features},
            )

    ownership = AudioOwnership(str(report.features["audio_ownership"]))
    timeline_path = _input_path(request.timeline_path, workspace)
    if request.assets_registry_path is None:
        raise ValueError("rendering.ffmpeg requires an assets registry")
    assets_path = _input_path(request.assets_registry_path, workspace)
    specialization_spec: audio_reactive_colour.AudioReactiveColourSpec | None = None
    if report.features.get("audio_reactive_colour") is True:
        timeline_data = json.loads(timeline_path.read_text(encoding="utf-8"))
        registry = load_registry(assets_path)
        specialization_spec = audio_reactive_colour.match_and_validate(
            timeline_data,
            registry,
            assets_path,
        )
        if specialization_spec is None:
            raise RuntimeError(
                "audio-reactive support evidence did not produce a specialization spec"
            )

    outputs_dir = workspace / "outputs"
    from astrid.packs.rendering.shared.rendering_backend import (
        _alpha_output_name,
        _canonical_profile,
        _remotion_mux_profile,
        _review_output_profile,
    )

    alpha = report.features.get("alpha") is True
    if alpha:
        request = replace(request, output_name=_alpha_output_name(request.output_name))
    if request.profile is None and (alpha or report.features.get("review_overlay") is True):
        settings = element_pass.remotion_config(request.backend_config.get(BACKEND_ID, {}))
        theme = settings.get("theme_path")
        canonical = _canonical_profile(timeline_path, load_registry(assets_path),
                                       _input_path(theme, workspace) if theme is not None else None)
        profile = (_review_output_profile(canonical, alpha=alpha)[0]
                   if report.features.get("review_overlay") is True
                   else _remotion_mux_profile(canonical, alpha=True))
        request = replace(request, profile=profile)
    output_path = outputs_dir / request.output_name
    outputs_dir.mkdir(parents=True, exist_ok=True)
    output_path.unlink(missing_ok=True)
    audio_only = request.profile is not None and request.profile.is_audio_only
    render_path = "audio_only" if audio_only else "filter_graph"
    try:
        if specialization_spec is not None:
            audio_reactive_colour.render(specialization_spec, output_path)
        else:
            with TemporaryDirectory(
                prefix="astrid-ffmpeg-text-overlays-"
            ) as overlay_tmp:
                timeline_data = json.loads(
                    timeline_path.read_text(encoding="utf-8")
                )
                # A bounce writes no picture, so no text is rasterized for it.
                text_overlays = (
                    ()
                    if audio_only
                    else _text_overlay_specs(
                        timeline_data, rasterize_dir=Path(overlay_tmp)
                    )
                )
                argv = build_render_command(
                    request,
                    workspace,
                    text_overlays=text_overlays,
                    scratch_dir=Path(overlay_tmp),
                    support_report=report,
                    slice_origins=slice_origins,
                )
                if not audio_only:
                    if "concat" in argv[: argv.index("-i") + 1]:
                        render_path = "concat_copy"
                    elif argv[argv.index("-c:v") + 1] == "copy":
                        render_path = "stream_copy"
                subprocess.run(argv, check=True)
        try:
            probe = ffprobe_metadata_strict(output_path)
            probed_profile = _profile_from_probe(probe, ownership, requested=request.profile)
        except (MediaProbeError, RuntimeError) as exc:
            raise_invalid_artifact_error(
                backend=BACKEND_ID,
                message=f"FFmpeg output could not be validated: {exc}",
                recovery_command=("rerun rendering.ffmpeg in a fresh invocation workspace"),
                details={"error_type": type(exc).__name__},
            )
        declared_profile = request.profile or probed_profile
        if (
            request.profile is not None
            and request.profile.time_base is not None
            and probed_profile.time_base is not None
            and tuple(request.profile.time_base) != tuple(probed_profile.time_base)
        ):
            # Support accepted an alias time base (1/90000); the MP4 timescale
            # is a muxer detail, so report what was actually written.
            declared_profile = replace(declared_profile, time_base=probed_profile.time_base)
        duration_frames = _duration_frames(probe, declared_profile)
        backend_provenance = remotion_backend._render_provenance_payload(
            project_dir=CHECKOUT_ROOT / "remotion",
            composition_id="TimelineComposition",
            theme_path=None,
            active_theme=None,
            registry_state={"hash": None, "reason": (
                "element clips were rendered by rendering.remotion; see element_windows"
                if element_windows else "rendering.ffmpeg uses no Remotion elements")},
            active_pack_order=request.backend_config.get(BACKEND_ID, {}).get("active_pack_order"),
            stage_summary={"root": None, "effects": []},
        )
        fragment: dict[str, Any] = {
            "renderer": "ffmpeg",
            "renderer_version": BACKEND_VERSION,
            "support_evidence": report.features,
            "render_path": render_path,
            **backend_provenance,
        }
        if element_windows:
            fragment["element_windows"] = element_windows
        if specialization_spec is not None:
            markers = [
                {
                    "frame": event.frame,
                    "color": event.color,
                    "id": event.event_id,
                }
                for event in specialization_spec.events
            ]
            specialization_fragment = {
                "id": audio_reactive_colour.ADAPTER_ID,
                "markers": markers,
                "event_count": len(specialization_spec.events),
                "frame_count": specialization_spec.total_frames,
                "fps": specialization_spec.fps,
                "marker_sha256": specialization_spec.marker_sha256,
            }
            fragment["specialization"] = specialization_fragment
        video = VideoArtifact.from_file(
            path=output_path,
            workspace_root=workspace,
            profile=declared_profile,
            duration_frames=duration_frames,
            audio=ownership,
        )
        result = RenderResult(
            schema_version=SCHEMA_VERSION,
            video=video,
            audio_ownership=ownership,
            backend_fragments={BACKEND_ID: fragment},
            normalization=[],
            logs=[f"rendering.ffmpeg render path: {render_path}"],
            metadata=request.metadata,
        )
        validate_render_result(
            result,
            expected_profile=declared_profile,
            workspace_root=workspace,
        )
        return result
    except BaseException:
        output_path.unlink(missing_ok=True)
        raise


def _load_request(path: Path) -> RenderRequest:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise TypeError("render request must contain a JSON object")
    return RenderRequest.from_dict(payload).for_backend(BACKEND_ID)


def _write_failure(result_path: Path, exc: BaseException, *, kind: str) -> None:
    if isinstance(exc, RendererException):
        error_kind = exc.error.kind
        message = exc.error.message
        recovery = exc.error.recovery_command
        details = exc.error.details
    else:
        error_kind = kind
        message = str(exc) or type(exc).__name__
        recovery = None
        details = {"error_type": type(exc).__name__}
    error = make_renderer_error(
        error_kind,
        backend=BACKEND_ID,
        message=message,
        recovery_command=recovery,
        details=details,
    )
    write_json_atomic(result_path, error.to_dict())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("verb", choices=("render", "support"))
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        request_path = args.request.resolve(strict=True)
        result_path = args.result.resolve()
        if request_path == result_path:
            raise ValueError("--request and --result must be different paths")
        request = _load_request(request_path)
    except (
        OSError,
        ValueError,
        TypeError,
        json.JSONDecodeError,
        RendererException,
    ) as exc:
        _write_failure(args.result.resolve(), exc, kind="protocol")
        return 0

    try:
        workspace = request_path.parent
        response: RenderResult | SupportReport
        if args.verb == "support":
            response = support(request, workspace=workspace)
        else:
            response = _protocol_render(request, workspace=workspace)
        write_json_atomic(result_path, response.to_dict())
    except RendererException as exc:
        _write_failure(result_path, exc, kind=exc.error.kind)
    except FileNotFoundError as exc:
        _write_failure(result_path, exc, kind="binary_missing")
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        _write_failure(result_path, exc, kind="protocol")
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        _write_failure(result_path, exc, kind="internal")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "BACKEND_ID",
    "BACKEND_VERSION",
    "main",
    "support",
]
