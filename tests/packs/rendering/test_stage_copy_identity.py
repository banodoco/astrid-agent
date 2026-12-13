"""PG-3: late output is checked against provider receipts (stage-copy identity).

The providers pinned by PG-1 are the existing Agent paths for the Plan 128
clip-copy seam (CR-3/3d/5) and the Plan 125 adapter seam (EA-2f/g/h): the
FFmpeg element-pass window identity (``window_cache_key`` plus the cache
records ``resolve_element_clips`` returns), the staged project-element render
key (``project_elements.render_key``), and the source digests
(``python_source_digest`` / ``element_source_digest``).  A finished copy is
current only for the exact identity it was rendered under: revision,
parameters, inputs and profile.  Finishing revision A after B must not
promote A over B, and a cancelled/failed render keeps the last approved copy.

No new cache, completion hook or scheduler is introduced or assumed: every
assertion runs against the existing element-window cache and renderer
digests.  Provider defects belong to their owner (128/125); this file only
pins the receipts those providers already issue.
"""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

from astrid.core.element.registry import clear_default_registry_cache
from astrid.core.rendering import project_elements
from astrid.core.rendering.contracts import SCHEMA_VERSION, RenderRequest
from astrid.packs.rendering.rendering.renderers.ffmpeg import elements
from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter
from astrid.packs.rendering.rendering.renderers.ffmpeg import run as ffmpeg_run

FPS = 10
W, H = 160, 90

# -- window identity: only a full match can be current ------------------------


def _sub_timeline(**params):
    timeline = {
        "theme_overrides": {"visual": {"canvas": {"width": W, "height": H, "fps": FPS}}},
        "tracks": [{"id": "titles", "kind": "visual", "label": "Titles"}],
        "clips": [
            {"id": "a", "track": "titles", "clipType": "py-square", "at": 1, "hold": 1,
             "params": params or {"size": 20}},
        ],
    }
    window = elements.element_windows(timeline)[0]
    return elements.window_timeline(timeline, window)


def _key(sub, **overrides):
    common = {
        "asset_digests": {"bg": "a" * 64},
        "element_digests": {"py-square": "src-v1"},
        "theme_digest": "theme-v1",
        "renderer_digest": "python-profile-v1",
    }
    common.update(overrides)
    return elements.window_cache_key(sub, **common)


def test_only_the_matching_identity_is_current():
    sub = _sub_timeline()
    current = _key(sub)
    # Identical revision, parameters, inputs and profile: the same receipt.
    assert _key(copy.deepcopy(sub)) == current
    assert _key(sub, asset_digests={"bg": "a" * 64},
                element_digests={"py-square": "src-v1"}) == current

    # Parameters differ.
    assert _key(_sub_timeline(size=24)) != current
    # Revision differs (the clip's pinned elementRef travels in the sub-timeline).
    revised = copy.deepcopy(sub)
    revised["clips"][0]["elementRef"] = {
        "id": "py-square", "kind": "effect", "packId": "py_fixture",
        "revision": "sha256:" + "0" * 64,
    }
    assert _key(revised) != current
    # Inputs differ.
    assert _key(sub, asset_digests={"bg": "b" * 64}) != current
    assert _key(sub, asset_digests={"bg": "a" * 64, "extra": "c" * 64}) != current
    # Source revision differs.
    assert _key(sub, element_digests={"py-square": "src-v2"}) != current
    # Profile differs: renderer digest, theme digest and canvas.
    assert _key(sub, renderer_digest="remotion-profile-v1") != current
    assert _key(sub, theme_digest="theme-v2") != current
    profiled = copy.deepcopy(sub)
    profiled["theme_overrides"]["visual"]["canvas"]["width"] = 320
    assert _key(profiled) != current


def test_adapter_is_part_of_the_stage_copy_identity():
    sub = _sub_timeline()
    keys = {
        _key(sub, renderer_digest=digest)
        for digest in ("python-profile-v1", python_adapter.renderer_digest())
    }
    assert len(keys) == 2


# -- staged revision identity ---------------------------------------------------


def _selection(**reference_overrides):
    reference = {"packId": "py_fixture", "kind": "effect", "id": "py-square",
                 "revision": "sha256:" + "1" * 64}
    reference.update(reference_overrides)
    return {"realm": "r1", "project": "p1", "reference": reference}


