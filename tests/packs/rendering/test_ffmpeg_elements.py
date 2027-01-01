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
from astrid.packs.rendering.rendering.renderers.ffmpeg.command import (
    RenderCommandInputs,
    build_filter_graph,
)
from astrid.packs.rendering.rendering.renderers.ffmpeg.support import structural_reasons

FPS = 10


@pytest.fixture
def registered_chapter_card(monkeypatch):
    """The synthetic card fixture has a real Remotion-backed declaration."""
    from astrid.packs.rendering.rendering.renderers.remotion import run as remotion

    load = remotion._effect_registry_for_assets

    def with_card(*args, **kwargs):
        effects, aliases = load(*args, **kwargs)
        return effects, {**aliases, "chapter-card": "text-card"}

    monkeypatch.setattr(remotion, "_effect_registry_for_assets", with_card)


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
def element_env(tmp_path, monkeypatch, registered_chapter_card):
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


def test_routing_takes_the_hybrid_path_for_element_only_refusals(registered_chapter_card, monkeypatch) -> None:
    find = elements._ElementLookup.find
    resolved = []

    def record_lookup(self, clip):
        resolved.append(clip["id"])
        return find(self, clip)

    monkeypatch.setattr(elements._ElementLookup, "find", record_lookup)
    assert choose_renderer(_timeline(), remotion_ok=True) == ("rendering.ffmpeg", None)
    assert choose_renderer(_timeline(_card("a", 1)), remotion_ok=True) == ("rendering.ffmpeg", None)
    assert resolved == ["a"]


def test_routing_keeps_remotion_for_other_refusals(registered_chapter_card) -> None:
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
    assert choose_renderer(nothing, remotion_ok=True) == ("rendering.ffmpeg", None)

    text_under_card = _timeline(_card("a", 1), extra_clips=(
        {"id": "caption", "track": "video2", "clipType": "text", "at": 0, "hold": 3,
         "text": {"content": "Under"}},))
    text_under_card["tracks"].insert(2, {"id": "video2", "kind": "visual", "label": "Captions"})
    selector, reason = choose_renderer(text_under_card, remotion_ok=True)
    assert selector == "rendering.remotion"
    assert "lies under element clip 'a'" in "; ".join(structural_reasons(text_under_card, allow_elements=True))


def test_without_remotion_ffmpeg_refuses_naming_the_element_clips(tmp_path, monkeypatch, registered_chapter_card) -> None:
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
def test_ffmpeg_backend_composes_element_intermediate(tmp_path, monkeypatch, registered_chapter_card) -> None:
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

    resolve = elements.resolve_element_clips

    def resolve_then_evict(*args, **kwargs):
        resolved, records = resolve(*args, **kwargs)
        key = records[0]["cache_key"]
        # A concurrent cache user can evict after resolution, before FFmpeg
        # opens its inputs. The existing pixel assertions must still pass.
        with monkeypatch.context() as limits:
            limits.setattr(elements, "WINDOW_CACHE_MAX_ENTRIES", 0)
            assert elements._WindowCache().read(key, tmp_path / "another-consumer.mov")
        assert not (elements.cache_root() / key).exists()
        return resolved, records

    monkeypatch.setattr(elements, "resolve_element_clips", resolve_then_evict)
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


def test_generic_host_gives_hybrid_renders_the_remotion_runtime(tmp_path, registered_chapter_card) -> None:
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



# -- CR-2: qualified pack dispatch and the shared runner --------------------

from tests.packs.rendering import test_python_element_adapter as fixture_pack
from tests.packs.rendering.test_python_element_adapter import pack, workspace


def test_python_remotion_overlap_refused_before_render(pack, workspace, monkeypatch, registered_chapter_card) -> None:
    timeline = fixture_pack._element_only_timeline(
        _card("chapter", 1, hold=2), fixture_pack._clip("square", 2),
    )
    timeline["tracks"] = [{"id": "titles", "kind": "visual", "label": "Titles"}]
    monkeypatch.setattr(ffmpeg_run, "_element_runtime_problem", lambda: None)
    request = fixture_pack._request(workspace, timeline, assets={"assets": {}})
    report = ffmpeg_run.support(request, workspace=workspace)
    assert not report.supported
    assert any("different renderers" in reason and "'chapter'" in reason and "'square'" in reason
               and "another track" in reason for reason in report.reasons), report.reasons
    with pytest.raises(ValueError, match="another track"):
        elements.element_windows(timeline, elements.clip_adapter)
    selector, reason = choose_renderer(timeline, remotion_ok=True)
    assert selector == "rendering.ffmpeg"
    assert reason and "different renderers" in reason and "another track" in reason

    timeline["tracks"].insert(0, {"id": "overlay", "kind": "visual", "label": "Overlay"})
    timeline["clips"][1]["track"] = "overlay"
    request = fixture_pack._request(workspace, timeline, assets={"assets": {}})
    report = ffmpeg_run.support(request, workspace=workspace)
    assert report.supported, report.reasons
    assert choose_renderer(timeline, remotion_ok=True) == ("rendering.ffmpeg", None)


