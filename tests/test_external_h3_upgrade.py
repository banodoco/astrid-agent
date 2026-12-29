"""EX-4: the default switches atomically from the bundled H3 pack to the external one.

Astrid ships no ``h3_av`` pack any more. The stock generator is the
``steerable_motion`` default group, installed through the one durable group
transaction. This proves the switch end to end on real transactions and the
real host snapshot (``tests/fixtures/steerable_motion``):

* a fresh wheel carries no retired pack, resource or packaging entry, and a fresh
  install admits exactly one host;
* a bundled-era collection upgrades in one publication: the retired default is
  replaced, a recorded removal follows its successor, and user packs stay intact;
* a process killed before activation exposes the complete old group, and after
  activation the complete new one, each converging on a rerun;
* a job admitted under one revision never runs another one's hooks, on a reused
  worker or after a restart, through A -> B -> A;
* restore returns the previous pair and uninstall removes the host once.

Seed and archive parity of a real job is proven in
``tests/core/generation/test_h3_local_job.py``.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.install import PackInstallError
from astrid.core.pack.release_manifest import install_release_manifest, verify_release_default
from astrid.core.pack.transaction import install_group, read_group, rollback_group
from tests.helpers.steerable_motion import FIXTURE, HOST, host_packages

ROOT = Path(__file__).resolve().parents[1]
CORE_ROOT = ROOT / "astrid" / "packs"
RETIRED = "h3_av"
RETIRED_CHILD = "h3_nkd_steering"
CHILD = "nkd"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()


def _synthetic(root: Path, pack_id: str, payload: str, *, needs_host: bool = False) -> None:
    folder = root / pack_id
    folder.mkdir(parents=True, exist_ok=True)
    text = (f"schema_version: 3\nid: {pack_id}\nname: {pack_id}\nversion: 1.0.0\n"
            'pack_api: "2.0"\ndocumentation: {kind: none, reason: Fixture.}\n')
    if needs_host:
        text += f"dependencies:\n  packs: [{HOST}]\n"
    (folder / "pack.yaml").write_text(text, encoding="utf-8")
    (folder / "payload.txt").write_text(payload, encoding="utf-8")


class Source:
    """One git source holding the bundled-era defaults and, later, the stock group."""

    def __init__(self, root: Path) -> None:
        self.work = root / "work"
        self.bare = root / "source.git"
        self.work.mkdir(parents=True)
        _git(self.work, "init", "-b", "main")
        _git(self.work, "config", "user.name", "Upgrade Test")
        _git(self.work, "config", "user.email", "upgrade@example.invalid")
        _synthetic(self.work, RETIRED_CHILD, "retired default child\n")
        _synthetic(self.work, "user_owned", "user data\n")
        self.commit = self._commit()
        _git(root, "clone", "--bare", str(self.work), str(self.bare))

    def _commit(self) -> str:
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-m", "fixture", "--allow-empty")
        return _git(self.work, "rev-parse", "HEAD")

    def publish(self) -> str:
        self.commit = self._commit()
        _git(self.work, "push", str(self.bare), "HEAD:refs/heads/main")
        return self.commit

    def stage_stock_group(self, payload: str = "nkd v1\n") -> None:
        shutil.rmtree(self.work / RETIRED_CHILD, ignore_errors=True)
        shutil.copytree(FIXTURE / HOST, self.work / HOST, ignore=shutil.ignore_patterns("__pycache__"),
                        dirs_exist_ok=True)
        _synthetic(self.work, CHILD, payload, needs_host=True)

    def manifest(self, ids: tuple[str, ...]) -> dict:
        return {"agent": {"sha": "fixture"}, "packs": {
            pack_id: {"repo": str(self.bare), "commit": self.commit, "digest_rule": "pack-tree-v1",
                      "digest": pack_digest(self.work / pack_id)} for pack_id in ids}}


@pytest.fixture
def venue(tmp_path):
    source = Source(tmp_path / "repository")
    root = tmp_path / "Astrid" / "packs"

    def install(manifest, **options):
        return install_release_manifest(
            manifest=manifest, packs_root=root, python_packages=host_packages(),
            core_root=CORE_ROOT, **options)

    return SimpleNamespace(source=source, root=root, install=install, tmp=tmp_path)


def _bundled_era(venue):
    """The collection a prior release leaves behind: its default child plus a user pack."""
    old = venue.source.manifest((RETIRED_CHILD,))
    venue.install(old)
    install_group(source=venue.source.bare.as_uri(), revision=venue.source.commit,
                  packs={"user_owned": "user_owned"}, packs_root=venue.root,
                  python_packages={}, origin="user")
    return old


def _stock(venue) -> dict:
    venue.source.stage_stock_group()
    venue.source.publish()
    return venue.source.manifest((HOST, CHILD))


def _packs(root: Path) -> dict[str, dict[str, bytes | None]]:
    """The bytes of every installed pack, without the group's own revision record."""
    return {item.name: _snapshot(item) for item in sorted(root.iterdir()) if item.is_dir()
            and not item.name.startswith(".")} if root.exists() else {}


