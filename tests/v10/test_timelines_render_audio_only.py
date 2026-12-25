"""``astrid timelines render --audio-only``: a Chromium-free lossless audio bounce.

An agent checking an edit can ask for the timeline's mix alone — whole timeline or
one ``--range`` window — as a small lossless file, without launching
Chromium/Remotion (astrid-dev #5332 + #1392). This pins the three declarations
that make that possible: the render verb exposes ``--audio-only``, the rendering
pack's ``render`` action declares the matching input, and the rendering service
statically accepts the lossless ``audio/wav``/``audio/flac`` output profiles
``rendering.ffmpeg`` declares.

The declarations alone render nothing. The rest of this file runs the real path:
the flag reaches ``rendering.render``, and the action bounces a known mix with
real ffmpeg — whole and ranged, WAV and FLAC — launching no browser and
mutating no timeline.
"""

from __future__ import annotations

import argparse
import array
import contextlib
import hashlib
import json
import math
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple
from unittest import mock

import pytest
import yaml

from astrid.core.cli.domain_product import run_product_family
from astrid.core.rendering.service import RenderService, _declares_output_container
from astrid.core.rendering.storage import managed_render_window
from astrid.packs.rendering.actions.render import run as render_run
from astrid.sdk.results import InvocationResult

ROOT = Path(__file__).resolve().parents[2]
RENDERER_YAML = (
    ROOT / "astrid/packs/rendering/rendering/renderers/ffmpeg/renderer.yaml"
)
PACK_YAML = ROOT / "astrid/packs/rendering/pack.yaml"


class _StubClient:
    """The render parser binds a client name; nothing is executed here."""


def _render_subparser() -> argparse.ArgumentParser:
    from astrid.packs.timeline.cli import build_parser

    parser = build_parser(_StubClient())
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices["render"]
    raise AssertionError("timelines parser has no render verb")


def _render_action() -> dict[str, Any]:
    return yaml.safe_load(PACK_YAML.read_text(encoding="utf-8"))["actions"]["render"]


def test_the_render_exposes_an_audio_only_bounce() -> None:
    render = _render_subparser()
    flags = {option for action in render._actions for option in action.option_strings}
    assert "--audio-only" in flags

    parsed = render.parse_args(["--audio-only"])
    assert parsed.audio_only is True
    # Omitted is "not requested", never a silent default.
    assert render.parse_args([]).audio_only in (None, False)

    action = _render_action()
    assert "audio_only" in {row["name"] for row in action["inputs"]}
    assert {
        "input": "audio_only",
        "flag": "--audio-only",
        "optional": True,
    } in action["invocation"]["command"]["input_args"]


def test_the_service_statically_supports_the_declared_audio_containers() -> None:
    profiles = yaml.safe_load(RENDERER_YAML.read_text(encoding="utf-8"))["capabilities"][
        "output_profiles"
    ]
    # The lossless audio containers match the declared MIME profiles.
    assert _declares_output_container(profiles, "wav") is True
    assert _declares_output_container(profiles, "flac") is True
    # The picture profile and the bare-container form still match.
    assert _declares_output_container(profiles, "mp4") is True
    # An undeclared container is still refused.
    assert _declares_output_container(profiles, "mkv") is False


# --- behaviour: the flag reaches the action, and the action bounces the mix ----

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg/ffprobe not installed"
)

W, H, FPS, SECONDS, RATE = 640, 360, 30, 4.0, 48000
BED_HZ, CUE_HZ = 440.0, 880.0
SOURCE, BED_GAIN = 0.5, 0.5 * 0.4  # each source's peak amplitude; the bed track's volume times its clip's
CUE_AT = 2.0  # the second of the timeline the cue starts at

# What a caller copies from ``timelines render --help`` to name the FLAC bounce.
FLAC_PROFILE = {
    "width": W, "height": H, "fps_rational": [FPS, 1], "time_base": [1, 90000],
    "container": "flac", "video_codec": "h264", "video_profile": None, "video_level": None,
    "pixel_format": "yuv420p", "audio_codec": "flac", "audio_sample_rate": 48000,
    "audio_channel_layout": "stereo", "duration_tolerance": 1,
}


