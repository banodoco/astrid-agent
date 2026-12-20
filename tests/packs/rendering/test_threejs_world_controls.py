"""Plan 145 TH-1 controls: the saved world and title, the plain 2D control, the
Python overlay inputs, the preview harness and the delivery reference.

These pin the camera (window), trim (clip ``from``/``to``) and frame times
TH-2 to TH-5 compare before and after the Three.js extraction.  Nothing here
renders, so the controls prepare with Plan 128, 125, 142 and 47 IP3 withheld.
"""

from __future__ import annotations

import json

from astrid.packs.rendering.rendering.renderers.threejs import run as threejs

from tests.fixtures.threejs_worlds import controls
from tests.fixtures.threejs_worlds import preview_harness as harness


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


def test_preview_harness_report_matches_delivery_reference() -> None:
    reference = controls.delivery_reference()
    report = harness.report()
    assert report["mixed"] == reference["mixed"]
    assert report["flat_2d"] == reference["flat_2d"]
    assert report["delivery_reference"] == reference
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
