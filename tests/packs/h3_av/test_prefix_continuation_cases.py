"""Native prefix continuation: the four source cases and a prefix that ends on a still.

A video timeline at frame 0 that ends before ``duration`` is continued. A prefix
that keeps its own soundtrack samples only its context (``context``); a prefix
that keeps no PCM, because the source is silent or its audio grants release the
whole soundtrack, samples the full canvas with its pictures frozen (``canvas``).
Each case composes a stand-in generated file and checks delivered pixels and PCM.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from PIL import Image

from astrid.packs.h3_av.shared.compile import compile_preparation
from astrid.packs.h3_av.shared.compose import _decode_exact_pcm, _decoded_rgb, compose_candidate
from astrid.packs.h3_av.shared.generation import prefix_arrangement
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request
from astrid.packs.h3_av.shared.verify import verify_candidate

WIDTH, HEIGHT = 1024, 576


def _av(path: Path, frames: int, *, rate: int = 48000, color: str = "blue",
        frequency: int = 440, audio: bool = True) -> Path:
    command = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c={color}:s={WIDTH}x{HEIGHT}:r=24"]
    if audio:
        command += ["-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate={rate}"]
    command += ["-frames:v", str(frames), "-t", str(frames / 24), "-c:v", "ffv1"]
    command += ["-c:a", "pcm_s16le", "-ac", "2"] if audio else ["-an"]
    subprocess.run([*command, str(path)], check=True, capture_output=True)
    return path


def _rgb(path: Path, first: int, count: int) -> bytes:
    return b"".join(_decoded_rgb(Path(path), first=first, count=count, width=WIDTH, height=HEIGHT))


def _prepared_source(preparation) -> Path:
    return Path(next(row["path"] for row in preparation["assets"] if row["asset"] == "source"))


def _compose(tmp_path: Path, preparation, compiled):
    """Compose a red/880 Hz stand-in of the compiled graph's output length."""
    timing = compiled.get("continuation_timing")
    frames = (timing["expected_graph_output_frames"] if timing
              else compiled["capabilities"]["generation_timing"]["raw_frames"])
    generated = _av(tmp_path / "generated.mkv", frames, color="red", frequency=880)
    source = _prepared_source(preparation)
    composition = compose_candidate(preparation=preparation, source=source, generated=generated,
                                    out_dir=tmp_path / "composition")
    verification = verify_candidate(preparation=preparation, composition=composition, source=source)
    return generated, source, composition, verification


# (a) a source with no audio stream, (b) a nonzero source offset, (c) whole-timeline
# audio regeneration, (d) source audio that is not 48 kHz (conformed by preparation).
CASES = [
    pytest.param("silent", False, id="a-silent"),
    pytest.param("silent", True, id="a-silent-conformed"),
    pytest.param("offset", False, id="b-offset"),
    pytest.param("offset", True, id="b-offset-conformed"),
    pytest.param("whole-audio", False, id="c-whole-audio"),
    pytest.param("whole-audio", True, id="c-whole-audio-conformed"),
    pytest.param("44100hz", True, id="d-44100hz-conformed"),
]


