"""T7.6 freeze — epic-wide final assertions for the renderer epic.

These are the freeze-level locks requested by the T7.6 brief.  They reuse the
exact fixtures the earlier batches introduced (``test_service``'s fake
transport harness) so the freeze
asserts the same behavior from the whole-workspace angle:

* every canonical built-in path (remotion, ffmpeg, optimized, and
  audio-reactive) commits exactly one video and exactly one sidecar, and
  leaves no temporary invocation workspace behind;
* every failure path (renderer, finalizer, support) removes its temporary
  artifacts and never commits a sidecar;
* the package ships the frozen data (schemas + manifests + parity fixtures)
  and the default registries expose exactly the frozen built-in surface.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from astrid.core.rendering.contracts import RendererManifest
from astrid.core.rendering.errors import (
    RendererBinaryMissingError,
    RendererInternalError,
)
from astrid.core.rendering.registry import (
    ExecutionEligibility,
    FinalizerRegistry,
    PlannerRegistry,
    RendererRegistry,
    RenderingCandidate,
    load_default_registries,
)
from astrid.core.rendering.service import RenderService

# Reuse the exact fixtures the earlier batches locked (sibling test modules;
# `tests/` is a package, and this import style is used repo-wide).
from tests.core.rendering.test_package_data import FIXTURES, RENDERING_MANIFESTS, SCHEMAS
from tests.core.rendering.test_service import (
    FakeTransport,
    _plan,
    _real_media_inputs,
    _real_service,
    _request,
    _service,
)

# ---------------------------------------------------------------------------
# Every built-in path -> exactly one video + one committed sidecar
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("selector", "plan_segments", "backend_config", "expect_finalize", "expected_engine"),
    [
        pytest.param(
            "rendering.remotion", None, {}, False, "rendering.remotion", id="remotion"
        ),
        pytest.param(
            "rendering.ffmpeg", None, {}, False, "rendering.ffmpeg", id="ffmpeg"
        ),
        pytest.param(
            "rendering.ffmpeg",
            None,
            {"rendering.ffmpeg": {"mode": "optimized", "stream_copy": True}},
            False,
            "rendering.ffmpeg",
            id="optimized",
        ),
        pytest.param(
            "rendering.ffmpeg",
            None,
            {"rendering.ffmpeg": {"audio_reactive": True}},
            False,
            "rendering.ffmpeg",
            id="audio-reactive",
        ),
    ],
)
def test_freeze_builtin_paths_one_video_one_committed_sidecar(
    tmp_path: Path,
    selector: str,
    plan_segments: tuple[int, ...] | None,
    backend_config: dict[str, dict[str, Any]],
    expect_finalize: bool,
    expected_engine: str,
) -> None:
    transport = FakeTransport()
    service = _service(tmp_path, transport)
    output = tmp_path / "freeze-builtin.mp4"
    request = replace(_request(tmp_path), backend_config=backend_config)

    service.render_request(request, selector=selector, out_path=output)

    # Exactly one video, committed at the requested path.
    assert sorted(tmp_path.glob("*.mp4")) == [output]
    # Exactly one committed sidecar, next to that video.
    sidecars = sorted(tmp_path.glob("*.provenance.json"))
    assert sidecars == [Path(f"{output}.provenance.json")]
    payload = json.loads(sidecars[0].read_text(encoding="utf-8"))
    assert payload["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert payload["output"] == str(output.resolve())
    assert payload["engine"] == expected_engine
    if expect_finalize:
        assert ("finalize", "rendering.ffmpeg-finalizer") in transport.calls
    else:
        assert not any(verb == "finalize" for verb, _backend in transport.calls)
    # No temporary invocation workspace survives a successful commit.
    assert not list(tmp_path.glob(".*.render-service-*"))
    assert not list(tmp_path.rglob("outputs"))


# ---------------------------------------------------------------------------
# Failure paths clean temp artifacts and never commit a sidecar
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mode",
    ["backend-render", "support"],
    ids=["backend-render", "support"],
)
def test_freeze_failure_paths_clean_temps_and_never_commit_sidecar(
    tmp_path: Path, mode: str
) -> None:
    transport = FakeTransport()
    output = tmp_path / "freeze-failed.mp4"
    if mode == "backend-render":
        transport.fail_render = "rendering.ffmpeg"
        service = _service(tmp_path, transport)
        selector = "rendering.ffmpeg"
    else:
        transport.fail_support = "rendering.ffmpeg"
        service = _service(tmp_path, transport)
        selector = "rendering.ffmpeg"

    with pytest.raises(RendererInternalError):
        service.render_request(_request(tmp_path), selector=selector, out_path=output)

    # Never commit a video or a sidecar...
    assert not output.exists()
    assert not list(tmp_path.glob("*.provenance.json"))
    # ...and clean every temporary artifact (invocation workspace, backend
    # partials, backend output dirs).
    assert not list(tmp_path.glob(".*.render-service-*"))
    assert not list(tmp_path.rglob("partial.tmp"))
    assert not list(tmp_path.rglob("outputs"))


# ---------------------------------------------------------------------------
# Real-service paths through the real CommandTransport (not FakeTransport)
# ---------------------------------------------------------------------------


@pytest.mark.ffmpeg
def test_freeze_real_ffmpeg_transport_one_video_one_committed_sidecar(
    tmp_path: Path,
) -> None:
    """The real FFmpeg backend through the real CommandTransport commits
    exactly one video and one committed sidecar and leaves no temporary
    invocation workspace behind."""
    timeline_path, assets_path = _real_media_inputs(tmp_path)
    service = _real_service(tmp_path)
    output = tmp_path / "freeze-real-ffmpeg.mp4"

    service.render_request(
        replace(
            _request(tmp_path),
            timeline_path=str(timeline_path),
            assets_registry_path=str(assets_path),
        ),
        selector="rendering.ffmpeg",
        out_path=output,
    )

    assert sorted(tmp_path.glob("*.mp4")) == [output]
    sidecars = sorted(tmp_path.glob("*.provenance.json"))
    assert sidecars == [Path(f"{output}.provenance.json")]
    payload = json.loads(sidecars[0].read_text(encoding="utf-8"))
    assert payload["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert payload["output"] == str(output.resolve())
    assert payload["engine"] == "rendering.ffmpeg"
    assert not list(tmp_path.glob(".*.render-service-*"))
    assert not list(tmp_path.rglob("outputs"))


def _missing_binary_candidate(root: Path, capability_id: str) -> RenderingCandidate[Any]:
    """A candidate whose manifest names an executable that does not exist."""
    manifest = RendererManifest(
        schema_version=1,
        id=capability_id,
        name=capability_id,
        version="1.0.0",
        protocol_version=1,
        command=("no-such-renderer-binary",),
        required_permissions=(),
        required_binaries=(),
        operations=("render", "support"),
        capabilities={"supports_windows": True},
    )
    manifest_path = root / f"{capability_id}.yaml"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text("fixture\n", encoding="utf-8")
    return RenderingCandidate(
        manifest=manifest,
        source_kind="source",
        pack_id=capability_id.split(".", 1)[0],
        pack_root=root,
        manifest_path=manifest_path,
        manifest_digest=hashlib.sha256(capability_id.encode()).hexdigest(),
        priority_index=0,
        eligibility=ExecutionEligibility(
            eligible=True,
            reason="fixture trust",
            trust_method="test",
        ),
    )


def test_freeze_real_transport_missing_binary_no_sidecar_temps_cleaned(
    tmp_path: Path,
) -> None:
    """A real failure path through the real CommandTransport (required binary
    missing) never commits a sidecar, cleans every temporary artifact, and
    still retains a replay bundle for the failed support invocation."""
    renderers = RendererRegistry(
        [_missing_binary_candidate(tmp_path, "fixture.missing")]
    )
    planners = PlannerRegistry([])
    finalizers = FinalizerRegistry([])
    service = RenderService(registries=(renderers, planners, finalizers))
    output = tmp_path / "freeze-real-failed.mp4"

    with pytest.raises(RendererBinaryMissingError):
        service.render_request(
            _request(tmp_path), selector="fixture.missing", out_path=output
        )

    assert not output.exists()
    assert not list(tmp_path.glob("*.provenance.json"))
    assert not list(tmp_path.glob(".*.render-service-*"))
    assert not list(tmp_path.rglob("partial.tmp"))
    assert not list(tmp_path.rglob("outputs"))
    # The failing support invocation still produced a replay bundle next to
    # the (never-committed) output.
    replay_bundles = list(tmp_path.glob(f".{output.name}.replay/*/bundle.json"))
    assert len(replay_bundles) == 1
    pinned = json.loads(replay_bundles[0].read_text(encoding="utf-8"))
    assert pinned["renderer_id"] == "fixture.missing"
    assert pinned["metadata"]["verb"] == "support"
    assert pinned["metadata"]["error_kind"] == "binary_missing"


# ---------------------------------------------------------------------------
# Package data: schemas + manifests + fixtures, exact built-in surface
# ---------------------------------------------------------------------------


def test_freeze_package_data_and_exact_builtin_registry_surface() -> None:
    # Schemas + parity fixtures + manifests are package resources.
    root = resources.files("astrid")
    schema_root = root.joinpath("core", "rendering", "schemas", "v1")
    fixture_root = root.joinpath("core", "rendering", "fixtures", "renderer_parity")
    assert {item.name for item in schema_root.iterdir()} >= SCHEMAS
    assert {item.name for item in fixture_root.iterdir()} >= FIXTURES
    missing = [
        path
        for path in sorted(RENDERING_MANIFESTS)
        if not root.joinpath(*path.split("/")).is_file()
    ]
    assert not missing

    # CR-8 retires the whole-film three.js entry; its public spelling remains
    # an alias to assembly. The private capture manifest stays packaged.
    renderers, planners, finalizers = load_default_registries()
    assert {candidate.id for candidate in renderers.list()} == {
        "rendering.remotion",
        "rendering.ffmpeg",
    }
    assert renderers.get("rendering.threejs").id == "rendering.ffmpeg"
    assert renderers.resolve_evidence("rendering.threejs")["alias_chain"] == [
        "rendering.threejs", "rendering.ffmpeg",
    ]
    assert planners.list() == ()
    assert {candidate.id for candidate in finalizers.list()} == {
        "rendering.ffmpeg-finalizer",
        "rendering.ffmpeg-compositor",
    }
