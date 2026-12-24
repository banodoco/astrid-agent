from __future__ import annotations

import json
import subprocess
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

import pytest

from astrid.core.timeline.validators.timeline import validate_timeline
from astrid.packs.rendering.actions.render import audio_reactive_colour
from astrid.packs.rendering.actions.render import run as render_run
from astrid.packs.rendering.rendering.renderers.ffmpeg import signal_colour
from astrid.sdk import signals as sig


def _timeline(*, events: list[dict] | None = None) -> dict:
    return {
        "theme": "banodoco-default",
        "theme_overrides": {
            "visual": {"canvas": {"width": 640, "height": 360, "fps": 48}}
        },
        "tracks": [
            {"id": "colour", "kind": "visual", "label": "Colour"},
            {"id": "audio", "kind": "audio", "label": "Audio"},
        ],
        "clips": [
            {
                "id": "colour_map",
                "at": 0,
                "track": "colour",
                "clipType": "audio-reactive-colour",
                "hold": 0.5,
                "params": {
                    "schemaVersion": 1,
                    "initialColor": "#102030",
                    "events": events
                    if events is not None
                    else [
                        {"id": "a", "frame": 3, "color": "#D47795"},
                        {"id": "b", "frame": 8, "color": "#26A7D0"},
                        {"id": "c", "frame": 17, "color": "#B59432"},
                    ],
                },
            },
            {
                "id": "source_audio",
                "at": 0,
                "track": "audio",
                "clipType": "media",
                "asset": "audio",
                "from": 0,
                "to": 0.5,
            },
        ],
    }


def _registry(audio_path: Path) -> dict:
    return {
        "assets": {
            "audio": {
                "file": str(audio_path),
                "type": "audio/wav",
                "duration": 0.5,
            }
        }
    }


def _write_inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    audio_path = tmp_path / "tone.wav"
    audio_path.write_bytes(b"placeholder")
    timeline_path = tmp_path / "hype.timeline.json"
    assets_path = tmp_path / "hype.assets.json"
    timeline_path.write_text(json.dumps(_timeline()), encoding="utf-8")
    assets_path.write_text(json.dumps(_registry(audio_path)), encoding="utf-8")
    return timeline_path, assets_path, audio_path


def test_element_schema_and_fast_spec_accept_valid_timeline(tmp_path: Path) -> None:
    timeline_data = _timeline()
    validate_timeline(timeline_data)
    audio_path = tmp_path / "tone.wav"
    audio_path.write_bytes(b"placeholder")

    spec = audio_reactive_colour.match_and_validate(
        timeline_data, _registry(audio_path), tmp_path / "hype.assets.json"
    )

    assert spec is not None
    assert spec.total_frames == 24
    assert list(audio_reactive_colour.event_frames(spec)) == [3, 8, 17]
    assert len(spec.marker_sha256) == 64


@pytest.mark.parametrize(
    ("events", "message"),
    [
        (
            [
                {"frame": 8, "color": "#26A7D0"},
                {"frame": 3, "color": "#D47795"},
            ],
            "strictly increasing",
        ),
        (
            [
                {"frame": 3, "color": "#26A7D0"},
                {"frame": 3, "color": "#D47795"},
            ],
            "strictly increasing",
        ),
        ([{"frame": 24, "color": "#26A7D0"}], "below total frame count"),
        ([{"frame": 3, "color": "blue"}], "six-digit hex"),
    ],
)
def test_fast_spec_rejects_ambiguous_markers(
    tmp_path: Path, events: list[dict], message: str
) -> None:
    audio_path = tmp_path / "tone.wav"
    audio_path.write_bytes(b"placeholder")
    with pytest.raises(ValueError, match=message):
        audio_reactive_colour.match_and_validate(
            _timeline(events=events),
            _registry(audio_path),
            tmp_path / "hype.assets.json",
        )


