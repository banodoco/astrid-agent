"""IP2: exercise an independently authored installed engine and provider.

Two fixture packs are authored from the public guide alone, published from
their own temporary bare Git origins, installed through the real group
transaction into a temporary collection, and then resolved by qualified
identity through the SDK and through the worker-side helpers. The installed
provider runs one per-call job whose worker envelope carries the approved
installed digest and no lease. Unsupported combinations refuse before any
provider call, and no fixture module needs a private import.

The worker proof is marked ``integration``: it drives the installed pack
through the real Runtime, facade and generic host, so it needs the pinned
Runtime checkout the worker environment supplies.
"""
from __future__ import annotations

import ast
import hashlib
import json
import shutil
import subprocess
import sys
import types
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.execution.machine_run import MachineJob, MachineRunError, resolve_machine, run_on_machine
from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.extensions.scopes import Root
from astrid.core.generation import engine_recipe as recipes
from astrid.core.generation.engine_contracts import UnknownEngine, UnsupportedPlatform
from astrid.core.generation.engine_runner_target import dispatch as engine_helper_dispatch
from astrid.core.pack.canonical import BundledCatalog, CanonicalPackEntry, CatalogProvenance, ResourceHandle
from astrid.core.pack.identity import pack_digest
from astrid.core.pack.transaction import install_group, read_group
from tests.core.pack.test_transaction import accepted_refresh

REPO = Path(__file__).resolve().parents[3]

PLATFORM = "linux-x86_64-cu130"
ENGINE_PACK = "portable_engine"
PROVIDER_PACK = "portable_cloud"
ENGINE_KEY = "portable"
PROVIDER_KEY = "burst"
ENGINE_REF = f"{ENGINE_PACK}.{ENGINE_KEY}"
PROVIDER_REF = f"{PROVIDER_PACK}.{PROVIDER_KEY}"

#: The bundled engine that shares this platform with the fixture's owned recipe.
NEIGHBOUR_PACK = "wan2gp"
NEIGHBOUR_REF = "wan2gp.wan2gp"

pytestmark = pytest.mark.timeout(600)


# --------------------------------------------------------------------------- fixtures
#
# Both packs are authored here, from the public guide alone, and published from
# their own bare Git origin. Nothing imports product code to write them.

_ENGINE_SOURCE = '''"""Independently authored generation.engine (public guide only)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path


class PortableEngine:
    name = "portable"

    def requirements(self, entry, inputs):
        return {"engine": self.name, "base": None, "models": [], "extra": {}}

    def align(self, manifest, mode):
        return {"mode": mode, "missing": [], "fetched": [], "verified": mode != "trust",
                "status": "ready"}

    def execute(self, job):
        out = Path(job["out"])
        out.mkdir(parents=True, exist_ok=True)
        body = json.dumps({"engine": self.name, "inputs": job.get("inputs") or {}},
                          sort_keys=True).encode()
        (out / "portable.json").write_bytes(body)
        return {"engine": self.name, "outputs": ["portable.json"],
                "sha256": hashlib.sha256(body).hexdigest()}


ENGINE = PortableEngine()
'''

