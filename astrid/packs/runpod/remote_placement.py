"""RunPod pod custody helpers shared by the generation machine route.

The machine contribution reuses ``RemotePlacement.prepare_claimed`` for
bootstrap and installation on an existing claim, and the checked file-transfer
and manifest helpers in this module.

Money rules, enforced here and pinned by tests:

* ``PodProvider.claim`` is called at most once per wrapper instance; nothing in
  this module retries a claim or allocates a second pod.
* Any failure after the claim cancels the running job (best effort) and releases
  the pod, unless the caller asked for ``leave_running`` and the run succeeded.
* The spend cap is checked against the claimed pod's hourly cost before any
  work is sent to it, and one wall-clock deadline covers every later step.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import importlib
import math
import multiprocessing
import os
import re
import shlex
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from astrid.core.contracts.errors import AstridError
from astrid.packs.generation.extensions.points.machine_protocol import TaggedMachine

from .failure_reason import Reason, attach_reason, installation_reason
from .failure_receipt import checkpoint_refusal
from .pod_bootstrap import SCRIPT as POD_BOOTSTRAP_SCRIPT

PLACEMENT = "runpod"
ENGINE_ID = "comfyui"
DATACENTER = "EUR-NO-1"
STORAGE_NAME = "storage"
# One pod storage root on the container disk. Attempts, outputs, engines, bootstrap and runs all derive
# from it, so the task-storage free-space guard measures the device the models and outputs live on.
# The network volume (mounted at /workspace, FUSE: it ignores mkdir's mode) is pinned by the storage probe.
# The engine install is model-free: align fetches only the job manifest's missing rows.
POD_ROOT = "/root/astrid"
# Engine custody (astrid.core.generation.engine_custody) needs owner-only directories, which the
# container disk honours; this is the scripts/pod_session.py route.
ENGINE_BASE = f"{POD_ROOT}/engines"
ENGINE_ROOT = f"{ENGINE_BASE}/{ENGINE_ID}"
BOOTSTRAP_ROOT = f"{POD_ROOT}/bootstrap"
RUNS_ROOT = f"{POD_ROOT}/runs"
POD_VENV = "/opt/astrid"
# The pinned volume's own bootstrap-environment record (SP-20): the installed virtual
# environment and its managed Python, keyed on the recipe and lock digests. A later pod on
# the same volume restores them instead of installing them again, so a first job does not
# repeat an environment the volume already carries.
BOOTSTRAP_VOLUME_DIRNAME = "astrid/bootstrap"
BOOTSTRAP_VOLUME_ARCHIVE = "env.tar"
BOOTSTRAP_RESTORE_SECONDS = 600
INSTALL_DEADLINE_SECONDS = 14400
DEFAULT_MAX_SPEND_EUR = 10.0
DEFAULT_DEADLINE_SECONDS = 6 * 3600
POLL_SECONDS = 5.0
MANIFEST_NAME = "wrapper-manifest.json"
MANIFEST_MARK = "WRAPPER_MANIFEST_SHA256="
RESULT_MARK = "WRAPPER_RESULT_JSON="
#: The job's one return exchange (SP-4): the archive the pod builds at the end of
#: the run and the plain report of the lines it printed, both inside it.
RETURN_ARCHIVE_NAME = "return.tar"
REPORT_NAME = "report.txt"
FIXED_OUTPUTS = ("08-final-receipt.json", "operation-state.json")
# Engine environment snapshot on the pinned network volume (engine_snapshot.py). The engine root
# stays on container disk; restore copies the inert environment back and the install re-verifies.
SNAPSHOT_MARK = "ENGINE_SNAPSHOT_JSON="
SNAPSHOT_RESTORE_SECONDS = 900
# The pod-side report (totals, stale-partial cleanup) runs after publish in the same detached
# chain, bounded by its own --deadline. Nothing snapshot-related ever runs on a release path.
SNAPSHOT_REPORT_SECONDS = 60
SNAPSHOT_PUBLISH_LOG = f"{BOOTSTRAP_ROOT}/engine-snapshot-publish.log"
SNAPSHOT_PUBLISH_PID = f"{BOOTSTRAP_ROOT}/engine-snapshot-publish.pid"
SOURCE_DIRS = (
    "src/astrid-runtime",
    "src/runpod-lifecycle",
    "src/astrid-agent",
    "src/VibeComfy",
)


_LABEL_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def _safe_label(value: object) -> str:
    """A fixed-vocabulary label safe for journals and messages; anything else is withheld."""
    return value if isinstance(value, str) and _LABEL_RE.fullmatch(value) else "withheld"


class RemotePlacementError(AstridError):
    """A remote placement step failed. The pod has been released unless stated."""


class InstallationReceiptChanged(RemotePlacementError):
    """The reachable installation differs from its canonical receipt."""


class PlacementReasonError(RemotePlacementError):
    """A refusal at the structured reason boundary."""

    def __init__(self, message: str, *, reason: Reason):
        super().__init__(message)
        attach_reason(self, reason)


class BoundedObserverUnreaped(RemotePlacementError):
    """A local HTTPS caller survived kill; its exact custody remains pending."""


class PreparationDeadlineExceeded(RemotePlacementError):
    """Preparation of a claimed pod ran past its disclosed preparation bound."""


class DigestMismatch(RemotePlacementError):
    """A transferred file does not match its recorded sha256."""


# ----------------------------------------------------------------------------
# Provider boundary
# ----------------------------------------------------------------------------


class PodOps(Protocol):
    """What the wrapper may do to one claimed pod (HTTPS agent surface)."""

    #: The job's one meter (``phase_timing.PhaseTiming``), when the caller supplied one.
    meter: Any

    def exec(self, command: str, timeout: float = 600) -> tuple[int, str, str]: ...

    def put(self, local: Path, remote: str) -> None: ...

    def get(self, remote: str, local: Path) -> None: ...

    def job_start(self, command: str, *, job_id: str | None = None) -> Mapping[str, Any]: ...

    def job_poll(self, job_id: str) -> Mapping[str, Any]: ...

    def job_cancel(self, job_id: str) -> Mapping[str, Any]: ...


@dataclass
class Claim:
    pod_id: str
    ops: PodOps
    identity: dict[str, Any]
    cost_per_hr_eur: float | None = None
    datacenter_id: str | None = None
    transport: str = "https"
    storage_name: str | None = None
    handle: Any = None  # provider-private custody (claim handle, token file)


class PodProvider(Protocol):
    def claim(self, spec: "ClaimSpec") -> Claim: ...

    def release(self, claim: Claim) -> None: ...

    def pod_exists(self, pod_id: str) -> bool:
        """GET the pod; False means the provider answered 404."""
        ...


@dataclass(frozen=True)
class ClaimSpec:
    transport: str = "https"
    storage_name: str = STORAGE_NAME
    datacenter_id: str = DATACENTER
    max_spend_eur: float = DEFAULT_MAX_SPEND_EUR
    deadline_seconds: int = DEFAULT_DEADLINE_SECONDS
    pod_id: str | None = None  # attach to a given handle instead of allocating
    image: str | None = None  # the approved, digest-pinned worker image the provider must deploy


@dataclass(frozen=True)
class RunPodInstallation:
    """Accepted canonical installation; validation happens before renting."""

    compatibility: Mapping[str, str]
    engine: str = "comfyui"
    platform: str = "linux-x86_64-cu130"
    root: str = f"{ENGINE_BASE}/comfyui"
    # The saved volume's model cache; None keeps <root>/models (no volume saved).
    models_root: str | None = None

    def plan(self):
        from astrid.core.generation import engine_recipe, engine_runner

        from .target_selection import RunPodLeaseCompatibility

        expected = RunPodLeaseCompatibility(**dict(self.compatibility)).as_mapping()
        if (self.engine not in {"comfyui"} or self.platform != "linux-x86_64-cu130"
                or self.root != f"{ENGINE_BASE}/{self.engine}"):
            raise RemotePlacementError("unsupported retained installation route")
        recipe = engine_recipe.load_recipe(self.engine, self.platform)
        plan = engine_runner.plan_install(recipe, root=self.root, placement="local",
                                          models_root=self.models_root)
        vibe = next(s for s in recipe.sources if s.name == "vibecomfy")
        runtime_lock = Path(__file__).resolve().parents[3] / "runtime.lock.json"
        if (expected["recipe_digest"] != "sha256:" + plan.recipe_sha256
                or expected["model_lock_digest"] != "sha256:" + plan.models_lock_sha256
                or expected["vibecomfy_commit"] != vibe.pin.revision
                or json.loads(runtime_lock.read_bytes())["source_commit"] != expected["runtime_commit"]):
            raise RemotePlacementError("installation differs from the accepted recipe/model/source tuple")
        return plan

    def work_plan(self, manifest_rows: Sequence[Mapping[str, Any]] = (), *,
                  installed: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """What a job on this accepted installation makes the machine download and install.

        Re-checks the accepted tuple (recipe, model lock, source pins), then
        prices the job's manifest rows against the packaged model lock and the
        claim's installation receipt. Declarations only: it observes no machine
        and starts no paid step, so a caller may run it before the claim to
        refuse a workflow it could not provision.
        """
        from astrid.core.generation import preflight

        self.plan()
        return preflight.machine_work_plan(entry=None, engine=self.engine, platform=self.platform,
                                           assets=manifest_rows, installed=installed)

    def model_bytes(self, manifest_rows: Sequence[Mapping[str, Any]] = ()) -> int:
        """Bytes the volume must have free: the job manifest's rows only, never the whole model lock.

        Plan 32 T5h: an install is model-free and align fetches the manifest's missing rows.
        """
        return max(1, sum(int(row.get("size") or row.get("bytes") or 0) for row in manifest_rows))

    def validate_sources(self, source_root: Path | None) -> str:
        self.plan()
        if source_root is None:
            raise RemotePlacementError("retained preparation requires pinned bootstrap sources")
        # A commit labels the source association; the bootstrap marker below
        # binds the actual archive bytes. Do not infer either from the other.
        for directory, commit in (
            ("astrid-runtime", self.compatibility["runtime_commit"]),
            ("VibeComfy", self.compatibility["vibecomfy_commit"]),
        ):
            root = source_root / "src" / directory
            result = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                                    capture_output=True, text=True, check=True)
            clean = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=all"],
                                   capture_output=True, text=True, check=True)
            if result.stdout.strip() != commit or clean.stdout.strip():
                raise RemotePlacementError("bootstrap sources differ from accepted clean source commits")
        return source_digest(source_root)


@dataclass
class Limits:
    max_spend_eur: float = DEFAULT_MAX_SPEND_EUR
    deadline_seconds: int = DEFAULT_DEADLINE_SECONDS
    poll_seconds: float = POLL_SECONDS
    storage_name: str = STORAGE_NAME
    datacenter_id: str = DATACENTER

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Limits":
        env = os.environ if env is None else env
        limits = cls()
        if env.get("ASTRID_RUNPOD_MAX_SPEND_EUR"):
            limits.max_spend_eur = float(env["ASTRID_RUNPOD_MAX_SPEND_EUR"])
        if env.get("ASTRID_RUNPOD_DEADLINE_SECONDS"):
            limits.deadline_seconds = int(env["ASTRID_RUNPOD_DEADLINE_SECONDS"])
        return limits


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def count_ops(ops: Any, name: str, n: int = 1) -> None:
    """Count one operation into the transport's shared job meter, when it carries one.

    Best-effort: a count must never fail the operation it measures.
    """
    counter = getattr(ops, "_count", None)
    if callable(counter):
        counter(name, n)


_SOURCE_DIGEST_MEMO: dict[Path, tuple[str, str]] = {}


def _walk_source_dir(source_root: Path, directory: str) -> list[tuple[bytes, Path, int, int, int]]:
    base = source_root / directory
    if base.is_symlink() or not base.is_dir():
        raise RemotePlacementError(f"bootstrap source dir is missing: {directory}")
    files: list[tuple[bytes, Path, int, int, int]] = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__")]
        if any((Path(dirpath) / name).is_symlink() for name in (*dirnames, *filenames)):
            raise RemotePlacementError("bootstrap source closure contains a symlink")
        for name in filenames:
            if name.endswith(".pyc"):
                continue
            full = Path(dirpath) / name
            stat = full.stat()
            files.append((full.relative_to(source_root).as_posix().encode(), full,
                          stat.st_size, stat.st_mtime_ns, stat.st_ino))
    return files


def _source_closure(source_root: Path) -> list[tuple[bytes, Path, int, int, int]]:
    files: list[tuple[bytes, Path, int, int, int]] = []
    for directory in SOURCE_DIRS:
        files.extend(_walk_source_dir(source_root, directory))
    files.sort(key=lambda item: item[0])
    return files


def _git_fingerprint(base: Path) -> list[Any] | None:
    """Memo key from one checkout's git metadata, or None when git cannot attest it.

    HEAD plus porcelain status (tracked changes, untracked and ignored paths)
    plus the stat of every path status names: an edited, added or removed file
    changes the key without statting every tracked file. A tracked symlink
    refuses, exactly as the walk does.
    """
    def run(*args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(["git", "-C", str(base), *args], capture_output=True, check=False)

    head = run("rev-parse", "HEAD")
    if head.returncode != 0:
        return None
    listing = run("ls-files", "-s", "-z")
    if listing.returncode != 0:
        return None
    if any(entry.split(b" ", 1)[0] == b"120000" for entry in listing.stdout.split(b"\0") if entry):
        raise RemotePlacementError("bootstrap source closure contains a symlink")
    status = run("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching")
    if status.returncode != 0:
        return None
    raw = status.stdout
    paths: list[bytes] = []
    tokens = raw.split(b"\0")
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if len(token) < 4:
            continue
        paths.append(token[3:])
        if token[:1] in (b"R", b"C") or token[1:2] in (b"R", b"C"):
            # Porcelain -z prints a rename/copy source as the following token.
            if index < len(tokens):
                paths.append(tokens[index])
                index += 1
    stats: list[Any] = []
    for raw_path in paths:
        relative = os.fsdecode(raw_path)
        if "__pycache__" in Path(relative).parts or relative.endswith(".pyc"):
            continue
        full = base / relative
        if full.is_symlink():
            raise RemotePlacementError("bootstrap source closure contains a symlink")
        try:
            stat = full.stat()
            stats.append([relative, stat.st_size, stat.st_mtime_ns, stat.st_ino])
        except OSError:
            stats.append([relative, None])
    return ["git", head.stdout.decode().strip(), hashlib.sha256(raw).hexdigest(), stats]


def source_digest(source_root: Path) -> str:
    """Same digest the pack's bootstrap payload computes over the four source dirs.

    A memo keyed on the checkout's own metadata skips content hashing on a second
    admit: git checkouts key on HEAD plus status (tracked changes, untracked and
    ignored paths, with the stat of every path status names), other trees on every
    file's (relative path, size, mtime_ns, inode). Like model verification records,
    this trusts same-user metadata: an edit invisible to that key would reuse the
    old digest, so the pod could skip a bootstrap whose archive differs. The
    archive itself is always built from the current files.
    """
    source_root = Path(source_root).resolve()
    components: list[Any] = []
    for directory in SOURCE_DIRS:
        base = source_root / directory
        if base.is_symlink() or not base.is_dir():
            raise RemotePlacementError(f"bootstrap source dir is missing: {directory}")
        component = _git_fingerprint(base) if (base / ".git").exists() else None
        if component is not None:
            components.append(component)
            continue
        walked = _walk_source_dir(source_root, directory)
        components.append(["walk", [[os.fsdecode(rel), size, mtime, ino]
                                     for rel, _, size, mtime, ino in sorted(walked, key=lambda item: item[0])]])
    fingerprint = hashlib.sha256(json.dumps(
        components, ensure_ascii=True, separators=(",", ":"),
    ).encode()).hexdigest()
    cache_path = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "astrid" / "source-digest-memo.json"
    memo = _SOURCE_DIGEST_MEMO.get(source_root)
    if memo is None:
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            entry = data[str(source_root)]
            if isinstance(entry, dict) and isinstance(entry.get("fingerprint"), str) and re.fullmatch(
                r"[0-9a-f]{16}", entry.get("digest", "")
            ):
                memo = (entry["fingerprint"], entry["digest"])
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
    if memo is not None and memo[0] == fingerprint:
        _SOURCE_DIGEST_MEMO[source_root] = memo
        return memo[1]
    files = _source_closure(source_root)
    listing = "".join(f"{sha256_file(full)}  {rel.decode()}\n" for rel, full, *_ in files)
    digest = hashlib.sha256(listing.encode()).hexdigest()[:16]
    _SOURCE_DIGEST_MEMO[source_root] = (fingerprint, digest)
    try:
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        data[str(source_root)] = {"fingerprint": fingerprint, "digest": digest}
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=cache_path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump(data, stream)
                stream.flush()
                os.replace(temporary, cache_path)
            finally:
                temporary.unlink(missing_ok=True)
    except OSError:
        pass  # A cache failure must not prevent computing the digest.
    return digest


def pod_source_manifest(source_root: Path, pins: Mapping[str, tuple[str, str]] | None = None) -> bytes:
    """The one transported identity record, in exactly the shape pod_source_identity checks.

    Heads come from the pinned (repository, sha) of each source dir; the lock digest is of the
    astrid-agent runtime.lock.json that is shipped in the same archive.
    """
    if pins is None:
        from .managed_sources import _pins
        pins = _pins()
    heads = {Path(directory).name: pins[directory][1] for directory in SOURCE_DIRS}
    lock = Path(source_root) / "src/astrid-agent" / "runtime.lock.json"
    manifest = {"heads": heads, "runtime_lock_sha256": sha256_file(lock)}
    return (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode()


def bootstrap_reuse_key(engine: str, platform: str, source_root: Path | None = None) -> str:
    """The recipe and lock digests one bootstrap environment is keyed on.

    The virtual environment is installed from the packaged recipe and its requirement
    locks, so those digests — and not a digest of the shipped sources — say whether the
    environment a pod would build is the one the volume already carries. A pod that only
    re-ships sources therefore reuses the environment instead of installing it again.
    """
    from astrid.core.generation import engine_recipe

    recipe = engine_recipe.load_recipe(engine, platform)
    lock = Path(source_root) / "src/astrid-agent/runtime.lock.json" if source_root is not None else None
    inputs = {
        "recipe_sha256": engine_recipe.recipe_digest(recipe),
        "requirements_locks": {environment.name: (environment.requirements.packaged_lock.sha256
                                                  if environment.requirements.packaged_lock else None)
                               for environment in recipe.environments},
        "runtime_lock_sha256": sha256_file(lock) if lock is not None and lock.is_file() else None,
    }
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class BootstrapReuse:
    """The pinned volume's own bootstrap-environment record for one recipe + lock digest."""

    key: str
    root: str

    @property
    def directory(self) -> str:
        return f"{self.root}/{self.key}"

    @property
    def marker(self) -> str:
        return f"{self.directory}/ok"

    @property
    def archive(self) -> str:
        return f"{self.directory}/{BOOTSTRAP_VOLUME_ARCHIVE}"


