"""The real export's colour path (TS-19b).

``rendering.ffmpeg`` composes a layered timeline by overlaying every clip on a
black base.  It used to convert the base and every clip to RGBA, which sent each
limited-range (tv) BT.709 source through RGB and back before the BT.709 limited
conversion at the end of the graph.  With strict support's probe evidence that
every picture source is opaque 8-bit 4:2:0 YUV declaring the film's BT.709
matrix (``features["yuv_spine"]``), the base and the clips now stay
``yuva420p``: that format copies such a source plane for plane, and the final
conversion passes the spine through unchanged.

The cases that keep the RGBA spine are pinned here too, because the RGBA path
does more than re-quantise them: an undeclared matrix (read as BT.601 and
converted to BT.709), a matrix other than BT.709, full range, an alpha plane,
RGB, another depth or chroma layout, and text overlays (RGBA with a fade alpha,
blended in RGB).

The Minkhole-structure fixture (``tests/fixtures/timeline-status/
minkhole_structure``) supplies tv BT.709 placeholders.  Its Output-only
projection goes through the real ``rendering.ffmpeg`` protocol entry
(``run.py``'s ``render`` verb) and every export index 0-1268 is compared with
its source frame: the placeholder frame at the authored index, black in the
two gaps.
"""

from __future__ import annotations

import importlib.util
import json
import math
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from astrid.core.media import ffprobe_metadata_strict
from astrid.core.rendering.contracts import SCHEMA_VERSION, RenderRequest
from astrid.core.timeline.banodoco_composer import Timeline
from astrid.packs.rendering.rendering.renderers.ffmpeg import command
from astrid.packs.rendering.rendering.renderers.ffmpeg import run as ffmpeg_run

# The package surface re-exports ``support`` as a function, so the module is
# fetched by name.
support = importlib.import_module("astrid.packs.rendering.rendering.renderers.ffmpeg.support")

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "timeline-status" / "minkhole_structure"

WIDTH, HEIGHT, FPS = 640, 360, 24
FRAME_PIXELS = WIDTH * HEIGHT
# The repo viewing-parity bound: at most 0.1% of a frame's pixels with a
# channel error above 2/255.
MAX_OUTSIDE_FRACTION = 0.001
CHANNEL_ERROR = 2


def _load_builder():
    spec = importlib.util.spec_from_file_location(
        "minkhole_build_fixture", FIXTURE_DIR / "build_fixture.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


builder = _load_builder()
STRUCTURE = builder.load_structure(FIXTURE_DIR / "structure.json")


def _skip_without_ffmpeg() -> None:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg unavailable")


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True, capture_output=True)


def _small_video(path: Path, lavfi: str, *output: str) -> Path:
    _ffmpeg("-f", "lavfi", "-i", lavfi, *output, str(path))
    return path


def _timeline(*clips: dict, fps: int = 10) -> dict:
    return {
        "theme_overrides": {"visual": {"canvas": {"width": 64, "height": 36, "fps": fps}}},
        "tracks": [{"id": "top", "kind": "visual"}, {"id": "bottom", "kind": "visual"}],
        "clips": list(clips),
    }


def _clip(asset: str, track: str, *, duration: float = 2.0, id: str | None = None, **extra) -> dict:
    return {"id": id or asset, "track": track, "clipType": "media", "asset": asset,
            "at": 0.0, "from": 0, "to": duration, **extra}


def _registry(tmp_path: Path, *assets: tuple[str, dict]) -> dict:
    entries = {}
    for asset, entry in assets:
        entries[asset] = {"file": str(tmp_path / entry.pop("name")), **entry}
    return {"assets": entries}


def _request(workspace: Path) -> RenderRequest:
    return RenderRequest(
        schema_version=SCHEMA_VERSION,
        timeline_path=str(workspace / "timeline.json"),
        assets_registry_path=str(workspace / "assets.json"),
        output_name="out.mp4",
        backend_config={"rendering.ffmpeg": {}},
    )


def _write_workspace(workspace: Path, timeline: dict, registry: dict) -> RenderRequest:
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "outputs").mkdir(exist_ok=True)
    (workspace / "timeline.json").write_text(json.dumps(timeline), encoding="utf-8")
    (workspace / "assets.json").write_text(json.dumps(registry), encoding="utf-8")
    return _request(workspace)