@pytest.mark.ffmpeg
@pytest.mark.parametrize(("case", "conform"), CASES)
def test_prefix_continuation_case_delivers_exact_prefix(tmp_path, case, conform):
    source = tmp_path / "source.mkv"
    _av(source, 96 if case == "offset" else 48, rate=44100 if case == "44100hz" else 48000,
        audio=case != "silent")
    item = {"id": "prefix", "asset": "source", "role": "timeline", "modality": "video",
            "at": {"frame": 0}, "range": [1, 3] if case == "offset" else [0, 2]}
    if case == "whole-audio":
        item["edit"] = [{"stream": "audio", "during": [0, 3], "action": "generate"}]
    request = normalize_request({"version": 2, "prompt": "Continue the shot.", "duration": 3,
                                 "media": [item], "settings": {"seed": 17}})
    preparation = prepare_request(request, asset_map={"source": str(source)},
                                  **({"out_dir": tmp_path / "prepare"} if conform else {}))
    canvas = case in {"silent", "whole-audio"}
    assert prefix_arrangement(preparation["job"]) == ("canvas" if canvas else "context")
    compiled = compile_preparation(preparation, out_dir=tmp_path / "compiled")
    if canvas:
        assert "continuation_timing" not in compiled
        assert compiled["capabilities"]["mask_binding"] == "per-frame video mask"
        assert compiled["capabilities"]["generation_timing"]["raw_frames"] == 73
    else:
        assert compiled["continuation_timing"]["requested_output_frames"] == 72
        # Without a conform the loader seeks to the source offset; a conform rebases it to 0.
        offset_frames = 24 if case == "offset" and not conform else 0
        assert compiled["capabilities"]["prefix_context"]["source_offset_frames"] == offset_frames
    if case == "44100hz":
        assert preparation["source_conform"]["audio"]["sample_rate"] == 48000

    generated, prepared, composition, verification = _compose(tmp_path, preparation, compiled)
    assert verification["status"] == "verified"
    assert verification["preservation"]["status"] == "protected_sample_evidence"
    assert composition["coverage"]["candidate"]["video"]["frames"] == 72
    candidate = Path(composition["candidate"]["path"])
    offset = 24 if case == "offset" and not conform else 0
    assert _rgb(candidate, 0, 48) == _rgb(prepared, offset, 48)
    assert _rgb(candidate, 48, 24) == _rgb(generated, 48, 24)
    pcm, channels = _decode_exact_pcm(candidate)
    generated_pcm, _ = _decode_exact_pcm(generated)
    assert len(pcm) == 72 * 2000 * channels * 2
    if canvas:
        # No prefix PCM is kept: the whole soundtrack is the generated one.
        assert pcm == generated_pcm[:len(pcm)]
        assert composition["changed_permissions"]["audio"] == [[0.0, 3.0]]
    else:
        source_pcm, _ = _decode_exact_pcm(prepared)
        boundary, start = 48 * 2000 * channels * 2, offset * 2000 * channels * 2
        assert pcm[:boundary] == source_pcm[start:start + boundary]
        assert pcm[boundary:] == generated_pcm[boundary:len(pcm)]
        assert composition["changed_permissions"]["audio"] == [[2.0, 3.0]]


@pytest.mark.ffmpeg
@pytest.mark.parametrize("edit,message", [
    ({"strength": 0.5}, r"^a prefix continuation does not support media\[\]\.edit\[\]\.strength"),
    ({"channels": "left"}, r"^prefix\.edit\[0\]: the full canvas regenerates prefix audio only on all channels"),
    ({"during": [0, 1]}, r"^prefix\.edit\[0\]: cannot modify continuation prefix prefix"),
])
def test_prefix_audio_edits_that_cannot_be_lowered_are_refused(tmp_path, edit, message):
    from astrid.packs.h3_av.shared.compile import CompilationError

    source = _av(tmp_path / "source.mkv", 48)
    item = {"id": "prefix", "asset": "source", "role": "timeline", "modality": "video",
            "at": {"frame": 0}, "range": [0, 2],
            "edit": [{"stream": "audio", "during": [0, 3], "action": "generate", **edit}]}
    request = normalize_request({"version": 2, "prompt": "Continue.", "duration": 3, "media": [item]})
    preparation = prepare_request(request, asset_map={"source": str(source)})
    with pytest.raises(CompilationError, match=message):
        compile_preparation(preparation, out_dir=tmp_path / "compiled")
    assert not list((tmp_path / "compiled").rglob("workflow.py"))


