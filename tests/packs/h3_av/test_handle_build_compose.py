"""A digest handle crosses H3 build and CPU composition with source lineage intact."""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from astrid.sdk.generation import GenerationFacade


def _source_markers_and_pulse(path: Path) -> None:
    """Write 96 independently marked video frames and a known middle-range audio pulse."""
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i",
         "nullsrc=s=1024x576:r=24:d=4,format=yuv444p,geq=lum='20+2*N':cb=128:cr=128",
         "-f", "lavfi", "-i",
         "aevalsrc=0.15*sin(2*PI*440*t)+0.6*sin(2*PI*880*t)*between(t\\,1.5\\,1.75):s=48000:d=4",
         "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-preset", "ultrafast",
         "-crf", "0", "-pix_fmt", "yuv444p", "-c:a", "aac", "-ar", "48000", str(path)],
        check=True, capture_output=True, text=True, timeout=60,
    )


def _generated(path: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         "color=c=white:s=1024x576:r=24:d=2", "-frames:v", "48", "-c:v", "ffv1",
         "-pix_fmt", "yuv444p", str(path)],
        check=True, capture_output=True, text=True, timeout=60,
    )


def _gray_markers(path: Path) -> np.ndarray:
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-map", "0:v:0",
         "-vsync", "0", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        check=True, capture_output=True, timeout=30,
    )
    frame_size = 1024 * 576
    assert len(result.stdout) % frame_size == 0
    return np.frombuffer(result.stdout, dtype=np.uint8).reshape(-1, 576, 1024)


def _pulse_peak(path: Path, start: float) -> float:
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-map", "0:a:0",
         "-ac", "1", "-ar", "48000", "-f", "f32le", "-"],
        check=True, capture_output=True, timeout=30,
    )
    samples = np.frombuffer(result.stdout, dtype=np.float32)
    window = samples[round(start * 48000):round(start * 48000) + 4800]
    assert len(window) == 4800
    spectrum = np.abs(np.fft.rfft(window * np.hanning(len(window))))
    frequencies = np.fft.rfftfreq(len(window), d=1 / 48000)
    band = (frequencies >= 300) & (frequencies <= 1200)
    return float(frequencies[band][np.argmax(spectrum[band])])


class _ProjectMedia:
    def __init__(self, digest: str, source: Path):
        self.digest = digest
        self.source = source
        self.opened: list[Path] = []

    def show(self, project: str, digest: str):
        assert project == "h3-handle-project"
        if digest != self.digest:
            return SimpleNamespace(ok=False, error=SimpleNamespace(message="not found"))
        return SimpleNamespace(ok=True, data={
            "digest": digest, "filename": "markers.mp4", "media_type": "video/mp4",
            "size": self.source.stat().st_size,
        })

    def open(self, project: str, digest: str, **kwargs):
        assert project == "h3-handle-project" and digest == self.digest
        root = Path(kwargs["cache_root"])
        root.mkdir(parents=True)
        path = root / "markers.mp4"
        path.write_bytes(self.source.read_bytes())
        self.opened.append(path)
        return SimpleNamespace(ok=True, data={"local_path": str(path)})


