"""FFmpeg element pass: Remotion renders only element clips, FFmpeg composes the rest."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from astrid.core.rendering.contracts import SCHEMA_VERSION, RenderRequest
from astrid.core.rendering.routing import choose_renderer
from astrid.packs.rendering.rendering.renderers.ffmpeg import elements
from astrid.packs.rendering.rendering.renderers.ffmpeg import run as ffmpeg_run
from astrid.packs.rendering.rendering.renderers.ffmpeg.command import build_filter_graph, RenderCommandInputs
from astrid.packs.rendering.rendering.renderers.ffmpeg.support import structural_reasons

FPS = 10


def _timeline(*element_clips: dict, extra_clips: tuple[dict, ...] = ()) -> dict:
    return {
        "theme_overrides": {"visual": {"canvas": {"width": 160, "height": 90, "fps": FPS}}},
        "tracks": [
            {"id": "titles", "kind": "visual", "label": "Titles"},
            {"id": "video", "kind": "visual", "label": "Video"},
            {"id": "music", "kind": "audio", "label": "Music"},
        ],
        "clips": [
            {"id": "base", "track": "video", "clipType": "media", "asset": "base",
             "at": 0, "from": 0, "to": 6, "volume": 0},
            *element_clips,
            *extra_clips,
        ],
    }


def _card(clip_id: str, at: float, hold: float = 1, track: str = "titles", **params) -> dict:
    return {"id": clip_id, "track": track, "clipType": "chapter-card", "at": at, "hold": hold,
            "params": {"titleLines": ["Hello"], **params}}


def _key(timeline: dict, window_index: int = 0, **overrides) -> str:
    window = elements.element_windows(timeline)[window_index]
    arguments = {
        "asset_digests": {},
        "element_digests": {"chapter-card": "source-1"},
        "theme_digest": None,
        "renderer_digest": "remotion-1",
        **overrides,
    }
    return elements.window_cache_key(elements.window_timeline(timeline, window), **arguments)


# -- windows -----------------------------------------------------------------


def test_separated_element_clips_get_separate_windows() -> None:
    windows = elements.element_windows(_timeline(_card("a", 1), _card("b", 3)))
    assert [(w.track, w.start, w.end, [c["id"] for c in w.clips]) for w in windows] == [
        ("titles", 10, 20, ["a"]),
        ("titles", 30, 40, ["b"]),
    ]


def test_adjacent_element_clips_share_one_window() -> None:
    windows = elements.element_windows(_timeline(_card("a", 1), _card("b", 2, hold=2)))
    assert [(w.start, w.end, [c["id"] for c in w.clips]) for w in windows] == [(10, 40, ["a", "b"])]


def test_windows_are_per_track() -> None:
    timeline = _timeline(_card("a", 1), _card("b", 1, track="video2"))
    timeline["tracks"].insert(1, {"id": "video2", "kind": "visual", "label": "Video 2"})
    assert [(w.track, w.start) for w in elements.element_windows(timeline)] == [("titles", 10), ("video2", 10)]


def test_window_timeline_is_shifted_transparent_and_holds_only_the_window() -> None:
    timeline = _timeline(_card("a", 1.5), _card("b", 4))
    first = elements.element_windows(timeline)[0]
    sub = elements.window_timeline(timeline, first)
    assert [clip["id"] for clip in sub["clips"]] == ["a"]
    assert sub["clips"][0]["at"] == 0
    assert [track["id"] for track in sub["tracks"]] == ["titles"]
    assert sub["metadata"]["astrid_layer"] == {"z": 1, "alpha": True}
    assert sub["theme_overrides"] == timeline["theme_overrides"]


# -- cache key ---------------------------------------------------------------


def test_cache_key_changes_with_every_pixel_input() -> None:
    timeline = _timeline(_card("a", 1))
    base = _key(timeline)
    changed_params = _timeline(_card("a", 1, chapter="02"))
    longer = _timeline(_card("a", 1, hold=2))
    with_ref = _timeline({**_card("a", 1), "elementRef": {"id": "chapter-card", "kind": "effect",
                                                       "packId": "astrid_video", "revision": "r1"}})
    with_other_ref = copy.deepcopy(with_ref)
    with_other_ref["clips"][1]["elementRef"]["revision"] = "r2"
    bigger = copy.deepcopy(timeline)
    bigger["theme_overrides"]["visual"]["canvas"]["width"] = 320
    faster = copy.deepcopy(timeline)
    faster["theme_overrides"]["visual"]["canvas"]["fps"] = 20
    keys = {
        "params": _key(changed_params),
        "timing": _key(longer),
        "revision": _key(with_other_ref),
        "canvas": _key(bigger),
        "fps": _key(faster),
        "element source": _key(timeline, element_digests={"chapter-card": "source-2"}),
        "asset": _key(timeline, asset_digests={"logo": "x"}),
        "theme": _key(timeline, theme_digest="night"),
        "renderer": _key(timeline, renderer_digest="remotion-2"),
    }
    assert _key(with_ref) != _key(with_other_ref)
    for name, key in keys.items():
        assert key != base, name


def test_cache_key_ignores_media_clips_and_window_position() -> None:
    timeline = _timeline(_card("a", 1))
    base = _key(timeline)
    retimed_media = copy.deepcopy(timeline)
    retimed_media["clips"][0].update({"from": 1, "to": 7})
    moved = _timeline(_card("a", 3))
    assert _key(retimed_media) == base
    assert _key(moved) == base


# -- resolution, z-order and cache hits --------------------------------------


@pytest.fixture
def element_env(tmp_path, monkeypatch):
    monkeypatch.setattr(elements, "cache_root", lambda: tmp_path / "cache")
    monkeypatch.setattr(elements, "_element_digests", lambda clips, theme_path, registry=None: {"chapter-card": "src"})
    monkeypatch.setattr(elements, "renderer_digest", lambda project_dir, composition_id: "remotion")
    calls: list[dict] = []

    def fake_render(request, sub, *, workspace, config):
        calls.append(sub)
        workspace.mkdir(parents=True, exist_ok=True)
        produced = workspace / "element-window.mov"
        produced.write_bytes(b"prores-" + json.dumps(sub, sort_keys=True).encode())
        return produced

    return calls, fake_render


def _resolve(tmp_path: Path, timeline: dict, render_window):
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    (workspace / "timeline.json").write_text(json.dumps(timeline))
    assets = {"assets": {"base": {"file": "base.mp4", "type": "video/mp4"}}}
    (workspace / "assets.json").write_text(json.dumps(assets))
    request = RenderRequest(schema_version=SCHEMA_VERSION, timeline_path=str(workspace / "timeline.json"),
                            assets_registry_path=str(workspace / "assets.json"), output_name="out.mp4")
    resolved, records = elements.resolve_element_clips(
        request, workspace=workspace, timeline_data=timeline, assets=assets, config={},
        render_window=render_window,
    )
    return (json.loads(Path(resolved.timeline_path).read_text()),
            json.loads(Path(resolved.assets_registry_path).read_text()), records)


def test_resolution_replaces_each_window_on_its_track(tmp_path, element_env) -> None:
    calls, fake_render = element_env
    timeline = _timeline(_card("a", 1), _card("b", 3), _card("c", 4))
    resolved, assets, records = _resolve(tmp_path, timeline, fake_render)

    assert len(calls) == 2
    replacements = [clip for clip in resolved["clips"] if clip["id"].startswith(elements.INTERMEDIATE_PREFIX)]
    assert [(c["track"], c["at"], c["to"], c["volume"]) for c in replacements] == [
        ("titles", 1.0, 1.0, 0), ("titles", 3.0, 2.0, 0)]
    assert [r["clip_ids"] for r in records] == [["a"], ["b", "c"]]
    assert resolved["tracks"] == timeline["tracks"]
    assert structural_reasons(resolved) == []
    for clip in replacements:
        assert Path(assets["assets"][clip["asset"]]["file"]).is_file()


def test_resolved_element_layer_is_drawn_above_the_track_below(tmp_path, element_env) -> None:
    _calls, fake_render = element_env
    resolved, assets, _ = _resolve(tmp_path, _timeline(_card("a", 1)), fake_render)
    inputs = RenderCommandInputs(Path("timeline"), Path("assets"), Path("out"), resolved, assets)
    graph, _copy = build_filter_graph(inputs)
    trims = [part for part in graph if "trim=start=" in part]
    # The first authored track ("titles") is painted last, i.e. on top.
    order = [clip["asset"] for clip in resolved["clips"] if clip["track"] in {"titles", "video"}]
    assert trims[0].startswith(f"[{order.index('base')}:v]")
    assert trims[-1].startswith(f"[{order.index(next(a for a in order if a != 'base'))}:v]")


def test_cache_hit_skips_remotion(tmp_path, element_env) -> None:
    calls, fake_render = element_env
    timeline = _timeline(_card("a", 1))
    _, _, first = _resolve(tmp_path, timeline, fake_render)
    retimed = copy.deepcopy(timeline)
    retimed["clips"][0].update({"from": 0.5, "to": 6.5})
    _, _, second = _resolve(tmp_path, retimed, fake_render)
    assert len(calls) == 1
    assert [r["cache_hit"] for r in first + second] == [False, True]

    edited = _timeline(_card("a", 1, titleLines=["Changed"]))
    _, _, third = _resolve(tmp_path, edited, fake_render)
    assert len(calls) == 2 and third[0]["cache_hit"] is False


def test_project_pack_elements_are_digested_from_their_staged_snapshots(tmp_path, element_env, monkeypatch) -> None:
    """A timeline pinning project-pack elements stages them before the window digests are taken."""

    from astrid.core.rendering import project_elements

    _calls, fake_render = element_env
    staged_registry = object()
    staged_into: list[Path] = []
    seen: list[object] = []

    def fake_stage(config, root, *, registry=None):
        staged_into.append(Path(root))
        return staged_registry, []

    monkeypatch.setattr(project_elements, "selections", lambda config: [{"reference": {"packId": "project-pack"}}])
    monkeypatch.setattr(project_elements, "stage_project_elements", fake_stage)
    monkeypatch.setattr(
        elements, "_element_digests",
        lambda clips, theme_path, registry=None: seen.append(registry) or {"chapter-card": "src"},
    )
    _resolve(tmp_path, _timeline(_card("a", 1)), fake_render)

    assert seen == [staged_registry]
    assert staged_into == [tmp_path / "ws" / "element-pass" / "project-elements"]


def test_installed_pack_elements_need_no_staging(tmp_path, element_env) -> None:
    _calls, fake_render = element_env

    _resolve(tmp_path, _timeline(_card("a", 1)), fake_render)
    assert not (tmp_path / "ws" / "element-pass" / "project-elements").exists()


# -- structural check and routing ---------------------------------------------


def test_structural_check_accepts_elements_only_when_allowed() -> None:
    timeline = _timeline(_card("a", 1))
    assert any("unsupported clip kind 'chapter-card'" in r for r in structural_reasons(timeline))
    assert structural_reasons(timeline, allow_elements=True) == []


def test_element_overlapping_media_on_its_track_is_refused() -> None:
    timeline = _timeline(_card("a", 1, track="video"))
    assert any("Visual overlap" in r for r in structural_reasons(timeline, allow_elements=True))


def test_element_transition_is_refused() -> None:
    timeline = _timeline({**_card("a", 1), "transition": {"type": "fade", "duration": 0.5}})
    assert any("transition" in r for r in structural_reasons(timeline, allow_elements=True))


def test_routing_takes_the_hybrid_path_for_element_only_refusals() -> None:
    assert choose_renderer(_timeline(), remotion_ok=True) == ("rendering.ffmpeg", None)
    assert choose_renderer(_timeline(_card("a", 1)), remotion_ok=True) == ("rendering.ffmpeg", None)


def test_routing_keeps_remotion_for_other_refusals() -> None:
    entrance = _timeline(_card("a", 1), extra_clips=(
        {"id": "base2", "track": "video", "clipType": "media", "asset": "base", "at": 6, "from": 0,
         "to": 1, "volume": 0, "entrance": {"type": "fade", "duration": 0.3}},))
    selector, reason = choose_renderer(entrance, remotion_ok=True)
    assert selector == "rendering.remotion" and "entrance" in reason

    no_media = _timeline(_card("a", 1))
    no_media["clips"] = [clip for clip in no_media["clips"] if clip["id"] != "base"]
    # An element clip forms the picture, so a timeline without media clips is still FFmpeg's.
    assert choose_renderer(no_media, remotion_ok=True) == ("rendering.ffmpeg", None)
    nothing = _timeline()
    nothing["clips"] = []
    assert choose_renderer(nothing, remotion_ok=True)[0] == "rendering.remotion"

    text_under_card = _timeline(_card("a", 1), extra_clips=(
        {"id": "caption", "track": "video2", "clipType": "text", "at": 0, "hold": 3,
         "text": {"content": "Under"}},))
    text_under_card["tracks"].insert(2, {"id": "video2", "kind": "visual", "label": "Captions"})
    selector, reason = choose_renderer(text_under_card, remotion_ok=True)
    assert selector == "rendering.remotion"
    assert "lies under element clip 'a'" in "; ".join(structural_reasons(text_under_card, allow_elements=True))


def test_without_remotion_ffmpeg_refuses_naming_the_element_clips(tmp_path, monkeypatch) -> None:
    timeline = _timeline(_card("title-card", 1))
    assert choose_renderer(timeline, remotion_ok=False) == ("rendering.ffmpeg", None)
    monkeypatch.setattr(ffmpeg_run, "_element_runtime_problem", lambda: "node is missing")
    (tmp_path / "base.mp4").write_bytes(b"x")
    (tmp_path / "timeline.json").write_text(json.dumps(timeline))
    (tmp_path / "assets.json").write_text(json.dumps({"assets": {"base": {"file": "base.mp4", "type": "video/mp4"}}}))
    request = RenderRequest(schema_version=SCHEMA_VERSION, timeline_path=str(tmp_path / "timeline.json"),
                            assets_registry_path=str(tmp_path / "assets.json"), output_name="out.mp4")
    report = ffmpeg_run._support_with_probe(request, workspace=tmp_path, probe=lambda path: None)
    assert not report.supported
    assert any("'title-card'" in r and "Remotion element pass: node is missing" in r for r in report.reasons)


# -- backend integration (real FFmpeg, Remotion mocked) -------------------------


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg unavailable")
def test_ffmpeg_backend_composes_element_intermediate(tmp_path, monkeypatch) -> None:
    def ffmpeg(*args):
        subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True, capture_output=True)

    ffmpeg("-f", "lavfi", "-i", f"color=red:s=160x90:r={FPS}:d=6", "-c:v", "libx264",
           "-pix_fmt", "yuv420p", str(tmp_path / "base.mp4"))
    calls = []

    def fake_render(request, sub, *, workspace, config):
        calls.append(sub)
        workspace.mkdir(parents=True, exist_ok=True)
        out = workspace / "element-window.mov"
        # Half-transparent blue, with the silent PCM track Remotion always muxes.
        ffmpeg("-f", "lavfi", "-i", f"color=blue@0.5:s=160x90:r={FPS}:d=1,format=rgba",
               "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "1",
               "-c:v", "prores_ks", "-profile:v", "4", "-pix_fmt", "yuva444p10le",
               "-c:a", "pcm_s16le", str(out))
        return out

    monkeypatch.setattr(elements, "cache_root", lambda: tmp_path / "cache")
    monkeypatch.setattr(elements, "_element_digests", lambda clips, theme_path, registry=None: {"chapter-card": "src"})
    monkeypatch.setattr(elements, "renderer_digest", lambda project_dir, composition_id: "remotion")
    monkeypatch.setattr(elements, "_render_with_remotion", fake_render)
    monkeypatch.setattr(ffmpeg_run, "_element_runtime_problem", lambda: None)
    timeline = _timeline(_card("a", 2))
    timeline["tracks"] = timeline["tracks"][:2]
    (tmp_path / "timeline.json").write_text(json.dumps(timeline))
    (tmp_path / "assets.json").write_text(json.dumps({"assets": {"base": {
        "file": "base.mp4", "type": "video/mp4", "duration": 6, "fps": FPS, "resolution": "160x90"}}}))
    request = RenderRequest(schema_version=SCHEMA_VERSION, timeline_path=str(tmp_path / "timeline.json"),
                            assets_registry_path=str(tmp_path / "assets.json"), output_name="out.mp4",
                            backend_config={ffmpeg_run.BACKEND_ID: {}})

    result = ffmpeg_run._protocol_render(request, workspace=tmp_path)

    fragment = result.backend_fragments[ffmpeg_run.BACKEND_ID]
    assert [w["clip_ids"] for w in fragment["element_windows"]] == [["a"]]
    assert len(calls) == 1

    def pixel(second):
        frame = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(second), "-i", str(tmp_path / "outputs/out.mp4"),
                                "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                               check=True, capture_output=True).stdout
        offset = (45 * 160 + 80) * 3
        return tuple(frame[offset:offset + 3])

    before, during = pixel(1.5), pixel(2.5)
    assert before[0] > 200 and before[2] < 40
    assert 80 < during[0] < 180 and 80 < during[2] < 180


def test_render_facade_hands_remotion_settings_only_to_element_timelines(tmp_path) -> None:
    from astrid.core.pack.entrypoint import canonical_runtime_entrypoint

    with canonical_runtime_entrypoint("rendering.render"):
        from astrid.packs.rendering.actions.render import run as render_run

    config = {"rendering.remotion": {"composition_id": "TimelineComposition", "project_dir": "/srv/remotion"}}
    with_card = tmp_path / "card.json"
    with_card.write_text(json.dumps(_timeline(_card("a", 1))))
    media_only = tmp_path / "media.json"
    media_only.write_text(json.dumps(_timeline()))
    assert render_run._with_element_pass_config(config, with_card)["rendering.ffmpeg"] == {
        "remotion": {"project_dir": "/srv/remotion"}}
    assert render_run._with_element_pass_config(config, media_only) == config


def test_generic_host_gives_hybrid_renders_the_remotion_runtime(tmp_path) -> None:
    from types import SimpleNamespace

    from astrid.core.execution.host_render_support import _remotion_selected

    record = SimpleNamespace(adapter=SimpleNamespace(remotion="selected"))
    with_card = tmp_path / "card.json"
    with_card.write_text(json.dumps(_timeline(_card("a", 1))))
    media_only = tmp_path / "media.json"
    media_only.write_text(json.dumps(_timeline()))
    assert _remotion_selected(record, {"selector": "rendering.ffmpeg", "timeline": str(with_card)}) is True
    assert _remotion_selected(record, {"selector": "rendering.ffmpeg", "timeline": str(media_only)}) is False
    assert _remotion_selected(record, {"selector": "rendering.remotion", "timeline": str(media_only)}) is True