@pytest.mark.ffmpeg
@pytest.mark.parametrize("audio", [True, False])
def test_prefix_continuation_ends_exactly_on_a_still(tmp_path, audio):
    """One job: keep the first 48 source frames and land on the still as the last frame."""
    source = _av(tmp_path / "source.mkv", 96, audio=audio)
    still = tmp_path / "end.png"
    Image.new("RGB", (WIDTH, HEIGHT), (10, 200, 30)).save(still)
    request = normalize_request({
        "version": 2, "prompt": "Continue to the end pose.", "duration": 3, "settings": {"seed": 17},
        "media": [
            {"id": "prefix", "asset": "source", "role": "timeline", "modality": "video",
             "at": {"frame": 0}, "range": [{"frame": 24}, {"frame": 72}]},
            {"id": "end", "asset": "end", "role": "timeline", "modality": "image",
             "at": {"frame": -1}, "hold": "chunk"},
        ]})
    preparation = prepare_request(request, asset_map={"source": str(source), "end": str(still)})
    job = preparation["job"]
    assert job["passes"] == [{"id": "pass-1"}]
    pictures = [row for row in job["placed"] if row["stream"] == "video"]
    # The still holds the final latent chunk, frames 69..71.
    assert [(row["id"], row["interval"]) for row in pictures] == [("prefix", [0, 48]), ("end", [69, 72])]
    compiled = compile_preparation(preparation, out_dir=tmp_path / "compiled")
    assert "continuation_timing" not in compiled
    assert compiled["capabilities"]["mask_binding"] == "per-frame video mask"
    assert compiled["capabilities"]["generation_timing"] == {
        "fps": 24, "requested_frames": 72, "raw_frames": 73, "trim_tail_frames": 1, "duration": 3.0}

    generated, prepared, composition, verification = _compose(tmp_path, preparation, compiled)
    assert verification["status"] == "verified"
    candidate = Path(composition["candidate"]["path"])
    assert composition["coverage"]["candidate"]["video"]["frames"] == 72
    # The prefix keeps source frames 24..71; the held chunk ends the shot on the still.
    assert _rgb(candidate, 0, 48) == _rgb(prepared, 24, 48)
    end = Image.open(still).convert("RGB").tobytes()
    assert _rgb(candidate, 71, 1) == end
    assert [frame for frame in range(48, 72) if _rgb(candidate, frame, 1) == end] == [69, 70, 71]
    assert _rgb(candidate, 48, 21) == _rgb(generated, 48, 21)
    assert composition["changed_permissions"]["video"] == [[2.0, 69 / 24]]
    pcm, channels = _decode_exact_pcm(candidate)
    generated_pcm, _ = _decode_exact_pcm(generated)
    boundary = 48 * 2000 * channels * 2
    if audio:
        source_pcm, _ = _decode_exact_pcm(prepared)
        start = 24 * 2000 * channels * 2
        assert pcm[:boundary] == source_pcm[start:start + boundary]
        assert pcm[boundary:] == generated_pcm[boundary:len(pcm)]
    else:
        assert pcm == generated_pcm[:len(pcm)]


