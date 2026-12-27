"""IP4 — repeat the author journey through the joined tool and pack selection.

A fresh author has the public guide (``docs/packs/workflows-point.md``) and generated
media only; the pack under ``tests/fixtures/portable_generation/short_video`` was
authored from that guide alone by an independent author (``PROVENANCE.md``), with no
host code and no private imports. This case installs that *unchanged* authored tree
through the real customer route — the same ``install_group`` transaction the installer
uses, with ordinary consent — and records its tree ID, installed digest and inventory.

One request — one installed tool, one prompt, one seed and one compatible frame count —
is then settled through three machine transports: ComfyUI on a fake RunPod, Wan2GP on a
fake RunPod, and Wan2GP on M5's offline Modal transport. Real: the customer install
transaction, pack discovery and validation, the joined tool/implementation selection and
its input binding, and the signed output manifest each transport publishes. Doubled: the
engines (they write real bytes and make no model call) and the transports themselves
(``$0`` CPU only; no GPU, no paid provider and no outbound network).

The three transports reuse the repository's own instrumentation: the RunPod double writes
the pod-side contract from ``astrid.packs.runpod.remote_placement`` (``out/artifacts/``
plus ``out/manifest.json``, fetched against its ``wrapper-manifest.json`` digest), and the
offline Modal double runs M5's shipped worker functions
(``astrid.packs.cloud_tools.modal_worker`` ``pack_payload`` / ``stage_job`` /
``result_document``) against the pinned offline control plane.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from astrid.core.generation import entries
from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.transaction import install_group
from tests.core.pack.test_transaction import accepted_refresh

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[2]
#: The unchanged PG17-4 tree: the authored pack as PG17-3 wrote it, installed here verbatim.
AUTHORED_PACK = REPO / "tests" / "fixtures" / "portable_generation" / "short_video"
PACK_ID = "short_video_pack"
TOOL = "short_video"
#: The author's own deterministic example inputs, verbatim from the pack's ``docs/SKILL.md``.
REQUEST = {"prompt": "a paper boat drifting across a still puddle", "seed": 17, "frames": 33}
#: The tree ID of the unchanged authored pack (``pack-tree-v1`` over its contents). A drift in
#: the PG17-4 tree moves this and must be reconciled, never re-pinned blindly.
AUTHORED_TREE_ID = "4a110cba2631b4639a8230f3119d67545143406192b18ca31d8d6ce9bba5be3b"
#: The public extension points the pack may use and nothing else (the fresh-author claim).
PUBLIC_POINTS = ("vibecomfy.workflows", "generation.grouped_entries", "generation.defaults")
#: The two implementations of the joined tool, and the machine transport each is proven on.
CASES = (
    pytest.param("comfyui", "runpod", id="comfyui-runpod"),
    pytest.param("wan2gp", "runpod", id="wan2gp-runpod"),
    pytest.param("wan2gp", "modal", id="wan2gp-modal"),
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------- the customer route


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()


class AuthoredOrigin:
    """The unchanged authored tree published from its own bare Git origin.

    Exactly the IP1 fixture-origin shape: the pack is copied in as the author left it,
    committed, and served from a bare repository the installer clones by commit.
    """

    def __init__(self, base: Path):
        self.base = base
        self.work = base / "work"
        self.bare = base / "source.git"
        self.dir = self.work / "packs" / PACK_ID
        self.work.mkdir(parents=True)
        _git(self.work, "init", "-b", "main")
        _git(self.work, "config", "user.name", "Portable Author Test")
        _git(self.work, "config", "user.email", "portable@example.invalid")
        shutil.copytree(AUTHORED_PACK, self.dir)
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-m", "authored short-video pack")
        self.commit = _git(self.work, "rev-parse", "HEAD")
        subprocess.run(["git", "clone", "--bare", str(self.work), str(self.bare)],
                       check=True, capture_output=True, text=True)
        # The tree the author published is the tree this test installs; nothing is edited here.
        self.tree_id = pack_digest(self.dir)


def _inventory(root: Path) -> dict[str, str]:
    """Every file the authored tree carries, by relative path, with its exact SHA-256."""
    return {path.relative_to(root).as_posix(): _sha256(path.read_bytes())
            for path in sorted(root.rglob("*")) if path.is_file()}


@pytest.fixture(scope="module")
def installed(tmp_path_factory) -> SimpleNamespace:
    """Install the authored tree once, through the real customer transaction, and record it."""
    base = tmp_path_factory.mktemp("portable-author-install")
    packs_root = base / "Astrid" / "packs"
    origin = AuthoredOrigin(base / "origin")

    consent: list = []
    result = install_group(
        source=origin.bare, revision=origin.commit,
        packs={PACK_ID: f"packs/{PACK_ID}"}, packs_root=packs_root,
        python_packages={}, expected_digests={PACK_ID: origin.tree_id},
        intent="explicit", consent=lambda preview: consent.append(preview) or True,
        refresh=accepted_refresh,
    )
    assert PACK_ID in result.paths, result
    assert len(consent) == 1, "the install passed through ordinary consent"

    installed_dir = packs_root / PACK_ID
    pin = read_pin(installed_dir / "PIN")
    inventory = _inventory(installed_dir)
    return SimpleNamespace(base=base, packs_root=packs_root, dir=installed_dir, origin=origin,
                           tree_id=pack_digest(installed_dir), pin=pin, inventory=inventory,
                           preview=consent[0])


@pytest.fixture(autouse=True)
def _installed_tool_discovery(installed, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Discover the installed pack exactly as a fresh process would, from the managed root."""
    monkeypatch.setenv("ASTRID_PACKS_PATH", str(installed.packs_root))
    from astrid.core.pack.discovery import pack_discovery_scope
    with pack_discovery_scope():
        yield