def test_routing_keeps_ffmpeg_for_python_and_media_entrance(pack, workspace) -> None:
    timeline = fixture_pack._timeline(fixture_pack._clip("square", 2))
    timeline["clips"][0]["entrance"] = {"type": "fade", "duration": 0.3}
    for remotion_ok in (True, False):
        selector, reason = choose_renderer(timeline, remotion_ok=remotion_ok)
        assert selector == "rendering.ffmpeg"
        assert reason and "entrance" in reason
    report = ffmpeg_run.support(fixture_pack._request(workspace, timeline), workspace=workspace)
    assert not report.supported
    assert any("'base'" in reason and "entrance" in reason for reason in report.reasons), report.reasons


def test_cr2_duplicate_renderer_claim(tmp_path) -> None:
    from astrid.core.rendering.registry import (
        ClipRendererClaim,
        ClipRendererRegistry,
        RendererRegistryError,
    )

    registry = ClipRendererRegistry()
    registry.claim(ClipRendererClaim("fixture.draw", "pack", tmp_path / "first"))
    with pytest.raises(RendererRegistryError, match="duplicate clip renderer claim 'fixture.draw'"):
        registry.claim(ClipRendererClaim("fixture.draw", "pack", tmp_path / "second"))
    assert registry.resolve("fixture.draw").root == tmp_path / "first"
    with pytest.raises(RendererRegistryError, match="duplicate clip renderer claim 'remotion'"):
        registry.claim(ClipRendererClaim("remotion", "pack", tmp_path))


def _cr2_mixed(pack, same_track=False):
    fixture_pack._declare_renderer(pack, "green")
    # Keep two distinct renderer claims, one qualified and one built-in Python.
    manifest = pack / "rendering/elements/effects/py-short/element.yaml"
    manifest.write_text(fixture_pack._element_yaml("py-short", "render"))
    timeline = fixture_pack._element_only_timeline(
        fixture_pack._clip("green", 0, track="video"),
        fixture_pack._clip("blue", 0, clip_type="py-short",
                           track="video" if same_track else "titles"),
    )
    if not same_track:
        timeline["tracks"].insert(0, {"id": "titles", "kind": "visual", "label": "Titles"})
    return timeline


def test_cr2_cross_renderer_overlap_refused_before_dispatch(pack, workspace, monkeypatch) -> None:
    timeline = _cr2_mixed(pack, same_track=True)
    reasons = structural_reasons(timeline, allow_elements=True)
    assert any("different renderers" in r and "'green'" in r and "'blue'" in r for r in reasons), reasons
    request = fixture_pack._request(workspace, timeline, assets={"assets": {}})
    report = ffmpeg_run.support(request, workspace=workspace)
    assert not report.supported
    assert any("different renderers" in r for r in report.reasons)

    def unexpected(*args, **kwargs):
        pytest.fail("overlapping different renderers dispatched")

    monkeypatch.setattr(elements, "_render_with_python", unexpected)
    monkeypatch.setattr(elements, "_render_with_remotion", unexpected)
    with pytest.raises(ValueError, match="different renderers"):
        elements.resolve_element_clips(request, workspace=workspace, timeline_data=timeline,
                                       assets={"assets": {}}, config={})


def test_cr2_cross_track_overlay_renders(pack, workspace, monkeypatch) -> None:
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg unavailable")
    timeline = _cr2_mixed(pack)
    monkeypatch.setattr(ffmpeg_run, "_element_runtime_problem",
                        lambda: pytest.fail("pack-only render consulted Remotion"))
    request = fixture_pack._request(workspace, timeline, assets={"assets": {}})
    report = ffmpeg_run.support(request, workspace=workspace)
    assert report.supported, report.reasons
    result = ffmpeg_run._protocol_render(request, workspace=workspace)
    windows = result.backend_fragments[ffmpeg_run.BACKEND_ID]["element_windows"]
    assert {tuple(w["clip_ids"]) for w in windows} == {("green",), ("blue",)}
    frame = fixture_pack._frame(workspace / "outputs/out.mp4", 0.5)
    outside = fixture_pack._rgb(frame, 150, 80)
    overlap = fixture_pack._rgb(frame, 34, 20)
    assert outside[1] > 220 and outside[2] < 20, outside
    assert overlap[0] < 30 and 90 < overlap[1] < 170 and 90 < overlap[2] < 170, overlap


