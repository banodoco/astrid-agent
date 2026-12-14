"""Attempt-local rendering of an SDK-admitted, immutable filmstrip snapshot."""
from __future__ import annotations

from astrid.pack_api import checkout_root

CHECKOUT_ROOT = checkout_root()

import hashlib
import json
import math
import os
import subprocess
import tempfile
import time
import zipfile
from collections.abc import Mapping
from copy import deepcopy
from fractions import Fraction
from pathlib import Path

from runtime_protocol.platform import durable_replace

from astrid.pack_api import build_manifest, write_manifest

from ._audio_cache import _cached_audio, _store_audio_cache
from .audio_analysis import AudioAnalysisError, analyze_audio, audio_analysis_identity
from .filmstrip_cards import (
    _attach_input_navigation,
    _navigation_usage,
    attach_frame_addresses,
    attach_input_audio_waveforms,
    build_filmstrip_pack,
)
from .filmstrip_options import filmstrip_options
from .inspection_contract import (
    canonical_clip_identity,
    compact_render_receipt,
    project_input_window,
)
from .provenance import snapshot_label
from .scene_only import execute_scene_only
from .shot_selector import resolve_shot_selector

_FILMSTRIP_CAPABILITY_ID = "rendering.timeline_visualize"
_MANAGED_COVERAGE_REASONS = frozenset(
    {"interval", "before_cut", "after_cut", "clip_first", "shot_midpoint"}
)


def _write_zip_atomic(destination: Path, source_root: Path) -> None:
    """Publish a complete bundle in one rename.

    The outer result manifest is the runtime publication marker, but callers
    can still inspect an attempt directory while a worker is running.  Build
    the zip beside its destination and replace it only after the archive has
    been closed and fsync'd, so an interrupted bundle can never look like a
    complete delivery (or be harvested with a truncated central directory).
    """

    destination = Path(destination)
    source_root = Path(source_root)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(source_root.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(source_root).as_posix())
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        durable_replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _asset_integrity_from_registry(
    registry,
    *,
    materialized_objects: Mapping[str, object] | None = None,
    materialized_root: Path | None = None,
) -> dict[str, dict[str, object]]:
    """Verify registry-local originals when an admitted path is available.

    Input inspection never invents a preview.  A registry entry is promoted to
    ``verified_original`` only after hashing its declared local file; digest
    declarations without a materialized file remain explicit unavailable
    placeholders.
    """
    if not isinstance(registry, Mapping):
        return {}
    assets = registry.get("assets") if isinstance(registry.get("assets"), Mapping) else registry
    result: dict[str, dict[str, object]] = {}
    for asset_id, raw in assets.items():
        if not isinstance(raw, Mapping):
            continue
        expected = raw.get("sha256") or raw.get("digest") or raw.get("content_sha256") or raw.get("content_hash") or raw.get("object_id")
        if isinstance(expected, str):
            expected = expected.removeprefix("sha256:")
        path_value = raw.get("file") or raw.get("path") or raw.get("local_path") or raw.get("source_path")
        path = Path(path_value).expanduser() if isinstance(path_value, str) and path_value else None
        # A local path alone is not ownership evidence.  Only a runtime
        # admitted digest paired with a managed object identity can become a
        # verified original; otherwise keep a truthful unverified placeholder.
        managed_id = (raw.get("media_id") or raw.get("object_id") or
                       raw.get("managed_media_id") or raw.get("runtime_object_id"))
        admitted = isinstance(expected, str) and bool(managed_id)
        # Host materialization uses extensionless, attempt-local paths. Resolve
        # those paths by the admitted object identity/digest rather than by
        # filename suffix.
        from_handoff = False
        if path is None and admitted and isinstance(materialized_objects, Mapping):
            for candidate in (str(managed_id), str(expected), f"sha256:{expected}"):
                value = materialized_objects.get(candidate)
                if isinstance(value, (str, Path)) and value:
                    path = Path(str(value)).expanduser()
                    from_handoff = True
                    break
        if from_handoff and materialized_root is not None:
            try:
                root = Path(materialized_root).expanduser().resolve(strict=True)
                if not path.resolve(strict=True).is_relative_to(root):
                    path = None
            except (OSError, ValueError):
                path = None
        if path is not None and path.is_file() and admitted:
            try:
                with path.open("rb") as stream:
                    observed = hashlib.file_digest(stream, "sha256").hexdigest()
            except OSError:
                observed = None
            if observed and observed == expected:
                result[str(asset_id)] = {"state": "verified_original", "observed_sha256": observed, "managed_id": str(managed_id), "path": str(path), "media_type": raw.get("type")}
            elif observed:
                result[str(asset_id)] = {"state": "tampered", "observed_sha256": observed, "expected_sha256": expected, "managed_id": str(managed_id), "path": str(path), "media_type": raw.get("type"), "reason": "registry digest mismatch"}
            else:
                result[str(asset_id)] = {"state": "unavailable", "expected_sha256": expected, "path": str(path), "media_type": raw.get("type"), "reason": "registry source could not be read"}
        else:
            reason = "managed source is not materialized in this attempt"
            if not admitted:
                reason = "registry lacks admitted digest and managed ownership identity"
            elif path is not None and not path.is_file():
                reason = "managed source is not materialized in this attempt"
            result[str(asset_id)] = {"state": "unavailable", "expected_sha256": expected, "media_type": raw.get("type"), "reason": reason}
    return result