_DRIVER_SOURCE = '''"""Independently authored generation.machine per-call provider (public guide only)."""

from __future__ import annotations

import base64
import hashlib
import json

# 1x1 transparent PNG, returned as every job's result file.
RESULT_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII=")
EVENTS = []  # (kind, operation, detail) for tests and debugging
_CALLS = {}  # per-call: attempt key -> durable call ID
_JOBS = {}  # per-call: call ID -> admitted job
#: Lease, keep-warm and idle options a per-call provider can never honour.
_LEASE_OPTIONS = frozenset({
    "machine", "machine_id", "lease", "lease_id", "keep", "keep_warm", "warm",
    "idle_timeout_s", "idle_timeout_seconds", "requested_idle_timeout_s",
    "idle_seconds", "requested_idle_seconds", "until_release", "fresh_claim",
})


def _result(destination, job):
    """Write the result file and its receipt manifest into ``destination``."""
    destination.mkdir(parents=True, exist_ok=True)
    media = destination / "result.png"
    media.write_bytes(RESULT_PNG)
    attempt = getattr(job, "attempt", None)
    manifest = destination / "manifest.json"
    manifest.write_text(json.dumps({
        "schema_version": 2, "kind": "vibecomfy.run", "created": "2026-01-01T00:00:00Z",
        "inputs": {}, "warnings": [],
        "task_id": attempt.task_id if attempt else job.task_id,
        "attempt_id": attempt.attempt_id if attempt else job.attempt_id,
        "fence": attempt.fence if attempt else 1,
        "idempotency_key": (attempt.idempotency_key if attempt
                            else f"remote:{job.task_id}:{job.attempt_id}"),
        "outputs": [{"path": "result.png", "name": "portable_run", "ordinal": 0,
                     "role": "result", "is_primary": True, "media_type": "image/png",
                     "content_hash": "sha256:" + hashlib.sha256(RESULT_PNG).hexdigest(),
                     "bytes": len(RESULT_PNG)}],
    }))
    files = {name: str(destination / name) for name in ("result.png", "manifest.json")}
    return {"manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
            "files": files, "process_id": 4242, "returncode": 0}


class _Owner:
    """The admitted host binding for one pinned pack (see ``binding``)."""

    provider_account_ref = "portable-cloud-account"

    def __init__(self, credentials):
        self._credentials = credentials
        self.closed = False

    def get(self, *, kind, engine, preferences, job):
        if kind != "burst":
            raise ValueError(f"owner is bound to burst, not {kind}")
        if engine not in (None, "portable"):
            raise ValueError(f"burst does not support engine {engine!r}")
        if not self._credentials("BURST_KEY"):
            raise ValueError("missing BURST_KEY credential")
        return self

    def close(self):
        self.closed = True


class _PerCallDriver:
    """One admitted per-call attempt. Recovery is by durable call ID, never a lease."""

    def __init__(self, adapter):
        self.adapter = adapter

    def describe(self, call_id):
        return {"id": call_id, "placement": "burst", "machine": "portable_cloud.burst"}

    def submit(self, job, *, cancelled, before_paid_call=None):
        # ``cancelled`` is only read. ``before_paid_call`` is the host's paid
        # boundary and runs once, immediately before the provider call.
        if before_paid_call is not None:
            before_paid_call()
        key = job.attempt.key
        call_id = _CALLS.get(key)
        if call_id is None:
            call_id = f"portable-call-{len(_CALLS) + 1}"
            _CALLS[key] = call_id
            _JOBS[call_id] = job
        EVENTS.append(("burst", "submit", call_id))
        try:
            envelope = job.worker_digest(job.worker_document())
        except Exception:
            envelope = None
        EVENTS.append(("burst", "envelope_sha256", envelope))
        return call_id

    def recover(self, attempt):
        EVENTS.append(("burst", "recover", attempt.key))
        return _CALLS.get(attempt.key)

    def poll(self, call_id):
        EVENTS.append(("burst", "poll", call_id))
        return {"id": call_id, "state": "exited", "exit_code": 0}

    def cancel(self, call_id):
        EVENTS.append(("burst", "cancel", call_id))
        return call_id in _JOBS

    def fetch(self, call_id, destination):
        EVENTS.append(("burst", "fetch", call_id))
        return _result(destination, _JOBS[call_id])


class _PerCall:
    """The ``burst`` entry. The host binds it per admitted attempt; it has no lease."""

    def binding(self, *, pack_roots, holds, credentials, environ):
        EVENTS.append(("burst", "binding", None))
        return _Owner(credentials)

    def validate_policy(self, policy):
        for options in (policy, policy.get("policy", {}), policy.get("preferences", {})):
            if isinstance(options, dict) and _LEASE_OPTIONS.intersection(options):
                raise ValueError("per-call machines refuse lease, keep-warm and idle options")

    def for_host(self, adapter):
        return _PerCallDriver(adapter)

    def _driver(self):
        return _PerCallDriver(self)

    def describe(self, call_id):
        return self._driver().describe(call_id)

    def submit(self, job, *, cancelled, before_paid_call=None):
        return self._driver().submit(job, cancelled=cancelled, before_paid_call=before_paid_call)

    def recover(self, attempt):
        return self._driver().recover(attempt)

    def poll(self, call_id):
        return self._driver().poll(call_id)

    def cancel(self, call_id):
        return self._driver().cancel(call_id)

    def fetch(self, call_id, destination):
        return self._driver().fetch(call_id, destination)


MACHINE = _PerCall()
'''


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _ref(pack: Path, name: str) -> dict[str, str]:
    return {"path": f"packs/{pack.name}/{name}", "sha256": _sha256_file(pack / name)}