@pytest.mark.parametrize(
    "selector", ["rendering.remotion", "rendering.ffmpeg", "rendering.threejs"]
)
def test_render_dispatches_compact_effect_to_ffmpeg_specialization(
    tmp_path: Path, selector: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    timeline_path, assets_path, _audio_path = _write_inputs(tmp_path)
    out_path = tmp_path / selector.replace(".", "-") / "hype.mp4"

    class _FakeService:
        def render(self, *args, **kwargs) -> Path:
            return out_path.resolve()

    monkeypatch.setattr(render_run, "_default_service", lambda: _FakeService())

    with patch.object(audio_reactive_colour, "render") as mocked:
        output = render_run.render(
            timeline_path,
            assets_path,
            out_path,
            selector=selector,
            keep_previous_renders=True,
        )

    # Dispatch is delegated to RenderService; the audio-reactive specialization
    # is service-side support evidence, so the facade never invokes it.
    assert output == out_path.resolve()
    mocked.assert_not_called()


@pytest.mark.ffmpeg
def test_real_ffmpeg_render_has_exact_marker_frames_and_audio(tmp_path: Path) -> None:
    audio_path = tmp_path / "tone.wav"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=0.5",
            str(audio_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    spec = audio_reactive_colour.match_and_validate(
        _timeline(), _registry(audio_path), tmp_path / "hype.assets.json"
    )
    assert spec is not None
    out_path = audio_reactive_colour.render(spec, tmp_path / "render.mp4")

    raw = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(out_path),
            "-vf",
            "crop=2:2:320:180,scale=1:1,format=rgb24",
            "-f",
            "rawvideo",
            "-",
        ],
        check=True,
        capture_output=True,
    ).stdout
    pixels = [raw[index : index + 3] for index in range(0, len(raw), 3)]
    changed = [
        index
        for index in range(1, len(pixels))
        if pixels[index] != pixels[index - 1]
    ]
    assert len(pixels) == 24
    assert changed == [3, 8, 17]

    streams = json.loads(
        subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,codec_name,width,height,r_frame_rate,nb_frames",
                "-of",
                "json",
                str(out_path),
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )["streams"]
    video = next(stream for stream in streams if stream["codec_type"] == "video")
    audio = next(stream for stream in streams if stream["codec_type"] == "audio")
    assert video["codec_name"] == "h264"
    assert video["width"] == 640
    assert video["height"] == 360
    assert video["r_frame_rate"] == "48/1"
    assert video["nb_frames"] == "24"
    assert audio["codec_name"] == "aac"


# ---------------------------------------------------------------------------
# MOD-4 — the deterministic colour consumer (thin pre-RS1 proof)
#
# One SignalEnvelope in, one colour per decoded frame out. The fixture is the
# V1 slice: 48 kHz kicks at samples 3000, 8000 and 17000, colour at 48 fps
# against H3 at 24 fps.
# The reduction input is one value per sampled frame of the output frame's cell,
# 0.0 where no sample landed (RS1.3), so one unit pulse in a four-frame cell reads
# `mean` 0.25 rather than 1.0, and a cell that fires nothing reduces to 0.0.
# ---------------------------------------------------------------------------

V1_CANVAS_FPS = 48
V1_SAMPLED_FPS = 24
V1_CANVAS_FRAMES = 24
KICKS = (("k1", 3000, 1.0), ("k2", 8000, 0.4), ("k3", 17000, 1.0))
COLLIDING = (("e1", 20000, 0.25), ("e2", 20999, 0.75))


def _v1_envelope(
    *,
    authority: str = "decoded_audio",
    kind: str = "events",
    samples: tuple[tuple[str, int, float], ...] = KICKS,
    quantity: str = "kick_onset",
    observation_resolution: int = 480,
) -> sig.SignalEnvelope:
    declaration = sig.SignalDeclaration(
        id="kick_events_v1",
        kind=kind,
        quantity=quantity,
        time_authority=authority,
        normalization_range=(0, 240000),
        observation_resolution=observation_resolution,
    )
    payload = (
        [sig.SignalEvent(id=name, at=at, value=value) for name, at, value in samples]
        if kind == "events"
        else [sig.CurveKey(at=at, value=value) for _, at, value in samples]
    )
    return sig.build_envelope(
        declaration,
        payload,
        host=sig.HostFill(
            source=sig.Source(digest="sha256:v1", stream="a0", decode_policy="pcm_s24le"),
            timebase=sig.Timebase(rate=sig.RationalRate(48000, 1), range=(0, 240000)),
            made_by=sig.Provenance(action="rhythm.detect", digest="sha256:fixture"),
        ),
    )


def _v1_frame_map() -> signal_colour.FrameMap:
    return signal_colour.FrameMap.each_canvas_frame(
        V1_CANVAS_FRAMES, canvas_fps=V1_CANVAS_FPS, sampled_fps=V1_SAMPLED_FPS
    )

