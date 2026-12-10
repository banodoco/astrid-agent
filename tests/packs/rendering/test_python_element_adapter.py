"""Python element adapter (stage 1): ``runtime.adapter: python`` elements render in the FFmpeg element pass."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
import textwrap
from dataclasses import replace
from pathlib import Path

import pytest

from astrid.core.element.registry import clear_default_registry_cache
from astrid.core.element.schema import ElementValidationError, load_element_definition
from astrid.core.rendering.contracts import SCHEMA_VERSION, RenderRequest
from astrid.packs.rendering.rendering.renderers.ffmpeg import elements
from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter
from astrid.packs.rendering.rendering.renderers.ffmpeg import run as ffmpeg_run

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg unavailable")

FPS = 10
W, H = 160, 90

PACK_YAML = {
    "schema_version": 3, "pack_api": "2.0", "id": "py_fixture",
    "dependencies": {"python_requirements": ["Pillow", "numpy"]},
    "name": "Python Fixture Pack", "version": "0.1.0", "status": "experimental", "domain": "media",
    "stability": "experimental", "support": "project", "visibility": "visible",
    "description": "Fixture pack with Python elements.", "keywords": ["fixture"],
    "permissions": [{"id": "project_files", "reason": "fixture"}],
    "documentation": {"kind": "skill", "path": "docs/SKILL.md"},
    "agent": {"purpose": "fixture", "do_not_use_for": "anything", "normal_entrypoints": []},
}

ENTRY = textwrap.dedent('''
    def _square(width, height, x0, size, rgba):
        buf = bytearray(width * height * 4)
        for y in range(10, 10 + size):
            for x in range(x0, min(width, x0 + size)):
                buf[(y * width + x) * 4:(y * width + x) * 4 + 4] = bytes(rgba)
        return bytes(buf)


    def render(params, *, width, height, fps, frames, assets, media):
        size = int(params.get("size", 20))
        color = tuple(params.get("color", (0, 0, 255, 128)))
        for t in range(frames):
            yield _square(width, height, 4 + t * 4, size, color)


    def short(params, *, width, height, fps, frames, assets, media):
        for t in range(frames - 1):
            yield bytes(width * height * 4)


    def crash(params, *, width, height, fps, frames, assets, media):
        print("stray output must not corrupt frames")
        yield bytes(width * height * 4)
        raise RuntimeError("boom from the fixture element")


    def wrong_size(params, *, width, height, fps, frames, assets, media):
        for t in range(frames):
            yield bytes(10)


    def from_media(params, *, width, height, fps, frames, assets, media):
        from PIL import Image
        image = Image.open(media["bg"]["path"]).convert("RGBA").resize((width, height))
        note = open(assets["note"]).read().strip()
        assert note == "staged", note
        for t in range(frames):
            yield image


    def per_frame(params, t, *, width, height, fps, frames, assets, media):
        return _square(width, height, 4 + t * 4, 20, (0, 255, 0, 255))
''')


def _element_yaml(element_id: str, function: str, **overrides) -> str:
    runtime = {"adapter": "python", "entry": "rendering/python/square.py", "function": function,
               "mode": "sequence", **overrides}
    lines = [
        "schema_version: 1", f"id: {element_id}", "kind: effect", "pack_id: py_fixture",
        "short_description: Fixture.", "description: Fixture element.", "keywords: [fixture]",
        "outputs:", "- name: clip", "  type: clip", "  artifact_type: clip/visual", "  description: Fixture.",
        "metadata:", "  label: Fixture", "  description: Fixture.",
        '  geometry: {"position": null, "scale": null, "full_frame": true}',
        "defaults: {}", "dependencies:", "  js_packages: []", "  python_requirements: [Pillow, numpy]",
        "runtime:", *(f"  {key}: {json.dumps(value)}" for key, value in runtime.items()),
        "schema:", "  type: object", "  additionalProperties: true",
    ]
    if element_id == "py-media":
        lines += ["assets:", "  note: note.txt"]
    return "\n".join(lines) + "\n"


ELEMENT_FUNCTIONS = {
    "py-square": "render", "py-short": "short", "py-crash": "crash", "py-size": "wrong_size",
    "py-media": "from_media",
}


def _write_pack(root: Path) -> Path:
    pack = root / "py_fixture"
    (pack / "docs").mkdir(parents=True)
    (pack / "docs/SKILL.md").write_text("# fixture\n")
    (pack / "rendering/python").mkdir(parents=True)
    (pack / "rendering/python/square.py").write_text(ENTRY)
    declarations = {}
    for element_id, function in ELEMENT_FUNCTIONS.items():
        folder = pack / "rendering/elements/effects" / element_id
        folder.mkdir(parents=True)
        (folder / "element.yaml").write_text(_element_yaml(element_id, function))
        resources = [{"kind": "implementation", "path": f"rendering/elements/effects/{element_id}/element.yaml"},
                     {"kind": "implementation", "path": "rendering/python/square.py"}]
        if element_id == "py-media":
            (folder / "note.txt").write_text("staged\n")
            resources.append({"kind": "implementation", "path": f"rendering/elements/effects/{element_id}/note.txt"})
        declarations[f"effects/{element_id}"] = {
            "type": "element", "path": f"rendering/elements/effects/{element_id}/element.yaml",
            "resources": resources,
        }
    (pack / "pack.yaml").write_text(json.dumps({**PACK_YAML, "rendering": declarations}))
    return pack


@pytest.fixture
def pack(tmp_path, monkeypatch) -> Path:
    packs = tmp_path / "packs"
    packs.mkdir()
    root = _write_pack(packs)
    # The positive fixture models source-tree discovery, not an env-origin
    # pack. Keep the actual bundled corpus in the scanner for Remotion tests.
    from astrid.core.pack import loader
    from astrid.core.pack.identity import pack_digest

    monkeypatch.setenv("ASTRID_PACKS_PATH", "")
    monkeypatch.delenv("ASTRID_SELECTED_PACK_MAP", raising=False)
    monkeypatch.delenv("ASTRID_VERIFIED_PACK_RELOCATIONS", raising=False)
    scan = loader.scan_packs
    fixture_root = root

    def scan_with_fixture(root=None, **kwargs):
        result = scan(root, **kwargs)
        if root is not None and Path(root).resolve() == loader.packs_root().resolve():
            return replace(result, packs=(*result.packs, loader.load_pack_manifest(fixture_root / "pack.yaml")))
        return result

    monkeypatch.setattr(loader, "scan_packs", scan_with_fixture)
    # A new request intentionally re-admits the current bytes. The cache
    # witness edits source between requests; the negative below edits after
    # admission and must be refused.
    resolve = elements.resolve_element_clips

    def resolve_with_admission(*args, **kwargs):
        monkeypatch.setenv("ASTRID_SELECTED_PACK_MAP", json.dumps({
            "py_fixture": {"root": str(root.resolve()), "source_digest": pack_digest(root)},
        }))
        return resolve(*args, **kwargs)

    monkeypatch.setattr(elements, "resolve_element_clips", resolve_with_admission)
    monkeypatch.setattr(elements, "cache_root", lambda: tmp_path / "cache")
    clear_default_registry_cache()
    yield root
    clear_default_registry_cache()


def _clip(clip_id: str, at: float, clip_type: str = "py-square", hold: float = 1, track: str = "titles", **params) -> dict:
    return {"id": clip_id, "track": track, "clipType": clip_type, "at": at, "hold": hold, "params": params}


def _timeline(*clips: dict) -> dict:
    return {
        "theme_overrides": {"visual": {"canvas": {"width": W, "height": H, "fps": FPS}}},
        "tracks": [
            {"id": "titles", "kind": "visual", "label": "Titles"},
            {"id": "video", "kind": "visual", "label": "Video"},
        ],
        "clips": [
            {"id": "base", "track": "video", "clipType": "media", "asset": "base",
             "at": 0, "from": 0, "to": 6, "volume": 0},
            *clips,
        ],
    }


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True, capture_output=True)


@pytest.fixture
def workspace(tmp_path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    _ffmpeg("-f", "lavfi", "-i", f"color=red:s={W}x{H}:r={FPS}:d=6", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(ws / "base.mp4"))
    return ws


def _assets() -> dict:
    return {"assets": {"base": {"file": "base.mp4", "type": "video/mp4", "duration": 6, "fps": FPS,
                                "resolution": f"{W}x{H}"}}}


def _request(ws: Path, timeline: dict, assets: dict | None = None) -> RenderRequest:
    (ws / "timeline.json").write_text(json.dumps(timeline))
    (ws / "assets.json").write_text(json.dumps(assets or _assets()))
    return RenderRequest(schema_version=SCHEMA_VERSION, timeline_path=str(ws / "timeline.json"),
                         assets_registry_path=str(ws / "assets.json"), output_name="out.mp4",
                         backend_config={ffmpeg_run.BACKEND_ID: {}})


def _resolve(ws: Path, timeline: dict, assets: dict | None = None):
    request = _request(ws, timeline, assets)
    table = assets or _assets()
    return elements.resolve_element_clips(request, workspace=ws, timeline_data=timeline, assets=table, config={})


def _decode(path: Path, *, frame: int | None = None) -> bytes:
    args = ["ffmpeg", "-v", "error", "-i", str(path)]
    if frame is not None:
        args += ["-vf", f"select=eq(n\\,{frame})", "-frames:v", "1", "-vsync", "0"]
    return subprocess.run([*args, "-f", "rawvideo", "-pix_fmt", "rgba", "-"], check=True,
                          capture_output=True).stdout


def _probe(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                          "stream=codec_name,pix_fmt,nb_read_frames,width,height", "-of", "json", str(path)],
                         check=True, capture_output=True, text=True).stdout
    return json.loads(out)["streams"][0]


def _px(raw: bytes, x: int, y: int) -> tuple[int, ...]:
    offset = (y * W + x) * 4
    return tuple(raw[offset:offset + 4])


def _window_file(assets_after: dict, index: int = 0) -> Path:
    return Path(assets_after["assets"][f"{elements.INTERMEDIATE_PREFIX}{index}"]["file"])


# -- schema ------------------------------------------------------------------


def _load(pack: Path, **runtime):
    folder = pack / "rendering/elements/effects/py-square"
    (folder / "element.yaml").write_text(_element_yaml("py-square", runtime.pop("function", "render"), **runtime))
    return load_element_definition(folder, kind="effects", source="pack:py_fixture", editable=False, priority=1)


def test_good_runtime_block_is_accepted(pack) -> None:
    definition = _load(pack)
    assert definition.runtime == {"adapter": "python", "entry": "rendering/python/square.py",
                                  "function": "render", "mode": "sequence"}
    assert _load(pack, mode="frame").runtime["mode"] == "frame"


@pytest.mark.parametrize("runtime, message", [
    ({"entry": "../outside.py"}, "inside the pack"),
    ({"entry": "/etc/passwd.py"}, "inside the pack"),
    ({"entry": "rendering/../../x.py"}, "inside the pack"),
    ({"entry": "rendering\\python\\square.py"}, "inside the pack"),
    ({"entry": "rendering/python/square.txt"}, ".py"),
    ({"entry": ""}, "entry"),
    ({"entry": "rendering/python/missing.py"}, "not a file"),
    ({"function": "not a name"}, "function"),
    ({"function": 3}, "function"),
    ({"mode": "stream"}, "mode"),
])
def test_bad_runtime_blocks_are_refused(pack, runtime, message) -> None:
    with pytest.raises(ElementValidationError, match=message):
        _load(pack, **runtime)


def test_entry_symlink_escaping_the_pack_is_refused(pack, tmp_path) -> None:
    outside = tmp_path / "outside.py"
    outside.write_text("def render(*a, **k): return []\n")
    (pack / "rendering/python/link.py").symlink_to(outside)
    with pytest.raises(ElementValidationError, match="escapes its pack"):
        _load(pack, entry="rendering/python/link.py")


def test_missing_function_or_entry_is_refused(pack) -> None:
    folder = pack / "rendering/elements/effects/py-square"
    text = _element_yaml("py-square", "render").replace("  function: \"render\"\n", "")
    (folder / "element.yaml").write_text(text)
    with pytest.raises(ElementValidationError, match="function"):
        load_element_definition(folder, kind="effects", source="pack:py_fixture", editable=False, priority=1)


def test_catalog_reports_python_final_render_supported(pack) -> None:
    from astrid.core.element.catalog import _renderability

    # Exact three-field descriptor (RS1.8 / EA-2c): CR-3b moved the Python
    # preview from stage-1 "blocked" to "rendered"; exports are unchanged.
    # Equality rejects wrong, unknown, and proxy-as-export values alike.
    assert _renderability(_load(pack)) == {
        "preview": "rendered", "browserExport": "blocked", "workerExport": "supported",
    }


# -- grouping ----------------------------------------------------------------


def test_windows_keep_remotion_and_python_clips_apart() -> None:
    timeline = _timeline(
        _clip("r1", 1, "chapter-card"), _clip("p1", 2, "py-square"), _clip("p2", 3, "py-square"),
        _clip("r2", 4, "chapter-card"),
    )
    adapter = {"chapter-card": "remotion", "py-square": "python"}
    windows = elements.element_windows(timeline, lambda clip: adapter[clip["clipType"]])
    assert [(w.adapter, w.start, w.end, [c["id"] for c in w.clips]) for w in windows] == [
        ("remotion", 10, 20, ["r1"]), ("python", 20, 40, ["p1", "p2"]), ("remotion", 40, 50, ["r2"])]
    # Without an adapter resolver every clip is a Remotion clip, as before.
    default = elements.element_windows(timeline)
    assert [(w.adapter, len(w.clips)) for w in default] == [("remotion", 4)]


def test_adapter_is_part_of_the_cache_key() -> None:
    timeline = _timeline(_clip("a", 1))
    window = elements.element_windows(timeline)[0]
    sub = elements.window_timeline(timeline, window)
    common = dict(asset_digests={}, element_digests={"py-square": "s"}, theme_digest=None)
    keys = {elements.window_cache_key(sub, renderer_digest=digest, **common)
            for digest in ("remotion-1", python_adapter.renderer_digest())}
    assert len(keys) == 2


# -- rendering ---------------------------------------------------------------


def test_python_only_timeline_renders_through_ffmpeg_without_remotion(pack, workspace, monkeypatch) -> None:
    def no_remotion():
        raise AssertionError("Remotion must not be consulted for a Python-only timeline")

    monkeypatch.setattr(ffmpeg_run, "_element_runtime_problem", lambda: "Remotion is unavailable here")
    monkeypatch.setattr(elements, "_render_with_remotion", lambda *a, **k: no_remotion())
    monkeypatch.setattr(elements, "renderer_digest", lambda *a, **k: no_remotion())
    timeline = _timeline(_clip("a", 2))
    result = ffmpeg_run._protocol_render(_request(workspace, timeline), workspace=workspace)
    fragment = result.backend_fragments[ffmpeg_run.BACKEND_ID]
    assert [w["clip_ids"] for w in fragment["element_windows"]] == [["a"]]
    out = workspace / "outputs/out.mp4"
    assert out.is_file()

    def frame(second: float) -> bytes:
        return subprocess.run(["ffmpeg", "-v", "error", "-ss", str(second), "-i", str(out), "-frames:v", "1",
                               "-f", "rawvideo", "-pix_fmt", "rgba", "-"], check=True,
                              capture_output=True).stdout

    # The square (blue at alpha 128) sits at x=4+4t, y=10..30 over red video.
    before = _px(frame(1.55), 14, 20)
    during = _px(frame(2.55), 14 + 20, 20)
    background = _px(frame(2.55), 150, 80)
    assert before[0] > 200 and before[2] < 40, before
    assert 90 < during[0] < 170 and 90 < during[2] < 170 and during[1] < 40, during
    assert background[0] > 200 and background[2] < 40, background


def _element_only_timeline(*clips: dict) -> dict:
    """No media clip at all: the elements on the one visual track are the picture."""
    return {
        "theme_overrides": {"visual": {"canvas": {"width": W, "height": H, "fps": FPS}}},
        "tracks": [{"id": "video", "kind": "visual", "label": "Video"}],
        "clips": list(clips),
    }


def _frame(path: Path, second: float) -> bytes:
    return subprocess.run(["ffmpeg", "-v", "error", "-ss", str(second), "-i", str(path), "-frames:v", "1",
                           "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], check=True, capture_output=True).stdout


def _rgb(raw: bytes, x: int, y: int) -> tuple[int, int, int]:
    offset = (y * W + x) * 3
    return tuple(raw[offset:offset + 3])


def test_element_only_timeline_renders_over_black(pack, workspace, monkeypatch) -> None:
    """Element clips form the picture; transparent regions are black, partial alpha is blended on black."""
    monkeypatch.setattr(ffmpeg_run, "_element_runtime_problem", lambda: "Remotion is unavailable here")
    timeline = _element_only_timeline(_clip("a", 0, track="video", hold=2, color=[0, 0, 255, 128]),
                                      _clip("b", 2, track="video", hold=1, color=[0, 255, 0, 255]))
    # Pin black explicitly: the built-in theme background is #050814.
    timeline["theme_overrides"]["visual"]["background"] = "#000000"
    request = _request(workspace, timeline, assets={"assets": {}})
    report = ffmpeg_run.support(request, workspace=workspace)
    assert report.supported, report.reasons
    result = ffmpeg_run._protocol_render(request, workspace=workspace)
    assert [w["clip_ids"] for w in result.backend_fragments[ffmpeg_run.BACKEND_ID]["element_windows"]] == [["a", "b"]]
    out = workspace / "outputs/out.mp4"
    stats = _probe(out)
    assert (stats["width"], stats["height"], stats["nb_read_frames"]) == (W, H, "30")
    # Frame 5 of clip a: the square (blue, alpha 128) starts at x=4+4*5=24, y=10..30.
    half = _rgb(_frame(out, 0.5), 24 + 10, 20)
    assert half[0] < 12 and half[1] < 12 and 112 < half[2] < 146, half  # about (0, 0, 128): blended on black
    assert max(_rgb(_frame(out, 0.5), 150, 80)) < 12  # nothing there: black, not the clip's raw colour
    # Frame 25 (clip b): an opaque green square keeps its colour exactly.
    opaque = _rgb(_frame(out, 2.5), 4 + 20, 20)
    assert opaque[0] < 12 and opaque[1] > 220 and opaque[2] < 12, opaque


def test_unresolved_pinned_element_is_reported_not_passed_off_as_remotion(pack, workspace, monkeypatch) -> None:
    """A pinned elementRef the render registry lacks must name that failure, not 'Remotion unavailable'."""
    monkeypatch.setattr(ffmpeg_run, "_element_runtime_problem", lambda: "Remotion is unavailable here")
    clip = _clip("a", 0, track="video", hold=1)
    clip["elementRef"] = {"id": "py-square", "kind": "effect", "packId": "py_fixture",
                          "revision": "sha256:" + "0" * 64}
    request = _request(workspace, _element_only_timeline(clip), assets={"assets": {}})
    report = ffmpeg_run.support(request, workspace=workspace)
    assert not report.supported
    assert any("'py-square'" in reason and "is not in the render registry" in reason
               and "py_fixture" in reason for reason in report.reasons), report.reasons
    # The registry's own contents are in the message, so a missing pack is obvious.
    assert any("the registry holds" in reason for reason in report.reasons), report.reasons
    # And it is not misreported as the Remotion pass being unavailable.
    assert not any("Remotion is unavailable here" in reason for reason in report.reasons), report.reasons


def test_legacy_element_registry_error_is_reported_not_guessed_as_remotion(pack, workspace, monkeypatch) -> None:
    clip = _clip("broken-legacy", 0, track="video")
    assert "elementRef" not in clip

    def broken_lookup(self, clip):
        raise OSError("registry read failed")

    monkeypatch.setattr(elements._ElementLookup, "find", broken_lookup)
    monkeypatch.setattr(ffmpeg_run, "_element_runtime_problem",
                        lambda: pytest.fail("unresolved clip was passed off as Remotion"))
    request = _request(workspace, _element_only_timeline(clip), assets={"assets": {}})
    report = ffmpeg_run.support(request, workspace=workspace)
    assert not report.supported
    assert any("'broken-legacy'" in reason and "OSError: registry read failed" in reason
               for reason in report.reasons), report.reasons
    with pytest.raises(ValueError, match="OSError: registry read failed"):
        elements.clip_adapter(clip)

    from astrid.core.rendering.routing import choose_renderer

    for remotion_ok in (True, False):
        with pytest.raises(ValueError, match="Clip 'broken-legacy': OSError: registry read failed") as error:
            choose_renderer(_element_only_timeline(clip), remotion_ok=remotion_ok)
        assert isinstance(error.value.__cause__, OSError)


def test_window_mov_has_alpha_and_exact_frame_count(pack, workspace) -> None:
    timeline = _timeline(_clip("a", 2, hold=1.5))
    resolved_request, records = _resolve(workspace, timeline)
    assets_after = json.loads(Path(resolved_request.assets_registry_path).read_text())
    mov = _window_file(assets_after)
    stream = _probe(mov)
    assert stream["codec_name"] == "prores"
    assert stream["pix_fmt"].startswith("yuva444p")  # ProRes 4444 with an alpha plane (decoder reports 12-bit)
    assert (stream["width"], stream["height"]) == (W, H)
    assert stream["nb_read_frames"] == "15"
    raw = _decode(mov)
    assert len(raw) == 15 * W * H * 4
    first = raw[:W * H * 4]
    assert _px(first, 14, 20)[3] in range(120, 136)           # square: alpha 128
    assert _px(first, 150, 80)[3] == 0                        # elsewhere: fully transparent
    assert _px(first, 14, 20)[2] > 240 and _px(first, 14, 20)[0] < 15
    assert records[0]["cache_hit"] is False


def test_overlapping_python_clips_composite_in_one_window(pack, workspace) -> None:
    timeline = _timeline(
        _clip("under", 1, hold=1, color=[255, 0, 0, 255], size=30),
        _clip("over", 1, hold=1, color=[0, 255, 0, 255], size=10),
    )
    request, records = _resolve(workspace, timeline)
    assert [r["clip_ids"] for r in records] == [["under", "over"]]
    mov = _window_file(json.loads(Path(request.assets_registry_path).read_text()))
    first = _decode(mov)[:W * H * 4]
    assert _px(first, 6, 12)[:2] == (0, 255)          # over
    assert _px(first, 25, 25)[0] > 240                  # under only


def test_frame_mode_calls_the_function_per_frame(pack, workspace) -> None:
    folder = pack / "rendering/elements/effects/py-square"
    (folder / "element.yaml").write_text(_element_yaml("py-square", "per_frame", mode="frame"))
    clear_default_registry_cache()
    request, _ = _resolve(workspace, _timeline(_clip("a", 1)))
    mov = _window_file(json.loads(Path(request.assets_registry_path).read_text()))
    raw = _decode(mov)
    assert len(raw) == 10 * W * H * 4
    assert _px(raw[3 * W * H * 4:4 * W * H * 4], 4 + 12 + 5, 20)[1] > 240


def test_media_binding_and_element_assets_reach_the_entry(pack, workspace) -> None:
    from PIL import Image

    Image.new("RGB", (8, 8), (0, 255, 0)).save(workspace / "bg.png")
    assets = _assets()
    assets["assets"]["bg"] = {"file": "bg.png", "type": "image/png", "object_id": "obj-1",
                              "digest": "sha256:" + "ab" * 32}
    timeline = _timeline(_clip("m", 1, "py-media", mediaBindings={"bg": "bg"}))
    request, _ = _resolve(workspace, timeline, assets)
    mov = _window_file(json.loads(Path(request.assets_registry_path).read_text()))
    pixel = _px(_decode(mov)[:W * H * 4], 80, 45)
    assert pixel[1] > 240 and pixel[0] < 15 and pixel[3] == 255


def test_media_bindings_must_be_managed_and_materialized() -> None:
    clip = _clip("m", 1, "py-media", mediaBindings={"bg": "bg"})
    with pytest.raises(python_adapter.PythonAdapterError, match="missing asset"):
        python_adapter.resolve_media_bindings(clip, {"assets": {}})
    with pytest.raises(python_adapter.PythonAdapterError, match="unmanaged"):
        python_adapter.resolve_media_bindings(clip, {"assets": {"bg": {"file": "x.png", "type": "image/png"}}})
    with pytest.raises(python_adapter.PythonAdapterError, match="not materialized"):
        python_adapter.resolve_media_bindings(clip, {"assets": {"bg": {
            "object_id": "o", "digest": "sha256:1", "type": "image/png"}}})
    with pytest.raises(python_adapter.PythonAdapterError, match="verified duration"):
        python_adapter.resolve_media_bindings(clip, {"assets": {"bg": {
            "file": "v.mp4", "object_id": "o", "digest": "sha256:1", "type": "video/mp4"}}})
    ok = python_adapter.resolve_media_bindings(clip, {"assets": {"bg": {
        "file": "v.mp4", "object_id": "o", "digest": "sha256:1", "type": "video/mp4", "duration": 2}}},
        registry_dir=Path("/reg"))
    assert ok == {"bg": {"path": "/reg/v.mp4", "kind": "video", "duration": 2.0}}


def test_mixed_remotion_python_and_media_timeline(pack, workspace, monkeypatch) -> None:
    remotion_calls = []

    def fake_remotion(request, sub, *, workspace, config):
        remotion_calls.append(sub)
        workspace.mkdir(parents=True, exist_ok=True)
        out = workspace / "element-window.mov"
        _ffmpeg("-f", "lavfi", "-i", f"color=blue@0.5:s={W}x{H}:r={FPS}:d=1,format=rgba", "-t", "1",
                "-c:v", "prores_ks", "-profile:v", "4", "-pix_fmt", "yuva444p10le", str(out))
        return out

    real_digests = elements._element_digests
    monkeypatch.setattr(elements, "_render_with_remotion", fake_remotion)
    monkeypatch.setattr(elements, "renderer_digest", lambda *a, **k: "remotion")
    monkeypatch.setattr(elements, "_element_digests",
                        lambda clips, theme_path, registry=None: real_digests(
                            [c for c in clips if c["clipType"] == "py-square"], theme_path=theme_path,
                            registry=registry)
                        if clips[0]["clipType"] == "py-square" else {"chapter-card": "src"})
    real_clip_adapter = elements.clip_adapter
    monkeypatch.setattr(elements, "clip_adapter", lambda clip, **kw: (
        "remotion" if clip["clipType"] == "chapter-card" else real_clip_adapter(clip, **kw)))
    timeline = _timeline(_clip("card", 1, "chapter-card", titleLines=["x"]), _clip("sq", 3))
    request, records = _resolve(workspace, timeline)
    assert [(r["clip_ids"]) for r in records] == [["card"], ["sq"]]
    assert len(remotion_calls) == 1
    resolved = json.loads(Path(request.timeline_path).read_text())
    assert [c["clipType"] for c in resolved["clips"]].count("media") == 3


# -- cache -------------------------------------------------------------------


def test_cache_hits_on_second_render_and_misses_on_params_or_source(pack, workspace) -> None:
    timeline = _timeline(_clip("a", 1))
    _, first = _resolve(workspace, timeline)
    _, second = _resolve(workspace, timeline)
    assert [first[0]["cache_hit"], second[0]["cache_hit"]] == [False, True]
    assert first[0]["cache_key"] == second[0]["cache_key"]

    moved = _timeline(_clip("a", 3))  # position in the film is not a pixel input
    assert _resolve(workspace, moved)[1][0]["cache_hit"] is True

    changed = _timeline(_clip("a", 1, size=24))
    _, third = _resolve(workspace, changed)
    assert third[0]["cache_hit"] is False and third[0]["cache_key"] != first[0]["cache_key"]

    entry = pack / "rendering/python/square.py"
    entry.write_text(entry.read_text() + "\n# edited\n")
    _, fourth = _resolve(workspace, timeline)
    assert fourth[0]["cache_hit"] is False and fourth[0]["cache_key"] != first[0]["cache_key"]

    manifest = pack / "rendering/elements/effects/py-square/element.yaml"
    manifest.write_text(manifest.read_text() + "sourceClosureSha256: abc123\n")
    clear_default_registry_cache()
    _, fifth = _resolve(workspace, timeline)
    assert fifth[0]["cache_hit"] is False and fifth[0]["cache_key"] not in {
        first[0]["cache_key"], fourth[0]["cache_key"]}


@pytest.mark.parametrize("suffix", [".mjs", ".js", ".json"])
@pytest.mark.parametrize("pack_renderer", [False, True])
def test_cache_covers_shared_non_asset_code(pack, workspace, suffix, pack_renderer) -> None:
    if pack_renderer:
        _declare_renderer(pack, "shared-code")
    # Outside the element directory and its assets, including code not named
    # by sourceClosureSha256: the admitted pack digest must cover these bytes.
    shared = pack / "rendering/python" / f"shared{suffix}"

    def code(revision):
        value = json.dumps({"revision": revision})
        return value + "\n" if suffix == ".json" else f"export default {value};\n"

    shared.write_text(code(1))
    clear_default_registry_cache()
    timeline = _timeline(_clip("shared", 1))
    _, first = _resolve(workspace, timeline)
    _, unchanged = _resolve(workspace, timeline)
    assert first[0]["cache_hit"] is False
    assert unchanged[0]["cache_hit"] is True
    assert unchanged[0]["cache_key"] == first[0]["cache_key"]

    shared.write_text(code(2))
    _, changed = _resolve(workspace, timeline)
    _, repeated = _resolve(workspace, timeline)
    assert changed[0]["cache_hit"] is False
    assert changed[0]["cache_key"] != first[0]["cache_key"]
    assert repeated[0]["cache_hit"] is True
    assert repeated[0]["cache_key"] == changed[0]["cache_key"]


@pytest.mark.parametrize("pack_renderer", [False, True])
def test_child_environment_and_cache_ignore_unrelated_host_changes(pack, workspace, monkeypatch, pack_renderer) -> None:
    source = textwrap.dedent('''
        import hashlib
        import json
        import os
        from pathlib import Path

        def check():
            return hashlib.sha256(json.dumps(dict(os.environ), sort_keys=True).encode()).hexdigest()

        def record(path):
            # Record the full environment's fingerprint, never host secrets.
            Path(path).write_text(json.dumps({
                "digest": check(), "noise": os.environ.get("ASTRID_EA2B_HOST_NOISE"),
                "lang": os.environ.get("LANG"), "locale": os.environ.get("LC_ALL"),
                "tz": os.environ.get("TZ"),
            }))
    ''')
    if pack_renderer:
        _declare_renderer(pack, "fixed-env", source=source + textwrap.dedent('''
            def render(job):
                record(job.params["environment_path"])
                return (bytes(job.width * job.height * 4) for _ in range(job.frame_count))
        '''))
    else:
        (pack / "rendering/python/square.py").write_text(source + textwrap.dedent('''
            def render(params, *, width, height, fps, frames, assets, media):
                record(params["environment_path"])
                return (bytes(width * height * 4) for _ in range(frames))
        '''))
    clear_default_registry_cache()
    witness = workspace / "child-environment.json"
    timeline = _timeline(_clip("environment", 1, environment_path=str(witness)))
    check_versions = []
    preflight = python_adapter._preflight

    def observe_check(*args, **kwargs):
        version = preflight(*args, **kwargs)
        check_versions.append(version)
        monkeypatch.setenv("ASTRID_EA2B_HOST_NOISE", "host changed between check and render")
        return version

    monkeypatch.setattr(python_adapter, "_preflight", observe_check)
    monkeypatch.setenv("ASTRID_EA2B_HOST_NOISE", "first host value")
    monkeypatch.setenv("LANG", "C")
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("TZ", "Pacific/Honolulu")
    _, first = _resolve(workspace, timeline)
    observed = json.loads(witness.read_text())
    assert first[0]["cache_hit"] is False
    assert observed["digest"] == check_versions[0]
    assert observed["noise"] is None
    assert (observed["lang"], observed["locale"], observed["tz"]) == ("C.UTF-8", "C.UTF-8", "UTC")

    monkeypatch.setenv("ASTRID_EA2B_HOST_NOISE", "second host value")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    monkeypatch.setenv("TZ", "Europe/Berlin")
    _, second = _resolve(workspace, timeline)
    assert second[0]["cache_hit"] is True
    assert second[0]["cache_key"] == first[0]["cache_key"]

    # A hit alone cannot prove the render child's environment. Render again
    # with unchanged inputs and compare what the real child observed.
    entry = elements.cache_root() / first[0]["cache_key"]
    video = entry / "window.mov"
    manifest = entry / "entry.json"
    assert video.is_file() and manifest.is_file()
    metadata = json.loads(manifest.read_text())
    assert metadata["key"] == first[0]["cache_key"]
    assert metadata["bytes"] == video.stat().st_size > 0
    video.unlink()
    witness.unlink()
    _, uncached = _resolve(workspace, timeline)
    assert uncached[0]["cache_hit"] is False
    assert uncached[0]["cache_key"] == first[0]["cache_key"]
    assert json.loads(witness.read_text()) == observed
    assert check_versions == [observed["digest"]] * 3


# -- failures ----------------------------------------------------------------


@pytest.mark.parametrize("pack_renderer", [False, True])
def test_early_encoder_failure_names_ffmpeg_and_stderr_tail(pack, workspace, monkeypatch, pack_renderer) -> None:
    if pack_renderer:
        _declare_renderer(pack, "encoder-failure")
        clear_default_registry_cache()
    encoder = workspace / "failing-ffmpeg"
    encoder.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "sys.stderr.write('discarded encoder log prefix\\n' + 'x' * 5000 + "
        "'\\nfixture encoder cannot start\\n')\n"
        "sys.exit(1)\n"
    )
    encoder.chmod(0o755)
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: str(encoder) if name == "ffmpeg" else which(name, *a, **k))
    with pytest.raises(python_adapter.PythonAdapterError) as caught:
        _resolve(workspace, _timeline(_clip("encoder-clip", 1)))
    message = str(caught.value)
    assert "ffmpeg failed to encode" in message
    assert "exit code 1" in message
    assert "fixture encoder cannot start" in message
    assert "discarded encoder log prefix" not in message
    assert "'py-square'" in message and "'encoder-clip'" in message
    assert "produced more frames than requested" not in message
    assert not list(elements.cache_root().rglob("*.mov"))
    assert not list(elements.cache_root().rglob("entry.json"))
    assert not list((workspace / "element-pass").rglob("element-window.mov"))


@pytest.mark.parametrize("element, message", [
    ("py-short", "stopped after 9 of 10 frames"),
    ("py-crash", "boom from the fixture element"),
    ("py-size", "expected"),
])
def test_bad_frames_and_crashes_fail_naming_clip_and_element(pack, workspace, element, message) -> None:
    timeline = _timeline(_clip("bad-clip", 1, element))
    with pytest.raises(python_adapter.PythonAdapterError) as caught:
        _resolve(workspace, timeline)
    text = str(caught.value)
    assert f"'{element}'" in text and "'bad-clip'" in text, text
    assert message in text, text
    assert not list(elements.cache_root().rglob("*.mov")), "a failed window must not be cached"
    assert not list(elements.cache_root().rglob("entry.json")), "a failed window must not be published"


def test_timeout_kills_a_hanging_entry(pack, workspace, monkeypatch) -> None:
    (pack / "rendering/python/square.py").write_text(
        "import time\n\ndef render(params, *, width, height, fps, frames, assets, media):\n"
        "    time.sleep(60)\n    yield b''\n")
    monkeypatch.setenv(python_adapter.TIMEOUT_ENV, "1.5")
    with pytest.raises(python_adapter.PythonAdapterError, match=r"'py-square' \(clip 'a'\) timed out after 1.5s"):
        _resolve(workspace, _timeline(_clip("a", 1)))


def test_remotion_registry_discovery_skips_python_elements(pack, monkeypatch) -> None:
    """A pack that mixes Python and Remotion elements must still generate the Remotion registry.

    A Python element has no component.tsx; discovery used to refuse the pack ("refusing to hide a
    broken custom component"), which failed the launch's Remotion validation for the whole host.
    The installed Composition package probe is replaced, not executed, so this runs without a
    Remotion install: the stub supplies exactly the bundled component-less rendering elements,
    as the installed package would, so only the Python element can trip the check.
    """
    from astrid.core.rendering import _effect_registry as generator
    from astrid.core.rendering._effect_registry import discover_plugins

    registry = generator._element_registry()
    bundled = {
        kind: frozenset(
            element.id
            for element in registry.list(kind=kind)
            if element.source == "pack:rendering" and not element.component.is_file()
        )
        for kind in generator.OUTPUTS
    }
    monkeypatch.setattr(generator, "_public_registry_ids", lambda: bundled)

    plugins = discover_plugins("effects", registry=registry)
    assert "py-square" not in plugins
    assert not [key for key, record in plugins.items() if getattr(record, "element_id", None) == "py-square"]


def test_python_runtime_problem_is_none_here() -> None:
    assert python_adapter.runtime_problem() is None
    assert copy.deepcopy(python_adapter.CONTRACT_VERSION) == "2"


# -- shared clip renderer contract (direct adapter witnesses; dispatch is CR-2) --

PACK_RENDERER_ENTRY = textwrap.dedent("""
    from pathlib import Path
    from PIL import Image
    import subprocess

    def check():
        return "fixture-tool 1.0"

    def render(job):
        marker = job.params.get("marker")
        if marker:
            Path(marker).write_text("render ran")
        image = Image.new("RGBA", (job.width, job.height), (0, 255, 0, 255))
        mode = job.params.get("mode", "stream")
        if mode == "png":
            for index in range(job.frame_count):
                image.save(job.scratch / f"frame_{index:04d}.png")
            return None
        if mode == "mov":
            result = job.scratch / "clip.mov"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgba",
                 "-s", f"{job.width}x{job.height}", "-r", str(job.fps), "-i", "pipe:0",
                 "-an", "-c:v", "prores_ks", "-profile:v", "4", "-pix_fmt", "yuva444p10le",
                 "-threads", "1", str(result)],
                input=image.tobytes() * job.frame_count, check=True,
            )
            return result
        return (image.tobytes() for _ in range(job.frame_count))