def write_engine_pack(collection: Path) -> Path:
    """Author the fixture engine pack, its owned recipe and its declaration."""
    pack = collection / ENGINE_PACK
    folder = pack / "extensions/generation.engine"
    folder.mkdir(parents=True)
    (folder / "portable.py").write_text(_ENGINE_SOURCE, encoding="utf-8")
    (pack / "pins.json").write_text(json.dumps({
        "schema": "astrid.engine-pins.v1",
        "sources": {"portable": {"repository": "https://example.invalid/portable.git",
                                 "revision": "0" * 40}},
    }, indent=2) + "\n", encoding="utf-8")
    (pack / "models.lock.json").write_text(json.dumps({
        "schema": "astrid.engine-models.v1", "models": [],
    }, indent=2) + "\n", encoding="utf-8")
    recipe = {
        "schema": "astrid.engine-recipe.v1",
        "engine": ENGINE_KEY,
        "platform": PLATFORM,
        "pins": _ref(pack, "pins.json"),
        "source_bindings": [{"name": "portable", "pin": "portable",
                             "relative_path": "runtime/portable"}],
        "environments": [{
            "name": "portable", "relative_path": "runtime/venv",
            "python_version": "3.12.10", "uv_version": "0.11.32",
            "requirements": {"mode": "resolve-once", "packaged_lock": None,
                             "input_paths": [{"source": "portable", "path": "requirements.txt"}],
                             "constraints": [], "exclude_newer": "2026-10-19T00:00:00Z"},
            "final_wheels": [], "node_lock": None, "source_installs": [],
        }],
        "primary_environment": "portable",
        "models_lock": _ref(pack, "models.lock.json"),
        "start": {"argv": ["{python}", "server.py", "--port", "{port}"],
                  "cwd": "{install_root}/runtime/portable", "env": {},
                  "bind_host": "127.0.0.1", "port": 7860},
        "health": {"path": "/", "object_info_path": "/", "required_nodes": [],
                   "timeout_seconds": 120, "poll_interval_seconds": 2},
    }
    recipe_path = pack / "recipe.linux-cu130.json"
    recipe_path.write_text(json.dumps(recipe, indent=2) + "\n", encoding="utf-8")
    (folder / "portable.yaml").write_text(
        "api: 1\n"
        "summary: Run generation jobs on the independently authored portable engine.\n"
        "example: astrid generation engines\n"
        "effects: edit\n"
        "entry: portable.py:ENGINE\n"
        "recipes:\n"
        f"  - platform: {PLATFORM}\n"
        f"    path: packs/{ENGINE_PACK}/recipe.linux-cu130.json\n"
        f'    sha256: "{_sha256_file(recipe_path)}"\n',
        encoding="utf-8")
    (pack / "pack.yaml").write_text(
        "schema_version: 3\n"
        f"id: {ENGINE_PACK}\n"
        "name: Portable Engine\n"
        "version: 1.0.0\n"
        "pack_api: '2.0'\n"
        "description: Independently authored generation engine with its own Linux recipe.\n"
        "permissions: []\n"
        "dependencies:\n"
        "  packs: [generation]\n"
        "documentation:\n"
        "  kind: none\n"
        "  reason: Independently authored fixture engine; the public guide is its documentation.\n"
        "resources:\n"
        "  - {kind: extension, path: extensions/generation.engine/portable.yaml}\n"
        "  - {kind: implementation, path: extensions/generation.engine/portable.py}\n"
        "  - {kind: implementation, path: recipe.linux-cu130.json}\n"
        "  - {kind: dependency, path: pins.json}\n"
        "  - {kind: dependency, path: models.lock.json}\n",
        encoding="utf-8")
    return pack


def write_provider_pack(collection: Path) -> Path:
    """Author the fixture machine pack and its per-call contribution."""
    pack = collection / PROVIDER_PACK
    folder = pack / "extensions/generation.machine"
    folder.mkdir(parents=True)
    (folder / "driver.py").write_text(_DRIVER_SOURCE, encoding="utf-8")
    (folder / "burst.yaml").write_text(
        "api: 2\n"
        "summary: Run one generation job as a single provider call on a fictional portable cloud.\n"
        "example: GenerationFacade image with placement kind burst\n"
        "effects: edit\n"
        "entry: driver.py:MACHINE\n"
        "lifecycle: per_call\n"
        "paid: false\n",
        encoding="utf-8")
    (pack / "pack.yaml").write_text(
        "schema_version: 3\n"
        f"id: {PROVIDER_PACK}\n"
        "name: Portable Cloud\n"
        "version: 1.0.0\n"
        "pack_api: '2.0'\n"
        "description: Independently authored per-call generation machine with no lease.\n"
        "permissions: []\n"
        "dependencies:\n"
        "  packs: [generation]\n"
        "documentation:\n"
        "  kind: none\n"
        "  reason: Independently authored fixture machine; the public guide is its documentation.\n"
        "resources:\n"
        "  - {kind: extension, path: extensions/generation.machine/burst.yaml}\n"
        "  - {kind: implementation, path: extensions/generation.machine/driver.py}\n",
        encoding="utf-8")
    return pack


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ).stdout.strip()


