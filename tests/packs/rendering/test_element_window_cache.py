"""CPU witnesses for the bounded, Runtime-owned derived window cache."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.rendering.contracts import SCHEMA_VERSION, RenderRequest
from astrid.packs.rendering.rendering.renderers.ffmpeg import elements
from tests.packs.rendering.test_ffmpeg_elements import (
    _card,
    _timeline,
    registered_chapter_card,  # noqa: F401 - real installed Remotion declaration
)


@pytest.fixture
def cache_env(tmp_path, monkeypatch, registered_chapter_card):
    data = tmp_path / "runtime-data"
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(data))
    monkeypatch.setenv("ASTRID_TIMELINE_FRAME_CACHE", str(tmp_path / "old-frame-cache"))
    monkeypatch.setattr(elements, "_element_digests", lambda *a, **k: {"chapter-card": "src"})
    monkeypatch.setattr(elements, "renderer_digest", lambda *a: "remotion")
    calls = []

    def render(request, sub, *, workspace, config):
        calls.append(sub)
        workspace.mkdir(parents=True, exist_ok=True)
        produced = workspace / "element-window.mov"
        # Fixed-size, input-dependent CPU payload. The existing FFmpeg tests
        # independently compose actual alpha MOVs through this same cache.
        produced.write_bytes(hashlib.sha256(json.dumps(sub, sort_keys=True).encode()).digest())
        return produced

    def resolve(label="same", *, renderer=None, workspace=None):
        workspace = workspace or tmp_path / f"consumer-{uuid.uuid4().hex}"
        workspace.mkdir(parents=True, exist_ok=True)
        timeline = _timeline(_card("card", 0, titleLines=[label]))
        assets = {"assets": {"base": {"file": str(data / "original.mp4"), "type": "video/mp4"}}}
        (workspace / "timeline.json").write_text(json.dumps(timeline))
        (workspace / "assets.json").write_text(json.dumps(assets))
        request = RenderRequest(
            schema_version=SCHEMA_VERSION, timeline_path=str(workspace / "timeline.json"),
            assets_registry_path=str(workspace / "assets.json"), output_name="out.mp4",
        )
        resolved, records = elements.resolve_element_clips(
            request, workspace=workspace, timeline_data=timeline, assets=assets, config={},
            render_window=renderer or render,
        )
        registry = json.loads(Path(resolved.assets_registry_path).read_text())["assets"]
        path = Path(registry[elements.INTERMEDIATE_PREFIX + "0"]["file"])
        return SimpleNamespace(path=path, key=records[0]["cache_key"], hit=records[0]["cache_hit"],
                               workspace=workspace, registry=registry)

    return SimpleNamespace(data=data, root=data / "cache/element-windows", calls=calls,
                           render=render, resolve=resolve)


def _entries(root):
    return {path.parent.name for path in root.glob("*/entry.json")}


def test_cache_uses_the_existing_runtime_root(cache_env, monkeypatch):
    from astrid.sdk import storage_root

    assert elements.cache_root() == cache_env.root
    selected = cache_env.data / "persisted-selection"
    monkeypatch.setattr(storage_root, "resolve_runtime_data_root", lambda: selected)
    assert elements.cache_root() == selected / "cache/element-windows"
    assert not cache_env.root.exists()  # Selection itself creates no state.


def test_repeat_hits_changed_identity_misses_and_consumers_own_bytes(cache_env):
    first = cache_env.resolve()
    second = cache_env.resolve()
    changed = cache_env.resolve("edited")
    assert (first.hit, second.hit, changed.hit) == (False, True, False)
    assert first.key == second.key and changed.key != first.key
    assert len(cache_env.calls) == 2
    for result in (first, second, changed):
        assert result.path.is_relative_to(result.workspace)
        assert not result.path.is_relative_to(cache_env.root)
        assert result.path.stat().st_nlink == 1
    assert first.path.read_bytes() == second.path.read_bytes()
    assert changed.path.read_bytes() != first.path.read_bytes()
    # Damage to a shared derived file cannot truncate a live consumer's copy.
    (cache_env.root / first.key / "window.mov").write_bytes(b"damaged")
    assert len(first.path.read_bytes()) == len(second.path.read_bytes()) == 32


def test_new_interpreter_reuses_published_entry(cache_env, tmp_path):
    first = cache_env.resolve()
    destination = tmp_path / "after-restart/window.mov"
    child = subprocess.run(
        [sys.executable, "-c", "\n".join([
            "import sys", "from pathlib import Path",
            "from astrid.packs.rendering.rendering.renderers.ffmpeg.elements import _WindowCache",
            "assert _WindowCache().read(sys.argv[1], Path(sys.argv[2]))",
        ]), first.key, str(destination)],
        check=True, capture_output=True, text=True, timeout=30,
    )
    assert child.returncode == 0
    assert destination.read_bytes() == first.path.read_bytes()
    assert len(cache_env.calls) == 1


@pytest.mark.parametrize("removal", ["before-copy", "after-copy"])
def test_bytes_removed_during_lookup_are_recovered(cache_env, monkeypatch, removal):
    first = cache_env.resolve()
    video = cache_env.root / first.key / "window.mov"
    copyfile = shutil.copyfile

    def remove_during_copy(source, destination, *args, **kwargs):
        if Path(source) == video:
            if removal == "before-copy":
                video.unlink()
            else:
                result = copyfile(source, destination, *args, **kwargs)
                shutil.rmtree(video.parent)
                return result
        return copyfile(source, destination, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(elements.shutil, "copyfile", remove_during_copy)
        recovered = cache_env.resolve()
    assert recovered.hit == (removal == "after-copy")
    assert recovered.path.read_bytes() == first.path.read_bytes()
    assert cache_env.resolve().path.read_bytes() == first.path.read_bytes()


@pytest.mark.parametrize("limit", ["bytes", "entries"])
def test_limits_evict_least_recently_used_complete_entries(cache_env, monkeypatch, limit):
    first, second = cache_env.resolve("first"), cache_env.resolve("second")
    # Keep the original two-entry LRU budget, now including each manifest.
    two_entries = sum(p.stat().st_size for p in cache_env.root.glob("*/window.mov"))
    two_entries += sum(p.stat().st_size for p in cache_env.root.glob("*/entry.json"))
    if limit == "bytes":
        monkeypatch.setattr(elements, "WINDOW_CACHE_MAX_BYTES", two_entries)
    else:
        monkeypatch.setattr(elements, "WINDOW_CACHE_MAX_ENTRIES", 2)
    os.utime(cache_env.root / first.key, ns=(1, 1))
    os.utime(cache_env.root / second.key, ns=(2, 2))
    assert cache_env.resolve("first").hit
    third = cache_env.resolve("third")
    assert _entries(cache_env.root) == {first.key, third.key}
    assert sum(p.stat().st_size for p in cache_env.root.glob("*/window.mov")) <= 64
    assert sum(p.stat().st_size for key in _entries(cache_env.root)
               for p in (cache_env.root / key).iterdir()) <= two_entries
    # A resolved consumer survives after its shared cache entry is evicted.
    assert second.path.is_file() and len(second.path.read_bytes()) == 32
    regenerated = cache_env.resolve("second")
    assert not regenerated.hit and regenerated.path.read_bytes() == second.path.read_bytes()


@pytest.mark.parametrize("damage", ["missing", "truncated", "corrupt", "no-manifest", "partial-manifest"])
def test_missing_or_partial_entry_regenerates_without_changing_last_good(cache_env, damage):
    first = cache_env.resolve()
    good = first.path.read_bytes()
    entry = cache_env.root / first.key
    if damage == "missing":
        (entry / "window.mov").unlink()
    elif damage == "truncated":
        (entry / "window.mov").write_bytes(good[:3])
    elif damage == "corrupt":
        (entry / "window.mov").write_bytes(b"x" * len(good))
    elif damage == "no-manifest":
        (entry / "entry.json").unlink()
    else:
        (entry / "entry.json").write_text('{"format":')
    repaired = cache_env.resolve()
    assert not repaired.hit and repaired.key == first.key
    assert repaired.path.read_bytes() == first.path.read_bytes() == good
    assert cache_env.resolve().hit and len(cache_env.calls) == 2


@pytest.mark.parametrize("limit", ["bytes", "entries"])
def test_other_keys_recover_abandoned_final_entries(cache_env, monkeypatch, limit):
    damaged = [cache_env.resolve(label) for label in
               ("missing-video", "short-video", "missing-manifest", "partial-manifest")]
    good = [item.path.read_bytes() for item in damaged]
    paths = [cache_env.root / item.key for item in damaged]
    # Damage previously published keys, not arbitrary synthetic directories.
    (paths[0] / "window.mov").unlink()
    (paths[1] / "window.mov").write_bytes(good[1][:3])
    (paths[2] / "entry.json").unlink()
    (paths[3] / "entry.json").write_text('{"format":')

    # Account for the actual bytes of one complete pair, including metadata.
    expected = len(good[0]) + (paths[0] / "entry.json").stat().st_size
    if limit == "bytes":
        monkeypatch.setattr(elements, "WINDOW_CACHE_MAX_BYTES", expected)
    else:
        monkeypatch.setattr(elements, "WINDOW_CACHE_MAX_ENTRIES", 1)

    first = cache_env.resolve("new-first")
    assert not first.hit
    assert all(not path.exists() for path in paths)
    second = cache_env.resolve("new-second")
    assert not second.hit
    assert {path.name for path in cache_env.root.iterdir()
            if elements._CACHE_KEY.fullmatch(path.name)} == {second.key}
    assert _entries(cache_env.root) == {second.key}
    assert sum(p.stat().st_size for p in (cache_env.root / second.key).iterdir()) == expected
    assert cache_env.resolve("new-second").hit
    assert len(cache_env.calls) == 6  # Never request the damaged keys again.
    assert [item.path.read_bytes() for item in damaged] == good
    assert len(first.path.read_bytes()) == len(second.path.read_bytes()) == 32


def test_abandoned_entries_with_references_or_unknown_files_are_not_reclaimed(
    cache_env, monkeypatch, tmp_path,
):
    referenced = cache_env.resolve("referenced")
    unfamiliar = cache_env.resolve("unfamiliar")
    reference_dir = cache_env.root / referenced.key
    unfamiliar_dir = cache_env.root / unfamiliar.key
    outside = tmp_path / "outstanding-reference.mov"
    os.link(reference_dir / "window.mov", outside)
    (reference_dir / "entry.json").unlink()
    (unfamiliar_dir / "entry.json").unlink()
    unknown = unfamiliar_dir / "original.mov"
    unknown.write_bytes(b"must survive")

    monkeypatch.setattr(elements, "WINDOW_CACHE_MAX_ENTRIES", 0)
    cache_env.resolve("unrelated")
    assert (reference_dir / "window.mov").read_bytes() == outside.read_bytes()
    assert outside.read_bytes() == referenced.path.read_bytes()
    assert unknown.read_bytes() == b"must survive"
    assert (unfamiliar_dir / "window.mov").read_bytes() == unfamiliar.path.read_bytes()

    outside.unlink()
    cache_env.resolve("another-unrelated")
    assert not reference_dir.exists()
    assert len(referenced.path.read_bytes()) == 32
    assert unknown.read_bytes() == b"must survive"
    assert (unfamiliar_dir / "window.mov").read_bytes() == unfamiliar.path.read_bytes()


@pytest.mark.parametrize("limit", ["oversized", "disabled"])
def test_unretained_windows_still_have_complete_consumer_files(cache_env, monkeypatch, limit):
    monkeypatch.setattr(elements, "WINDOW_CACHE_MAX_BYTES" if limit == "oversized"
                        else "WINDOW_CACHE_MAX_ENTRIES", 31 if limit == "oversized" else 0)
    first, second = cache_env.resolve(), cache_env.resolve()
    assert not first.hit and not second.hit and len(cache_env.calls) == 2
    assert first.path.read_bytes() == second.path.read_bytes()
    assert _entries(cache_env.root) == set()


def test_live_reference_is_ineligible_until_released(cache_env, monkeypatch, tmp_path):
    first = cache_env.resolve()
    referenced = tmp_path / "outstanding-reference.mov"
    os.link(cache_env.root / first.key / "window.mov", referenced)
    monkeypatch.setattr(elements, "WINDOW_CACHE_MAX_ENTRIES", 0)
    assert elements._WindowCache().read(first.key, tmp_path / "consumer-1.mov")
    assert _entries(cache_env.root) == {first.key}
    assert referenced.read_bytes() == first.path.read_bytes()
    referenced.unlink()
    assert elements._WindowCache().read(first.key, tmp_path / "consumer-2.mov")
    assert _entries(cache_env.root) == set()
    assert first.path.is_file()


def test_pruning_leaves_managed_objects_originals_exports_and_unowned_files(cache_env, monkeypatch):
    first = cache_env.resolve()
    protected = [
        cache_env.data / "runtime/realms/test/objects/managed-clip.mov",
        cache_env.data / "original.mp4",
        first.workspace / "outputs/final-export.mp4",
        cache_env.root / "unowned.mov",
        cache_env.root / ("f" * 64) / "original.mov",
    ]
    for path in protected:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"must survive")
    monkeypatch.setattr(elements, "WINDOW_CACHE_MAX_ENTRIES", 1)
    cache_env.resolve("edited")
    assert not (cache_env.root / first.key).exists()
    assert all(path.read_bytes() == b"must survive" for path in protected)


def test_linked_entry_is_never_followed_or_reclaimed(cache_env, monkeypatch):
    first = cache_env.resolve()
    managed = cache_env.data / "managed.mov"
    managed.write_bytes(first.path.read_bytes())
    video = cache_env.root / first.key / "window.mov"
    video.unlink()
    video.symlink_to(managed)
    monkeypatch.setattr(elements, "WINDOW_CACHE_MAX_ENTRIES", 1)
    repaired = cache_env.resolve()
    cache_env.resolve("newer")
    assert not repaired.hit and video.is_symlink()
    assert managed.read_bytes() == repaired.path.read_bytes() == first.path.read_bytes()


def test_symlinked_cache_root_is_refused(cache_env, tmp_path):
    elsewhere = tmp_path / "managed"
    elsewhere.mkdir()
    cache_env.root.parent.mkdir(parents=True)
    cache_env.root.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(ValueError, match="cache contains a symlink"):
        cache_env.resolve()
    assert list(elsewhere.iterdir()) == []


def test_abandoned_publication_is_recovered(cache_env):
    cache_env.root.mkdir(parents=True)
    abandoned = cache_env.root / (".writing-" + "a" * 32)
    abandoned.mkdir()
    (abandoned / "window.mov").write_bytes(b"partial bytes")
    first = cache_env.resolve()
    assert not first.hit and not abandoned.exists()
    assert cache_env.resolve().hit


def test_failed_render_leaves_previous_consumer_and_no_published_partial(cache_env):
    first = cache_env.resolve()
    good = first.path.read_bytes()

    def failed(request, sub, *, workspace, config):
        (workspace / "element-window.mov").write_bytes(b"partial")
        raise RuntimeError("renderer failed")

    with pytest.raises(RuntimeError, match="renderer failed"):
        cache_env.resolve("changed", renderer=failed, workspace=first.workspace)
    assert first.path.read_bytes() == good
    assert _entries(cache_env.root) == {first.key}
    assert not list(cache_env.root.glob(".writing-*"))
    assert not cache_env.resolve("changed").hit


def test_concurrent_render_survives_eviction_and_same_key_renders_once(cache_env, monkeypatch):
    monkeypatch.setattr(elements, "WINDOW_CACHE_MAX_ENTRIES", 1)
    first = cache_env.resolve("old")
    started, release = threading.Event(), threading.Event()
    active = []

    def slow(request, sub, *, workspace, config):
        partial = workspace / "element-window.mov"
        partial.write_bytes(b"in progress")
        active.append(partial)
        started.set()
        assert release.wait(20), "test did not release its renderer"
        return cache_env.render(request, sub, workspace=workspace, config=config)

    with ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(cache_env.resolve, "slow", renderer=slow)
        try:
            assert started.wait(20)
            duplicate = pool.submit(cache_env.resolve, "slow", renderer=slow)
            other = cache_env.resolve("other")
            assert active[0].read_bytes() == b"in progress"
            assert first.path.is_file() and other.path.is_file()
            assert _entries(cache_env.root) == {other.key}
        finally:
            release.set()
        finished, reused = running.result(timeout=20), duplicate.result(timeout=20)
    assert not finished.hit and reused.hit and finished.key == reused.key
    assert len(active) == 1  # The second producer waited for the same key.
    assert finished.path.read_bytes() == reused.path.read_bytes()
    assert other.path.is_file()  # Still referenced after the next publication.


def test_publication_is_atomic_and_a_second_process_cannot_reap_active_staging(cache_env, monkeypatch, tmp_path):
    copying, release = threading.Event(), threading.Event()
    copyfile = shutil.copyfile
    stages = []

    def slow_copy(source, destination, *args, **kwargs):
        destination = Path(destination)
        if destination.parent.name.startswith(".writing-"):
            stages.append(destination.parent)
            destination.write_bytes(b"partial")
            copying.set()
            assert release.wait(20)
        return copyfile(source, destination, *args, **kwargs)

    monkeypatch.setattr(elements.shutil, "copyfile", slow_copy)
    child = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(cache_env.resolve)
        try:
            assert copying.wait(20)
            assert not _entries(cache_env.root)
            assert (stages[0] / "window.mov").read_bytes() == b"partial"
            # A fresh process tries a cache lookup (which includes recovery).
            # It must wait for the real interprocess lock, not delete staging.
            child = subprocess.Popen(
                [sys.executable, "-c", "\n".join([
                    "from pathlib import Path", "import sys",
                    "from astrid.packs.rendering.rendering.renderers.ffmpeg.elements import _WindowCache",
                    "print('ready', flush=True)",
                    "_WindowCache().read('0' * 64, Path(sys.argv[1]))",
                ]), str(tmp_path / "second-process.mov")],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            assert child.stdout.readline().strip() == "ready"
            with pytest.raises(subprocess.TimeoutExpired):
                child.communicate(timeout=0.2)
            assert stages[0].exists()
        finally:
            release.set()
            if child is not None:
                try:
                    _, errors = child.communicate(timeout=20)
                    assert child.returncode == 0, errors
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait()
        first = pending.result(timeout=20)
    assert _entries(cache_env.root) == {first.key}
    assert not stages[0].exists() and cache_env.resolve().hit


def test_failed_atomic_publication_cleans_staging_and_regenerates(cache_env, monkeypatch):
    replace = os.replace

    def fail(source, destination):
        if Path(source).name.startswith(".writing-"):
            raise OSError("publication interrupted")
        return replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(elements.os, "replace", fail)
        with pytest.raises(OSError, match="publication interrupted"):
            cache_env.resolve()
    assert _entries(cache_env.root) == set()
    assert not list(cache_env.root.glob(".writing-*"))
    assert not cache_env.resolve().hit
    assert cache_env.resolve().hit
