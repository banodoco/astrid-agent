from __future__ import annotations

import json
from array import array
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
import subprocess
import wave

import pytest

from astrid.packs.h3_av.shared.errors import PreparationError
from astrid.packs.h3_av.shared.compile import CompilationError, compile_preparation
from astrid.packs.h3_av.shared.handoff import _h3_remote_handoff
from astrid.packs.h3_av.shared.prepare import (
    _GrantConflictError,
    _resolved_job,
    prepare_request,
    validate_resolved_job,
)
from astrid.packs.h3_av.shared.request import H3RequestError, normalize_request
from astrid.packs.h3_av.shared.request_v2 import json_times, resolve_time


def test_resolve_time_supports_end_points_negative_offsets_and_names_failures() -> None:
    assert resolve_time("end", clock=Fraction(24), end=168, path="item.at", point=True) == 167
    assert resolve_time(-2, clock=Fraction(24), end=168, path="item.at") == 120
    assert resolve_time(-2, clock=Fraction(24), end=168,
                        path="item.edit[0].during[0]") == 120
    assert resolve_time("end", clock=Fraction(24), end=168,
                        path="item.edit[0].during[1]") == 168

    with pytest.raises(H3RequestError, match="item.at.*past the measured end"):
        resolve_time(168, clock=Fraction(24), end=168, path="item.at", point=True)
    with pytest.raises(H3RequestError, match="clip.range.*past the measured end"):
        resolve_time(Fraction("6.31"), clock=Fraction(24), end=Fraction("151.2"),
                     path="clip.range", source=True)


def test_typed_time_expressions_survive_v2_normalization() -> None:
    request = normalize_request({
        "version": 2,
        "prompt": "Keep typed source and edit times.",
        "duration": 7,
        "media": [{
            "id": "source",
            "asset": "source.mp4",
            "role": "timeline",
            "modality": "video",
            "at": {"frame": 0},
            "range": [{"frames": -2}, {"seconds": "end"}],
            "edit": [{
                "stream": "audio",
                "during": [{"samples": -2}, {"sample": "end"}],
            }],
        }],
        "settings": {},
    })

    item = request.value["media"][0]
    assert item["range"] == [{"frames": -2}, {"seconds": "end"}]
    assert item["edit"][0]["during"] == [{"samples": -2}, {"sample": "end"}]


@pytest.mark.parametrize("modality,soundtrack", [("video", True), ("video", False), ("audio", False)])
def test_measured_reference_ranges_resolve_each_stream_and_freeze_in_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, modality: str, soundtrack: bool,
) -> None:
    import astrid.packs.h3_av.shared.prepare as prepare_module

    asset = tmp_path / "reference.bin"
    asset.write_bytes(b"measured fixture")
    monkeypatch.setattr(
        prepare_module,
        "_measure_originals",
        lambda assets: {
            row["sha256"]: {"sha256": row["sha256"], "tracks": [
                {"stream": "video", "index": 0, "duration": Fraction("6.3"), "clock": 24,
                 "start_pts": Fraction(0), "count": 151, "channels": None, "channel_layout": None},
                {"stream": "audio", "index": 1, "duration": Fraction("6.3"), "clock": 48000,
                 "start_pts": Fraction(0), "count": 302400, "channels": 2 if soundtrack or modality == "audio" else 6,
                 "channel_layout": "stereo" if soundtrack or modality == "audio" else "5.1"},
            ]}
            for row in assets
        },
    )
    monkeypatch.setattr(prepare_module, "_admit_conditioning", lambda *_args, **_kwargs: [])

    request = normalize_request({
        "version": 2,
        "prompt": "Use the final two seconds of the reference.",
        "duration": 7,
        "media": [{
            "id": "clip",
            "asset": "reference.bin",
            "role": "reference",
            "modality": modality,
            **({"audio": soundtrack} if modality == "video" else {}),
            "range": [-2, "end"],
        }],
        "settings": {},
    })
    prepared = prepare_request(request, asset_map={"reference.bin": str(asset)})

    streams = prepared["job"]["conditioning"][0]["streams"]
    assert set(streams) == ({"video", "audio"} if soundtrack else {modality})
    if modality == "video":
        assert streams["video"]["range"] == [103, 151]
    if soundtrack or modality == "audio":
        assert streams["audio"]["range"] == [206400, 302400]

    serialized = json.loads(json.dumps(json_times(prepared)))
    validate_resolved_job(serialized)
    serialized["job"]["canvas"]["frames"] += 1
    with pytest.raises(PreparationError, match="digest mismatch"):
        validate_resolved_job(serialized)