class Origin:
    """One fixture pack published from its own bare Git origin."""

    def __init__(self, base: Path, pack_id: str, write) -> None:
        self.base = base
        self.work = base / "work"
        self.bare = base / "source.git"
        self.work.mkdir(parents=True)
        git(self.work, "init", "-b", "main")
        git(self.work, "config", "user.name", "Portable Author Test")
        git(self.work, "config", "user.email", "portable@example.invalid")
        self.dir = write(self.work / "packs")
        self.commit = self.publish()
        git(base, "clone", "--bare", str(self.work), str(self.bare))

    def publish(self) -> str:
        git(self.work, "add", "-A")
        git(self.work, "commit", "-m", "fixture")
        self.commit = git(self.work, "rev-parse", "HEAD")
        if self.bare.exists():
            git(self.work, "push", str(self.bare), "HEAD:refs/heads/main")
        return self.commit

    def digest(self) -> str:
        return pack_digest(self.dir)


def install_origin(origin: Origin, packs_root: Path, **kwargs):
    pack_id = origin.dir.name
    return install_group(
        source=origin.bare, revision=origin.commit,
        packs={pack_id: f"packs/{pack_id}"}, packs_root=packs_root,
        python_packages={}, expected_digests={pack_id: origin.digest()},
        intent="explicit", **kwargs,
    )


@pytest.fixture
def packs_root(tmp_path: Path) -> Path:
    return tmp_path / "Astrid" / "packs"


@pytest.fixture
def installed(tmp_path: Path, packs_root: Path) -> SimpleNamespace:
    """Both fixture packs, each from its own origin, installed into one collection."""
    origins = {
        ENGINE_PACK: Origin(tmp_path / "origin-engine", ENGINE_PACK, write_engine_pack),
        PROVIDER_PACK: Origin(tmp_path / "origin-provider", PROVIDER_PACK, write_provider_pack),
    }
    assert origins[ENGINE_PACK].bare != origins[PROVIDER_PACK].bare
    consent: list = []
    for pack_id, origin in origins.items():
        result = install_origin(
            origin, packs_root,
            consent=lambda preview: consent.append(preview) or True,
            refresh=accepted_refresh,
        )
        assert pack_id in result.paths
    assert len(consent) == 2, "each origin must pass through ordinary consent"
    snapshot = read_group(packs_root)
    assert set(snapshot.paths) == {ENGINE_PACK, PROVIDER_PACK}
    return SimpleNamespace(
        root=packs_root, origins=origins,
        engine_root=packs_root / ENGINE_PACK, provider_root=packs_root / PROVIDER_PACK,
        engine_digest=origins[ENGINE_PACK].digest(), provider_digest=origins[PROVIDER_PACK].digest(),
        registry=lambda: ExtensionRegistry(
            roots=(Root("installed", packs_root, True, "test"),)).load(),
    )


def _handle(path: Path, pack: Path, kind: str) -> ResourceHandle:
    data = path.read_bytes()
    return ResourceHandle(path.relative_to(pack).as_posix(), pack, path.resolve(), kind,
                          "file", len(data), _sha256_bytes(data))


def _catalog(*packs: tuple[str, Path]) -> BundledCatalog:
    """An admitted snapshot admitting exactly ``packs``, each at its own root."""
    entries = []
    for owner, pack in packs:
        resources = tuple(_handle(path, pack, "resource:implementation")
                          for path in sorted(pack.rglob("*"))
                          if path.is_file() and path.name != "pack.yaml")
        entries.append(CanonicalPackEntry(
            types.SimpleNamespace(id=owner),
            CatalogProvenance("installed", owner, pack.resolve()),
            _handle(pack / "pack.yaml", pack, "manifest"), resources))
    return BundledCatalog(Path("."), tuple(entries))


def _installed_module(path: Path):
    for candidate in sys.modules.values():
        if getattr(candidate, "__file__", None) == str(path):
            return candidate
    return None


