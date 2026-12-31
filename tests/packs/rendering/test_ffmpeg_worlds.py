"""CR-4: assembled worlds, chosen runtime requirements and capture parity."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.execution.host_render_support import _remotion_selected, _route_omitted_selector
from astrid.core.rendering.contracts import SCHEMA_VERSION, RenderRequest
from astrid.core.rendering.worlds import BUNDLE_SURFACE_SOURCE
from astrid.core.rendering.routing import choose_renderer, remotion_requirements
from astrid.packs.rendering.rendering.renderers.ffmpeg import elements
from astrid.packs.rendering.rendering.renderers.ffmpeg import run as ffmpeg
from astrid.packs.rendering.rendering.renderers.threejs import element as worlds
from astrid.packs.rendering.rendering.renderers.threejs import run as threejs
from tests.packs.rendering.test_live_scene_boundary import _package
from tests.packs.rendering.test_python_element_adapter import pack


def _world(clip_id="world", *, at=0, start=0, stop=1, speed=1, package=None):
    return {"id": clip_id, "track": "worlds", "clipType": worlds.CLIP_TYPE,
            "at": at, "from": start, "to": stop, "speed": speed,
            "app": {"liveScene": package or _package()}}


def _timeline(*, mixed=False):
    clips = [_world()]
    if mixed:
        clips.extend([
            {"id": "base", "track": "base", "clipType": "media", "asset": "source",
             "at": 0, "from": 0, "to": 2, "volume": 0},
            {"id": "title", "track": "titles", "clipType": "text", "at": 0.5,
             "hold": 1, "text": {"content": "World"}},
        ])
    return {"theme_overrides": {"visual": {"background": "#1a1a2e",
                "canvas": {"width": 320, "height": 180, "fps": 30}}},
            "tracks": [{"id": name, "kind": kind, "label": name}
                       for name, kind in (("titles", "visual"), ("worlds", "visual"),
                                          ("base", "visual"), ("audio", "audio"))],
            "clips": clips}


def _request(root, timeline, assets=None, **kwargs):
    root.mkdir(parents=True, exist_ok=True)
    (root / "timeline.json").write_text(json.dumps(timeline))
    (root / "assets.json").write_text(json.dumps(assets or {"assets": {}}))
    return RenderRequest(schema_version=SCHEMA_VERSION, timeline_path=str(root / "timeline.json"),
                         assets_registry_path=str(root / "assets.json"), output_name="out.mp4", **kwargs)


@pytest.mark.parametrize("mixed", [False, True])
def test_world_routes_to_ffmpeg_and_host_requests_capture(tmp_path, mixed):
    timeline = _timeline(mixed=mixed)
    assert choose_renderer(timeline, remotion_ok=True) == ("rendering.ffmpeg", None)
    assert choose_renderer(timeline, remotion_ok=False) == ("rendering.ffmpeg", None)
    request = _request(tmp_path, timeline)
    selection = {"chosen_by": "host", "remotion_ok": None}
    assert _route_omitted_selector(selection, request.timeline_path)
    assert selection["selector"] == "rendering.ffmpeg"
    record = SimpleNamespace(adapter=SimpleNamespace(remotion="selected"))
    assert _remotion_selected(record, {"selector": "rendering.ffmpeg", "timeline": request.timeline_path})
    assert "'world'" in remotion_requirements(timeline, "rendering.ffmpeg")[0]
    assert elements.renderer_for(timeline["clips"][0]) == worlds.CLAIM


@pytest.mark.parametrize("mixed", [False, True])
def test_cli_world_handoff_reaches_host_ffmpeg_selection(tmp_path, monkeypatch, capsys, mixed):
    from tests.test_generic_host import _selected_render_host
    from tests.v10.test_domain_cli_projects_timelines import _FakeClient, _run

    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir(mode=0o700)
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(runtime_root))
    host = _selected_render_host(tmp_path, monkeypatch, remotion_ok=True)

    class Client(_FakeClient):
        def invoke_result(self, capability_id, **kwargs):
            assert capability_id == "rendering.render"
            assert kwargs["inputs"] == {"timeline_ref": "main"}
            host.run(timeline=_timeline(mixed=mixed))
            return super().invoke_result(capability_id, **kwargs)

    assert _run("timelines", ["render", "main", "--project", "demo", "--json"], client=Client()) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    assert host.child_argv()[:2] == ["--selector", "rendering.ffmpeg"]


@pytest.mark.parametrize("kind", ["world", "mixed", "python"])
def test_export_uses_selected_renderer_requirements(tmp_path, monkeypatch, pack, kind):
    from astrid.core.rendering import remotion_runtime
    from astrid.packs.rendering.actions.render import task_adapter
    from tests.packs.rendering.test_render_export_task_adapter import _task
    from tests.packs.rendering.test_python_element_adapter import _clip

    (tmp_path / "render-project").mkdir()
    task = _task(root=tmp_path)
    timeline = _timeline(mixed=kind == "mixed")
    if kind == "python":
        timeline["clips"] = [_clip("square", 0)]
    task.spec["timeline_snapshot"]["config"] = timeline
    calls = []
    captured = {}

    def runtime(**kwargs):
        assert kind != "python", "A Python-only film must not probe Remotion"
        calls.append(kwargs)
        return SimpleNamespace(available=True, project_dir=tmp_path / "remotion", reason=None)

    def execute(request, registry):
        captured.update(request.inputs)
        output = Path(request.out) / request.inputs["output_name"]
        output.write_bytes(b"\x00\x00\x00\x18ftyp")
        return SimpleNamespace(ok=True, error=None, payload={}, outputs={"video": output})

    monkeypatch.setattr(remotion_runtime, "remotion_runtime_status", runtime)
    monkeypatch.setattr(task_adapter, "run_executor", execute)
    monkeypatch.setattr(task_adapter, "load_default_registry", lambda: object())
    manifest = task_adapter.execute_render_export_task(task=task, staging_dir=tmp_path / "staging")
    assert captured["selector"] == manifest["inputs"]["selector"] == "rendering.ffmpeg"
    assert bool(calls) is (kind != "python")
    assert ("backend_config" in captured) is (kind != "python")


def test_explicit_ffmpeg_checks_windows_while_omitted_selection_checks_fallback(tmp_path):
    timeline = _timeline(mixed=True)
    timeline["clips"] = [timeline["clips"][1]]
    timeline["clips"][0]["entrance"] = {"type": "fade", "duration": 0.2}
    request = _request(tmp_path, timeline)
    record = SimpleNamespace(adapter=SimpleNamespace(remotion="selected"))
    assert not _remotion_selected(record, {"selector": "rendering.ffmpeg", "timeline": request.timeline_path})
    selection = {"chosen_by": "host", "remotion_ok": None}
    assert _route_omitted_selector(selection, request.timeline_path)
    selection["remotion_ok"] = True
    assert _route_omitted_selector(selection, request.timeline_path)
    assert selection["selector"] == "rendering.remotion"


def test_unsupported_world_film_refuses_before_capture(tmp_path, monkeypatch):
    timeline = _timeline(mixed=True)
    timeline["clips"][1]["entrance"] = {"type": "fade", "duration": 0.2}
    with pytest.raises(ValueError, match="No renderer") as caught:
        choose_renderer(timeline, remotion_ok=True)
    assert "'world'" in str(caught.value) and worlds.CLIP_TYPE in str(caught.value)
    assert "entrance" in str(caught.value) and "Recovery:" in str(caught.value)
    timeline["clips"] = [{"id": "unknown", "track": "worlds", "clipType": "missing-effect", "at": 0, "hold": 1}]
    with pytest.raises(ValueError, match="unknown.*missing-effect.*Recovery:"):
        choose_renderer(timeline, remotion_ok=True)


@pytest.mark.parametrize("review,alpha", [(True, False), (False, True), (True, True)])
def test_world_review_and_alpha_are_supported_by_assembly(tmp_path, monkeypatch, review, alpha):
    # CR-8 retires CR-4's temporary recovery to the whole-film renderer: the
    # same assembly path now owns review, alpha, and their combination.
    timeline = _timeline()
    if alpha:
        timeline["metadata"] = {"astrid_layer": {"alpha": True, "z": 1}}
    request = _request(tmp_path, timeline, metadata={"review": "{}"} if review else {})
    monkeypatch.setattr(ffmpeg, "_element_runtime_problem", lambda: None)
    report = ffmpeg.support(request, workspace=tmp_path)
    assert report.supported, report.reasons
    assert report.backend == "rendering.ffmpeg"
    assert report.features["element_pass"] is True

    # Accepting the output modes never bypasses world validation.
    timeline["clips"][0]["app"]["liveScene"]["revision"] = "sha256:" + "0" * 64
    invalid = _request(tmp_path, timeline, metadata=request.metadata)
    invalid_report = ffmpeg.support(invalid, workspace=tmp_path)
    assert not invalid_report.supported
    assert any("revision" in reason for reason in invalid_report.reasons)


def test_world_capture_uses_existing_window_composition_and_server_project(tmp_path, monkeypatch):
    timeline = _timeline()
    timeline["clips"] = [_world(at=2, start=60, stop=64, speed=2)]
    window = elements.element_windows(timeline, lambda clip: elements.clip_adapter(clip))[0]
    sub = elements.window_timeline(timeline, window)
    original = _request(tmp_path, timeline)
    captured = {}

    def capture(request, *, workspace, _settings):
        captured.update(request=request, settings=_settings,
                        timeline=threejs._window_timeline(json.loads(Path(request.timeline_path).read_text()), request))
        output = workspace / "out.mov"
        output.write_bytes(b"capture")
        return SimpleNamespace(video=SimpleNamespace(path="out.mov"))

    monkeypatch.setattr(threejs, "resolve_remotion_project_dir", lambda: tmp_path / "server-project")
    monkeypatch.setattr(threejs, "_protocol_render", capture)
    output = worlds.render_window(original, sub, workspace=tmp_path / "window",
                                  config={"project_dir": "/caller/project", "theme_path": str(tmp_path / "theme.json")})
    assert output.read_bytes() == b"capture"
    clip = captured["timeline"]["clips"][0]
    assert (clip["at"], clip["from"], clip["to"], clip["speed"]) == (0, 60, 64, 2)
    assert captured["timeline"]["metadata"]["astrid_layer"]["alpha"] is True
    assert captured["request"].window is None
    assert captured["request"].assets_registry_path is None
    assert captured["request"].backend_config == {}
    assert captured["settings"].project_dir == tmp_path / "server-project"
    assert captured["settings"].theme_path == tmp_path / "theme.json"
    assert threejs.THREE_COMPOSITION_ID == "ThreeTimelineComposition"


def test_world_cache_binds_verified_package_and_capture_sources(tmp_path, monkeypatch):
    timeline = _timeline()
    calls = []
    renderer = ["capture-v1"]
    monkeypatch.setattr(elements, "cache_root", lambda: tmp_path / "cache")
    monkeypatch.setattr(worlds, "renderer_digest", lambda: renderer[0])

    def capture(request, sub, *, workspace, config):
        calls.append(copy.deepcopy(sub))
        workspace.mkdir(parents=True, exist_ok=True)
        output = workspace / "window.mov"
        output.write_bytes(b"world")
        return output

    monkeypatch.setattr(worlds, "render_window", capture)

    def resolve(config):
        request = _request(tmp_path, config)
        return elements.resolve_element_clips(request, workspace=tmp_path / "work", timeline_data=config,
                                              assets={"assets": {}}, config={})[-1][0]

    first = resolve(timeline)
    assert not first["cache_hit"]
    assert resolve(timeline)["cache_hit"]
    title_edit = copy.deepcopy(timeline)
    title_edit["clips"].append({"id": "title", "track": "titles", "clipType": "text", "at": 0,
                                "hold": 1, "text": {"content": "Edited outside the world"}})
    assert resolve(title_edit)["cache_key"] == first["cache_key"]
    changed = copy.deepcopy(timeline)
    changed["clips"][0]["app"]["liveScene"] = _package("<html>new world</html>")
    assert resolve(changed)["cache_key"] != first["cache_key"]
    renderer[0] = "capture-v2"
    assert resolve(timeline)["cache_key"] != first["cache_key"]
    corrupt = copy.deepcopy(timeline)
    corrupt["clips"][0]["app"]["liveScene"]["html"] = "tampered"
    with pytest.raises(ValueError):
        resolve(corrupt)
    assert len(calls) == 3


def test_world_capture_digest_covers_composition_and_threejs_tree(tmp_path, monkeypatch):
    project = tmp_path / "project"
    (project / "src").mkdir(parents=True)
    (project / "package-lock.json").write_text("{}")
    composition = project / "src" / "ThreeTimelineComposition.tsx"
    composition.write_text("first composition")
    source = tmp_path / "threejs"
    source.mkdir()
    capture = source / "run.py"
    capture.write_text("first capture")
    monkeypatch.setattr(threejs, "resolve_remotion_project_dir", lambda: project)
    monkeypatch.setattr(threejs, "__file__", str(capture))
    initial = worlds.renderer_digest()
    composition.write_text("second composition")
    assert worlds.renderer_digest() != initial
    composition.write_text("first composition")
    capture.write_text("second capture")
    assert worlds.renderer_digest() != initial


def _surface_tree(root: Path, relative: str, *, surface="surface one", runtime="runtime one") -> Path:
    source = root / relative
    source.mkdir(parents=True, exist_ok=True)
    (source / "SceneSurface.tsx").write_text(surface)
    (source / "runtime.ts").write_text(runtime)
    return source


def test_world_frames_follow_selected_surface_runtime_and_admitted_producer(tmp_path, monkeypatch):
    from astrid.core.rendering import worlds as ownership

    timeline = _timeline()
    calls = []
    projects = {name: tmp_path / name / "remotion" for name in ("a", "b")}
    for name, project in projects.items():
        (project / "src").mkdir(parents=True)
        _surface_tree(project.parent, BUNDLE_SURFACE_SOURCE)
    selected = ["a"]
    producer = tmp_path / "producer"
    producer_surface = _surface_tree(producer, "ui/threejs-live-editor", surface="owner surface")
    owners = [ownership.WorldsOwner("threejs_worlds", producer, "threejs",
                                    "ui/threejs-live-editor/SceneSurface.tsx")]
    monkeypatch.setattr(elements, "cache_root", lambda: tmp_path / "cache")
    monkeypatch.setattr(elements, "worlds_owner", lambda: owners[0])
    monkeypatch.setattr(threejs, "resolve_remotion_project_dir", lambda: projects[selected[0]])

    def capture(request, sub, *, workspace, config):
        calls.append(sub)
        workspace.mkdir(parents=True, exist_ok=True)
        output = workspace / "window.mov"
        output.write_bytes(b"world")
        return output

    monkeypatch.setattr(worlds, "render_window", capture)

    def resolve():
        request = _request(tmp_path, timeline)
        return elements.resolve_element_clips(request, workspace=tmp_path / "work", timeline_data=timeline,
                                              assets={"assets": {}}, config={})[-1][0]

    first = resolve()
    assert not first["cache_hit"]
    warm = resolve()
    assert warm["cache_hit"] and warm["cache_key"] == first["cache_key"] and len(calls) == 1

    def changed(edit):
        edit()
        row = resolve()
        assert not row["cache_hit"] and row["cache_key"] != first["cache_key"], "changed input reused a frame"
        return row

    def restore(path, text):
        path.write_text(text)
        row = resolve()
        assert row["cache_hit"] and row["cache_key"] == first["cache_key"]

    imported = projects["a"].parent / BUNDLE_SURFACE_SOURCE
    changed(lambda: (imported / "runtime.ts").write_text("runtime two"))
    restore(imported / "runtime.ts", "runtime one")
    changed(lambda: (imported / "SceneSurface.tsx").write_text("surface two"))
    restore(imported / "SceneSurface.tsx", "surface one")
    changed(lambda: (producer_surface / "runtime.ts").write_text("runtime two"))
    restore(producer_surface / "runtime.ts", "runtime one")
    # A second root with identical bytes shares frames; different bytes do not.
    selected[0] = "b"
    row = resolve()
    assert row["cache_hit"] and row["cache_key"] == first["cache_key"]
    (projects["b"].parent / BUNDLE_SURFACE_SOURCE / "runtime.ts").write_text("other")
    assert resolve()["cache_key"] != first["cache_key"]
    selected[0] = "a"
    assert resolve()["cache_hit"]
    captured = len(calls)
    # The imported surface vanishing from the project changes the frame identity too.
    changed(lambda: shutil.rmtree(imported))
    assert len(calls) == captured + 1
    # Without an admitted producer nothing is looked up or captured.
    owners[0] = None
    with pytest.raises(ValueError, match=r"no capture owner.*Restore"):
        resolve()
    assert len(calls) == captured + 1


def test_python_only_film_renders_without_remotion(tmp_path, monkeypatch, pack):
    from tests.packs.rendering.test_python_element_adapter import _clip

    timeline = _timeline()
    timeline["clips"] = [_clip("square", 0)]
    request = _request(tmp_path, timeline)

    def unavailable():
        raise AssertionError("Python-only film asked for Remotion")

    monkeypatch.setattr(ffmpeg, "_element_runtime_problem", unavailable)
    assert choose_renderer(timeline, remotion_ok=False) == ("rendering.ffmpeg", None)
    assert remotion_requirements(timeline, "rendering.ffmpeg") == []
    assert not _route_omitted_selector({"chosen_by": "host", "remotion_ok": False}, request.timeline_path)
    result = ffmpeg._protocol_render(request, workspace=tmp_path)
    assert (tmp_path / result.video.path).is_file()
    assert result.video.duration_frames == 30


@pytest.mark.parametrize("background", [None, "#1a1a2e"])
def test_empty_ffmpeg_film_is_one_frame_of_theme_background(tmp_path, background):
    timeline = _timeline()
    timeline["clips"] = []
    timeline["theme_overrides"]["visual"].pop("background")
    if background:
        timeline["theme_overrides"]["visual"]["color"] = {"bg": background}
    request = _request(tmp_path, timeline)
    assert choose_renderer(timeline, remotion_ok=False) == ("rendering.ffmpeg", None)
    result = ffmpeg._protocol_render(request, workspace=tmp_path)
    assert result.video.duration_frames == 1
    from tests.packs.rendering.test_live_scene_composition import _rgb_frame

    pixels = _rgb_frame(tmp_path / result.video.path, 0)
    assert tuple(pixels[:3]) == pytest.approx((26, 26, 46) if background else (5, 8, 20), abs=3)


def test_world_window_alpha_is_assembled_over_theme_at_its_authored_frames(tmp_path, monkeypatch):
    import subprocess

    from tests.packs.rendering.test_live_scene_composition import _rgb_frame

    timeline = _timeline()
    timeline["clips"] = [_world(at=0.5, start=2, stop=3)]
    captured = []

    def capture(request, sub, *, workspace, config):
        captured.append(sub)
        workspace.mkdir(parents=True, exist_ok=True)
        output = workspace / "world.mov"
        subprocess.run([
            "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
            "color=blue@0.5:s=320x180:r=30:d=1,format=rgba", "-c:v", "prores_ks",
            "-profile:v", "4", "-pix_fmt", "yuva444p10le", str(output),
        ], check=True, capture_output=True)
        return output

    monkeypatch.setattr(elements, "cache_root", lambda: tmp_path / "cache")
    monkeypatch.setattr(worlds, "renderer_digest", lambda: "capture-fixture")
    monkeypatch.setattr(worlds, "render_window", capture)
    monkeypatch.setattr(ffmpeg, "_element_runtime_problem", lambda: None)
    result = ffmpeg._protocol_render(_request(tmp_path, timeline), workspace=tmp_path)
    output = tmp_path / result.video.path
    assert result.video.duration_frames == 45
    assert (captured[0]["clips"][0]["at"], captured[0]["clips"][0]["from"]) == (0, 2)
    assert tuple(_rgb_frame(output, 14)[:3]) == pytest.approx((26, 26, 46), abs=3)
    assert tuple(_rgb_frame(output, 15)[:3]) == pytest.approx((13, 13, 150), abs=5)
    assert tuple(_rgb_frame(output, 44)[:3]) == pytest.approx((13, 13, 150), abs=5)


@pytest.mark.integration
@pytest.mark.timeout(600)
@pytest.mark.parametrize("audio_speed", [1, 1.5])
def test_assembled_world_pixel_cut_and_audio_parity(tmp_path, monkeypatch, remotion_runtime_environment, audio_speed):
    """The assembled artifact matches the independent whole-film three.js path."""
    import hashlib
    import math
    import subprocess

    import numpy as np

    from astrid.core.rendering.errors import RendererUnsupportedError
    from astrid.core.rendering.service import RenderService
    from tests.packs.rendering._helpers import _execution_env, _probe
    from tests.packs.rendering.test_live_scene_composition import _pulse, _rgb_frame, _three_html

    package = _package(_three_html())
    timeline = _timeline()
    timeline["clips"] = [
        _world("red", at=0, start=63, stop=64, package=package),
        _world("blue", at=1, start=65, stop=65.5, package=package),
        _world("rate-and-cut", at=2, start=63, stop=65, speed=2, package=package),
        {"id": "pulse", "track": "audio", "clipType": "media", "asset": "pulse",
         "at": 0.35, "from": 1, "to": 2, "speed": audio_speed, "volume": 1},
    ]
    pulse = tmp_path / "pulse.wav"
    _pulse(pulse)
    assets = {"assets": {"pulse": {"object_id": "pulse-object", "media_type": "audio/wav",
              "digest": "sha256:" + hashlib.sha256(pulse.read_bytes()).hexdigest()}}}
    request = _request(tmp_path, timeline, assets, materialized_root=str(tmp_path),
                       materialized_objects={"pulse-object": str(pulse)})
    monkeypatch.setattr(elements, "cache_root", lambda: tmp_path / "world-cache")
    assembled = tmp_path / "assembled.mp4"
    legacy_workspace = tmp_path / "legacy-reference"
    legacy_workspace.mkdir()
    with _execution_env():
        # CR-8 makes the public selector an assembly alias. Use the retained
        # private capture implementation for an independent pre-cutover oracle;
        # invoking the selector on both sides would compare FFmpeg to itself.
        legacy = threejs._protocol_render(request.for_backend(threejs.BACKEND_ID), workspace=legacy_workspace)
        reference = legacy_workspace / legacy.video.path
        assert legacy.backend_fragments[threejs.BACKEND_ID]["renderer"] == "threejs"
        selected, reason = choose_renderer(timeline, remotion_ok=True)
        assert (selected, reason) == ("rendering.ffmpeg", None)
        try:
            RenderService().render(request, selector="rendering.threejs", out_path=assembled)
        except RendererUnsupportedError as exc:
            exc.add_note("Complete refusal reasons:\n" + json.dumps(exc.details.get("reasons", []), indent=2))
            raise
    for path in (reference, assembled):
        video = next(row for row in _probe(path)["streams"] if row["codec_type"] == "video")
        assert int(video["nb_read_frames"]) == 90
    psnr = {}
    # Both sides of the scene/source cuts, the empty gap and the speed change.
    for frame in (0, 14, 29, 30, 44, 45, 59, 60, 74, 75, 89):
        expected = np.frombuffer(_rgb_frame(reference, frame), dtype=np.uint8).astype(float)
        actual = np.frombuffer(_rgb_frame(assembled, frame), dtype=np.uint8).astype(float)
        assert actual.shape == expected.shape == (320 * 180 * 3,)
        mse = float(np.mean((actual - expected) ** 2))
        psnr[frame] = 100 if mse == 0 else 10 * math.log10(255 ** 2 / mse)
        assert psnr[frame] >= 40, {"frame": frame, "psnr": psnr[frame]}
    gap = _rgb_frame(assembled, 50)
    assert tuple(gap[:3]) == pytest.approx((26, 26, 46), abs=3)

    def onset(path):
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-ac", "1",
                              "-ar", "48000", "-f", "f32le", "-"],
                             check=True, capture_output=True).stdout
        pcm = np.frombuffer(raw, dtype="<f4")
        audible = np.flatnonzero(np.abs(pcm) > 0.03)
        assert len(audible) > 1000
        return int(audible[0]) / 48000

    expected_onset, actual_onset = onset(reference), onset(assembled)
    if audio_speed == 1:
        assert expected_onset == pytest.approx(0.55, abs=1 / 30)
    else:
        assert expected_onset == pytest.approx(0.35 + 0.2 / audio_speed, abs=1 / 30)
    assert actual_onset == pytest.approx(expected_onset, abs=1 / 30)
    provenance = json.loads(Path(str(assembled) + ".provenance.json").read_text())
    assert provenance["routing"]["resolved_backend"] == "rendering.ffmpeg"
    assert provenance["segments_v2"][0]["renderer"]["alias_chain"] == ["rendering.threejs", "rendering.ffmpeg"]
    windows = provenance["backend_fragments"]["rendering.ffmpeg"]["element_windows"]
    assert [row["clip_ids"] for row in windows] == [["red", "blue"], ["rate-and-cut"]]
    print(json.dumps({"psnr_db": psnr, "audio_speed": audio_speed,
                      "audio_offset_frames": abs(actual_onset - expected_onset) * 30,
                      "world_revision": package["revision"]}, sort_keys=True))


# --- TH-4: stage both packs through the approved bundled path ---------------

@pytest.fixture
def owner(monkeypatch, tmp_path):
    """Move the admitted state of the pack that declares live-scene capture.

    Real discovery runs once; each state only changes what the host is told is
    admitted or disabled, so every lookup below is a fresh resolution.
    """
    from astrid.core.pack import source_setup
    from astrid.core.rendering import worlds as ownership

    admitted = list(ownership.discover_pack_metadata())
    declared = next(row for row in admitted if row.id == "threejs_worlds")
    state_file = tmp_path / "pack-sources.json"
    monkeypatch.setenv(source_setup.SOURCE_STATE_ENV, str(state_file))

    def set_state(state):
        disabled = ["threejs_worlds"] if state == "disabled" else []
        state_file.write_text(json.dumps({"version": source_setup.SOURCE_STATE_VERSION,
                                          "active": {}, "cached": {}, "disabled": disabled}))
        rows = [row for row in admitted if state != "removed" or row.id != "threejs_worlds"]
        if state == "files-missing":
            hollow = tmp_path / "hollow"
            hollow.mkdir(exist_ok=True)
            rows = [SimpleNamespace(id=declared.id, pack=declared.pack, pack_dir=hollow)
                    if row is declared else row for row in rows]
        monkeypatch.setattr(ownership, "discover_pack_metadata", lambda: rows)

    set_state("selected")
    return set_state


def test_world_claim_resolves_only_while_its_selected_pack_is_active(owner):
    from astrid.core.rendering import worlds as ownership

    clip = _world()
    timeline = _timeline()

    def refused():
        with pytest.raises(ValueError, match=r"no capture owner.*threejs_worlds.*Restore.*saved world"):
            elements.clip_adapter(clip)
        lookup = elements._ElementLookup(None)
        assert "no capture owner" in elements.clip_resolution_problem(clip, lookup=lookup)
        with pytest.raises(ownership.WorldsUnavailable, match="Restore"):
            elements.renderer_for(clip)
        with pytest.raises(ValueError, match=r"No renderer.*'world'.*Restore"):
            choose_renderer(timeline, remotion_ok=True)
        with pytest.raises(ValueError, match=r"No renderer.*Restore"):
            remotion_requirements(timeline, "rendering.ffmpeg")

    assert elements.renderer_for(clip) == worlds.CLAIM
    assert elements.clip_adapter(clip) == worlds.CLAIM.id
    assert choose_renderer(timeline, remotion_ok=True) == ("rendering.ffmpeg", None)

    for state in ("disabled", "removed", "files-missing"):
        owner(state)
        refused()
        owner("selected")
        assert elements.renderer_for(clip) == worlds.CLAIM  # restored

    owner("removed")
    refused()
    owner("selected")
    assert choose_renderer(timeline, remotion_ok=True) == ("rendering.ffmpeg", None)


def test_legacy_threejs_selector_follows_the_same_owner(owner):
    timeline = _timeline()
    plain = _timeline()
    plain["clips"] = [{"id": "title", "track": "titles", "clipType": "text", "at": 0, "hold": 1,
                       "text": {"content": "Plain"}}]
    selected = remotion_requirements(timeline, "rendering.threejs")
    assert selected
    plain_requirements = remotion_requirements(plain, "rendering.threejs")
    for state in ("disabled", "removed"):
        owner(state)
        with pytest.raises(ValueError, match=r"No renderer.*'world'.*Restore"):
            remotion_requirements(timeline, "rendering.threejs")
        # The alias still serves films that carry no world.
        assert remotion_requirements(plain, "rendering.threejs") == plain_requirements
    owner("selected")
    assert remotion_requirements(timeline, "rendering.threejs") == selected


def test_missing_world_is_refused_before_cache_lookup_or_capture_even_when_warm(tmp_path, monkeypatch, owner):
    timeline = _timeline()
    calls = []
    monkeypatch.setattr(elements, "cache_root", lambda: tmp_path / "cache")
    monkeypatch.setattr(worlds, "renderer_digest", lambda: "capture-v1")

    def capture(request, sub, *, workspace, config):
        calls.append(sub)
        workspace.mkdir(parents=True, exist_ok=True)
        output = workspace / "window.mov"
        output.write_bytes(b"world")
        return output

    monkeypatch.setattr(worlds, "render_window", capture)

    def resolve():
        request = _request(tmp_path, timeline)
        return elements.resolve_element_clips(request, workspace=tmp_path / "work", timeline_data=timeline,
                                              assets={"assets": {}}, config={})[-1][0]

    assert not resolve()["cache_hit"]
    assert resolve()["cache_hit"]  # the cache is warm for this exact world
    assert len(calls) == 1

    touched = []
    cached_window = elements.cached_window
    monkeypatch.setattr(elements, "cached_window", lambda *a, **k: touched.append("cache"))
    for state in ("disabled", "removed"):
        owner(state)
        with pytest.raises(ValueError, match=r"no capture owner.*Restore"):
            resolve()
    assert touched == [] and len(calls) == 1

    # Restoring the owner serves the same warm window without a new capture.
    owner("selected")
    monkeypatch.setattr(elements, "cached_window", cached_window)
    assert resolve()["cache_hit"] and len(calls) == 1


def test_plain_two_d_film_exports_without_the_worlds_pack(tmp_path, monkeypatch, owner):
    from astrid.core.rendering import worlds as ownership

    owner("removed")

    def inventory_read():
        raise AssertionError("a film without worlds must not read pack inventory for capture")

    monkeypatch.setattr(ownership, "discover_pack_metadata", inventory_read)
    timeline = _timeline()
    timeline["clips"] = []
    assert choose_renderer(timeline, remotion_ok=False) == ("rendering.ffmpeg", None)
    assert remotion_requirements(timeline, "rendering.ffmpeg") == []
    result = ffmpeg._protocol_render(_request(tmp_path, timeline), workspace=tmp_path)
    assert (tmp_path / result.video.path).is_file()
    assert result.video.duration_frames == 1


REPO_ROOT = Path(__file__).resolve().parents[3]
DISTRIBUTION = REPO_ROOT / "astrid" / "packs"
EXAMPLE_PACK = REPO_ROOT / "tests" / "fixtures" / "renderer_packs" / "hello_renderer"


def _git(root: Path, *args: str) -> str:
    import subprocess

    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ).stdout.strip()


def _reviewed_bundle(work: Path) -> Path:
    """Author the reviewed one-level bundle: the extracted host plus its example child."""
    import shutil

    bundle = work / "bundle"
    (bundle / "subpacks").mkdir(parents=True)
    shutil.copytree(DISTRIBUTION / "threejs_worlds", bundle, dirs_exist_ok=True)
    shutil.copytree(EXAMPLE_PACK, bundle / "subpacks" / "hello_renderer")
    return bundle


def _release_source(tree: Path) -> tuple[Path, str]:
    """Publish one flat release tree as the bare Git source the release process reads."""
    import subprocess

    _git(tree, "init", "-b", "main")
    _git(tree, "config", "user.name", "TH-4 release")
    _git(tree, "config", "user.email", "th4@example.invalid")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-m", "flat release tree")
    commit = _git(tree, "rev-parse", "HEAD")
    bare = tree.parent / "released.git"
    subprocess.run(
        ["git", "clone", "--bare", str(tree), str(bare)],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return bare, commit


def test_both_packs_stage_through_the_approved_bundle_and_selection(tmp_path, monkeypatch):
    """TH-4: stage both packs through the approved bundled staging and selection.

    The extracted host is staged by the trusted distribution and stays frozen;
    the example is staged through the approved one-level bundle (PK-10) and the
    release manifest's selection (PK-8b). The receipt records the host diff, the
    transaction, the selected roots and digests for both owners, the installed
    build identity, the admitted lookup and the source match; withholding the
    selection then refuses.
    """
    import importlib.metadata

    from astrid.core.element.catalog import list_element_descriptors
    from astrid.core.pack.discovery import discover_pack_metadata
    from astrid.core.pack.identity import pack_digest, read_pin
    from astrid.core.pack.install import resolve_bundle, write_flat_release_tree
    from astrid.core.pack.release_manifest import bundle_release_pins, install_release_manifest
    from astrid.core.pack.transaction import read_group

    bundle = _reviewed_bundle(tmp_path)
    layout = resolve_bundle(bundle)
    host = DISTRIBUTION / layout.host

    # Host diff: the bundle projects the extracted host byte-for-byte, so the
    # reviewed bundle carries no handwritten host edit.
    assert layout.host == "threejs_worlds"
    assert dict(layout.children) == {"hello_renderer": "subpacks/hello_renderer"}
    assert pack_digest(host) == layout.digests[layout.host]
    assert (bundle / "pack.yaml").read_bytes() == (host / "pack.yaml").read_bytes()
    assert pack_digest(EXAMPLE_PACK) == layout.digests["hello_renderer"]

    flat = tmp_path / "poms_packs"
    assert write_flat_release_tree(layout, flat) == dict(layout.digests)
    bare, commit = _release_source(flat)
    pins = bundle_release_pins(layout, repo=str(bare), commit=commit)
    manifest = {"packs": pins, "requested_packs": ["hello_renderer"]}

    collection = tmp_path / "home" / "Astrid" / "packs"
    packages = {"pillow": importlib.metadata.version("Pillow")}
    result = install_release_manifest(
        manifest=manifest, packs_root=collection, python_packages=packages
    )

    # Transaction: one publication staged the selected example; the extracted
    # host is staged by the trusted distribution instead of being re-staged.
    assert result.changed_ids == ("hello_renderer",)
    assert len(result.transaction_id) == 32
    assert result.revision == 1
    state = read_group(collection)
    assert set(state.paths) == {"hello_renderer"}
    staged = collection / "hello_renderer"

    # Selected roots and digests for both owners, and the source match for the
    # staged example.
    roots = {"threejs_worlds": host, "hello_renderer": staged}
    assert {name: pack_digest(root) for name, root in roots.items()} == dict(layout.digests)
    source = read_pin(staged / "PIN")["source"]
    assert source == f"{bare.as_uri()}#hello_renderer"
    build = json.loads((staged / ".build" / "definitions.json").read_text())
    assert build["source"]["kind"] == "git"
    assert build["source"]["repository"] == bare.as_uri()
    assert build["source"]["revision"] == commit
    assert build["subpath"] == "hello_renderer"

    # Admitted lookup: both owners are admitted, and the world clip's renderer
    # claim resolves from the frozen distribution copy.
    monkeypatch.setenv("ASTRID_PACKS_PATH", str(collection))
    admitted = {row.id: row for row in discover_pack_metadata()}
    assert admitted["hello_renderer"].pack_dir == staged
    assert admitted["threejs_worlds"].pack_dir == host
    descriptors = list_element_descriptors(pack_id="hello_renderer")
    assert [row["id"] for row in descriptors] == ["hello-square"]
    assert descriptors[0]["packId"] == "hello_renderer"
    assert descriptors[0]["source"] == "pack:hello_renderer"
    assert elements.renderer_for(_world()) == worlds.CLAIM

    # Withholding the selection publishes the removal and the lookup refuses.
    withheld = install_release_manifest(
        manifest={"packs": pins, "requested_packs": []},
        packs_root=collection,
        python_packages=packages,
    )
    assert withheld.revision == 2
    assert withheld.changed_ids == ("hello_renderer",)
    assert not staged.exists()
    assert "hello_renderer" not in {row.id for row in discover_pack_metadata()}
    assert list_element_descriptors(pack_id="hello_renderer") == ()

    print(json.dumps({
        "host_diff": {},
        "owners": {
            "threejs_worlds": {"root": host.relative_to(REPO_ROOT).as_posix(),
                               "digest": layout.digests["threejs_worlds"]},
            "hello_renderer": {"root": staged.relative_to(tmp_path).as_posix(),
                               "digest": layout.digests["hello_renderer"],
                               "source": source,
                               "build": {key: build["source"][key] for key in ("repository", "revision")},
                               "subpath": build["subpath"]},
        },
        "transaction": {"id": result.transaction_id, "revision": result.revision},
        "withheld": {"revision": withheld.revision, "removed": list(withheld.changed_ids)},
    }, sort_keys=True))