def test_audio_and_image_can_own_disjoint_streams_at_the_same_frame() -> None:
    request = normalize_request({
        "version": 2,
        "prompt": "Place an image and audio together.",
        "duration": 7,
        "media": [
            {"id": "still", "asset": "still.png", "role": "timeline", "modality": "image", "at": {"frame": 0}},
            {"id": "voice", "asset": "voice.wav", "role": "timeline", "modality": "audio", "at": {"frame": 0}, "range": [0, 7]},
        ],
        "settings": {},
    })

    assert [item["resolved_at"]["value"] for item in request.value["media"]] == [0, 0]


def test_prompt_picture_tag_cannot_name_a_placed_image() -> None:
    with pytest.raises(H3RequestError, match="placed items and guides have no prompt tags"):
        normalize_request({
            "version": 2,
            "prompt": "Use <Picture 1>.",
            "duration": 7,
            "media": [{
                "id": "still", "asset": "still.png", "role": "timeline",
                "modality": "image", "at": {"frame": 0},
            }],
            "settings": {},
        })


@pytest.mark.parametrize("at,frame", [(-2, 120), ("end", 167)])
def test_preparation_resolves_placement_and_grant_against_job_duration(tmp_path, at, frame):
    import wave

    source = tmp_path / "one-frame.wav"
    with wave.open(str(source), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(48000)
        output.writeframes(b"\0\0" * 2000)
    request = normalize_request({
        "version": 2, "prompt": "Resolve placement and grant clocks.", "duration": 7,
        "media": [{"id": "voice", "asset": "voice", "role": "timeline", "modality": "audio",
                   "at": at, "range": [0, "1/24"],
                   "edit": [{"stream": "audio", "during": [-2, "end"]}]}],
    })
    prepared = prepare_request(request, asset_map={"voice": str(source)})
    assert prepared["job"]["placed"][0]["interval"][0] == frame * 2000
    assert prepared["job"]["grants"][0]["interval"] == [240000, 336000]
    assert prepared["intent"]["media"][0]["at"] == at


def test_exact_owners_and_shared_sampler_conflicts_name_the_items(tmp_path):
    import wave

    source = tmp_path / "voice.wav"
    with wave.open(str(source), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(48000)
        output.writeframes(b"\0\0" * 48000)
    first = {"id": "first", "asset": "voice", "role": "timeline", "modality": "audio", "at": 0, "range": [0, 1]}
    raw = {"version": 2, "prompt": "Check owners before compiling.", "duration": 1,
           "media": [first, {**first, "id": "second"}]}
    with pytest.raises(PreparationError, match="exact audio owners first and second overlap"):
        prepare_request(normalize_request(raw), asset_map={"voice": str(source)})
    first["edit"] = [{"stream": "video", "during": [0, 1], "seed": seed} for seed in (1, 2)]
    raw["media"] = [first]
    with pytest.raises(PreparationError, match=r"first.edit\[0\].*first.edit\[1\].*seed"):
        prepare_request(normalize_request(raw), asset_map={"voice": str(source)})


def test_audio_occurrences_and_reference_tail_survive_prepare_copy_and_build_state(
    tmp_path: Path,
) -> None:
    from astrid.packs.h3_av.shared.stages import load_build_state, save_build_state

    original = tmp_path / "original.wav"
    copied = tmp_path / "copy.wav"
    with wave.open(str(original), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(48000)
        output.writeframes(b"\0\0" * (6 * 48000))
    copied.write_bytes(original.read_bytes())

    document = {
        "version": 2,
        "prompt": "Place the two spans and use the audio tail.",
        "duration": 7,
        "media": [
            {"id": "first", "asset": "shared-audio", "role": "timeline",
             "modality": "audio", "at": {"frame": 0}, "range": [0, 2]},
            {"id": "second", "asset": "shared-audio", "role": "timeline",
             "modality": "audio", "at": {"frame": 48}, "range": [2, 4]},
            {"id": "tail", "asset": "shared-audio", "role": "reference",
             "modality": "audio", "range": [4, 6]},
        ],
        "settings": {},
    }
    request = normalize_request(document)
    prepared = prepare_request(request, asset_map={"shared-audio": str(original)})
    copied_prepared = prepare_request(request, asset_map={"shared-audio": str(copied)})

    placed = [row for row in prepared["job"]["placed"] if row["stream"] == "audio"]
    assert [(row["id"], row["occurrence"], row["source_offset"]) for row in placed] == [
        ("first", "occurrence-1", 0),
        ("second", "occurrence-2", 96000),
    ]
    assert prepared["job"]["conditioning"][0]["streams"]["audio"]["range"] == [192000, 288000]
    assert len(prepared["measurements"]) == 1
    assert prepared["job"] == copied_prepared["job"]
    assert prepared["job_digest"] == copied_prepared["job_digest"]

    state_dir = tmp_path / "build-state"
    save_build_state(state_dir, request=request, document=document,
                     preparation=prepared, source=None, plan={})
    loaded = load_build_state(state_dir)
    assert loaded["preparation"]["job"] == prepared["job"]
    assert loaded["preparation"]["job_digest"] == prepared["job_digest"]


@pytest.mark.parametrize("fixed", [True, False], ids=["fixed-audio", "generated-audio"])
def test_video_seed_and_audio_grant_prepare_and_compile_together(
    tmp_path: Path, fixed: bool,
) -> None:
    source = tmp_path / "source.mkv"
    voice = tmp_path / "voice.wav"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=24:d=1",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-t", "1",
        "-c:v", "ffv1", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", str(source),
    ], check=True, capture_output=True)
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
        "-t", "1", "-c:a", "pcm_s16le", str(voice),
    ], check=True, capture_output=True)

    audio_edit = {"stream": "audio", "during": [0, 1]}
    if fixed:
        audio_edit["guides"] = ["voice"]
    media = [{
        "id": "source", "asset": "source", "role": "timeline", "modality": "video",
        "at": {"frame": 0}, "range": [0, 1],
        "edit": [
            {"stream": "video", "during": [0, 1], "mask": {"full_frame": True}, "seed": 11},
            audio_edit,
        ],
    }]
    if fixed:
        media.append({"id": "voice", "asset": "voice", "role": "reference", "modality": "audio", "range": [0, 1]})
    request = normalize_request({
        "version": 2, "prompt": "Regenerate the picture and soundtrack.", "duration": 1,
        "media": media, "settings": {"seed": 11}, "output": {"size": [64, 64]},
    })

    prepared = prepare_request(request, asset_map={"source": str(source), "voice": str(voice)})
    assert prepared["job"]["sampling"]["seed"] == 11
    grants = {grant["stream"]: grant for grant in prepared["job"]["grants"]}
    assert grants["video"]["seed"] == 11
    assert grants["audio"]["seed"] == (None if fixed else 11)
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    assert compiled["capabilities"]["edit_binding"]["seed"] == prepared["job"]["sampling"]["seed"] == 11