class _RecordingClient:
    """Answers the one SDK call ``timelines render`` makes and records it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def invoke_result(self, capability_id: str, **kwargs: Any) -> InvocationResult:
        self.calls.append((capability_id, kwargs))
        return InvocationResult(
            capability_id=capability_id,
            capability_type="executor",
            native_kind="executor",
            ok=True,
            run_id="01RUN",
            kernel_run_id="R-1",
            kernel_task_id="T-1",
            kernel_attempt_id="A-1",
            manifest_path="/tmp/manifest.json",
            outputs={"artifacts": ["/tmp/manifest.json"]},
        )


def test_the_flag_reaches_the_render_action_inputs() -> None:
    client = _RecordingClient()

    rc = run_product_family(
        "timelines",
        ["render", "--project", "demo", "main", "--audio-only", "--range", "1", "3", "--json"],
        client=client,
    )

    assert rc == 0
    assert [call[0] for call in client.calls] == ["rendering.render"]
    assert client.calls[0][1]["inputs"] == {"timeline_ref": "main", "audio_only": True, "range": ["1", "3"]}


def test_a_render_without_the_flag_still_requests_a_video() -> None:
    client = _RecordingClient()

    assert run_product_family("timelines", ["render", "--project", "demo", "main", "--json"], client=client) == 0

    assert client.calls[0][1]["inputs"] == {"timeline_ref": "main"}


def test_a_clip_copy_cannot_be_audio_only() -> None:
    """A clip copy is picture; pairing it with the bounce flag is refused, never rendered as video."""
    client = _RecordingClient()

    rc = run_product_family("timelines", ["render", "main", "--clip", "c1", "--audio-only"], client=client)

    assert rc != 0
    assert client.calls == []


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True)


def _mix(root: Path) -> tuple[Path, Path, dict[str, Any], dict[str, Any]]:
    """A 4 s timeline whose mix is known: a gained 440 Hz bed throughout and an 880 Hz cue from 2 s.

    Every source is a stereo sine of peak ``SOURCE`` in each channel. The bed
    track's volume (0.5) times its clip's (0.4) is the bed's gain in the mix.
    """
    (root / "outputs").mkdir()
    _ffmpeg(
        "-f", "lavfi", "-i", f"testsrc2=size={W}x{H}:rate={FPS}:duration={SECONDS}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(root / "video.mp4"),
    )
    for name, frequency, seconds in (("bed.wav", BED_HZ, SECONDS), ("cue.wav", CUE_HZ, CUE_AT)):
        # Two authored channels, not an upmix: FFmpeg scales a mono-to-stereo upmix by 1/sqrt(2).
        sine = f"{SOURCE:g}*sin(2*PI*{frequency:g}*t)"
        _ffmpeg(
            "-f", "lavfi", "-i", f"aevalsrc={sine}|{sine}:s={RATE}:d={seconds:g},aformat=channel_layouts=stereo",
            "-c:a", "pcm_s16le", str(root / name),
        )
    timeline = {
        "theme": "banodoco-default",
        "theme_overrides": {"visual": {"canvas": {"width": W, "height": H, "fps": FPS}}},
        "tracks": [
            {"id": "v", "kind": "visual", "label": "Picture"},
            {"id": "bed", "kind": "audio", "label": "Bed", "volume": 0.5},
            {"id": "cue", "kind": "audio", "label": "Cue", "volume": 1.0},
        ],
        "clips": [
            {"id": "picture", "at": 0, "track": "v", "clipType": "media", "asset": "video", "from": 0, "to": SECONDS, "speed": 1, "volume": 0},
            {"id": "bed", "at": 0, "track": "bed", "clipType": "media", "asset": "bed", "from": 0, "to": SECONDS, "speed": 1, "volume": 0.4},
            {"id": "cue", "at": CUE_AT, "track": "cue", "clipType": "media", "asset": "cue", "from": 0, "to": CUE_AT, "speed": 1, "volume": 1.0},
        ],
    }
    registry = {"assets": {
        "video": {"file": "video.mp4", "type": "video/mp4", "duration": SECONDS, "resolution": f"{W}x{H}", "fps": FPS},
        "bed": {"file": "bed.wav", "type": "audio/wav", "duration": SECONDS},
        "cue": {"file": "cue.wav", "type": "audio/wav", "duration": CUE_AT},
    }}
    (root / "timeline.json").write_text(json.dumps(timeline), encoding="utf-8")
    (root / "assets.json").write_text(json.dumps(registry), encoding="utf-8")
    return root / "timeline.json", root / "assets.json", timeline, registry


def _digests(root: Path) -> dict[str, str]:
    files = [root / name for name in ("timeline.json", "assets.json", "video.mp4", "bed.wav", "cue.wav")]
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files}


def _render(
    root: Path, name: str, *extra: str, range_seconds: tuple[float, float] | None = None
) -> tuple[int, Path, _Watch]:
    """Run the ``rendering.render`` handler in process under :func:`_watching_launches`."""
    timeline, assets, config, registry = _mix(root)
    if range_seconds is not None:
        # Admission resolves ``--range START END`` against the pinned timeline before the action runs.
        window = managed_render_window(config, registry, list(range_seconds)).to_dict()
        extra = (*extra, "--window", json.dumps(window))
    before = _digests(root)
    out = root / "outputs" / name

    with _watching_launches() as watch:
        code = render_run.main([
            "--timeline", str(timeline), "--assets", str(assets),
            "--out", str(out), "--output-name", name, *extra,
        ])
    # The bounce reads the timeline, its registry and sources; it mutates none of them.
    assert _digests(root) == before
    return code, out, watch


class _Watch(NamedTuple):
    """What a render reached for: renderer commands issued, and processes started in-process."""

    issued: list[tuple[str, str]]
    started: list[list[str]]


@contextlib.contextmanager
def _watching_launches() -> Iterator[_Watch]:
    watch = _Watch(issued=[], started=[])
    run_command = RenderService._run_command
    popen = subprocess.Popen

    def recording_command(self: RenderService, candidate: Any, verb: str, *args: Any, **kwargs: Any) -> Any:
        watch.issued.append((candidate.id, verb))
        return run_command(self, candidate, verb, *args, **kwargs)

    def recording(*popenargs: Any, **kwargs: Any) -> Any:
        watch.started.append([str(part) for part in popenargs[0]])
        return popen(*popenargs, **kwargs)

    with (
        mock.patch.object(RenderService, "_run_command", recording_command),
        mock.patch.object(subprocess, "Popen", recording),
    ):
        yield watch


def _assert_no_browser_was_launched(watch: _Watch) -> None:
    # The one renderer command is FFmpeg's own render; Remotion is never invoked.
    assert watch.issued == [("rendering.ffmpeg", "render")], watch.issued
    for argv in watch.started:
        text = " ".join(argv).lower()
        assert not any(token in text for token in ("remotion", "chrom", "node", "npx", "browser")), argv


def _streams(path: Path) -> list[tuple[str, str]]:
    payload = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name", "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout)
    return sorted((stream["codec_type"], stream["codec_name"]) for stream in payload["streams"])


def _samples(path: Path) -> array.ArrayType:
    """The file's mix as its left channel at 48 kHz, decoded by ffmpeg (WAV, FLAC and MP4 alike).

    One channel is taken, not a downmix: FFmpeg's stereo-to-mono mixing scales a
    correlated signal by 1/sqrt(2), which would hide the mix's true gain.
    """
    decoded = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-vn", "-af", "pan=mono|c0=c0",
         "-f", "s16le", "-ar", str(RATE), "-"],
        check=True, capture_output=True,
    ).stdout
    return array.array("h", decoded)

def _amplitude(samples: array.ArrayType, start: float, frequency: float) -> float:
    """The peak amplitude of *frequency* over the half second from *start* (Goertzel at an exact bin)."""
    count = RATE // 2
    first = int(start * RATE)
    window = samples[first:first + count]
    assert len(window) == count
    k = round(frequency * count / RATE)
    coeff = 2 * math.cos(2 * math.pi * k / count)
    s1 = s2 = 0.0
    for value in window:
        s0 = value + coeff * s1 - s2
        s2, s1 = s1, s0
    return 2 * math.sqrt(max(s1 * s1 + s2 * s2 - coeff * s1 * s2, 0.0)) / count / 32768


def _assert_is_the_mix(samples: array.ArrayType, *, seconds: float, cue_at: float) -> None:
    """The gained bed is there throughout and the cue joins it at *cue_at* seconds of this excerpt."""
    # Within one percent: a lossless bounce is sample-exact, an AAC film pads to whole frames.
    assert len(samples) == pytest.approx(seconds * RATE, rel=0.01)
    for start in (cue_at - 0.75, cue_at + 0.25):
        assert _amplitude(samples, start, BED_HZ) == pytest.approx(SOURCE * BED_GAIN, rel=0.1)
    assert _amplitude(samples, cue_at - 0.75, CUE_HZ) < 0.01
    assert _amplitude(samples, cue_at + 0.25, CUE_HZ) == pytest.approx(SOURCE, rel=0.1)


@needs_ffmpeg
def test_an_audio_only_render_bounces_the_whole_mix_as_wav(tmp_path: Path) -> None:
    code, out, watch = _render(tmp_path, "hype.wav", "--audio-only")

    assert code == 0
    assert out.is_file()
    assert _streams(out) == [("audio", "pcm_s16le")]
    _assert_is_the_mix(_samples(out), seconds=SECONDS, cue_at=CUE_AT)
    _assert_no_browser_was_launched(watch)
    # The receipt names the bounce on the render's output port, produced by FFmpeg.
    receipt = json.loads((out.parent / "manifest.json").read_text(encoding="utf-8"))
    assert [(row["name"], row["path"]) for row in receipt["outputs"]] == [("video", "hype.wav"), ("provenance", "hype.wav.provenance.json")]
    assert receipt["inputs"]["selector"] == "rendering.ffmpeg"
    assert Path(f"{out}.provenance.json").is_file()


@needs_ffmpeg
def test_a_range_excerpt_is_the_same_mix_cut_to_the_window(tmp_path: Path) -> None:
    code, out, watch = _render(tmp_path, "hype.wav", "--audio-only", range_seconds=(1, 3))

    assert code == 0
    assert _streams(out) == [("audio", "pcm_s16le")]
    # [1 s, 3 s): two seconds of the same mix, so the cue starts one second in.
    _assert_is_the_mix(_samples(out), seconds=2.0, cue_at=CUE_AT - 1.0)
    _assert_no_browser_was_launched(watch)
    provenance = json.loads(Path(f"{out}.provenance.json").read_text(encoding="utf-8"))
    assert provenance["timeline_range"]["start_seconds"] == 1.0
    assert provenance["timeline_range"]["end_seconds"] == 3.0


@needs_ffmpeg
def test_an_explicit_flac_profile_bounces_flac(tmp_path: Path) -> None:
    code, out, watch = _render(tmp_path, "mix.flac", "--audio-only", "--profile", json.dumps(FLAC_PROFILE))

    assert code == 0
    assert _streams(out) == [("audio", "flac")]
    _assert_is_the_mix(_samples(out), seconds=SECONDS, cue_at=CUE_AT)
    _assert_no_browser_was_launched(watch)


@needs_ffmpeg
def test_a_render_without_the_flag_still_writes_the_mp4(tmp_path: Path) -> None:
    # An ordinary FFmpeg render (the host's choice where Remotion is unavailable).
    code, out, watch = _render(tmp_path, "hype.mp4", "--selector", "rendering.ffmpeg")

    assert code == 0
    assert _streams(out) == [("audio", "aac"), ("video", "h264")]
    # The film carries the very same mix.
    _assert_is_the_mix(_samples(out), seconds=SECONDS, cue_at=CUE_AT)
    _assert_no_browser_was_launched(watch)


@needs_ffmpeg
def test_a_bounce_lights_no_remotion_even_when_it_is_the_selected_renderer(tmp_path: Path) -> None:
    """A host that omits no selector may hand the action Remotion; the bounce still runs FFmpeg alone."""
    code, out, watch = _render(tmp_path, "hype.wav", "--audio-only", "--selector", "rendering.remotion")

    assert code == 0
    assert _streams(out) == [("audio", "pcm_s16le")]
    _assert_no_browser_was_launched(watch)
    receipt = json.loads((out.parent / "manifest.json").read_text(encoding="utf-8"))
    assert receipt["inputs"]["selector"] == "rendering.ffmpeg"


@needs_ffmpeg
def test_an_audio_only_bounce_refuses_an_mp4_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ASTRID_INTERNAL_INVOCATION", raising=False)  # the plain CLI exit path
    code, out, watch = _render(tmp_path, "hype.mp4", "--audio-only")

    assert code == 1
    assert not out.exists()
    assert watch == _Watch(issued=[], started=[])
    assert "wav" in capsys.readouterr().err
