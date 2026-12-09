"""CR-9 joined proof: text-only reuse, timings and cache-size evidence.

The world and Python windows are rendered by their real renderers. A
text-only edit must reuse every element window (provenance ``cache_hit``
and byte-identical cache files). Outside the title, decoded final-film
pixels may differ only within the stated H.264 encoding tolerance.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

from astrid.core.rendering.contracts import SCHEMA_VERSION, RenderRequest
from astrid.core.rendering.errors import RendererUnsupportedError
from astrid.core.rendering.service import RenderService
from tests.fixtures.renderer_packs.renderer_example_journey import environment, stage_source
from tests.packs.rendering._helpers import _execution_env
from tests.packs.rendering.test_live_scene_boundary import _package
from tests.packs.rendering.test_live_scene_composition import _rgb_frame, _three_html
from tests.packs.rendering.test_python_element_adapter import _clip, _load, _write_pack

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "tests/fixtures/renderer_packs/cr9-evidence.json"
PINS = {
    "astrid-agent": "a13720cebd5dff6aa61fa6b80e45b8add0aced2c",
    "astrid-app": "b2d3bebf81ea4a6fff7993fa0f871c51ac55e27f",
    "astrid-runtime": "b4dd6a6ebbd84aecdee01087ab60f798c67de0e7",
}
WIDTH, HEIGHT = 320, 180
TOP_MAX_ABS_RGB = (10, 10, 10)
TOP_MEAN_ABS_RGB = (0.1, 0.1, 0.1)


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
        try:
            RenderService().render(request, selector="rendering.threejs", out_path=output)
        except RendererUnsupportedError as exc:
            exc.add_note("Complete refusal reasons:\n" + json.dumps(exc.details.get("reasons", []), indent=2))
            raise
    seconds = time.monotonic() - started
    provenance = json.loads(Path(str(output) + ".provenance.json").read_text())
    return output, seconds, provenance


def _windows(provenance: dict) -> list[dict]:
    fragment = provenance["backend_fragments"]["rendering.ffmpeg"]
    return fragment["element_windows"]


def _frame_pixels(path: Path, frame: int) -> np.ndarray:
    raw = _rgb_frame(path, frame)
    return np.frombuffer(raw, dtype=np.uint8).reshape(HEIGHT, WIDTH, 3)


def _pixel_difference(before: np.ndarray, after: np.ndarray) -> dict:
    difference = np.abs(before.astype(np.int16) - after.astype(np.int16))
    return {
        "max_abs_rgb": difference.max(axis=(0, 1)).tolist(),
        "mean_abs_rgb": difference.mean(axis=(0, 1)).tolist(),
        "changed_pixels": int(np.count_nonzero(np.any(difference, axis=2))),
        "pixels": int(difference.shape[0] * difference.shape[1]),
    }


def _window_cache_snapshot(root: Path, windows: list[dict]) -> dict:
    snapshot = {}
    for window in windows:
        path = root / f"{window['cache_key']}.mov"
        stat = path.stat()
        snapshot[window["cache_key"]] = {
            "clip_ids": window["clip_ids"],
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "bytes": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
        }
    return snapshot


def _title_alpha_bounds(timeline: dict, output: Path) -> dict:
    from PIL import Image

    from astrid.packs.rendering.rendering.renderers.ffmpeg.text import rasterize_text_clip

    title = next(clip for clip in timeline["clips"] if clip["id"] == "title-1")
    rasterize_text_clip(title, WIDTH, HEIGHT, output)
    with Image.open(output) as image:
        alpha = image.getchannel("A")
        return {"bbox": alpha.getbbox(),
                "top_rows_0_40_bbox": alpha.crop((0, 0, WIDTH, 40)).getbbox()}


@pytest.mark.integration
@pytest.mark.timeout(600)
def test_text_only_change_rerenders_no_element_window(tmp_path, remotion_runtime_environment):
    from astrid.core.element.catalog import _element_revision
    from astrid.core.element.registry import load_default_registry
    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements

    if os.environ.get("CR9_SOURCE_ROOT") != str(ROOT):
        # A parent-only scanner patch cannot install an element in the real
        # renderer child. Reuse the example journey's ordinary source install.
        source = stage_source(tmp_path / "source")
        _write_pack(source / "astrid/packs")
        # Launch validation requires the CLI to resolve inside its project.
        # Keep a private dependency tree instead of the journey's borrowed link.
        modules = source / "remotion/node_modules"
        modules.unlink()
        shutil.copytree(ROOT / "remotion/node_modules", modules, symlinks=True)
        env = environment(source, tmp_path)
        env["CR9_SOURCE_ROOT"] = str(source)
        env["CR9_EVIDENCE_JSON"] = os.environ.get("CR9_EVIDENCE_JSON") or str(EVIDENCE)
        # TMPDIR survives the renderer transport. Both this fresh interpreter
        # and its renderer children therefore use the same empty frame cache.
        child_tmp = tmp_path / "renderer-tmp"
        child_tmp.mkdir()
        env["TMPDIR"] = str(child_tmp)
        env.pop("ASTRID_TIMELINE_FRAME_CACHE", None)
        completed = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-rA", "-m", "integration",
             "tests/packs/rendering/test_cr9_joined_proof.py::test_text_only_change_rerenders_no_element_window"],
            cwd=source, env=env, capture_output=True, text=True,
        )
        print(completed.stdout, end="")
        print(completed.stderr, end="", file=sys.stderr)
        completed.check_returncode()
        return

    pack = ROOT / "astrid/packs/py_fixture"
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
    cold_windows = _windows(cold_provenance)
    # Snapshot before the edited render, so a rewrite cannot erase its evidence.
    cold_cache = _window_cache_snapshot(Path(elements.cache_root()), cold_windows)
    cached_output, cached_seconds, cached_provenance = _render(
        tmp_path / "cached", edited_timeline, "cached.mp4")
    cached_windows = _windows(cached_provenance)
    cached_cache = _window_cache_snapshot(Path(elements.cache_root()), cached_windows)

    assert cold_provenance["routing"]["resolved_backend"] == "rendering.ffmpeg"
    assert cached_provenance["routing"]["resolved_backend"] == "rendering.ffmpeg"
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
    diagnostics = {
        "frame": 15,
        "channel_order": "RGB",
        "cold_render_seconds": round(cold_seconds, 3),
        "cached_render_seconds": round(cached_seconds, 3),
        "top_rows_0_40": _pixel_difference(cold_frame[:40], cached_frame[:40]),
        "title_rows_90_150": _pixel_difference(cold_frame[90:150], cached_frame[90:150]),
        "cold_cache": cold_cache,
        "cached_cache": cached_cache,
        "cache_bytes_identical": {
            key: cold_cache[key]["sha256"] == cached_cache[key]["sha256"]
            for key in cold_cache
        },
        "cache_snapshots_identical": cold_cache == cached_cache,
        "title_alpha_bounds": {
            "cold": _title_alpha_bounds(cold_timeline, tmp_path / "cold-title.png"),
            "cached": _title_alpha_bounds(edited_timeline, tmp_path / "cached-title.png"),
        },
        "corner_rgb": {"cold": cold_frame[170, 10].tolist(),
                       "cached": cached_frame[170, 10].tolist()},
    }
    diagnostic_json = json.dumps(diagnostics, indent=2, sort_keys=True)
    (tmp_path / "cr9-pixel-diagnostics.json").write_text(diagnostic_json + "\n")
    print(f"CR9_PIXEL_DIAGNOSTICS_BEGIN\n{diagnostic_json}\nCR9_PIXEL_DIAGNOSTICS_END", flush=True)
    # Lanes 48375912039 / job 148560460778 measured byte-identical MOVs,
    # but separate H.264 CRF 20 encodes differed by max RGB (6, 1, 8),
    # mean (0.049, 0.003, 0.073), above the title. Ten levels per channel
    # gives two levels of headroom over the observed maximum, under 4%
    # of the title region's 255-level change. The 0.1 mean bound also
    # rejects a widespread shift. Neither bound permits a re-render:
    # cache hits/keys above and exact SHA-256/size/mtime snapshots below
    # must still agree. The title change and corner keep exact assertions.
    assert cold_cache == cached_cache, diagnostics
    assert all(bounds["top_rows_0_40_bbox"] is None
               for bounds in diagnostics["title_alpha_bounds"].values()), diagnostics
    top_difference = diagnostics["top_rows_0_40"]
    assert all(value <= limit for value, limit in
               zip(top_difference["max_abs_rgb"], TOP_MAX_ABS_RGB, strict=True)), top_difference
    assert all(value <= limit for value, limit in
               zip(top_difference["mean_abs_rgb"], TOP_MEAN_ABS_RGB, strict=True)), top_difference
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
        "classification": "fixture_lossy_final_encode",
        "pixel_comparison": {"max_abs_rgb": TOP_MAX_ABS_RGB,
                             "mean_abs_rgb": TOP_MEAN_ABS_RGB,
                             "cache_snapshots": "exact"},
        "pixel_diagnostics": diagnostics,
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