@pytest.mark.parametrize("conflict", ["seed", "references"])
def test_precompile_video_grant_conflicts_are_dual_class_and_name_both_grants(conflict: str) -> None:
    edits = [
        {"stream": "video", "during": [0, 1], "mask": {"full_frame": True}},
        {"stream": "video", "during": [1, 2], "mask": {"full_frame": True}},
    ]
    references = []
    if conflict == "seed":
        edits[0]["seed"], edits[1]["seed"] = 11, 12
        expected = r"source\.edit\[0\].*source\.edit\[1\].*seed"
    else:
        references = [
            {"id": "guide-a", "asset": "a.png", "role": "reference", "modality": "image"},
            {"id": "guide-b", "asset": "b.png", "role": "reference", "modality": "image"},
        ]
        edits[0]["guides"], edits[1]["guides"] = ["guide-a"], ["guide-b"]
        expected = r"source\.edit\[0\].*source\.edit\[1\].*reference set"
    request = normalize_request({
        "version": 2, "prompt": "Check simultaneous video grants.", "duration": 2,
        "media": [{
            "id": "source", "asset": "source.mp4", "role": "timeline", "modality": "video",
            "at": {"frame": 0}, "range": [0, 2], "edit": edits,
        }, *references],
        "settings": {"seed": 11},
    })

    with pytest.raises(_GrantConflictError, match=expected) as caught:
        _resolved_job(request, request, [], {}, None)
    assert isinstance(caught.value, PreparationError)
    assert isinstance(caught.value, CompilationError)