# --------------------------------------------------------------------------- the joined selection


def _selection(implementation: str) -> dict[str, Any]:
    """Resolve the installed tool to one implementation, the way a request does."""
    selection = entries.select_grouped(f"{TOOL}@{implementation}", kind="video", mode="t2v")
    assert selection is not None
    return selection


def _ports(selection: dict[str, Any]) -> dict[str, Any]:
    """The request bound onto the selected target's own port names, validated."""
    values = entries.validate_grouped_inputs(selection, dict(REQUEST))
    return entries.selection_inputs(selection, values)


# --------------------------------------------------------------------------- local transports


def _generated_clip(path: Path) -> bytes:
    """A real three-second clip: the bytes a doubled engine hands back."""
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "color=c=blue:s=608x352:r=24:d=3",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:d=3",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
    ], check=True, timeout=120)
    return path.read_bytes()


def _write_output(manifest_path: Path, *, port: str, name: str, media: bytes) -> dict[str, Any]:
    """Write one video output and its signed result manifest; return the manifest."""
    from astrid.core._shared.result_manifest import build_manifest, write_manifest
    return write_manifest(manifest_path, build_manifest(
        kind="vibecomfy.run", inputs={}, created="2026-12-01T00:00:00Z", schema_version=2, warnings=[],
        outputs=[{"path": f"artifacts/{name}", "name": port, "ordinal": 0, "role": "result",
                  "is_primary": True, "media_type": "video/mp4"}]))


@dataclass(frozen=True)
class Job:
    """One tool request handed to a transport: the selected target, its ports and the media."""

    entry: str
    mode: str
    engine: str
    bindings: dict[str, Any]
    output_port: str
    media: bytes


@dataclass
class Fetched:
    """What a transport returns: the worker's manifest, the transport's own record, and the files."""

    transport: str
    manifest: dict[str, Any]
    manifest_digest: str
    record: dict[str, Any]
    root: Path
    outputs: dict[str, str] = field(default_factory=dict)