def _snapshot(path: Path) -> dict[str, bytes | None]:
    return {item.relative_to(path).as_posix(): (None if item.is_dir() else item.read_bytes())
            for item in sorted(path.rglob("*"))} if path.exists() else {}


# --- fresh wheel -----------------------------------------------------------------


def test_the_wheel_ships_no_retired_pack_resource_or_packaging_entry():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared = json.dumps(pyproject["tool"]["setuptools"]).lower()
    assert RETIRED not in declared and "lanpaint" not in declared
    assert not (ROOT / "astrid" / "packs" / RETIRED).exists()
    shipped = [path.relative_to(ROOT).as_posix() for path in (ROOT / "astrid").rglob("*")
               if path.is_file() and "__pycache__" not in path.parts]
    assert [name for name in shipped if RETIRED in name or "lanpaint" in name.lower()] == []


def test_no_product_module_imports_the_retired_pack():
    offenders = [path.relative_to(ROOT).as_posix() for path in (ROOT / "astrid").rglob("*.py")
                 if "astrid.packs.h3_av" in path.read_text(encoding="utf-8")
                 and path.name != "steerable_motion_migration.py"]
    assert offenders == []


def test_the_stock_host_declares_no_retired_workflow():
    host = FIXTURE / HOST
    names = [path.relative_to(host).as_posix().lower() for path in host.rglob("*") if path.is_file()]
    assert [name for name in names if "lanpaint" in name] == []
    manifest = (host / "pack.yaml").read_text(encoding="utf-8").lower()
    assert "lanpaint" not in manifest


@pytest.mark.timeout(300)
def test_a_fresh_install_admits_one_host_with_default_provenance(venue):
    manifest = _stock(venue)
    assert not venue.root.exists()
    venue.install(manifest)

    state = read_group(venue.root)
    assert set(state.paths) == {HOST, CHILD}
    assert RETIRED not in state.paths and RETIRED_CHILD not in state.paths
    for pack_id, pin in manifest["packs"].items():
        assert verify_release_default(venue.root / pack_id, pin)["origin"] == "default"
    # Installing the same release again leaves every pack byte-identical.
    before = _packs(venue.root)
    venue.install(manifest)
    assert _packs(venue.root) == before


# --- bundled upgrade -------------------------------------------------------------


@pytest.mark.timeout(300)
def test_a_bundled_era_collection_upgrades_in_one_publication(venue):
    _bundled_era(venue)
    user_before = _snapshot(venue.root / "user_owned")
    previous = read_group(venue.root)
    manifest = _stock(venue)

    venue.install(manifest)

    state = read_group(venue.root)
    assert state.revision == previous.revision + 1
    assert set(state.paths) == {HOST, CHILD, "user_owned"}
    assert not (venue.root / RETIRED_CHILD).exists()
    assert state.removals == ()
    assert _snapshot(venue.root / "user_owned") == user_before
    assert read_pin(venue.root / "user_owned" / "PIN")["origin"] == "user"
    for pack_id, pin in manifest["packs"].items():
        assert verify_release_default(venue.root / pack_id, pin)["origin"] == "default"