def _v1_clock(**overrides: object) -> signal_colour.SourceClock:
    fields: dict[str, object] = {"canvas_fps": V1_CANVAS_FPS, "sampled_fps": V1_SAMPLED_FPS}
    fields.update(overrides)
    return signal_colour.SourceClock(**fields)  # type: ignore[arg-type]


def _target(reduction: str) -> signal_colour.ColourTarget:
    return signal_colour.ColourTarget(
        target="ffmpeg.audio-reactive-colour@1", reduction=reduction
    )


def _project(
    envelope: sig.SignalEnvelope | None = None,
    *,
    reduction: str = "mean",
    frame_map: signal_colour.FrameMap | None = None,
    clock: signal_colour.SourceClock | None = None,
) -> signal_colour.ColourProjection:
    return signal_colour.project_colour(
        _v1_envelope() if envelope is None else envelope,
        target=_target(reduction),
        frame_map=_v1_frame_map() if frame_map is None else frame_map,
        clock=_v1_clock() if clock is None else clock,
    )


def _frame(projection: signal_colour.ColourProjection, number: int):
    return next(frame for frame in projection.frames if frame.frame == number)


def test_v1_fixture_decodes_colour_to_the_frames_the_ffmpeg_fixture_asserts(
    tmp_path: Path,
) -> None:
    projection = _project()

    markers = projection.markers()
    assert [marker.frame for marker in markers] == [3, 8, 17]
    assert [marker.event_id for marker in markers] == ["k1", "k2", "k3"]

    # The same transitions the production FFmpeg fixture proves on decoded pixels.
    audio_path = tmp_path / "tone.wav"
    audio_path.write_bytes(b"placeholder")
    spec = audio_reactive_colour.match_and_validate(
        _timeline(), _registry(audio_path), tmp_path / "hype.assets.json"
    )
    assert spec is not None
    assert [marker.frame for marker in markers] == list(
        audio_reactive_colour.event_frames(spec)
    )

    # Sample 17000 at 48 kHz lands on H3 frame 8.5; event_assignment: floor puts it
    # on H3 frame 8, and the repeating 1,4,4,4,4 grouping puts that in group 2.
    assert len(projection.frames) == V1_CANVAS_FRAMES
    assert [_frame(projection, number).sampled_frame for number in (3, 8, 17)] == [1, 4, 8]
    assert [_frame(projection, number).cell for number in (3, 8, 17)] == [1, 1, 2]
    assert _frame(projection, 17).lineage == ("k3",)


def test_colour_lowers_to_the_ffmpeg_renderer_discrete_event_list() -> None:
    projection = _project()
    assert projection.lowering == "events_per_frame"
    assert projection.initial_color == projection.frames[0].color

    markers = projection.markers()
    assert all(isinstance(marker, audio_reactive_colour.ColourEvent) for marker in markers)
    frames = [marker.frame for marker in markers]
    assert frames == sorted(set(frames))  # strictly increasing: one marker per frame


@pytest.mark.parametrize(
    ("authority", "code"),
    [
        ("optical_flow", signal_colour.OPTICAL_FLOW_TIME_AUTHORITY),
        ("midi", signal_colour.MIDI_TIME_AUTHORITY),
        ("vfr_video_frames", signal_colour.VFR_TIME_AUTHORITY),
        ("live_osc", signal_colour.LIVE_OSC_TIME_AUTHORITY),
    ],
)
def test_named_time_authorities_are_refused_by_name_with_one_remedy(
    authority: str, code: str
) -> None:
    with pytest.raises(sig.SignalContractError) as excinfo:
        _project(_v1_envelope(authority=authority))
    assert excinfo.value.code == code
    assert authority in excinfo.value.controls
    assert excinfo.value.fix


def test_an_authority_outside_the_admitted_set_is_refused_by_name() -> None:
    with pytest.raises(sig.SignalContractError) as excinfo:
        _project(_v1_envelope(authority="generated_time_beats"))
    assert excinfo.value.code == "unknown_time_authority"
    assert "generated_time_beats" in excinfo.value.controls
    assert "cfr_video_frames" in excinfo.value.controls
    assert excinfo.value.fix


def test_refusal_keys_on_the_declared_authority_not_the_producer_type() -> None:
    # The same producer facts, a different declared authority: the authority decides.
    assert _project(_v1_envelope()).admission == signal_colour.EXACT_SYNC
    with pytest.raises(sig.SignalContractError) as excinfo:
        _project(_v1_envelope(authority="optical_flow"))
    assert excinfo.value.code == signal_colour.OPTICAL_FLOW_TIME_AUTHORITY

    # A curve over decoded audio is exact sync, and an event list over constant
    # frame-rate video frames is a movement curve: the producer's kind never decides.
    assert _project(_v1_envelope(kind="curve")).admission == signal_colour.EXACT_SYNC
    assert (
        _project(_v1_envelope(kind="events", authority="cfr_video_frames")).admission
        == signal_colour.MOVEMENT_CURVE_NO_ONSET_CLAIM
    )