def _filmstrip_managed_coverage(frame_index: Mapping[str, object]) -> dict[str, object]:
    """Project the verified frame index into the managed-output V1 shape.

    The frame index intentionally contains richer viewer-only coverage fields
    (boundary counts, page layout, and overview reason labels). Runtime
    managed outputs accept the stable sampling subset; retain exact frame
    bounds, density, step, and cards whenever their reason vocabulary is
    already part of that contract.
    """
    sampling = frame_index.get("sampling")
    coverage = frame_index.get("coverage")
    provenance = frame_index.get("provenance")
    if not isinstance(sampling, Mapping) or not isinstance(coverage, Mapping):
        raise ValueError("filmstrip frame index is missing canonical coverage")
    if not isinstance(provenance, Mapping):
        raise ValueError("filmstrip frame index is missing timing provenance")
    raw_fps = provenance.get("fps_rational")
    if (
        not isinstance(raw_fps, (list, tuple))
        or len(raw_fps) != 2
        or any(isinstance(value, bool) or not isinstance(value, int) or value <= 0 for value in raw_fps)
    ):
        raise ValueError("filmstrip frame index has invalid fps provenance")
    fps = Fraction(raw_fps[0], raw_fps[1])
    raw_window = coverage.get("window_seconds")
    if (
        not isinstance(raw_window, (list, tuple))
        or len(raw_window) != 2
        or any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in raw_window)
        or any(not math.isfinite(float(value)) for value in raw_window)
    ):
        raise ValueError("filmstrip coverage has an invalid rendered window")

    def frame_boundary(seconds: int | float) -> int:
        value = Fraction(str(seconds)) * fps
        return (value.numerator + value.denominator - 1) // value.denominator

    raw_mode = sampling.get("mode")
    requested_frame = sampling.get("requested_frame")
    resolved_at_frame = sampling.get("resolved_at_frame")
    exact_frame = (
        requested_frame
        if raw_mode == "exact_frame" and isinstance(requested_frame, int) and requested_frame >= 0
        else resolved_at_frame
        if raw_mode == "exact_frame" and isinstance(resolved_at_frame, int) and resolved_at_frame >= 0
        else None
    )
    if exact_frame is not None:
        # Do not round-trip an exact frame through decimal seconds: values such
        # as 428/30 can stringify just above the integer boundary and make
        # ceil(start) equal ceil(end).
        start, end = exact_frame, exact_frame + 1
    else:
        start, end = (frame_boundary(value) for value in raw_window)
    if start < 0 or end <= start:
        raise ValueError("filmstrip coverage has an empty rendered window")
    mode = sampling.get("mode")
    if mode == "overview":
        mode = "interval"
    if mode == "exact_frame":
        mode = "interval"
    if mode == "motion":
        # --view motion samples one picture cut; the Runtime's stable
        # vocabulary calls that cut sampling.  Its frame reasons ("motion",
        # "cut_tile") are not in that vocabulary, so cards stay in the frame
        # index only (see _MANAGED_COVERAGE_REASONS).
        mode = "cuts"
    if mode not in {"interval", "clips", "cuts", "shots"}:
        raise ValueError("filmstrip sampling mode is not managed-output compatible")
    managed_sampling: dict[str, object] = {
        "mode": mode,
        "range": {"start": start, "end": end},
    }
    # Exact-frame identity remains in the frozen frame-index/cards. The
    # managed-output V1 coverage envelope intentionally stays compatible with
    # Runtime's stable sampling schema, where the one-frame range is the
    # machine-readable exact-frame witness.
    raw_step = sampling.get("step_frames_rational")
    if (
        isinstance(raw_step, (list, tuple))
        and len(raw_step) == 2
        and all(isinstance(value, int) and not isinstance(value, bool) for value in raw_step)
        and raw_step[0] >= 0
        and raw_step[1] > 0
    ):
        managed_sampling["step_frames_rational"] = {
            "numerator": raw_step[0], "denominator": raw_step[1]
        }
    density = sampling.get("density")
    if isinstance(density, Mapping):
        density_mode, density_value = density.get("mode"), density.get("value")
        if (
            mode == "interval"
            and density_mode == "every_seconds"
            and isinstance(density_value, (int, float))
            and not isinstance(density_value, bool)
            and math.isfinite(float(density_value))
            and density_value > 0
        ):
            managed_sampling["every"] = density_value
        elif (
            mode == "interval"
            and density_mode == "every_frames"
            and isinstance(density_value, int)
            and not isinstance(density_value, bool)
            and density_value > 0
        ):
            managed_sampling["every_frames"] = density_value

    cards = frame_index.get("cards")
    if isinstance(cards, list):
        normalized_cards = []
        for card in cards:
            if not isinstance(card, Mapping):
                normalized_cards = []
                break
            reasons = card.get("sample_reasons")
            if (
                not isinstance(reasons, list)
                or not reasons
                or not all(isinstance(reason, str) for reason in reasons)
                or not set(reasons).issubset(_MANAGED_COVERAGE_REASONS)
            ):
                normalized_cards = []
                break
            frame = card.get("frame")
            time_seconds = card.get("time_seconds")
            if (
                isinstance(frame, bool)
                or not isinstance(frame, int)
                or frame < 0
                or isinstance(time_seconds, bool)
                or not isinstance(time_seconds, (int, float))
                or not math.isfinite(float(time_seconds))
                or time_seconds < 0
            ):
                normalized_cards = []
                break
            time_rational = card.get("time_rational")
            if (
                not isinstance(time_rational, (list, tuple))
                or len(time_rational) != 2
                or any(isinstance(value, bool) or not isinstance(value, int) for value in time_rational)
                or time_rational[0] < 0
                or time_rational[1] <= 0
            ):
                normalized_cards = []
                break
            normalized_cards.append(
                {
                    "frame": frame,
                    "time_seconds": time_seconds,
                    "time_rational": {
                        "numerator": time_rational[0],
                        "denominator": time_rational[1],
                    },
                    "sample_reasons": list(reasons),
                }
            )
        if normalized_cards:
            managed_sampling["cards"] = normalized_cards
    return {"sampling": managed_sampling}