def test_cr2_check_version_controls_cache(pack, workspace, tmp_path) -> None:
    import os

    from astrid.core.pack.identity import pack_digest

    tool = tmp_path / "stand-in-renderer"
    tool.write_text("#!/bin/sh\nprintf 'tool 1\\n'\n")
    tool.chmod(0o700)
    source = f"""
import subprocess
from pathlib import Path

def check():
    return subprocess.check_output([{str(tool)!r}], text=True).strip()

def render(job):
    marker = Path(job.params["marker"])
    with marker.open("a") as stream:
        stream.write("render\\n")
    for _ in range(job.frame_count):
        yield bytes((0, 255, 0, 255)) * (job.width * job.height)
"""
    fixture_pack._declare_renderer(pack, "versioned", source=source)
    marker = tmp_path / "renders"
    timeline = fixture_pack._element_only_timeline(
        fixture_pack._clip("versioned", 0, track="video", marker=str(marker)),
    )
    digest = pack_digest(pack)
    first = fixture_pack._resolve(workspace, timeline, {"assets": {}})[1][0]
    second = fixture_pack._resolve(workspace, timeline, {"assets": {}})[1][0]
    assert not first["cache_hit"] and second["cache_hit"]
    assert first["cache_key"] == second["cache_key"]
    assert marker.read_text().splitlines() == ["render"]
    tool.write_text("#!/bin/sh\nprintf 'tool 2\\n'\n")
    assert os.access(tool, os.X_OK)
    assert pack_digest(pack) == digest
    third = fixture_pack._resolve(workspace, timeline, {"assets": {}})[1][0]
    assert not third["cache_hit"] and third["cache_key"] != first["cache_key"]
    assert marker.read_text().splitlines() == ["render", "render"]


def test_cr2_wrong_frame_count_names_qualified_renderer(pack, workspace) -> None:
    from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter

    fixture_pack._declare_renderer(pack, "short", source="""
def render(job):
    for _ in range(job.frame_count - 1):
        yield bytes(job.width * job.height * 4)
""")
    timeline = fixture_pack._element_only_timeline(fixture_pack._clip("short-clip", 0, track="video"))
    with pytest.raises(python_adapter.PythonAdapterError, match="py_fixture.short.*short-clip.*9 of 10"):
        fixture_pack._resolve(workspace, timeline, {"assets": {}})
    assert not list((workspace.parent / "cache").glob("*.mov"))
    assert not list((workspace.parent / "cache").rglob("*.mov"))


def test_cr2_wrong_video_source_rate_refused(pack, workspace) -> None:
    from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter

    source = fixture_pack.PACK_RENDERER_ENTRY.replace("str(job.fps)", "str(job.fps * 2)")
    assert source != fixture_pack.PACK_RENDERER_ENTRY
    fixture_pack._declare_renderer(pack, "wrong_rate", source=source)
    timeline = fixture_pack._element_only_timeline(
        fixture_pack._clip("rate-clip", 0, track="video", mode="mov"),
    )
    with pytest.raises(python_adapter.PythonAdapterError, match="py_fixture.wrong_rate.*rate-clip") as caught:
        fixture_pack._resolve(workspace, timeline, {"assets": {}})
    assert "source frame rate 20 differs from requested 10 fps" in str(caught.value)
    assert not list((workspace.parent / "cache").glob("*.mov"))
    assert not list((workspace.parent / "cache").rglob("*.mov"))


@pytest.mark.parametrize("mode", ["stream", "png"])
def test_cr2_reports_live_stream_and_file_progress(pack, workspace, monkeypatch, tmp_path, mode) -> None:
    from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter

    source = """
import time
from PIL import Image

def render(job):
    image = Image.new("RGBA", (job.width, job.height), (0, 255, 0, 255))
    if job.params["mode"] == "png":
        for i in range(job.frame_count):
            image.save(job.scratch / f"frame_{i:04d}.png")
            time.sleep(0.25)
        return None
    def stream():
        for i in range(job.frame_count):
            yield image
            time.sleep(0.25)
    return stream()
"""
    fixture_pack._declare_renderer(pack, "progress", source=source)
    progress_path = tmp_path / ".astrid-progress.json"
    monkeypatch.setenv("ASTRID_PROGRESS_PATH", str(progress_path))
    original = python_adapter._publish_progress
    observations = []

    def spy(done, total):
        original(done, total)
        payload = json.loads(progress_path.read_text())
        assert (payload["current"], payload["total"]) == (done, total)
        observations.append(done)

    monkeypatch.setattr(python_adapter, "_publish_progress", spy)
    timeline = fixture_pack._element_only_timeline(
        fixture_pack._clip("progress", 0, track="video", hold=0.5, mode=mode),
    )
    fixture_pack._resolve(workspace, timeline, {"assets": {}})
    assert observations[0] == 0 and observations[-1] == 5
    assert observations == sorted(observations)
    assert any(0 < done < 5 for done in observations), observations


@pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancel"])
def test_cr2_owned_renderer_child_stops(pack, workspace, monkeypatch, tmp_path, cancel) -> None:
    import sys
    import time

    from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter

    if sys.platform not in {"darwin", "linux"}:
        pytest.skip("Linux/macOS process-tree witness")
    pidfile = tmp_path / "renderer-child.pid"
    source = """
import subprocess
import sys
import time
from pathlib import Path

def render(job):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    Path(job.params["pidfile"]).write_text(str(child.pid))
    yield bytes(job.width * job.height * 4)
    time.sleep(60)
"""
    fixture_pack._declare_renderer(pack, "tree", source=source, timeout=3.0)
    if cancel:
        def interrupt(done, total):
            if done and pidfile.is_file():
                raise KeyboardInterrupt
        monkeypatch.setattr(python_adapter, "_publish_progress", interrupt)
    timeline = fixture_pack._element_only_timeline(
        fixture_pack._clip("tree-clip", 0, track="video", pidfile=str(pidfile)),
    )
    if cancel:
        with pytest.raises(KeyboardInterrupt):
            fixture_pack._resolve(workspace, timeline, {"assets": {}})
    else:
        with pytest.raises(python_adapter.PythonAdapterError, match="py_fixture.tree.*timed out"):
            fixture_pack._resolve(workspace, timeline, {"assets": {}})
    assert pidfile.is_file(), "renderer must actually have started its child"
    pid = int(pidfile.read_text())
    deadline = time.monotonic() + 5.0
    while True:
        status = subprocess.run(["ps", "-p", str(pid), "-o", "stat="],
                                capture_output=True, text=True, check=False)
        if not status.stdout.strip() or status.stdout.strip().startswith("Z"):
            break
        assert time.monotonic() < deadline, f"renderer child {pid} is still alive: {status.stdout}"
        time.sleep(0.05)
    assert not list((workspace.parent / "cache").glob("*.mov"))
    assert not list((workspace.parent / "cache").rglob("*.mov"))


def test_cr2_inherited_renderer_digest_is_reverified(pack, workspace, monkeypatch, tmp_path) -> None:
    from astrid.core.pack.identity import pack_digest
    from astrid.core.rendering.transport import _build_environment
    from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter

    entry, _ = fixture_pack._declare_renderer(pack, "retained")
    selected = "ASTRID_SELECTED_PACK_MAP"
    relocations = "ASTRID_VERIFIED_PACK_RELOCATIONS"
    map_value = json.dumps({"py_fixture": {"root": str(pack.resolve()), "source_digest": pack_digest(pack)}})
    monkeypatch.setenv(selected, map_value)
    monkeypatch.setenv(relocations, "{}")
    child = _build_environment(None)
    assert child[selected] == map_value and child[relocations] == "{}"
    admitted = python_adapter.admit_renderer_source(pack)
    assert admitted.source_digest == pack_digest(pack)
    entry.write_text(entry.read_text() + "\n# changed after host admission\n")
    with pytest.raises(python_adapter.PythonAdapterError, match="admitted capability source digest changed"):
        fixture_pack._direct_render(pack, workspace, fixture_pack._clip("changed", 0, track="video"),
                                    admission=admitted)
    monkeypatch.setenv(selected, "{}")
    with pytest.raises(ValueError, match="nonempty mapping"):
        python_adapter.admit_renderer_source(pack)
    other = tmp_path / "other_cr2"
    other.mkdir()
    (other / "pack.yaml").write_text("id: other_cr2\n")
    monkeypatch.setenv(selected, json.dumps({"other_cr2": {
        "root": str(other.resolve()), "source_digest": pack_digest(other),
    }}))
    with pytest.raises(ValueError, match="absent from the admitted selected pack map"):
        python_adapter.admit_renderer_source(pack)