# Sources in each colour state the evidence has to tell apart:
# (lavfi source, encoder arguments, expected yuv_spine evidence)
_SIZE = "s=64x36:r=10:d=2"
_BT709 = ("-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709")
_SOURCES = {
    "tv_bt709": (f"color=red:{_SIZE}", ("-c:v", "libx264", "-pix_fmt", "yuv420p", *_BT709, "-color_range", "tv"), True),
    # No matrix declared: FFmpeg reads it as BT.601, so the RGBA path converts it.
    "untagged_matrix": (f"color=red:{_SIZE}", ("-c:v", "libx264", "-pix_fmt", "yuv420p"), False),
    "full_range": (f"color=red:{_SIZE}", ("-c:v", "libx264", "-pix_fmt", "yuv420p", *_BT709, "-color_range", "pc"), False),
    "bt601_matrix": (
        f"color=red:{_SIZE}",
        ("-c:v", "libx264", "-pix_fmt", "yuv420p", "-colorspace", "bt470bg", *_BT709[2:], "-color_range", "tv"),
        False,
    ),
    "ten_bit": (f"color=red:{_SIZE},format=yuv420p10le", ("-c:v", "libx264", "-pix_fmt", "yuv420p10le"), False),
    "alpha": (f"color=blue@0.5:{_SIZE},format=rgba", ("-c:v", "prores_ks", "-profile:v", "4", "-pix_fmt", "yuva444p10le"), False),
}


def _source(tmp_path: Path, name: str) -> Path:
    lavfi, output, _expected = _SOURCES[name]
    return _small_video(tmp_path / f"{name}.mov", lavfi, *output)


@pytest.mark.parametrize("name", sorted(_SOURCES))
def test_yuv_spine_evidence_needs_opaque_420_yuv_in_the_film_colour_state(tmp_path, name) -> None:
    _skip_without_ffmpeg()
    source = _source(tmp_path, name)
    probe = ffprobe_metadata_strict(source)
    assert support._source_in_film_colour_state(probe) is _SOURCES[name][2], (
        probe.pixel_format,
        probe._raw["streams"][0].get("color_range"),
        probe._raw["streams"][0].get("color_space"),
    )


def test_yuv_spine_reads_an_undeclared_range_as_the_film_range(tmp_path) -> None:
    """``tv`` and an undeclared range are the same evidence; ``pc`` is not."""
    _skip_without_ffmpeg()
    probe = ffprobe_metadata_strict(_source(tmp_path, "tv_bt709"))
    raw = json.loads(json.dumps(probe._raw))
    raw["streams"][0]["color_range"] = "unknown"
    undeclared = replace(probe, _raw=raw)
    assert support._source_in_film_colour_state(probe) is True
    assert support._source_in_film_colour_state(undeclared) is True
    raw["streams"][0]["color_range"] = "pc"
    assert support._source_in_film_colour_state(replace(probe, _raw=raw)) is False


def test_yuv_spine_needs_evidence_for_every_picture_clip(tmp_path) -> None:
    _skip_without_ffmpeg()
    opaque = _source(tmp_path, "tv_bt709")
    alpha = _source(tmp_path, "alpha")
    still = tmp_path / "still.png"
    _ffmpeg("-f", "lavfi", "-i", "color=lime:s=64x36:r=10:d=1", "-frames:v", "1", str(still))
    probes = {
        "opaque": ffprobe_metadata_strict(opaque),
        "alpha": ffprobe_metadata_strict(alpha),
        "still": ffprobe_metadata_strict(still),
    }
    clips = [_clip("opaque", "bottom"), _clip("alpha", "top")]

    def evidence(*picture: dict) -> bool:
        timeline = _timeline(*picture)
        assets = {"assets": {key: {} for key in probes}}
        return support._yuv_spine(timeline, assets, probes)

    assert evidence(_clip("opaque", "bottom")) is True
    # One clip without the evidence keeps the whole spine RGBA...
    assert evidence(*clips) is False
    assert evidence(_clip("still", "bottom")) is False
    # ...and so does a clip whose source was not probed.
    assert evidence(_clip("missing", "bottom")) is False