def test_h3_digest_handle_reaches_real_build_state_and_composition(tmp_path: Path, monkeypatch) -> None:
    from astrid.core.generation import entries
    from astrid.core.generation.local_job import _admit_local_build

    source = tmp_path / "source-markers.mp4"
    _source_markers_and_pulse(source)
    source_bytes = source.read_bytes()
    digest = "sha256:" + hashlib.sha256(source_bytes).hexdigest()
    client = SimpleNamespace(media=_ProjectMedia(digest, source))
    request_document = {
        "version": 2,
        "prompt": "Keep the source outside the short generated interval.",
        "duration": 2,
        "media": [{"asset": digest, "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0.5, 2.5],
                   "edit": [{"stream": "video", "during": [0.25, 0.5],
                             "mask": {"full_frame": True}}]}],
        "settings": {},
    }
    request_path = tmp_path / "request.json"
    request_path.write_text(json.dumps(request_document), encoding="utf-8")
    generated = tmp_path / "generated-video-only.mkv"
    _generated(generated)

    from astrid.sdk import generation
    monkeypatch.setattr(generation, "_resolve_invoke_destination",
                        lambda **_kwargs: (None, "h3-handle-project"))
    admission: dict = {}
    job_dir = tmp_path / "actual-h3-job"

    def build_and_finish(self, **kwargs):
        inputs = kwargs["inputs"]
        assert set(inputs["asset_map"]) == {digest}
        materialized = Path(inputs["asset_map"][digest])
        assert materialized.is_file() and materialized.read_bytes() == source_bytes
        admission["materialized_path"] = materialized
        admission["project"] = kwargs["project"]
        admission["context"] = kwargs["idempotency_context"]

        import astrid.packs.vibecomfy.extensions  # noqa: F401
        entry = entries.find_entry("h3")
        hooks = entries.entry_hooks(entry)
        assert set(hooks) == {"build", "after_outputs"}
        job = {**entries.entry_job(entry, inputs, job_dir, hooks=hooks),
               "manifest": {"models": [], "extra": {"nodes": []}}}
        engine = entries.engine_table()["comfyui"]
        built = entries.build_entry(entry, inputs, job_dir)
        state_path = job_dir / "h3" / "build-state.json"
        assert built is not None and built["workflow"] is not None
        assert state_path.is_file()
        state = json.loads(state_path.read_text(encoding="utf-8"))
        prepared_source = Path(state["source"])
        assert prepared_source.is_file()
        conform = state["preparation"]["source_conform"]
        assert conform["source"]["sha256"] == digest[7:]
        assert conform["source"]["range_seconds"] == ["1/2", "5/2"]
        assert built["bindings"]["source_video"]
        graph_source = Path(built["assets"]["source_video"])
        assert graph_source.is_file()
        assert hashlib.sha256(graph_source.read_bytes()).hexdigest() == conform["output"]["sha256"]
        admission["build_state"] = state

        job["execution_context"] = _admit_local_build(
            built["transport"].build_commitment,
            task="h3-handle-task", attempt="h3-handle-attempt",
        )
        finished = engine.finish(job, [str(generated)])
        assert finished and Path(finished[0]).is_file()
        verify_path = job_dir / "h3" / "verify.json"
        assert verify_path.is_file()
        admission["verification"] = json.loads(verify_path.read_text(encoding="utf-8"))
        admission["candidate"] = Path(finished[0])
        return finished

    monkeypatch.setattr(GenerationFacade, "_generate_on_target_impl", build_and_finish)
    request_inputs = {"request": str(request_path)}
    assert "asset_map" not in request_inputs
    result = GenerationFacade()._generate_on_target(
        model="h3", inputs=request_inputs, client=client,
        project="caller-project", out=None, project_root=None, idempotency_context={},
    )
    assert "asset_map" not in request_inputs

    assert result and Path(result[0]) == admission["candidate"]
    assert admission["project"] == "h3-handle-project"
    assert admission["context"]["media_handles"] == [
        {"port": "request.asset", "handle": digest, "digest": digest},
    ]
    assert not admission["materialized_path"].exists()  # adapter-owned temp materialization was released
    verification = admission["verification"]
    assert verification["preservation"]["status"] == "protected_sample_evidence"

    original = _gray_markers(source)
    candidate = _gray_markers(admission["candidate"])
    marker = lambda frames, index: float(frames[index, 280:296, 500:524].mean())
    source_marker_values = [round(marker(original, index)) for index in range(len(original))]
    assert len(set(source_marker_values)) == 96  # one independently decodable marker per source frame
    assert len(candidate) == 48
    for output_frame, source_frame in ((0, 12), (24, 36)):
        assert abs(marker(candidate, output_frame) - marker(original, source_frame)) <= 8
    assert marker(candidate, 8) > 225  # only [0.25, 0.5] came from the generated candidate

    # The 880Hz source pulse at original [1.5, 1.75]s becomes [1.0, 1.25]s
    # after selecting [0.5, 2.5]s; check both its new and preserved locations.
    assert abs(_pulse_peak(admission["candidate"], 1.08) - 880) <= 15
    assert abs(_pulse_peak(admission["candidate"], 0.55) - 440) <= 15