def _imported_names(source: str) -> set[str]:
    tree = ast.parse(source)
    names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
             for alias in node.names}
    names |= {node.module for node in ast.walk(tree)
              if isinstance(node, ast.ImportFrom) and node.module}
    return names


# ------------------------------------------------------------------- resolution

def test_two_differently_named_packs_register_distinct_qualified_keys(installed):
    registry = installed.registry()
    engine = registry.resolve("generation.engine", ENGINE_REF)
    provider = registry.resolve("generation.machine", PROVIDER_REF)
    assert (engine.id, provider.id) == (ENGINE_REF, PROVIDER_REF)
    assert engine.pack == ENGINE_PACK and provider.pack == PROVIDER_PACK
    assert engine.ref != provider.ref
    # Each contribution resolves from its own installed pack tree and digest.
    assert Path(engine.path).is_relative_to(installed.engine_root)
    assert Path(provider.path).is_relative_to(installed.provider_root)
    assert pack_digest(installed.engine_root) == installed.engine_digest
    assert pack_digest(installed.provider_root) == installed.provider_digest
    assert installed.engine_digest != installed.provider_digest
    # The bare key resolves too while exactly one pack declares it.
    assert registry.resolve("generation.machine", PROVIDER_KEY).id == PROVIDER_REF
    assert registry.resolve("generation.engine", ENGINE_KEY).id == ENGINE_REF


def test_installed_engine_resolves_by_qualified_identity_with_its_owned_recipe(installed):
    neighbour = REPO / "astrid" / "packs" / NEIGHBOUR_PACK
    catalog = _catalog((ENGINE_PACK, installed.engine_root), (NEIGHBOUR_PACK, neighbour))

    index = recipes.load_recipe_index(registry=catalog)
    on_platform = {(entry.owner, entry.engine) for entry in index.entries
                   if entry.platform == PLATFORM}
    # The fixture's owned recipe sits beside another engine on the same platform.
    assert on_platform == {(ENGINE_PACK, ENGINE_KEY), (NEIGHBOUR_PACK, "wan2gp")}

    recipe = recipes.load_recipe(ENGINE_REF, PLATFORM, registry=catalog)
    assert (recipe.engine, recipe.platform, recipe.owner) == (ENGINE_KEY, PLATFORM, ENGINE_PACK)
    assert recipe.pins.path == f"packs/{ENGINE_PACK}/pins.json"
    assert recipes.load_recipe(ENGINE_KEY, PLATFORM, registry=catalog).engine == ENGINE_KEY
    assert recipes.load_recipe(NEIGHBOUR_REF, PLATFORM, registry=catalog).engine == "wan2gp"

    # A catalog that does not admit the fixture owner refuses its qualified name,
    # and a catalog that drops a bundled owner refuses that engine's qualified name.
    only_neighbour = _catalog((NEIGHBOUR_PACK, neighbour))
    with pytest.raises(UnknownEngine, match="not registered in the selected catalog"):
        recipes.load_recipe(ENGINE_REF, PLATFORM, registry=only_neighbour)
    only_fixture = _catalog((ENGINE_PACK, installed.engine_root))
    with pytest.raises(UnknownEngine, match="does not admit"):
        recipes.load_recipe(NEIGHBOUR_REF, PLATFORM, registry=only_fixture)
    with pytest.raises(UnsupportedPlatform):
        recipes.load_recipe(ENGINE_REF, "windows-x86_64-cu128", registry=catalog)


def test_engine_worker_reresolves_the_qualified_identity_from_the_admission_transport(installed):
    """The target helper re-selects the same contribution from the host's transport."""
    neighbour = REPO / "astrid" / "packs" / NEIGHBOUR_PACK
    catalog = _catalog((ENGINE_PACK, installed.engine_root), (NEIGHBOUR_PACK, neighbour))
    recipe = recipes.load_recipe(ENGINE_REF, PLATFORM, registry=catalog)
    admission = recipes._selected_resources(catalog)

    def payload(**overrides):
        base = {"schema": "astrid.engine-runner-helper.v1", "engine": ENGINE_KEY, "platform": PLATFORM,
                "root": str(installed.root), "recipe_sha256": recipes.recipe_digest(recipe),
                "helper_sha256": _sha256_bytes(recipes.serialize_recipe(recipe).encode()),
                "owner": ENGINE_PACK, "admission": admission.transport()}
        base.update(overrides)
        return base

    from astrid.core.generation.engine_runner import helper_manifest, _sha

    identity = payload(helper_sha256=_sha(helper_manifest(recipe)))
    facts = engine_helper_dispatch("identity", identity)
    assert facts["operation"] == "identity"
    assert facts["facts"]["helper_sha256"] == _sha(helper_manifest(recipe))

    # The transport names only admitted owners and their declaration digests.
    transport = admission.transport()
    assert set(transport["roots"]) == {ENGINE_PACK, NEIGHBOUR_PACK}
    assert all(key.startswith(f"packs/{ENGINE_PACK}/extensions/generation.engine/")
               or key.startswith(f"packs/{NEIGHBOUR_PACK}/extensions/generation.engine/")
               for key in transport["declarations"])

    # A request naming an owner the transport does not admit refuses.
    with pytest.raises(UnknownEngine):
        engine_helper_dispatch("identity", payload(owner="not_admitted"))


