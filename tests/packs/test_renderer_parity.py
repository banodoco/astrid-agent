"""Blocking semantic parity gate for every shipped timeline renderer.

The fixtures are repository-owned JSON.  Only the tiny black H.264 video and
silent AAC audio are generated at test setup, so no binary media is committed.
Every renderer invocation below uses the production protocol transport and
``RenderService``; the ownership cases additionally cross the public executor
facade boundary.
"""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
from contextlib import nullcontext, suppress
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.execution.executor import runner as executor_runner
from astrid.core.execution.executor.registry import load_default_registry
from astrid.core.execution.executor.runner import ExecutorRunRequest, run_executor
from astrid.core.foundation import project_paths
from astrid.core.foundation.hash import sha256_file
from astrid.core.media import ffprobe_metadata_strict
from astrid.core.rendering.artifacts import validate_render_result
from astrid.core.rendering.contracts import (
    SCHEMA_VERSION,
    AudioOwnership,
    RendererErrorKind,
    RenderRequest,
)
from astrid.core.rendering.errors import (
    RendererException,
    RendererInternalError,
    RendererTimeoutError,
    exception_from_error,
    make_renderer_error,
)
from astrid.core.rendering.registry import load_default_registries
from astrid.core.rendering.service import RenderService
from astrid.core.rendering.transport import CommandTransport
from astrid.core.subprocess_env import (
    TASK_PROJECT_ENV,
    TASK_RUN_ID_ENV,
    TASK_STEP_ID_ENV,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("renderer_execution_environment")]

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "astrid" / "core" / "rendering" / "fixtures" / "renderer_parity"
RAW_PACK = ROOT / "tests" / "fixtures" / "renderer_packs" / "raw_command"
RAW_REQUESTS = RAW_PACK / "requests"
REMOTION = ROOT / "remotion"
CANVAS = {"width": 160, "height": 90, "fps": 10}
SEMANTIC_FIXTURES = (
    "media-only",
    "effect-clip",
    "text-card",
    "audio-reactive-colour",
    "transition-windows",
)
PARENT_RUN_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAT"
TASK_STEP_ID = "render"


class _ParityTransport(CommandTransport):
    """Launch the real Remotion backend through the static-asset test wrapper."""

    def run(self, verb, command, **kwargs):
        backend = kwargs.get("backend") or self.backend
        if backend == "rendering.remotion":
            cwd = Path(kwargs["cwd"])
            backend_script = cwd / str(command[-1])
            command = [
                sys.executable,
                str(FIXTURES / "remotion_backend_wrapper.py"),
                backend_script,
            ]
        return super().run(verb, command, **kwargs)


def _transport_factory(backend: str) -> CommandTransport:
    return _ParityTransport(backend)


def _managed_transport_factory(backend: str) -> CommandTransport:
    """Plain production transport: no wrapper command substitution.

    The real backend then uses the production ``AssetMaterializer``
    (``needs_server`` is true), so root preparation serves its staging
    directory through ``InvocationAssetServer`` on 127.0.0.1 for the
    duration of the render.
    """

    return CommandTransport(backend)


def _json(path: Path) -> dict:
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict), f"fixture must be a JSON object: {path}"
    return payload