def test_cfr_rehearsal_movement_curve_is_admitted_without_an_onset_claim() -> None:
    projection = _project(_v1_envelope(authority="cfr_video_frames", kind="curve"))
    assert projection.time_authority == "cfr_video_frames"
    assert projection.admission == signal_colour.MOVEMENT_CURVE_NO_ONSET_CLAIM
    assert projection.onset_accuracy_claimed is False

    # A curve key has no id, so it keeps its declared tick as its identity.
    assert [marker.frame for marker in projection.markers()] == [3, 8, 17]
    assert _frame(projection, 17).lineage == ("key@17000",)


def test_one_to_many_canvas_to_sampled_map_is_refused_before_any_sampling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _sampled(*args: object, **kwargs: object):
        raise AssertionError("the frame map must be refused before any sampling")

    monkeypatch.setattr(signal_colour, "_assign_samples", _sampled)

    with pytest.raises(sig.SignalContractError) as excinfo:
        _project(frame_map=signal_colour.FrameMap(entries=((0, 0), (1, 0), (2, 1), (2, 5))))
    assert excinfo.value.code == signal_colour.ONE_TO_MANY_FRAME_MAP
    assert "canvas_frame=2" in excinfo.value.controls
    assert excinfo.value.fix


def test_a_well_formed_one_to_one_canvas_map_is_accepted() -> None:
    projection = _project(
        frame_map=signal_colour.FrameMap(entries=((2, 1), (0, 0), (1, 0)))
    )
    assert [frame.frame for frame in projection.frames] == [0, 1, 2]
    assert [frame.sampled_frame for frame in projection.frames] == [0, 0, 1]


def test_a_malformed_canvas_map_is_refused_by_name() -> None:
    with pytest.raises(sig.SignalContractError) as excinfo:
        _project(frame_map=signal_colour.FrameMap(entries=()))
    assert excinfo.value.code == signal_colour.MALFORMED_FRAME_MAP


@pytest.mark.parametrize(
    ("reduction", "expected"),
    [("peak", 0.75), ("mean", 0.125), ("center", 0.25)],
)
def test_the_reducer_is_supplied_by_the_target_descriptor(reduction: str, expected: float) -> None:
    projection = _project(_v1_envelope(samples=COLLIDING), reduction=reduction)
    assert projection.reduction == reduction
    collision = _frame(projection, 20)
    assert collision.value == pytest.approx(expected)
    assert collision.lineage == ("e1", "e2")


def test_the_reducer_is_never_inferred_from_the_signal() -> None:
    envelope = _v1_envelope(samples=COLLIDING)
    values = {
        reduction: _frame(_project(envelope, reduction=reduction), 20).value
        for reduction in ("peak", "mean", "center")
    }
    # One signal, three targets: three different coefficients and three colours.
    assert len(set(values.values())) == 3

    # Signal facts that are not the reduction leave the projection untouched.
    other = _v1_envelope(samples=COLLIDING, quantity="snare_onset", observation_resolution=4800)
    assert _project(other).to_json() == _project(envelope).to_json()


def test_a_unit_pulse_reduces_over_its_cells_own_sampled_frames() -> None:
    # Sample 17,000 of 48 kHz is H3 frame 8.5, so `floor` puts it in cell 2, whose
    # four sampled frames are (5, 6, 7, 8): one fires and three are silent. This is
    # the same per-sampled-frame list Steerable Motion's h3.timing_fixture reduces
    # for its cell 2, with the same oracle: peak 1.0 and mean 0.25, not 1.0 for both.
    peak, mean = _project(reduction="peak"), _project(reduction="mean")
    assert _frame(peak, 17).cell == 2
    assert _frame(peak, 17).value == pytest.approx(1.0)
    assert _frame(mean, 17).value == pytest.approx(0.25)


