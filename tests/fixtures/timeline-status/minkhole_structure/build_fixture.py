"""Build the TS-19 Minkhole-structure fixture into a temp directory.

The committed ``structure.json`` next to this file is derived from the
Minkhole cut (``minkhole-cut.astrid`` timeline.json on astrid-marketing
main).  This builder generates deterministic placeholder media for every
referenced object and a flat Timeline document, so tests need neither the
66 MB cut archive nor any real media.

Ruled lane/status mapping (Lead, Plan 126 TS-19; recorded here as an
authored choice): the approved take -> status ``output``; any other take
-> ``draft``; plan inputs -> ``guide``; previs -> ``previs``.  Within a
shot the approved take is the last take in the plan takes list; shots
with no takes contribute no output clip.  Takes use lane V1, inputs and
previs use lane V2.  Durations: a ranged input uses its range length; a
still with no range (and every take) uses the placement occurrence's
``duration_ms``; previs uses its registry duration.  Plan inputs with a
null media reference have no object to stand in for and are recorded in
``skipped_null_inputs`` instead of becoming clips.

Placeholders are ffmpeg-generated with bitexact flags, fixed
size/fps/pix_fmt/codec, a background colour derived from the object id,
and the full object id drawn as visible text in two lines.  Every
placeholder carries explicit bt709 colour metadata (matrix, primaries
and transfer bt709, plus the chosen range) so decoders need not guess a
conversion for unspecified-colour YUV; the stream-copied export keeps
the same tags.  The range defaults to limited (tv), matching real
creator media; ``pc`` (full range) is kept as an option because it was
the phase-4 experiment (see README.md).  Encoding is single-threaded
libx264 ultrafast, so the same input yields the same bytes on every
run on the same ffmpeg build, for either range.

Usage:
    python3 build_fixture.py --out /tmp/minkhole-fixture [--range tv|pc]
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
from pathlib import Path

WIDTH = 640
HEIGHT = 360
FPS = 24

FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
]

STRUCTURE_PATH = Path(__file__).with_name("structure.json")

# bt709 colour range options.  ``tv`` is limited range (the phase-3
# chain, commit 96f4edb64) and is the default because real creator
# media is limited range; ``pc`` is full range (the phase-4 chain,
# commit 405232c49), kept so the experiment stays reproducible.
COLOR_RANGES: dict[str, dict[str, str]] = {
    "tv": {"scale_range": "tv", "setparams_range": "limited"},
    "pc": {"scale_range": "pc", "setparams_range": "full"},
}
DEFAULT_COLOR_RANGE = "tv"


def color_range_preset(color_range: str) -> dict[str, str]:
    try:
        return COLOR_RANGES[color_range]
    except KeyError:
        raise ValueError(
            f"unknown colour range {color_range!r}; expected one of {sorted(COLOR_RANGES)}"
        ) from None

# Union of lanes in the cut (shot internal timelines plus the parent VO
# lane).  Only V1 and V2 carry fixture clips; the audio lanes held
# present media (not missing objects) in the cut.
LANES = [
    ("V1", "visual"), ("V2", "visual"),
    ("A1", "audio"), ("A2", "audio"), ("A3", "audio"),
    ("A4", "audio"), ("A5", "audio"), ("A6", "audio"),
    ("VO1", "audio"),
]


def load_structure(path: Path | None = None) -> dict:
    return json.loads((path or STRUCTURE_PATH).read_text(encoding="utf-8"))


def fontfile() -> str:
    for candidate in FONT_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    raise FileNotFoundError(
        "no placeholder font found; looked for " + ", ".join(FONT_CANDIDATES)
    )


def placeholder_relpath(object_id: str, duration_s: float) -> str:
    ms = int(round(duration_s * 1000))
    return f"media/{object_id}-{ms:06d}.mp4"


def background_colour(object_id: str) -> str:
    raw = bytes.fromhex(object_id[:6])
    return "0x" + "".join(f"{byte:02x}" for byte in raw)


def make_placeholder(
    object_id: str,
    duration_s: float,
    out_path: Path,
    color_range: str = DEFAULT_COLOR_RANGE,
) -> Path:
    """Render one deterministic placeholder video labelled with the object id."""
    preset = color_range_preset(color_range)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    frames = int(round(duration_s * FPS))
    font = fontfile()
    top, bottom = object_id[:32], object_id[32:]
    drawtext = (
        f"drawtext=fontfile={font}:text='{top}':fontsize=13:fontcolor=white:"
        f"x=(w-text_w)/2:y=(h-text_h)/2-10,"
        f"drawtext=fontfile={font}:text='{bottom}':fontsize=13:fontcolor=white:"
        f"x=(w-text_w)/2:y=(h-text_h)/2+4"
    )
    # Convert to yuv420p with explicit bt709 colour params in the chosen
    # range so the encoded stream carries bt709 matrix/primaries/transfer
    # and that range (both in the frames and as output tags) instead of
    # unspecified.  The default tv (limited) range matches real creator
    # media; pc (full) was the phase-4 experiment (see README.md).
    scale_range = preset["scale_range"]
    filter_chain = (
        f"{drawtext},scale=in_color_matrix=bt709:in_range={scale_range}:"
        f"out_color_matrix=bt709:out_range={scale_range},format=yuv420p,"
        f"setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:"
        f"range={preset['setparams_range']}"
    )
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-fflags", "+bitexact", "-flags:v", "+bitexact",
        "-f", "lavfi", "-i",
        f"color=c={background_colour(object_id)}:s={WIDTH}x{HEIGHT}:r={FPS}:d={duration_s:.6f}",
        "-vf", filter_chain,
        "-frames:v", str(frames),
        "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1",
        "-pix_fmt", "yuv420p", "-map_metadata", "-1",
        "-colorspace", "bt709", "-color_primaries", "bt709",
        "-color_trc", "bt709", "-color_range", scale_range,
        str(out_path),
    ]
    subprocess.run(cmd, check=True)
    return out_path


def build_fixture(
    structure: dict,
    out_dir: Path,
    color_range: str = DEFAULT_COLOR_RANGE,
) -> dict:
    """Write placeholder media and timeline.json under out_dir; return paths."""
    color_range_preset(color_range)
    out_dir.mkdir(parents=True, exist_ok=True)
    media_files: dict[str, Path] = {}
    assets: dict[str, dict] = {}
    clips = []
    for occ in structure["occurrences"]:
        rel = placeholder_relpath(occ["object_id"], occ["duration_s"])
        if rel not in media_files:
            make_placeholder(occ["object_id"], occ["duration_s"], out_dir / rel, color_range)
            media_files[rel] = out_dir / rel
            assets[Path(rel).stem] = {"type": "video", "duration": occ["duration_s"]}
        clips.append({
            "id": occ["clip_id"],
            "track": occ["lane"],
            "clipType": "media",
            "asset": Path(rel).stem,
            "at": occ["at_s"],
            "from": 0,
            "to": occ["duration_s"],
            "hold": occ["duration_s"],
            "status": occ["status"],
        })
    document = {
        "tracks": [{"id": lane, "kind": kind, "label": lane} for lane, kind in LANES],
        "clips": clips,
        "registry": {"assets": assets},
    }
    timeline_path = out_dir / "timeline.json"
    timeline_path.write_text(json.dumps(document, indent=1) + "\n", encoding="utf-8")
    return {"timeline_path": timeline_path, "media_files": media_files, "out_dir": out_dir,
            "color_range": color_range}


def output_occurrences(structure: dict) -> list[dict]:
    return [occ for occ in structure["occurrences"] if occ["status"] == "output"]


def frames_of(seconds: float) -> int:
    """JavaScript ``Math.round(seconds * FPS)`` (half toward +infinity)."""
    return math.floor(seconds * FPS + 0.5)


def projection_spans(structure: dict) -> list[tuple[dict, int, int]]:
    """Output occurrences at authored positions: (occurrence, start_frame, end_frame)."""
    spans = []
    for occ in sorted(output_occurrences(structure), key=lambda o: o["at_s"]):
        start = frames_of(occ["at_s"])
        end = start + max(1, frames_of(occ["duration_s"]))
        spans.append((occ, start, end))
    return spans


def projection_gaps(structure: dict) -> list[tuple[int, int]]:
    """Frame ranges no output clip covers, between authored segments."""
    gaps = []
    cursor = 0
    for _occ, start, end in projection_spans(structure):
        if start > cursor:
            gaps.append((cursor, start))
        cursor = end
    return gaps


def black_segment_relpath(frames: int) -> str:
    return f"black/black-{frames:04d}.mp4"


def make_black_segment(
    frames: int,
    out_path: Path,
    color_range: str = DEFAULT_COLOR_RANGE,
) -> Path:
    """Render one deterministic black segment in the chosen range.

    The black segment carries the same range tags as the placeholders
    so the stream-copy concat stays one coherent stream.  The lavfi
    colour source emits limited-range YUV, so the chain goes through
    RGB first: asserting the pc ``in_range`` on the source (as the pc
    placeholder chain does for its colours) would encode black at
    Y=30, which decodes to RGB 16 grey instead of black.  Through RGB
    both ranges encode black at Y=16/U=V=128 planes; the framemd5
    digest still differs by range tag.
    """
    preset = color_range_preset(color_range)
    scale_range = preset["scale_range"]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    filter_chain = (
        "format=rgb24,scale=in_color_matrix=bt709:"
        f"out_color_matrix=bt709:out_range={scale_range},format=yuv420p,"
        f"setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:"
        f"range={preset['setparams_range']}"
    )
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-fflags", "+bitexact", "-flags:v", "+bitexact",
        "-f", "lavfi", "-i",
        f"color=c=black:s={WIDTH}x{HEIGHT}:r={FPS}:d={frames / FPS:.6f}",
        "-vf", filter_chain,
        "-frames:v", str(frames),
        "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1",
        "-pix_fmt", "yuv420p", "-map_metadata", "-1",
        "-colorspace", "bt709", "-color_primaries", "bt709",
        "-color_trc", "bt709", "-color_range", scale_range,
        str(out_path),
    ]
    subprocess.run(cmd, check=True)
    return out_path


def export_output_video(
    structure: dict,
    built: dict,
    color_range: str | None = None,
) -> dict:
    """Export the Output-only projection frame-exactly (stream copy).

    Segments keep their authored frame positions; ranges no output clip
    covers (the planned shots without an approved take) are black
    segments generated with the placeholder encode chain, so the export
    is 1269 frames with gaps at the authored indices — the same timing
    the real Agent renderers produce (see TS19-PHASE5-REPORT.md).  The
    phase-1 gapless concat removed those gaps and is no longer used.
    """
    if color_range is None:
        color_range = built.get("color_range", DEFAULT_COLOR_RANGE)
    color_range_preset(color_range)
    out_dir: Path = built["out_dir"]
    spans = projection_spans(structure)
    list_path = out_dir / "output-concat.txt"
    lines = []
    black_segments: dict[int, Path] = {}
    cursor = 0
    for occ, start, end in spans:
        if start > cursor:
            gap_frames = start - cursor
            if gap_frames not in black_segments:
                rel = black_segment_relpath(gap_frames)
                black_segments[gap_frames] = make_black_segment(gap_frames, out_dir / rel, color_range)
            lines.append(f"file '{black_segments[gap_frames].resolve()}'")
        rel = placeholder_relpath(occ["object_id"], occ["duration_s"])
        lines.append(f"file '{(out_dir / rel).resolve()}'")
        cursor = end
    list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    export_path = out_dir / "export.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-fflags", "+bitexact", "-flags:v", "+bitexact",
         "-f", "concat", "-safe", "0", "-i", str(list_path),
         "-c", "copy", "-map_metadata", "-1", str(export_path)],
        check=True,
    )
    framemd5_path = out_dir / "export.framemd5.txt"
    framemd5_text = framemd5_of(export_path)
    framemd5_path.write_text(framemd5_text, encoding="utf-8")
    return {"export_path": export_path, "framemd5_path": framemd5_path, "framemd5": framemd5_text,
            "frames": cursor, "gaps": projection_gaps(structure), "black_segments": black_segments}


def probe_video_color_tags(media_path: Path) -> dict[str, str]:
    """Return the first video stream's colour_space/primaries/transfer/range."""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=color_space,color_primaries,color_transfer,color_range",
         "-of", "default=noprint_wrappers=1", str(media_path)],
        check=True, capture_output=True, text=True,
    )
    tags = {}
    for line in proc.stdout.splitlines():
        key, _, value = line.partition("=")
        if key:
            tags[key] = value
    return tags


def framemd5_of(media_path: Path) -> str:
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(media_path), "-f", "framemd5", "-"],
        check=True, capture_output=True, text=True,
    )
    return proc.stdout


def framemd5_digests(framemd5_text: str) -> list[str]:
    import re
    return [m.group(1) for line in framemd5_text.splitlines()
            if not line.startswith("#")
            for m in [re.search(r", ([0-9a-f]{32})(?:,|$)", line)] if m]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="fixture output directory")
    parser.add_argument("--structure", type=Path, default=None, help="structure.json path")
    parser.add_argument("--no-export", action="store_true", help="skip export.mp4 and framemd5")
    parser.add_argument("--range", choices=sorted(COLOR_RANGES), default=DEFAULT_COLOR_RANGE,
                        help="bt709 colour range for placeholders and black segments (default tv)")
    args = parser.parse_args(argv)
    structure = load_structure(args.structure)
    built = build_fixture(structure, args.out, color_range=args.range)
    print(f"timeline: {built['timeline_path']}")
    print(f"placeholder files: {len(built['media_files'])} (range {args.range})")
    if not args.no_export:
        exported = export_output_video(structure, built, color_range=args.range)
        print(f"export: {exported['export_path']}")
        print(f"framemd5: {exported['framemd5_path']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