@pytest.mark.timeout(300)
def test_a_recorded_removal_follows_the_renamed_default(venue):
    _bundled_era(venue)
    install_group(source="", packs={}, packs_root=venue.root, python_packages={}, remove=(RETIRED_CHILD,))
    assert read_group(venue.root).removals == (RETIRED_CHILD,)
    manifest = _stock(venue)

    venue.install(manifest)

    state = read_group(venue.root)
    # The declined child is not reinstalled under its new id; the host is.
    assert set(state.paths) == {HOST, "user_owned"}
    assert state.removals == (CHILD,)
    assert not (venue.root / CHILD).exists()
    # Applying the release again leaves the translated choice alone.
    before = _packs(venue.root)
    venue.install(manifest)
    assert _packs(venue.root) == before
    assert read_group(venue.root).removals == (CHILD,)


# --- crash before and after activation ---------------------------------------------


def _kill_at(venue, manifest: dict, phase: str) -> None:
    """Run the upgrade in a child and SIGKILL it at one named transaction seam."""
    import runtime_protocol

    runtime_root = Path(runtime_protocol.__file__).resolve().parents[1]
    home = venue.tmp / f"child-home-{phase}"
    home.mkdir()
    env = {"PATH": os.defpath, "HOME": str(home), "TMPDIR": str(venue.tmp), "PYTHONDONTWRITEBYTECODE": "1",
           # The child sees the interpreter's own distributions, so the locked
           # requirement inventory matches the one the parent passes.
           "PYTHONPATH": os.pathsep.join(dict.fromkeys((str(ROOT), str(runtime_root), *filter(None, sys.path)))),
           "ASTRID_RUNTIME_CHECKOUT": str(runtime_root)}
    script = venue.tmp / f"crash-{phase}.py"
    script.write_text(textwrap.dedent("""
        import json, os, signal, sys
        from pathlib import Path
        from astrid.core.pack.release_manifest import install_release_manifest
        manifest, root, phase, packages, core = sys.argv[1:]
        def boundary(current):
            if current == phase:
                os.kill(os.getpid(), signal.SIGKILL)
        install_release_manifest(manifest=json.loads(manifest), packs_root=root,
            python_packages=json.loads(packages), core_root=core, boundary=boundary)
        raise AssertionError("requested boundary was not reached")
    """), encoding="utf-8")
    child = subprocess.run(
        [sys.executable, str(script), json.dumps(manifest), str(venue.root), phase,
         json.dumps(host_packages()), str(CORE_ROOT)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=240)
    assert child.returncode == -signal.SIGKILL, child.stderr.decode("utf-8", "replace")


@pytest.mark.timeout(600)
@pytest.mark.parametrize("phase", ["prepared", "before_swap"])
def test_a_crash_before_activation_leaves_the_complete_old_group(venue, phase):
    _bundled_era(venue)
    before = _snapshot(venue.root)
    old = read_group(venue.root)
    manifest = _stock(venue)

    _kill_at(venue, manifest, phase)

    visible = read_group(venue.root)
    assert visible.transaction_id == old.transaction_id
    assert visible.refresh_pending == old.refresh_pending
    assert set(visible.paths) == {RETIRED_CHILD, "user_owned"}
    assert _snapshot(venue.root) == before
    # A rerun from the interrupted state converges on the new group.
    venue.install(manifest)
    assert set(read_group(venue.root).paths) == {HOST, CHILD, "user_owned"}


@pytest.mark.timeout(600)
@pytest.mark.parametrize("phase", ["swapped", "durable"])
def test_a_crash_after_activation_exposes_the_complete_new_group_and_converges(venue, phase):
    _bundled_era(venue)
    old = read_group(venue.root)
    manifest = _stock(venue)

    _kill_at(venue, manifest, phase)

    visible = read_group(venue.root)
    assert visible.transaction_id != old.transaction_id
    assert set(visible.paths) == {HOST, CHILD, "user_owned"}
    assert not (venue.root / RETIRED_CHILD).exists()
    assert visible.refresh_pending
    for pack_id, pin in manifest["packs"].items():
        assert verify_release_default(venue.root / pack_id, pin)["origin"] == "default"
    venue.install(manifest)
    assert set(read_group(venue.root).paths) == {HOST, CHILD, "user_owned"}


# --- restore and uninstall ----------------------------------------------------------


@pytest.mark.timeout(300)
def test_restore_returns_the_previous_pair_and_uninstall_removes_the_host_once(venue):
    old_manifest = _bundled_era(venue)
    old_state = read_group(venue.root)
    old_pin = read_pin(venue.root / RETIRED_CHILD / "PIN")
    user_before = _snapshot(venue.root / "user_owned")
    manifest = _stock(venue)
    venue.install(manifest)

    rollback_group(packs_root=venue.root, python_packages=host_packages(), core_root=CORE_ROOT)

    restored = read_group(venue.root)
    assert set(restored.paths) == set(old_state.paths)
    assert not (venue.root / HOST).exists() and not (venue.root / CHILD).exists()
    assert read_pin(venue.root / RETIRED_CHILD / "PIN") == old_pin
    assert _snapshot(venue.root / "user_owned") == user_before
    verify_release_default(venue.root / RETIRED_CHILD, old_manifest["packs"][RETIRED_CHILD])

    # Forward again, then uninstall the host: its child goes with it and the
    # removal is recorded once, so a later defaults run does not bring it back.
    venue.install(manifest)
    with pytest.raises(PackInstallError):
        install_group(source="", packs={}, packs_root=venue.root, python_packages=host_packages(),
                      core_root=CORE_ROOT, remove=(HOST,))
    install_group(source="", packs={}, packs_root=venue.root, python_packages=host_packages(),
                  core_root=CORE_ROOT, remove=(CHILD, HOST))
    removed = read_group(venue.root)
    assert set(removed.paths) == {"user_owned"} and removed.removals == (CHILD, HOST)
    venue.install(manifest)
    assert set(read_group(venue.root).paths) == {"user_owned"}
    assert _snapshot(venue.root / "user_owned") == user_before


# --- the real snapshot children ------------------------------------------------------


@pytest.mark.timeout(300)
@pytest.mark.parametrize("child, code, reason", [
    ("nkd", "invalid_extension", "'summary' is a required property"),
    ("dials", "import_violation", "imports torch"),
])
def test_a_staged_child_snapshot_that_does_not_conform_is_refused_whole(venue, child, code, reason):
    """EX-5 stages conforming children. Until then the Agent refuses these two, and refuses them whole.

    The nkd provider contribution lacks the envelope's summary and example, and dials ships a
    ComfyUI loader that imports torch. Neither the host nor any partial group is published.
    """
    shutil.copytree(FIXTURE / HOST, venue.source.work / HOST, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(FIXTURE / child, venue.source.work / child, ignore=shutil.ignore_patterns("__pycache__"))
    venue.source.publish()
    with pytest.raises(PackInstallError) as refused:
        venue.install(venue.source.manifest((HOST, child)))
    assert refused.value.code == code and reason in str(refused.value)
    assert not venue.root.exists() or not read_group(venue.root).paths


# --- one host, A -> B -> A on a reused worker or after a restart ---------------------


def _workflow_world(monkeypatch, tmp_path):
    """A registry over one installed host snapshot plus the VibeComfy point it contributes to."""
    from astrid.core.extensions import registry as registry_module
    from astrid.core.extensions import scopes
    from astrid.core.extensions.registry import ExtensionRegistry
    from astrid.core.extensions.scopes import Root
    from astrid.core.generation import entries

    points = tmp_path / "vibecomfy" / "extensions" / "points"
    points.mkdir(parents=True)
    source = CORE_ROOT / "vibecomfy" / "extensions" / "points"
    for name in ("workflows.yaml", "workflows.schema.json"):
        shutil.copy2(source / name, points / name)
    installed = tmp_path / HOST
    shutil.copytree(FIXTURE / HOST, installed, ignore=shutil.ignore_patterns("__pycache__"))
    root = Root("installed", tmp_path, True, "test pack")
    packs = [SimpleNamespace(id=path.name, pack_dir=path, pack=SimpleNamespace(version="1.0"))
             for path in (tmp_path / "vibecomfy", installed)]
    monkeypatch.setattr(registry_module, "disabled_ids", lambda: frozenset())
    monkeypatch.setattr(scopes, "disabled_ids", lambda: frozenset())
    monkeypatch.setattr(scopes, "contribution_roots", lambda: [root])
    monkeypatch.setattr(entries, "user_entries", entries.contributed_entries)
    monkeypatch.setattr(entries, "action_entries", lambda: [])
    monkeypatch.setattr(entries, "ready_entries", lambda: [])

    def start() -> ExtensionRegistry:
        """A fresh controller process: nothing is carried over but the files."""
        registry = ExtensionRegistry(roots=[root], sdk_root=tmp_path / "sdk", discover=lambda **_: packs).load()
        assert not registry.problems()
        return registry

    return SimpleNamespace(installed=installed, start=start)


@pytest.fixture
def workflow_world(monkeypatch, tmp_path):
    before = set(sys.modules)
    path_before = list(sys.path)
    yield _workflow_world(monkeypatch, tmp_path)
    for name in set(sys.modules) - before:
        origin = getattr(sys.modules[name], "__file__", None)
        if origin and Path(origin).is_relative_to(tmp_path):
            del sys.modules[name]
    sys.path[:] = [entry for entry in sys.path if entry in path_before or not Path(entry).is_relative_to(tmp_path)]


def _h3(registry):
    from astrid.core.generation import workflows

    matches = [item for item in workflows.contributions(registry)
               if any(row["id"] == "h3" for row in item.fields.get("entries", []))]
    assert len(matches) == 1, "exactly one admitted host provides the h3 entry"
    return matches[0]


@pytest.mark.timeout(300)
def test_one_host_through_a_b_a_never_runs_another_revisions_hooks(workflow_world):
    from astrid.core.extensions.registry import ExtensionUnavailable
    from astrid.core.generation import workflows

    controller = workflow_world.installed / "extensions" / "vibecomfy.workflows" / "h3.yaml"
    original = controller.read_bytes()
    registry = workflow_world.start()
    a = _h3(registry)
    assert a.path.parents[2].name == HOST

    # A job is admitted under A, then the installed host becomes B at the same path.
    controller.write_text(original.decode("utf-8").replace("MiniMax H3 audiovisual", "Revised H3 audiovisual"),
                          encoding="utf-8")
    registry.load(refresh=True)
    loaded = {name for name in sys.modules if name.startswith("_astrid_ext_")}
    with pytest.raises(ExtensionUnavailable):
        workflows.hook(registry, a, "build")
    assert {name for name in sys.modules if name.startswith("_astrid_ext_")} == loaded
    b = _h3(registry)
    assert b.digest != a.digest

    # A controller restart sees B alone; the retained A is gone with the process.
    restarted = workflow_world.start()
    assert _h3(restarted).digest == b.digest

    # B -> A: the original bytes are admitted again and are the same contribution.
    controller.write_bytes(original)
    restarted.load(refresh=True)
    again = _h3(restarted)
    assert again.digest == a.digest
    with pytest.raises(ExtensionUnavailable):
        workflows.hook(restarted, b, "build")
    assert _h3(workflow_world.start()).digest == a.digest


def test_a_reused_worker_drops_the_graph_of_the_replaced_bundle(monkeypatch, tmp_path):
    import importlib.util

    from astrid.core.generation import entries

    engine = CORE_ROOT / "vibecomfy" / "extensions" / "generation.engine" / "comfyui_engine.py"
    spec = importlib.util.spec_from_file_location("ex4_comfyui_engine", engine)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    bundle = tmp_path / "bundle.py"
    monkeypatch.setattr(entries, "_load_entry_workflow",
                        lambda entry: Path(entry["bundle"]).read_text(encoding="utf-8").strip())
    entry = {"bundle": str(bundle)}
    seen = []
    for text in ("graph-a\n", "graph-b-longer\n", "graph-a\n"):
        bundle.write_text(text, encoding="utf-8")
        seen.append(module._workflows(entry))
        # The worker is reused: an unchanged bundle is served from its cache.
        assert module._workflows(entry) is seen[-1]
    assert seen == [["graph-a"], ["graph-b-longer"], ["graph-a"]]


@pytest.fixture
def pack_copies(monkeypatch, tmp_path):
    """Two copies of the host pack at distinct roots, with the process's import state restored after."""
    from astrid.packs.vibecomfy import local_job

    before, path_before = set(sys.modules), list(sys.path)
    monkeypatch.setattr(local_job, "_ADOPTED", None)
    roots = []
    for name in ("one", "two"):
        root = tmp_path / name / HOST
        shutil.copytree(FIXTURE / HOST, root, ignore=shutil.ignore_patterns("__pycache__"))
        roots.append(root)
    yield local_job, roots
    for name in set(sys.modules) - before:
        origin = getattr(sys.modules[name], "__file__", None)
        if origin and Path(origin).is_relative_to(tmp_path):
            del sys.modules[name]
    sys.path[:] = [entry for entry in sys.path if entry in path_before or not Path(entry).is_relative_to(tmp_path)]


def test_pack_module_binds_each_dependency_to_the_revision_on_disk_through_a_b_a(pack_copies):
    local_job, (root, _) = pack_copies
    timing = root / "h3" / "timing.py"
    original = timing.read_bytes()

    def revision() -> str:
        # ``h3.generation`` imports ``h3.timing``: the dependency, not the entry, carries the revision.
        local_job.pack_module(root, "h3.generation")
        return getattr(sys.modules["h3.timing"], "REVISION", "A")

    assert revision() == "A"
    timing.write_text(original.decode("utf-8") + '\nREVISION = "B"\n', encoding="utf-8")
    assert revision() == "B"
    timing.write_bytes(original)
    assert revision() == "A"
    assert Path(sys.modules["h3.timing"].__file__).resolve().is_relative_to(root.resolve())


def test_pack_module_follows_the_admitted_pack_between_roots(pack_copies):
    local_job, (first, second) = pack_copies
    assert Path(local_job.pack_module(first, "h3.engine_facts").__file__).resolve().is_relative_to(first.resolve())
    assert str(first.resolve()) in sys.path
    module = local_job.pack_module(second, "h3.engine_facts")
    assert Path(module.__file__).resolve().is_relative_to(second.resolve())
    assert str(first.resolve()) not in sys.path
    assert sys.modules["h3.engine_facts"] is module


def test_interleaved_and_failed_jobs_never_inherit_another_registrys_facts(pack_copies):
    local_job, (first, second) = pack_copies
    pins_a, pins_b = SimpleNamespace(registry="a"), SimpleNamespace(registry="b")

    module = local_job.pack_module(first, "h3.engine_facts")
    with pytest.raises(RuntimeError, match="not installed"):
        module.facts()

    # Job A builds, job B builds and finishes inside it, job A finishes: each sees only its own pins.
    with local_job._installed_facts(module, pins_a):
        assert module.facts() is pins_a
        other = local_job.pack_module(second, "h3.engine_facts")
        with local_job._installed_facts(other, pins_b):
            assert other.facts() is pins_b
        with pytest.raises(RuntimeError, match="not installed"):
            other.facts()

    # A job that fails after installing leaves nothing behind for the next one.
    again = local_job.pack_module(first, "h3.engine_facts")
    with pytest.raises(ValueError):
        with local_job._installed_facts(again, pins_a):
            raise ValueError("job failed")
    with pytest.raises(RuntimeError, match="not installed"):
        again.facts()