def test_a_cell_that_fires_nothing_reduces_over_its_own_zero_frames() -> None:
    # A cell's coefficient is the reduction over its own sampled frames, so a cell
    # with no sample is 0.0 for every reducer — never the pulse carried into it.
    assert signal_colour._cell_values({}, (9, 10, 11, 12), "mean") == (0.0, 0.0, 0.0, 0.0)
    for reduction in ("peak", "mean", "center"):
        assert signal_colour._reduce((0.0, 0.0, 0.0, 0.0), reduction) == 0.0
    assert signal_colour._reduce((1.0, 0.0, 0.0, 0.0), "peak") == 1.0
    assert signal_colour._reduce((1.0, 0.0, 0.0, 0.0), "mean") == 0.25


def test_a_pulse_is_not_carried_at_its_own_value_into_later_frames() -> None:
    # The pulse sits in cell 2; frames 18-23 read cell 3, which fires nothing and so
    # holds the reduced coefficient 0.25, never the raw pulse 1.0 it used to hold.
    projection = _project(reduction="mean")
    assert _frame(projection, 17).value == pytest.approx(0.25)
    assert _frame(projection, 23).value == pytest.approx(0.25)
    assert _frame(projection, 23).value != pytest.approx(1.0)


def test_the_reduction_input_is_one_value_per_sampled_frame_of_the_cell() -> None:
    # Cell 1 is frames (1, 2, 3, 4): k1 fires frame 1, k2 fires frame 4, and frames
    # 2 and 3 are silent. Steerable Motion's h3.timing_fixture builds this same list
    # for its cell 1, which is the agreement RS1.3 asks of the two consumers.
    fired = {
        1: (signal_colour._Sample(lineage="k1", tick=3000, value=1.0),),
        4: (signal_colour._Sample(lineage="k2", tick=8000, value=0.4),),
    }
    assert signal_colour._cell_values(fired, (1, 2, 3, 4), "mean") == (1.0, 0.0, 0.0, 0.4)
    assert signal_colour._reduce((1.0, 0.0, 0.0, 0.4), "mean") == pytest.approx(0.35)

    # And the projection reads the same list: frames 3 and 8 are both cell 1.
    projection = _project()
    assert _frame(projection, 3).value == pytest.approx(0.25)
    assert _frame(projection, 8).value == pytest.approx(0.35)


def test_center_reads_the_frame_nearest_the_middle_and_ties_to_the_earlier_one() -> None:
    # An odd cell has one middle frame; an even cell has none, so `center` takes the
    # earlier of its two middle frames — a sampled frame's value, never an event's.
    assert signal_colour._reduce((0.1, 0.2, 0.3), "center") == pytest.approx(0.2)
    assert signal_colour._reduce((0.1, 0.2, 0.3, 0.4), "center") == pytest.approx(0.2)
    assert signal_colour._reduce((0.0, 0.4, 0.1, 0.0), "center") == pytest.approx(0.4)

    # The V1 collision lands on sampled frame 10 of cell 3 (frames 9-12); its value
    # 0.25 is the earlier middle frame's, while the later middle frame is silent.
    collision = _frame(_project(_v1_envelope(samples=COLLIDING), reduction="center"), 20)
    assert collision.cell == 3
    assert collision.value == pytest.approx(0.25)


def test_the_reducer_is_required_and_never_defaulted() -> None:
    with pytest.raises(TypeError):
        signal_colour.project_colour(_v1_envelope())  # type: ignore[call-arg]
    with pytest.raises(sig.SignalContractError) as excinfo:
        _target("loudest")
    assert excinfo.value.code == sig.UNKNOWN_REDUCER


def test_two_events_in_one_output_frame_advance_state_and_keep_lineage() -> None:
    colliding = _project(_v1_envelope(samples=COLLIDING))
    alone = _project(_v1_envelope(samples=(("e2", 20999, 0.75),)))

    collision = _frame(colliding, 20)
    assert collision.lineage == ("e1", "e2")  # both events keep their lineage
    assert [marker.frame for marker in colliding.markers()] == [20]  # one final colour

    # The state advanced for both events, so the colliding frame is not the
    # single-cue frame; keeping the cue keeps every later colour where it was.
    assert collision.color != _frame(alone, 20).color
    assert [frame.to_dict() for frame in colliding.frames if frame.frame < 20] == [
        frame.to_dict() for frame in alone.frames if frame.frame < 20
    ]
    assert [frame.color for frame in colliding.frames if frame.frame > 20] != [
        frame.color for frame in alone.frames if frame.frame > 20
    ]


def test_the_projection_is_byte_identical_for_the_same_inputs() -> None:
    first = _project(_v1_envelope(samples=COLLIDING))
    second = _project(_v1_envelope(samples=COLLIDING))
    assert first.to_json() == second.to_json()
    assert first.digest() == second.digest()