def _filmstrip_output_contract(
    snapshot: Mapping[str, object],
    options: Mapping[str, object],
    video_digest: str,
    coverage: Mapping[str, object],
) -> dict[str, object]:
    """Return explicit lifecycle metadata for one derived filmstrip result."""

    capture_mode = (snapshot.get('metadata') or {}).get('selection') == 'composed_frame_capture'
    exact_inputs = {
        "render_run_id": snapshot["render_run_id"],
        "timeline_id": snapshot["timeline_id"],
        "video_digest": video_digest,
        "options": dict(options),
    }
    if capture_mode:
        exact_inputs["evidence_source"] = "composed_frame_capture"
    recipe = {
        "capability_id": _FILMSTRIP_CAPABILITY_ID,
        "view": "filmstrip",
        "exact_inputs": exact_inputs,
    }
    recipe_digest = "sha256:" + hashlib.sha256(
        json.dumps(recipe, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()
    provenance = {
        "render_run_id": snapshot["render_run_id"],
        "timeline_id": snapshot["timeline_id"],
        "video_digest": video_digest,
    }
    if capture_mode:
        provenance["evidence_source"] = "composed_frame_capture"
    return {
        "producer": {"capability_id": _FILMSTRIP_CAPABILITY_ID, "view": "filmstrip"},
        "provenance": provenance,
        "regeneration": {
            "available": True,
            "capability_id": _FILMSTRIP_CAPABILITY_ID,
            "source_refs": [] if capture_mode else [video_digest],
            "recipe_digest": recipe_digest,
            "exact_inputs": exact_inputs,
        },
        "coverage": _filmstrip_managed_coverage(coverage),
    }


def _rendered_timing(video: Path, fps) -> tuple[int, float]:
    """Return decoded frame extent and duration, not authored timeline length.

    A managed render can contain an explicit tail that is absent from the
    authored picture timeline. Filmstrip sampling must follow the bytes being
    reviewed.
    """
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
         "-show_entries", "stream=nb_read_frames,nb_frames,duration,r_frame_rate",
         "-of", "json", str(video)],
        capture_output=True, text=True, check=False,
    )
    if probe.returncode:
        raise ValueError("Unable to probe rendered video duration: " + probe.stderr[-1000:])
    try:
        payload = json.loads(probe.stdout)
        stream = payload["streams"][0]
        try:
            frames = int(stream.get("nb_read_frames") or stream.get("nb_frames") or 0)
        except (TypeError, ValueError):
            frames = 0
        format_info = payload.get("format") or {}
        duration_value = stream.get("duration") or format_info.get("duration") or 0
        try:
            duration = float(duration_value)
        except (TypeError, ValueError):
            duration = 0.0
    except (ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError) as exc:
        raise ValueError("Rendered video duration probe was invalid.") from exc
    if frames <= 0 and duration <= 0:
        raise ValueError("Rendered video has no usable duration.")
    if frames <= 0:
        frames = max(1, math.ceil(duration * float(fps)))
    if duration <= 0:
        duration = frames / float(fps)
    return frames, duration


