"""PG-3 at this base: stage-copy identity on the element-window cache seam.

What this file tests is the seam that exists at this Agent base, not the
Plan 128/125 provider receipts PG-1 pins for PG-3.  The PG-1 interfaces
(``lookup_clip_copy``, ``_clip_identity``, ``execute_clip_task``,
``freeze_clip_render_request``; CR-3/3d/5, EA-2f/g/h) are not on this lineage
until the Plan 128/125 join lands; ``ProviderReceiptInterfacesPendingJoin``
fails loudly the day they arrive so the receipt tests get written then.

Tested here: the FFmpeg element-window cache (``window_cache_key`` and the
records/registry ``resolve_element_clips`` returns), the staged project-element
render key (``project_elements.render_key``) and the source digests
(``python_source_digest`` / ``element_source_digest``), driven end to end with
the ``py_fixture`` adapter test fixture (a fixture pack written into a
temporary directory, not an installed example).  A finished copy is current
only for the exact identity it was rendered under: revision, parameters,
inputs and profile.  Finishing revision A after B must leave B's bytes and
file untouched, and a failed render keeps the last approved copy.

No new cache, completion hook or scheduler is introduced or assumed.
"""

from __future__ import annotations

import copy
import hashlib
import importlib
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


def test_window_cache_key_only_matches_the_full_identity():
    sub = _sub_timeline()
    current = _key(sub)
    # Identical revision, parameters, inputs and profile: the same cache key.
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


def test_window_cache_key_binds_the_adapter_renderer_digest():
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


# -- source digests (element-window cache key input) ---------------------------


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


# -- py_fixture adapter test fixture (mirrors test_python_element_adapter) ----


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
        if size == 99:
            raise RuntimeError("boom from the fixture element: rejected size")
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


def _resolve(ws: Path, timeline: dict, config: dict | None = None, *, assets: dict | None = None):
    registry = assets if assets is not None else _assets()
    (ws / "timeline.json").write_text(json.dumps(timeline))
    (ws / "assets.json").write_text(json.dumps(registry))
    request = RenderRequest(
        schema_version=SCHEMA_VERSION, timeline_path=str(ws / "timeline.json"),
        assets_registry_path=str(ws / "assets.json"), output_name="out.mp4",
        backend_config={ffmpeg_run.BACKEND_ID: {}},
    )
    return elements.resolve_element_clips(
        request, workspace=ws, timeline_data=timeline, assets=registry, config=config or {})


def _window_file(resolved) -> Path:
    """The cached copy the resolved request actually composes (window 0)."""
    registry = json.loads(Path(resolved.assets_registry_path).read_text())
    return Path(registry["assets"][f"{elements.INTERMEDIATE_PREFIX}0"]["file"])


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
def test_window_cache_revision_a_finishing_after_b_leaves_b_bytes_current(py_pack, workspace):
    """B finishes first; A (other parameters) finishes late.  B's file is untouched."""
    resolved_b, records_b = _resolve(workspace, _timeline(_clip("a", size=24)))
    b_file = _window_file(resolved_b)
    assert b_file == _cached_mov(workspace, records_b[0]["cache_key"])
    b_sha, b_size = _sha(b_file), b_file.stat().st_size
    b_mtime = b_file.stat().st_mtime_ns

    # The late completion of revision A.
    resolved_a, records_a = _resolve(workspace, _timeline(_clip("a", size=20)))
    a_file = _window_file(resolved_a)
    assert records_a[0]["cache_hit"] is False
    assert records_a[0]["cache_key"] != records_b[0]["cache_key"]
    assert records_a[0]["clip_ids"] == records_b[0]["clip_ids"] == ["a"]
    # A's output sits in its own file; B's file is byte-identical and unmodified.
    assert a_file != b_file
    assert a_file.is_file() and b_file.is_file()
    assert _sha(a_file) != b_sha
    assert _sha(b_file) == b_sha
    assert b_file.stat().st_size == b_size and b_file.stat().st_mtime_ns == b_mtime
    a_sha = _sha(a_file)

    # A lookup for B's identity still hits B's bytes; A's identity hits A's.
    again_b, hit_b = _resolve(workspace, _timeline(_clip("a", size=24)))
    assert hit_b[0]["cache_hit"] is True and hit_b[0]["cache_key"] == records_b[0]["cache_key"]
    assert _window_file(again_b) == b_file and _sha(_window_file(again_b)) == b_sha
    again_a, hit_a = _resolve(workspace, _timeline(_clip("a", size=20)))
    assert hit_a[0]["cache_hit"] is True and hit_a[0]["cache_key"] == records_a[0]["cache_key"]
    assert _window_file(again_a) == a_file and _sha(_window_file(again_a)) == a_sha