@pytest.fixture(scope="session")
def parity_media(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Stage semantic JSON and generate the only binary test inputs."""

    root = tmp_path_factory.mktemp("renderer-parity-media")
    shutil.copy2(FIXTURES / "assets.json", root / "assets.json")
    overrides = _json(FIXTURES / "theme-overrides.json")
    for name in (*SEMANTIC_FIXTURES, "empty"):
        payload = _json(FIXTURES / f"{name}.timeline.json")
        payload["theme_overrides"] = copy.deepcopy(overrides)
        payload["theme_overrides"]["visual"]["canvas"] = dict(CANVAS)
        (root / f"{name}.timeline.json").write_text(
            json.dumps(payload, indent=2) + "\n",
            encoding="utf-8",
        )

    commands = (
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=160x90:r=10:d=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-an",
            str(root / "black.mp4"),
        ],
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo",
            "-t",
            "2",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            str(root / "silence.m4a"),
        ],
    )
    for command in commands:
        subprocess.run(command, check=True, capture_output=True, text=True)
    return root


@pytest.fixture
def service(tmp_path: Path) -> RenderService:
    """Production registries plus an isolated copy of the Batch-2 raw pack."""

    extra_root = tmp_path / "extra-packs"
    extra_root.mkdir()
    shutil.copytree(RAW_PACK, extra_root / "raw_command")
    registries = load_default_registries(
        ROOT,
        extra_pack_roots=(str(extra_root),),
    )
    return RenderService(registries=registries, transport_factory=_transport_factory)


@pytest.fixture
def service_managed_assets(tmp_path: Path) -> RenderService:
    """Same isolated registries as ``service``, without the static wrapper.

    Used only by ``test_element_only_ffmpeg_remotion_parity``: its timeline
    carries an audio clip, and audio preparation requires the managed
    asset server, which the static-public wrapper deliberately lacks.
    With the plain transport the production materializer starts
    ``InvocationAssetServer`` (loopback 127.0.0.1 only, no external
    network) when ``materializer.needs_server`` is true, and the render's
    own lifecycle closes it.  Every other test keeps the wrapper path.
    The witness also supplies its silent audio through the production
    host handoff (``materialized_root``/``materialized_objects`` on the
    request), which is the only form the real materializer accepts.
    """

    extra_root = tmp_path / "extra-packs"
    extra_root.mkdir()
    shutil.copytree(RAW_PACK, extra_root / "raw_command")
    registries = load_default_registries(
        ROOT,
        extra_pack_roots=(str(extra_root),),
    )
    return RenderService(
        registries=registries,
        transport_factory=_managed_transport_factory,
    )


@pytest.fixture
def remotion_static_assets(monkeypatch: pytest.MonkeyPatch):
    """Use Remotion's bundle server where this harness forbids extra sockets."""

    public_root = REMOTION / "public"
    existed = public_root.is_dir()
    public_root.mkdir(exist_ok=True)
    yield
    if not existed:
        with suppress(OSError):
            public_root.rmdir()


def _request(
    media_root: Path,
    fixture: str,
    output_name: str,
    *,
    audio: AudioOwnership | None = None,
    backend_config: dict[str, dict] | None = None,
    materialized_root: str | None = None,
    materialized_objects: dict[str, str] | None = None,
) -> RenderRequest:
    return RenderRequest(
        schema_version=SCHEMA_VERSION,
        timeline_path=str(media_root / f"{fixture}.timeline.json"),
        assets_registry_path=str(media_root / "assets.json"),
        output_name=output_name,
        audio=audio,
        backend_config=backend_config or {},
        materialized_root=materialized_root,
        materialized_objects=materialized_objects or {},
        metadata={"fixture": fixture, "gate": "renderer-parity"},
    )


def _render(
    service: RenderService,
    media_root: Path,
    tmp_path: Path,
    fixture: str,
    selector: str,
    *,
    output_name: str | None = None,
    audio: AudioOwnership | None = None,
    backend_config: dict[str, dict] | None = None,
    materialized_root: str | None = None,
    materialized_objects: dict[str, str] | None = None,
) -> tuple[Path, dict]:
    name = output_name or f"{fixture}-{selector.replace('.', '-')}.mp4"
    output = tmp_path / name
    result = service.render_request(
        _request(
            media_root,
            fixture,
            name,
            audio=audio,
            backend_config=backend_config,
            materialized_root=materialized_root,
            materialized_objects=materialized_objects,
        ),
        selector=selector,
        out_path=output,
    )
    assert result == output
    assert output.is_file() and output.stat().st_size > 0
    sidecar = Path(f"{output}.provenance.json")
    assert sidecar.is_file()
    payload = _json(sidecar)
    assert payload["output"] == str(output.resolve())
    return output, payload


def _is_managed_chromium_denial(exc: RendererException) -> bool:
    """Identify only the expected host sandbox's Chromium bootstrap denial."""

    message = str(exc)
    return (
        exc.error.kind == "internal"
        and "MachPortRendezvousServer" in message
        and "Permission denied (1100): local HTTP asset server blocked:" in message
    )


def _assert_managed_chromium_denial(exc: RendererException, output: Path) -> None:
    """Accept only the host sandbox's macOS bootstrap denial, never render errors."""

    assert _is_managed_chromium_denial(exc)
    assert not output.exists()
    assert not Path(f"{output}.provenance.json").exists()
    assert not list(output.parent.glob(f".{output.name}.render-service-*"))


@pytest.mark.parametrize(
    ("kind", "message", "expected_type"),
    (
        (
            "timeout",
            "render service failed: Timeout (>120.0s) from pytest-timeout.",
            RendererTimeoutError,
        ),
        (
            "internal",
            "render service failed: Remotion exited without producing an artifact.",
            RendererInternalError,
        ),
        (
            "internal",
            "render service failed: Permission denied (1100): unrelated renderer failure.",
            RendererInternalError,
        ),
    ),
)
def test_non_denial_renderer_errors_are_not_masked(
    kind: RendererErrorKind,
    message: str,
    expected_type: type[RendererException],
) -> None:
    """The denial compatibility path must preserve every other failure."""

    original = exception_from_error(
        make_renderer_error(
            kind,
            backend="rendering.remotion",
            message=message,
            details={"sentinel": "preserve-me"},
        )
    )
    assert isinstance(original, expected_type)
    assert not _is_managed_chromium_denial(original)

    with pytest.raises(expected_type) as caught:
        try:
            raise original
        except RendererException as exc:
            # This mirrors both Remotion call sites.  A non-denial error must
            # use a bare raise so pytest-timeout/internal details survive.
            if _is_managed_chromium_denial(exc):
                _assert_managed_chromium_denial(exc, Path("/unreachable/output.mp4"))
                return
            raise

    assert caught.value is original
    assert caught.value.error.details["sentinel"] == "preserve-me"


def _assert_tiny_semantic_video(path: Path, *, duration: float) -> None:
    probe = ffprobe_metadata_strict(path)
    assert probe.width == CANVAS["width"]
    assert probe.height == CANVAS["height"]
    # A stream-copied concat's measured avg_frame_rate lands within one frame
    # of the canonical rate (AAC-grid timestamp rounding); the planned frame
    # count is authoritative, so accept a frame-accurate tolerance.
    assert probe.fps == pytest.approx(CANVAS["fps"], abs=0.5 / duration)
    assert probe.duration_seconds == pytest.approx(duration, abs=0.12)


def _visual_only_fixture(parity_media: Path, tmp_path: Path) -> Path:
    root = tmp_path / "visual-only"
    root.mkdir()
    for name in ("assets.json", "black.mp4", "silence.m4a"):
        shutil.copy2(parity_media / name, root / name)
    timeline = _json(parity_media / "media-only.timeline.json")
    timeline["tracks"] = [track for track in timeline["tracks"] if track["kind"] == "visual"]
    timeline["clips"] = [clip for clip in timeline["clips"] if clip["track"] == "source"]
    (root / "visual-only.timeline.json").write_text(
        json.dumps(timeline, indent=2) + "\n",
        encoding="utf-8",
    )
    return root


def test_repository_fixtures_are_populated_and_reuse_default_theme_golden() -> None:
    for name in SEMANTIC_FIXTURES:
        payload = _json(FIXTURES / f"{name}.timeline.json")
        assert payload.get("tracks"), f"semantic fixture has no tracks: {name}"
        assert payload.get("clips"), f"semantic fixture has no clips: {name}"
    empty = _json(FIXTURES / "empty.timeline.json")
    assert empty["tracks"] == [] and empty["clips"] == []

    overrides = _json(FIXTURES / "theme-overrides.json")
    golden = _json(ROOT / "tests" / "golden" / "hype" / "merged_render_props.json")
    assert overrides["visual"] == golden["theme"]["visual"]


def test_empty_timeline_is_rejected_and_failure_workspace_is_clean(
    service: RenderService,
    tmp_path: Path,
) -> None:
    output = tmp_path / "empty.mp4"
    request = RenderRequest(
        schema_version=SCHEMA_VERSION,
        timeline_path=str(FIXTURES / "empty.timeline.json"),
        assets_registry_path=str(FIXTURES / "assets.json"),
        output_name=output.name,
        backend_config={},
    )
    with pytest.raises(RendererException) as caught:
        service.render_request(request, selector="rendering.ffmpeg", out_path=output)
    assert caught.value.error.kind == "unsupported"
    assert not output.exists()
    assert not Path(f"{output}.provenance.json").exists()
    assert not list(tmp_path.glob(".*.render-service-*"))


@pytest.mark.parametrize("fixture", SEMANTIC_FIXTURES)
@pytest.mark.ffmpeg
def test_real_remotion_renders_each_semantic_variant(
    fixture: str,
    parity_media: Path,
    service: RenderService,
    tmp_path: Path,
    remotion_static_assets: None,
    remotion_runtime_environment: None,
) -> None:
    expected_output = tmp_path / f"{fixture}-rendering-remotion.mp4"
    try:
        output, sidecar = _render(
            service,
            parity_media,
            tmp_path,
            fixture,
            "rendering.remotion",
            audio=AudioOwnership.RENDERED,
            backend_config={
                "rendering.remotion": {
                    "project_dir": str(REMOTION),
                    "composition_id": "TimelineComposition",
                }
            },
        )
    except RendererException as exc:
        if not _is_managed_chromium_denial(exc):
            raise
        _assert_managed_chromium_denial(exc, expected_output)
        return
    duration = 2.0 if fixture == "transition-windows" else 0.6
    _assert_tiny_semantic_video(output, duration=duration)
    routing = sidecar["routing"]
    assert routing["backend"] == "rendering.remotion"
    assert routing["resolved_backends"] == ["rendering.remotion"]
    assert sidecar["audio_ownership"] == "rendered"


@pytest.mark.parametrize("fixture", ("media-only", "audio-reactive-colour"))
@pytest.mark.ffmpeg
def test_real_ffmpeg_renders_supported_semantic_variants(
    fixture: str,
    parity_media: Path,
    service: RenderService,
    tmp_path: Path,
) -> None:
    output, sidecar = _render(
        service,
        parity_media,
        tmp_path,
        fixture,
        "rendering.ffmpeg",
        audio=AudioOwnership.RENDERED,
    )
    _assert_tiny_semantic_video(output, duration=0.6)
    assert sidecar["routing"]["resolved_backends"] == ["rendering.ffmpeg"]
    assert sidecar["audio_ownership"] == "rendered"
    if fixture == "audio-reactive-colour":
        fragment = sidecar["backend_fragments"]["rendering.ffmpeg"]
        assert fragment["specialization"]["id"] == "audio-reactive-colour/v1"


ELEMENT_ONLY_RECT = (40, 20, 80, 50)  # x, y, width, height on the 160x90 canvas
ELEMENT_ONLY_COLOUR = (255, 0, 0)
ELEMENT_ONLY_FRAMES = 10
ELEMENT_ONLY_SILENCE_OBJECT = "object-silence"


def _local_text_card_ref() -> dict:
    """The local pack's ``text-card`` effect, pinned at its registered revision (a stale pin is refused)."""

    from astrid.core.element import catalog as element_catalog

    for descriptor in element_catalog.list_element_descriptors(include_shadowed=True):
        if (descriptor["kind"], descriptor["id"], descriptor["packId"]) == ("effect", "text-card", "local"):
            return {"id": "text-card", "kind": "effect", "packId": "local", "revision": descriptor["revision"]}
    raise AssertionError("local text-card element not registered")


def _element_only_root(parity_media: Path, tmp_path: Path) -> Path:
    """Stage an element-only timeline: one Remotion element, no media clips."""

    root = tmp_path / "element-only"
    root.mkdir()
    # Remotion always renders an audio track, so the picture-only element
    # timeline carries one silent audio clip (no visual media clips).
    shutil.copy2(parity_media / "silence.m4a", root / "silence.m4a")
    # Derived managed form: the production AssetMaterializer rejects a
    # bare ``file`` locator, while rendering.ffmpeg probes the local file.
    # The witness therefore hands the staged bytes to the render request
    # as a runtime-materialized object (the production host handoff),
    # keyed by ELEMENT_ONLY_SILENCE_OBJECT under ``root``, and points
    # ``file`` at that same attempt-local path inside the root.
    (root / "assets.json").write_text(
        json.dumps(
            {
                "assets": {
                    "silence": {
                        "file": str(root / "silence.m4a"),
                        "media_id": ELEMENT_ONLY_SILENCE_OBJECT,
                        "content_sha256": sha256_file(root / "silence.m4a"),
                        "type": "audio/mp4",
                        "duration": 2.0,
                    }
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )
    staged = _json(parity_media / "media-only.timeline.json")
    x, y, width, height = ELEMENT_ONLY_RECT
    seconds = ELEMENT_ONLY_FRAMES / CANVAS["fps"]
    timeline = {
        "theme": "banodoco-default",
        "theme_overrides": staged["theme_overrides"],
        "tracks": [
            {"id": "cards", "kind": "visual", "label": "Cards"},
            {"id": "audio", "kind": "audio", "label": "Audio"},
        ],
        "clips": [
            {
                "id": "solid",
                "track": "cards",
                "clipType": "text-card",
                "at": 0,
                "hold": seconds,
                "x": x,
                "y": y,
                "width": width,
                "height": height,
                # The public rendering-pack text-card has no ``background`` and fades glyphs in from frame 18, so
                # a 10-frame clip never shows it. The local pack's card draws a full-bleed ``background`` rectangle
                # when ``content`` is empty (``content`` is still required by the shared schema).
                "elementRef": _local_text_card_ref(),
                "params": {"content": "", "background": "#FF0000"},
            },
            {
                "id": "audio_silence",
                "track": "audio",
                "clipType": "media",
                "asset": "silence",
                "at": 0,
                "from": 0,
                "to": seconds,
                "speed": 1,
                "volume": 0,
            },
        ],
    }
    (root / "element-only.timeline.json").write_text(
        json.dumps(timeline, indent=2) + "\n", encoding="utf-8"
    )
    return root


def _decode_frames(path: Path) -> list[bytes]:
    raw = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path),
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ],
        check=True,
        capture_output=True,
    ).stdout
    frame_size = CANVAS["width"] * CANVAS["height"] * 3
    assert len(raw) % frame_size == 0, f"ragged frame bytes decoding {path}"
    return [raw[i : i + frame_size] for i in range(0, len(raw), frame_size)]


def _region_mean(frame: bytes, x0: int, y0: int, x1: int, y1: int) -> tuple[float, float, float]:
    totals = [0, 0, 0]
    count = 0
    width = CANVAS["width"]
    for row in range(y0, y1):
        base = (row * width + x0) * 3
        for offset in range(base, base + (x1 - x0) * 3, 3):
            totals[0] += frame[offset]
            totals[1] += frame[offset + 1]
            totals[2] += frame[offset + 2]
            count += 1
    return tuple(total / count for total in totals)  # type: ignore[return-value]


def _region_max_diff(a: bytes, b: bytes, x0: int, y0: int, x1: int, y1: int) -> int:
    width = CANVAS["width"]
    worst = 0
    for row in range(y0, y1):
        base = (row * width + x0) * 3
        end = base + (x1 - x0) * 3
        for offset in range(base, end):
            worst = max(worst, abs(a[offset] - b[offset]))
    return worst


def _is_element_only_venue_refusal(exc: RendererException) -> bool:
    # The static-public parity wrapper has no managed server for audio
    # preparation. This exact fixture limitation is not measured parity.
    # On the plain (managed-asset) transport path a venue that forbids
    # loopback sockets instead fails to start InvocationAssetServer,
    # which root preparation surfaces with this exact message; that is
    # likewise a venue refusal, never measured parity.
    return (
        _is_managed_chromium_denial(exc)
        or (
            exc.error.kind == "protocol"
            and exc.error.backend == "rendering.remotion"
            and exc.error.message == "audio preparation requires the managed asset server"
            and exc.error.details.get("error_type") == "ValueError"
        )
        or "Permission denied (1100): local HTTP asset server blocked:" in exc.error.message
    )


def _assert_element_only_venue_refusal(
    exc: RendererException, output: Path, request: pytest.FixtureRequest,
) -> None:
    assert _is_element_only_venue_refusal(exc)
    if _is_managed_chromium_denial(exc):
        _assert_managed_chromium_denial(exc, output)
    else:
        assert not output.exists()
        assert not Path(f"{output}.provenance.json").exists()
        assert not list(output.parent.glob(f".{output.name}.render-service-*"))
    request.node.user_properties.extend([
        ("ea3c_outcome", "venue_refused"),
        ("ea3c_refusal", exc.error.message),
        ("ea3c_parity_measured", "false"),
    ])
    print(
        f"EA-3c VENUE-REFUSED: {exc.error.message}; "
        "frame count and pixel parity were not measured"
    )


@pytest.mark.parametrize(
    ("overrides", "accepted"),
    (
        ({}, True),
        ({"backend": "rendering.ffmpeg"}, False),
        ({"kind": "internal"}, False),
        ({"kind": "timeout"}, False),
        ({"message": "audio managed source failed integrity check"}, False),
        ({"message": "audio preparation requires the managed asset server: unexpected"}, False),
        ({"details": {}}, False),
        ({"details": {"error_type": "RuntimeError"}}, False),
    ),
)
def test_element_only_venue_refusal_requires_exact_cause(overrides: dict, accepted: bool) -> None:
    fields = {
        "kind": "protocol",
        "backend": "rendering.remotion",
        "message": "audio preparation requires the managed asset server",
        "details": {"error_type": "ValueError"},
        **overrides,
    }
    exc = exception_from_error(make_renderer_error(**fields))
    assert _is_element_only_venue_refusal(exc) is accepted


@pytest.mark.ffmpeg
def test_element_only_ffmpeg_remotion_parity(
    parity_media: Path,
    service_managed_assets: RenderService,
    tmp_path: Path,
    remotion_static_assets: None,
    remotion_runtime_environment: None,
    request: pytest.FixtureRequest,
) -> None:
    """Element-only witness (RS1.10): FFmpeg's element pass over black vs whole-timeline Remotion.

    The same resolved snapshot (160x90 canvas, 10 fps, 10 frames, one solid red
    ``text-card`` element and no media clips) is rendered through
    ``rendering.ffmpeg`` (Remotion renders only the element window to an alpha
    intermediate; FFmpeg composites it over a black spine) and through the old
    whole-timeline ``rendering.remotion`` path.  Frame counts must match, the
    solid interior must match the known colour in both outputs, and the only
    explained full-frame difference is the background: transparent in the
    intermediate, hence black under FFmpeg, while Remotion paints the theme
    background.  Any other discrepancy fails here with the measured per-frame
    RGB mean/max error in the assertion message. A recognized venue refusal
    checks cleanup and records that parity was not measured.

    Both renders go through ``service_managed_assets`` (plain production
    transport, no static-public wrapper), so the real backend runs with
    the managed loopback asset server that audio preparation requires.
    A venue that blocks loopback sockets still ends in the recognised
    venue refusal above, recorded as not measured.
    """

    root = _element_only_root(parity_media, tmp_path)
    materialized_objects = {
        ELEMENT_ONLY_SILENCE_OBJECT: str(root / "silence.m4a"),
    }
    remotion_expected = tmp_path / "element-only-remotion.mp4"
    try:
        remotion_out, remotion_sidecar = _render(
            service_managed_assets,
            root,
            tmp_path,
            "element-only",
            "rendering.remotion",
            output_name=remotion_expected.name,
            audio=AudioOwnership.RENDERED,
            backend_config={
                "rendering.remotion": {
                    "project_dir": str(REMOTION),
                    "composition_id": "TimelineComposition",
                }
            },
            materialized_root=str(root),
            materialized_objects=materialized_objects,
        )
    except RendererException as exc:
        if not _is_element_only_venue_refusal(exc):
            raise
        _assert_element_only_venue_refusal(exc, remotion_expected, request)
        return
    ffmpeg_expected = tmp_path / "element-only-ffmpeg.mp4"
    try:
        ffmpeg_out, ffmpeg_sidecar = _render(
            service_managed_assets,
            root,
            tmp_path,
            "element-only",
            "rendering.ffmpeg",
            output_name=ffmpeg_expected.name,
            audio=AudioOwnership.RENDERED,
            backend_config={
                "rendering.ffmpeg": {
                    "remotion": {
                        "project_dir": str(REMOTION),
                        "composition_id": "TimelineComposition",
                    }
                }
            },
            materialized_root=str(root),
            materialized_objects=materialized_objects,
        )
    except RendererException as exc:
        if not _is_element_only_venue_refusal(exc):
            raise
        _assert_element_only_venue_refusal(exc, ffmpeg_expected, request)
        return

    assert remotion_sidecar["routing"]["resolved_backends"] == ["rendering.remotion"]
    assert ffmpeg_sidecar["routing"]["resolved_backends"] == ["rendering.ffmpeg"]
    fragment = ffmpeg_sidecar["backend_fragments"]["rendering.ffmpeg"]
    assert [w["clip_ids"] for w in fragment["element_windows"]] == [["solid"]]

    remotion_frames = _decode_frames(remotion_out)
    ffmpeg_frames = _decode_frames(ffmpeg_out)
    assert len(remotion_frames) == len(ffmpeg_frames) == ELEMENT_ONLY_FRAMES, (
        f"frame counts differ: remotion={len(remotion_frames)} ffmpeg={len(ffmpeg_frames)}"
    )

    x, y, width, height = ELEMENT_ONLY_RECT
    inset = 10  # stay clear of rect edges and chroma subsampling bleed
    inner = (x + inset, y + inset, x + width - inset, y + height - inset)
    known = ELEMENT_ONLY_COLOUR
    per_frame: list[str] = []
    background_per_frame: list[str] = []
    for index, (remotion_frame, ffmpeg_frame) in enumerate(
        zip(remotion_frames, ffmpeg_frames, strict=True)
    ):
        total = 0
        worst = 0
        for offset in range(len(remotion_frame)):
            diff = abs(remotion_frame[offset] - ffmpeg_frame[offset])
            total += diff
            worst = max(worst, diff)
        mean = total / len(remotion_frame)
        interior_max = _region_max_diff(remotion_frame, ffmpeg_frame, *inner)
        per_frame.append(
            f"frame {index}: mean={mean:.3f} max={worst} interior_max={interior_max}"
        )
        for label, frame in (("remotion", remotion_frame), ("ffmpeg", ffmpeg_frame)):
            # Solid interior: opaque pixels at the known colour (the card
            # background and/or its glyph ink) must be present in both outputs.
            ink = 0
            for row in range(inner[1], inner[3]):
                base = (row * CANVAS["width"] + inner[0]) * 3
                for offset in range(base, base + (inner[2] - inner[0]) * 3, 3):
                    if all(
                        abs(frame[offset + c] - known[c]) <= 8 for c in range(3)
                    ):
                        ink += 1
            assert ink >= 50, (
                f"{label} frame {index} interior has only {ink} pixels within 8/255 "
                f"of known colour {known}; " + "; ".join(per_frame)
            )
        assert interior_max <= 8, (
            f"frame {index}: interior RGB max error {interior_max} exceeds 8/255; "
            f"mean={mean:.3f} max={worst}; " + "; ".join(per_frame)
        )
        # The transparent element background is black in the FFmpeg output and
        # the theme background (#050814) in the Remotion output; that delta is
        # the only explained full-frame difference.
        ffmpeg_bg = _region_mean(ffmpeg_frame, 0, 0, 5, 5)
        remotion_bg = _region_mean(remotion_frame, 0, 0, 5, 5)
        background_per_frame.append(
            f"frame {index}: ffmpeg_bg={ffmpeg_bg} remotion_bg={remotion_bg}"
        )
        assert all(abs(v) <= 8 for v in ffmpeg_bg), (
            f"frame {index}: ffmpeg transparent background {ffmpeg_bg} is not black "
            f"(within 8/255); " + "; ".join(per_frame)
        )
        assert all(abs(v - want) <= 8 for v, want in zip(remotion_bg, (5, 8, 20), strict=True)), (
            f"frame {index}: remotion background {remotion_bg} is not the theme "
            f"background (5, 8, 20) within 8/255; " + "; ".join(per_frame)
        )
        assert mean <= 12, (
            f"frame {index}: unexplained full-frame mean RGB error {mean:.3f} "
            f"(background black-vs-theme delta accounts for about 8); "
            + "; ".join(per_frame)
        )

    request.node.user_properties.extend([
        ("ea3c_outcome", "measured"),
        ("ea3c_parity_measured", "true"),
        ("ea3c_remotion_frames", str(len(remotion_frames))),
        ("ea3c_ffmpeg_frames", str(len(ffmpeg_frames))),
        ("ea3c_per_frame", "; ".join(per_frame)),
        ("ea3c_background", "; ".join(background_per_frame)),
    ])
    print(
        f"EA-3c MEASURED: remotion_frames={len(remotion_frames)} "
        f"ffmpeg_frames={len(ffmpeg_frames)}; " + "; ".join(per_frame)
        + "; backgrounds: " + "; ".join(background_per_frame)
    )


@pytest.mark.ffmpeg
def test_raw_fixture_renderer_is_real_deterministic_and_honors_output_names(
    parity_media: Path,
    service: RenderService,
    tmp_path: Path,
) -> None:
    outputs: list[Path] = []
    for name in ("hype.mp4", "parity.mp4"):
        output, sidecar = _render(
            service,
            parity_media,
            tmp_path,
            "media-only",
            "raw_command.renderer",
            output_name=name,
            audio=AudioOwnership.RENDERED,
            backend_config={"raw_command.renderer": {"mode": "solid"}},
        )
        outputs.append(output)
        assert sidecar["routing"]["resolved_backends"] == ["raw_command.renderer"]
        assert sidecar["audio_ownership"] == "rendered"
    assert sha256_file(outputs[0]) == sha256_file(outputs[1])


@pytest.mark.ffmpeg
def test_audio_none_is_published_but_passthrough_requires_host_completion(
    parity_media: Path,
    service: RenderService,
    tmp_path: Path,
) -> None:
    visual_root = _visual_only_fixture(parity_media, tmp_path)
    output, sidecar = _render(
        service,
        visual_root,
        tmp_path,
        "visual-only",
        "rendering.ffmpeg",
        output_name="visual-only.mp4",
        audio=AudioOwnership.NONE,
    )
    probe = ffprobe_metadata_strict(output)
    assert probe.has_audio_stream is False
    assert sidecar["audio_ownership"] == "none"

    passthrough = tmp_path / "passthrough.mp4"
    with pytest.raises(RendererException) as caught:
        service.render_request(
            _request(
                visual_root,
                "visual-only",
                passthrough.name,
                audio=AudioOwnership.PASSTHROUGH,
            ),
            selector="rendering.ffmpeg",
            out_path=passthrough,
        )
    assert caught.value.error.kind == "unsupported"
    assert not passthrough.exists()
    assert not Path(f"{passthrough}.provenance.json").exists()
    assert not list(tmp_path.glob(".*.render-service-*"))


def test_real_raw_artifact_with_tampered_bytes_is_rejected(tmp_path: Path) -> None:
    workspace = tmp_path / "raw-invalid"
    workspace.mkdir()
    shutil.copy2(RAW_REQUESTS / "timeline.json", workspace / "timeline.json")
    request_path = workspace / "request.json"
    request_path.write_text(
        (RAW_REQUESTS / "render.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    result_path = workspace / "result.json"
    result = CommandTransport("raw_command.renderer").run(
        "render",
        [sys.executable, "backend.py"],
        request_path=request_path,
        result_path=result_path,
        cwd=RAW_PACK,
        timeout=30,
    )
    artifact = workspace / result.video.path
    artifact.write_bytes(artifact.read_bytes() + b"tampered")
    with pytest.raises(RendererException) as caught:
        validate_render_result(
            result,
            expected_profile=result.video.profile,
            workspace_root=workspace,
        )
    assert caught.value.error.kind == "invalid_artifact"


def _clear_task_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "ASTRID_PROJECT_RUN",
        "ASTRID_TASK_RUN_ID",
        "ASTRID_TASK_PROJECT",
        "ASTRID_TASK_STEP_ID",
        "ASTRID_TASK_ITEM_ID",
        "ASTRID_TASK_ITERATION",
        "ASTRID_RUN_ID",
        "ASTRID_PARENT_RUN_ID",
    ):
        monkeypatch.delenv(name, raising=False)


def _fake_render_process(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(argv, **_kwargs) -> int:
        arguments = [str(item) for item in argv]
        out = Path(arguments[arguments.index("--out") + 1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"facade-boundary-mp4")
        Path(f"{out}.provenance.json").write_text("{}", encoding="utf-8")
        return 0

    monkeypatch.setattr(executor_runner, "run_subprocess_with_capture", fake_run)
    monkeypatch.setattr(
        executor_runner,
        "open_run_log_capture",
        lambda *_args, **_kwargs: nullcontext(SimpleNamespace(stdout=None, stderr=None)),
    )


@pytest.mark.parametrize(
    ("attached", "output_name"),
    ((False, "hype.mp4"), (True, "attached-parity.mp4")),
)
@pytest.mark.ffmpeg
def test_public_facade_standalone_and_attached_run_ownership(
    attached: bool,
    output_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    parity_media: Path,
) -> None:
    projects_root = tmp_path / "projects"
    monkeypatch.setenv(project_paths.PROJECTS_ROOT_ENV, str(projects_root))
    _clear_task_env(monkeypatch)
    (projects_root / "demo").mkdir(parents=True, exist_ok=True)
    inputs_root = projects_root / "demo" / "inputs"
    inputs_root.mkdir(parents=True)
    timeline = inputs_root / "hype.timeline.json"
    assets = inputs_root / "hype.assets.json"
    # The ownership assertion must reach the runner's staging boundary with a
    # renderer-valid request; an empty timeline is correctly rejected before
    # the fake child process can exercise ownership behavior.
    shutil.copy2(parity_media / "media-only.timeline.json", timeline)
    shutil.copy2(parity_media / "assets.json", assets)
    shutil.copy2(parity_media / "black.mp4", inputs_root / "black.mp4")
    shutil.copy2(parity_media / "silence.m4a", inputs_root / "silence.m4a")
    inputs = {
        "timeline": str(timeline),
        "timeline_ref": "main",
        "assets_registry": str(assets),
        "selector": "rendering.ffmpeg",
        "output_name": output_name,
    }
    _fake_render_process(monkeypatch)

    if attached:
        monkeypatch.setenv(TASK_PROJECT_ENV, "demo")
        monkeypatch.setenv(TASK_RUN_ID_ENV, PARENT_RUN_ID)
        monkeypatch.setenv(TASK_STEP_ID_ENV, TASK_STEP_ID)

    # ``run_executor`` is the lower-level capability runner.  Kernel-backed
    # SDK invocation supplies its private staging root before reaching this
    # seam; direct callers must provide the equivalent staging path.  Keeping
    # this explicit prevents the test from asserting the retired runner-owned
    # run.json ledger behavior.
    if attached:
        staging_root = tmp_path / "attached-render-staging"
    else:
        staging_root = tmp_path / "standalone-render-staging"

    result = run_executor(
        ExecutorRunRequest(
            executor_id="rendering.render",
            out=staging_root,
            project="demo",
            inputs=inputs,
            projects_root=projects_root,
            project_was_auto_resolved=True,
            run_root=staging_root,
        ),
        load_default_registry(),
    )
    assert result.returncode == 0
    run_jsons = sorted((projects_root / "demo" / "runs").glob("**/run.json"))
    if attached:
        assert run_jsons == []
        assert result.run_root == staging_root
        assert not (staging_root / "run.json").exists()
    else:
        assert run_jsons == []
        assert result.run_root == staging_root
    assert (result.run_root / output_name).is_file()


def test_remotion_typecheck_is_blocking_when_dependencies_are_installed(tmp_path: Path) -> None:
    if not (REMOTION / "node_modules").is_dir():
        return
    assert shutil.which("node") is not None, "remotion/node_modules exists but node is missing"
    assert shutil.which("npm") is not None, "remotion/node_modules exists but npm is missing"
    # Never write the tracked types file from a test: regenerate into tmp_path and
    # require it to match the committed file (drift check), then typecheck the committed file.
    generated = tmp_path / "types.generated.ts"
    subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "gen_remotion_types.py"), str(generated)],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    committed = (REMOTION / "src" / "types.generated.ts").read_text(encoding="utf-8")
    assert generated.read_text(encoding="utf-8") == committed, (
        "remotion/src/types.generated.ts is stale; regenerate with scripts/gen_remotion_types.py"
    )
    completed = subprocess.run(
        ["npm", "run", "typecheck"],
        cwd=REMOTION,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, (
        "Remotion typecheck failed:\n" + completed.stdout + "\n" + completed.stderr
    )