def _bridge_media_fixture(path: Path, frames: int, marker: int, *, audio=True, missing_samples=0):
    """Every RGB frame and stereo sample has a distinct, reproducible mark."""
    import wave

    pixel = np.arange(frames * 32 * 64 * 3, dtype=np.int64).reshape(frames, 32, 64, 3)
    pixels = ((pixel + np.arange(frames)[:, None, None, None] * 19 + marker * 31) % 251).astype(np.uint8)
    raw = path.with_suffix(".rgb")
    raw.write_bytes(pixels.tobytes())
    count = frames * 2000 - missing_samples
    index = np.arange(count, dtype=np.int64)
    pcm = np.stack(((index * (2 * marker + 1) + marker * 83) % 60001 - 30000,
                    (index * (2 * marker + 3) + marker * 179) % 60003 - 30001), axis=1).astype("<i2").tobytes()
    wav = path.with_suffix(".wav")
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(48000)
        handle.writeframes(pcm)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pixel_format", "rgb24",
        "-video_size", "64x32", "-framerate", "24", "-i", str(raw),
        *(["-i", str(wav)] if audio else []), "-map", "0:v:0", *(["-map", "1:a:0"] if audio else []),
        "-c:v", "ffv1", "-level", "3", "-pix_fmt", "gbrp", *(["-c:a", "pcm_s16le"] if audio else []), str(path)],
        check=True, capture_output=True, timeout=30)
    return pixels.tobytes(), pcm


def _bridge_pinned_assembler():
    """Execute exact pinned pure method bodies; never import ComfyUI/torch."""
    import ast
    import logging
    import math
    from fractions import Fraction

    digests = {"utilities": "260f52321ed07a1d90ae7c36d4e7e0f3d62eefc051b39e34f0b4cbc14a8dcdf9",
               "extension": "787910aaf84e4b9a3dc9837ebc1cb47c7068b58098d9275b2771c1b10a532b15",
               "timing": "01f9f2f91c8a22f7a183d1605789a118448d78efe0e778d8957e4b5538292094"}
    trees = {}
    for name, digest in digests.items():
        source = (Path(__file__).parent / f"fixtures/h3_bridge_{name}_361624f.py.txt").read_bytes()
        assert hashlib.sha256(source).hexdigest() == digest
        trees[name] = ast.parse(source)

    class Array(np.ndarray):
        def to(self, *args, **kwargs):
            return self

    # These witnesses use exact joint AV boundaries and matching rates. A
    # resampling or padding attempt must not be hidden by an array substitute.
    def forbidden(*args, **kwargs):
        raise AssertionError("this exact bridge witness must not resample or pad")

    torch = SimpleNamespace(cat=lambda values, dim: np.concatenate(values, axis=dim).view(Array),
                            nn=SimpleNamespace(functional=SimpleNamespace(pad=forbidden, interpolate=forbidden)))
    scope = {"torch": torch, "torchaudio": None, "Fraction": Fraction, "FPS": 24,
             "_LOG": logging.getLogger(__name__), "math": math}
    names = {"sample_boundary_from_frames", "_bridge_timing", "_stereo_first_batch",
             "_resample_waveform", "_fit_waveform", "_conform_waveform_length", "_canonical_audio"}
    functions = [item for tree in trees.values() for item in tree.body
                 if isinstance(item, ast.FunctionDef) and item.name in names]
    exec(compile(ast.Module(body=functions, type_ignores=[]), "pinned_bridge_functions", "exec"), scope)
    scope["ext"] = SimpleNamespace(**scope)
    scope["boundary"] = scope["sample_boundary_from_frames"]
    cls = next(item for item in trees["utilities"].body if isinstance(item, ast.ClassDef) and item.name == "MiniMaxH3AssembleBridgeAudio")
    method = next(item for item in cls.body if isinstance(item, ast.FunctionDef) and item.name == "assemble")
    # Bind the module dependencies above instead of importing model packages.
    method.body = [item for item in method.body if not isinstance(item, (ast.Import, ast.ImportFrom))]
    exec(compile(ast.Module(body=[method], type_ignores=[]), "pinned_bridge_assemble", "exec"), scope)
    return scope["assemble"], Array