class FakeRunPod:
    """A fake RunPod: the pod runs the job locally and the controller fetches its manifest.

    Only the engine is doubled. The pod-side contract is the shipped one: the job writes
    ``out/artifacts/<name>`` and ``out/manifest.json``, and the controller's fetch sees a
    ``wrapper-manifest.json`` whose digest covers exactly the declared bytes.
    """

    kind = "runpod"

    def __init__(self, engine: str):
        self.engine = engine
        self.jobs: list[dict[str, Any]] = []

    def run(self, job: Job, out: Path) -> Fetched:
        from astrid.packs.runpod import remote_placement

        self.jobs.append({"entry": job.entry, "mode": job.mode, "engine": self.engine,
                          "bindings": dict(job.bindings)})
        name = "short_video.mp4"
        (out / "artifacts").mkdir(parents=True, exist_ok=True)
        (out / "artifacts" / name).write_bytes(job.media)
        manifest = _write_output(out / "manifest.json", port=job.output_port, name=name, media=job.media)
        wrapper = {name: {"sha256": _sha256(job.media), "size": len(job.media)}}
        (out / remote_placement.MANIFEST_NAME).write_text(
            json.dumps({"schema_version": 1, "files": wrapper}, sort_keys=True, indent=2) + "\n",
            encoding="utf-8")
        (out / "result.json").write_text(
            json.dumps({"status": "succeeded", "manifest": "out/manifest.json"}), encoding="utf-8")
        record = json.loads((out / remote_placement.MANIFEST_NAME).read_text(encoding="utf-8"))
        return Fetched(transport=self.kind, manifest=manifest,
                       manifest_digest=_sha256((out / "manifest.json").read_bytes()),
                       record=record, root=out, outputs={f"artifacts/{name}": _sha256(job.media)})


class OfflineModal:
    """M5's offline Modal transport: the shipped worker stages the job and bundles its result.

    Only the control plane and the engine are doubled. The payload, the staged job's files
    and the result document come from ``astrid.packs.cloud_tools.modal_worker`` — the same
    functions the deployed worker runs — so the manifest the host imports is the worker's own.
    """

    kind = "modal"

    def __init__(self, engine: str):
        self.engine = engine
        self.jobs: list[dict[str, Any]] = []

    def run(self, job: Job, out: Path) -> Fetched:
        from astrid.packs.cloud_tools import modal_worker

        self.jobs.append({"entry": job.entry, "mode": job.mode, "engine": self.engine,
                          "bindings": dict(job.bindings)})
        body = {
            "schema": "astrid.machine-job.v1", "entry": job.entry, "mode": job.mode, "align": "align",
            "task_identity": "author-task", "attempt_identity": "author-attempt", "inputs": {},
            "bindings": dict(job.bindings), "execution": {}, "code_approvals": [],
            "idempotency_key": "remote:author-task:author-attempt",
            "admission": {"placement_class": self.kind, "engine_ref": self.engine, "file_sha256": {}},
        }
        worker_root = out / "worker"
        worker_root.mkdir(parents=True, exist_ok=True)
        staged = modal_worker.stage_job(modal_worker.pack_payload(body, {}), worker_root)
        name = "short_video.mp4"
        (staged["out"] / "artifacts").mkdir(parents=True, exist_ok=True)
        (staged["out"] / "artifacts" / name).write_bytes(job.media)
        manifest_path = staged["out"] / modal_worker.MANIFEST_NAME
        manifest = _write_output(manifest_path, port=job.output_port, name=name, media=job.media)
        document = modal_worker.result_document(staged["out"], process_id=os.getpid(), returncode=0)
        assert document["schema"] == modal_worker.RESULT_SCHEMA
        assert document["returncode"] == 0 and document["manifest"] == manifest
        return Fetched(transport=self.kind, manifest=manifest,
                       manifest_digest=_sha256(manifest_path.read_bytes()),
                       record=document, root=staged["out"],
                       outputs={output["path"]: _sha256(base64.b64decode(output["content_b64"]))
                                for output in document["outputs"]})


def _transport(kind: str, engine: str):
    return FakeRunPod(engine) if kind == "runpod" else OfflineModal(engine)


# --------------------------------------------------------------------------- the proof