def test_render_key_binds_scope_and_revision():
    base = project_elements.render_key(_selection())
    assert project_elements.render_key(_selection()) == base
    assert project_elements.render_key(_selection(revision="sha256:" + "2" * 64)) != base
    assert project_elements.render_key(_selection(packId="other_pack")) != base
    assert project_elements.render_key(_selection(id="other-element")) != base
    scoped = _selection()
    scoped["project"] = "p2"
    assert project_elements.render_key(scoped) != base
    # selection_key keeps two revisions of one element distinct.
    assert project_elements.selection_key(_selection()["reference"]) != (
        project_elements.selection_key(_selection(revision="sha256:" + "2" * 64)["reference"])
    )


# -- source digests (Remotion-side provider receipt) --------------------------


def test_element_source_digest_binds_every_pixel_input(tmp_path):
    root = tmp_path / "el"
    root.mkdir()
    (root / "component.tsx").write_text("export default () => null;\n")
    (root / "support.css").write_text(".x { color: red; }\n")
    (root / "element.yaml").write_text("id: probe\n")
    assets = root / "assets"
    assets.mkdir()
    (assets / "badge.txt").write_text("v1\n")
    first = elements.element_source_digest(root)
    assert elements.element_source_digest(root) == first

    (root / "component.tsx").write_text("export default () => 'v2';\n")
    assert elements.element_source_digest(root) != first
    (root / "component.tsx").write_text("export default () => null;\n")
    assert elements.element_source_digest(root) == first

    (root / "support.css").write_text(".x { color: blue; }\n")
    assert elements.element_source_digest(root) != first
    (root / "support.css").write_text(".x { color: red; }\n")
    (assets / "badge.txt").write_text("v2\n")
    assert elements.element_source_digest(root) != first
    (assets / "badge.txt").write_text("v1\n")
    (root / "element.yaml").write_text("id: probe\n# edited\n")
    assert elements.element_source_digest(root) != first


# -- Python provider fixture (mirrors test_python_element_adapter) -----------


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
    def render(params, *, width, height, fps, frames, assets, media):
        size = int(params.get("size", 20))
        for t in range(frames):
            buf = bytearray(width * height * 4)
            for y in range(10, 10 + size):
                for x in range(4, 4 + size):
                    buf[(y * width + x) * 4:(y * width + x) * 4 + 4] = bytes((0, 0, 255, 128))
            yield bytes(buf)


    def crash(params, *, width, height, fps, frames, assets, media):
        yield bytes(width * height * 4)
        raise RuntimeError("boom from the fixture element")