def test_fixture_modules_need_no_private_imports(installed):
    registry = installed.registry()
    engine = registry.entry(registry.resolve("generation.engine", ENGINE_REF))
    provider = registry.entry(registry.resolve("generation.machine", PROVIDER_REF))

    engine_file = installed.engine_root / "extensions/generation.engine/portable.py"
    driver_file = installed.provider_root / "extensions/generation.machine/driver.py"
    assert _installed_module(engine_file) is not None
    assert _installed_module(driver_file) is not None
    for source in (engine_file.read_text(encoding="utf-8"), driver_file.read_text(encoding="utf-8")):
        assert not [name for name in _imported_names(source)
                    if name == "astrid" or name.startswith("astrid.")]

    # Both entries are usable through their public protocol alone.
    assert engine.name == "portable"
    assert callable(engine.execute)
    assert (provider.lifecycle, provider.paid) == ("per_call", False)

    # The installed engine runs a job through the public entry, writing its own file.
    out = installed.root.parent / "engine-out"
    result = engine.execute({"out": out, "inputs": {"prompt": "portable"}})
    assert result["engine"] == "portable" and result["outputs"] == ["portable.json"]
    assert json.loads((out / "portable.json").read_text(encoding="utf-8")) == {
        "engine": "portable", "inputs": {"prompt": "portable"}}


def test_unsupported_combinations_refuse_before_any_provider_call(installed):
    registry = installed.registry()
    provider = registry.entry(registry.resolve("generation.machine", PROVIDER_REF))
    driver = _installed_module(installed.provider_root / "extensions/generation.machine/driver.py")
    driver.EVENTS.clear()

    # A policy for another kind is refused by the machine adapter itself.
    with pytest.raises(MachineRunError, match="differs from the selected contribution"):
        provider.validate_policy({"kind": "rented"})

    # An engine this provider does not implement is refused by its own owner,
    # before any provider call.
    owner = provider.binding(pack_roots=(), holds=None,
                             credentials=lambda name: "fake" if name == "BURST_KEY" else None,
                             environ={})
    with pytest.raises(ValueError, match="does not support engine"):
        owner.get(kind="burst", engine="comfyui", preferences=None, job=None)
    driver.EVENTS.clear()

    # Lease, keep-warm and idle options are refused at every level of a per-call policy.
    for policy in ({"kind": "burst", "machine": "claimed"},
                   {"kind": "burst", "policy": {"idle_timeout_s": 1}},
                   {"kind": "burst", "preferences": {"keep_warm": True}}):
        with pytest.raises(MachineRunError, match="lease"):
            provider.validate_policy(policy)
    with pytest.raises(MachineRunError, match="execution_request.lifecycle"):
        provider.validate_policy({"kind": "burst"}, lifecycle={"mode": "keep_warm"})
    assert driver.EVENTS == [], "refusal must precede binding, acquisition and transport"

    # An engine no admitted contribution implements refuses before any claim.
    with pytest.raises(MachineRunError, match="built-in"):
        resolve_machine("local", registry)
    with pytest.raises(Exception):
        registry.resolve("generation.engine", "not_admitted")