@pytest.mark.timeout(300)
@pytest.mark.parametrize("implementation,transport_kind", CASES)
def test_installed_short_video(implementation: str, transport_kind: str, installed: SimpleNamespace,
                               tmp_path: Path) -> None:
    """One installed tool, one request, settled through each machine transport in turn.

    The tool, prompt, seed and frame count are the author's own and are unchanged between
    the three cases; only the selected implementation and its transport differ. A fresh
    author's pack (public points only, no private import) installs through the customer
    transaction and its declared implementation reaches the transport with the request
    bound onto the target's own ports, publishing one signed video output.
    """
    # The installed tree is the unchanged authored tree: same tree ID, revision pin and inventory.
    assert installed.tree_id == AUTHORED_TREE_ID, "the PG17-4 authored tree moved; reconcile, do not re-pin"
    assert installed.pin["commit"] == installed.origin.commit
    assert installed.pin["digest"] == AUTHORED_TREE_ID
    # Every authored file is installed byte for byte; the installer adds only its own build record
    # and the PIN, which ``pack_digest`` excludes, so the tree ID is the author's.
    authored = _inventory(AUTHORED_PACK)
    assert all(installed.inventory.get(path) == digest for path, digest in authored.items()), \
        "the installer changed an authored file"
    assert set(installed.inventory) - set(authored) <= {"PIN", ".build/definitions.json"}, installed.inventory

    # A fresh author used the public guide only: public points, no private import, no host edit.
    for point in PUBLIC_POINTS:
        assert (installed.dir / "extensions" / point).is_dir(), point
    for path in installed.dir.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert "import astrid" not in source and "from astrid" not in source, path

    # The joined selection names the tool, owner, implementation, engine, target and bindings.
    selection = _selection(implementation)
    assert (selection["tool"], selection["pack"], selection["implementation"], selection["engine"]) == (
        TOOL, PACK_ID, implementation, implementation)
    ports = _ports(selection)
    # The request is unchanged: the author's own prompt, seed and compatible frame count, under
    # the target's own port names, and nothing else.
    assert sorted(ports) == sorted(selection["bindings"].values())
    assert set(ports.values()) == set(REQUEST.values())

    media = _generated_clip(tmp_path / f"generated-{implementation}-{transport_kind}.mp4")
    job = Job(entry=selection["entry"], mode="t2v", engine=selection["engine"], bindings=ports,
              output_port=("vibecomfy_run" if implementation == "comfyui" else "generated_videos"),
              media=media)

    transport = _transport(transport_kind, implementation)
    out = tmp_path / f"out-{implementation}-{transport_kind}"
    out.mkdir()
    fetched = transport.run(job, out)

    # The transport received exactly the installed tool's job: the resolved entry, engine and bindings.
    (received,) = transport.jobs
    assert (received["entry"], received["engine"], received["bindings"], received["mode"]) == (
        selection["entry"], selection["engine"], ports, "t2v")
    # Exactly one video output, of the declared type and port, whose published digest is the media's.
    assert fetched.transport == transport_kind
    (path, digest) = next(iter(fetched.outputs.items()))
    (row,) = [item for item in fetched.manifest["outputs"] if item.get("role") == "result"]
    assert (row["media_type"], row["name"], row["ordinal"]) == ("video/mp4", job.output_port, 0)
    assert path == row["path"]
    assert digest == _sha256(media)
    # The published bytes on disk are the digest the worker's manifest declares.
    on_disk = (fetched.root / path).read_bytes()
    assert _sha256(on_disk) == digest == row["content_hash"].removeprefix("sha256:")
    assert len(on_disk) == row["bytes"] == len(media)
    assert fetched.manifest_digest == _sha256((fetched.root / "manifest.json").read_bytes())
    # The transport's own record covers exactly those bytes: the pod's fetched wrapper manifest, or
    # the worker's bundled result document, whichever this transport publishes.
    if transport_kind == "runpod":
        (declared,) = fetched.record["files"].values()
        assert (declared["sha256"], declared["size"]) == (digest, len(on_disk))
        assert json.loads((fetched.root / "result.json").read_text())["manifest"] == "out/manifest.json"
    else:
        assert fetched.record["manifest"] == fetched.manifest
        (bundled,) = fetched.record["outputs"]
        assert bundled["path"] == path
        assert _sha256(base64.b64decode(bundled["content_b64"])) == digest