@needs_ffmpeg
def test_window_cache_key_follows_the_profile_end_to_end(py_pack, workspace, tmp_path, monkeypatch):
    """resolve_element_clips itself derives a new key when renderer, theme or canvas change."""
    theme = tmp_path / "theme.json"
    theme.write_text('{"name": "theme-v1"}')
    _, base = _resolve(workspace, _timeline(_clip("a", size=20)), {"theme_path": str(theme)})
    keys = {base[0]["cache_key"]}

    theme.write_text('{"name": "theme-v2"}')
    _, themed = _resolve(workspace, _timeline(_clip("a", size=20)), {"theme_path": str(theme)})
    theme.write_text('{"name": "theme-v1"}')
    keys.add(themed[0]["cache_key"])

    wider = _timeline(_clip("a", size=20))
    wider["theme_overrides"]["visual"]["canvas"]["width"] = W * 2
    _, canvas = _resolve(workspace, wider, {"theme_path": str(theme)})
    keys.add(canvas[0]["cache_key"])

    with monkeypatch.context() as patched:
        patched.setattr(python_adapter, "renderer_digest", lambda: "other-python-profile")
        _, renderer = _resolve(workspace, _timeline(_clip("a", size=20)), {"theme_path": str(theme)})
    keys.add(renderer[0]["cache_key"])
    assert len(keys) == 4

    # Back on the original profile, the original copy is current again.
    _, again = _resolve(workspace, _timeline(_clip("a", size=20)), {"theme_path": str(theme)})
    assert again[0]["cache_hit"] is True and again[0]["cache_key"] == base[0]["cache_key"]


@needs_ffmpeg
def test_window_cache_key_binds_the_referenced_asset_bytes_end_to_end(py_pack, workspace):
    """A clip that names a registry asset keys on that asset's bytes: re-encoding
    the media makes the old copy stale, not a hit."""
    timeline = _timeline(_clip("a", size=20, backdrop="base"))
    resolved, records = _resolve(workspace, timeline)
    assert records[0]["cache_hit"] is False
    first_file = _window_file(resolved)
    assert first_file == _cached_mov(workspace, records[0]["cache_key"])
    first_sha = _sha(first_file)

    # The same identity is current: the copy is reused, not re-rendered.
    _, again = _resolve(workspace, timeline)
    assert again[0]["cache_hit"] is True and again[0]["cache_key"] == records[0]["cache_key"]

    # Re-encode the referenced media in place; the pixels the element composes change.
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         f"color=blue:s={W}x{H}:r={FPS}:d=6", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         str(workspace / "base.mp4")],
        check=True, capture_output=True,
    )

    rekeyed, changed = _resolve(workspace, timeline)
    assert changed[0]["cache_key"] != records[0]["cache_key"]
    assert changed[0]["cache_hit"] is False
    new_file = _window_file(rekeyed)
    assert new_file != first_file and new_file.is_file()
    # The stale copy is left untouched beside the fresh one.
    assert _sha(first_file) == first_sha