def _rendered_frame_count(video: Path, fps) -> int:
    """Return the decoded video-frame count for compatibility with callers."""
    return _rendered_timing(video, fps)[0]


def _align_snapshot_to_render(snapshot: dict, video: Path) -> None:
    """Make the review snapshot describe the actual rendered composition.

    The authored timeline remains authoritative for shot/script identity.  If
    the render is longer, represent its unowned tail explicitly as a black
    render tail rather than pretending it belongs to the last shot.
    """
    from fractions import Fraction

    fps = Fraction(*snapshot["fps_rational"])
    rendered_frames, decoded_duration = _rendered_timing(video, fps)
    metadata = snapshot.get("metadata")
    authored_frames = int(
        metadata.get("authored_duration_frames")
        if isinstance(metadata, Mapping) and metadata.get("authored_duration_frames") is not None
        else snapshot.get("duration_frames") or 0
    )
    # Keep the complete admitted input clock before adapting presentation
    # metadata to decoded output. The legacy ``clips`` list remains clamped so
    # rendered cards cannot point past EOF; input lanes consume this frozen
    # copy and therefore retain authored clips after a short render.
    input_clips = deepcopy(snapshot.get("clips") or [])
    input_extent_frames = max([
        authored_frames,
        *(int(item.get("end_frame", 0)) for item in input_clips if isinstance(item, Mapping)),
    ])
    snapshot.setdefault("metadata", {})["input_extent_frames"] = input_extent_frames
    snapshot["metadata"]["input_extent_seconds"] = input_extent_frames / float(fps)
    snapshot["input_clips"] = input_clips
    snapshot["metadata"]["asset_integrity"] = _asset_integrity_from_registry(snapshot.get("registry"))
    from .render_clock import RenderClock
    clock = RenderClock(snapshot)
    if (snapshot.get("metadata") or {}).get("timeline_range") is not None:
        if rendered_frames != clock.end - clock.start:
            raise ValueError('Rendered video duration disagrees with its timeline range; rerender the timeline.')
        rendered_end = clock.end
    else:
        rendered_end = rendered_frames
    snapshot["duration_frames"] = rendered_end
    snapshot.setdefault("metadata", {})["rendered_duration_frames"] = rendered_frames
    snapshot["metadata"]["rendered_duration_seconds"] = decoded_duration
    snapshot["metadata"]["authored_duration_frames"] = authored_frames
    snapshot["metadata"]["authored_duration_seconds"] = authored_frames / float(fps)
    snapshot["metadata"]["duration_basis"] = "rendered_video"
    # Authored clips and proven shot occurrences cannot own frames beyond the
    # authored clock. Clamp both clocks to the decoded render EOF so no label
    # leaks into the excess region or points past a shorter materialization.
    for clip in snapshot.get("clips", []):
        start = min(max(int(clip.get("start_frame", 0)), 0), authored_frames, rendered_end)
        end = min(max(int(clip.get("end_frame", rendered_end)), 0), authored_frames, rendered_end)
        clip["start_frame"], clip["end_frame"] = start, max(start, end)
        if clip.get("duration") is not None:
            clip["duration"] = max(0.0, (clip["end_frame"] - start) / float(fps))
    clamped_occurrences = []
    for occurrence in snapshot.get("occurrences", []):
        start = min(max(int(occurrence.get("start_frame", 0)), 0), authored_frames, rendered_end)
        end = min(max(int(occurrence.get("end_frame", 0)), 0), authored_frames, rendered_end)
        if end <= start:
            continue
        item = dict(occurrence, start_frame=start, end_frame=end,
                    start=start / float(fps), end=end / float(fps))
        clamped_occurrences.append(item)
    snapshot["occurrences"] = clamped_occurrences
    clamped_scripts = []
    for script in snapshot.get("scripts", []):
        start = min(max(float(script.get("start", 0)), 0.0), rendered_end / float(fps))
        end = min(max(float(script.get("end", 0)), 0.0), rendered_end / float(fps))
        if end > start:
            clamped_scripts.append(dict(script, start=start, end=end))
    snapshot["scripts"] = clamped_scripts
    tail_start = min(max(authored_frames, 0), rendered_end)
    tail = None
    if tail_start < rendered_end:
        tail = {
            "id": "__rendered_tail__",
            "label": "Unmapped rendered tail",
            "status": "unmapped",
            "mapping_status": "unmapped",
            "start_frame": tail_start,
            "end_frame": rendered_end,
            "start_seconds": tail_start / float(fps),
            "end_seconds": rendered_end / float(fps),
        }
        snapshot["unmapped_regions"] = [tail]
        snapshot.setdefault("clips", []).append({
            "id": tail["id"], "label": tail["label"], "status": tail["status"],
            "mapping_status": tail["mapping_status"], "at": tail["start_seconds"],
            "duration": tail["end_seconds"] - tail["start_seconds"],
            "start_frame": tail_start, "end_frame": rendered_end,
            "track": "picture", "kind": "render_tail", "clipType": "render_tail",
            "render_tail": True,
        })
    else:
        snapshot["unmapped_regions"] = []
    snapshot["metadata"]["rendered_tail"] = tail