def _aac_prefix_source(path: Path, frames: int = 41, audio_seconds: float = 1.708) -> Path:
    """A camera-style prefix: H.264 pictures and an AAC stereo 48 kHz track that
    stops a few samples short of its pictures (1.708000 s against 41/24 s)."""
    subprocess.run(["ffmpeg", "-v", "error", "-y",
                    "-f", "lavfi", "-i", f"color=c=blue:s={WIDTH}x{HEIGHT}:r=24:d={frames / 24}",
                    "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:d={audio_seconds}",
                    "-ac", "2", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-ar", "48000", str(path)], check=True, capture_output=True)
    return path


def _vhs_aac_mux(tmp_path: Path, standin: Path, frames: int) -> Path:
    """Mux a stand-in the way the H3 workflow's VHS_VideoCombine does.

    Pictures are encoded first; the decoded model audio then arrives as 32 kHz
    f32le on stdin and is muxed as AAC with ``apad`` and ``-shortest`` over the
    copied pictures.
    """
    pictures = tmp_path / "vhs-pictures.mp4"
    muxed = tmp_path / "vhs-generated.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(standin), "-map", "0:v:0", "-c:v", "libx264",
                    "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(pictures)], check=True, capture_output=True)
    audio = subprocess.run(["ffmpeg", "-v", "error", "-i", str(standin), "-map", "0:a:0", "-ar", "32000", "-ac", "2",
                            "-f", "f32le", "-"], check=True, capture_output=True).stdout
    subprocess.run(["ffmpeg", "-v", "error", "-n", "-i", str(pictures), "-ar", "32000", "-ac", "2", "-f", "f32le",
                    "-i", "-", "-c:v", "copy", "-c:a", "aac", "-movflags", "use_metadata_tags",
                    "-af", f"apad=whole_dur={frames / 24 + 1}",
                    "-shortest", str(muxed)], input=audio, check=True, capture_output=True)
    return muxed


def _live_continuation(tmp_path: Path, frames: int):
    """The live LC request: a 41-frame AAC prefix at frame 0, continued to ``frames``."""
    source = _aac_prefix_source(tmp_path / "source.mp4")
    request = normalize_request({"version": 2, "prompt": "He keeps talking.", "duration": f"{frames}/24",
                                 "settings": {"steps": 8, "seed": 42, "turbo": {"enabled": True}},
                                 "media": [{"id": "source", "asset": "source", "role": "timeline",
                                            "modality": "video", "at": {"frame": 0}, "range": [0, "41/24"]}]})
    preparation = prepare_request(request, asset_map={"source": str(source)}, out_dir=tmp_path / "prepare")
    compiled = compile_preparation(preparation, out_dir=tmp_path / "compiled")
    return preparation, compiled


@pytest.mark.ffmpeg
def test_prepare_normalises_a_slightly_short_aac_prefix_to_its_video_range(tmp_path):
    """Fail fast: a prefix soundtrack a few samples short of its pictures is
    padded to the exact video range when preparing (no GPU), so composition
    never depends on samples the source does not have."""
    preparation, compiled = _live_continuation(tmp_path, 121)
    timing = preparation["source_conform"]["timing"]
    assert timing["target_audio_samples"] == 41 * 2000
    assert timing["tail_pad_samples"] == 41 * 2000 - round(1.708 * 48000) == 16
    prepared_pcm, channels = _decode_exact_pcm(_prepared_source(preparation))
    assert channels == 2 and len(prepared_pcm) >= 41 * 2000 * 4
    assert compiled["continuation_timing"]["requested_output_frames"] == 121


@pytest.mark.ffmpeg
@pytest.mark.parametrize(("frames", "mux_cut"), [(119, 236544), (121, 241152)])
def test_prefix_continuation_composes_the_picture_bounded_aac_tail(tmp_path, frames, mux_cut):
    """Live failures 4818678b (119 frames) and b0553a5b (121 frames).

    MiniMaxH3AssembleExtension returns exactly frames * 4000 / 3 samples at
    32 kHz, but VHS_VideoCombine's -shortest AAC mux keeps only the whole
    1024-sample frames that end by the last picture, so the generated file
    stops short of the timeline end (119: 1456, 121: 848 samples at 48 kHz).
    The continuation check required the full timeline and refused every such
    take with "prefix continuation generated audio is short". Composition now
    accepts audio that reaches the mux's own cut, keeps every sample at its
    index, and records the silent sub-frame tail.
    """
    from astrid.packs.h3_av.shared.compose import _muxed_audio_tail_floor

    preparation, compiled = _live_continuation(tmp_path, frames)
    assert compiled["continuation_timing"]["expected_graph_output_frames"] == frames
    standin = _av(tmp_path / "standin.mkv", frames, color="red", frequency=880)
    generated = _vhs_aac_mux(tmp_path, standin, frames)
    total, kept = frames * 2000, 41 * 2000
    generated_pcm, _ = _decode_exact_pcm(generated, generated=True)
    assert len(generated_pcm) == mux_cut * 4 < total * 4
    assert _muxed_audio_tail_floor(generated, total) == mux_cut

    source = _prepared_source(preparation)
    composition = compose_candidate(preparation=preparation, source=source, generated=generated,
                                    out_dir=tmp_path / "composition")
    verification = verify_candidate(preparation=preparation, composition=composition, source=source)
    assert verification["status"] == "verified"
    candidate = Path(composition["candidate"]["path"])
    assert composition["coverage"]["candidate"]["video"]["frames"] == frames
    assert _rgb(candidate, 0, 41) == _rgb(source, 0, 41)
    assert _rgb(candidate, 41, frames - 41) == _rgb(generated, 41, frames - 41)
    pcm, channels = _decode_exact_pcm(candidate)
    source_pcm, _ = _decode_exact_pcm(source)
    assert channels == 2 and len(pcm) == total * 4
    assert pcm[:kept * 4] == source_pcm[:kept * 4]
    assert pcm[kept * 4:mux_cut * 4] == generated_pcm[kept * 4:mux_cut * 4]
    assert pcm[mux_cut * 4:] == bytes((total - mux_cut) * 4)
    assert composition["composition"]["exact_audio"]["delivered_spans"] == [
        {"samples": [0, kept], "source": "source"},
        {"samples": [kept, total], "source": "generated", "generated_mux_tail_silence": [mux_cut, total]},
    ]


@pytest.mark.ffmpeg
def test_prefix_continuation_refuses_short_generated_audio_that_is_not_the_mux_cut(tmp_path):
    """Only the AAC mux's own sub-frame cut is accepted. A generated file whose
    audio is not such a mux (here lossless PCM) and stops 900 samples early was
    really truncated, so it stays refused rather than padded."""
    from astrid.packs.h3_av.shared.compose import CompositionError

    preparation, _ = _live_continuation(tmp_path, 121)
    standin = _av(tmp_path / "standin.mkv", 121, color="red", frequency=880)
    generated = tmp_path / "truncated.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(standin), "-map", "0:v:0", "-map", "0:a:0",
                    "-c:v", "copy", "-af", f"atrim=end_sample={121 * 2000 - 900}", "-c:a", "pcm_s16le",
                    str(generated)], check=True, capture_output=True)
    assert len(_decode_exact_pcm(generated, generated=True)[0]) == (121 * 2000 - 900) * 4
    with pytest.raises(CompositionError, match="prefix continuation generated audio is short"):
        compose_candidate(preparation=preparation, source=_prepared_source(preparation), generated=generated,
                          out_dir=tmp_path / "composition")