def test_bridge_pinned_audio_assembler_matches_complete_owner_video_counts():
    assemble, Array = _bridge_pinned_assembler()
    for left, gap, right in ((39, 63, 39), (39, 12, 39), (120, 63, 90)):
        raw = 78 + gap
        left_wave = (np.arange(left * 2000 * 2, dtype=np.float32) + 1).reshape(1, 2, -1).view(Array)
        right_wave = (np.arange(right * 2000 * 2, dtype=np.float32) + 600000).reshape(1, 2, -1).view(Array)
        generated = (np.arange(raw * 2000 * 2, dtype=np.float32) + 1200000).reshape(1, 2, -1).view(Array)
        audio = lambda wave: {"waveform": wave, "sample_rate": 48000}
        result = assemble(None, audio(generated), audio(left_wave), audio(right_wave),
                          np.zeros((left, 1, 1, 3)), np.zeros((right, 1, 1, 3)), raw, 39)[0]
        expected = np.concatenate((left_wave, generated[..., 78000:(39 + gap) * 2000], right_wave), axis=-1)
        assert result["sample_rate"] == 48000
        assert result["waveform"].shape == (1, 2, (left + gap + right) * 2000)
        np.testing.assert_array_equal(result["waveform"], expected)
        # Full120/90 inputs intentionally produce273 here; the graph's picture
        # chain is independently required to produce the same complete timeline.
        assert left + gap + right == (273 if left == 120 else raw)


def test_bridge_pinned_audio_assembler_refuses_wrong_raw_decoder_clock():
    import pytest

    assemble, Array = _bridge_pinned_assembler()
    audio = lambda count: {"waveform": np.zeros((1, 2, count), dtype=np.float32).view(Array), "sample_rate": 48000}
    for count in (282000 - 3, 282000 + 3, 0):
        with pytest.raises(ValueError, match="decoded audio length differs"):
            assemble(None, audio(count), audio(78000), audio(78000), np.zeros((39, 1, 1, 3)),
                     np.zeros((39, 1, 1, 3)), 141, 39)


class _BridgeProjectMedia:
    def __init__(self, sources):
        self.sources = sources
        self.opened = []

    def show(self, project, digest):
        assert project == "h3-handle-project"
        source = self.sources[digest]
        return SimpleNamespace(ok=True, data={"digest": digest, "filename": source.name,
            "media_type": "video/x-matroska", "size": source.stat().st_size})

    def open(self, project, digest, **kwargs):
        assert project == "h3-handle-project"
        root = Path(kwargs["cache_root"])
        root.mkdir(parents=True, exist_ok=True)
        path = root / (digest[7:] + ".mkv")
        path.write_bytes(self.sources[digest].read_bytes())
        self.opened.append(path)
        return SimpleNamespace(ok=True, data={"local_path": str(path)})