def test_v1_exact_sync_needs_a_constant_positive_speed_and_a_single_pass() -> None:
    with pytest.raises(sig.SignalContractError) as excinfo:
        _v1_clock(constant_speed=False)
    assert excinfo.value.code == signal_colour.NON_CONSTANT_SPEED
    with pytest.raises(sig.SignalContractError) as excinfo:
        _v1_clock(passes=2)
    assert excinfo.value.code == signal_colour.MULTIPLE_PASSES


def test_a_constant_speed_other_than_one_scales_the_frame_placement() -> None:
    projection = _project(_v1_envelope(), clock=_v1_clock(speed=sig.RationalRate(2, 1)))
    assert [marker.frame for marker in projection.markers()] == [1, 4, 8]


# ---------------------------------------------------------------------------
# RS1.4 — the two consumers read one contract; RS1.5 — rational frame rates;
# RS1.6 — one frame-map rule; RS1.7 — unique cells across the clip.
#
# The shared vector file is the same bytes Steerable Motion commits beside
# `tests/packs/steerable_motion/test_timing_fixtures.py`; both consumers read it
# unchanged and must report the same groups, lineage and onset claim.
# ---------------------------------------------------------------------------

VECTORS_PATH = Path(__file__).with_name("fixtures") / "plan149-timing-vectors.json"


def _vectors() -> dict:
    return json.loads(VECTORS_PATH.read_text())


def _rate(pair: list[int]) -> Fraction:
    return Fraction(pair[0], pair[1])


def _clock_from(data: dict) -> signal_colour.SourceClock:
    speed = data["speed"]
    return signal_colour.SourceClock(
        canvas_fps=_rate(data["canvas_fps"]),
        sampled_fps=_rate(data["sampled_fps"]),
        speed=sig.RationalRate(speed[0], speed[1]),
    )


def _target_from(data: dict) -> signal_colour.ColourTarget:
    """The target descriptor: the contract fields are shared, the name and lowering
    are the consumer's own."""

    return signal_colour.ColourTarget(
        target=data["colour"]["target"],
        reduction=data["reduction"],
        lowering=data["colour"]["lowering"],
        event_assignment=data["event_assignment"],
    )


def _map_from(data: dict) -> signal_colour.FrameMap:
    frame_map = signal_colour.FrameMap.each_canvas_frame(
        data["count"], canvas_fps=_rate(data["canvas_fps"]), sampled_fps=_rate(data["sampled_fps"])
    )
    return signal_colour.FrameMap(
        entries=frame_map.entries,
        group_sizes=tuple(data["group_sizes"]),
        holds=tuple(data.get("holds", ())),
    )


def _fired_cells(projection: signal_colour.ColourProjection) -> list[tuple]:
    """Each cell the projection fired: ``(cell, lineage, value)``, the join the
    Steerable Motion fixture reports as ``projection.fired()``."""

    by_cell: dict[int, list[signal_colour.ResolvedColourFrame]] = {}
    for frame in projection.frames:
        by_cell.setdefault(frame.cell, []).append(frame)
    fired = []
    for cell, frames in sorted(by_cell.items()):
        lineage = [name for frame in frames for name in frame.lineage]
        if lineage:
            fired.append((cell, lineage, frames[-1].value))
    return fired


@pytest.mark.parametrize("vector", _vectors()["vectors"], ids=lambda v: v["name"])
def test_shared_vector_set_places_the_same_groups_lineage_and_values(vector: dict) -> None:
    envelope = sig.SignalEnvelope.from_dict(_vectors()["envelopes"][vector["envelope"]])
    projection = signal_colour.project_colour(
        envelope,
        target=_target_from(vector["target"]),
        frame_map=_map_from(vector["colour"]["frame_map"]),
        clock=_clock_from(vector["colour"]["clock"]),
    )
    expected = [(cell, list(lineage), pytest.approx(value))
                for cell, lineage, value in vector["expect"]["groups"]]
    assert _fired_cells(projection) == expected
    assert projection.onset_accuracy_claimed is vector["expect"]["onset_accuracy_claimed"]
    # The same sample lands on the same H3 frame in both consumers (RS1.4).
    canvas = signal_colour._frame_of(17000, 48, _clock_from(vector["colour"]["clock"]),
                                     envelope.timebase.rate, "floor")
    assert _map_from(vector["colour"]["frame_map"]).sampled_for(canvas) \
        == vector["expect"]["h3_frame_of_17000"]