@needs_ffmpeg
def test_window_cache_key_binds_only_the_referenced_asset_bytes_end_to_end(py_pack, workspace):
    """Only the assets the window names key it: re-encoding an unreferenced
    registry asset leaves the copy current, re-encoding the referenced one
    makes it stale."""
    (workspace / "extra.mp4").write_bytes((workspace / "base.mp4").read_bytes())
    assets = _assets()
    assets["assets"]["extra"] = {"file": "extra.mp4", "type": "video/mp4", "duration": 6,
                                 "fps": FPS, "resolution": f"{W}x{H}"}
    timeline = _timeline(_clip("a", size=20, backdrop="base"))
    resolved, records = _resolve(workspace, timeline, assets=assets)
    assert records[0]["cache_hit"] is False
    first_file = _window_file(resolved)
    first_sha = _sha(first_file)

    # The element never names "extra"; re-encoding it cannot change the key.
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         f"color=green:s={W}x{H}:r={FPS}:d=6", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         str(workspace / "extra.mp4")],
        check=True, capture_output=True,
    )
    _, unrelated = _resolve(workspace, timeline, assets=assets)
    assert unrelated[0]["cache_key"] == records[0]["cache_key"]
    assert unrelated[0]["cache_hit"] is True

    # The element names "base"; re-encoding it makes the copy stale.
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         f"color=blue:s={W}x{H}:r={FPS}:d=6", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         str(workspace / "base.mp4")],
        check=True, capture_output=True,
    )
    rekeyed, changed = _resolve(workspace, timeline, assets=assets)
    assert changed[0]["cache_key"] != records[0]["cache_key"]
    assert changed[0]["cache_hit"] is False
    new_file = _window_file(rekeyed)
    assert new_file != first_file and new_file.is_file()
    assert _sha(first_file) == first_sha


@needs_ffmpeg
def test_crashing_render_of_another_element_keeps_the_first_approved_copy(py_pack, workspace):
    """A crashing render of a different element (py-crash) caches nothing and leaves the copy."""
    _, approved = _resolve(workspace, _timeline(_clip("a", size=20)))
    approved_file = _cached_mov(workspace, approved[0]["cache_key"])
    assert approved_file.is_file()
    approved_sha = _sha(approved_file)

    with pytest.raises(python_adapter.PythonAdapterError, match="boom"):
        _resolve(workspace, _timeline(_clip("a", "py-crash", size=99)))

    cached = sorted((workspace.parent / "cache").glob("*.mov"))
    assert cached == [approved_file]
    assert _sha(approved_file) == approved_sha
    _, again = _resolve(workspace, _timeline(_clip("a", size=20)))
    assert again[0]["cache_hit"] is True
    assert again[0]["cache_key"] == approved[0]["cache_key"]


@needs_ffmpeg
def test_failed_render_of_the_same_element_keeps_the_last_approved_copy(py_pack, workspace):
    """py-square approved at size 20, then 24; a failed size-99 render of it keeps 24's copy."""
    _resolve(workspace, _timeline(_clip("a", size=20)))
    resolved, last = _resolve(workspace, _timeline(_clip("a", size=24)))
    last_file = _window_file(resolved)
    before = {path: _sha(path) for path in (workspace.parent / "cache").glob("*.mov")}
    assert len(before) == 2

    with pytest.raises(python_adapter.PythonAdapterError, match="rejected size"):
        _resolve(workspace, _timeline(_clip("a", size=99)))

    after = {path: _sha(path) for path in (workspace.parent / "cache").glob("*.mov")}
    assert after == before
    again, hit = _resolve(workspace, _timeline(_clip("a", size=24)))
    assert hit[0]["cache_hit"] is True and hit[0]["cache_key"] == last[0]["cache_key"]
    assert _window_file(again) == last_file and _sha(last_file) == before[last_file]


# -- PG-1 provider-receipt interfaces: not on this base until the join ----------


PG1_RECEIPT_MODULES = (
    "astrid.sdk.invocation",
    "astrid.packs.rendering.actions.render.task_adapter",
    "astrid.packs.rendering.rendering.renderers.ffmpeg.elements",
)
PG1_RECEIPT_INTERFACES = (
    "lookup_clip_copy", "_clip_identity", "execute_clip_task", "freeze_clip_render_request",
)


class ProviderReceiptInterfacesPendingJoin:
    __test__ = True

    def test_pg1_receipt_interfaces_are_absent_until_the_join(self):
        modules = [importlib.import_module(name) for name in PG1_RECEIPT_MODULES]
        for interface in PG1_RECEIPT_INTERFACES:
            for module in modules:
                assert not hasattr(module, interface), (
                    f"{module.__name__}.{interface} now exists. PG-3 provider-receipt cases "
                    "(CR-3/3d/5, EA-2f/g/h) wait for the Plan 128/125 join; replace this "
                    "guard with the receipt tests"
                )