@pytest.mark.parametrize("repeated", [False, True])
def test_bridge_digest_handles_reach_public_build_and_exact_av_finish(tmp_path, monkeypatch, repeated):
    from astrid.core.generation import entries
    from astrid.core.generation.local_job import _admit_local_build
    from astrid.packs.h3_av.shared.compose import _decode_exact_pcm, _decoded_rgb
    from astrid.sdk import generation
    from tests.packs.h3_av.test_native_v2_contract import _bridge_prepared_fixture
    from vibecomfy.cli_loader import load_workflow_any

    offsets = (17, 157 if repeated else 29)
    _, source_a, source_b, raw, files = _bridge_prepared_fixture(
        tmp_path, left=120, right=90, gap=63, offsets=offsets, repeated=repeated)
    digests = {name: "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()
               for name, path in files.items()}
    sources = {digests[name]: Path(path) for name, path in files.items()}
    for item in raw["media"]:
        item["asset"] = digests[item["asset"]]
    request_path = tmp_path / "bridge-request.json"
    request_path.write_text(json.dumps(raw))
    media = _BridgeProjectMedia(sources)
    generated = tmp_path / "generated.mkv"
    _, generated_pcm = _bridge_media_fixture(generated, 273, 101)
    job_dir = tmp_path / "public-bridge-job"
    observed = {}
    monkeypatch.setattr(generation, "_resolve_invoke_destination", lambda **kwargs: (None, "h3-handle-project"))

    def build_and_finish(self, **kwargs):
        inputs = kwargs["inputs"]
        assert set(inputs["asset_map"]) == set(sources)
        for digest, path in inputs["asset_map"].items():
            assert Path(path).read_bytes() == sources[digest].read_bytes()
        observed["handles"] = kwargs["idempotency_context"]["media_handles"]
        import astrid.packs.vibecomfy.extensions  # noqa: F401
        entry = entries.find_entry("h3")
        hooks = entries.entry_hooks(entry)
        job = {**entries.entry_job(entry, inputs, job_dir, hooks=hooks),
               "manifest": {"models": [], "extra": {"nodes": []}}}
        built = entries.build_entry(entry, inputs, job_dir)
        state = json.loads((job_dir / "h3/build-state.json").read_text())
        assert state["source"] is None
        owners = state["preparation"]["occurrence_bindings"]
        assert len(owners) == 2 and len({row["occurrence"] for row in owners}) == 2
        assert [row["prepared_sha256"] for row in owners] == [digests["a"][7:], digests["a" if repeated else "b"][7:]]
        for index, source in enumerate((source_a, source_b)):
            assert Path(built["assets"][f"bridge_source_{index}"]).read_bytes() == source.read_bytes()
        compiled = json.loads((job_dir / "h3/retained-compilation/compilation.json").read_text())
        api = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile(
            "api", run_inputs=compiled["workflow_inputs"])
        assert api["target"]["inputs"]["length"] == 141
        assert api["bridge_context"]["class_type"] == "MiniMaxH3MaskedAVBridge"
        assert api["bridge_assemble_audio"]["class_type"] == "MiniMaxH3AssembleBridgeAudio"
        assert compiled["capabilities"]["bridge_context"]["delivered_frames"] == 273
        job["execution_context"] = _admit_local_build(
            built["transport"].build_commitment,
            task="h3-bridge-task", attempt="h3-bridge-attempt",
        )
        finished = entries.engine_table()["comfyui"].finish(job, [str(generated)])
        observed["verification"] = json.loads((job_dir / "h3/verify.json").read_text())
        return finished

    monkeypatch.setattr(GenerationFacade, "_generate_on_target_impl", build_and_finish)
    request_inputs = {"request": str(request_path)}
    result = GenerationFacade()._generate_on_target(model="h3", inputs=request_inputs,
        client=SimpleNamespace(media=media), project="caller-project", out=None,
        project_root=None, idempotency_context={})
    assert request_inputs == {"request": str(request_path)}
    assert {row["digest"] for row in observed["handles"]} == set(sources)
    assert media.opened and all(not path.exists() for path in media.opened)
    assert len(result) == 1
    candidate = Path(result[0])
    rgb = lambda path, first, count: b"".join(_decoded_rgb(path, first=first, count=count, width=64, height=32))
    assert rgb(candidate, 0, 273) == (rgb(source_a, offsets[0], 120)
        + rgb(generated, 120, 63) + rgb(source_b, offsets[1], 90))
    pcm_a, channels_a = _decode_exact_pcm(source_a)
    pcm_b, channels_b = _decode_exact_pcm(source_b)
    pcm, channels = _decode_exact_pcm(candidate)
    assert channels_a == channels_b == channels == 2
    stride = 8000
    assert len(pcm) == 273 * stride
    assert pcm == (pcm_a[offsets[0] * stride:(offsets[0] + 120) * stride]
        + generated_pcm[120 * stride:183 * stride]
        + pcm_b[offsets[1] * stride:(offsets[1] + 90) * stride])
    assert observed["verification"]["preservation"]["exact_delivery"]["status"] == "byte_identical"