def test_speed_scales_the_placement_the_way_steerable_motion_does() -> None:
    # Sample 17,000 of 48 kHz at 2x speed reaches H3 frame 4 in both consumers
    # (colour canvas 8 -> sampled 4). The old colour path halved the frame while the
    # Steerable Motion fixture doubled it, so the two suites disagreed on one
    # contract. A slow 1/2 reaches H3 frame 17 (colour canvas 34 -> sampled 17).
    rate = _v1_envelope().timebase.rate
    frame_map = signal_colour.FrameMap.each_canvas_frame(48, canvas_fps=48, sampled_fps=24)
    fast = _project(_v1_envelope(), clock=_v1_clock(speed=sig.RationalRate(2, 1)),
                    frame_map=frame_map)
    assert signal_colour._frame_of(
        17000, 48, _v1_clock(speed=sig.RationalRate(2, 1)), rate, "floor") == 8
    assert _frame(fast, 8).sampled_frame == 4
    half = _project(_v1_envelope(), clock=_v1_clock(speed=sig.RationalRate(1, 2)),
                    frame_map=frame_map)
    assert [marker.frame for marker in half.markers()] == [6, 16, 34]
    assert _frame(half, 34).sampled_frame == 17


def test_event_assignment_is_read_from_the_target_not_the_producer() -> None:
    # The producer declares no assignment; the target's `floor` puts 17,000 on H3
    # frame 8.5 -> 8, while the same target declared `half_up` reaches 9.
    envelope = _v1_envelope()
    assert "event_assignment" not in envelope.to_dict()
    clock = _v1_clock(canvas_fps=24, sampled_fps=24)
    rate = envelope.timebase.rate
    assert signal_colour._frame_of(17000, 24, clock, rate, "floor") == 8
    assert signal_colour._frame_of(17000, 24, clock, rate, "half_up") == 9
    with pytest.raises(sig.SignalContractError) as excinfo:
        signal_colour.ColourTarget(
            target="ffmpeg.audio-reactive-colour@1", reduction="mean",
            event_assignment="nearest")
    assert excinfo.value.code == signal_colour.UNKNOWN_EVENT_ASSIGNMENT


def test_onset_accuracy_is_claimed_exactly_when_the_admission_is_exact_sync() -> None:
    exact = _project(_v1_envelope())
    assert exact.admission == signal_colour.EXACT_SYNC
    assert exact.onset_accuracy_claimed is True
    movement = _project(_v1_envelope(authority="cfr_video_frames", kind="curve"))
    assert movement.admission == signal_colour.MOVEMENT_CURVE_NO_ONSET_CLAIM
    assert movement.onset_accuracy_claimed is False


def test_frame_of_honours_the_timebase_rate_denominator() -> None:
    # A frame-index event at tick 30 on a 30000/1001 fps clock is frame 30. Ignoring
    # the denominator made 30 * canvas_fps / 30000 fall to frame 0.
    rate = sig.RationalRate(30000, 1001)
    clock = _v1_clock(canvas_fps=Fraction(30000, 1001), sampled_fps=Fraction(30000, 1001))
    assert signal_colour._frame_of(30, Fraction(30000, 1001), clock, rate, "floor") == 30


@pytest.mark.parametrize("vector", _vectors()["rational_rates"], ids=lambda v: v["name"])
def test_rational_frame_rates_are_exact_in_the_colour_clock(vector: dict) -> None:
    rate = sig.RationalRate(*vector["rate"])
    clock = _v1_clock(canvas_fps=_rate(vector["canvas_fps"]),
                      sampled_fps=_rate(vector["canvas_fps"]))
    frame = signal_colour._frame_of(vector["tick"], _rate(vector["canvas_fps"]), clock, rate,
                                    "floor")
    assert frame == vector["expect_frame"]


def test_t05_44100_at_24000_1001_places_boundary_events_without_rounding() -> None:
    # 24 000/1001 fps is 1839.3375 ticks per frame at 44.1 kHz, so ticks 1839 and
    # 1840 fall either side of the first frame boundary — frame 0 and frame 1.
    rate = sig.RationalRate(44100, 1)
    clock = _v1_clock(canvas_fps=Fraction(24000, 1001), sampled_fps=Fraction(24000, 1001))

    def frame_of(tick: int) -> int:
        return signal_colour._frame_of(tick, Fraction(24000, 1001), clock, rate, "floor")

    assert (frame_of(1839), frame_of(1840)) == (0, 1)