def test_per_call_provider_has_no_lease(installed, tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "host-state"))
    registry = installed.registry()
    policy = {"kind": PROVIDER_KEY, "engine": ENGINE_KEY, "lifecycle": "per_call", "paid": False,
              "machine_ref": PROVIDER_REF, "pack_digest": installed.provider_digest}
    entry = resolve_machine(PROVIDER_KEY, registry, policy=policy)
    owner = entry.binding(pack_roots=(), holds=None,
                          credentials=lambda name: "fake" if name == "BURST_KEY" else None,
                          environ={})
    assert owner.provider_account_ref == "portable-cloud-account"

    # A per-call host never accepts lease callbacks and never exposes lease operations.
    with pytest.raises(MachineRunError, match="do not accept lease callbacks"):
        entry.for_host(owner, begin=lambda lease: None, done=lambda lease: None)
    with pytest.raises(MachineRunError, match="admitted attempt"):
        entry.for_host(owner)

    scratch = tmp_path / "attempt"
    scratch.mkdir()
    destination = scratch / "outputs"
    job = MachineJob(entry=None, mode=None, policy=policy, inputs={}, invocation_id="t:a:1",
                     task_id="t", attempt_id="a", scratch=scratch,
                     progress_path=scratch / ".astrid-progress.json")
    from astrid.core.execution.machine_attempts import SQLiteMachineAttemptJournal, admit_job

    job = admit_job(job, account_id="portable-cloud-account", project_id="project",
                    binding=(str(installed.provider_root), PROVIDER_REF, installed.provider_digest),
                    fence=1, baseline={}, requirements={})
    machine = entry.for_host(owner, attempt=job.attempt)
    assert not any(hasattr(machine, op) for op in ("claim", "start", "release", "defer_cleanup"))

    # The approved installed digest is what the worker envelope carries.
    envelope = job.worker_document()
    assert envelope["admission"]["pack_digest"] == installed.provider_digest
    assert envelope["admission"]["machine_ref"] == PROVIDER_REF
    assert envelope["admission"]["lifecycle"] == "per_call"
    assert envelope["admission"]["paid"] is False

    journal = SQLiteMachineAttemptJournal(job.attempt, excluded_roots=(scratch, installed.root))
    fetched = run_on_machine(machine, job, destination=destination, cancelled=lambda: False,
                             poll_seconds=0.05, sleep=lambda _: None, journal=journal)
    assert Path(fetched["files"]["result.png"]).read_bytes() == _installed_module(
        installed.provider_root / "extensions/generation.machine/driver.py").RESULT_PNG
    ops = [event[1] for event in _installed_module(
        installed.provider_root / "extensions/generation.machine/driver.py").EVENTS]
    assert ops[0] == "binding"
    assert "submit" in ops and "poll" in ops and "fetch" in ops
    assert not {"claim", "start", "release"}.intersection(ops)


# ------------------------------------------------------------------- worker proof

def _write_cpu_entry(tmp_path: Path, monkeypatch) -> None:
    """The ordinary shipped entry the journey serves, exactly as the machine seam does."""
    from vibecomfy.workflow import VibeOutput, VibeWorkflow, WorkflowSource
    from vibecomfy.workflow_bundle import emit_bundle

    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(tmp_path / "entries"))
    folder = tmp_path / "entries" / "cpu-image"
    folder.mkdir(parents=True)
    workflow = VibeWorkflow("cpu-image", WorkflowSource("cpu-image"))
    workflow.add_node("SaveImage", _id="1", uid="sink", filename_prefix="cpu")
    workflow.register_input("filename_prefix", "1", "filename_prefix", "cpu", type="STRING")
    workflow.outputs = [VibeOutput("1", "SaveImage", name="image", artifact_kind="image",
                                   mime_type="image/png")]
    (folder / "source.json").write_text(json.dumps({"nodes": [
        {"id": 1, "type": "SaveImage", "inputs": [], "widgets_values": ["cpu"]}], "links": []}))
    emit_bundle(workflow, folder / "workflow.py", {"operation": "authored"})
    (folder / "entry.json").write_text(json.dumps({"id": "cpu-image", "kind": "image",
        "modes": ["t2i"], "bundle": "workflow.py", "needs": [], "binds": {}, "defaults": {}}))


