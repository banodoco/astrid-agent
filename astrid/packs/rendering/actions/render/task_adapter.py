"""Pack-owned task adapter for the real timeline MP4 renderer.

The bridge's ``render_export`` task is admitted with a frozen timeline
snapshot.  This adapter turns that snapshot back into the two concrete input
files expected by the canonical ``rendering.render`` executor, invokes the
existing renderer, and returns one universal result manifest.  It deliberately
does not synthesize a placeholder video or fall back to the visualization
renderer: missing inputs and renderer failures remain typed task failures.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
import tempfile
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, cast

from astrid.core.env_vars import ASTRID_REMOTION_PROJECT_DIR
from astrid.core.execution.executor.runner import ExecutorRunRequest, run_executor
from astrid.core.rendering.routing import choose_renderer, remotion_requirements
from astrid.core.rendering.routing import remotion_routing_reasons as remotion_routing_reasons
from astrid.pack_api import load_default_registry, require_runtime_materialized_file

_LOG = logging.getLogger(__name__)

PACK_ID = "rendering.render"
FAMILY = "render_export"
# The worker owns backend selection. FFmpeg assembles admitted clip renderers;
# only browser-backed windows or a whole-film Remotion fallback need the
# server-owned capture runtime. This is fixed policy, never a task parameter.
FFMPEG_SELECTOR = "rendering.ffmpeg"
REMOTION_SELECTOR = "rendering.remotion"
DEFAULT_OUTPUT_NAME = "render.mp4"
_MAX_DEADLINE_SECONDS = 60 * 60
_FORBIDDEN_CALLER_PARAMS = frozenset({"engine", "backend", "backend_config", "project_dir"})


class RenderExportRefused(RuntimeError):
    """Raised when an admitted render cannot be executed safely."""


@dataclass(frozen=True, slots=True)
class RenderExportExecutionContext:
    """Cooperative execution controls shared by local and HTTP workers.

    The renderer remains a synchronous library call, so cancellation and the
    deadline are checked at every adapter boundary and progress is emitted at
    bounded phase transitions.  A transport worker can use ``progress`` to
    heartbeat the live attempt without coupling this pack to HTTP.
    """

    deadline_at: float
    cancelled: Callable[[], bool] = lambda: False
    progress: Callable[[Mapping[str, Any]], None] = lambda _payload: None

    @classmethod
    def bounded(
        cls,
        *,
        deadline_seconds: float = 30 * 60,
        cancelled: Callable[[], bool] | None = None,
        progress: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> "RenderExportExecutionContext":
        if not isinstance(deadline_seconds, (int, float)) or isinstance(deadline_seconds, bool):
            raise RenderExportRefused("render_export deadline_seconds must be numeric")
        if deadline_seconds <= 0 or deadline_seconds > _MAX_DEADLINE_SECONDS:
            raise RenderExportRefused(
                f"render_export deadline_seconds must be in (0, {_MAX_DEADLINE_SECONDS}]"
            )
        return cls(
            deadline_at=time.monotonic() + float(deadline_seconds),
            cancelled=cancelled or (lambda: False),
            progress=progress or (lambda _payload: None),
        )

    def check(self, phase: str) -> None:
        if self.cancelled():
            raise RenderExportRefused(f"render_export cancelled during {phase}")
        if time.monotonic() >= self.deadline_at:
            raise RenderExportRefused(f"render_export deadline exceeded during {phase}")

    def report(self, phase: str, percent: int) -> None:
        self.check(phase)
        self.progress({"phase": phase, "percent": max(0, min(100, int(percent)))})


def _require_string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RenderExportRefused(f"render_export {field} must be a non-empty string")
    return value.strip()


def _digest_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _digest_value(value: object) -> str:
    if not isinstance(value, str):
        raise RenderExportRefused("render_export asset digest must be a string")
    digest = value.removeprefix("sha256:")
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise RenderExportRefused("render_export asset digest is invalid")
    return digest


def _asset_extension(asset: Mapping[str, Any]) -> str:
    mime = asset.get("type") or asset.get("mime_type")
    guessed = mimetypes.guess_extension(str(mime)) if isinstance(mime, str) else None
    return guessed or ".bin"


def _stage_managed_registry(
    *,
    registry: Mapping[str, Any],
    materialized_objects: Mapping[str, str | Path | bytes],
    materialized_root: Path,
    inputs_dir: Path,
    context: RenderExportExecutionContext,
) -> Mapping[str, Any]:
    assets = registry.get("assets")
    if not isinstance(assets, Mapping):
        raise RenderExportRefused("render_export timeline registry assets are invalid")
    staged_assets = inputs_dir / "assets"
    staged_assets.mkdir(mode=0o700, exist_ok=True)
    rewritten: dict[str, Any] = {}
    for ordinal, (asset_key, raw_asset) in enumerate(assets.items()):
        context.report("stage_asset", min(25, 5 + ordinal))
        if not isinstance(asset_key, str) or not asset_key:
            raise RenderExportRefused("render_export asset key must be non-empty")
        if not isinstance(raw_asset, Mapping):
            raise RenderExportRefused(f"render_export asset {asset_key!r} is invalid")
        if any(key in raw_asset for key in ("file", "path", "url", "uri", "locator", "realm")):
            raise RenderExportRefused(
                f"render_export asset {asset_key!r} contains an unmanaged locator"
            )
        media_id = _require_string(raw_asset.get("media_id"), f"asset {asset_key} media_id")
        expected = _digest_value(raw_asset.get("content_sha256"))
        candidates = (media_id, expected, f"sha256:{expected}")
        value = next((materialized_objects[candidate] for candidate in candidates if candidate in materialized_objects), None)
        if value is None:
            raise RenderExportRefused(
                f"render_export runtime object {media_id!r} has no host materialization"
            )
        destination = staged_assets / f"{ordinal:04d}{_asset_extension(raw_asset)}"
        if isinstance(value, bytes):
            payload = value
            destination.write_bytes(payload)
            size = len(payload)
        else:
            source = Path(value).expanduser()
            if source.is_symlink():
                raise RenderExportRefused(f"render_export object {media_id!r} is a symlink")
            try:
                source = source.resolve(strict=True)
                source.relative_to(materialized_root.resolve(strict=True))
            except (OSError, ValueError) as exc:
                raise RenderExportRefused(
                    f"render_export object {media_id!r} is outside the host materialization root"
                ) from exc
            if not source.is_file():
                raise RenderExportRefused(f"render_export object {media_id!r} is not a regular file")
            shutil.copyfile(source, destination)
            size = source.stat().st_size
        staged_digest, staged_size = _digest_file(destination)
        if staged_digest != expected or staged_size != size:
            raise RenderExportRefused(
                f"render_export staged media {media_id!r} failed verification"
            )
        entry = {
            key: value
            for key, value in raw_asset.items()
            if key
            not in {
                "file",
                "url",
                "uri",
                "locator",
                "realm",
                # These are queue/managed-media provenance fields, not
                # renderer registry fields; FFmpeg/Remotion reject unknown
                # asset keys by design.
                "media_id",
                "content_sha256",
            }
        }
        entry.update(
            {
                "file": str(destination),
                # Preserve the runtime identity on the derived registry.  The
                # renderer consumes the private file, while support probing
                # still needs the object/digest pair to verify that this file
                # came from the host handoff rather than a caller locator.
                "media_id": media_id,
                "content_sha256": expected,
            }
        )
        rewritten[asset_key] = entry
    result = dict(registry)
    result["assets"] = rewritten
    return result


def _admitted_theme_path(
    *,
    materialized_objects: Mapping[str, str | Path | bytes],
    materialized_root: Path,
) -> str | None:
    """Return the existing host-admitted theme file, if one was supplied."""

    value = materialized_objects.get("theme")
    if value is None:
        return None
    if isinstance(value, bytes) or not isinstance(value, (str, Path, os.PathLike)):
        raise RenderExportRefused("render_export theme must be a host materialized file")
    raw_value = os.fspath(value)
    if not isinstance(raw_value, str):
        raise RenderExportRefused("render_export theme must be a host materialized file")
    candidate = Path(raw_value).expanduser()
    if candidate.is_symlink():
        raise RenderExportRefused("render_export theme materialization must not be a symlink")
    try:
        admitted = require_runtime_materialized_file(
            candidate,
            label="render_export theme",
        )
        admitted.relative_to(materialized_root.resolve(strict=True))
    except (OSError, ValueError) as exc:
        raise RenderExportRefused(
            "render_export theme must be an admitted file beneath the host materialization root"
        ) from exc
    if admitted.name != "theme.json":
        raise RenderExportRefused("render_export theme materialization must be theme.json")
    # Preserve the host-admitted path itself.  The executor receives no
    # caller-supplied theme path and no copied or slug-resolved substitute.
    return raw_value


@contextmanager
def _scoped_env(key: str, value: str) -> Iterator[None]:
    previous = os.environ.get(key)
    os.environ[key] = value
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous


def _decode_spec(task: Any) -> tuple[str, Mapping[str, Any], Mapping[str, Any], dict[str, Any]]:
    spec = getattr(task, "spec", None)
    if not isinstance(spec, Mapping):
        raise RenderExportRefused("render_export task spec must be an object")
    if spec.get("family") not in (None, FAMILY):
        raise RenderExportRefused("render_export task spec family is incompatible")
    project_slug = _require_string(spec.get("project_slug"), "project_slug")
    snapshot = spec.get("timeline_snapshot")
    if not isinstance(snapshot, Mapping):
        raise RenderExportRefused("render_export task is missing its timeline snapshot")
    config = snapshot.get("config")
    registry = snapshot.get("registry")
    if not isinstance(config, Mapping):
        raise RenderExportRefused("render_export timeline snapshot config is invalid")
    if not isinstance(registry, Mapping) or not isinstance(registry.get("assets"), Mapping):
        raise RenderExportRefused("render_export timeline snapshot registry is invalid")
    params = spec.get("params")
    if not isinstance(params, Mapping):
        raise RenderExportRefused("render_export task params must be an object")
    return project_slug, config, registry, dict(params)


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.write_text(
        json.dumps(dict(payload), sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8"
    )


def _pack_revision_warnings(output: Path) -> list[str]:
    """Carry actionable renderer parity findings into the task receipt."""
    try:
        provenance = json.loads(Path(f"{output}.provenance.json").read_text(encoding="utf-8"))
        fragments = provenance.get("backend_fragments")
        fragment = fragments.get(REMOTION_SELECTOR) if isinstance(fragments, Mapping) else None
        rows = fragment.get("pack_revisions") if isinstance(fragment, Mapping) else None
    except (OSError, UnicodeError, ValueError, AttributeError):
        return []
    if not isinstance(rows, list):
        return []
    warnings = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        warnings.append(
            f"Pack {row.get('pack_id')} revision {row.get('comparison', 'unknown')}: "
            f"editor {row.get('editor_revision')}; "
            f"render upstream {row.get('upstream_revision', row.get('derived_from'))}; "
            f"resolved {row.get('resolved_revision')}; {row.get('identity_verification', 'unverified')}"
        )
    if not rows and cast(Mapping[str, Any], fragment).get("editor_revision_status") == "editor revision not supplied":
        warnings.append("editor revision not supplied")
    return warnings


class RenderExportTaskAdapter:
    """Execute one admitted render-export task through ``rendering.render``."""

    def execute(
        self,
        *,
        task: Any,
        staging_dir: Path,
        context: RenderExportExecutionContext | None = None,
    ) -> Mapping[str, Any]:
        context = context or RenderExportExecutionContext.bounded()
        context.report("admit", 0)
        project_slug, config, registry, params = _decode_spec(task)
        from astrid.core.rendering.output_policy import timeline_is_alpha_stamped

        if timeline_is_alpha_stamped(config):
            raise RenderExportRefused(
                "App export supports MP4 only; this timeline requests alpha output. "
                "Render it with the CLI to a .mov file (ProRes 4444 with PCM), "
                "or remove metadata.astrid_layer.alpha for an opaque MP4."
            )
        from astrid.core.rendering.remotion_runtime import remotion_runtime_status

        # A task may name the renderer explicitly (the host forwards only a
        # selector the caller chose); otherwise the fixed routing policy decides.
        requested_selector = params.get("selector")
        if requested_selector not in (None, FFMPEG_SELECTOR, REMOTION_SELECTOR):
            raise RenderExportRefused(
                f"render_export selector must be {FFMPEG_SELECTOR} or {REMOTION_SELECTOR}"
            )
        # Resolve the selected renderer before provisioning its dependencies.
        # A Python element can require the element pass without browser capture.
        try:
            selector = requested_selector or choose_renderer(config, remotion_ok=True)[0]
            remotion_reasons = remotion_requirements(config, selector)
        except ValueError as exc:
            raise RenderExportRefused(str(exc)) from exc
        requires_remotion = bool(remotion_reasons)
        if requires_remotion:
            _LOG.info(
                "Remotion runtime needed (%d reason(s)): %s",
                len(remotion_reasons),
                ", ".join(remotion_reasons),
            )
        remotion_status = (
            remotion_runtime_status(require_explicit_project=True)
            if requires_remotion
            else None
        )
        if requires_remotion and not remotion_status.available:
            raise RenderExportRefused(
                "server-owned Remotion runtime unavailable: "
                + (remotion_status.reason or "unknown reason")
                + "; timeline requires Remotion because: "
                + "; ".join(remotion_reasons)
            )
        staging_dir = Path(staging_dir).resolve()
        staging_dir.mkdir(parents=True, exist_ok=True)
        inputs_dir = staging_dir / "render-inputs"
        inputs_dir.mkdir(mode=0o700, exist_ok=True)
        timeline_path = inputs_dir / "timeline.json"
        assets_path = inputs_dir / "assets.json"
        context.report("prepare_inputs", 5)
        forbidden = sorted(_FORBIDDEN_CALLER_PARAMS.intersection(params))
        if forbidden:
            raise RenderExportRefused(
                "render_export server-owned parameter(s) are not accepted: " + ", ".join(forbidden)
            )
        raw_materialized = params.get("materialized_objects")
        if not isinstance(raw_materialized, Mapping):
            raise RenderExportRefused(
                "render_export requires the host materialized_objects handoff"
            )
        timeline_ref = params.get("timeline_ref")
        if not isinstance(timeline_ref, str) or not timeline_ref.strip():
            raise RenderExportRefused(
                "render_export requires the canonical timeline_ref"
            )
        expected_version = params.get("expected_version")
        if expected_version is not None and (
            isinstance(expected_version, bool) or not isinstance(expected_version, int)
        ):
            raise RenderExportRefused(
                "render_export expected_version must be an integer"
            )
        editor_pack_revisions = params.get("editor_pack_revisions")
        if editor_pack_revisions is not None and (
            not isinstance(editor_pack_revisions, Mapping)
            or any(not isinstance(key, str) or not key.strip()
                   or not isinstance(value, str) or not value.strip()
                   for key, value in editor_pack_revisions.items())
        ):
            raise RenderExportRefused("render_export editor_pack_revisions must be a string map")
        materialized_root = (staging_dir / "managed-objects").resolve()
        if not materialized_root.is_dir():
            raise RenderExportRefused(
                "render_export host materialization root is missing"
            )
        theme_path = _admitted_theme_path(
            materialized_objects=dict(raw_materialized),
            materialized_root=materialized_root,
        )
        staged_registry = _stage_managed_registry(
            registry=registry,
            materialized_objects=dict(raw_materialized),
            materialized_root=materialized_root,
            inputs_dir=inputs_dir,
            context=context,
        )
        _write_json(timeline_path, config)
        _write_json(assets_path, staged_registry)

        # The canonical executor consumes only attempt-local artifacts. Keep
        # the externally-visible staging pack unchanged, but provide
        # short-lived writable copies inside this same assigned attempt.
        owned_inputs_dir = Path(tempfile.mkdtemp(prefix=".render-inputs-", dir=staging_dir))
        try:
            owned_timeline_path = owned_inputs_dir / "timeline.json"
            owned_assets_path = owned_inputs_dir / "assets.json"
            shutil.copy2(timeline_path, owned_timeline_path)
            owned_assets = owned_inputs_dir / "assets"
            owned_assets.mkdir(mode=0o700)
            owned_registry = json.loads(assets_path.read_text(encoding="utf-8"))
            for asset in owned_registry.get("assets", {}).values():
                source = Path(asset["file"])
                destination = owned_assets / source.name
                # The renderer receives a writable private copy, never a hard
                # link to managed media or the durable staging evidence.
                shutil.copyfile(source, destination)
                asset["file"] = str(destination)
            _write_json(owned_assets_path, owned_registry)

            # The server owns renderer selection; a caller cannot downgrade or
            # inject backend configuration.  FFmpeg receives no Remotion
            # namespace or environment, so an unset Remotion project can never
            # become the accidental default for an ordinary media timeline.
            if "output_name" in params:
                raise RenderExportRefused("render_export uses output_filename")
            output_name = params.get("output_filename", DEFAULT_OUTPUT_NAME)
            if (
                not isinstance(output_name, str)
                or Path(output_name).name != output_name
                or not output_name.endswith(".mp4")
            ):
                raise RenderExportRefused(
                    "render_export output_filename must be a plain .mp4 filename"
                )
            output_path = staging_dir / output_name
            renderer_inputs: dict[str, Any] = {
                "timeline": str(owned_timeline_path),
                # The canonical executor manifest requires the immutable
                # runtime identity even though this task adapter has already
                # received the pinned snapshot.  Keep the identity on the
                # executor request so admission and provenance cannot silently
                # fall back to file-only mode.
                "timeline_ref": timeline_ref,
                "assets_registry": str(owned_assets_path),
                "output_name": output_name,
                "selector": selector,
                "keep_previous_renders": True,
                # Carry the host-owned handoff through the canonical executor
                # request.  The derived registry's file fields are valid only
                # when the renderer can verify them against this exact
                # attempt root; without it support probing would (correctly)
                # reject the private paths as retired caller locators.
                # The renderer receives a second, writable copy under the
                # attempt-owned input directory.  Its derived registry paths
                # must therefore be checked against that copy's root (the
                # original host root remains immutable evidence).
                "materialized_root": str(owned_inputs_dir),
                "materialized_objects": dict(raw_materialized),
            }
            if theme_path is not None:
                renderer_inputs["theme"] = theme_path
            if expected_version is not None:
                renderer_inputs["expected_version"] = expected_version
            if editor_pack_revisions is not None:
                renderer_inputs["editor_pack_revisions"] = dict(editor_pack_revisions)
            render_env = nullcontext()
            if requires_remotion:
                assert remotion_status is not None and remotion_status.project_dir is not None
                renderer_inputs["backend_config"] = {
                    REMOTION_SELECTOR: {
                        # This is deployment configuration, never a task field.
                        "project_dir": str(remotion_status.project_dir),
                    }
                }
                render_env = _scoped_env(
                    ASTRID_REMOTION_PROJECT_DIR,
                    str(remotion_status.project_dir),
                )

            # Route through the canonical executor registry so this pack adapter
            # never imports the facade runtime directly. The executor manifest is
            # the ownership boundary for dispatch; this adapter supplies only the
            # immutable, server-owned inputs admitted above.
            context.report("render", 10)
            with _scoped_env("ASTRID_RENDER_INHERIT_PROCESS_GROUP", "1"), render_env:
                result = run_executor(
                    ExecutorRunRequest(
                        executor_id=PACK_ID,
                        out=staging_dir,
                        project=project_slug,
                        inputs=renderer_inputs,
                        project_was_auto_resolved=True,
                        invocation="render-export-task",
                    ),
                    load_default_registry(),
                )
            if not result.ok:
                detail = result.error.message if result.error is not None else result.payload
                raise RenderExportRefused(f"render_export executor failed: {detail}")
            # ``run_executor`` returns harvested output descriptors as a
            # sequence when the universal result receipt is present.  Keep
            # compatibility with older in-process doubles that returned a
            # mapping, but use the adapter's declared output path by default
            # so receipt harvesting never changes the render identity.
            rendered = output_path
            result_outputs = getattr(result, "outputs", ())
            if isinstance(result_outputs, Mapping):
                rendered = result_outputs.get("video", output_path)
            elif isinstance(result_outputs, (list, tuple)):
                for descriptor in result_outputs:
                    if not isinstance(descriptor, Mapping) or descriptor.get("name") != "video":
                        continue
                    candidate = descriptor.get("path")
                    if candidate:
                        rendered = candidate
                    break
        except RenderExportRefused:
            raise
        except Exception as exc:  # noqa: BLE001 - typed by the task boundary
            raise RenderExportRefused(f"render_export renderer failed: {exc}") from exc
        finally:
            shutil.rmtree(owned_inputs_dir, ignore_errors=True)

        context.report("validate_output", 90)
        rendered_path = Path(rendered).resolve()
        if rendered_path != output_path.resolve() or not rendered_path.is_file():
            raise RenderExportRefused("render_export renderer did not produce its declared MP4")
        if rendered_path.stat().st_size <= 0:
            raise RenderExportRefused("render_export renderer produced an empty MP4")
        with rendered_path.open("rb") as handle:
            header = handle.read(8)
        if len(header) < 8 or header[4:8] != b"ftyp":
            raise RenderExportRefused(
                "render_export renderer produced bytes without an MP4 ftyp box"
            )

        digest, byte_size = _digest_file(rendered_path)
        context.report("complete", 100)
        return {
            "schema_version": 1,
            "kind": PACK_ID,
            "inputs": {
                "family": FAMILY,
                "project_slug": project_slug,
                "timeline_ref": params.get("timeline_ref"),
                "expected_version": params.get("expected_version"),
                "semantic_role": "render",
                "selector": selector,
                # Why the slower engine was chosen, so a user can see which
                # clip to change to get the FFmpeg path.
                **({"selector_reason": remotion_reasons[0]} if remotion_reasons else {}),
            },
            "outputs": [
                {
                    "path": output_name,
                    "content_hash": f"sha256:{digest}",
                    "bytes": byte_size,
                    "ordinal": 0,
                    "is_primary": True,
                    "role": "result",
                    "label": "render",
                }
            ],
            "created": str(getattr(task, "created_at", "") or PACK_ID),
            "warnings": _pack_revision_warnings(rendered_path),
        }


def execute_render_export_task(
    *,
    task: Any,
    staging_dir: Path,
    deadline_seconds: float = 30 * 60,
    cancelled: Callable[[], bool] | None = None,
    progress: Callable[[Mapping[str, Any]], None] | None = None,
) -> Mapping[str, Any]:
    """Bounded callable harness entrypoint for a local bridge worker."""
    context = RenderExportExecutionContext.bounded(
        deadline_seconds=deadline_seconds,
        cancelled=cancelled,
        progress=progress,
    )
    return RenderExportTaskAdapter().execute(
        task=task, staging_dir=staging_dir, context=context
    )


def task_handler_for_capability(
    capability_id: str,
) -> RenderExportTaskAdapter:
    """Resolve the transport-neutral handler registered by this pack."""
    if capability_id != PACK_ID:
        raise RenderExportRefused(f"no render-export handler is registered for {capability_id!r}")
    return RenderExportTaskAdapter()


__all__ = [
    "RenderExportExecutionContext",
    "RenderExportRefused",
    "RenderExportTaskAdapter",
    "execute_render_export_task",
    "task_handler_for_capability",
]



CLIP_CHECK_CAPABILITY = "rendering.clip_check"
CLIP_COPY_CAPABILITY = "rendering.clip_copy"
CLIP_QUALITIES = ("full", "preview")
CLIP_OUTPUTS = {"clip_copy": "clip.webm", "contact_sheet": "contact-sheet.png"}
# Still-only limitation for Safari: a managed copy is exactly one VP9-alpha WebM
# plus the contact sheet. No HEVC-alpha MOV variant is encoded or declared, so
# the App's `hevc-alpha-mov` branch is never selected for managed output and
# Safari shows the contact-sheet still. Adding the variant requires a managed
# MOV output here and a real WebKit run decoding it through TimelineRenderer.
# An approved copy is declared, never inferred from a filename.  One managed
# copy takes the registry shape an archive carries (``managedCopy`` names the
# archive member by content digest) and carries the copy binding naming the
# saved-revision identity it was approved under (``declare_clip_copy``).
CLIP_COPY_CONTRACT = "astrid.clip-copy.v2"
CLIP_COPY_MEDIA_TYPE = "video/webm"
COPY_STATUSES = ("current", "stale", "reopened")
_SHA256_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_CLIP_IDENTITY = re.compile(r"[0-9a-f]{64}")
_NATIVE_CLIP_GUIDANCE = (
    "Native clips do not have a renderer-owned copy; use "
    "astrid timelines show --clip or astrid timelines render --range."
)


def select_clip(config: Mapping[str, Any], clip_id: str) -> Mapping[str, Any]:
    """Select one exact occurrence, never the first of ambiguous ids."""
    matches = [
        clip for clip in config.get("clips", [])
        if isinstance(clip, Mapping) and clip.get("id") == clip_id
    ]
    if len(matches) != 1:
        raise RenderExportRefused(f"Expected one clip with id {clip_id!r}, found {len(matches)}")
    clip = matches[0]
    if clip.get("clipType") in {"media", "video", "image", "audio", "text", "shot", None}:
        raise RenderExportRefused(_NATIVE_CLIP_GUIDANCE)
    return clip


def clip_draws_renderer_copy(config: Mapping[str, Any], clip: Mapping[str, Any]) -> bool:
    """Whether the clip's resolved renderer draws a copy on its own runner.

    Every runner family in ``COPY_RUNNER_FAMILIES`` prepares one window this
    task encodes: the admitted pack renderers and the browser-backed Remotion
    renderer.  An element or renderer that cannot be resolved raises rather
    than answering.
    """
    from astrid.core.rendering.project_elements import selections, stage_project_elements
    from astrid.core.rendering.registry import COPY_RUNNER_FAMILIES
    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements

    with tempfile.TemporaryDirectory(prefix=".clip-eligibility-") as scratch:
        registry = None
        if selections(config):
            registry, _ = stage_project_elements(config, Path(scratch) / "project-elements")
        lookup = elements._ElementLookup(None, registry=registry)
        definition, _ = lookup.find(clip)
        return lookup.renderers.renderer_for(clip, definition).runner in COPY_RUNNER_FAMILIES


def _isolated_clip(config: Mapping[str, Any], clip: Mapping[str, Any]):
    """Keep the authored canvas and source-frame clock at every copy quality."""
    import copy
    import math

    from astrid.core.timeline.duration import clip_end_frame, clip_start_frame
    from astrid.packs.rendering.rendering.renderers.ffmpeg.support import _canvas

    width, height, fps = _canvas(config)
    frames = clip_end_frame(clip, fps) - clip_start_frame(clip, fps)
    start = clip.get("from", 0) or 0
    if isinstance(start, bool) or not isinstance(start, (int, float)) or not math.isfinite(start) or start < 0:
        raise RenderExportRefused("Clip source trim must be finite and nonnegative")
    offset = math.floor(start * fps + 0.5)
    speed = float(clip.get("speed") or 1)
    source_frames = offset + max(1, math.ceil(frames * speed))
    isolated = copy.deepcopy(dict(config))
    selected = copy.deepcopy(dict(clip))
    selected.update(at=0, hold=source_frames / fps, speed=1)
    selected.pop("from", None)
    selected.pop("to", None)
    isolated["clips"] = [selected]
    isolated["tracks"] = [
        track for track in isolated.get("tracks", [])
        if isinstance(track, Mapping) and track.get("id") == clip.get("track")
    ]
    if len(isolated["tracks"]) != 1:
        raise RenderExportRefused("Clip must belong to exactly one timeline track")
    return isolated, width, height, fps, offset, speed, frames


def clip_identity_context(clip: Mapping[str, Any], config: Mapping[str, Any],
                          registry: Mapping[str, Any]) -> dict[str, Any]:
    """The timeline-level render context one element clip draws against.

    Only what the renderer can read for this clip enters the identity: the
    config without its clip list, the clip's own track and the registry assets
    the clip names. This is the same scope Runtime admits an element preview
    under, so an edit to another track or an unrelated asset leaves the clip's
    identity, and therefore its checked identity and copy, unchanged.
    """
    context = {key: value for key, value in config.items() if key != "clips"}
    tracks = context.get("tracks")
    if isinstance(tracks, list):
        context["tracks"] = [track for track in tracks
                             if isinstance(track, Mapping) and track.get("id") == clip.get("track")]
    named: set[str] = set()
    pending: list[Any] = [clip]
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            named.add(value)
        elif isinstance(value, Mapping):
            pending.extend(value.values())
        elif isinstance(value, (list, tuple)):
            pending.extend(value)
    scoped = dict(registry) if isinstance(registry, Mapping) else {}
    assets = scoped.get("assets")
    if isinstance(assets, Mapping):
        scoped["assets"] = {key: value for key, value in assets.items() if key in named}
    context["registry"] = scoped
    return context


def _clip_identity(binding: Mapping[str, Any], clip_id: str, *, renderer: Any, checked_sources: Any,
                   quality: str = "full", clip: Mapping[str, Any],
                   config: Mapping[str, Any], registry: Mapping[str, Any]) -> str:
    # Identity is the timeline, the clip as authored and the context it draws
    # against, never the whole snapshot or the revision that froze it: an
    # unrelated edit must leave a settled check usable for its copy, and an
    # identical clip in another timeline is a different copy. Neither
    # machine-local paths nor an earlier film export enter this key.
    # ``renderer`` is the bound runner's own renderer identity and
    # ``checked_sources`` the evidence that identity was derived from, so a
    # pack copy and a Remotion copy of the same clip are different copies.
    data = {
        "contract": CLIP_COPY_CONTRACT,
        "timeline": binding["ref"]["timeline_id"],
        "clip": clip_id,
        "declaration": clip,
        "context": clip_identity_context(clip, config, registry),
        "renderer": renderer,
        "checked_sources": checked_sources,
    }
    # Full is the original CR-3 identity domain; only preview adds a dimension.
    # This preserves the identity of already-settled manual full copies.
    if quality not in CLIP_QUALITIES:
        raise RenderExportRefused("Unknown clip render quality")
    if quality != "full":
        data["quality"] = quality
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def declare_clip_copy(*, identity: Any, authority: Any, clip_id: Any,
                      copy_digest: Any, task_id: str, attempt_id: Any) -> dict[str, Any]:
    """One managed copy plus the copy binding that makes it an approved copy.

    ``identity`` is the ``astrid.clip-copy.v2`` identity the copy was rendered
    and verified under and ``copy_digest`` the verified content digest of its
    ``clip_copy`` output; ``authority`` is the settled task's own saved-revision
    authority.  The entry is registry-ready: ``media_id`` and ``managedCopy``
    follow the declared managed-copy archive shape, and ``copyBinding`` names
    the saved revision, the clip and the exact bytes, so a later reader can
    show the copy current, stale or reopened without the producer
    (``clip_copy_status``).  A receipt naming no saved revision, clip, verified
    bytes or render identity is refused, never declared.
    """
    saved = authority if isinstance(authority, Mapping) else {}
    timeline, revision = saved.get("timeline_id"), saved.get("parent_revision_id")
    if not all(isinstance(value, str) and value for value in (timeline, revision, clip_id)):
        raise RenderExportRefused("Clip copy receipt names no saved timeline revision and clip to bind")
    if not all(isinstance(value, str) and pattern.fullmatch(value)
               for value, pattern in ((copy_digest, _SHA256_DIGEST), (identity, _CLIP_IDENTITY))):
        raise RenderExportRefused("Clip copy receipt has no verified copy digest and render identity")
    managed = {"digest": copy_digest, "entry": "media/" + copy_digest.removeprefix("sha256:")}
    return {
        "media_id": copy_digest,
        "type": CLIP_COPY_MEDIA_TYPE.split("/", 1)[0],
        "media_type": CLIP_COPY_MEDIA_TYPE,
        "managedCopy": managed,
        "copyBinding": {
            "contract": CLIP_COPY_CONTRACT,
            "identity": identity,
            "timeline": timeline,
            "revision": revision,
            "clip": clip_id,
            "copy": copy_digest,
            "task_id": task_id,
            "attempt_id": attempt_id,
        },
    }


def copy_binding_problem(managed_copy: Mapping[str, Any]) -> str | None:
    """Why a declared managed copy cannot stand as an approved copy; None when it can."""
    if not isinstance(managed_copy, Mapping):
        return "managed copy is not a declared object"
    managed = managed_copy.get("managedCopy")
    binding = managed_copy.get("copyBinding")
    digest = managed.get("digest") if isinstance(managed, Mapping) else None
    if not isinstance(digest, str) or not _SHA256_DIGEST.fullmatch(digest):
        return "managed copy does not declare a content digest"
    if managed.get("entry") != "media/" + digest.removeprefix("sha256:") or managed_copy.get("media_id") != digest:
        return "managed copy archive member or media_id differs from its declared digest"
    if not isinstance(binding, Mapping):
        return "managed copy is carried without a declared copy binding"
    if binding.get("contract") != CLIP_COPY_CONTRACT:
        return f"copy binding is not {CLIP_COPY_CONTRACT}"
    identity = binding.get("identity")
    if not isinstance(identity, str) or not _CLIP_IDENTITY.fullmatch(identity):
        return "copy binding declares no clip render identity"
    if any(not isinstance(binding.get(field), str) or not binding[field]
           for field in ("timeline", "revision", "clip")):
        return "copy binding names no saved timeline revision and clip"
    if binding.get("copy") != digest:
        return "copy binding is declared for other copy bytes"
    return None


def clip_copy_status(managed_copy: Mapping[str, Any], *, timeline_id: str, revision_id: str,
                     clip_id: str, render_identity: str | None) -> str:
    """Current, stale or reopened for a declared managed copy.

    ``render_identity`` is the identity the saved revision ``(timeline_id,
    revision_id)`` derives to on this machine, or ``None`` when no executable
    producer derived one here.  A copy bound to another timeline is never
    this timeline's render, whatever identity it names: ``reopened``.  For a
    clip of this timeline the copy is ``current`` only when the checked
    identity equals the bound identity and ``stale`` when it does not, so a
    copy that finished late under another revision, parameters, inputs or
    profile never stands in for the current render.  Without a checked
    identity nothing is claimed current: the copy of another saved revision
    of this timeline is still ``stale``; any other is ``reopened``: the last
    approved render, shown for comparison.
    """
    problem = copy_binding_problem(managed_copy)
    if problem is not None:
        raise RenderExportRefused(problem)
    binding = managed_copy["copyBinding"]
    if binding["clip"] != clip_id:
        raise RenderExportRefused("copy binding is declared for another clip")
    if binding["timeline"] != timeline_id:
        return "reopened"
    if render_identity is not None:
        if not isinstance(render_identity, str) or not _CLIP_IDENTITY.fullmatch(render_identity):
            raise RenderExportRefused("checked clip render identity is malformed")
        return "current" if render_identity == binding["identity"] else "stale"
    return "stale" if binding["revision"] != revision_id else "reopened"


@dataclass(frozen=True)
class _CopyWindow:
    """One prepared clip window: the runner's evidence plus the encoder's context.

    ``renderer`` is the bound runner's renderer contribution to the copy
    identity, ``checked_sources`` the captured evidence that identity was
    derived from, ``cache_key`` the shared window-cache key for a quality, and
    ``verify``/``render`` the runner's own re-check and intermediate.  The
    remaining fields are the renderer-independent FFmpeg context the managed
    ``clip_copy`` and its contact sheet are encoded with.
    """

    renderer: Any
    checked_sources: Any
    cache_key: Callable[[str], str]
    verify: Callable[[], None]
    render: Callable[[Path], Path]
    ffmpeg: str
    environment: Mapping[str, str]
    width: int
    height: int


def _copy_encode_context(sub_timeline: Mapping[str, Any]) -> tuple[str, dict[str, str], int, int]:
    """The FFmpeg binary, fixed child environment and canvas every copy encodes with."""
    from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter
    from astrid.packs.rendering.rendering.renderers.ffmpeg.support import _canvas

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise RenderExportRefused("ffmpeg is required to encode a clip copy")
    width, height, _fps = _canvas(sub_timeline)
    return ffmpeg, python_adapter._fixed_child_environment(ffmpeg), width, height


@contextmanager
def _copy_window(claim: Any, *, lookup: Any, isolated: Mapping[str, Any], definition: Any,
                 label: str, assets: Mapping[str, Any], assets_registry: Path, timeline: Path,
                 workspace: Path, clip: Mapping[str, Any]) -> Iterator[_CopyWindow]:
    """Prepare the bound runner's one clip window for the copy this task encodes.

    An admitted pack renderer's Python window and the browser-backed Remotion
    window both supply their own cache identity, verification and intermediate;
    leaving this context is the runner's cleanup.  A runner family that cannot
    draw a copy is refused with the native-clip guidance.
    """
    from astrid.core.rendering.contracts import SCHEMA_VERSION, RenderRequest
    from astrid.core.rendering.registry import COPY_RUNNER_FAMILIES
    from astrid.packs.rendering.rendering.renderers import clip_runner
    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements, python_adapter

    asset_digests = elements.referenced_asset_digests([clip], assets, assets_path=assets_registry)
    if claim.runner not in COPY_RUNNER_FAMILIES:
        raise RenderExportRefused(_NATIVE_CLIP_GUIDANCE)
    if claim.runner == "pack":
        with python_adapter.prepare_window(
            isolated, elements=[definition], assets=assets, assets_dir=assets_registry.parent,
        ) as prepared:
            yield _CopyWindow(
                renderer=python_adapter.renderer_digest(),
                checked_sources=prepared.identity,
                cache_key=lambda quality: elements.window_identity(
                    isolated, asset_digests=asset_digests,
                    # The admitted, host-relocated definition is what renders;
                    # never re-resolve it through the installed registry here.
                    element_digests={label: python_adapter.python_source_digest(definition)},
                    theme_digest=None, renderer_digest=python_adapter.renderer_digest(),
                    adapter=elements.PYTHON_ADAPTER, prepared=prepared, quality=quality,
                ),
                verify=prepared.verify,
                render=lambda directory: python_adapter.render_window(
                    RenderRequest(SCHEMA_VERSION, str(timeline), "clip.webm",
                                  assets_registry_path=str(assets_registry)),
                    isolated, workspace=directory, config={}, elements=[definition], prepared=prepared,
                ),
                ffmpeg=prepared.ffmpeg, environment=prepared.environment,
                width=prepared.width, height=prepared.height,
            )
        return
    # The browser-backed Remotion renderer captures the window in the
    # server-owned runtime, so its copy is refused, never silently drawn
    # elsewhere, when that runtime is not provisioned.
    from astrid.core.rendering.remotion_runtime import remotion_runtime_status

    status = remotion_runtime_status(require_explicit_project=True)
    if not status.available or status.project_dir is None:
        raise RenderExportRefused(
            "server-owned Remotion runtime unavailable: " + (status.reason or "unknown reason"))
    ffmpeg, environment, width, height = _copy_encode_context(isolated)
    element_digest = elements.element_source_digest(Path(definition.root))
    bound = clip_runner.ClipWindow(
        request=RenderRequest(SCHEMA_VERSION, str(timeline), "clip.webm",
                              assets_registry_path=str(assets_registry)),
        sub_timeline=isolated, workspace=workspace, config={"project_dir": str(status.project_dir)},
        claim=claim, window=None, lookup=lookup, assets=assets, assets_dir=assets_registry.parent,
        project_dir=Path(status.project_dir), composition_id="TimelineComposition",
    )
    with clip_runner.bind(claim).prepare(bound) as prepared:
        yield _CopyWindow(
            renderer=prepared.cache_identity,
            checked_sources={"renderer": prepared.cache_identity,
                             "sources": [(element_digest, None)]},
            cache_key=lambda quality: elements.window_cache_key(
                isolated, asset_digests=asset_digests,
                element_digests={label: element_digest}, theme_digest=None,
                renderer_digest=prepared.cache_identity, quality=quality,
            ),
            verify=prepared.verify, render=prepared.render,
            ffmpeg=ffmpeg, environment=environment, width=width, height=height,
        )


def _clip_ffmpeg(ffmpeg: str, environment: Mapping[str, str], workspace: Path, *args: str) -> None:
    import subprocess

    from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter

    code, _, stderr = python_adapter._communicate_owned(
        [ffmpeg, "-nostdin", "-y", "-v", "error", *args],
        cwd=str(workspace), payload=b"", timeout=python_adapter.timeout_seconds(),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, environment=environment,
    )
    if code:
        raise RenderExportRefused("Clip encoding failed: " + (stderr or b"").decode(errors="replace")[-2000:])


def _encode_clip_copy(window: _CopyWindow, source: Path, out: Path, workspace: Path,
                      *, fps: int, offset: int, speed: float, frames: int, quality: str = "full") -> None:
    from PIL import Image

    # Decode the intermediate's alpha and encode with libvpx; the native VP9
    # decoder does not expose the alpha plane, so use libvpx for stills too.
    # This is the only motion format emitted (see CLIP_OUTPUTS): no MOV variant.
    video = out / CLIP_OUTPUTS["clip_copy"]
    # Keep the adapter, authored geometry and source clock identical. Reduce
    # only the settled copy resolution, after the exact same frame selection.
    scale = ""
    if quality == "preview":
        width = max(1, (window.width + 1) // 2)
        height = max(1, (window.height + 1) // 2)
        scale = f",scale={width}:{height}:flags=area"
    _clip_ffmpeg(
        window.ffmpeg, window.environment, workspace, "-i", str(source), "-an",
        "-vf", f"trim=start_frame={offset},setpts=(PTS-STARTPTS)/{speed:g},"
               f"fps={fps},tpad=stop_mode=clone:stop_duration=1{scale}",
        "-frames:v", str(frames), "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p",
        "-auto-alt-ref", "0", "-b:v", "0", "-crf", "18", str(video),
    )
    stills = []
    for index, frame in enumerate((0, frames // 2, frames - 1)):
        target = workspace / f"still-{index}.png"
        _clip_ffmpeg(
            window.ffmpeg, window.environment, workspace, "-c:v", "libvpx-vp9", "-i", str(video),
            "-vf", f"select=eq(n\\,{frame})", "-frames:v", "1",
            "-threads", "1", str(target),
        )
        with Image.open(target) as still:
            stills.append(still.convert("RGBA"))
    width, height = stills[0].size
    sheet = Image.new("RGBA", (width * 3, height))
    for index, still in enumerate(stills):
        if still.size != (width, height):
            raise RenderExportRefused("Clip still dimensions differ")
        sheet.paste(still, (index * width, 0))
    sheet.save(out / CLIP_OUTPUTS["contact_sheet"])


def execute_clip_task(*, timeline: Path, assets_registry: Path, clip_id: str, out: Path,
                      mode: str, expected_identity: str | None = None,
                      quality: str = "full") -> str:
    """A managed check or render, consuming only the host's verified revision."""
    from datetime import datetime, timezone

    from astrid.core.rendering.project_elements import selections, stage_project_elements
    from astrid.core.rendering.verified_source import inherited_source
    from astrid.pack_api import build_manifest, write_manifest
    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements

    if quality not in CLIP_QUALITIES:
        raise RenderExportRefused("Unknown clip render quality")
    source = inherited_source(timeline, assets_registry)
    if source is None:
        raise RenderExportRefused("Clip rendering requires a Runtime-admitted frozen timeline revision")
    binding = source.read()
    if binding["ref"].get("source_kind") != "revision":
        raise RenderExportRefused("Clip rendering requires a saved timeline revision")
    config = json.loads(timeline.read_text(encoding="utf-8"))
    assets = json.loads(assets_registry.read_text(encoding="utf-8"))
    clip = select_clip(config, clip_id)
    isolated, _, _, fps, offset, speed, frames = _isolated_clip(config, clip)
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".clip-render-", dir=out.parent) as scratch:
        workspace = Path(scratch)
        registry = None
        if selections(config):
            registry, _ = stage_project_elements(config, workspace / "project-elements")
        lookup = elements._ElementLookup(None, registry=registry)
        definition, label = lookup.find(clip)
        # Registry discovery names the original pack; a portable host capture
        # binds execution to its verified relocated copy. Resolve the same
        # relative element path inside that exact selected root.
        from dataclasses import replace

        from astrid.core.element.schema import element_pack_root

        owner_root = element_pack_root(Path(definition.root))
        selected = json.loads(os.environ.get("ASTRID_SELECTED_PACK_MAP", "{}"))
        relocations = json.loads(os.environ.get("ASTRID_VERIFIED_PACK_RELOCATIONS", "{}"))
        owner = clip.get("elementRef", {}).get("packId")
        selection = selected.get(owner)
        if owner_root is None or not isinstance(selection, Mapping):
            raise RenderExportRefused("Clip renderer owner is not in the host-selected pack map")
        owner_root = owner_root.resolve()
        selected_root = Path(selection["root"]).resolve()
        if owner_root != selected_root:
            relocation = relocations.get(owner, {})
            if relocation.get("original_root") != str(owner_root) or relocation.get("root") != str(selected_root):
                raise RenderExportRefused("Clip renderer root differs from host capture")
            definition = replace(definition, root=selected_root / Path(definition.root).resolve().relative_to(owner_root))
        claim = lookup.renderers.renderer_for(clip, definition)
        with _copy_window(claim, lookup=lookup, isolated=isolated, definition=definition,
                          label=label, assets=assets, assets_registry=assets_registry,
                          timeline=timeline, workspace=workspace, clip=clip) as window:
            identity = _clip_identity(binding, clip_id, renderer=window.renderer,
                                      checked_sources=window.checked_sources, quality=quality,
                                      clip=clip, config=config, registry=assets)
            if mode == "check":
                _write_json(out / "clip-identity.json", {"identity": identity, "quality": quality})
                capability = CLIP_CHECK_CAPABILITY
                outputs = [{"name": "clip_identity", "path": "clip-identity.json",
                            "type": "file", "artifact_type": "metadata/provenance",
                            "role": "result", "is_primary": True}]
            elif mode == "render":
                if identity != expected_identity:
                    raise RenderExportRefused("Clip renderer identity changed after check; retry the request")
                window.verify()
                # The window identity carries the requested quality, so a
                # preview never aliases the full-quality intermediate, and the
                # shared derived cache — not this task — owns reuse. Regenerating
                # the copy keeps the retained window.
                window_key = window.cache_key(quality)
                with _scoped_env("ASTRID_RENDER_INHERIT_PROCESS_GROUP", "1"):
                    intermediate, _reused = elements.cached_window(
                        elements._WindowCache(), window_key, window_dir=workspace / "window",
                        produce=window.render, verify=window.verify,
                    )
                    _encode_clip_copy(window, intermediate, out, workspace, fps=fps,
                                      offset=offset, speed=speed, frames=frames, quality=quality)
                window.verify()
                capability = CLIP_COPY_CAPABILITY
                outputs = [
                    {"name": name, "path": filename, "type": "file",
                     "artifact_type": "clip/visual" if name == "clip_copy" else "image",
                     "role": "result", "is_primary": name == "clip_copy"}
                    for name, filename in CLIP_OUTPUTS.items()
                ]
            else:
                raise RenderExportRefused("Unknown clip task mode")
    manifest = build_manifest(kind=capability, inputs={"clip": clip_id, "identity": identity, "quality": quality},
                              outputs=outputs, created=datetime.now(timezone.utc).isoformat())
    write_manifest(out / "manifest.json", manifest)
    return identity


