"""Preview harness: slice a control project to the preview window and report the
camera, trim and frame times TH-2 to TH-5 compare before and after extraction.

Run it directly to print the comparison and the delivery reference::

    python -m tests.fixtures.threejs_worlds.preview_harness

The harness never renders.  It uses the same ``threejs._window_timeline`` the
focused proof pins, so it needs no Node, Remotion or FFmpeg.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from astrid.core.rendering.contracts import FrameWindow, RenderRequest
from astrid.packs.rendering.rendering.renderers.threejs import run as threejs

from tests.fixtures.threejs_worlds import controls


def _request(window: FrameWindow) -> RenderRequest:
    return RenderRequest.from_dict(
        {
            "schema_version": 1,
            "timeline_path": "preview.json",
            "assets_registry_path": None,
            "output_name": "preview.mp4",
            "window": window.to_dict(),
        }
    )


def preview(
    project: Mapping[str, Any],
    *,
    window: FrameWindow | None = None,
    theme: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The preview's camera, trim and frame times, without rendering."""
    window = window or controls.preview_window()
    sliced = threejs._window_timeline(dict(project), _request(window), theme=theme)
    return {
        "camera": {
            "start_frame": window.start_frame,
            "end_frame": window.end_frame,
            "fps": window.fps_rational[0],
        },
        "canvas": list(threejs._canvas(project, theme=theme)),
        "clips": [
            {
                "id": clip["id"],
                "at": clip["at"],
                "from": clip.get("from"),
                "to": clip.get("to"),
                "hold": clip.get("hold"),
                "speed": clip.get("speed", 1),
            }
            for clip in sliced["clips"]
        ],
        "frame_times": dict(sliced.get("metadata", {})),
    }


def report() -> dict[str, Any]:
    """The prepared controls and the delivery reference they must reproduce."""
    return {
        "mixed": preview(controls.saved_world_and_title()),
        "flat_2d": preview(controls.flat_2d_control()),
        "delivery_reference": controls.delivery_reference(),
    }


def main() -> int:
    print(json.dumps(report(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