def _layered_inputs(*clips: dict):
    timeline = _timeline(*clips)
    registry = {"assets": {clip["asset"]: {"file": clip["asset"]} for clip in clips}}
    return command.RenderCommandInputs(
        Path("timeline"), Path("assets"), Path("out"), timeline, registry
    )


def test_layered_graph_stays_in_yuv_with_the_evidence() -> None:
    inputs = replace(_layered_inputs(_clip("a", "top"), _clip("b", "bottom")), yuv_spine=True)
    graph, copy = command.build_filter_graph(inputs)
    assert copy is None
    assert graph[0] == (
        "color=c=black:s=64x36:r=10:d=2.000000,format=yuva420p,"
        + command._COLOUR_FRAMES + "[layer0]"
    )
    clip_chains = [part for part in graph if "trim=start=" in part]
    assert len(clip_chains) == 2
    for chain in clip_chains:
        assert ",format=yuva420p,scale=64:36:" in chain
    assert not any("format=rgba" in part for part in graph)
    # The BT.709 limited conversion at the end of the graph is unchanged.
    assert graph[-1] == f"[layer2]scale={command._COLOUR_SCALE},format=yuv420p,{command._COLOUR_FRAMES}[vout]"


def test_layered_graph_without_evidence_is_the_rgba_spine() -> None:
    inputs = _layered_inputs(_clip("a", "top"), _clip("b", "bottom"))
    rgba, _ = command.build_filter_graph(inputs)
    explicit, _ = command.build_filter_graph(replace(inputs, yuv_spine=False))
    assert rgba == explicit
    assert rgba[0] == "color=c=black:s=64x36:r=10:d=2.000000,format=rgba[layer0]"
    assert sum(",format=rgba,scale=" in part for part in rgba) == 2
    assert not any("yuva420p" in part for part in rgba)
    yuv, _ = command.build_filter_graph(replace(inputs, yuv_spine=True))
    assert rgba[-1] == yuv[-1]


def test_render_command_carries_the_evidence_into_the_graph(tmp_path) -> None:
    _skip_without_ffmpeg()
    opaque = _source(tmp_path, "tv_bt709")
    alpha = _source(tmp_path, "alpha")
    registry = _registry(
        tmp_path,
        ("opaque", {"name": opaque.name, "type": "video", "duration": 2.0}),
        ("alpha", {"name": alpha.name, "type": "video", "duration": 2.0}),
    )
    for top, spine_format in (("opaque", "yuva420p"), ("alpha", "rgba")):
        workspace = tmp_path / f"render-{top}"
        request = _write_workspace(
            workspace,
            _timeline(_clip(top, "top", id=f"{top}-top"), _clip("opaque", "bottom", id="opaque-bottom")),
            registry,
        )
        argv = command.build_render_command(request, workspace, scratch_dir=workspace)
        graph = argv[argv.index("-filter_complex") + 1]
        assert graph.startswith(f"color=c=black:s=64x36:r=10:d=2.000000,format={spine_format}")
        assert f",format={spine_format},scale=64:36:" in graph
        other = "rgba" if spine_format == "yuva420p" else "yuva420p"
        assert f"format={other}" not in graph


def test_text_overlays_keep_the_rgba_spine(tmp_path) -> None:
    _skip_without_ffmpeg()
    opaque = _source(tmp_path, "tv_bt709")
    overlay = tmp_path / "title.png"
    _ffmpeg("-f", "lavfi", "-i", "color=white@0.0:s=64x36:r=10:d=1,format=rgba", "-frames:v", "1", str(overlay))
    registry = _registry(tmp_path, ("opaque", {"name": opaque.name, "type": "video", "duration": 2.0}))
    workspace = tmp_path / "render-text"
    request = _write_workspace(
        workspace,
        _timeline(_clip("opaque", "top", id="opaque-top"), _clip("opaque", "bottom", id="opaque-bottom")),
        registry,
    )
    overlays = (command.TextOverlaySpec(path=str(overlay), at=0.5, end=1.5, fade_in=0.2, fade_out=0.2),)
    argv = command.build_render_command(
        request, workspace, text_overlays=overlays, scratch_dir=workspace
    )
    graph = argv[argv.index("-filter_complex") + 1]
    assert graph.startswith("color=c=black:s=64x36:r=10:d=2.000000,format=rgba[layer0]")
    assert ",format=rgba,scale=64:36:" in graph
    assert "yuva420p" not in graph
    assert "[1:v]format=rgba" in graph
    # Without the overlay the same sources take the YUV spine.
    argv = command.build_render_command(request, workspace, scratch_dir=workspace)
    assert "yuva420p" in argv[argv.index("-filter_complex") + 1]