@pytest.mark.parametrize("vector", _vectors()["frame_maps"], ids=lambda v: v["name"])
def test_shared_frame_map_vectors_agree_on_one_rule_and_one_code(vector: dict) -> None:
    frame_map = signal_colour.FrameMap(
        entries=tuple(
            (int(canvas), int(sampled))
            for canvas, sampled_frames in vector["colour"]["canvas_to_sampled"].items()
            for sampled in sampled_frames
        ),
        holds=tuple(vector["holds"]),
    )
    try:
        signal_colour.validate_frame_map(frame_map)
    except sig.SignalContractError as excinfo:
        assert vector["expect"]["status"] == "refused"
        assert excinfo.code == vector["expect"]["code"]
        assert excinfo.code in (signal_colour.ONE_TO_MANY_FRAME_MAP,
                                signal_colour.MALFORMED_FRAME_MAP)
    else:
        assert vector["expect"]["status"] == "accepted"


def test_48_to_24_map_is_accepted_and_carries_the_colour_grid() -> None:
    frame_map = signal_colour.FrameMap.each_canvas_frame(
        24, canvas_fps=48, sampled_fps=24)
    signal_colour.validate_frame_map(frame_map)  # many canvas frames read one sampled
    assert [frame_map.sampled_for(canvas) for canvas in (3, 8, 17)] == [1, 4, 8]


def test_a_declared_hold_map_is_accepted_and_reads_its_first_sampled_frame() -> None:
    held = signal_colour.FrameMap(
        entries=((0, 0), (1, 1), (1, 2), (2, 3)), holds=(1,))
    signal_colour.validate_frame_map(held)
    assert held.canvas_frames() == (0, 1, 2)
    assert held.sampled_for(1) == 1
    assert held.sampled_for(2) == 3


def test_an_event_past_the_last_canvas_frame_is_clamped_not_refused() -> None:
    # `outside: clamp` — the descriptor says a past-end sample clamps. The cue must
    # still sit inside the declared timebase ([0, 240000) ticks here: RS1.11 refuses
    # a cue outside it by name), but it is past the 24-frame clip, so it joins the
    # last canvas frame and advances state exactly once — never refused as a
    # malformed map and never firing a frame beyond the map.
    envelope = _v1_envelope(samples=(("late", 100_000, 1.0),))
    projection = _project(envelope, reduction="peak")
    late = projection.frames[-1]
    assert late.frame == 23
    assert late.lineage == ("late",)
    assert all(frame.lineage == () for frame in projection.frames[:-1])
    assert late.value == pytest.approx(1.0)


def test_a_map_with_a_gap_is_refused_by_name_rather_than_dropping_events() -> None:
    with pytest.raises(sig.SignalContractError) as excinfo:
        _project(frame_map=signal_colour.FrameMap(entries=((0, 0), (2, 1))))
    assert excinfo.value.code == signal_colour.MALFORMED_FRAME_MAP


def test_cells_are_unique_across_the_repeating_pattern() -> None:
    # Sampled frames 1 and 18 share pattern position 1 in the 1,4,4,4,4 grouping;
    # only a global group number keeps them apart.
    sizes = (1, 4, 4, 4, 4)
    assert signal_colour._cell_of(1, sizes) == 1
    assert signal_colour._cell_of(18, sizes) == 6
    assert signal_colour._cell_of(1, sizes) != signal_colour._cell_of(18, sizes)


def test_an_event_in_one_period_does_not_contaminate_the_same_pattern_position() -> None:
    # A 1.0 event at sampled frame 1 and a 0.2 event at sampled frame 18: with a
    # pattern-local group number both reported cell 1, so the 0.2 read 1.0. They are
    # separate groups (cell 1 and cell 6) and each keeps its own value.
    envelope = _v1_envelope(samples=(("a", 3000, 1.0), ("b", 36000, 0.2)))
    frame_map = signal_colour.FrameMap.each_canvas_frame(48, canvas_fps=48, sampled_fps=24)
    projection = _project(envelope, reduction="peak", frame_map=frame_map)
    assert _frame(projection, 3).cell == 1
    assert _frame(projection, 36).cell == 6
    by_cell = {cell: value for cell, _lineage, value in _fired_cells(projection)}
    assert by_cell[1] == pytest.approx(1.0)
    assert by_cell[6] == pytest.approx(0.2)
