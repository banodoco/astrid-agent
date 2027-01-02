"""Plan 145 TH-1 controls: the saved world and title, the plain 2D control, the
admitted Python overlay, the preview harness, the delivery reference and the
adapter trace its numbers come from.

These pin the camera (window), trim (clip ``from``/``to``) and frame times
TH-2 to TH-5 compare before and after the Three.js extraction, and the delivery
the clip adapter actually executes.  The pure cases here never render, so the
controls prepare with Plan 128, 125, 142 and 47 IP3 withheld; the adapter trace
case runs the real adapter inside a disposable installation of this checkout.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any

import pytest

from astrid.core.foundation.paths import REPO_ROOT
from astrid.packs.rendering.rendering.renderers.threejs import run as threejs

from tests.fixtures.threejs_worlds import controls
from tests.fixtures.threejs_worlds import preview_harness as harness

HARNESS = "tests.fixtures.threejs_worlds.preview_harness"


def _clip(result: dict, clip_id: str) -> dict:
    return next(clip for clip in result["clips"] if clip["id"] == clip_id)


def test_saved_world_and_title_camera_trim_and_frame_times_match_reference() -> None:
    reference = controls.delivery_reference()["mixed"]
    project = controls.saved_world_and_title()

    assert threejs._canvas(project) == tuple(reference["canvas"])
    assert threejs._support_reasons(project, controls.assets_registry()) == []

    result = harness.preview(project)
    assert result == reference

    assert result["camera"] == {"start_frame": 180, "end_frame": 210, "fps": 30}
    world = _clip(result, "world_180_210")
    assert (world["at"], world["from"], world["to"], world["speed"]) == (0, 63, 65, 2)
    title = _clip(result, "title_180_210")
    assert (title["at"], title["hold"]) == (0, 1)
    audio = _clip(result, "pulse_180_210")
    assert (audio["at"], audio["from"], audio["to"], audio["speed"]) == (0.2, 1, 2.2, 2)
    assert result["frame_times"] == {
        "source_window_start_seconds": 6,
        "source_window_end_seconds": 7,
        "duration_seconds": 1,
    }


def test_flat_2d_control_has_no_world_layer_and_matches_reference() -> None:
    reference = controls.delivery_reference()["flat_2d"]
    project = controls.flat_2d_control()

    assert threejs._canvas(project) == tuple(reference["canvas"])
    assert threejs._support_reasons(project, controls.assets_registry()) == []
    assert all(clip["clipType"] != "haus.astrid.liveScene" for clip in project["clips"])

    result = harness.preview(project)
    assert result == reference
    assert [clip["id"] for clip in result["clips"]] == ["title_180_210", "pulse_180_210"]


def test_python_overlay_inputs_match_reference() -> None:
    reference = controls.delivery_reference()["python_overlay_inputs"]
    assert controls.python_overlay_inputs() == reference
    assert reference["clipType"] == "hello-square"
    assert reference["params"]["color"] == "#f0d214"
    # The graphic is an admitted element of a real pack, not a catalog clip type
    # the host does not have: the pack, kind and id are the installed pack's.
    assert reference["elementRef"] == {"id": "hello-square", "kind": "effect",
                                       "packId": controls.GRAPHIC_PACK_ID}
    assert controls.graphic_element() == reference["elementRef"]
    # Written at second 6 of the project, the graphic lands at the start of the
    # localized shot: inside it, never six seconds past it.
    camera = controls.delivery_reference()["mixed"]["camera"]
    assert reference["at"] - camera["start_frame"] / camera["fps"] == \
        controls.delivery_reference()["graphic_placement"]["at"] == 0.0


def test_mixed_project_keeps_the_world_and_overlay_on_separate_tracks() -> None:
    project = controls.mixed_project()
    tracks = {track["id"]: track["kind"] for track in project["tracks"]}
    assert tracks["worlds"] == tracks["overlay"] == "visual"
    assert threejs._support_reasons(controls.saved_world_and_title(), controls.assets_registry()) == []
    world = next(clip for clip in project["clips"] if clip["clipType"] == "haus.astrid.liveScene")
    overlay = next(clip for clip in project["clips"] if clip["clipType"] == "hello-square")
    assert world["track"] == "worlds"
    assert overlay["track"] == "overlay"
    assert overlay == controls.python_overlay_inputs()


def test_mixed_project_names_only_installed_clips_and_the_saved_world() -> None:
    """No invented clip type and no invented world effect reference anywhere."""
    project = controls.mixed_project()
    rendered = json.dumps(project, sort_keys=True)
    assert "am-callout" not in rendered
    assert "world-effect" not in rendered
    for clip in project["clips"]:
        own = clip.get("elementRef")
        assert own is None or set(own) <= {"id", "kind", "packId", "revision"}, own
    world = next(clip for clip in project["clips"] if clip["id"] == controls.WORLD_CLIP_ID)
    assert world["clipType"] == controls.LIVE_SCENE_CLIP_TYPE
    assert world["app"]["liveScene"] == controls.world_package()
    assert controls.world_package_identity() == controls.delivery_reference()["world_package"]


def test_preview_harness_report_matches_delivery_reference() -> None:
    reference = controls.delivery_reference()
    report = harness.report()
    assert report["mixed"] == reference["mixed"]
    assert report["joined"] == reference["joined"]
    assert report["flat_2d"] == reference["flat_2d"]
    assert report["delivery_reference"] == reference
    # The report slices the graphic that the mixed project carries, so the world
    # and title are not reported as a film whose graphic never appears.
    assert [clip["id"] for clip in report["joined"]["clips"]] == [
        "world_180_210", "title_180_210", "square_180_210", "pulse_180_210"]
    assert _clip(report["joined"], "square_180_210")["at"] == reference["graphic_placement"]["at"]
    # The report is JSON-serializable, so the harness can print it.
    assert json.loads(json.dumps(report)) == report


def test_lifecycle_cases_match_reference() -> None:
    assert list(controls.LIFECYCLE_CASES) == controls.delivery_reference()["lifecycle_cases"]
    assert controls.LIFECYCLE_CASES == (
        "install",
        "restart",
        "edit-title",
        "upgrade",
        "restore",
        "interrupt-update",
    )


@pytest.fixture(scope="module")
def adapter_trace(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """The adapter trace of TH-1's joined export, from a disposable installation."""
    work = tmp_path_factory.mktemp("th1-adapter-trace")
    result = subprocess.run([sys.executable, "-m", HARNESS, "trace", str(work)],
                            cwd=REPO_ROOT, capture_output=True, text=True, timeout=900,
                            env={**os.environ, "PYTHONPATH": str(REPO_ROOT)})
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]
    return json.loads(result.stdout)