def _root_owned(info: tarfile.TarInfo) -> tarfile.TarInfo:
    # The pod extracts as root with plain tar. Local uid/gid (macOS or non-root Linux users)
    # would leave .git owned by a foreign uid and fail git's safe.directory check on the pod.
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    return info


def _build_source_archive(source_root: Path, destination: Path,
                          pins: Mapping[str, tuple[str, str]] | None = None) -> Path:
    # Each source dir ships with its own .git (depth-1 clean detached managed clone): the pod
    # verifier reads git state. Only bytecode is dropped. Every member is root-owned so the
    # archive is deterministic and extracts safely as root regardless of the local owner.
    manifest = pod_source_manifest(source_root, pins)
    # Bootstrap runs inside the paid preparation window. Large source trees
    # need fast compression, rather than gzip's default level 9.
    with tarfile.open(destination, "w:gz", compresslevel=1) as archive:
        for directory in SOURCE_DIRS:
            archive.add(
                Path(source_root) / directory,
                arcname=directory,
                filter=lambda info: None
                if info.name.endswith(".pyc") or "__pycache__" in info.name
                else _root_owned(info),
            )
        info = _root_owned(tarfile.TarInfo("src/.pod-source.json"))
        info.size, info.mode, info.mtime = len(manifest), 0o644, 0
        archive.addfile(info, io.BytesIO(manifest))
    return destination