""")


def _declare_renderer(pack: Path, name: str, *, source: str = PACK_RENDERER_ENTRY,
                      timeout: float = 30) -> tuple[Path, Path]:
    import yaml

    folder = pack / "rendering" / "clip_renderers" / name
    folder.mkdir(parents=True)
    entry = folder / "render.py"
    entry.write_text(source)
    descriptor = folder / "renderer.yaml"
    descriptor.write_text(json.dumps({
        "id": f"py_fixture.{name}", "entry": entry.relative_to(pack).as_posix(),
        "timeout_seconds": timeout,
    }))
    manifest = pack / "pack.yaml"
    data = json.loads(manifest.read_text())
    data["rendering"][name] = {
        "type": "clip_renderer", "path": descriptor.relative_to(pack).as_posix(),
        "resources": [{"kind": "implementation", "path": entry.relative_to(pack).as_posix()}],
    }
    manifest.write_text(json.dumps(data))
    # Keep the existing element manifest and asset declarations, changing
    # only the runtime for these new direct-contract test cases.
    element = pack / "rendering/elements/effects/py-square/element.yaml"
    authored = yaml.safe_load(element.read_text())
    authored["runtime"] = {"adapter": f"py_fixture.{name}"}
    element.write_text(yaml.safe_dump(authored))
    # The author-facing v3 validator also expects a valid skill header.
    (pack / "docs/SKILL.md").write_text("---\nname: fixture\ndescription: Renderer fixture\n---\n# fixture\n")
    return entry, descriptor


def _direct_definition(pack: Path):
    return load_element_definition(pack / "rendering/elements/effects/py-square", kind="effects",
                                   source="pack:py_fixture", editable=False, priority=1)


def _direct_render(pack: Path, workspace: Path, clip: dict, *, admission=None) -> Path:
    timeline = _element_only_timeline(clip)
    return python_adapter.render_window(
        _request(workspace, timeline, assets={"assets": {}}), timeline,
        workspace=workspace / "direct", config={}, elements=[_direct_definition(pack)],
        admissions=[admission] if admission is not None else None,
    )


@pytest.mark.parametrize("mode", ["stream", "png", "mov"])
def test_pack_renderer_output_contract(pack, workspace, mode) -> None:
    from astrid.core.element.catalog import _renderability
    from astrid.core.pack.loader import load_pack_manifest
    from astrid.core.pack.validate import validate_pack

    _declare_renderer(pack, mode)
    assert load_pack_manifest(pack / "pack.yaml").rendering[mode]["type"] == "clip_renderer"
    errors, _ = validate_pack(pack)
    assert not errors, errors
    assert _renderability(_direct_definition(pack)) == {
        "preview": "rendered", "browserExport": "blocked", "workerExport": "supported",
    }
    clip = _clip("direct", 0, track="video", mode=mode)
    rendered = _direct_render(pack, workspace, clip)
    stream = _probe(rendered)
    assert (stream["width"], stream["height"], stream["nb_read_frames"]) == (W, H, "10")
    assert stream["pix_fmt"].startswith("yuva444p")
    raw = _decode(rendered, frame=5)
    assert _px(raw, 80, 45)[1] > 240 and _px(raw, 80, 45)[3] == 255


def test_pack_renderer_manifest_validation(pack) -> None:
    from astrid.core.pack.validate import validate_pack

    _, descriptor = _declare_renderer(pack, "invalid")
    data = json.loads(descriptor.read_text())
    descriptor.write_text(json.dumps({**data, "timeout_seconds": 0}))
    errors, _ = validate_pack(pack)
    assert any("timeout_seconds must be positive" in error for error in errors), errors
    descriptor.write_text(json.dumps({**data, "entry": "../outside.py"}))
    errors, _ = validate_pack(pack)
    assert any("invalid pack-relative path" in error for error in errors), errors


def test_pack_renderer_check_refuses_before_work(pack, workspace) -> None:
    _declare_renderer(pack, "broken", source=PACK_RENDERER_ENTRY + '''
def check():
    raise RuntimeError("fixture tool not installed")
''')
    marker = workspace / "render-marker"
    clip = _clip("blocked", 0, track="video", marker=str(marker))
    with pytest.raises(python_adapter.PythonAdapterError, match="fixture tool not installed"):
        _direct_render(pack, workspace, clip)
    assert not marker.exists()
    assert not (workspace / "direct/element-window.mov").exists()


def test_pack_renderer_manifest_timeout_is_used(pack, workspace) -> None:
    _declare_renderer(pack, "slow", timeout=0.25, source=PACK_RENDERER_ENTRY + '''
def check():
    import time
    time.sleep(5)
    return "late"
''')
    with pytest.raises(python_adapter.PythonAdapterError, match="check timed out after 0.25s"):
        _direct_render(pack, workspace, _clip("slow", 0, track="video"))


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("x", 20, "transforms"),
    ("opacity", 0.5, "opacity"),
    ("effects", [{"id": "blur"}], "effects"),
])
def test_pack_renderer_refuses_clip_compositing(pack, workspace, field, value, reason) -> None:
    _declare_renderer(pack, "untransformed")
    clip = _clip("transformed", 0, track="video")
    clip[field] = value
    timeline = _element_only_timeline(clip)
    report = ffmpeg_run.support(_request(workspace, timeline, assets={"assets": {}}), workspace=workspace)
    assert not report.supported
    assert any("Pack-rendered clip 'transformed'" in message and reason in message
               for message in report.reasons), report.reasons
    with pytest.raises(python_adapter.PythonAdapterError, match=reason):
        _direct_render(pack, workspace, clip)


@pytest.mark.parametrize("legacy", [False, True])
def test_env_origin_renderer_is_refused(tmp_path, workspace, monkeypatch, legacy) -> None:
    root = _write_pack(tmp_path / "env-packs")
    monkeypatch.setenv("ASTRID_PACKS_PATH", str(root.parent))
    monkeypatch.delenv("ASTRID_SELECTED_PACK_MAP", raising=False)
    monkeypatch.delenv("ASTRID_VERIFIED_PACK_RELOCATIONS", raising=False)
    if not legacy:
        _declare_renderer(root, "untrusted")
    # Even a correct selected-map digest cannot grant an env-only origin
    # executable renderer authority.
    from astrid.core.pack.identity import pack_digest

    monkeypatch.setenv("ASTRID_SELECTED_PACK_MAP", json.dumps({
        "py_fixture": {"root": str(root.resolve()), "source_digest": pack_digest(root)},
    }))
    with pytest.raises(python_adapter.PythonAdapterError, match="ineligible origin 'env'"):
        _direct_render(root, workspace, _clip("untrusted", 0, track="video"))
    assert not (workspace / "direct/element-window.mov").exists()


def test_renderer_code_mutation_after_admission_is_refused(pack, workspace) -> None:
    entry, _ = _declare_renderer(pack, "changed")
    admitted = python_adapter.admit_renderer_source(pack)
    entry.write_text(entry.read_text() + "\n# mutation after admission\n")
    marker = workspace / "render-marker"
    with pytest.raises(python_adapter.PythonAdapterError, match="admitted capability source digest changed"):
        _direct_render(pack, workspace, _clip("changed", 0, track="video", marker=str(marker)),
                       admission=admitted)
    assert not marker.exists()
    assert not (workspace / "direct/element-window.mov").exists()