def _clip_task_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="astrid-clip-task")
    parser.add_argument("--clip-mode", choices=("check", "render"), required=True)
    parser.add_argument("--timeline", type=Path, required=True)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--clip", required=True)
    parser.add_argument("--expected-identity")
    parser.add_argument("--quality", choices=CLIP_QUALITIES, default="full")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    execute_clip_task(timeline=args.timeline, assets_registry=args.assets, clip_id=args.clip,
                      out=args.out, mode=args.clip_mode, expected_identity=args.expected_identity,
                      quality=args.quality)
    return 0


MANAGED_REFERENCE = "timeline-reference.json"


def _managed_task(task_data: Mapping[str, Any], staging_dir: Path) -> Any:
    """Assemble one render task from the worker's attempt-local ``managed-objects``.

    The parent staged the approved objects (the timeline reference, the frozen
    config, the registry and each media object) below ``staging_dir/managed-objects``
    and named them relatively. The reference records each object's digest and
    size; the set is closed, so an extra or altered object refuses the render
    before any frame is produced.
    """
    from types import SimpleNamespace

    root = (Path(staging_dir) / "managed-objects").resolve()
    spec = task_data.get("spec")
    managed = spec.get("managed_snapshot") if isinstance(spec, Mapping) else None
    if not isinstance(managed, Mapping) or not root.is_dir():
        raise RenderExportRefused("render_export managed objects are missing")

    def read(name: object) -> bytes:
        if not isinstance(name, str) or Path(name).name != name or name.startswith("."):
            raise RenderExportRefused(f"render_export managed object name is unsafe: {name!r}")
        path = root / name
        if path.is_symlink() or not path.is_file():
            raise RenderExportRefused(f"render_export managed object {name!r} is not a regular file")
        return path.read_bytes()

    try:
        reference = json.loads(read(managed.get("reference")))
        config = json.loads(read(managed.get("config")))
        registry = json.loads(read(managed.get("registry")))
    except ValueError as exc:
        raise RenderExportRefused("render_export managed document is not JSON") from exc
    objects = reference.get("objects") if isinstance(reference, Mapping) else None
    if not isinstance(objects, Mapping):
        raise RenderExportRefused("render_export timeline reference lists no objects")
    present = {path.name for path in root.iterdir()} - {managed["reference"]}
    if present != set(objects):
        raise RenderExportRefused("render_export managed objects differ from the timeline reference")
    for name, row in objects.items():
        data = read(name)
        if (
            not isinstance(row, Mapping)
            or row.get("sha256") != hashlib.sha256(data).hexdigest()
            or row.get("bytes") != len(data)
        ):
            raise RenderExportRefused(f"render_export managed object {name!r} failed verification")
    params = dict(spec.get("params") or {})
    if (
        params.get("timeline_ref") != reference.get("timeline_ref")
        or params.get("expected_version") != reference.get("expected_version")
    ):
        raise RenderExportRefused("render_export task does not match its timeline reference")
    materialized = params.get("materialized_objects")
    if not isinstance(materialized, Mapping):
        raise RenderExportRefused("render_export requires the host materialized_objects handoff")
    params["materialized_objects"] = {
        str(key): str(root / name) for key, name in materialized.items() if name in objects
    }
    if len(params["materialized_objects"]) != len(materialized):
        raise RenderExportRefused("render_export materialized object is not in the timeline reference")
    task = SimpleNamespace(
        id=str(task_data.get("id", "render-export-child")),
        attempt_id=str(task_data.get("attempt_id", "")),
        created_at=str(task_data.get("created_at", "")),
        spec={
            **{key: value for key, value in spec.items() if key != "managed_snapshot"},
            "params": params,
            "timeline_snapshot": {"config": config, "registry": registry},
        },
    )
    task.worker = {
        "task_id": task.id,
        "attempt_id": task.attempt_id,
        "process_id": os.getpid(),
        "timeline_ref": reference["timeline_ref"],
        "expected_version": reference["expected_version"],
        "plan_digest": reference.get("plan_digest"),
    }
    return task