# Runs on the pod after the transform: digests every file under the out dir.
_MANIFEST_SCRIPT = r'''
import hashlib, json, os, sys
root = sys.argv[1]
files = {}
for dirpath, _dirs, names in os.walk(root):
    for name in names:
        path = os.path.join(dirpath, name)
        rel = os.path.relpath(path, root)
        if rel == "%(manifest)s" or os.path.islink(path):
            continue
        digest = hashlib.sha256()
        with open(path, "rb") as stream:
            for chunk in iter(lambda: stream.read(1 << 20), b""):
                digest.update(chunk)
        files[rel] = {"sha256": digest.hexdigest(), "size": os.path.getsize(path)}
body = json.dumps({"schema_version": 1, "files": files}, sort_keys=True, indent=2) + "\n"
with open(os.path.join(root, "%(manifest)s"), "w") as stream:
    stream.write(body)
print("%(mark)s" + hashlib.sha256(body.encode()).hexdigest())
''' % {"manifest": MANIFEST_NAME, "mark": MANIFEST_MARK}


def manifest_command(out_dir: str, python: str = f"{POD_VENV}/bin/python") -> str:
    encoded = base64.b64encode(_MANIFEST_SCRIPT.encode()).decode()
    return f"echo {encoded} | base64 -d | {python} - {shlex.quote(out_dir)}"


# Runs on the pod at the end of a job (SP-4): one archive carrying the pod's own
# report, the result document, the wrapped inventory and exactly the files the
# result manifest declares. The controller reads the job back with one request
# and keeps its custody checks: the report carries the manifest digest the pod
# printed, and every file is still checked against the fetched inventory.
_RETURN_ARCHIVE_SCRIPT = r'''
import json, os, sys, tarfile

root = sys.argv[1]
out = os.path.join(root, "out")
archive = os.path.join(root, "%(archive)s")


def safe(value):
    if (not isinstance(value, str) or not value or os.path.isabs(value)
            or ".." in value.split("/") or value != os.path.normpath(value)):
        raise ValueError("unsafe path")
    return value


members = ["%(report)s", "result.json"]
try:
    with open(os.path.join(out, "%(manifest)s")) as stream:
        recorded = set(json.load(stream)["files"])
    with open(os.path.join(out, "manifest.json")) as stream:
        payload = json.load(stream)
    declared = []
    for output in payload["outputs"]:
        parent = safe(output.get("path"))
        children = output.get("entries")
        if children is None:
            declared.append(parent)
            continue
        declared.extend(parent + "/" + safe(child.get("path")) for child in children)
    if not recorded.issuperset(declared):
        raise ValueError("the result manifest names an unrecorded file")
    selected = {"manifest.json", "%(manifest)s", *declared}
    selected.update(name for name in recorded if name.split("/", 1)[0] == "logs")
    members.extend("out/" + name for name in sorted(selected))
except (OSError, ValueError, KeyError, TypeError):
    # A failed or unreadable run has no result manifest: ship every file it left.
    for dirpath, _dirs, names in os.walk(out):
        for name in names:
            path = os.path.join(dirpath, name)
            if not os.path.islink(path):
                members.append(os.path.relpath(path, root))
with tarfile.open(archive, "w") as payload:
    for name in members:
        path = os.path.join(root, name)
        if os.path.isfile(path) and not os.path.islink(path):
            payload.add(path, arcname=name)
''' % {"archive": RETURN_ARCHIVE_NAME, "report": REPORT_NAME, "manifest": MANIFEST_NAME}


def return_archive_command(remote_root: str) -> str:
    """The job's last step: build the one archive the controller reads back."""
    encoded = base64.b64encode(_RETURN_ARCHIVE_SCRIPT.encode()).decode()
    script = f"import base64;exec(base64.b64decode({encoded!r}))"
    return f"python3 -c {shlex.quote(script)} {shlex.quote(remote_root)}"


# Runs with the pod's existing Python; no pod-agent change or source re-pin.
# Cached blobs belong to one paid claim on container disk. A job always gets its
# own verified copy, so neither its writes nor its reset mutate the cache.
_INPUT_CACHE_SCRIPT = r"""
import hashlib, json, os, re, stat, sys, tempfile
from pathlib import Path

request = json.loads(sys.argv[1])
root, cache = Path(request["root"]), Path(request["cache"])
if request["mode"] not in ("reuse", "store") or root.is_symlink() or cache.is_symlink():
    raise ValueError("invalid input cache request")

def copy_checked(source, destination, row):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(source, flags), "rb") as source_file:
        info = os.fstat(source_file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != row["size"]:
            raise ValueError("input digest or size mismatch")
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if destination.parent.is_symlink():
            raise ValueError("input cache parent is not a directory")
        fd, temporary = tempfile.mkstemp(prefix=".input-", dir=destination.parent)
        try:
            digest, size = hashlib.sha256(), 0
            with os.fdopen(fd, "wb") as target:
                for block in iter(lambda: source_file.read(1024 * 1024), b""):
                    digest.update(block)
                    size += len(block)
                    target.write(block)
            if size != row["size"] or digest.hexdigest() != row["sha256"]:
                raise ValueError("input digest or size mismatch")
            os.replace(temporary, destination)
        finally:
            Path(temporary).unlink(missing_ok=True)

reused = []
for row in request["inputs"]:
    relative = Path(row["path"])
    if (relative.is_absolute() or ".." in relative.parts or relative.parts[:1] != ("in",)
            or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"])
            or type(row["size"]) is not int or row["size"] < 0):
        raise ValueError("invalid cached input identity")
    local, blob = root / relative, cache / row["sha256"]
    if request["mode"] == "reuse":
        try:
            copy_checked(blob, local, row)
        except (OSError, ValueError):
            continue  # Missing, nonregular or changed bytes take the upload path.
        reused.append(row["path"])
    else:
        copy_checked(local, blob, row)
if request["mode"] == "reuse":
    print(json.dumps(reused))
"""


def input_cache_command(mode: str, remote_root: str, cache_root: str,
                        inputs: Sequence[Mapping[str, Any]]) -> str:
    """One batched copy/verification command; content bytes never ride in it."""
    request = {"schema": "astrid.runpod.input-cache.v1", "mode": mode,
               "root": remote_root, "cache": cache_root, "inputs": list(inputs)}
    encoded = base64.b64encode(_INPUT_CACHE_SCRIPT.encode()).decode()
    script = f"import base64;exec(base64.b64decode({encoded!r}))"
    return f"python3 -c {shlex.quote(script)} {shlex.quote(json.dumps(request))}"


# ----------------------------------------------------------------------------
# One bounded job on one claimed pod (the render worker's parent-owned seam)
# ----------------------------------------------------------------------------


class JobCancelled(RemotePlacementError):
    """The caller's cancellation stopped a detached pod job."""


class JobDeadlineExceeded(RemotePlacementError):
    """A detached pod job ran past its bound and was stopped."""


class JobTerminationUnconfirmed(RemotePlacementError):
    """A detached pod job could not be proven stopped; only releasing the pod ends it."""


