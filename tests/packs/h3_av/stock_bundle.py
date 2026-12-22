"""The installed stock group as a flat test bundle (Plan 141 / EX-5).

Astrid ships no H3 generator. The stock generator is the ``steerable_motion`` host with
its ``nkd`` and ``dials`` defaults, and the Agent installs them only through the group
transaction. This module stages them the way a release delivers them: three flat packs,
none embedding another, pinned together at one commit.

* The host is ``tests/fixtures/steerable_motion/steerable_motion``, the EX-4 snapshot.
* ``nkd`` and ``dials`` are ``fixtures/stock_bundle``. They are the Steerable-Motion
  ``subpacks`` at the snapshot commit with the two changes the host's admission requires
  (``fixtures/stock_bundle/source.json``). The EX-4 copies under ``tests/fixtures``
  stay as frozen, and refused, evidence of what upstream ships.

``installed-baseline.json`` is the one published baseline: what a clean install of this
bundle must reproduce, byte for byte. The four Release 18 consumers resolve their pins
from it and from nothing a test built in scratch.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from astrid.core.pack.identity import pack_digest
from astrid.core.pack.release_manifest import install_release_manifest
from tests.helpers.steerable_motion import FIXTURE, HOST

ROOT = Path(__file__).resolve().parents[3]
CORE_ROOT = ROOT / "astrid" / "packs"
HERE = Path(__file__).resolve().parent
BUNDLE = HERE / "fixtures" / "stock_bundle"
BASELINE = HERE / "fixtures" / "installed-baseline.json"
CHILDREN = ("nkd", "dials")
STOCK = (HOST, *CHILDREN)
SOURCES = {HOST: FIXTURE / HOST, **{child: BUNDLE / child for child in CHILDREN}}
#: The four Release 18 consumers of the installed stock group.
CONSUMERS = ("plan-140/SM-10a", "plan-140/SM-17", "plan-142/PK-4a", "plan-143/RT-3a")
_IGNORE = shutil.ignore_patterns("__pycache__")


def baseline() -> dict[str, Any]:
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def stage(work: Path, ids: tuple[str, ...] = STOCK) -> None:
    """Copy flat snapshots into a work tree, one directory per pack."""
    for pack_id in ids:
        shutil.copytree(SOURCES[pack_id], work / pack_id, ignore=_IGNORE, dirs_exist_ok=True)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()


def measure(scratch: Path) -> dict[str, Any]:
    """Digest the committed bundle: pack-tree-v1 and git tree ids, per pack and for the group.

    The group tree id is the same-commit pin: one object names all three trees, and it does
    not depend on a scratch commit's author, date or parent.
    """
    work = scratch / "measure"
    work.mkdir(parents=True)
    stage(work)
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", "-A")
    group_tree = _git(work, "write-tree")
    packs = {pack_id: {"digest": pack_digest(work / pack_id), "tree": _git(work, "rev-parse", f"{group_tree}:{pack_id}"),
                       "files": sum(1 for path in (work / pack_id).rglob("*") if path.is_file())}
             for pack_id in STOCK}
    return {"packs": packs, "group_tree": group_tree}


def resolve(consumer: str) -> dict[str, dict[str, Any]]:
    """The pins one consumer installs: the published baseline's rows, never a measurement."""
    data = baseline()
    assert consumer in data["consumers"], consumer
    return {pack_id: {"digest_rule": data["digest_rule"], **data["packs"][pack_id]}
            for pack_id in data["consumers"][consumer]["packs"]}


def pinned_manifest(source: "StockSource", consumer: str) -> dict[str, Any]:
    """The default manifest one consumer installs: the published digests, the source's one commit."""
    pins = resolve(consumer)
    return {"agent": {"sha": "fixture"}, "packs": {
        pack_id: {"repo": str(source.bare), "commit": source.commit, "digest_rule": pin["digest_rule"],
                  "digest": pin["digest"]} for pack_id, pin in pins.items()}}