def main(argv: list[str] | None = None) -> int:
    """Narrow child-process entrypoint used by transport workers.

    The parent owns fencing and termination; this command only transforms a
    frozen task JSON into files under the caller-provided staging directory.
    It never accepts a backend configuration or a project checkout path. A
    managed task names its approved objects below ``<staging>/managed-objects``;
    the manifest then carries the worker identity the parent verifies.
    """
    import sys

    actual = list(sys.argv[1:] if argv is None else argv)
    if "--clip-mode" in actual:
        return _clip_task_main(actual)
    parser = argparse.ArgumentParser(prog="astrid-render-export-child")
    parser.add_argument("--task-json", type=Path, required=True)
    parser.add_argument("--staging-dir", type=Path, required=True)
    parser.add_argument("--deadline-seconds", type=float, default=30 * 60)
    args = parser.parse_args(argv)
    from types import SimpleNamespace

    task_data = json.loads(args.task_json.read_text(encoding="utf-8"))
    if not isinstance(task_data, Mapping):
        raise RenderExportRefused("render_export child task JSON must be an object")
    spec = task_data.get("spec")
    if isinstance(spec, Mapping) and "managed_snapshot" in spec:
        task = _managed_task(task_data, args.staging_dir)
    else:
        task = SimpleNamespace(
            id=str(task_data.get("id", "render-export-child")),
            created_at=str(task_data.get("created_at", "")),
            spec=spec,
        )
    manifest = dict(
        execute_render_export_task(
            task=task,
            staging_dir=args.staging_dir,
            deadline_seconds=args.deadline_seconds,
        )
    )
    worker = getattr(task, "worker", None)
    if worker is not None:
        manifest["worker"] = worker
    (args.staging_dir / "manifest.json").write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised by worker subprocess
    raise SystemExit(main())
