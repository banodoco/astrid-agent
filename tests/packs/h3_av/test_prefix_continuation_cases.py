"""Native prefix continuation: the four source cases.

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