class StockSource:
    """One git source holding the whole stock group at one commit, beside an unrelated user pack."""

    def __init__(self, root: Path) -> None:
        self.work = root / "work"
        self.bare = root / "source.git"
        self.work.mkdir(parents=True)
        _git(self.work, "init", "-q", "-b", "main")
        _git(self.work, "config", "user.name", "Stock Bundle")
        _git(self.work, "config", "user.email", "stock@example.invalid")
        self.write("user_owned", "user data\n")
        self.commit = self._commit()
        _git(root, "clone", "-q", "--bare", str(self.work), str(self.bare))

    def write(self, pack_id: str, payload: str, *, host: bool = False) -> None:
        folder = self.work / pack_id
        folder.mkdir(parents=True, exist_ok=True)
        text = (f"schema_version: 3\nid: {pack_id}\nname: {pack_id}\nversion: 1.0.0\n"
                'pack_api: "2.0"\ndocumentation: {kind: none, reason: Fixture.}\n')
        if host:
            text += f"dependencies:\n  packs: [{HOST}]\n"
        (folder / "pack.yaml").write_text(text, encoding="utf-8")
        (folder / "payload.txt").write_text(payload, encoding="utf-8")

    def _commit(self) -> str:
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-q", "-m", "fixture", "--allow-empty")
        return _git(self.work, "rev-parse", "HEAD")

    def publish(self) -> str:
        self.commit = self._commit()
        _git(self.work, "push", "-q", str(self.bare), "HEAD:refs/heads/main")
        return self.commit

    def stage_stock(self, ids: tuple[str, ...] = STOCK) -> None:
        stage(self.work, ids)

    def manifest(self, ids: tuple[str, ...] = STOCK) -> dict[str, Any]:
        """A default manifest pinning every named pack to this source's one commit."""
        return {"agent": {"sha": "fixture"}, "packs": {
            pack_id: {"repo": str(self.bare), "commit": self.commit, "digest_rule": "pack-tree-v1",
                      "digest": pack_digest(self.work / pack_id)} for pack_id in ids}}


def packs_bytes(root: Path) -> dict[str, dict[str, bytes | None]]:
    """The bytes of every installed pack, without the group's own revision record and lock."""
    return {item.name: tree_bytes(item) for item in sorted(root.iterdir())
            if item.is_dir() and not item.name.startswith(".")} if root.exists() else {}


def tree_bytes(path: Path) -> dict[str, bytes | None]:
    """Every path under a directory with its bytes, so equality is whole-tree equality."""
    return {item.relative_to(path).as_posix(): (None if item.is_dir() else item.read_bytes())
            for item in sorted(path.rglob("*"))} if path.exists() else {}


def install(manifest: dict[str, Any], root: Path, **options: Any) -> Any:
    """Apply a default manifest to a collection exactly as a release delivers it."""
    from tests.helpers.steerable_motion import host_packages

    options = {"python_packages": host_packages(), "core_root": CORE_ROOT, **options}
    return install_release_manifest(manifest=manifest, packs_root=root, **options)


def make_project(project: Path, root: Path) -> dict[str, Any]:
    """An installed project fixture: the stock host's own example requests, kept beside their pins.

    The requests are copied from the installed host, so the project is whatever that
    install delivered, and reopening it later means reading these bytes back.
    """
    project.mkdir(parents=True)
    examples = {path.name: json.loads(path.read_text(encoding="utf-8"))
                for path in sorted((root / HOST / "docs" / "examples").glob("*.json"))}
    record = {"schema": "astrid.stock-project-fixture/v1",
              "packs": {pack_id: pack_digest(root / pack_id) for pack_id in STOCK}, "requests": examples}
    (project / "project.json").write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return record


_RUN = """
import hashlib, json, sys
host, project = sys.argv[1:3]
sys.path.insert(0, host)
from generation.request_v2 import json_times, normalize_v2
from generation.spec import canonical_spec
rows = {}
for name, raw in sorted(json.loads(open(project + "/project.json").read())["requests"].items()):
    request = normalize_v2(raw)
    body = json.dumps(json_times(request.value), sort_keys=True, default=str).encode()
    rows[name] = {"digest": hashlib.sha256(body).hexdigest(), "passes": len(canonical_spec(request).sampling_passes())}
print(json.dumps(rows))
"""


def run_stock_fixture(root: Path, project: Path) -> dict[str, dict[str, Any]]:
    """Run a project's saved requests through the installed host's own request and spec modules.

    A fresh interpreter loads the host from the installed path alone, so nothing a
    sibling test imported can stand in for it.
    """
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")]).strip(os.pathsep)}
    done = subprocess.run([sys.executable, "-c", _RUN, str(root / HOST), str(project)], check=True, env=env,
                          text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    return json.loads(done.stdout)
