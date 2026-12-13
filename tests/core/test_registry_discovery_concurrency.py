"""Concurrency contracts for the shared element registry discovery cache."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from astrid.core.element import registry


def _clear_cache():
    registry.clear_default_registry_cache()


def test_clear_waits_for_inflight_discovery_then_forces_new_catalog(monkeypatch, tmp_path: Path):
    old_started = threading.Event()
    release_old = threading.Event()
    clear_started = threading.Event()
    discovery_count = 0

    class FakeRegistry:
        def __init__(self, elements=(), **_kwargs):
            self.elements = tuple(elements)

    def discover_data(*_key):
        nonlocal discovery_count
        discovery_count += 1
        if discovery_count == 1:
            old_started.set()
            assert release_old.wait(10)
            return (("old",), registry.ELEMENT_KIND_REGISTRY, ())
        return (("new",), registry.ELEMENT_KIND_REGISTRY, ())

    monkeypatch.setattr(registry, "_pack_roots", lambda *_args: (tmp_path / "packs",))
    monkeypatch.setattr(registry, "_root_state", lambda _roots: (0,))
    monkeypatch.setattr(registry, "_load_default_registry_data", discover_data)
    monkeypatch.setattr(registry, "ElementRegistry", FakeRegistry)
    monkeypatch.setattr(registry, "create_shared_alias_resolver", lambda: None)
    monkeypatch.setattr(registry, "_register_pack_aliases", lambda *_args: None)
    _clear_cache()

    with ThreadPoolExecutor(max_workers=2) as pool:
        old_discovery = pool.submit(registry.load_default_registry, project_root=tmp_path)
        assert old_started.wait(10)
        clear = pool.submit(lambda: (clear_started.set(), registry.clear_default_registry_cache()))
        assert clear_started.wait(10)
        assert not clear.done()
        release_old.set()
        old_registry = old_discovery.result(timeout=10)
        assert old_registry.elements == ("old",)
        clear.result(timeout=10)

    newest = registry.load_default_registry(project_root=tmp_path)
    assert newest.elements == ("new",)
    assert discovery_count == 2
    _clear_cache()


def test_discovery_for_root_b_finishes_while_root_a_discovery_is_paused(monkeypatch, tmp_path: Path):
    root_a_started = threading.Event()
    release_root_a = threading.Event()

    def load_data(project_root_key, *_args):
        if Path(project_root_key).name == "root-a":
            root_a_started.set()
            assert release_root_a.wait(10)
        return ((), registry.ELEMENT_KIND_REGISTRY, ())

    monkeypatch.setattr(registry, "_pack_roots", lambda project_root, _extra: (Path(project_root),))
    monkeypatch.setattr(registry, "_root_state", lambda _roots: (0,))
    monkeypatch.setattr(registry, "_load_default_registry_data", load_data)
    _clear_cache()
    root_a, root_b = tmp_path / "root-a", tmp_path / "root-b"
    registry.load_default_registry(project_root=root_b)  # warm B before A starts

    with ThreadPoolExecutor(max_workers=1) as pool:
        paused = pool.submit(registry.load_default_registry, project_root=root_a)
        assert root_a_started.wait(10)
        # A warm or cold lookup for another root must not queue behind A's scan.
        result_b = registry.load_default_registry(project_root=root_b)
        assert result_b is not None
        release_root_a.set()
        assert paused.result(timeout=10) is not None
    _clear_cache()


def test_install_during_discovery_is_seen_on_the_next_lookup_retry(monkeypatch, tmp_path: Path):
    packs_root = tmp_path / "packs"
    packs_root.mkdir()
    discovery_started = threading.Event()
    release_discovery = threading.Event()
    calls = 0

    def load_data(*_key):
        nonlocal calls
        calls += 1
        if calls == 1:
            discovery_started.set()
            assert release_discovery.wait(10)
            return ((), registry.ELEMENT_KIND_REGISTRY, ())
        return (("installed",), registry.ELEMENT_KIND_REGISTRY, ())

    class FakeRegistry:
        def __init__(self, elements=(), **_kwargs):
            self.elements = set(elements)

        def register(self, element):
            self.elements.add(element)

        def get(self, _kind, element_id):
            return element_id if element_id in self.elements else None

    monkeypatch.setattr(registry, "ElementRegistry", FakeRegistry)
    monkeypatch.setattr(registry, "create_shared_alias_resolver", lambda: None)
    monkeypatch.setattr(registry, "_register_pack_aliases", lambda *_args: None)
    monkeypatch.setattr(registry, "_pack_roots", lambda *_args: (packs_root,))
    monkeypatch.setattr(registry, "_load_default_registry_data", load_data)
    _clear_cache()

    with ThreadPoolExecutor(max_workers=1) as pool:
        initial = pool.submit(registry.load_default_registry, project_root=tmp_path)
        assert discovery_started.wait(10)
        (packs_root / "installed-pack").mkdir()
        release_discovery.set()
        initial.result(timeout=10)

    found, refreshed = registry.lookup_default_registry(
        lambda loaded: loaded.get("effects", "installed"), project_root=tmp_path
    )
    assert found == "installed"
    assert "installed" in refreshed.elements
    assert calls == 2
    _clear_cache()


def test_miss_rediscovers_when_managed_pack_root_is_activated(monkeypatch, tmp_path: Path):
    from types import SimpleNamespace

    from astrid.core.pack import source_setup

    active = []
    newly_active_root = tmp_path / "managed-source" / "packs"
    sampled_root_states = []
    discoveries = 0

    class FakeRegistry:
        def __init__(self, elements=(), **_kwargs):
            self.elements = set(elements)

        def get(self, _kind, element_id):
            return element_id if element_id in self.elements else None

    def root_state(roots):
        sample = {Path(root): 7 for root in roots}
        sampled_root_states.append(sample)
        return tuple((str(root), sample[Path(root)]) for root in roots)

    def load_data(*_key):
        nonlocal discoveries
        discoveries += 1
        elements = ("newly-active",) if discoveries > 1 else ()
        return (elements, registry.ELEMENT_KIND_REGISTRY, ())

    monkeypatch.setattr(source_setup, "active_sources", lambda *, verify=False: tuple(active))
    monkeypatch.setattr(registry, "ElementRegistry", FakeRegistry)
    monkeypatch.setattr(registry, "create_shared_alias_resolver", lambda: None)
    monkeypatch.setattr(registry, "_register_pack_aliases", lambda *_args: None)
    monkeypatch.setattr(registry, "_root_state", root_state)
    monkeypatch.setattr(registry, "_load_default_registry_data", load_data)
    _clear_cache()

    assert not newly_active_root.exists()
    registry.load_default_registry(project_root=tmp_path)
    initial_roots = set(sampled_root_states[0])
    assert newly_active_root not in initial_roots

    newly_active_root.mkdir(parents=True)
    active.append(SimpleNamespace(pack_root=newly_active_root))
    found, refreshed = registry.lookup_default_registry(
        lambda loaded: loaded.get("effects", "newly-active"), project_root=tmp_path
    )

    assert len(sampled_root_states) >= 2
    assert newly_active_root in sampled_root_states[-1]
    assert all(sampled_root_states[0][root] == sampled_root_states[-1][root]
               for root in initial_roots)
    assert found == "newly-active"
    assert "newly-active" in refreshed.elements
    assert discoveries == 2
    _clear_cache()


def test_warm_hit_follows_retargeted_project_symlink(monkeypatch, tmp_path: Path):
    class FakeRegistry:
        def __init__(self, elements=(), **_kwargs):
            self.elements = dict(elements)

        def get(self, _kind, element_id):
            return self.elements.get(element_id)

    root_a, root_b = tmp_path / "project-a", tmp_path / "project-b"
    root_a.mkdir()
    root_b.mkdir()
    link = tmp_path / "project"
    link.symlink_to(root_a, target_is_directory=True)
    monkeypatch.setattr(registry, "ElementRegistry", FakeRegistry)
    monkeypatch.setattr(registry, "create_shared_alias_resolver", lambda: None)
    monkeypatch.setattr(registry, "_register_pack_aliases", lambda *_args: None)
    monkeypatch.setattr(registry, "_pack_roots", lambda root, _extra: (Path(root),))
    monkeypatch.setattr(registry, "_root_state", lambda _roots: (0,))
    monkeypatch.setattr(
        registry, "_load_default_registry_data",
        lambda root, *_args: ((("known", Path(root).name),), registry.ELEMENT_KIND_REGISTRY, ()),
    )
    _clear_cache()
    try:
        lookup = lambda loaded: loaded.get("effects", "known")
        found, _ = registry.lookup_default_registry(lookup, project_root=link)
        assert found == "project-a"
        found, _ = registry.lookup_default_registry(lookup, project_root=link)
        assert found == "project-a"  # known-key warm hit
        link.unlink()
        link.symlink_to(root_b, target_is_directory=True)
        found, _ = registry.lookup_default_registry(lookup, project_root=link)
        assert found == "project-b"
    finally:
        _clear_cache()


def test_warm_hit_and_unchanged_miss_resolve_once_per_lookup(monkeypatch, tmp_path: Path):
    class FakeRegistry:
        def __init__(self, elements=(), **_kwargs):
            self.elements = set(elements)

        def get(self, _kind, element_id):
            return element_id if element_id in self.elements else None

    monkeypatch.setattr(registry, "ElementRegistry", FakeRegistry)
    monkeypatch.setattr(registry, "create_shared_alias_resolver", lambda: None)
    monkeypatch.setattr(registry, "_register_pack_aliases", lambda *_args: None)
    monkeypatch.setattr(registry, "_pack_roots", lambda *_args: (tmp_path / "packs",))
    monkeypatch.setattr(registry, "_root_state", lambda _roots: (0,))
    monkeypatch.setattr(
        registry,
        "_load_default_registry_data",
        lambda *_args: (("known",), registry.ELEMENT_KIND_REGISTRY, ()),
    )
    _clear_cache()
    registry.load_default_registry(project_root=tmp_path)  # warm and normalize the key

    resolve_calls = 0
    original_resolve = Path.resolve

    def counted_resolve(path, *args, **kwargs):
        nonlocal resolve_calls
        resolve_calls += 1
        return original_resolve(path, *args, **kwargs)

    deepcopy_calls = 0
    original_deepcopy = registry.deepcopy

    def counted_deepcopy(value):
        nonlocal deepcopy_calls
        deepcopy_calls += 1
        return original_deepcopy(value)

    monkeypatch.setattr(Path, "resolve", counted_resolve)
    monkeypatch.setattr(registry, "deepcopy", counted_deepcopy)

    lookup_calls = 0

    def find_known(loaded):
        nonlocal lookup_calls
        lookup_calls += 1
        return loaded.get("effects", "known")

    found, _ = registry.lookup_default_registry(find_known, project_root=tmp_path)
    assert found == "known"
    assert resolve_calls == 1

    deepcopy_calls = 0
    lookup_calls = 0

    def find_absent(loaded):
        nonlocal lookup_calls
        lookup_calls += 1
        return loaded.get("effects", "absent")

    absent, _ = registry.lookup_default_registry(find_absent, project_root=tmp_path)
    assert absent is None
    assert resolve_calls == 2
    assert deepcopy_calls == 2
    assert lookup_calls == 2
    _clear_cache()


def test_catalog_old_assembly_cannot_refill_after_newer_registry_publication(monkeypatch):
    from dataclasses import replace

    from astrid.core.element import catalog

    base = registry.load_default_registry()
    template = base.get("effects", "text-card")
    old_definition = replace(
        template,
        id="catalog-race-old",
        metadata={**template.metadata, "publication": "old"},
    )
    new_definition = replace(
        template,
        id="catalog-race-new",
        metadata={**template.metadata, "publication": "new"},
    )
    old_registry = registry.ElementRegistry([old_definition])
    new_registry = registry.ElementRegistry([new_definition])
    old_assembly_started = threading.Event()
    release_old_assembly = threading.Event()
    current = {"registry": old_registry}
    assembly_count = 0

    def assemble(*, project_root, **_kwargs):
        nonlocal assembly_count
        assembly_count += 1
        if assembly_count == 1:
            snapshot = old_registry
            old_assembly_started.set()
            assert release_old_assembly.wait(10)
            return snapshot
        return current["registry"]

    def lookup(lookup_fn, *, project_root=None):
        assembled = catalog._registry()
        return lookup_fn(assembled), assembled

    monkeypatch.setattr(catalog, "load_default_registry", assemble)
    monkeypatch.setattr(catalog, "lookup_default_registry", lookup)

    with ThreadPoolExecutor(max_workers=1) as pool:
        old_catalog_list = pool.submit(catalog.list_effect_ids)
        assert old_assembly_started.wait(10)
        current["registry"] = new_registry  # publish the newer registry while old assembly is paused
        release_old_assembly.set()
        assert "catalog-race-old" in old_catalog_list.result(timeout=10)

    ids = catalog.list_effect_ids()
    assert "catalog-race-new" in ids
    assert "catalog-race-old" not in ids
    assert catalog.read_effect_meta("catalog-race-new")["publication"] == "new"


def test_registry_root_state_decrease_still_triggers_refresh(monkeypatch, tmp_path: Path):
    states = iter(((100,), (99,)))
    loads = 0

    class FakeRegistry:
        def __init__(self, elements=(), **_kwargs):
            self.elements = tuple(elements)

        def get(self, _kind, element_id):
            return element_id if element_id in self.elements else None

    def load_data(*_key):
        nonlocal loads
        loads += 1
        return (("refreshed",) if loads > 1 else ("old",), registry.ELEMENT_KIND_REGISTRY, ())

    monkeypatch.setattr(registry, "_pack_roots", lambda *_args: (tmp_path / "packs",))
    monkeypatch.setattr(registry, "_root_state", lambda _roots: next(states))
    monkeypatch.setattr(registry, "_load_default_registry_data", load_data)
    monkeypatch.setattr(registry, "ElementRegistry", FakeRegistry)
    monkeypatch.setattr(registry, "create_shared_alias_resolver", lambda: None)
    monkeypatch.setattr(registry, "_register_pack_aliases", lambda *_args: None)
    _clear_cache()
    registry.load_default_registry(project_root=tmp_path)

    refreshed, _ = registry.lookup_default_registry(
        lambda loaded: loaded.get("effects", "refreshed"), project_root=tmp_path
    )
    assert refreshed == "refreshed"
    assert loads == 2  # the lower root stamp still triggers one refresh
    key = (str(tmp_path.resolve()), False, ())
    assert registry._default_registry_cache[key][1] == (99,)
    _clear_cache()


def test_blocked_miss_observes_registry_published_by_peer(monkeypatch, tmp_path: Path):
    miss_computed = threading.Event()
    release_miss = threading.Event()
    state = {"mtime": 0}
    discoveries = 0

    class FakeRegistry:
        def __init__(self, elements=(), **_kwargs):
            self.elements = set(elements)

        def register(self, element):
            self.elements.add(element)

        def get(self, _kind, element_id):
            return element_id if element_id in self.elements else None

    def load_data(*_key):
        nonlocal discoveries
        discoveries += 1
        return (("installed",) if discoveries > 1 else (), registry.ELEMENT_KIND_REGISTRY, ())

    monkeypatch.setattr(registry, "ElementRegistry", FakeRegistry)
    monkeypatch.setattr(registry, "create_shared_alias_resolver", lambda: None)
    monkeypatch.setattr(registry, "_register_pack_aliases", lambda *_args: None)
    monkeypatch.setattr(registry, "_pack_roots", lambda *_args: (tmp_path / "packs",))
    monkeypatch.setattr(registry, "_root_state", lambda _roots: (state["mtime"],))
    monkeypatch.setattr(registry, "_load_default_registry_data", load_data)
    _clear_cache()
    registry.load_default_registry(project_root=tmp_path)  # publish the old, empty registry

    def blocked_lookup(loaded):
        miss = loaded.get("effects", "installed")
        if threading.current_thread().name.startswith("reader_"):
            miss_computed.set()
            assert release_miss.wait(10)
        return miss

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="reader") as pool:
        blocked_reader = pool.submit(registry.lookup_default_registry, blocked_lookup, project_root=tmp_path)
        assert miss_computed.wait(10)
        state["mtime"] = 1  # the pack install changes the discovery root
        found_by_peer, _ = registry.lookup_default_registry(
            lambda loaded: loaded.get("effects", "installed"), project_root=tmp_path
        )
        assert found_by_peer == "installed"
        release_miss.set()
        found_by_blocked, _ = blocked_reader.result(timeout=10)

    assert found_by_blocked == "installed"
    still_absent, _ = registry.lookup_default_registry(
        lambda loaded: loaded.get("effects", "still-absent"), project_root=tmp_path
    )
    assert still_absent is None
    assert discoveries == 2
    _clear_cache()


def test_miss_during_discovery_waits_for_and_returns_new_publication(monkeypatch, tmp_path: Path):
    """A concurrent miss waits for the discovery already refreshing its root."""
    discovery_started = threading.Event()
    release_discovery = threading.Event()
    arriving_started = threading.Event()
    arriving_lookup_missed = threading.Event()
    waiting_on_lock = threading.Event()
    state = {"mtime": 0}
    discoveries = 0

    class FakeRegistry:
        def __init__(self, elements=(), **_kwargs):
            self.elements = set(elements)

        def register(self, element):
            self.elements.add(element)

        def get(self, _kind, element_id):
            return element_id if element_id in self.elements else None

    def load_data(*_key):
        nonlocal discoveries
        discoveries += 1
        if discoveries == 1:
            return ((), registry.ELEMENT_KIND_REGISTRY, ())
        discovery_started.set()
        assert release_discovery.wait(10)
        return (("installed",), registry.ELEMENT_KIND_REGISTRY, ())

    monkeypatch.setattr(registry, "ElementRegistry", FakeRegistry)
    monkeypatch.setattr(registry, "create_shared_alias_resolver", lambda: None)
    monkeypatch.setattr(registry, "_register_pack_aliases", lambda *_args: None)
    monkeypatch.setattr(registry, "_pack_roots", lambda *_args: (tmp_path / "packs",))
    monkeypatch.setattr(registry, "_root_state", lambda _roots: (state["mtime"],))
    monkeypatch.setattr(registry, "_load_default_registry_data", load_data)
    _clear_cache()
    registry.load_default_registry(project_root=tmp_path)  # publish an empty registry
    state["mtime"] = 1  # the pack install changes the root before discovery starts

    def lookup(loaded):
        return loaded.get("effects", "installed")

    def arriving_lookup(loaded):
        result = loaded.get("effects", "installed")
        if result is None:
            arriving_lookup_missed.set()
        return result

    def arrive():
        arriving_started.set()
        return registry.lookup_default_registry(arriving_lookup, project_root=tmp_path)

    original_lock = registry._default_registry_lock

    class ObservedLock:
        def __enter__(self):
            if threading.current_thread().name == "registry-miss_1":
                waiting_on_lock.set()
            return original_lock.__enter__()

        def __exit__(self, *args):
            return original_lock.__exit__(*args)

    monkeypatch.setattr(registry, "_default_registry_lock", ObservedLock())
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="registry-miss") as pool:
        refreshing_miss = pool.submit(registry.lookup_default_registry, lookup, project_root=tmp_path)
        assert discovery_started.wait(10)
        arriving_miss = pool.submit(arrive)
        assert arriving_started.wait(10)
        # The arriving reader must actually observe a miss before discovery completes.
        assert arriving_lookup_missed.wait(10)
        assert waiting_on_lock.wait(10)
        # A second miss must queue behind discovery rather than start another scan.
        assert not arriving_miss.done()
        release_discovery.set()
        found_first, first_registry = refreshing_miss.result(timeout=10)
        found_second, second_registry = arriving_miss.result(timeout=10)

    assert found_first == found_second == "installed"
    assert "installed" in first_registry.elements
    assert "installed" in second_registry.elements
    assert discoveries == 2  # one initial publication and one shared refresh
    _clear_cache()
    # Publicly returned registries must not mutate the published snapshot.
    monkeypatch.undo()
    first = registry.load_default_registry()
    original = first.get("effects", "text-card")
    original_label = original.metadata["label"]
    original.metadata["label"] = "caller mutation"
    first.register(replace(original, id="caller-only-element"))

    second = registry.load_default_registry()
    assert second.get("effects", "text-card").metadata["label"] == original_label
    assert "caller-only-element" not in {item.id for item in second.list("effects")}
    _clear_cache()


def test_hit_during_peer_removal_refresh_is_revalidated(monkeypatch, tmp_path: Path):
    """A hit served from a snapshot a peer is refreshing past must revalidate (#1542).

    The pack removal changes the root state while a peer discovery is paused.
    An arriving lookup first sees the stale snapshot hit, then must wait for
    the serialized revalidation instead of returning the removed element.
    """
    discovery_started = threading.Event()
    release_discovery = threading.Event()
    stale_hit_seen = threading.Event()
    state = {"mtime": 0}
    discoveries = 0

    class FakeRegistry:
        def __init__(self, elements=(), **_kwargs):
            self.elements = set(elements)

        def register(self, element):
            self.elements.add(element)

        def get(self, _kind, element_id):
            return element_id if element_id in self.elements else None

    def load_data(*_key):
        nonlocal discoveries
        discoveries += 1
        if discoveries == 1:
            return (("known",), registry.ELEMENT_KIND_REGISTRY, ())
        # The removal refresh: paused mid-discovery, corpus has no "known".
        discovery_started.set()
        assert release_discovery.wait(10)
        return ((), registry.ELEMENT_KIND_REGISTRY, ())

    def find_removed(loaded):
        result = loaded.get("effects", "known")
        if result is not None and threading.current_thread().name.startswith("arriving"):
            stale_hit_seen.set()
        return result

    monkeypatch.setattr(registry, "ElementRegistry", FakeRegistry)
    monkeypatch.setattr(registry, "create_shared_alias_resolver", lambda: None)
    monkeypatch.setattr(registry, "_register_pack_aliases", lambda *_args: None)
    monkeypatch.setattr(registry, "_pack_roots", lambda *_args: (tmp_path / "packs",))
    monkeypatch.setattr(registry, "_root_state", lambda _roots: (state["mtime"],))
    monkeypatch.setattr(registry, "_load_default_registry_data", load_data)
    _clear_cache()
    registry.load_default_registry(project_root=tmp_path)  # warm: publishes "known" at state 0
    state["mtime"] = 1  # the pack removal changes the root state

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="arriving") as pool:
        refreshing = pool.submit(
            registry.lookup_default_registry,
            lambda loaded: loaded.get("effects", "known"),
            project_root=tmp_path,
        )
        assert discovery_started.wait(10)
        arriving = pool.submit(registry.lookup_default_registry, find_removed, project_root=tmp_path)
        assert stale_hit_seen.wait(10)
        # The arriving hit must not return the removed element from the stale
        # snapshot; it waits for the peer publication to revalidate against.
        assert not arriving.done()
        release_discovery.set()
        found_refreshing, _ = refreshing.result(timeout=10)
        found_arriving, registry_after = arriving.result(timeout=10)

    assert found_refreshing is None
    assert found_arriving is None
    assert "known" not in registry_after.elements
    assert discoveries == 2  # one initial publication and one shared removal refresh
    _clear_cache()