@pytest.mark.ffmpeg
@pytest.mark.timeout(600)
def test_adapter_executes_the_joined_export_at_delivery_and_preview_resolution(
        adapter_trace: dict[str, Any]) -> None:
    """The adapter's own execution, not a planner boolean or a mocked dimension."""
    reference = controls.delivery_reference()
    joined = adapter_trace["joined"]
    assert joined["composition_count"] == 4
    assert [(clip["id"], clip["track"], clip["clipType"]) for clip in joined["clips"]] == [
        ("world", "worlds", "haus.astrid.liveScene"),
        ("title", "titles", "text"),
        ("square", "overlay", "hello-square"),
        ("pulse", "audio", "media"),
    ]
    assert joined["world_package"] == reference["world_package"]
    assert joined["graphic_params"] == reference["python_overlay_inputs"]["params"]
    # The graphic's revision is the installed pack's own, so it can only come
    # from the admitted element rather than from a pinned string.
    assert {key: joined["graphic_element"][key] for key in ("id", "kind", "packId")} == \
        reference["python_overlay_inputs"]["elementRef"]
    assert joined["graphic_element"]["revision"].startswith("sha256:")

    assert adapter_trace["frame_selection"] == {
        "canvas": [320, 180], "fps": 30, "frames": 30, "offset_frames": 0, "speed": 1.0}
    full = adapter_trace["copies"]["full"]
    assert full["adapter_canvas"] == [320, 180]
    assert full["composed_layers"] == 1
    assert full["copy"]["width"] == reference["delivery_canvas"]["width"]
    assert full["copy"]["height"] == reference["delivery_canvas"]["height"]
    assert full["copy"]["frames"] == 30
    assert full["contact_sheet"] == {"size": [960, 180], "frames": 3}
    for edge in ("first", "last"):
        assert full["copy"]["alpha"][edge]["inside"] > 250
        assert full["copy"]["alpha"][edge]["outside"] < 5
    assert full["copy"]["first_frame_differs_from_last"] is True

    # The preview is the same delivery at the preview proxy's half canvas; a
    # delivery is never a preview scaled up.
    preview = adapter_trace["copies"]["preview"]
    assert preview["adapter_canvas"] == full["adapter_canvas"]
    assert (preview["copy"]["width"], preview["copy"]["height"]) == \
        (reference["preview_canvas"]["width"], reference["preview_canvas"]["height"])
    assert preview["copy"]["frames"] == full["copy"]["frames"]
    assert preview["copy"]["bytes"] != full["copy"]["bytes"]
    assert preview["identity"] != full["identity"]
    assert preview["copy"]["width"] * preview["copy"]["height"] < \
        full["copy"]["width"] * full["copy"]["height"]

    cache = adapter_trace["cache"]
    assert cache["delivery"]["decision"] == "miss"
    assert cache["delivery_again"]["decision"] == "hit"
    assert cache["delivery_again"]["window_key"] == cache["delivery"]["window_key"]
    for varied in ("producer", "source", "quality", "resolution"):
        assert cache[varied]["decision"] == "miss", varied
        assert cache[varied]["window_key"] != cache["delivery"]["window_key"], varied
    assert cache["producer"]["bytes"] != cache["delivery"]["bytes"]
    assert cache["resolution"]["canvas"] == [640, 360]

    refusals = adapter_trace["refusals"]
    assert refusals["world_adapter"] == refusals["world_runner"] == "threejs"
    assert refusals["world_copy"]["error"] == "ValueError"
    assert refusals["replaced_with_media"]["error"] == "RenderExportRefused"
    assert "renderer-owned copy" in refusals["replaced_with_media"]["message"]
    assert refusals["unknown_clip"]["error"] == "RenderExportRefused"
    assert refusals["tampered_producer"]["error"] == "PythonAdapterError"
    assert "admitted capability source digest changed" in refusals["tampered_producer"]["message"]