@pytest.mark.parametrize("retain_original_reference", [True, False], ids=["shared-original", "source-only"])
def test_end_relative_av_conform_trims_video_and_pcm_and_rebuilds_from_frozen_source(
    tmp_path: Path, retain_original_reference: bool,
) -> None:
    from astrid.packs.h3_av.shared.stages import materialize_file_map, save_build_state

    source = tmp_path / "source.mkv"
    original_pcm = tmp_path / "original.wav"
    pcm_values = array("h", (((index * 97 + index // 97 * 31) % 60000) - 30000
                             for index in range(302400)))
    pcm_bytes = pcm_values.tobytes()
    with wave.open(str(original_pcm), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(48000)
        output.writeframes(pcm_bytes)
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=24:d=6.3",
        "-i", str(original_pcm),
        "-vf", "trim=end_frame=151,drawbox=x=0:y=0:w=64:h=64:color=lime:t=fill:enable='eq(n,103)',"
        "drawbox=x=0:y=0:w=64:h=64:color=red:t=fill:enable='eq(n,150)'",
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "ffv1", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", str(source),
    ], check=True, capture_output=True)

    video = subprocess.run([
        "ffmpeg", "-v", "error", "-i", str(source), "-map", "0:v:0", "-fps_mode", "passthrough",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ], check=True, capture_output=True).stdout
    audio = subprocess.run([
        "ffmpeg", "-v", "error", "-i", str(source), "-map", "0:a:0", "-ac", "1", "-ar", "48000",
        "-f", "s16le", "-",
    ], check=True, capture_output=True).stdout
    assert len(video) == 151 * 64 * 64 * 3
    assert len(audio) == 302400 * 2
    assert audio == pcm_bytes

    def frame_mean_rgb(data: bytes, index: int) -> tuple[float, float, float]:
        start = index * 64 * 64 * 3
        frame = data[start:start + 64 * 64 * 3]
        return tuple(sum(frame[channel::3]) / (64 * 64) for channel in range(3))

    media = [{"id": "source", "asset": "source", "role": "timeline", "modality": "video",
              "at": {"frame": 0}, "range": [-2, "end"]}]
    if retain_original_reference:
        media.append({"id": "tail", "asset": "source", "role": "reference", "modality": "audio",
                      "range": [-2, "end"]})
    document = {
        "version": 2, "prompt": "Conform the final two seconds.", "duration": 2,
        "output": {"size": [64, 64]},
        "media": media,
        "settings": {},
    }
    request = normalize_request(document)
    prepared = prepare_request(request, asset_map={"source": str(source)}, out_dir=tmp_path / "prepared")
    binding = prepared["occurrence_bindings"][0]
    assert binding["tracks"]["video"]["range"] == [103, 151]
    assert binding["tracks"]["audio"]["range"] == [206400, 302400]
    conform = prepared["source_conform"]
    assert [Fraction(value) for value in conform["source"]["range_seconds"]] == [
        Fraction(103, 24), Fraction(151, 24),
    ]
    assert [Fraction(value) for value in conform["source"]["audio_range_seconds"]] == [
        Fraction(43, 10), Fraction(63, 10),
    ]
    assert conform["output"]["frames"] == 48
    conformed_path = tmp_path / "prepared" / "conformed-source" / conform["output"]["file"]
    conformed_video = subprocess.run([
        "ffmpeg", "-v", "error", "-i", str(conformed_path), "-map", "0:v:0", "-fps_mode", "passthrough",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ], check=True, capture_output=True).stdout
    assert len(conformed_video) == 48 * 64 * 64 * 3
    first_rgb, last_rgb = frame_mean_rgb(conformed_video, 0), frame_mean_rgb(conformed_video, 47)
    assert first_rgb[1] > first_rgb[0] + 80 and first_rgb[1] > first_rgb[2] + 80
    assert last_rgb[0] > last_rgb[1] + 80 and last_rgb[0] > last_rgb[2] + 80
    if retain_original_reference:
        assert prepared["job"]["conditioning"][0]["streams"]["audio"]["range"] == [206400, 302400]

    selected_pcm = tmp_path / "selected.wav"
    selected_bytes = pcm_bytes[206400 * 2:302400 * 2]
    with wave.open(str(selected_pcm), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(48000)
        output.writeframes(selected_bytes)
    oracle = tmp_path / "oracle.m4a"
    subprocess.run([
        "ffmpeg", "-v", "error", "-i", str(selected_pcm), "-c:a", "aac", "-ar", "48000", str(oracle),
    ], check=True, capture_output=True)
    def decode_pcm(path: Path) -> bytes:
        return subprocess.run([
            "ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", "48000",
            "-f", "s16le", "-",
        ], check=True, capture_output=True).stdout

    prepared_pcm = decode_pcm(conformed_path)[:96000 * 2]
    oracle_pcm = decode_pcm(oracle)[:96000 * 2]
    assert len(prepared_pcm) == len(oracle_pcm) == 96000 * 2
    assert prepared_pcm == oracle_pcm

    prepared_source = next(row for row in prepared["assets"] if row["asset"] == "source")
    assert Path(prepared_source["path"]).read_bytes() == conformed_path.read_bytes()
    if retain_original_reference:
        original_alias = next(row for row in prepared["assets"] if row["asset"] == "h3-original:occurrence-1")
        assert Path(original_alias["path"]).read_bytes() == source.read_bytes()
    prepared["managed_source"] = {
        "digest": "sha256:" + conform["output"]["sha256"],
        "sha256": conform["output"]["sha256"],
    }
    parent = tmp_path / "controller"
    save_build_state(
        parent / "h3", request=request,
        document=document,
        preparation=prepared, source=prepared_source["path"], plan={},
    )
    handoff = _h3_remote_handoff({"job_dir": parent}, parent / "h3")
    assert handoff is not None
    asset_map = handoff["inputs"]["asset_map"]
    assert Path(asset_map["source"]).read_bytes() == conformed_path.read_bytes()
    if retain_original_reference:
        assert Path(asset_map["h3-original:occurrence-1"]).read_bytes() == source.read_bytes()
    else:
        assert not any(key.startswith("h3-original:") for key in asset_map)
    from astrid.packs.vibecomfy.local_job import _validate_h3_prepared_handoff
    _validate_h3_prepared_handoff(handoff["inputs"], {"source_video": asset_map["source"]})
    frozen_source = json.loads(Path(asset_map["__astrid_h3_prepared__"]).read_text(encoding="utf-8"))
    worker_request = normalize_request(json.loads(Path(handoff["inputs"]["request"]).read_text(encoding="utf-8")))
    materialized, _identities = materialize_file_map(worker_request, asset_map, tmp_path / "worker-assets")
    remote = prepare_request(
        worker_request, asset_map=materialized, out_dir=tmp_path / "remote",
        frozen_source=frozen_source,
    )
    assert remote["job"] == prepared["job"]
    assert remote["job_digest"] == prepared["job_digest"]
    assert json_times(remote["measurements"]) == json_times(prepared["measurements"])
    original_digest = conform["source"]["sha256"]
    assert json_times(remote["measurements"][original_digest]) == conform["source"]["original_measurement"]
    if retain_original_reference:
        assert remote["job"]["conditioning"][0]["streams"]["audio"]["range"] == [206400, 302400]
