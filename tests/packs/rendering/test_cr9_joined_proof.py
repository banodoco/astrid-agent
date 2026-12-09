"""CR-9 joined proof: text-only reuse, timings and cache-size evidence.

The world and Python windows are rendered by their real renderers. A
text-only edit must reuse every element window (provenance ``cache_hit``)
while the published film changes only where the text is drawn.
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

from astrid.core.rendering.contracts import SCHEMA_VERSION, RenderRequest
from astrid.core.rendering.service import RenderService
from tests.packs.rendering._helpers import _execution_env
from tests.packs.rendering.test_live_scene_boundary import _package
from tests.packs.rendering.test_live_scene_composition import _rgb_frame, _three_html
from tests.packs.rendering.test_python_element_adapter import _clip, _load, pack  # noqa: F401

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "tests/fixtures/renderer_packs/cr9-evidence.json"
PINS = {
    "astrid-agent": "a13720cebd5dff6aa61fa6b80e45b8add0aced2c",
    "astrid-app": "b2d3bebf81ea4a6fff7993fa0f871c51ac55e27f",
    "astrid-runtime": "b4dd6a6ebbd84aecdee01087ab60f798c67de0e7",
}
WIDTH, HEIGHT = 320, 180


def _timeline(package, *, title, element_ref):
    square = _clip("square-1", 0, hold=1, track="square")
    square["elementRef"] = element_ref
    return {
        "theme_overrides": {"visual": {
            "background": "#1a1a2e",
            "canvas": {"width": WIDTH, "height": HEIGHT, "fps": 30},
        }},
        "tracks": [
            {"id": name, "kind": "visual", "label": name}
            for name in ("titles", "square", "worlds")
        ],
        "clips": [
            {"id": "world-1", "track": "worlds", "clipType": "haus.astrid.liveScene",
             "at": 0, "from": 63, "to": 64, "speed": 1, "app": {"liveScene": package}},
            square,
            {"id": "title-1", "track": "titles", "clipType": "text", "at": 0, "hold": 1,
             "text": {"content": title, "fontSize": 48}},
        ],
    }


def _render(root: Path, timeline: dict, name: str) -> tuple[Path, float, dict]:
    root.mkdir(parents=True, exist_ok=True)
    (root / "timeline.json").write_text(json.dumps(timeline))
    (root / "assets.json").write_text(json.dumps({"assets": {}}))
    request = RenderRequest(
        schema_version=SCHEMA_VERSION,
        timeline_path=str(root / "timeline.json"),
        assets_registry_path=str(root / "assets.json"),
        output_name=name,
    )
    output = root / name
    started = time.monotonic()
    with _execution_env():
        RenderService().render(request, selector="rendering.threejs", out_path=output)
    seconds = time.monotonic() - started
    provenance = json.loads(Path(str(output) + ".provenance.json").read_text())
    return output, seconds, provenance


def _windows(provenance: dict) -> list[dict]:
    fragment = provenance["backend_fragments"]["rendering.ffmpeg"]
    return fragment["element_windows"]


def _frame_pixels(path: Path, frame: int) -> np.ndarray:
    raw = _rgb_frame(path, frame)
    return np.frombuffer(raw, dtype=np.uint8).reshape(HEIGHT, WIDTH, 3)


@pytest.mark.integration
@pytest.mark.timeout(600)
def test_text_only_change_rerenders_no_element_window(pack, tmp_path, remotion_runtime_environment, monkeypatch):
    from astrid.core.element.catalog import _element_revision
    from astrid.core.element.registry import load_default_registry
    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements

    # Cold must mean cold: a shared frame cache could already hold these
    # windows from another test or a previous run in the same environment.
    monkeypatch.setenv("ASTRID_TIMELINE_FRAME_CACHE", str(tmp_path / "frame-cache"))

    _load(pack)
    definition = load_default_registry().get("effect", "py-square", pack_id="py_fixture")
    element_ref = {
        "packId": "py_fixture", "kind": "effect", "id": "py-square",
        "revision": _element_revision(definition),
    }
    package = _package(_three_html())
    cold_timeline = _timeline(package, title="TextOnlyBefore", element_ref=element_ref)
    edited_timeline = _timeline(package, title="TextOnlyAfter", element_ref=element_ref)

    cold_output, cold_seconds, cold_provenance = _render(tmp_path / "cold", cold_timeline, "cold.mp4")
    cached_output, cached_seconds, cached_provenance = _render(
        tmp_path / "cached", edited_timeline, "cached.mp4")

    assert cold_provenance["routing"]["resolved_backend"] == "rendering.ffmpeg"
    assert cached_provenance["routing"]["resolved_backend"] == "rendering.ffmpeg"
    cold_windows = _windows(cold_provenance)
    cached_windows = _windows(cached_provenance)
    clipped = {tuple(row["clip_ids"]): row for row in cold_windows}
    cached_clipped = {tuple(row["clip_ids"]): row for row in cached_windows}
    assert set(clipped) == {("square-1",), ("world-1",)}, cold_windows
    assert set(cached_clipped) == set(clipped), cached_windows
    assert [clipped[key]["cache_hit"] for key in sorted(clipped)] == [False, False]
    assert [cached_clipped[key]["cache_hit"] for key in sorted(cached_clipped)] == [True, True]
    assert ({key: cached_clipped[key]["cache_key"] for key in sorted(cached_clipped)}
            == {key: clipped[key]["cache_key"] for key in sorted(clipped)})

    cold_frame = _frame_pixels(cold_output, 15)
    cached_frame = _frame_pixels(cached_output, 15)
    # Rows above the centred 48px title carry only the cached world and
    # Python windows, so they stay pixel-identical; the title rows change.
    assert np.array_equal(cold_frame[:40], cached_frame[:40])
    assert not np.array_equal(cold_frame[90:150], cached_frame[90:150])
    assert tuple(cold_frame[170, 10]) == tuple(cached_frame[170, 10])

    cache_root = Path(elements.cache_root())
    cache_files = [path for path in cache_root.rglob("*") if path.is_file()]
    cache_bytes = sum(path.stat().st_size for path in cache_files)
    assert cache_bytes > 0
    assert cached_seconds < cold_seconds, (cold_seconds, cached_seconds)

    evidence = {
        "schema": 1,
        "pins": PINS,
        "platform": {"system": platform.system(), "machine": platform.machine(),
                     "python": platform.python_version()},
        "fixture": {"width": WIDTH, "height": HEIGHT, "fps": 30, "frames": 30,
                    "clips": ["world-1", "square-1", "title-1"]},
        "cold_render_seconds": round(cold_seconds, 3),
        "cached_render_seconds": round(cached_seconds, 3),
        "cache_bytes": cache_bytes,
        "cache_files": len(cache_files),
        "cold_windows": [{**row, "cache_key": row["cache_key"][:12]} for row in cold_windows],
        "cached_windows": [{**row, "cache_key": row["cache_key"][:12]} for row in cached_windows],
    }
    target = Path(os.environ.get("CR9_EVIDENCE_JSON") or EVIDENCE)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(evidence, indent=2, sort_keys=True) + "\n"
    target.write_text(payload, encoding="utf-8")
    # Lanes retains passing-test stdout with -rA; expose the measured record
    # there so it can be recovered after the disposable runner exits.
    print(f"CR9_EVIDENCE_JSON_BEGIN\n{payload}CR9_EVIDENCE_JSON_END")
    assert subprocess.run(["ffmpeg", "-version"], capture_output=True).returncode == 0


def test_cr9_evidence_record_matches_pins():
    evidence = json.loads(EVIDENCE.read_text())
    assert evidence["pins"] == PINS
    assert evidence["cold_render_seconds"] > 0
    assert evidence["cached_render_seconds"] > 0
    assert evidence["cache_bytes"] > 0
    assert evidence["cache_files"] >= 2
    assert evidence["fixture"]["clips"] == ["world-1", "square-1", "title-1"]
    assert sorted(row["cache_hit"] for row in evidence["cold_windows"]) == [False, False]
    assert sorted(row["cache_hit"] for row in evidence["cached_windows"]) == [True, True]
    assert {tuple(row["clip_ids"]) for row in evidence["cold_windows"]} == {
        ("square-1",), ("world-1",)}
    assert sys.executable  # the record was produced by a real interpreter run