# ---------------------------------------------------------------------------
# The real export of the Minkhole-structured fixture
# ---------------------------------------------------------------------------


def _projection_workspace(built: dict) -> tuple[Path, RenderRequest]:
    """The fixture's Output-only projection laid out as a project workspace."""
    workspace = built["out_dir"] / "agent-render"
    (workspace / "outputs").mkdir(parents=True, exist_ok=True)
    rendered = Timeline.load(built["timeline_path"]).for_render().to_json_data()
    rendered["output"] = {"resolution": "640x360", "fps": 24, "file": "export.mp4"}
    (workspace / "timeline.json").write_text(json.dumps(rendered), encoding="utf-8")
    assets = {}
    for clip in rendered["clips"]:
        stem = clip["asset"]
        if stem not in assets:
            assets[stem] = {
                "type": "video",
                "file": str((built["out_dir"] / "media" / f"{stem}.mp4").resolve()),
                "duration": clip["hold"],
            }
    (workspace / "assets.json").write_text(json.dumps({"assets": assets}), encoding="utf-8")
    return workspace, RenderRequest(
        schema_version=SCHEMA_VERSION,
        timeline_path=str(workspace / "timeline.json"),
        assets_registry_path=str(workspace / "assets.json"),
        output_name="out.mp4",
        backend_config={"rendering.ffmpeg": {}},
    )


def _verb(verb: str, workspace: Path, request: RenderRequest) -> dict:
    """Run one ``rendering.ffmpeg`` protocol verb (``run.py``'s ``main``)."""
    request_path = workspace / "request.json"
    result_path = workspace / f"{verb}-result.json"
    request_path.write_text(json.dumps(request.to_dict()), encoding="utf-8")
    assert ffmpeg_run.main([verb, "--request", str(request_path), "--result", str(result_path)]) == 0
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert not result.get("error"), result.get("error")
    return result


@pytest.fixture(scope="module")
def real_export(tmp_path_factory) -> dict:
    _skip_without_ffmpeg()
    out_dir = tmp_path_factory.mktemp("minkhole-colour-path")
    built = builder.build_fixture(STRUCTURE, out_dir)
    exported = builder.export_output_video(STRUCTURE, built)
    workspace, request = _projection_workspace(built)
    report = _verb("support", workspace, request)
    assert report["supported"] is True, report["reasons"]
    result = _verb("render", workspace, request)
    frames = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
         "-show_entries", "stream=nb_read_frames", "-of", "json",
         str(workspace / "outputs" / "out.mp4")],
        check=True, capture_output=True, text=True,
    ).stdout)["streams"][0]["nb_read_frames"]
    scratch = out_dir / "scratch"
    scratch.mkdir()
    argv = command.build_render_command(request, workspace, scratch_dir=scratch)
    return {
        "built": built,
        "exported": exported,
        "workspace": workspace,
        "request": request,
        "report": report,
        "result": result,
        "frames": int(frames),
        "argv": argv,
    }


def test_real_export_takes_the_filter_graph_over_a_yuv_spine(real_export) -> None:
    report = real_export["report"]
    assert report["features"]["concat_copy"] is False
    assert report["features"]["stream_copy"] is False
    assert report["features"]["yuv_spine"] is True
    fragment = real_export["result"]["backend_fragments"]["rendering.ffmpeg"]
    assert fragment["render_path"] == "filter_graph"
    graph = real_export["argv"][real_export["argv"].index("-filter_complex") + 1]
    assert graph.startswith(
        f"color=c=black:s={WIDTH}x{HEIGHT}:r={FPS}:d=52.875000,format=yuva420p,{command._COLOUR_FRAMES}[layer0]"
    )
    assert "format=rgba" not in graph
    assert real_export["frames"] == 1269