def test_native_insert_digest_handle_reaches_build_and_exact_av_delivery(tmp_path, monkeypatch):
    from astrid.core.generation import entries
    from astrid.core.generation.local_job import _admit_local_build
    from astrid.sdk import generation
    from astrid.packs.h3_av.shared.compose import _decoded_rgb, _decode_exact_pcm
    from tests.packs.h3_av.test_native_v2_contract import _native_insert_exact_av

    source, generated = tmp_path / "source.mkv", tmp_path / "generated.mkv"
    source_pcm = _native_insert_exact_av(source, frames=120, marker=23)
    generated_pcm = _native_insert_exact_av(generated, frames=141, marker=149)
    source_bytes = source.read_bytes()
    digest = "sha256:" + hashlib.sha256(source_bytes).hexdigest()
    client = SimpleNamespace(media=_ProjectMedia(digest, source))
    request_path = tmp_path / "insert.json"
    request_path.write_text(json.dumps({"version": 2, "prompt": "Insert this clip between generated time.",
        "duration": "141/24", "output": {"size": [64, 32]}, "media": [
            {"id": "insert", "asset": digest, "role": "timeline", "modality": "video",
             "at": {"frame": 51}, "range": [{"frame": 7}, {"frame": 46}]}]}))
    job_dir = tmp_path / "insert-job"
    admission = {}
    monkeypatch.setattr(generation, "_resolve_invoke_destination", lambda **_kwargs: (None, "h3-handle-project"))

    def build_and_finish(self, **kwargs):
        inputs = kwargs["inputs"]
        assert set(inputs["asset_map"]) == {digest}
        materialized = Path(inputs["asset_map"][digest])
        assert materialized.read_bytes() == source_bytes
        admission.update(materialized=materialized, context=kwargs["idempotency_context"])
        import astrid.packs.vibecomfy.extensions  # noqa: F401
        entry = entries.find_entry("h3")
        hooks = entries.entry_hooks(entry)
        job = {**entries.entry_job(entry, inputs, job_dir, hooks=hooks),
               "manifest": {"models": [], "extra": {"nodes": []}}}
        built = entries.build_entry(entry, inputs, job_dir)
        assert built is not None and built["workflow"] is not None
        state = json.loads((job_dir / "h3" / "build-state.json").read_text())
        assert state["preparation"]["source_conform"]["source"]["sha256"] == digest[7:]
        assert state["preparation"]["source_conform"]["source"]["range_seconds"] == ["7/24", "23/12"]
        owners = state["preparation"]["job"]["placed"]
        assert next(row for row in owners if row["stream"] == "video")["interval"] == [51, 90]
        assert next(row for row in owners if row["stream"] == "audio")["interval"] == [102000, 180000]
        assert built["bindings"]["source_video"]
        admission["prepared_source"] = Path(built["assets"]["source_video"])
        assert admission["prepared_source"].is_file()
        engine = entries.engine_table()["comfyui"]
        job["execution_context"] = _admit_local_build(
            built["transport"].build_commitment,
            task="h3-insert-task", attempt="h3-insert-attempt",
        )
        finished = engine.finish(job, [str(generated)])
        assert finished and Path(finished[0]).is_file()
        admission["verification"] = json.loads((job_dir / "h3" / "verify.json").read_text())
        admission["candidate"] = Path(finished[0])
        return finished

    monkeypatch.setattr(GenerationFacade, "_generate_on_target_impl", build_and_finish)
    request_inputs = {"request": str(request_path)}
    result = GenerationFacade()._generate_on_target(model="h3", inputs=request_inputs, client=client,
        project="caller-project", out=None, project_root=None, idempotency_context={})
    assert "asset_map" not in request_inputs
    assert result and Path(result[0]) == admission["candidate"]
    assert not admission["materialized"].exists()
    assert admission["context"]["media_handles"] == [{"port": "request.asset", "handle": digest, "digest": digest}]
    assert admission["verification"]["preservation"]["exact_delivery"]["status"] == "byte_identical"
    rgb = lambda path, first, count: b"".join(_decoded_rgb(path, first=first, count=count, width=64, height=32))
    candidate = admission["candidate"]
    assert rgb(admission["prepared_source"], 0, 39) == rgb(source, 7, 39)
    assert rgb(candidate, 51, 39) == rgb(admission["prepared_source"], 0, 39)
    assert rgb(candidate, 0, 51) == rgb(generated, 0, 51)
    assert rgb(candidate, 90, 51) == rgb(generated, 90, 51)
    delivered, channels = _decode_exact_pcm(candidate)
    prepared_pcm, prepared_channels = _decode_exact_pcm(admission["prepared_source"])
    assert channels == prepared_channels == 2 and len(delivered) == 141 * 2000 * 4
    assert delivered[51 * 2000 * 4:90 * 2000 * 4] == prepared_pcm
    assert prepared_pcm == source_pcm[7 * 2000 * 4:46 * 2000 * 4]
    assert delivered[:51 * 2000 * 4] == generated_pcm[:51 * 2000 * 4]
    assert delivered[90 * 2000 * 4:] == generated_pcm[90 * 2000 * 4:]