def _materialized_asset_files(registry_path) -> dict[str, str]:
    """``{asset key: local file}`` from the host-materialized registry (audio lanes read these)."""
    if not registry_path:
        return {}
    try:
        registry = json.loads(Path(registry_path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    assets = registry.get("assets") if isinstance(registry, Mapping) else None
    if not isinstance(assets, Mapping):
        return {}
    return {
        str(key): str(entry["file"])
        for key, entry in assets.items()
        if isinstance(entry, Mapping) and isinstance(entry.get("file"), str) and Path(entry["file"]).is_file()
    }


def _execute_scene_only(args, authority):
    return execute_scene_only(args, authority, label_snapshot=snapshot_label)


def execute_filmstrip(args, *, authority=None):
    started_at = time.time()
    if getattr(args, "view", None) == "diff":
        # Diff is a separate immutable-bundle consumer.  Do not enter the
        # filmstrip/composed-capture authority path or consult Runtime/current
        # head state for either revision.
        from .revision_diff import execute_revision_diff

        return execute_revision_diff(args)
    if args.filmstrip_authority:
        authority_value = args.filmstrip_authority
        try:
            parsed_authority = json.loads(authority_value)
        except json.JSONDecodeError:
            authority_path = Path(authority_value).expanduser()
            try:
                parsed_authority = json.loads(authority_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError("filmstrip authority must be JSON or a host handoff path") from exc
        if isinstance(parsed_authority, str):
            authority_path = Path(parsed_authority).expanduser()
            try:
                parsed_authority = json.loads(authority_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError("filmstrip authority handoff is not valid JSON") from exc
        authority = parsed_authority
    if not isinstance(authority, dict) or authority.get('mode') not in {'filmstrip', 'composed_capture', 'scene_only'}:
        raise ValueError('Rendered filmstrips require managed SDK admission.')
    if authority.get("mode") == "scene_only":
        return _execute_scene_only(args, authority)
    capture_mode = (
        authority.get('mode') == 'composed_capture'
        or authority.get('frame_source') == 'composed_capture'
    )
    snapshot = authority.get('capture_snapshot' if capture_mode else 'filmstrip_snapshot')
    if not isinstance(snapshot, dict) or snapshot.get('project_slug') != args.project_slug:
        raise ValueError('Filmstrip authority does not match the project.')
    video = None if capture_mode else args.rendered_video
    if capture_mode:
        digest = str(authority.get('capture_identity') or snapshot.get('video_digest') or '')
        if not digest:
            raise ValueError('Composed frame capture authority has no composition identity.')
        if authority.get('include_media'):
            video = getattr(args, 'rendered_video', None)
            if video is None or not video.is_file():
                raise ValueError('include_media requires an admitted rendered video attachment.')
            with video.open('rb') as stream:
                attached_digest = 'sha256:' + hashlib.file_digest(stream, 'sha256').hexdigest()
            expected_attached_digest = authority.get('video_digest')
            if attached_digest != expected_attached_digest:
                raise ValueError('Materialized include_media video does not match its admitted digest.')
    else:
        if video is None or not video.is_file():
            raise ValueError('Admitted rendered video was not materialized.')
        with video.open('rb') as stream:
            digest = 'sha256:' + hashlib.file_digest(stream, 'sha256').hexdigest()
        if digest != authority.get('video_digest') or digest != snapshot.get('video_digest'):
            from .inspection_contract import render_status
            status = render_status(
                lifecycle='succeeded',
                output={'available': True, 'digest': digest, 'run_id': snapshot.get('render_run_id')},
                expected_digest=str(authority.get('video_digest') or snapshot.get('video_digest') or ''),
                project=args.project_slug,
            )
            error = ValueError('Materialized rendered video does not match admitted digest.')
            # Preserve a typed status payload for the generic host while retaining
            # ValueError compatibility for standalone executor callers.
            error.details = {'inspection_status': status, 'next_actions': status.get('next_actions', [])}
            raise error
    values = vars(args).copy()
    values['range'] = args.range_value
    options = filmstrip_options(values)
    snapshot = deepcopy(snapshot)
    options["shot"] = resolve_shot_selector(options.get("shot"), snapshot)
    frame_provider = None
    if capture_mode:
        if options.get('include_media') and video is None:
            raise ValueError(
                'include_media is unavailable for composed frame capture without an exact managed video attachment.'
            )
        options['frame_extension'] = 'png'
        from .composed_frame import RemotionFrameProvider
        timeline_path = getattr(args, 'timeline', None)
        assets_path = getattr(args, 'assets_registry', None)
        if timeline_path is None or assets_path is None:
            raise ValueError('Composed frame capture did not receive the materialized timeline and registry.')
        frame_provider = RemotionFrameProvider(
            snapshot,
            timeline_path=timeline_path,
            assets_path=assets_path,
            theme_path=getattr(args, 'theme_path', None),
            project_dir=Path(os.environ.get('ASTRID_REMOTION_PROJECT_DIR') or (CHECKOUT_ROOT / 'remotion')),
            materialized_root=getattr(args, 'materialized_root', None),
            materialized_objects=getattr(args, 'materialized_objects', None),
        )
    # Older/unit-test authorities may omit the timing envelope.  Real managed
    # renders always carry it; leave incomplete test authorities untouched so
    # their admission checks remain focused on digest verification.
    if not capture_mode and snapshot.get("fps_rational") and snapshot.get("duration_frames"):
        _align_snapshot_to_render(snapshot, video)
    # The frozen authority intentionally omits filesystem locators. The host
    # hands this subprocess the verified, attempt-local object map separately;
    # project it into inspection metadata without changing canonical registry
    # identity or publishing those locators as durable state.
    if isinstance(snapshot.get("registry"), Mapping):
        snapshot.setdefault("metadata", {})["asset_integrity"] = _asset_integrity_from_registry(
            snapshot.get("registry"),
            materialized_objects=getattr(args, "materialized_objects", None),
            materialized_root=getattr(args, "materialized_root", None),
        )
    revision_label = snapshot_label(snapshot)
    out_root = args.out.expanduser().resolve()
    if capture_mode:
        analysis = {
            'schema_version': 1, 'analysis_version': 'astrid.audio-analysis.v1',
            'analysis_identity': audio_analysis_identity(digest, None, None, status='not_analyzed'),
            'status': 'not_analyzed', 'render_digest': digest,
            'waveform': {'levels': []}, 'quiet_gaps': [],
            'speech': {'status': 'no_transcript', 'phrases': []},
            'coverage': {'state': 'not_analyzed', 'reason': 'composed frame capture has no audio render'},
        }
    else:
        analysis_settings = authority.get('audio_analysis_settings')
        analysis = _cached_audio(out_root.parent, digest, analysis_settings)
        if analysis is None:
            try:
                analysis = analyze_audio(video, render_digest=digest, settings=analysis_settings)
                _store_audio_cache(out_root.parent, digest, analysis_settings, analysis)
            except AudioAnalysisError as exc:
                # A malformed/unsupported stream is useful evidence, not permission to
                # invent a waveform.  Keep the filmstrip itself usable and make the
                # failure visible in the sidecar/index.
                analysis = {
                    'schema_version': 1, 'analysis_version': 'astrid.audio-analysis.v1',
                    'analysis_identity': audio_analysis_identity(
                        digest, None, analysis_settings, status='analysis_error'
                    ),
                    'status': 'analysis_error', 'render_digest': digest,
                    'error': str(exc), 'waveform': {'levels': []}, 'quiet_gaps': [],
                    'speech': {'status': 'no_transcript', 'phrases': []},
                    'coverage': {'state': 'analysis_error'},
                }
    if not capture_mode and 'fps_rational' in snapshot and 'duration_frames' in snapshot:
        from .render_clock import RenderClock
        analysis = RenderClock(snapshot).project_audio_analysis(analysis)
    existing_audio = snapshot.get('audio') if isinstance(snapshot.get('audio'), dict) else {}
    if isinstance(existing_audio.get('speech'), dict):
        analysis['speech'] = existing_audio['speech']
    if 'fps_rational' in snapshot and 'duration_frames' in snapshot:
        snapshot['audio'] = analysis
    pack_root = out_root / 'filmstrip-view'
    if pack_root.exists() and any(pack_root.iterdir()):
        raise ValueError(f'evidence pack output is not empty: {pack_root}')
    try:
        result = build_filmstrip_pack(out_root=pack_root, video_path=video,
                                      snapshot=snapshot, options=options,
                                      frame_provider=frame_provider,
                                      asset_files=_materialized_asset_files(getattr(args, 'assets_registry', None)),
                                      revision_label=revision_label)
    except BaseException as operation_error:
        if frame_provider is not None:
            try:
                frame_provider.close(force=True)
            except BaseException as cleanup_error:
                raise operation_error from cleanup_error
        raise
    else:
        if frame_provider is not None:
            # Release the provider's lease while the shared owner remains
            # paused behind its bounded idle-expiry timer.
            frame_provider.close()
    if video is not None:
        media_record = result.get('frame_index', {}).get('media')
        if isinstance(media_record, dict):
            media_record['source_digest'] = authority.get('video_digest')
            media_run = authority.get('render_run_id') if capture_mode else snapshot.get('render_run_id')
            if media_run:
                media_record['render_run_id'] = media_run
    if isinstance(result.get('frame_index'), dict):
        try:
            persisted_index = compact_render_receipt(result['frame_index'], snapshot, pack_root)
            attach_frame_addresses(persisted_index, snapshot, result['frame_index']['cards'], frame_provider=frame_provider)
        except (KeyError, TypeError, ValueError):
            persisted_index = result['frame_index']
        (pack_root / 'frame-index.json').write_text(
            json.dumps(persisted_index, ensure_ascii=True, separators=(',', ':')), encoding='utf-8'
        )
    (pack_root / 'render-snapshot.json').write_text(
        json.dumps(snapshot, indent=2, ensure_ascii=False), encoding='utf-8')
    # Timing is measured here, inside the executor, and travels inside the
    # bundle (timing.json) because the host settles only the bundle; the
    # client adds queued_s = started_at - its own request time.
    composed_at = time.time()
    capture_started_at, capture_ended_at = result.get('capture_window', (composed_at, composed_at))
    timing = {
        'started_at': round(started_at, 3),
        'capture_started_at': round(capture_started_at, 3),
        'capture_ended_at': round(capture_ended_at, 3),
        'capture_s': round(capture_ended_at - capture_started_at, 3),
        'compose_s': round(composed_at - capture_ended_at, 3),
        'total_s': round(composed_at - started_at, 3),
        'frames': len(result.get('cards') or []),
        'tiles': ((result.get('frame_index') or {}).get('contact') or {}).get('tiles'),
        'view': options.get('view') or 'filmstrip',
        'resolution': options.get('resolution'),
        'evidence_source': 'composed_capture' if capture_mode else 'render_extract',
    }
    (pack_root / 'timing.json').write_text(json.dumps(timing, sort_keys=True), encoding='utf-8')
    findings = result.get('findings') or []
    if findings:
        (pack_root / 'findings.txt').write_text('\n'.join(findings) + '\n', encoding='utf-8')
    files = sorted(p for p in pack_root.rglob('*') if p.is_file())
    png_paths = [Path(path) for path in result['paths'].get('png') or []]
    primary_png = png_paths[0].relative_to(pack_root).as_posix() if png_paths else None
    entrypoints = {'frames': 'frame-index.json', 'markdown': 'filmstrip.md'}
    if png_paths:
        entrypoints['png'] = primary_png
    manifest = build_manifest(
        kind='timeline_filmstrip', created='1970-01-01T00:00:00Z',
        inputs={'render_run_id': snapshot['render_run_id'], 'video_digest': digest,
                'timeline_id': snapshot['timeline_id'], 'options': options,
                'request': options.get('request'),
                'analysis_identity': analysis.get('analysis_identity'),
                'media': result.get('frame_index', {}).get('media'),
                'audio_sidecar': result.get('frame_index', {}).get('audio_sidecar')},
        outputs=[{'path': p.relative_to(pack_root).as_posix(), 'type': 'file',
                  'role': 'result', 'is_primary': p.relative_to(pack_root).as_posix() == primary_png,
                  'label': p.relative_to(pack_root).as_posix()} for p in files],
        entrypoints=entrypoints,
        timeline_ids=[snapshot['timeline_id']],
        request=options.get('request'),
    )
    manifest_path = pack_root / 'manifest.json'
    write_manifest(manifest_path, manifest)
    bundle = out_root / 'filmstrip-bundle.zip'
    _write_zip_atomic(bundle, pack_root)
    # The generic pack host treats ``{out}/manifest.json`` as the universal
    # result receipt.  The filmstrip's own manifest intentionally lives inside
    # ``filmstrip-view/`` because it is part of the self-contained bundle, so
    # writing only that nested manifest leaves an admitted task queued forever
    # (the host reports "missing result manifest receipt").  Publish a small
    # host receipt at the assigned output root and keep the domain manifest
    # nested and authoritative for offline evidence verification.
    output_contract = _filmstrip_output_contract(
        snapshot,
        options,
        digest,
        result["frame_index"],
    )

    def _receipt_entry(name: str, path: Path, *, role: str = "auxiliary", primary: bool = False) -> dict:
        relative = path.relative_to(out_root).as_posix()
        return {
            "name": name,
            "path": relative,
            "content_hash": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
            "bytes": path.stat().st_size,
            "role": role,
            "is_primary": primary,
            # Runtime disallows temporary primary outputs.  Keep the existing
            # bundle primary while the auxiliary nested manifest follows the
            # derived-artifact temporary lifecycle.
            "durability": "durable" if primary else "temporary",
            **output_contract,
        }

    # Keep the host receipt small and self-contained.  The bundle is the
    # canonical delivery artifact; it contains the nested manifest, static
    # PNG/Markdown pages, and (when requested) the verified video.
    # Publishing the same large members individually would expand the inline
    # settlement beyond the runtime request limit and duplicate the bundle.
    write_manifest(
        out_root / "manifest.json",
        build_manifest(
            kind="timeline_filmstrip_result",
            created="1970-01-01T00:00:00Z",
            inputs={
                "render_run_id": snapshot["render_run_id"],
                "timeline_id": snapshot["timeline_id"],
                "video_digest": digest,
                "request": options.get("request"),
            },
            request=options.get("request"),
            outputs=[
                _receipt_entry("filmstrip_manifest", pack_root / "manifest.json"),
                _receipt_entry("filmstrip_bundle", bundle, role="result", primary=True),
            ],
        ),
    )
    # Keep the read-only result envelope explicit about the identities that
    # the host can publish to CAS.  These are content locators, not local-path
    # authority and not a mutation receipt.  Entrypoints stay relative to the
    # assigned result root so both the disposable attempt and a rehydrated
    # bundle can resolve them without guessing from filenames.
    host_manifest = out_root / "manifest.json"
    manifest_digest = "sha256:" + hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    bundle_digest = "sha256:" + hashlib.sha256(bundle.read_bytes()).hexdigest()
    host_manifest_digest = "sha256:" + hashlib.sha256(host_manifest.read_bytes()).hexdigest()
    identity = {
        "render": {
            "render_run_id": snapshot["render_run_id"],
            "timeline_id": snapshot["timeline_id"],
            "video_digest": digest,
        },
        "manifest": {
            "kind": "timeline_filmstrip",
            "content_hash": manifest_digest,
        },
        "host_receipt": {
            "kind": "timeline_filmstrip_result",
            "content_hash": host_manifest_digest,
        },
        "bundle": {"content_hash": bundle_digest},
    }
    cas = {
        "filmstrip_manifest": manifest_digest,
        "filmstrip_bundle": bundle_digest,
    }
    if not capture_mode:
        cas["rendered_video"] = digest
    entrypoints = {
        "manifest": "filmstrip-view/manifest.json",
        "frame_index": "filmstrip-view/frame-index.json",
        "bundle": "filmstrip-bundle.zip",
    }
    if primary_png:
        entrypoints["png"] = f"filmstrip-view/{primary_png}"
    entrypoints["markdown"] = "filmstrip-view/filmstrip.md"
    finished_at = time.time()
    timing['compose_s'] = round(finished_at - capture_ended_at, 3)
    timing['total_s'] = round(finished_at - started_at, 3)
    return {'returncode': 0, 'run_root': str(out_root),
            'manifest_path': str(manifest_path), 'timeline_ids': [snapshot['timeline_id']],
            'snapshot_label': result.get('snapshot_label') or snapshot_label(snapshot),
            'identity': identity, 'cas': cas, 'entrypoints': entrypoints,
            'request': options.get('request'), 'timing': timing,
            'outputs': {'pack_root': str(pack_root), 'manifest_path': str(manifest_path),
                        'identity': identity, 'cas': cas, 'entrypoints': entrypoints,
                        'snapshot_label': result.get('snapshot_label') or snapshot_label(snapshot),
                        'request': options.get('request'), 'timing': timing,
                        **result['paths'], 'pages': result['paths']['png'],
                        'primary_page': (result['paths']['png'] or [None])[0],
                        'findings': findings,
                        'filmstrip_bundle': str(bundle)}}