def test_real_export_graph_reproduces_every_source_frame_before_the_encode(real_export) -> None:
    """The real renderer's own filter graph, encoded to framemd5 instead of libx264.

    Every frame the encoder receives must be the source frame at that index:
    the placeholder frame inside a segment, limited-range black in the two
    gaps.  That is the whole of the colour path with the lossy encode left
    out, so any conversion of a limited-range source through RGB shows here.
    """
    argv = real_export["argv"]
    graph_argv = argv[: argv.index("-c:v")] + ["-f", "framemd5", "-"]
    digests = builder.framemd5_digests(
        subprocess.run(graph_argv, check=True, capture_output=True, text=True).stdout
    )
    expected = builder.framemd5_digests(
        Path(real_export["exported"]["framemd5_path"]).read_text(encoding="utf-8")
    )
    assert len(digests) == len(expected) == 1269
    differing = [index for index, (got, want) in enumerate(zip(digests, expected)) if got != want]
    assert not differing, f"{len(differing)} of 1269 frames differ from their source (first: {differing[:12]})"


def _decode_rgb(path: Path):
    """Stream a file's frames as RGB24 arrays, one per exported index."""
    frame_bytes = WIDTH * HEIGHT * 3
    process = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        stdout=subprocess.PIPE,
    )
    assert process.stdout is not None
    while True:
        buffer = process.stdout.read(frame_bytes)
        if len(buffer) < frame_bytes:
            break
        yield np.frombuffer(buffer, dtype=np.uint8).reshape(HEIGHT, WIDTH, 3)
    process.stdout.close()
    assert process.wait() == 0


def _against_sources(export_path: Path, sources) -> list[dict]:
    """Per export index: pixels outside the bound, the largest channel error and PSNR.

    ``sources`` yields the frame the export must reproduce at each index.
    """
    rows = []
    for frame, source in zip(_decode_rgb(export_path), sources, strict=True):
        error = np.abs(frame.astype(np.int16) - source.astype(np.int16))
        mse = float((error.astype(np.float64) ** 2).mean())
        rows.append({
            "outside": int((error.max(axis=2) > CHANNEL_ERROR).sum()),
            "max_error": int(error.max()),
            "psnr": math.inf if mse == 0.0 else 10.0 * math.log10(255.0 * 255.0 / mse),
        })
    return rows


def _segment_summary(rows: list[dict], segments: list[tuple[int, int]], label: str) -> None:
    """Print and return the bound count and the error range of a group of frames."""
    selected = [rows[index] for start, end in segments for index in range(start, end)]
    outside = [row["outside"] for row in selected]
    summary = {
        "frames": len(selected),
        "within_bound": sum(count <= MAX_OUTSIDE_FRACTION * FRAME_PIXELS for count in outside),
        "outside_min": min(outside),
        "outside_max": max(outside),
        "max_error": max(row["max_error"] for row in selected),
        "psnr_min": round(min(row["psnr"] for row in selected), 2),
        "psnr_max": round(max(row["psnr"] for row in selected), 2),
    }
    print(f"TS19B_{label}={json.dumps(summary, sort_keys=True)}")
    return summary


def _encode_with(real_export: dict, crf: str, name: str) -> Path:
    """The real renderer's command with only the encoder's crf changed."""
    argv = real_export["argv"]
    at = argv.index("-crf")
    output = real_export["workspace"] / name
    subprocess.run([*argv[: at + 1], crf, *argv[at + 2 : -1], str(output)], check=True, capture_output=True)
    return output


def test_lossless_export_of_the_real_graph_matches_every_source_frame_within_the_bound(real_export) -> None:
    """The card's bound on the colour path: every export index 0-1268 against its source frame.

    The source frame at each absolute index is the builder's stream-copy export
    of the projection: the placeholder frame inside a segment, black in the two
    gaps no output clip covers.  The renderer's own command renders it with a
    lossless crf (0 instead of 20), so the comparison holds the colour path
    without the lossy encode.
    """
    segments = [(start, end) for _occurrence, start, end in builder.projection_spans(STRUCTURE)]
    gaps = [(start, end) for start, end in builder.projection_gaps(STRUCTURE)]
    rows = _against_sources(
        _encode_with(real_export, "0", "lossless.mp4"),
        _decode_rgb(Path(real_export["exported"]["export_path"])),
    )
    assert len(rows) == 1269
    for label, spans in (("GAP", gaps), ("SEGMENT", segments)):
        summary = _segment_summary(rows, spans, f"LOSSLESS_{label}")
        assert summary["outside_max"] <= MAX_OUTSIDE_FRACTION * FRAME_PIXELS, (label, summary)
    assert not [index for index, row in enumerate(rows) if row["outside"]], "every frame is exact"