@pytest.mark.integration
def test_installed_provider_worker_receives_the_approved_digest(installed, tmp_path, monkeypatch,
                                                               real_runtime):
    """One per-call job of the installed provider, through the real facade and host."""
    import threading

    from astrid.core.execution.generic_host import GenericPackHost, RuntimeProtocolClient
    from astrid.sdk import AstridClient
    from astrid.sdk.generation import GenerationFacade
    from astrid.sdk.remote import RemoteAstridClient
    from astrid.sdk.workspace_client import WorkspaceClient

    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "machine"))
    monkeypatch.setenv("ASTRID_MACHINE_POLL_SECONDS", "0.05")
    _write_cpu_entry(tmp_path, monkeypatch)

    daemon = real_runtime(support_root=tmp_path / "machine" / "runtime")
    owner = WorkspaceClient(daemon.endpoint, daemon.token)
    client = AstridClient(remote=RemoteAstridClient(owner))
    project = client.projects.create(name="Portable author", slug="portable-author",
                                     idempotency_key="project")
    assert project.ok, project.error
    project_id = project.data["project_id"]
    owner.select_project(project_id, idempotency_key="select")

    packs = REPO / "astrid" / "packs"
    host = GenericPackHost(
        pack_roots=[packs / "vibecomfy", packs / "generation", installed.root],
        client=RuntimeProtocolClient(daemon.endpoint, daemon.worker_token),
        attempt_base=tmp_path / "attempts",
        credential_source={"BURST_KEY": "synthetic-burst"})
    host.discover()
    host.preflight()
    host.register()
    worker = threading.Thread(target=host.run, kwargs={"poll_seconds": 0.02}, daemon=True)
    worker.start()

    driver = installed.provider_root / "extensions/generation.machine/driver.py"

    def image(placement):
        return GenerationFacade().image(
            entry="cpu-image", placement=placement, client=client, project=project_id,
            extra_pack_roots=(str(installed.root),), wait=True)

    try:
        # Lease options refuse through the real facade admission, before any binding.
        for placement in ({"kind": PROVIDER_KEY, "policy": {"idle_timeout_s": 0}},
                          {"kind": PROVIDER_KEY, "machine": "claimed"}):
            with pytest.raises(Exception, match="per-call machines refuse lease"):
                image(placement)
        assert _installed_module(driver).EVENTS == []

        result = image({"kind": PROVIDER_KEY})
        assert result.ok, result.to_dict()

        module = _installed_module(driver)
        submits = [event for event in module.EVENTS if event[1] == "submit"]
        assert len(submits) == 1
        call_id = submits[0][2]
        job = module._JOBS[call_id]

        # 1. The approved installed digest reaches the worker envelope.
        assert job.policy["pack_digest"] == installed.provider_digest
        assert job.policy["machine_ref"] == PROVIDER_REF
        assert job.policy["lifecycle"] == "per_call" and job.policy["paid"] is False
        envelope = job.worker_document()
        assert envelope["admission"]["pack_digest"] == pack_digest(installed.provider_root)
        assert envelope["admission"]["machine_ref"] == PROVIDER_REF
        recorded = [event[2] for event in module.EVENTS if event[1] == "envelope_sha256"]
        assert recorded == [job.worker_digest(envelope)]

        # 2. The provider ran with no lease: only the per-call operations appear.
        ops = [event[1] for event in module.EVENTS]
        assert ops[0] == "binding"
        assert not {"claim", "start", "release", "acquire"}.intersection(ops)
        assert {"submit", "poll", "fetch"} <= set(ops)

        # 3. The published result is the provider's own bytes.
        shown = client.tasks.show(result.task_id)
        assert shown.ok, shown.to_dict()
        machine = shown.data["result"]["machine"]
        assert machine["placement"] == PROVIDER_KEY
        assert machine["machine"] == PROVIDER_REF
        rows = [row for row in result.to_dict()["manifest"]["outputs"] if row.get("role") == "result"]
        assert rows and rows[0]["digest"] == "sha256:" + _sha256_bytes(module.RESULT_PNG)

        # 4. The installed engine resolves by qualified identity beside another engine.
        neighbour = packs / NEIGHBOUR_PACK
        catalog = _catalog((ENGINE_PACK, installed.engine_root), (NEIGHBOUR_PACK, neighbour))
        recipe = recipes.load_recipe(ENGINE_REF, PLATFORM, registry=catalog)
        assert recipe.owner == ENGINE_PACK
        assert {(entry.owner, entry.engine) for entry in recipes.load_recipe_index(registry=catalog).entries
                if entry.platform == PLATFORM} == {(ENGINE_PACK, ENGINE_KEY),
                                                   (NEIGHBOUR_PACK, "wan2gp")}

        # 5. The provider module ran from its installed tree with no private import.
        source = driver.read_text(encoding="utf-8")
        assert not [name for name in _imported_names(source)
                    if name == "astrid" or name.startswith("astrid.")]
        assert Path(module.__file__).is_relative_to(installed.provider_root)
    finally:
        host._shutdown.set()
        worker.join(timeout=35)
        assert not worker.is_alive()
        host.shutdown()
        daemon.stop()