def ship_directory(ops: PodOps, local_root: Path, remote_root: str, *, scratch: Path) -> str:
    """Put one directory tree on the pod as one digest-checked archive, extracted under ``remote_root``.

    Returns the archive's sha256. Symlinks are refused: nothing outside the tree can ride along.
    """
    local_root = Path(local_root)
    scratch = Path(scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    archive = scratch / "ship.tar.gz"
    with tarfile.open(archive, "w:gz", compresslevel=1) as bundle:
        for path in sorted(local_root.rglob("*")):
            if path.is_symlink():
                raise RemotePlacementError(f"refusing to ship a symlink: {path.relative_to(local_root)}")
            bundle.add(path, arcname=path.relative_to(local_root).as_posix(), recursive=False,
                       filter=_root_owned)
    digest = sha256_file(archive)
    remote_archive = f"{remote_root}.tar.gz"
    ops.put(archive, remote_archive)
    code, stdout, stderr = ops.exec(
        f"mkdir -p {shlex.quote(remote_root)} && "
        f"printf '%s  %s\\n' {digest} {shlex.quote(remote_archive)} | sha256sum -c - >/dev/null && "
        f"tar -xzf {shlex.quote(remote_archive)} -C {shlex.quote(remote_root)} && "
        f"rm -f {shlex.quote(remote_archive)}", 600)
    if code != 0:
        raise DigestMismatch(f"shipped archive failed verification on the pod (exit {code}): "
                             f"{(stderr or stdout)[-400:]}")
    return digest


def fetch_file(ops: PodOps, remote: str, local: Path) -> str:
    """Get one pod file and prove the local copy equals the pod's own sha256; returns it."""
    local = Path(local)
    local.parent.mkdir(parents=True, exist_ok=True)
    code, stdout, stderr = ops.exec(f"sha256sum -- {shlex.quote(remote)}", 600)
    fields = stdout.split()
    if code != 0 or not fields or len(fields[0]) != 64:
        raise RemotePlacementError(f"pod file {remote!r} cannot be digested: {(stderr or stdout)[-400:]}")
    ops.get(remote, local)
    if not local.is_file() or local.is_symlink() or sha256_file(local) != fields[0]:
        local.unlink(missing_ok=True)
        raise DigestMismatch(f"fetched file {local.name!r} does not match the pod's digest")
    return fields[0]


def stop_detached_job(ops: PodOps, job_id: str) -> None:
    """Stop one detached job and confirm it ended; raise if the pod cannot prove it."""
    try:
        stopped = ops.job_cancel(job_id)
        state = stopped.get("state")
        if state not in ("exited", "cancelled"):
            state = ops.job_poll(job_id).get("state")
    except Exception as exc:  # noqa: BLE001 - the caller must see an unproven stop, never a clean one
        raise JobTerminationUnconfirmed(f"pod job {job_id} stop was not confirmed: {type(exc).__name__}") from exc
    if state not in ("exited", "cancelled"):
        raise JobTerminationUnconfirmed(f"pod job {job_id} is {state!r} after a stop request")


def run_detached_job(ops: PodOps, command: str, *, deadline_seconds: float,
                     cancelled: Callable[[], bool] | None = None, poll_seconds: float = 1.0,
                     clock: Callable[[], float] = time.monotonic,
                     sleep: Callable[[float], None] = time.sleep) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    """Start one detached job, wait for it, and own its termination.

    The parent decides when the job ends: a cancellation or an elapsed bound stops
    the job and confirms the stop before the matching exception leaves. Returns the
    start receipt and the final ``exited`` record.
    """
    if not math.isfinite(deadline_seconds) or deadline_seconds <= 0:
        raise RemotePlacementError("a pod job needs a positive finite deadline")
    started = ops.job_start(command)
    job_id = str(started["id"])
    deadline = clock() + deadline_seconds
    try:
        while True:
            record = ops.job_poll(job_id)
            state = record.get("state")
            if state == "exited":
                return started, record
            if state in ("missing", "cancelled"):
                raise RemotePlacementError(f"pod job {job_id} is {state}")
            if cancelled is not None and cancelled():
                raise JobCancelled(f"pod job {job_id} was cancelled")
            remaining = deadline - clock()
            if remaining <= 0:
                raise JobDeadlineExceeded(f"pod job {job_id} exceeded its {deadline_seconds:g}s bound")
            sleep(min(poll_seconds, remaining))
    except BaseException:
        stop_detached_job(ops, job_id)
        raise


@dataclass
class RemoteRun:
    """Mutable bookkeeping for one wrapper run."""

    run_id: str
    remote_root: str
    local_out: Path
    claim: Claim | None = None
    job_id: str | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    released: bool = False
    installation: RunPodInstallation | None = None
    checkpoint: Callable[[Mapping[str, Any]], None] | None = None
    installed: Mapping[str, Any] | None = None
    install_unverified: str | None = None
    attestation_scope: Mapping[str, Any] | None = None
    # The pinned network volume ({"mount_path", "size_gb"}); None means no volume for this run.
    volume: Mapping[str, Any] | None = None

    @property
    def remote_in(self) -> str:
        return f"{self.remote_root}/in"

    @property
    def remote_out(self) -> str:
        return f"{self.remote_root}/out"

    def note(self, step: str, status: str, **detail: Any) -> None:
        self.steps.append({"step": step, "status": status, "at": time.time(), **detail})


# ----------------------------------------------------------------------------
# The wrapper
# ----------------------------------------------------------------------------


class RemotePlacement:
    def __init__(
        self,
        provider: PodProvider,
        *,
        limits: Limits | None = None,
        source_root: Path | None = None,
        leave_running: bool = False,
        pod_id: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.provider = provider
        self.limits = limits or Limits()
        self.source_root = source_root
        self.leave_running = leave_running
        self.pod_id = pod_id
        self._clock = clock
        self._sleep = sleep
        self._claims_made = 0
        self._deadline_at: float | None = None
        self._preparation_seconds: float | None = None
        self._execution_seconds: float | None = None

    # -- public ------------------------------------------------------------

    def begin_claimed(self, claim: Claim, *, out: Path, deadline_seconds: float) -> RemoteRun:
        """Bookkeeping for commands on an exact existing claim, under one preparation bound."""
        if not math.isfinite(deadline_seconds) or deadline_seconds <= 0:
            raise RemotePlacementError("prepared claim has no remaining paid lifetime")
        self._deadline_at = self._clock() + deadline_seconds
        self._preparation_seconds = deadline_seconds
        self._execution_seconds = None
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
        run_id = uuid.uuid4().hex
        return RemoteRun(run_id, f"{RUNS_ROOT}/{run_id}", out, claim=claim)

    def prepare_claimed(self, claim: Claim, *, out: Path, deadline_seconds: float,
                        installation: RunPodInstallation | None = None,
                        checkpoint: Callable[[Mapping[str, Any]], None] | None = None,
                        reuse_snapshot: Mapping[str, Any] | None = None,
                        requirements_sha256: str | None = None,
                        volume: Mapping[str, Any] | None = None,
                        now: float | None = None) -> RemoteRun:
        """Bootstrap/install an exact existing claim for ordinary prepared work.

        Claim/admission/release stay with their existing journal and Runtime
        owners. This method never claims a pod or invokes the H3 transform.
        The install is model-free; models arrive through align on the pod, row by row.
        """
        if not math.isfinite(deadline_seconds) or deadline_seconds <= 0:
            raise RemotePlacementError("prepared claim has no remaining paid lifetime")
        handle = getattr(claim, "handle", None)
        if self.provider is not None and not (isinstance(handle, Mapping) and handle.get("operation_id")):
            # One liveness call per job on a provider-claimed pod: the provider
            # GET is the only REST call preparation makes, and a dead pod
            # refuses here, before the watchdog or any bootstrap work is sent
            # to it. Journal-attested claims (handle custody from
            # connect_claimed_for_preparation) already carry their attested
            # identity from acquisition, so they make no provider call here.
            if getattr(claim, "pod_id", None) is None or not self.provider.pod_exists(claim.pod_id):
                raise RemotePlacementError("claimed pod is not live at the provider")
        self._deadline_at = self._clock() + deadline_seconds
        self._preparation_seconds = deadline_seconds
        self._execution_seconds = None
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
        run_id = uuid.uuid4().hex
        if (installation is None) != (checkpoint is None):
            raise RemotePlacementError("retained installation requires its lease checkpoint")
        state = RemoteRun(run_id, f"{RUNS_ROOT}/{run_id}", out, claim=claim,
                          installation=installation, checkpoint=checkpoint, volume=volume)
        if requirements_sha256 is not None and (claim.handle or {}).get("operation_id"):
            state.attestation_scope = {"lease": claim.handle["operation_id"], "pod_id": claim.pod_id,
                                       "requirements_sha256": requirements_sha256}
        try:
            from .pod_watchdog import IDENTITY_LOG_PATH, IDENTITY_MARK, write_deadline
            saved = (claim.handle or {}).get("self_stop")
            current_time = time.time() if now is None else now
            deadline = saved["deadline"] if saved else current_time + deadline_seconds
            write_deadline(claim.ops, deadline, saved["generation"] if saved else 1)
            # The pod also stops itself (Plan 133 M6), at the same deadline as
            # its watchdog. This timer needs no host and no API key, so it holds
            # when the client is gone; a pod that cannot arm it is refused here
            # and released by the caller.
            self._exec_ok(state, self_termination_command(deadline - current_time), "pod self-termination arming",
                         timeout=10)
            # Keep the first-start report before bootstrap/install can fail or
            # later engine-log slices exclude the watchdog's earlier line.
            code, report, _ = self._exec(
                state, f"grep '^{IDENTITY_MARK}' {shlex.quote(str(IDENTITY_LOG_PATH))} | tail -n 1", timeout=10)
            if code == 0 and report.startswith(IDENTITY_MARK):
                log = out / "logs" / "engine.log"
                log.parent.mkdir(parents=True, exist_ok=True)
                log.write_text(report, encoding="utf-8")
            if reuse_snapshot is not None:
                assert self.source_root is not None
                marker = f"{BOOTSTRAP_ROOT}/{source_digest(self.source_root)}/ok"
                code, _, _ = self._exec(state, f"test -f {shlex.quote(marker)}", timeout=60)
                verified = (code == 0 and (
                    self._attested_installed(state, reuse_snapshot, claim=True)
                    or self._canonical_installed(state)))
                if not verified or state.installed != reuse_snapshot:
                    raise RemotePlacementError("retained installed snapshot changed; exact lease requires cleanup")
                state.note("bootstrap", "skipped")
                state.note("install", "skipped")
            else:
                self._bootstrap(state)
                self._install(state)
                if state.installed is not None:
                    self._attested_installed(state, state.installed, claim=True, cold=True)
            self._check_deadline("prepared install")
        except BaseException:
            if state.job_id is not None:
                try:
                    stopped = claim.ops.job_cancel(state.job_id)
                    if checkpoint is not None and stopped.get("id") == state.job_id and stopped.get("state") in {"exited", "cancelled"}:
                        checkpoint({"id": state.job_id, "state": stopped["state"]})
                except Exception:
                    pass
            raise
        return state


    def begin_execution(self, *, deadline_seconds: float) -> None:
        """Leave preparation once; retries must retain this execution bound."""
        if self._preparation_seconds is None:
            raise RemotePlacementError("execution deadline is already established")
        self._check_deadline("execution handoff")
        if not math.isfinite(deadline_seconds) or deadline_seconds <= 0:
            raise RemotePlacementError("prepared claim has no remaining paid lifetime")
        self._deadline_at = self._clock() + deadline_seconds
        self._preparation_seconds = None
        self._execution_seconds = deadline_seconds

    # -- preflight ---------------------------------------------------------


    # -- deadline ----------------------------------------------------------

    def _check_deadline(self, step: str) -> None:
        if self._deadline_at is None:
            return
        now = self._clock()
        if self._preparation_seconds is not None:
            # The pod-side install derives its --deadline from this one bound,
            # so reaching it is the preparation deadline, not a job failure.
            if now >= self._deadline_at:
                raise PreparationDeadlineExceeded(
                    f"preparation deadline of {self._preparation_seconds:g}s exceeded during {step}"
                )
        elif self._execution_seconds is not None and now >= self._deadline_at:
            raise RemotePlacementError(
                f"execution deadline of {self._execution_seconds:g}s exceeded during {step}"
            )
        elif now > self._deadline_at:
            raise RemotePlacementError(
                f"deadline of {self.limits.deadline_seconds}s exceeded during {step}"
            )

    def _remaining(self) -> float:
        assert self._deadline_at is not None
        return max(1.0, self._deadline_at - self._clock())

    # -- step 1 ------------------------------------------------------------


    # -- remote command helper ----------------------------------------------

    def _exec(self, state: RemoteRun, command: str, *, timeout: float = 600) -> tuple[int, str, str]:
        self._check_deadline("exec")
        assert state.claim is not None
        return state.claim.ops.exec(command, min(timeout, self._remaining()))

    def _exec_ok(self, state: RemoteRun, command: str, what: str, *, timeout: float = 600) -> str:
        code, stdout, stderr = self._exec(state, command, timeout=timeout)
        if code != 0:
            raise RemotePlacementError(f"{what} failed (exit {code}): {(stderr or stdout)[-800:]}")
        return stdout

    def _run_job(self, state: RemoteRun, command: str, what: str) -> str:
        """Step 5 mechanism: detached job, then poll the durable status."""
        from astrid.core._shared.log_redaction import redact_log

        assert state.claim is not None
        ops = state.claim.ops
        self._check_deadline(what)
        if state.checkpoint is not None:
            # Lifecycle accepts the caller's exact detached identity. Flush it
            # before launch; a lost ACK must never invent or retry another job.
            state.job_id = uuid.uuid4().hex
            state.checkpoint({"id": state.job_id, "state": "starting"})
            started = ops.job_start(command, job_id=state.job_id)
            if started.get("id") != state.job_id:
                raise RemotePlacementError("detached job differs from persisted preparation custody")
            state.checkpoint({"id": state.job_id, "state": "running"})
        else:
            started = ops.job_start(command)
        job_id = str(started["id"])
        state.job_id = job_id
        delay = min(1.0, self.limits.poll_seconds)
        while True:
            self._check_deadline(what)
            record = ops.job_poll(job_id)
            if record.get("state") == "exited":
                break
            if record.get("state") in ("missing", "cancelled"):
                raise RemotePlacementError(f"{what} job {job_id} is {record.get('state')}")
            self._check_deadline(what)
            remaining = max(0.0, self._deadline_at - self._clock()) if self._deadline_at is not None else delay
            self._sleep(min(delay, remaining))
            delay = min(delay * 1.5, self.limits.poll_seconds)
        state.job_id = None
        if state.checkpoint is not None:
            state.checkpoint({"id": job_id, "state": "exited"})
        directory = str(started.get("dir") or "")
        stdout = stderr = ""
        if directory:
            _c, stdout, _e = ops.exec(f"cat {shlex.quote(directory)}/stdout", 120)
            _c, stderr, _e = ops.exec(f"tail -c 4000 {shlex.quote(directory)}/stderr", 120)
        exit_code = record.get("exit_code")
        if exit_code != 0 or (what == "pod reset" and type(exit_code) is not int):
            self._check_deadline(what)
            log_paths: list[Path] = []
            safe_what = re.sub(r"[^a-z0-9._-]+", "-", what.lower()).strip("-") or "job"
            try:
                from astrid.core._shared import run_logs

                log_root = state.local_out / ".job-logs"
                log_root.mkdir(parents=True, exist_ok=True)
                staged: list[tuple[str, str, Path]] = []
                declared_names: set[str] = set()
                transfer_error: str | None = None
                if directory:
                    for stream_name, role in (("stdout", "stdout"), ("stderr", "stderr")):
                        source = f"{directory}/{stream_name}"
                        destination = log_root / f"{safe_what}.{stream_name}"
                        try:
                            ops.get(source, destination)
                        except Exception as exc:  # noqa: BLE001 - collect the remaining logs
                            transfer_error = transfer_error or type(exc).__name__
                            destination.unlink(missing_ok=True)
                        run_logs.declare(
                            log_root,
                            run_logs.LogDecl(
                                name=f"{safe_what}-{stream_name}",
                                role=role,
                                path=str(destination.resolve()),
                            ),
                        )
                        declared_names.add(f"{safe_what}-{stream_name}")
                        staged.append((stream_name, role, destination))
                if what == "engine install":
                    from astrid.core.generation.engine_custody import engine_log_path

                    installation = state.installation
                    root = installation.root if installation is not None else ENGINE_ROOT
                    engine = installation.engine if installation is not None else ENGINE_ID
                    registry = f"{root}/runtime/out/sessions/{engine}"
                    sources = (
                        ("engine-log", engine_log_path(root, engine)),
                        ("supervisor-log", f"{registry}/daemon.log"),
                        ("session-marker", f"{root}/.astrid-engine/session/session.json"),
                        ("registry-config", f"{registry}/config.json"),
                    )
                    program = (
                        "import sys; from pathlib import Path; "
                        "from astrid.core._shared.log_redaction import redact_log; "
                        "p=Path(sys.argv[1]); q=Path(sys.argv[2]); "
                        "q.write_text(redact_log(p.read_text(encoding='utf-8', errors='replace')), encoding='utf-8')"
                    )
                    for label, source in sources:
                        destination = log_root / f"engine.install.{label}.log"
                        remote_safe = f"/tmp/astrid-{uuid.uuid4().hex}-{label}.redacted"
                        destination.unlink(missing_ok=True)
                        try:
                            code, _, _ = ops.exec(
                                f"{POD_VENV}/bin/python -c {shlex.quote(program)} "
                                f"{shlex.quote(source)} {shlex.quote(remote_safe)}", 120)
                            if code == 0:
                                ops.get(remote_safe, destination)
                        except Exception as exc:  # noqa: BLE001 - collect the remaining logs
                            transfer_error = transfer_error or type(exc).__name__
                            destination.unlink(missing_ok=True)
                        finally:
                            try:
                                ops.exec(f"rm -f {shlex.quote(remote_safe)}", 120)
                            except Exception:  # noqa: BLE001 - preserve the job failure
                                pass
                        run_logs.declare(log_root, run_logs.LogDecl(
                            name=f"engine.install.{label}", role="install", path=str(destination.resolve())))
                        declared_names.add(f"engine.install.{label}")
                rows = run_logs.collect(log_root)
                by_name = {row.get("name"): row for row in rows}
                for stream_name, _role, _source in staged:
                    row = by_name.get(f"{safe_what}-{stream_name}")
                    if not row or row.get("missing"):
                        continue
                    collected = log_root / "logs" / row["file"]
                    final = state.local_out / "logs" / f"{safe_what}.{stream_name}"
                    final.parent.mkdir(parents=True, exist_ok=True)
                    collected.replace(final)
                    row["file"] = final.name
                    log_paths.append(final)
                if what == "engine install":
                    final_logs = state.local_out / "logs"
                    final_logs.mkdir(parents=True, exist_ok=True)
                    for row in rows:
                        if row.get("name", "").startswith("engine.install.") and not row.get("missing"):
                            (log_root / "logs" / row["file"]).replace(final_logs / row["file"])
                    names = {row.get("name") for row in rows}
                    existing = [row for row in run_logs.read_index(state.local_out) if row.get("name") not in names]
                    (final_logs / "index.json").write_text(json.dumps(
                        {"schema": "run-logs.collected.v1", "logs": existing + rows}, sort_keys=True) + "\n")
                # Earlier steps can share the index; count only this step's declarations.
                if not log_paths and all(row.get("missing") for row in rows
                                         if row.get("name") in declared_names):
                    state.note("logs", "unavailable", error=transfer_error or "missing")
                else:
                    state.note("logs", "kept", what=what, files=[str(path) for path in log_paths])
            except Exception as exc:  # noqa: BLE001 - logs must never mask the job failure
                state.note("logs", "unavailable", error=type(exc).__name__)
            if what == "pod reset":
                from .pod_reset import reset_failure_reason
                safe_code = exit_code if type(exit_code) is int and 0 <= exit_code <= 255 else "unknown"
                safe_job = job_id if re.fullmatch(r"[0-9a-f]{32}", job_id) else "unknown"
                raise RemotePlacementError(
                    f"pod reset job {safe_job} exited {safe_code}: reset reason: {reset_failure_reason(stdout)}"
                    + (f" (full logs: {state.local_out / 'logs' / f'{safe_what}.stderr'})" if log_paths else "")
                )
            raise RemotePlacementError(
                f"{what} job {job_id} exited {exit_code}: {redact_log(stderr)[-800:]}"
                + (f" (full logs: {state.local_out / 'logs' / f'{safe_what}.stderr'})" if log_paths else "")
            )
        return redact_log(stdout) if what == "engine install" else stdout

    # -- step 2 ------------------------------------------------------------

    def _bootstrap_reuse(self, state: RemoteRun) -> BootstrapReuse | None:
        """The pinned volume's record for this job's recipe and lock digests, or None.

        None means "no pinned volume", and the bootstrap installs unconditionally, exactly
        as it does today. A record whose digests differ is a different directory, so a
        changed recipe or lock reads as no record at all.
        """
        volume = state.volume
        mount = volume.get("mount_path") if isinstance(volume, Mapping) else None
        if not isinstance(mount, str) or not mount.startswith("/"):
            return None
        installation = state.installation
        engine = installation.engine if installation is not None else ENGINE_ID
        platform = installation.platform if installation is not None else RunPodInstallation.platform
        key = bootstrap_reuse_key(engine, platform, self.source_root)
        return BootstrapReuse(key, f"{mount.rstrip('/')}/{BOOTSTRAP_VOLUME_DIRNAME}")

    def _reuse_bootstrap_environment(self, state: RemoteRun, reuse: BootstrapReuse) -> bool:
        """Restore the volume's environment onto the container disk, in one operation.

        False (no record, or an unreadable archive) leaves today's install to run unchanged;
        the caller still ships its sources and runs the bootstrap script, so a stale or
        damaged record can only cost the restore, never the environment.
        """
        command = f"test -f {shlex.quote(reuse.marker)} && tar -xzf {shlex.quote(reuse.archive)} -C /"
        code, _out, _err = self._exec(state, command, timeout=BOOTSTRAP_RESTORE_SECONDS)
        return code == 0

    def _bootstrap(self, state: RemoteRun) -> None:
        if self.source_root is None:
            # No archives to ship: the pod must already be bootstrapped.
            code, out, _ = self._exec(
                state, f"ls {BOOTSTRAP_ROOT}/*/ok 2>/dev/null | head -n 1", timeout=60
            )
            if not out.strip():
                raise PlacementReasonError(
                    "pod is not bootstrapped and no source archives were provided",
                    reason=Reason(stage="boot", step="bootstrap", gate="provider", code="provider_malformed"),
                )
            state.note("bootstrap", "skipped", reason="marker present")
            return
        digest = source_digest(self.source_root)
        marker = f"{BOOTSTRAP_ROOT}/{digest}/ok"
        code, _o, _e = self._exec(state, f"test -f {shlex.quote(marker)}", timeout=60)
        if code == 0:
            state.note("bootstrap", "skipped", digest=digest)
            return
        assert state.claim is not None
        work = f"{BOOTSTRAP_ROOT}/upload-{digest}"
        reuse = self._bootstrap_reuse(state)
        reused = reuse is not None and self._reuse_bootstrap_environment(state, reuse)
        archive = state.local_out / "bootstrap-sources.tar.gz"
        _build_source_archive(self.source_root, archive)
        script = state.local_out / "pod_bootstrap.sh"
        script.write_text(POD_BOOTSTRAP_SCRIPT, encoding="utf-8")
        try:
            self._exec_ok(state, f"mkdir -p {shlex.quote(work)}", "bootstrap directory")
            state.claim.ops.put(archive, f"{work}/sources.tar.gz")
            state.claim.ops.put(script, f"{work}/pod_bootstrap.sh")
        finally:
            archive.unlink(missing_ok=True)
            script.unlink(missing_ok=True)
        # The script publishes this environment to the volume itself, so the record is
        # written by the run that built it and never by a controller guessing at contents.
        publish = "" if reuse is None else (
            f"export ASTRID_BOOTSTRAP_VOLUME_ROOT={shlex.quote(reuse.root)} "
            f"ASTRID_BOOTSTRAP_KEY={shlex.quote(reuse.key)}; ")
        command = (
            f"set -eu; {publish}cd {shlex.quote(work)}; tar -xzf sources.tar.gz -C . ; "
            "bash pod_bootstrap.sh"
        )
        self._run_job(state, command, "bootstrap")
        code, _o, _e = self._exec(state, f"test -f {shlex.quote(marker)}", timeout=60)
        if code != 0:
            raise PlacementReasonError(
                "bootstrap finished without its marker",
                reason=Reason(stage="boot", step="bootstrap", gate="provider", code="provider_malformed"),
            )
        state.note("bootstrap", "reused" if reused else "done", digest=digest,
                   key=reuse.key if reuse is not None else None)

    # -- step 3 ------------------------------------------------------------

    def _engine_installed_healthy(self, state: RemoteRun) -> bool:
        if state.installation is not None:
            return self._canonical_installed(state)
        command = (
            f"{POD_VENV}/bin/astrid engines status {ENGINE_ID} --placement local "
            f"--root {shlex.quote(ENGINE_ROOT)}"
        )
        code, stdout, _err = self._exec(state, command, timeout=120)
        state.install_unverified = None
        if code != 0:
            state.install_unverified = _safe_label(f"status_exit_{code}")
            return False
        try:
            receipt = json.loads(stdout.strip().splitlines()[-1]) if stdout.strip() else None
        except json.JSONDecodeError:
            return False
        if not isinstance(receipt, Mapping) or receipt.get("status") != "installed":
            return False
        health = receipt.get("health")
        return isinstance(health, Mapping) and health.get("status") == "healthy"

    def _install(self, state: RemoteRun) -> None:
        self._restore_engine_snapshot(state)
        if self._engine_installed_healthy(state):
            state.note("install", "skipped")
            self._start_snapshot_publish(state)
            return
        installation = state.installation
        models = (f" --models-root {shlex.quote(installation.models_root)}"
                   if installation is not None and installation.models_root is not None else "")
        command = (
            f"{POD_VENV}/bin/astrid engines install {installation.engine} "
            f"--platform {installation.platform} --placement local --root {shlex.quote(installation.root)}{models} "
            f"--deadline {min(INSTALL_DEADLINE_SECONDS, self._remaining())}"
        ) if installation is not None else (
            f"{POD_VENV}/bin/astrid engines install {ENGINE_ID} --placement local "
            f"--root {shlex.quote(ENGINE_ROOT)} --deadline {INSTALL_DEADLINE_SECONDS}"
        )
        self._run_job(state, command, "engine install")
        if not self._engine_installed_healthy(state):
            reason = getattr(state, "install_unverified", None) or "unclassified"
            raise PlacementReasonError(
                f"engine install finished but status is not installed and healthy (reason: {reason})",
                reason=installation_reason(reason))
        state.note("install", "done")
        self._start_snapshot_publish(state)

    # -- engine environment snapshot (never on the failure path) -----------

    def _snapshot_command(self, state: RemoteRun, action: str) -> str | None:
        """The fixed module command, or None when no pinned volume serves the canonical root."""
        volume, installation = state.volume, state.installation
        mount = volume.get("mount_path") if isinstance(volume, Mapping) else None
        if (not isinstance(mount, str) or not mount.startswith("/")
                or installation is not None and installation.root != ENGINE_ROOT):
            return None
        engine = installation.engine if installation is not None else ENGINE_ID
        platform = installation.platform if installation is not None else RunPodInstallation.platform
        return (f"{POD_VENV}/bin/python -I -m astrid.packs.runpod.engine_snapshot {action} "
                f"--root {shlex.quote(ENGINE_ROOT)} "
                f"--cache {shlex.quote(f'{mount}/astrid/engine-envs/{engine}')} "
                f"--engine {shlex.quote(engine)} --platform {shlex.quote(platform)}")

    @staticmethod
    def _snapshot_result(stdout: str) -> dict[str, Any] | None:
        lines = [line for line in (stdout or "").splitlines() if line.startswith(SNAPSHOT_MARK)]
        try:
            result = json.loads(lines[-1][len(SNAPSHOT_MARK):]) if lines else None
        except ValueError:
            return None
        if not isinstance(result, dict) or not isinstance(result.get("action"), str):
            return None
        durations = result.get("durations")
        result["durations"] = ({_safe_label(k): float(v) for k, v in durations.items()
                                if type(v) in (int, float) and math.isfinite(v)}
                               if isinstance(durations, Mapping) else {})
        return result

    def _restore_engine_snapshot(self, state: RemoteRun) -> None:
        """Restore the volume's environment snapshot onto an empty container-disk root.

        Advisory only: every failure is noted as skipped and today's install runs unchanged.
        """
        command = self._snapshot_command(state, "restore")
        if command is None:
            return
        try:
            for relative, reason in ((".astrid-engine/install.json", "receipt_present"),
                                     ("runtime", "runtime_present")):
                code, _o, _e = self._exec(state, f"test -e {shlex.quote(f'{ENGINE_ROOT}/{relative}')}",
                                          timeout=30)
                if code == 0:
                    state.note("engine_snapshot_restore", "skipped", reason=reason)
                    return
            bound = int(min(SNAPSHOT_RESTORE_SECONDS, self._remaining()))
            code, stdout, _e = self._exec(state, f"{command} --deadline {bound}", timeout=bound + 30)
        except Exception:  # noqa: BLE001 - restore is advisory; the install below decides
            state.note("engine_snapshot_restore", "skipped", reason="restore_failed")
            return
        result = self._snapshot_result(stdout) if code == 0 else None
        if result is None:
            state.note("engine_snapshot_restore", "skipped",
                       reason="restore_exit_nonzero" if code != 0 else "restore_output_unparsable")
            return
        state.note("engine_snapshot_restore", _safe_label(result["action"]),
                   reason=_safe_label(result.get("reason", "none")), durations=result["durations"])

    def _start_snapshot_publish(self, state: RemoteRun) -> None:
        """Start publish, then report, detached on the pod; the module dedupes an existing snapshot.

        Nothing waits on it: release never touches the snapshot. A pod stopped mid-publish leaves
        a partial with no manifest, which restore never sees and a later report cleans up.
        """
        command = self._snapshot_command(state, "publish")
        report = self._snapshot_command(state, "report")
        if command is None or report is None:
            return
        size, mount = (state.volume or {}).get("size_gb"), (state.volume or {}).get("mount_path")
        if type(size) is int and size > 0:
            command += f" --mount {shlex.quote(mount)} --volume-size-gb {size}"
        chain = f"{command}; {report} --deadline {SNAPSHOT_REPORT_SECONDS}"
        launch = (f"mkdir -p {shlex.quote(BOOTSTRAP_ROOT)} && "
                  f"nohup setsid sh -c {shlex.quote(chain)} > {shlex.quote(SNAPSHOT_PUBLISH_LOG)} 2>&1 "
                  f"< /dev/null & echo $! > {shlex.quote(SNAPSHOT_PUBLISH_PID)}; "
                  f"cat {shlex.quote(SNAPSHOT_PUBLISH_PID)}")
        try:
            code, stdout, _e = self._exec(state, launch, timeout=30)
            pid = int(stdout.strip().splitlines()[-1]) if code == 0 and stdout.strip() else 0
        except Exception:  # noqa: BLE001 - publish is off the critical path
            pid = 0
        if pid <= 0:
            state.note("engine_snapshot_publish", "skipped", reason="publish_start_failed")
            return
        state.note("engine_snapshot_publish", "started", pid=pid)

    def _attested_installed(self, state: RemoteRun, expected: Mapping[str, Any], *,
                            claim: bool = False, cold: bool = False,
                            verification_seconds: float | None = None) -> bool:
        """D2 comparison on the pod; an unavailable/void stamp uses canonical status."""
        from . import attestation

        if state.attestation_scope is None or state.installation is None:
            return False
        remaining = min(30, self._remaining() if verification_seconds is None else verification_seconds)
        if remaining <= 0:
            return False
        request = {"root": state.installation.root, "seconds": remaining,
                   "scope": dict(state.attestation_scope), "installed": dict(expected),
                   "claim": claim, "cold": cold}
        command = (f"{POD_VENV}/bin/python -m astrid.packs.runpod.attestation observe "
                   + shlex.quote(json.dumps(request, sort_keys=True)))
        assert state.claim is not None
        if verification_seconds is None:
            code, output, _ = self._exec(state, command, timeout=remaining)
        else:
            code, output, _ = state.claim.ops.exec(command, remaining)
        try:
            value = json.loads(output) if len(output) <= 1024 * 1024 else {}
            if (value.get("schema") != attestation.SCHEMA or type(value.get("valid")) is not bool
                    or value.get("reason") not in attestation.REASONS):
                return False
            state.note("attestation", "check" if value["valid"] else "full", reason=value["reason"])
            actual = value.get("installed")
            if (code != 0 or not value["valid"] or not isinstance(actual, dict)
                    or {**expected, "receipt_sha256": actual.get("receipt_sha256")} != actual
                    or re.fullmatch(r"sha256:[0-9a-f]{64}", actual.get("receipt_sha256", "")) is None):
                return False
            state.installed = actual
            state.install_unverified = None
            return True
        except (ValueError, TypeError, AttributeError):
            return False

    def _canonical_installed(self, state: RemoteRun, *, verification_seconds: float | None = None) -> bool:
        from astrid.core.generation import engine_recipe, engine_runner

        installation = state.installation
        assert installation is not None
        remaining = min(120, self._remaining() if verification_seconds is None else verification_seconds)
        verification_deadline = time.monotonic() + remaining
        if verification_seconds is not None:
            assert state.claim is not None
            transport_deadline = getattr(state.claim.ops, "deadline", None)
            if transport_deadline is not None:
                verification_deadline = min(verification_deadline, transport_deadline)
            remaining = max(0, verification_deadline - time.monotonic())
        state.install_unverified = None
        if remaining <= 0:
            state.install_unverified = "status_deadline_exhausted"
            return False
        command = (f"{POD_VENV}/bin/astrid engines status {installation.engine} "
                   f"--platform {installation.platform} --placement local "
                   f"--root {shlex.quote(installation.root)} --deadline {remaining}")
        # Checkpoint verification is read-only and bounded by the original paid
        # lease, independently of the execution timer that the job may exhaust.
        if verification_seconds is None:
            code, stdout, _ = self._exec(state, command, timeout=120)
        else:
            assert state.claim is not None
            code, stdout, _ = state.claim.ops.exec(command, remaining)
        if code != 0 or stdout.strip() in {"", "null"}:
            state.install_unverified = (_safe_label(f"status_exit_{code}") if code != 0
                                        else "status_no_receipt")
            return False
        raw = json.loads(stdout)
        if raw.get("status") != "installed":
            # engine_status returns only fixed vocabulary here (status, error_code,
            # failed_step_id); re-validate so nothing else reaches a journal.
            state.install_unverified = ";".join(
                f"{key}={_safe_label(raw.get(key))}" for key in ("status", "error_code", "failed_step_id"))
            return False
        # Status re-verifies the actual source/model/environment/start/health
        # through the canonical runner. Parse with that same receipt boundary.
        recipe = engine_recipe.load_recipe(installation.engine, installation.platform)
        plan = engine_runner.plan_install(recipe, root=installation.root, placement="local")
        live = engine_runner._parse_receipt(raw, plan)
        plan = engine_runner.plan_from_receipt(
            recipe, live,
            root=installation.root, placement="local")
        engine_runner.require_current_receipt(live, plan, recipe)
        assert state.claim is not None
        receipt = installation.root + "/.astrid-engine/install.json"
        if verification_seconds is None:
            path = state.local_out / "installed.json"
            try:
                state.claim.ops.get(receipt, path)
                if path.is_symlink() or path.stat().st_size > 1024 * 1024:
                    raise RemotePlacementError("invalid canonical installation receipt file")
                data = path.read_bytes()
            finally:
                path.unlink(missing_ok=True)
        else:
            # Status and this fixed-file read share one verification window.
            # Failure callers also bound transport and reset by that deadline.
            # Do not stream an unbounded pod file into a controller journal.
            script = ("import base64,os,stat,sys;"
                      "fd=os.open(sys.argv[1],os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK);"
                      "s=os.fstat(fd);"
                      "(stat.S_ISREG(s.st_mode) and s.st_size<=1048576) or sys.exit(2);"
                      "data=os.read(fd,1048577);"
                      "len(data)<=1048576 or sys.exit(2);"
                      "print(base64.b64encode(data).decode())")
            remaining = max(0, verification_deadline - time.monotonic())
            if remaining <= 0:
                state.install_unverified = "status_deadline_exhausted"
                return False
            code, output, _ = state.claim.ops.exec(
                f"{POD_VENV}/bin/python -c {shlex.quote(script)} {shlex.quote(receipt)}", remaining)
            if code != 0 or len(output) > 1400000:
                state.install_unverified = "receipt_read_failed"
                return False
            try:
                data = base64.b64decode(output.strip(), validate=True)
            except (ValueError, binascii.Error):
                state.install_unverified = "receipt_read_failed"
                return False
            if len(data) > 1024 * 1024:
                state.install_unverified = "receipt_read_failed"
                return False
        saved = engine_runner._parse_receipt(json.loads(data), plan)
        plan = engine_runner.plan_from_receipt(
            recipe, saved,
            root=installation.root, placement="local")
        engine_runner.require_current_receipt(saved, plan, recipe)
        if (saved.status != "installed" or live.receipt_id != saved.receipt_id
                or live.source_commits != saved.source_commits
                or live.requirements_locks != saved.requirements_locks
                or live.health.object_info_sha256 != saved.health.object_info_sha256):
            state.install_unverified = "installation_receipt_changed"
            raise checkpoint_refusal(InstallationReceiptChanged("live installation differs from its canonical receipt"),
                                     state.install_unverified)
        if verification_seconds is not None and time.monotonic() >= verification_deadline:
            state.install_unverified = "status_deadline_exhausted"
            return False
        state.installed = {
            "schema": "astrid.runpod.installed-snapshot.v1", "engine": installation.engine,
            "platform": installation.platform, "root": installation.root,
            "compatibility": dict(installation.compatibility), "receipt_id": saved.receipt_id,
            "receipt_sha256": "sha256:" + hashlib.sha256(data).hexdigest(),
        }
        return True

    # -- step 4 ------------------------------------------------------------

    def reuse_inputs(self, state: RemoteRun, remote_root: str, cache_root: str,
                     inputs: Sequence[Mapping[str, Any]]) -> set[str]:
        """Stage only digest-verified hits at this job's private input paths."""
        code, stdout, _ = self._exec(
            state, input_cache_command("reuse", remote_root, cache_root, inputs), timeout=60)
        if code != 0:
            raise RemotePlacementError("input cache probe failed")
        try:
            reused = json.loads(stdout)
        except ValueError as exc:
            raise RemotePlacementError("invalid input cache response") from exc
        expected = {row["path"] for row in inputs}
        if (not isinstance(reused, list) or any(not isinstance(name, str) or name not in expected
                                               for name in reused)
                or len(set(reused)) != len(reused)):
            raise RemotePlacementError("invalid input cache response")
        return set(reused)

    def _put_checked(self, state: RemoteRun, local: Path, remote: str) -> None:
        """The pod agent verifies the upload digest before publishing the file."""
        assert state.claim is not None
        self._check_deadline("upload")
        state.claim.ops.put(local, remote)
        self._check_deadline("upload")


    # -- step 5 ------------------------------------------------------------



    # -- step 6 ------------------------------------------------------------





    # -- step 7 ------------------------------------------------------------




# ----------------------------------------------------------------------------
# Default provider: the existing claim script, release helper and HTTPS transport
# ----------------------------------------------------------------------------


class _OutstandingObserver:
    """A surviving local caller and pipe reader; release waits for both to die."""

    def __init__(self, process: Any, reader: threading.Thread | None,
                 watchdog: threading.Thread | None, recv: Any, send: Any) -> None:
        self.process, self.reader, self.watchdog = process, reader, watchdog
        self.recv, self.send = recv, send

    def is_alive(self) -> bool:
        return (self.process.is_alive()
                or self.reader is not None and self.reader.is_alive()
                or self.watchdog is not None and self.watchdog.is_alive())

    def join(self, timeout: float = 0) -> None:
        end = time.monotonic() + timeout
        if self.process.is_alive():
            self.process.join(timeout=max(0, end - time.monotonic()))
        for thread in (self.reader, self.watchdog):
            if thread is not None and thread.is_alive():
                thread.join(timeout=max(0, end - time.monotonic()))

    def close(self) -> None:
        if self.is_alive():
            raise BoundedObserverUnreaped("bounded pod observer still lives")
        self.process.close()
        self.recv.close()
        self.send.close()


class _HttpsOps:
    def __init__(self, pod_id: str, token: str, *, deadline: float | None = None,
                 base_url: str | None = None, abort_event: threading.Event | None = None,
                 cancelled: Callable[[], bool] | None = None) -> None:
        self.pod_id, self.token, self.deadline, self.base_url = pod_id, token, deadline, base_url
        self.abort_event = abort_event
        self.cancelled = cancelled
        #: The job's one meter (``phase_timing.PhaseTiming``); every pod operation counts here.
        self.meter: Any = None

    def _count(self, name: str, n: int = 1) -> None:
        if self.meter is not None:
            try:
                self.meter.count(name, n)
            except Exception:  # noqa: BLE001 - a count must never fail a remote operation
                pass

    def cancellable(self, cancelled: Callable[[], bool]) -> "_HttpsOps":
        ops = type(self)(self.pod_id, self.token, deadline=self.deadline, base_url=self.base_url,
                         abort_event=self.abort_event, cancelled=cancelled)
        ops.meter = self.meter
        return ops

    def _check_cancelled(self) -> None:
        if self.cancelled is not None and self.cancelled():
            from astrid.core.execution.machine_run import MachineRunCancelled
            raise MachineRunCancelled("generation cancelled during remote machine work")

    def bounded(self, deadline: float, *, abort_event: threading.Event | None = None) -> "_HttpsOps":
        ops = type(self)(self.pod_id, self.token, deadline=deadline, base_url=self.base_url,
                         abort_event=abort_event)
        ops.meter = self.meter
        return ops

    def _transport(self):
        from runpod_lifecycle.https import HttpsPodTransport

        return HttpsPodTransport(self.pod_id, self.token,
                                 **({"deadline": self.deadline} if self.deadline is not None else {}),
                                 **({"base_url": self.base_url} if self.base_url is not None else {}))

    def _call_direct(self, name: str, *args: Any, **kwargs: Any) -> Any:
        self._check_cancelled()
        transport = self._transport()
        try:
            http = getattr(transport, "http", None)
            if self.cancelled is not None and http is not None:
                def before_request(request: Any) -> None:
                    # execute_command's finally must still stop its agent job.
                    # Detached stop/checkpoint uses the original ops after this scope.
                    if request.method != "DELETE":
                        self._check_cancelled()
                # This public HTTPX hook runs for every upload chunk, command
                # poll and retry without replacing the transport's custody logic.
                http.event_hooks["request"].append(before_request)
            result = getattr(transport, name)(*args, **kwargs)
            self._check_cancelled()
            return result
        finally:
            transport.disconnect()

    def _bounded_call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        """Kill a slow-drip caller before it can hold the host's drain forever."""
        assert self.deadline is not None
        def refuse(code: str, message: str) -> PlacementReasonError:
            return PlacementReasonError(
                message, reason=Reason(stage="boot", step="provider_contract", gate="provider", code=code)
            )

        if name not in {"execute_command", "detached_start", "detached_poll", "detached_cancel"}:
            raise RemotePlacementError("unsupported bounded pod operation")
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise refuse("deadline_exceeded", "bounded pod operation deadline expired")
        if self.abort_event is not None and self.abort_event.is_set():
            raise refuse("custody_unresolved", "bounded pod operation was interrupted")
        context = multiprocessing.get_context("spawn")
        recv, send = context.Pipe(duplex=False)
        child = context.Process(target=_bounded_https_call_child,
                                args=(send, self.pod_id, self.token, self.deadline, self.base_url, name, args, kwargs))
        child.daemon = True
        started = False
        watchdog = None
        reader = None
        stop_watchdog = threading.Event()
        # Reserve child termination and reaping inside the same absolute
        # transport deadline; HTTP response time never consumes that reserve.
        request_deadline = self.deadline - min(0.35, remaining / 2)
        try:
            child.start()
            started = True
            # The one local child process this path starts, counted with the job's meter.
            self._count("process_starts")
            send.close()
            # poll() can wake on a partial frame; recv_bytes() may then block
            # indefinitely. The watchdog also observes exact owner release,
            # killing the child so a paid timer can drain without waiting for
            # the old verification deadline.
            def expire() -> None:
                while not stop_watchdog.wait(0.02):
                    if time.monotonic() >= request_deadline or (
                            self.abort_event is not None and self.abort_event.is_set()):
                        break
                if stop_watchdog.is_set():
                    return
                try:
                    if child.is_alive():
                        child.kill()
                except (OSError, ValueError):
                    pass
            watchdog = threading.Thread(target=expire, daemon=True)
            watchdog.daemon = True
            watchdog.start()
            # recv_bytes may block forever on a partial frame. Run it in a
            # disposable reader and bound the parent wait independently; this
            # uses only multiprocessing Pipe APIs supported on Windows too.
            read_done = threading.Event()
            received: dict[str, Any] = {}
            def read_frame() -> None:
                try:
                    received["raw"] = recv.recv_bytes(maxlength=2 * 1024 * 1024)
                except BaseException:
                    received["error"] = True
                finally:
                    read_done.set()
            reader = threading.Thread(target=read_frame, daemon=True)
            reader.start()
            while not read_done.wait(0.02):
                if self.abort_event is not None and self.abort_event.is_set():
                    raise refuse("custody_unresolved", "bounded pod operation was interrupted")
                if time.monotonic() >= request_deadline:
                    raise refuse("deadline_exceeded", "bounded pod operation deadline expired")
            if received.get("error") or "raw" not in received:
                if self.abort_event is not None and self.abort_event.is_set():
                    raise refuse("custody_unresolved", "bounded pod operation was interrupted")
                raise refuse("deadline_exceeded" if time.monotonic() >= request_deadline else "transport_failed",
                             "bounded pod operation deadline expired" if time.monotonic() >= request_deadline
                             else "bounded pod operation failed")
            raw = received["raw"]
            if self.abort_event is not None and self.abort_event.is_set():
                raise refuse("custody_unresolved", "bounded pod operation was interrupted")
            if time.monotonic() >= self.deadline:
                raise refuse("deadline_exceeded", "bounded pod operation deadline expired")
            payload = json.loads(raw)
            if not isinstance(payload, dict) or set(payload) != {"ok", "value"} or payload["ok"] is not True:
                raise refuse("transport_failed", "bounded pod operation failed")
            if self.abort_event is not None and self.abort_event.is_set():
                raise refuse("custody_unresolved", "bounded pod operation was interrupted")
            return payload["value"]
        except PlacementReasonError:
            raise
        except (OSError, EOFError, ValueError, TypeError, RuntimeError):
            raise refuse("deadline_exceeded" if time.monotonic() >= request_deadline else "transport_failed",
                         "bounded pod operation deadline expired" if time.monotonic() >= request_deadline
                         else "bounded pod operation failed") from None
        except KeyboardInterrupt:
            raise refuse("custody_unresolved", "bounded pod operation was interrupted") from None
        finally:
            stop_watchdog.set()
            if watchdog is not None:
                watchdog.join(timeout=min(0.05, max(0, self.deadline - time.monotonic())))
            if started:
                child.join(timeout=min(0.02, max(0, self.deadline - time.monotonic())))
                if child.is_alive():
                    try:
                        child.kill()
                    except (OSError, ValueError):
                        pass  # The composite handle below keeps custody pending.
                    child.join(timeout=min(0.25, max(0, self.deadline - time.monotonic())))
            if reader is not None:
                reader.join(timeout=min(0.03, max(0, self.deadline - time.monotonic())))
            if started and (child.is_alive() or reader is not None and reader.is_alive()
                            or watchdog is not None and watchdog.is_alive()):
                self.unreaped_child = _OutstandingObserver(child, reader, watchdog, recv, send)
                raise BoundedObserverUnreaped("bounded pod observer could not be reaped")
            if started:
                child.close()
            recv.close()
            send.close()

    def _call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        # The one place a pod operation is dispatched: every remote operation,
        # poll included, counts into the job's shared meter.
        self._count("polls" if name == "detached_poll" else "remote_operations")
        return (self._call_direct(name, *args, **kwargs) if self.deadline is None
                else self._bounded_call(name, *args, **kwargs))

    def exec(self, command: str, timeout: float = 600) -> tuple[int, str, str]:
        return self._call("execute_command", command, timeout)

    def put(self, local: Path, remote: str) -> None:
        self._call("put", local, remote)

    def get(self, remote: str, local: Path) -> None:
        self._call("get", remote, local)

    def job_start(self, command: str, *, job_id: str | None = None) -> Mapping[str, Any]:
        return self._call("detached_start", command, **({"job_id": job_id} if job_id is not None else {}))

    def job_poll(self, job_id: str) -> Mapping[str, Any]:
        return self._call("detached_poll", job_id)

    def job_cancel(self, job_id: str) -> Mapping[str, Any]:
        return self._call("detached_cancel", job_id)


def _bounded_https_call_child(send: Any, pod_id: str, token: str, deadline: float, base_url: str | None,
                             name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
    """One no-journal transport RPC; credentials arrive only on the private spawn pipe."""
    try:
        ops = _HttpsOps(pod_id, token, deadline=deadline, base_url=base_url)
        value = ops._call_direct(name, *args, **kwargs)
        payload = json.dumps({"ok": True, "value": value}, separators=(",", ":")).encode()
        if len(payload) > 2 * 1024 * 1024:
            payload = b'{"ok":false,"value":null}'
        send.send_bytes(payload)
    except BaseException:
        try:
            send.send_bytes(b'{"ok":false,"value":null}')
        except Exception:
            pass
    finally:
        send.close()


# --- Machine lifetime (Plan 133 M6): the pod stops itself; a reaper sweeps --------#

ACTIVE_POD_STATUSES = frozenset({"RUNNING", "PROVISIONING", "STARTING"})


def self_termination_command(seconds: float) -> str:
    """Arm, on the pod, its own removal once its declared lifetime has passed.

    ``runpodctl remove pod`` needs only the pod's ``RUNPOD_POD_ID``, so the
    timer holds when the host that claimed the pod is gone and when the pod's
    API key cannot write. The command fails (exit 97) on a pod without
    ``runpodctl``, so the caller never believes an unarmed pod is protected.
    """
    if isinstance(seconds, bool) or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("self-termination needs a positive finite lifetime in seconds")
    return (
        "command -v runpodctl >/dev/null || exit 97; "
        "setsid nohup sh -c 'sleep " + str(math.ceil(seconds))
        + "; exec runpodctl remove pod \"$RUNPOD_POD_ID\"' </dev/null >/dev/null 2>&1 &")


class RunPodReaper:
    """The ``MachineReaper`` over one RunPod account's pods.

    ``runpod_lifecycle.machine_tag.list_tagged_pods(api_key)`` returns the
    account's pods that carry a valid Astrid machine tag, each with its
    ``machine_tag`` and ``age_seconds``; every other pod is never listed, so
    never stopped. ``runpod_lifecycle.api.terminate_pod(pod_id=...,
    api_key=...)`` removes one and returns only once the provider confirms it
    is gone. A tagged pod whose age the provider does not report is refused
    rather than judged young or old.
    """

    def __init__(self, api_key: str, *, clock: Callable[[], float] = time.time) -> None:
        self._api_key = api_key
        self._clock = clock

    def list_tagged(self) -> list[TaggedMachine]:
        machine_tag = importlib.import_module("runpod_lifecycle.machine_tag")

        now = self._clock()
        machines = []
        for pod in machine_tag.list_tagged_pods(self._api_key):
            if pod.get("desiredStatus") not in ACTIVE_POD_STATUSES:
                continue
            age = pod.get("age_seconds")
            if age is None:
                raise RemotePlacementError(f"RunPod pod {pod.get('id')!r} reports neither uptime nor creation time")
            tag = pod["machine_tag"]
            machines.append(TaggedMachine(str(pod.get("id") or ""), tag["job_id"], tag["max_lifetime_s"], now - age))
        return machines

    def stop(self, machine: TaggedMachine) -> bool:
        api = importlib.import_module("runpod_lifecycle.api")
        CleanupPendingError = importlib.import_module("runpod_lifecycle.errors").CleanupPendingError

        try:
            api.terminate_pod(pod_id=machine.id, api_key=self._api_key)
        except CleanupPendingError:
            return False
        return True


def connect_claimed_for_preparation(record: Mapping[str, Any]) -> Claim:
    """Connect existing R02 custody without a provider lookup or another claim."""
    from .prepared_task import _claim_target

    if record.get("storage_mode") == "ephemeral":
        from .worker_preparation import _release_contract_from_record, validate_lease_preparation
        if (not isinstance(record.get("lease"), Mapping)
                or record["lease"].get("schema") != "astrid.runpod.lease.v1"
                or not isinstance(record.get("provider_account_ref"), str)
                or not record["provider_account_ref"]):
            raise RemotePlacementError("ephemeral preparation requires exact A3 lease custody")
        _release_contract_from_record(record)
        validate_lease_preparation(record)
    else:
        _claim_target(record)
    operation = record.get("operation_id")
    if (record.get("state") != "claimed" or record.get("transport") != "https"
            or record.get("acquisition_mode") != "allocate"
            or record.get("release_authorized") is not True
            or record.get("target_identity_verified") is not True
            or not isinstance(operation, str)
            or record.get("request_name") != "astrid-product-" + operation
            or record.get("name") != record["request_name"]):
        raise RemotePlacementError("ordinary preparation requires verified journal-created HTTPS custody")
    return Claim(
        pod_id=record["pod_id"], ops=_HttpsOps(record["pod_id"], _read_token(record)),
        identity={key: record.get(key) for key in (
            "operation_id", "pod_id", "provider_account_ref", "worker_image",
            "network_volume_id", "volume_mount_path",
        )},
        transport="https", storage_name=record.get("network_volume_name"),
        datacenter_id=record.get("network_volume_datacenter_id"), handle=dict(record),
    )


def _read_token(handle: Mapping[str, Any]) -> str:
    from runpod_lifecycle.https import read_token_file

    return read_token_file(handle["https_token_file"])


# ----------------------------------------------------------------------------
# Entry used by the RunPod machine
# ----------------------------------------------------------------------------