@pytest.mark.xfail(
    strict=True,
    reason=(
        "TS-19b: with the real crf 20 encode the export is still outside the "
        "0.1% bound on every segment frame, and the encoder alone is why: the "
        "lossless test above shows the colour path is exact, and encoding each "
        "placeholder with the renderer's encoder settings and nothing else "
        "puts 1971-7170 pixels of a 640x360 frame above 2/255. The bound needs "
        "a ruling on the encode (TS19B-REPORT.md)."
    ),
)
def test_real_export_matches_every_source_frame_within_the_viewing_parity_bound(real_export) -> None:
    """The card's acceptance on the real export (crf 20): not met, see the marker."""
    segments = [(start, end) for _occurrence, start, end in builder.projection_spans(STRUCTURE)]
    gaps = [(start, end) for start, end in builder.projection_gaps(STRUCTURE)]
    rows = _against_sources(
        real_export["workspace"] / "outputs" / "out.mp4",
        _decode_rgb(Path(real_export["exported"]["export_path"])),
    )
    assert len(rows) == 1269
    _segment_summary(rows, gaps, "GAP")
    _segment_summary(rows, segments, "SEGMENT")
    over = [index for index, row in enumerate(rows) if row["outside"] > MAX_OUTSIDE_FRACTION * FRAME_PIXELS]
    assert not over, (
        f"{len(over)} of {len(rows)} frames exceed the bound of "
        f"{MAX_OUTSIDE_FRACTION * FRAME_PIXELS:.0f} pixels above {CHANNEL_ERROR}/255 "
        f"(worst: index {max(over, key=lambda index: rows[index]['outside'])}, "
        f"{max(rows[index]['outside'] for index in over)} pixels)"
    )


def test_the_crf20_reencode_alone_also_exceeds_the_bound(real_export) -> None:
    """Where the error that is left comes from: the encoder, not the colour path.

    The renderer's own graph hands the encoder the source frames unchanged
    (the framemd5 test above), so what the export adds to its sources is the
    encode.  Each output placeholder is encoded with the renderer's encoder
    settings and nothing else, and is compared with its own source here.
    """
    argv = real_export["argv"]
    preset, crf = argv[argv.index("-preset") + 1], argv[argv.index("-crf") + 1]
    bound = MAX_OUTSIDE_FRACTION * FRAME_PIXELS
    rows = _against_sources(
        real_export["workspace"] / "outputs" / "out.mp4",
        _decode_rgb(Path(real_export["exported"]["export_path"])),
    )
    for occurrence, start, end in builder.projection_spans(STRUCTURE):
        source = real_export["built"]["out_dir"] / builder.placeholder_relpath(
            occurrence["object_id"], occurrence["duration_s"]
        )
        encoded = real_export["workspace"] / f"encode-only-{occurrence['clip_id']}.mp4"
        _ffmpeg("-i", str(source), "-c:v", "libx264", "-preset", preset, "-crf", crf,
                "-pix_fmt", "yuv420p", "-an", str(encoded))
        encode_only = _against_sources(encoded, _decode_rgb(source))
        export_outside = [row["outside"] for row in rows[start:end]]
        encode_outside = [row["outside"] for row in encode_only]
        print(
            f"TS19B_ENCODE_ONLY {occurrence['clip_id']}: "
            f"export pixels above bound range {min(export_outside)}-{max(export_outside)}, "
            f"encode-only {min(encode_outside)}-{max(encode_outside)}"
        )
        # The encoder alone puts more of the frame outside the bound than the
        # whole bound allows, for every source.
        assert len(encode_only) == end - start
        assert max(encode_outside) > bound, (occurrence["clip_id"], max(encode_outside))