@pytest.mark.parametrize("hold", ["chunk", "frame"])
def test_cc8_digest_stills_reach_actual_build_finish_and_exact_av(tmp_path, monkeypatch, hold):
    from PIL import Image

    from astrid.core.generation import entries
    from astrid.core.generation.local_job import _admit_local_build
    from astrid.packs.h3_av.shared.compose import _decode_exact_pcm, _decoded_rgb
    from tests.packs.h3_av.test_native_masked_edit import _cc8_public_media

    assets, pixels, generated, standin, pcm = _cc8_public_media(tmp_path, 73)
    # Exercise an explicitly sealed size conform in the real retained custody.
    small = Path(assets["image-1"])
    with Image.open(small) as image:
        reduced = image.resize((32, 32), Image.Resampling.LANCZOS)
    reduced.save(small)
    pixels[1] = reduced.resize((64, 64), Image.Resampling.LANCZOS).tobytes()
    by_digest = {"sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest(): Path(path)
                 for path in assets.values()}
    digests = list(by_digest)

    class ProjectStills:
        opened = []

        def show(self, project, digest):
            assert project == "h3-stills-project" and digest in by_digest
            path = by_digest[digest]
            return SimpleNamespace(ok=True, data={"digest": digest, "filename": path.name,
                "media_type": "image/png", "size": path.stat().st_size})

        def open(self, project, digest, **kwargs):
            assert project == "h3-stills-project" and digest in by_digest
            root = Path(kwargs["cache_root"])
            root.mkdir(parents=True, exist_ok=True)
            path = root / by_digest[digest].name
            path.write_bytes(by_digest[digest].read_bytes())
            self.opened.append(path)
            return SimpleNamespace(ok=True, data={"local_path": str(path)})

    media = ProjectStills()
    request = {"version": 2, "duration": "63/24", "prompt": "Animate between exact endpoint images.",
               "output": {"size": [64, 64]}, "settings": {}, "media": [
                   {"id": "first", "asset": digests[0], "role": "timeline", "modality": "image", "at": 0},
                   {"id": "last", "asset": digests[1], "role": "timeline", "modality": "image", "at": {"frame": -1}, "hold": hold}]}
    request_path = tmp_path / "request.json"
    request_path.write_text(json.dumps(request))
    from astrid.sdk import generation
    monkeypatch.setattr(generation, "_resolve_invoke_destination", lambda **kwargs: (None, "h3-stills-project"))
    captured = {}
    job_dir = tmp_path / "actual-still-job"

    def build_and_finish(self, **kwargs):
        import astrid.packs.vibecomfy.extensions  # noqa: F401

        inputs = kwargs["inputs"]
        assert set(inputs["asset_map"]) == set(digests)
        assert all(Path(inputs["asset_map"][digest]).read_bytes() == path.read_bytes()
                   for digest, path in by_digest.items())
        captured["context"] = kwargs["idempotency_context"]
        entry = entries.find_entry("h3")
        hooks = entries.entry_hooks(entry)
        job = {**entries.entry_job(entry, inputs, job_dir, hooks=hooks),
               "manifest": {"models": [], "extra": {"nodes": []}}}
        built = entries.build_entry(entry, inputs, job_dir)
        assert built["workflow"] is not None
        state = json.loads((job_dir / "h3" / "build-state.json").read_text())
        assert Path(state["source"]).is_file()
        assert state["preparation"]["job"]["placed"][1]["still"]["requested_frame"] == 62
        assert state["preparation"]["occurrence_bindings"][1]["conform_transform"] == "resize_lanczos"
        assert state["preparation"]["occurrence_bindings"][1]["sha256"] == digests[1][7:]
        engine = entries.engine_table()["comfyui"]
        job["execution_context"] = _admit_local_build(
            built["transport"].build_commitment,
            task="h3-stills-task", attempt="h3-stills-attempt",
        )
        finished = engine.finish(job, [str(generated)])
        assert finished and Path(finished[0]).is_file()
        captured["candidate"] = Path(finished[0])
        captured["verification"] = json.loads((job_dir / "h3" / "verify.json").read_text())
        return finished

    monkeypatch.setattr(GenerationFacade, "_generate_on_target_impl", build_and_finish)
    inputs = {"request": str(request_path)}
    result = GenerationFacade()._generate_on_target(model="h3", inputs=inputs,
        client=SimpleNamespace(media=media), project="caller-project", out=None,
        project_root=None, idempotency_context={})
    assert "asset_map" not in inputs
    assert result and Path(result[0]) == captured["candidate"]
    assert {row["digest"] for row in captured["context"]["media_handles"]} == set(digests)
    assert media.opened and all(not path.exists() for path in media.opened)
    assert captured["verification"]["preservation"]["status"] == "protected_sample_evidence"
    actual = list(_decoded_rgb(captured["candidate"], first=0, count=63, width=64, height=64))
    last_start = 60 if hold == "chunk" else 62
    for frame, picture in enumerate(actual):
        expected = pixels[0] if frame == 0 else pixels[1] if frame >= last_start else standin[frame]
        assert picture == expected, frame
    delivered, channels = _decode_exact_pcm(captured["candidate"])
    assert channels == 2 and delivered == pcm[:63 * 2000 * 4]