''')


def _element_yaml(element_id: str, function: str) -> str:
    lines = [
        "schema_version: 1", f"id: {element_id}", "kind: effect", "pack_id: py_fixture",
        "short_description: Fixture.", "description: Fixture element.", "keywords: [fixture]",
        "outputs:", "- name: clip", "  type: clip", "  artifact_type: clip/visual", "  description: Fixture.",
        "metadata:", "  label: Fixture", "  description: Fixture.",
        '  geometry: {"position": null, "scale": null, "full_frame": true}',
        "defaults: {}", "dependencies:", "  js_packages: []", "  python_requirements: [Pillow, numpy]",
        "runtime:", '  adapter: "python"', '  entry: "rendering/python/square.py"',
        f'  function: "{function}"', '  mode: "sequence"',
        "schema:", "  type: object", "  additionalProperties: true",
    ]
    return "\n".join(lines) + "\n"


def _write_pack(root: Path) -> Path:
    pack = root / "py_fixture"
    (pack / "docs").mkdir(parents=True)
    (pack / "docs/SKILL.md").write_text("# fixture\n")
    (pack / "rendering/python").mkdir(parents=True)
    (pack / "rendering/python/square.py").write_text(ENTRY)
    declarations = {}
    for element_id, function in {"py-square": "render", "py-crash": "crash"}.items():
        folder = pack / "rendering/elements/effects" / element_id
        folder.mkdir(parents=True)
        (folder / "element.yaml").write_text(_element_yaml(element_id, function))
        declarations[f"effects/{element_id}"] = {
            "type": "element", "path": f"rendering/elements/effects/{element_id}/element.yaml",
            "resources": [
                {"kind": "implementation", "path": f"rendering/elements/effects/{element_id}/element.yaml"},
                {"kind": "implementation", "path": "rendering/python/square.py"},
            ],
        }
    (pack / "pack.yaml").write_text(json.dumps({**PACK_YAML, "rendering": declarations}))
    return pack


@pytest.fixture
def py_pack(tmp_path, monkeypatch):
    packs = tmp_path / "packs"
    packs.mkdir()
    root = _write_pack(packs)
    monkeypatch.setenv("ASTRID_PACKS_PATH", str(packs))
    monkeypatch.setattr(elements, "cache_root", lambda: tmp_path / "cache")
    clear_default_registry_cache()
    yield root
    clear_default_registry_cache()


def _clip(clip_id: str, clip_type: str = "py-square", **params) -> dict:
    return {"id": clip_id, "track": "titles", "clipType": clip_type, "at": 1, "hold": 1, "params": params}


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


@pytest.fixture
def workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         f"color=red:s={W}x{H}:r={FPS}:d=6", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         str(ws / "base.mp4")],
        check=True, capture_output=True,
    )
    return ws


def _assets() -> dict:
    return {"assets": {"base": {"file": "base.mp4", "type": "video/mp4", "duration": 6,
                                "fps": FPS, "resolution": f"{W}x{H}"}}}


def _resolve(ws: Path, timeline: dict):
    (ws / "timeline.json").write_text(json.dumps(timeline))
    (ws / "assets.json").write_text(json.dumps(_assets()))
    request = RenderRequest(
        schema_version=SCHEMA_VERSION, timeline_path=str(ws / "timeline.json"),
        assets_registry_path=str(ws / "assets.json"), output_name="out.mp4",
        backend_config={ffmpeg_run.BACKEND_ID: {}},
    )
    return elements.resolve_element_clips(
        request, workspace=ws, timeline_data=timeline, assets=_assets(), config={})


def _cached_mov(ws: Path, key: str) -> Path:
    return ws.parent / "cache" / f"{key}.mov"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg unavailable")


def test_python_source_digest_binds_entry_and_runtime(py_pack):
    from astrid.core.element.schema import load_element_definition

    folder = py_pack / "rendering/elements/effects/py-square"
    definition = load_element_definition(
        folder, kind="effects", source="pack:py_fixture", editable=False, priority=1)
    first = python_adapter.python_source_digest(definition)
    assert python_adapter.python_source_digest(definition) == first

    entry = py_pack / "rendering/python/square.py"
    entry.write_text(entry.read_text() + "\n# edited\n")
    assert python_adapter.python_source_digest(definition) != first


@needs_ffmpeg
def test_revision_a_finishing_after_b_never_replaces_b(py_pack, workspace):
    """B renders first; A finishes late. Each copy is current only for its own identity."""
    _, records_b = _resolve(workspace, _timeline(_clip("a", size=24)))
    _, records_a = _resolve(workspace, _timeline(_clip("a", size=20)))
    assert records_a[0]["cache_key"] != records_b[0]["cache_key"]
    assert records_a[0]["clip_ids"] == records_b[0]["clip_ids"] == ["a"]

    # The late A copy did not promote itself over B: B is still a cache hit
    # under B's receipt, and A only answers to A's receipt.
    _, again_b = _resolve(workspace, _timeline(_clip("a", size=24)))
    _, again_a = _resolve(workspace, _timeline(_clip("a", size=20)))
    assert again_b[0]["cache_hit"] is True and again_b[0]["cache_key"] == records_b[0]["cache_key"]
    assert again_a[0]["cache_hit"] is True and again_a[0]["cache_key"] == records_a[0]["cache_key"]


@needs_ffmpeg
def test_cancellation_keeps_the_last_approved_copy(py_pack, workspace):
    """A failed/cancelled render of new parameters leaves the approved copy intact."""
    _, approved = _resolve(workspace, _timeline(_clip("a", size=20)))
    approved_file = _cached_mov(workspace, approved[0]["cache_key"])
    assert approved_file.is_file()
    approved_sha = _sha(approved_file)

    with pytest.raises(python_adapter.PythonAdapterError, match="boom"):
        _resolve(workspace, _timeline(_clip("a", "py-crash", size=99)))

    # No new copy was cached and the approved bytes are untouched.
    cached = sorted((workspace.parent / "cache").glob("*.mov"))
    assert cached == [approved_file]
    assert _sha(approved_file) == approved_sha

    # The approved copy is still current for its matching identity.
    _, again = _resolve(workspace, _timeline(_clip("a", size=20)))
    assert again[0]["cache_hit"] is True
    assert again[0]["cache_key"] == approved[0]["cache_key"]
