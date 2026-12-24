"""RunPod as a remote machine: the ``runpod`` contribution to ``generation.machine`` (Plan 32 T5).

The controller attaches to a claimed pod, ships the job, runs the same local command there
(``astrid generate <entry> --placement local``), copies the job's progress file
back on each poll, copies the outputs back under a digest manifest and settles
the pod idle when verification succeeds. Cancel is ``job_cancel``. Nothing about the pod's models or
nodes travels back to the controller: the pod aligns its own disk.

Money rules (pinned by ``tests/packs/runpod/test_machine.py``):

* a job uses the existing lease owner (``RunPodLeaseOwner``); it never rents
  or renews a machine;
* a failed job settles idle only after exact job stop, installation verification
  and in-place reset; unknown custody or preparation releases the exact pod;
* the detached job id is checkpointed in the lease journal before the job
  starts, so a crashed host's job is cancelled by ``recover()``.
* the pod keeps one long-lived Runtime (T5f): after the digest-verified fetch a
  detached reset (``pod_reset``) restores the empty-realm template in place,
  after host terminal publication and before the lease settles warm; a failed
  reset releases the pod. The next job's
  command opens the prepared connection: no ``up`` and no ``connect`` per job.

Warm reuse is keyed on one machine-custody digest of the account, the observed
GPU type, the image, the pinned volume (id, mount path, cache device, mount id)
and the shipped source digest. Any difference refuses reuse.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import tarfile
import time
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Iterator, Mapping, NamedTuple

from .failure_reason import Reason, installation_reason
from .failure_receipt import checkpoint_refusal, failure_stage, verification_observation
from .remote_placement import (
    MANIFEST_MARK,
    MANIFEST_NAME,
    POD_VENV,
    REPORT_NAME,
    RESULT_MARK,
    RETURN_ARCHIVE_NAME,
    RUNS_ROOT,
    Claim,
    DigestMismatch,
    RemotePlacement,
    RemotePlacementError,
    RemoteRun,
    count_ops,
    input_cache_command,
    manifest_command,
    return_archive_command,
    sha256_file,
)

_logger = logging.getLogger(__name__)

KIND = "runpod"
POLL_SECONDS = 15.0
PROGRESS_NAME = "progress.json"
#: The machine-policy key naming the pod's retained generation session (SP-3 RS1.6).
GENERATION_SESSION_KEY = "generation_session"
#: Bound on one registered transport admission before the controller reads back a failure.
GENERATION_ADMISSION_SECONDS = 3600.0
JOB_NAME = "job.json"
MAX_PROGRESS_BYTES = 64 * 1024
PROGRESS_KEYS = frozenset({"phase", "percent", "current", "total"})
CUSTODY_SCHEMA = "astrid.runpod.machine-custody.v1"
#: The local private engine footprint the storage probe requires besides the volume.
LOCAL_FOOTPRINT_BYTES = 20 * 10**9


class MachineError(RemotePlacementError):
    """A remote-machine step failed; retention follows exact custody checks."""


class InstallationUnverified(MachineError):
    """A completed job did not attest the observed installation."""


class MachineCancelled(MachineError):
    """The local run was cancelled; the remote job was stopped."""


class CustodyChanged(MachineError):
    """The warm machine's custody differs from this job's; warm reuse is refused."""


def _installation_claim(owner: Any, lease: Any) -> dict[str, Any]:
    """Keep the owner's exact fence and explain which checkpoint fence refused."""
    from .worker_owner import RunPodWorkerOwnerError

    try:
        return owner.preparation_claim(lease.lease)
    except RunPodWorkerOwnerError as error:
        try:
            record = owner._read() or {}
        except (RunPodWorkerOwnerError, OSError, ValueError, KeyError, TypeError):
            raise checkpoint_refusal(error, "checkpoint_custody_changed") from None
        info = record.get("lease") or {}
        if not record or not info:
            reason = "checkpoint_custody_changed"
        elif owner.clock() >= info.get("paid_expires_at", float("inf")):
            reason = "checkpoint_paid_expired"
        elif (owner.epoch != lease.lease.owner_epoch
              or info.get("owner_epoch") != lease.lease.owner_epoch):
            reason = "checkpoint_epoch_changed"
        elif (record.get("operation_id") != lease.lease.operation_id
              or info.get("generation") != lease.lease.generation
              or info.get("invocation_id") != lease.lease.invocation_id):
            reason = "checkpoint_invocation_changed"
        else:
            reason = "checkpoint_custody_changed"
        raise checkpoint_refusal(error, reason)


# ----------------------------------------------------------------------------
# Machine custody (warm-reuse key)
# ----------------------------------------------------------------------------


def machine_custody(*, account: str, gpu_type: str, image: str, volume: Mapping[str, Any],
                    source_digest: str) -> dict[str, Any]:
    """The one record a warm machine is reused against. ``gpu_type`` is the observed one."""
    for name, value in (("account", account), ("gpu_type", gpu_type), ("image", image),
                        ("source_digest", source_digest)):
        if not isinstance(value, str) or not value:
            raise MachineError(f"machine custody needs a {name}")
    pinned = {key: volume.get(key) for key in ("id", "mount_path", "cache_device", "mount_id")}
    body = {"schema": CUSTODY_SCHEMA, "account": account, "gpu_type": gpu_type, "image": image,
            "volume": pinned, "source_digest": source_digest}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"),
                                       allow_nan=False).encode()).hexdigest()
    return {**body, "digest": "sha256:" + digest}


def custody_differences(previous: Mapping[str, Any] | None, current: Mapping[str, Any]) -> list[str]:
    """Fields that refuse warm reuse; empty means the warm machine is this job's machine."""
    if not isinstance(previous, Mapping) or previous.get("schema") != CUSTODY_SCHEMA:
        return ["custody"]
    names = [name for name in ("account", "gpu_type", "image", "source_digest")
             if previous.get(name) != current.get(name)]
    before, after = previous.get("volume") or {}, current.get("volume") or {}
    names += [f"volume.{key}" for key in ("id", "mount_path", "cache_device", "mount_id")
              if before.get(key) != after.get(key)]
    if not names and previous.get("digest") != current.get("digest"):
        names.append("digest")
    return names


# ----------------------------------------------------------------------------
# Storage pin (the volume mounted as the model cache)
# ----------------------------------------------------------------------------


def storage_probe_command(request: Mapping[str, Any]) -> str:
    """The pack's standard-library probe, shipped as source (as scripts/pod_session.py does)."""
    source = (Path(__file__).with_name("storage_probe.py")).read_text(encoding="utf-8")
    blob = base64.b64encode(json.dumps(dict(request), sort_keys=True).encode()).decode()
    return "python3 -c " + shlex.quote(source) + " " + shlex.quote(blob)


def pin_storage(placement: RemotePlacement, state: RemoteRun, *, pod_id: str, volume_id: str,
                mount_path: str, model_cache_root: str, engine_root: str, required_volume_bytes: int,
                observe_mounts: Callable[[str, str], Mapping[str, Any]]) -> dict[str, Any]:
    """Prove the saved volume is the writable mount before any install writes to it.

    The provider mapping comes from ``runpod_lifecycle.discovery.observe_pod_mounts``;
    the pod-side probe then joins it to ``/proc/self/mountinfo``. The receipt's
    cache device and mount id are pinned in machine custody.
    """
    from .storage_probe import strict_json_object, validate_provider_mapping

    nonce = secrets.token_hex(16)
    try:
        provider = dict(observe_mounts(pod_id, nonce))
        validate_provider_mapping(provider, pod_id=pod_id, volume_id=volume_id, nonce=nonce, mount=mount_path)
    except (ValueError, RuntimeError) as exc:
        raise MachineError(f"volume mount mapping refused before install: {exc}") from None
    request = {"pod_id": pod_id, "volume_id": volume_id, "nonce": nonce, "mount": mount_path,
               "model_cache_root": model_cache_root, "engine_root": engine_root,
               "required_volume_bytes": max(1, int(required_volume_bytes)),
               "required_local_bytes": LOCAL_FOOTPRINT_BYTES, "provider_mapping": provider}
    code, stdout, _stderr = placement._exec(state, storage_probe_command(request), timeout=120)
    if code != 0:
        raise MachineError("mounted storage verification failed before install")
    receipt = strict_json_object(stdout.strip().splitlines()[-1] if stdout.strip() else "")
    expected = {key: value for key, value in request.items() if key != "provider_mapping"}
    if (any(receipt.get(key) != value for key, value in expected.items())
            or type(receipt.get("cache_device")) is not int or receipt["cache_device"] < 0
            or type(receipt.get("cache_mount_id")) is not int or receipt["cache_mount_id"] <= 0):
        raise MachineError("storage evidence differs from the requested mount")
    state.note("storage", "pinned")
    return {"mode": "volume", "id": volume_id, "mount_path": mount_path,
            "cache_device": receipt["cache_device"], "mount_id": receipt["cache_mount_id"]}


# ----------------------------------------------------------------------------
# Pod-side commands
# ----------------------------------------------------------------------------


SELECTION_NAME = "selection.tar.gz"
SELECTION_MANIFEST = "selection.json"


def selection_env(remote_root: str) -> str:
    """Point the pod-side run at the shipped selection only (no pod-local packs or entries)."""
    root = f"{remote_root}/selection"
    return " ".join(f"{name}={shlex.quote(value)}" for name, value in (
        ("ASTRID_PACKS_PATH", f"{root}/packs"),
        ("VIBECOMFY_ENTRIES_DIR", f"{root}/entries"),
        ("ASTRID_SOURCE_STATE", f"{root}/no-managed-sources.json"),
        ("ASTRID_USER_PACKS", f"{root}/no-user-packs"),
    ))


def extract_selection_command(remote_root: str) -> str:
    root = shlex.quote(f"{remote_root}/selection")
    return (f"mkdir -p {root}/packs {root}/entries {root}/no-user-packs && "
            f"tar -xzf {shlex.quote(f'{remote_root}/{SELECTION_NAME}')} -C {root}")


# The pod's one long-lived Runtime and its in-place reset (T5f): see pod_reset.py.
POD_STATE_MARK = "pod-state:"
#: Bound on one detached reset (restore + replace + one ensure) before the pod is released.
RESET_SECONDS = 600.0
FAILURE_VERIFY_SECONDS = 120.0


def pod_paths() -> dict[str, str]:
    from . import pod_reset

    return {"root": str(pod_reset.POD_ROOT), "data_root": str(pod_reset.DATA_ROOT),
            "source_manifest": str(pod_reset.SOURCE_MANIFEST), "ready": str(pod_reset.READY),
            "prepared": str(pod_reset.PREPARED), "active": str(pod_reset.ACTIVE_JOB),
            "lock": str(pod_reset.LOCK), "prepared_env": pod_reset.PREPARED_ENV}


def pod_state_command() -> str:
    """``ready`` (ready.json and a prepared connection, no active job), ``pending`` or ``absent``."""
    p = {key: shlex.quote(value) for key, value in pod_paths().items()}
    return (f"s=absent; if [ -f {p['ready']} ] && [ -f {p['prepared']} ]; then s=ready; fi; "
            f"if [ -e {p['active']} ]; then s=pending; fi; echo {POD_STATE_MARK}$s")


def reset_command(*, run_dir: str | None = None, job_dir: str | None = None) -> str:
    """The detached in-place reset: template restore + replace, sweep, one ensure, ready.json."""
    argv = [f"{POD_VENV}/bin/python", "-m", "astrid.packs.runpod.pod_reset", "reset"]
    if run_dir:
        argv += ["--run-dir", run_dir]
    if job_dir:
        argv += ["--job-dir", job_dir]
    return " ".join(shlex.quote(part) for part in argv)


def parse_reset(stdout: str) -> dict[str, Any]:
    for line in reversed(stdout.strip().splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, Mapping) and "reset" in value:
            return dict(value)
    return {"reset": "failed", "error": "the reset printed no result"}


def ensure_pod_ready(placement: RemotePlacement, state: RemoteRun) -> dict[str, Any]:
    """At the claim: a ready warm pod is opened as is; otherwise the reset runs first.

    A fresh pod (no ready.json) takes its empty-realm template here; a pod left
    with ``active-job.json`` (a job that never reached its reset) is reset again.
    """
    code, stdout, stderr = placement._exec(state, pod_state_command(), timeout=60)
    line = next((row for row in stdout.splitlines() if row.startswith(POD_STATE_MARK)), None)
    if code != 0 or line is None:
        raise MachineError(f"pod readiness check failed (exit {code}): {(stderr or stdout)[-400:]}")
    found = line[len(POD_STATE_MARK):].strip()
    if found == "ready":
        state.note("pod_ready", "ready")
        return {"entry": None, "ready": True, "found": found, "reset": "skipped"}
    from . import pod_reset

    result = parse_reset(placement._run_job(state, reset_command(), "pod reset"))
    if result.get("reset") != "ok":
        raise MachineError(f"pod reset failed: {pod_reset.reset_failure_reason(result)}")
    state.note("pod_ready", "reset", found=found)
    return {"entry": None, "ready": True, "found": found, "reset": result.get("template") or "restored"}


_ENTRY_CHECK = (
    "import json,sys\n"
    "rows=json.load(open(sys.argv[1],encoding='utf-8'));entry=sys.argv[2] or None;mode=sys.argv[3] or None\n"
    "if not isinstance(rows,list) or any(not isinstance(r,dict) for r in rows): sys.exit('the pod runtime did not list entries as JSON')\n"
    "if entry is None: sys.exit(0)\n"
    "rows=[r for r in rows if r.get('id')==entry]\n"
    "if not rows: sys.exit(f\"entry {entry!r} is not listed by the pod's runtime\")\n"
    "rows=[r for r in rows if r.get('backend')=='local' and (mode is None or r.get('mode')==mode)]\n"
    "if not rows: sys.exit(f\"entry {entry!r} has no local declaration for the requested mode\")\n"
    "if any(not isinstance(r.get('mode'),str) or not r['mode'] or type(r.get('ready')) is not bool for r in rows): sys.exit('the pod runtime listed an invalid entry declaration')\n"
    "if mode is None and len({r['mode'] for r in rows})!=1: sys.exit('the pod entry requires an explicit mode')\n"
    # Listing readiness probes attached targets before the managed job starts
    # its engine and aligns missing models. Declaration availability gates the
    # selected local route here; the actual job owns execution readiness.
    "if any(r.get('availability')!='available' for r in rows): sys.exit(f\"entry {entry!r} is unavailable on the pod's runtime\")\n"
)


#: One line: writes active-job.json atomically, adding the job's own agent folder.
_ACTIVE_WRITE = (
    "import json,os,sys; value=json.loads(sys.argv[1]); value['job_dir']=os.path.abspath(sys.argv[2]); "
    "tmp=sys.argv[3]+'.partial'; open(tmp,'w',encoding='utf-8').write(json.dumps(value,sort_keys=True)); "
    "os.replace(tmp,sys.argv[3])"
)


class SelectionPack(NamedTuple):
    """One pack root the selection ships, with the identity its row records."""

    pack_id: str
    pack_root: Path
    revision: str | None
    repository: str
    tree_sha256: str
    manifest_sha256: str


def group_admitted_packs(exclude: Iterable[str] = ()) -> tuple[SelectionPack, ...]:
    """The user's collection packs that a committed group transaction admits.

    ``~/Astrid/packs`` is a transaction collection: its ``.group.json`` is the
    commit record, which is why a group install reaches the registry without
    ever entering the managed source state. A pack ships only while a committed
    transaction admits it, it is not removed, and its bytes are still the
    admitted source. Listing a folder there, or a PIN alone, never selects it.
    """
    from astrid.core.pack.identity import pack_digest, read_pin
    from astrid.core.pack.transaction import group_read_lock, read_group
    from astrid.personal_packs_root import resolve_personal_packs_root

    collection = resolve_personal_packs_root()
    if collection is None or not collection.is_dir():
        return ()
    selected: list[SelectionPack] = []
    try:
        with group_read_lock(collection):
            group = read_group(collection)
            for pack_id, root in sorted(group.paths.items()):
                admission = group.admissions.get(pack_id)
                if (pack_id in exclude or pack_id in group.removals or not group.transaction_id
                        or not isinstance(admission, Mapping) or admission.get("packId") != pack_id):
                    continue
                revision, transaction = admission.get("committedRevision"), admission.get("transactionId")
                if (type(revision) is not int or not 1 <= revision <= group.revision
                        or not isinstance(transaction, str) or not re.fullmatch(r"[0-9a-f]{32}", transaction)
                        or (revision == group.revision and transaction != group.transaction_id)):
                    continue
                try:
                    source_digest = pack_digest(root)
                    pin = read_pin(root / "PIN")
                    manifest_sha256 = sha256_file(root / "pack.yaml")
                except (OSError, ValueError) as exc:
                    _logger.warning("group pack %r is not shipped; its admitted bytes cannot be read: %s",
                                    pack_id, exc)
                    continue
                if source_digest != admission.get("sourceDigest") or (
                        pin["digest"] is not None and pin["digest"] != source_digest):
                    _logger.warning("group pack %r is not shipped; its bytes differ from its admission %s",
                                    pack_id, transaction)
                    continue
                selected.append(SelectionPack(pack_id, root, pin["commit"], pin["source"],
                                             source_digest, manifest_sha256))
    except (OSError, ValueError) as exc:
        _logger.debug("Could not read the group collection; shipping no group-admitted packs: %s", exc)
        return ()
    return tuple(selected)


def build_selection(entry: str | None, staging: Path, *, sources: Any = None,
                    entries_dir: Path | None = None) -> tuple[Path, dict[str, Any]]:
    """The job's shipped selection: every active installed pack, plus the user entry folder.

    Built-in packs are already on the pod (the pinned Agent source). Each installed
    pack ships whole, pinned by its revision and tree digest: the active managed
    sources (Plan 06) and the packs the user's collection admits (``group_admitted_packs``).
    A ``--as-entry`` user entry ships its own folder from ``VIBECOMFY_ENTRIES_DIR``.
    ``selection.json`` records both, with a sha256 per shipped file. Explicit
    ``sources`` are the whole selection; the owner discovers both kinds itself.
    """
    import tarfile

    if sources is None:
        from astrid.core.pack.source_setup import active_sources
        sources = active_sources(verify=True)
        sources = (*sources, *group_admitted_packs({source.pack_id for source in sources}))
    members: list[tuple[str, Path]] = []
    packs = []
    for source in sources:
        root = Path(source.pack_root)
        files = _tree_files(root)
        packs.append({"pack_id": source.pack_id, "revision": source.revision, "repository": source.repository,
                      "tree_sha256": source.tree_sha256, "manifest_sha256": source.manifest_sha256,
                      "files": {rel: sha256_file(path) for rel, path in files}})
        members += [(f"packs/{source.pack_id}/{rel}", path) for rel, path in files]
    shipped_entries = []
    folder = _user_entry_folder(entry, entries_dir)
    if folder is not None:
        files = _tree_files(folder)
        shipped_entries.append({"id": entry, "folder": folder.name,
                                "files": {rel: sha256_file(path) for rel, path in files}})
        members += [(f"entries/{folder.name}/{rel}", path) for rel, path in files]
    manifest = {"schema": "astrid.machine-selection.v1", "entry": entry, "packs": packs, "entries": shipped_entries}
    staging.mkdir(parents=True, exist_ok=True)
    archive = staging / SELECTION_NAME
    body = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode()
    with tarfile.open(archive, "w:gz") as handle:
        for name, path in members:
            info = handle.gettarinfo(str(path), arcname=name)
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            with path.open("rb") as stream:
                handle.addfile(info, stream)
        import io
        info = tarfile.TarInfo(SELECTION_MANIFEST)
        info.size, info.mode, info.mtime = len(body), 0o644, 0
        handle.addfile(info, io.BytesIO(body))
    return archive, manifest


def _tree_files(root: Path) -> list[tuple[str, Path]]:
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in (".git", "__pycache__"))
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if name.endswith(".pyc") or path.is_symlink():
                continue
            files.append((path.relative_to(root).as_posix(), path))
    return files


def _user_entry_folder(entry: str | None, entries_dir: Path | None = None) -> Path | None:
    if not entry:
        return None
    try:
        from vibecomfy.entries import entries_dir as default_dir
        root = Path(entries_dir) if entries_dir is not None else Path(default_dir())
    except Exception:  # noqa: BLE001 - discovery: any optional entry lookup failure must preserve the fallback
        _logger.debug("User entry discovery failed; using no entry folder", exc_info=True)
        return None
    for path in sorted(root.glob("*/entry.json")):
        try:
            if json.loads(path.read_text(encoding="utf-8")).get("id") == entry:
                return path.parent
        except (OSError, ValueError):
            continue
    return None


def generation_argv(entry: str | None, remote_root: str, *, mode: str | None) -> list[str]:
    """The ONE pod-side invocation: the same local run the controller would do.

    The job form runs the shipped job through the local generation command.
    A job with no named entry runs its shipped bundle: ``astrid generate workflow``.
    """
    from astrid.core.execution.machine_run import WORKFLOW_FILE_ENTRY

    if entry == WORKFLOW_FILE_ENTRY:
        raise MachineError("a workflow-file job has no entry; pass entry=None")
    argv = [f"{POD_VENV}/bin/astrid", "generate", entry or WORKFLOW_FILE_ENTRY, "--placement", "local",
            "--job", f"{remote_root}/{JOB_NAME}", "--out", f"{remote_root}/out", "--json"]
    if mode:
        argv += ["--mode", mode]
    return argv


def generation_command(entry: str | None, remote_root: str, *, mode: str | None,
                       active_job: Mapping[str, Any] | None = None) -> str:
    """The job's one pod command: the entry check and the run on the prepared connection.

    It holds the reset lock shared, requires ready.json with no pending reset,
    records ``active-job.json`` (deleted by the next reset), and opens the
    Runtime through the prepared connection: no ``up`` and no ``connect``.
    """
    from astrid.core.execution.machine_run import WORKFLOW_FILE_ENTRY

    p = {key: shlex.quote(value) for key, value in pod_paths().items()}
    line = " ".join(shlex.quote(part) for part in generation_argv(entry, remote_root, mode=mode))
    result = shlex.quote(f"{remote_root}/result.json")
    listing = shlex.quote(f"{remote_root}/listing.json")
    active = json.dumps({**dict(active_job or {"run_id": remote_root.rsplit("/", 1)[-1]}), "run_dir": remote_root},
                        sort_keys=True)
    check_entry = entry if entry is not None and entry != WORKFLOW_FILE_ENTRY else ""
    from .attestation import JOB_ENV

    attestation = f"{POD_VENV}/bin/python -m astrid.packs.runpod.attestation"
    job_file = shlex.quote(f"{remote_root}/{JOB_NAME}")
    selection_file = shlex.quote(f"{remote_root}/selection/{SELECTION_MANIFEST}")
    finish = finish_command(remote_root)
    report = shlex.quote(f"{remote_root}/{REPORT_NAME}")
    return (
        "set -u\n"
        f"finish_logs() {{ {finish}; }}\n"
        # Every line the job prints is also its report inside the one return
        # archive, so the controller reads the marks back from the archive.
        f"report={report}\n"
        'pod_mark() { tee -a "$report"; }\n'
        f"exec 9>>{p['lock']}\n"
        "flock -s 9 || exit 75\n"
        f"if [ ! -f {p['ready']} ] || [ ! -f {p['prepared']} ] || [ -e {p['active']} ]; then "
        "echo 'the pod is not ready: a reset is pending' >&2; exit 75; fi\n"
        # active-job.json names this job's run folder and its own agent job folder
        # (the agent runs `bash "$d/command.sh"`), so a redone reset can remove both.
        f"{POD_VENV}/bin/python -c {shlex.quote(_ACTIVE_WRITE)} {shlex.quote(active)} \"$(dirname \"$0\")\" "
        f"{p['active']} || exit 75\n"
        f"export {p['prepared_env']}={p['prepared']} ASTRID_RUNTIME_DATA_ROOT={p['data_root']} "
        f"ASTRID_RUNTIME_SOURCE_MANIFEST={p['source_manifest']} ASTRID_RUNTIME_DOOR_PORT=0\n"
        f"export ASTRID_PROGRESS_PATH={shlex.quote(f'{remote_root}/{PROGRESS_NAME}')}\n"
        f"export {selection_env(remote_root)}\n"
        f"{extract_selection_command(remote_root)} || {{ finish_logs; exit 3; }}\n"
        f"export {JOB_ENV}={job_file}\n"
        f"if ! {attestation} entry {job_file} {selection_file}; then\n"
        f"{POD_VENV}/bin/astrid generate list --json > {listing} || {{ finish_logs; exit 3; }}\n"
        f"{POD_VENV}/bin/python -c {shlex.quote(_ENTRY_CHECK)} {listing} {shlex.quote(check_entry)} {shlex.quote(mode or '')} || {{ finish_logs; exit 3; }}\n"
        "fi\n"
        f"{line} > {result}\n"
        "rc=$?\n"
        f": > {report}\n"
        f"{attestation} timing {job_file} | pod_mark\n"
        "finish_logs | pod_mark\n"
        f"if [ $rc -ne 0 ]; then {POD_VENV}/bin/python -c "
        f"{shlex.quote(Path(__file__).with_name('failure_diagnostics.py').read_text(encoding='utf-8'))} "
        f"{result} {job_file} | pod_mark; fi\n"
        f"if [ $rc -eq 0 ]; then {{ printf '%s' {shlex.quote(RESULT_MARK)}; "
        f"tr -d '\\n' < {result}; echo; }} | pod_mark; "
        f"{manifest_command(f'{remote_root}/out')} | pod_mark; fi\n"
        f"{return_archive_command(remote_root)} || rc=3\n"
        "exit $rc\n"
    )


_GENERATION_SESSION_LAUNCH_FIELDS = ("root", "python", "owner_dir", "source_digest", "config_digest")
_GENERATION_SESSION_ADMISSION_FIELDS = ("capability_id", "capability_digest", "input_object_ids")


def retained_generation_session(policy: Mapping[str, Any]) -> dict[str, Any] | None:
    """The retained-generation-session tuple this job's own admission names, if any.

    ``None`` — today's only production state — keeps the verified cold route:
    the job runs ``astrid generate <entry> --placement local`` in its own
    process. A complete tuple proves the job servable by the pack host's retained
    generation child, so ``Machine.start`` ships the job as one admission to that
    host instead of running it here. A tuple that is present but incomplete
    raises, so a half-declared transport fails closed rather than silently
    running cold.

    The tuple is one mapping with two readers: the host's
    ``generation_session_context`` reads the child's launch fields (``root``,
    ``python``, ``owner_dir``, the source and config digests and the two
    deadlines), and the pod command's admission names the Runtime identity
    (``capability_id``, ``capability_digest``, ``input_object_ids``,
    ``project_id``) it admits under.
    """
    raw = policy.get(GENERATION_SESSION_KEY)
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise MachineError("the retained generation session must be an object")
    session: dict[str, Any] = {}
    missing: list[str] = []
    for name in (*_GENERATION_SESSION_LAUNCH_FIELDS, *_GENERATION_SESSION_ADMISSION_FIELDS):
        value = raw.get(name)
        if name == "input_object_ids":
            if (not isinstance(value, list) or not value
                    or any(not isinstance(row, str) or not row for row in value)):
                missing.append(name)
            else:
                session[name] = list(value)
            continue
        if not isinstance(value, str) or not value.strip():
            missing.append(name)
        else:
            session[name] = value
    for name in ("readiness_timeout", "release_timeout"):
        value = raw.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            missing.append(name)
        else:
            session[name] = float(value)
    if missing:
        raise MachineError("the retained generation session is incomplete: " + ", ".join(missing))
    if isinstance(raw.get("project_id"), str) and raw["project_id"].strip():
        session["project_id"] = raw["project_id"]
    return session


#: The here-document delimiter the job's frame is published under. The frame is one
#: JSON document, and ``generation_admission_command`` refuses to publish one that
#: contains this token, so the delimiter can never end the document early.
_FRAME_HEREDOC = "ASTRID_HOST_JOB_FRAME_EOF"
#: How often the waiting job rechecks the result the resident host writes.
_FRAME_POLL_SECONDS = 0.2
#: A job directory JSON cannot carry: a quote, a backslash or a non-printable byte.
#: The pod agent's own directory never holds one; a path that does fails closed
#: rather than recording a document the next reset cannot parse.
_JOB_DIR_GUARD = r'''
case "$job_dir" in
  *[\"]*|*[\\]*|*[![:print:]]*) echo 'the pod job directory cannot be recorded' >&2; exit 75 ;;
esac
'''


def generation_admission_command(remote_root: str, *, active_job: Mapping[str, Any] | None = None,
                                 timeout: float = GENERATION_ADMISSION_SECONDS,
                                 job_id: str | None = None) -> str:
    """The retained job's one pod command: publish one frame, then wait. It starts nothing.

    RS1.6: this replaces ``generation_argv``'s ``astrid generate … --placement
    local`` — the process that ran the generation in itself — and the thin
    admission client that replaced it. The job's admission is one frame
    (``astrid.packs.runpod.admitted_job``) published into the inbox of the pod's
    already-resident pack host: the host calls ``admit_task`` once with the job's
    stored ``idempotency_key`` over the prepared connection the frame names,
    observes the task and writes ``result.json`` here. No interpreter starts for
    this job, and nothing in the cold command that only guarded the local run is
    here: no entry attestation, no ``generate list`` and no entry check.

    The reset lock, ``ready.json`` gate, ``active-job.json`` record, result marker
    and log manifest are unchanged, so the controller reads the same
    ``result.json`` and manifest on either route. ``active-job.json`` is written by
    the shell here because only the job knows its own agent folder; the bytes are
    the ones the cold route's ``_ACTIVE_WRITE`` writes.
    """
    from . import admitted_job

    paths = pod_paths()
    p = {key: shlex.quote(value) for key, value in paths.items()}
    token = job_id or uuid.uuid4().hex
    result = shlex.quote(f"{remote_root}/result.json")
    job_file = shlex.quote(f"{remote_root}/{JOB_NAME}")
    inbox = admitted_job.inbox_dir(paths["data_root"])
    frame_path = inbox / f"{token}{admitted_job.FRAME_SUFFIX}"
    frame = admitted_job.frame_text(admitted_job.job_frame(
        job=f"{remote_root}/{JOB_NAME}", run_root=remote_root, result_path=f"{remote_root}/result.json",
        prepared=paths["prepared"], timeout=timeout))
    if _FRAME_HEREDOC in frame:
        raise MachineError("the job frame cannot be published under its here-document delimiter")
    # The job's own record. The job directory is inserted as a JSON string between
    # two literal halves, and _JOB_DIR_GUARD has refused anything JSON cannot carry.
    holder = "@@ASTRID_JOB_DIR@@"
    document = json.dumps({**dict(active_job or {"run_id": remote_root.rsplit("/", 1)[-1]}),
                           "run_dir": remote_root, "job_dir": holder}, sort_keys=True)
    head, tail = document.split(holder)
    partial_active = shlex.quote(f"{paths['active']}.partial")
    partial_frame = shlex.quote(f"{frame_path}.partial")
    partial_result = shlex.quote(f"{remote_root}/result.json.partial")
    # A host that never answered leaves the outcome unknown: the frame may have been
    # admitted by a host that then died, so the job is reported unsettled (SP-42) and
    # never resubmitted here.
    unreached = json.dumps(admitted_job.failed_result(
        None, "the resident pack host did not answer within the transport deadline", status="unknown"),
        sort_keys=True)
    polls = max(1, int(float(timeout) / _FRAME_POLL_SECONDS))
    finish = finish_command(remote_root)
    report = shlex.quote(f"{remote_root}/{REPORT_NAME}")
    return (
        "set -u\n"
        f"finish_logs() {{ {finish}; }}\n"
        # Every line the job prints is also its report inside the one return
        # archive, so the controller reads the marks back from the archive.
        f"report={report}\n"
        'pod_mark() { tee -a "$report"; }\n'
        f"exec 9>>{p['lock']}\n"
        "flock -s 9 || exit 75\n"
        f"if [ ! -f {p['ready']} ] || [ ! -f {p['prepared']} ] || [ -e {p['active']} ]; then "
        "echo 'the pod is not ready: a reset is pending' >&2; exit 75; fi\n"
        "job_dir=$(cd -- \"$(dirname -- \"$0\")\" && pwd -P) || exit 75\n"
        f"{_JOB_DIR_GUARD}"
        "umask 077\n"
        f"printf '%s%s%s' {shlex.quote(head)} \"$job_dir\" {shlex.quote(tail)} > {partial_active} && "
        f"mv -f {partial_active} {p['active']} || exit 75\n"
        f"mkdir -p {shlex.quote(str(inbox))} || exit 75\n"
        f"cat > {partial_frame} <<'{_FRAME_HEREDOC}'\n{frame}{_FRAME_HEREDOC}\n"
        f"mv -f {partial_frame} {shlex.quote(str(frame_path))} || exit 75\n"
        "rc=0\n"
        "polls=0\n"
        f"while [ ! -s {result} ]; do\n"
        "  polls=$((polls + 1))\n"
        f"  if [ \"$polls\" -ge {polls} ]; then echo 'the resident pack host did not answer' >&2; rc=1; break; fi\n"
        f"  sleep {_FRAME_POLL_SECONDS}\n"
        "done\n"
        f"if [ \"$rc\" -ne 0 ]; then printf '%s' {shlex.quote(unreached)} > {partial_result} && "
        f"mv -f {partial_result} {result}; fi\n"
        f": > {report}\n"
        "finish_logs | pod_mark\n"
        f"if [ \"$rc\" -ne 0 ]; then {POD_VENV}/bin/python -c "
        f"{shlex.quote(Path(__file__).with_name('failure_diagnostics.py').read_text(encoding='utf-8'))} "
        f"{result} {job_file} | pod_mark; fi\n"
        f"if [ \"$rc\" -eq 0 ]; then {{ printf '%s' {shlex.quote(RESULT_MARK)}; "
        f"tr -d '\\n' < {result}; echo; }} | pod_mark; "
        f"{manifest_command(f'{remote_root}/out')} | pod_mark; fi\n"
        f"{return_archive_command(remote_root)} || rc=3\n"
        "exit $rc\n"
    )


def finish_command(remote_root: str, *, python: str = f"{POD_VENV}/bin/python") -> str:
    """Best-effort declaration, collection and transfer manifest for pod job logs."""
    from astrid.core._shared import run_logs

    from .remote_placement import _MANIFEST_SCRIPT

    source = Path(run_logs.__file__).read_text(encoding="utf-8")
    interpreter = shlex.quote(python)
    out = f"{remote_root}/out"
    jobdir = '"$(dirname "$0")"'
    program = (
        "import sys, types\n"
        "logs = types.ModuleType('_astrid_run_logs')\n"
        "sys.modules[logs.__name__] = logs\n"
        f"exec({source!r}, logs.__dict__)\n"
        "out, jobdir, result = sys.argv[1:]\n"
        "commands = [\n"
        "    ['declare', out, '--name', 'job.stdout', '--role', 'stdout', '--path', jobdir + '/stdout'],\n"
        "    ['declare', out, '--name', 'job.stderr', '--role', 'stderr', '--path', jobdir + '/stderr'],\n"
        "    ['declare', out, '--name', 'generation.stdout', '--role', 'stdout', '--path', result],\n"
        "    ['collect', out],\n"
        "]\n"
        "for command in commands:\n"
        "    try:\n"
        "        logs.main(command)\n"
        "    except Exception:\n"
        "        pass\n"
        "sys.argv = [sys.argv[0], out + '/logs']\n"
        f"exec({_MANIFEST_SCRIPT.replace(MANIFEST_MARK, LOGS_MANIFEST_MARK)!r}, {{}})\n"
    )
    return (f"( {interpreter} -c {shlex.quote(program)} {shlex.quote(out)} {jobdir} "
            f"{shlex.quote(f'{remote_root}/result.json')} ) 2>/dev/null || true")


LOGS_MANIFEST_MARK = "LOGS_MANIFEST_SHA256="


def _last_marked(text: str, mark: str) -> str | None:
    """The last line of ``text`` that starts with ``mark``."""
    return next((line for line in reversed(text.splitlines()) if line.startswith(mark)), None)


def _stamp(timing: Any, name: str, **kw: Any) -> None:
    from astrid.core.execution.phase_timing import stamp
    stamp(timing, name, **kw)


def _attestation_timing(timing: Any, decision: str, reason: str) -> None:
    from .attestation import REASONS

    if timing is not None and decision in {"check", "full"} and reason in REASONS:
        try:
            timing.pod_phase(f"attestation:{decision}:{reason}")
        except Exception:  # noqa: BLE001 - optional telemetry cannot change the job outcome
            pass


# ----------------------------------------------------------------------------
# The machine
# ----------------------------------------------------------------------------


@dataclass
class MachineLease:
    """One job's custody of a claimed (or warm) pod."""

    lease: Any  # RunPodLease
    claim: Claim
    state: RemoteRun
    custody: Mapping[str, Any]
    warm: bool
    released: bool = False
    #: The host owns the finalizer; the lease stays active until its reset completes.
    cleanup_pending: bool = False
    #: The job's run directory and detached job directory, removed by the reset.
    run_dir: str | None = None
    job_dir: str | None = None
    node_ids: frozenset[str] = frozenset()
    #: Node class / input names the submitted graph itself uses (never values).
    node_names: frozenset[str] = frozenset()
    #: This job's phase-timing collector (``astrid.core.execution.phase_timing``), if the host supplied one.
    timing: Any = None
    #: What release decided, for the failure receipt: the exact-release reason, and whether the pod was kept.
    release_reason: str | None = None
    kept: bool | None = None
    # Runtime metadata attached during machine execution and settlement.
    unsafe_job_stop: bool = False
    failure_diagnostic: Mapping[str, Any] | None = None
    failure_exit_code: int | None = None
    failure_logs: Mapping[str, Any] | None = None
    failure_verification: Mapping[str, Any] | None = None
    failure_progress_phase: str | None = None
    failure_install_receipt: str | None = None
    expires_at: float | None = None
    cost_usd: float | None = None
    preparation_state: str | None = None
    policy_notice: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        # One shared meter: this job's collector counts every operation its ops make.
        try:
            if self.timing is not None:
                self.claim.ops.meter = self.timing
        except Exception:  # noqa: BLE001 - telemetry must never fail a claim
            pass


@dataclass
class MachineRun:
    lease: MachineLease
    job_id: str
    directory: str
    remote_root: str
    progress_path: Path
    scratch: Path
    progress: list[dict[str, Any]] = field(default_factory=list)
    state: str = "running"
    task_id: str | None = None
    attempt_id: str | None = None
    #: The same host callback used during start, also checked during polling.
    cancelled: Callable[[], bool] | None = None
    #: The pod host's retained child served this job (SP-3), so its ``result.json``
    #: is that admitted task's own settlement record, not the local run's result.
    retained: bool = False


@contextmanager
def _cancellable(
    lease: MachineLease, cancelled: Callable[[], bool] | None,
) -> Iterator[Callable[[], None]]:
    """Interrupt work with the host's callback, then restore transport for cleanup."""
    from astrid.core.execution.machine_run import MachineRunCancelled

    def check_cancelled() -> None:
        if cancelled is not None and cancelled():
            raise MachineRunCancelled("generation cancelled during remote machine work")

    original_ops = lease.claim.ops
    try:
        check_cancelled()
        factory = getattr(original_ops, "cancellable", None)
        if cancelled is not None and factory is not None:
            lease.claim.ops = factory(cancelled)
        yield check_cancelled
        check_cancelled()
    except BaseException as error:
        if not isinstance(error, MachineRunCancelled):
            # A launch may have committed but lost its acknowledgement while
            # the abort arrived. Release reconciles the durable exact job id.
            check_cancelled()
        raise
    finally:
        lease.claim.ops = original_ops


class _ReturnArchive:
    """The job's unpacked return archive, addressed exactly like the pod transport.

    ``_fetch_verified`` and the failure-log reader ask for the pod's remote
    paths; the bytes come from the one archive the job built, so the controller's
    custody checks are unchanged and a completed job costs one exchange.
    """

    def __init__(self, root: Path, remote_root: str, meter: Any = None) -> None:
        self.root = Path(root)
        self.remote_root = remote_root.rstrip("/")
        self.meter = meter

    def _count(self, name: str, n: int = 1) -> None:
        """Keep the job's one meter: the archive served these bytes."""
        if self.meter is not None:
            try:
                self.meter.count(name, n)
            except Exception:  # noqa: BLE001 - a count must never fail a read
                pass

    def get(self, remote: str, local: Path) -> None:
        name = str(remote)
        if not name.startswith(self.remote_root + "/"):
            raise MachineError(f"the return archive cannot serve {name!r}")
        relative = Path(name[len(self.remote_root) + 1:])
        if relative.is_absolute() or ".." in relative.parts:
            raise MachineError(f"the return archive cannot serve {name!r}")
        source = self.root / relative
        if not source.is_file():
            raise MachineError(f"the return archive does not carry {name!r}")
        target = Path(local)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def _job_manifest_rows(entry: str | None, values: Any, *, mode: str | None = None,
                       execution: Mapping[str, Any] | None = None) -> tuple[Mapping[str, Any], ...]:
    """The job's model manifest rows: the entry's requirements, as align() reads them on the pod."""
    from astrid.core.generation import entries as catalog

    if not entry or entry == "workflow":
        from astrid.packs.vibecomfy.shared.bundle_inputs import staged_workflow_path

        execution = execution or {}
        with staged_workflow_path(**{name: execution.get(name) for name in
                                     ("workflow", "python", "companion", "source")}) as (path, _):
            workflow = catalog._load_entry_workflow({"bundle": str(path)})
            return tuple(catalog.requirements({"workflow": workflow}, values).get("models", ()))

    described = catalog.find_entry(entry)
    if described is None:
        from astrid.core.model_catalog.registry import ModelRegistry

        model = ModelRegistry.load_default().get(entry)
        selected_mode = mode or (next(iter(model.modes)) if len(model.modes) == 1 else None)
        selected = model.modes.get(selected_mode)
        backend = selected.backends.get("local") if selected is not None else None
        if backend is None or not backend.template:
            raise MachineError(f"entry {entry!r} has no local workflow for mode {selected_mode!r}")
        from astrid.core.generation.backends.vibecomfy import _load_pinned_catalog_workflow

        described = {"workflow": _load_pinned_catalog_workflow(backend)}
    return tuple(catalog.requirements(described, values).get("models", ()))


class RunPodMachine:
    """``claim``/``start``/``poll``/``cancel``/``fetch``/``release`` for one host-owned adapter.

    The registered contribution (``MACHINE``) has no adapter; the host builds one
    per retained provider owner with ``for_host``.
    """

    def __init__(self, adapter: Any = None, *, begin: Callable[[Any], None] | None = None,
                 done: Callable[[Any], None] | None = None,
                 observe_mounts: Callable[[str, str], Mapping[str, Any]] | None = None) -> None:
        self.adapter = adapter
        self._begin, self._done = begin, done
        self._observe_mounts = observe_mounts
        self._register_cleanup: Callable[[Callable[[bool], None]], None] | None = None

    def for_host(self, adapter: Any, *, begin: Callable[[Any], None], done: Callable[[Any], None],
                 observe_mounts: Callable[[str, str], Mapping[str, Any]] | None = None) -> "RunPodMachine":
        return type(self)(adapter, begin=begin, done=done,
                          observe_mounts=observe_mounts or getattr(adapter, "observe_mounts", None))

    def defer_cleanup(self, register: Callable[[Callable[[bool], None]], None]) -> None:
        """Let the host run verified cleanup after its terminal publication.

        The finalizer receives whether publication was confirmed. An unknown
        outcome releases the exact pod instead of resetting it for warm reuse.
        Direct machine callers keep the synchronous release contract.
        """
        self._register_cleanup = register

    def failure_recorder(self, job: Any, machine_of: Callable[[], Mapping[str, Any] | None],
                         timing: Any) -> Callable[[Mapping[str, Any]], None]:
        """Build this provider's post-release failure callback for the host."""
        from .failure_receipt import recorder

        return recorder(job, machine_of, timing)

    def _require(self) -> Any:
        if self.adapter is None:
            raise MachineError("the runpod machine has no host-owned lease owner")
        return self.adapter

    def entry_refusal(self, entry: str | None) -> str | None:
        """Check local shipping declarations without an owner or provider call."""
        return unshipped_entry_reason(entry)

    def release_after_storage_refusal(self, machine_id: str, operation_id: str) -> Path:
        """Release the exact retained lease after local Runtime storage admission fails.

        The CLI resolves the account's canonical claim journal and hands the
        request to the owner already holding that account lock. It never opens
        another provider owner or performs provider calls itself.
        """
        from .release_control import request_release
        from .target_selection import canonical_claim_path, read_runpod_preferences
        from .worker_preparation import _validate_completed_release

        if (not isinstance(machine_id, str) or not machine_id.strip()
                or not isinstance(operation_id, str) or not re.fullmatch(r"[0-9a-f]{32}", operation_id)):
            raise MachineError("storage refusal release requires an exact machine and operation identity")
        preferences = read_runpod_preferences()
        path = canonical_claim_path(preferences.provider_account_ref)
        record = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(record, dict) or record.get("provider_account_ref") != preferences.provider_account_ref
                or record.get("operation_id") != operation_id or record.get("pod_id") != machine_id):
            raise MachineError("current RunPod custody differs from the storage refusal; release refused")
        response = request_release(path, operation_id, machine_id)
        completed = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(completed, dict) or completed.get("operation_id") != operation_id
                or completed.get("pod_id") != machine_id or completed.get("state") != "cleanup_complete"
                or response.get("operation_id") != operation_id or response.get("pod_id") != machine_id
                or response.get("state") != "cleanup_complete" or response.get("journal_path") != str(path)):
            raise MachineError("retained RunPod owner did not confirm the exact completed release")
        _validate_completed_release(completed)
        return path

    # -- claim ---------------------------------------------------------------

    def claim(self, job: Any, *, cancelled: Callable[[], bool] | None = None) -> MachineLease:
        """Attach ``job`` to a claimed pod; retain only verified preparation."""
        from astrid.core.generation.interfaces import RunPodPreparationRequest
        from astrid.packs.vibecomfy.shared.bundle_inputs import staged_workflow_path

        from .adapter import prevalidate_task
        from .generation import prepare_retained_generation
        from .target_selection import PaidSelectionError

        adapter = self._require()
        policy, inputs = job.policy, job.inputs
        reason = unshipped_entry_reason(job.entry)
        if reason is not None:
            # Before the claim: the pod only gets the pinned source tuple and this job directory.
            raise MachineError(reason)
        prevalidate_task(dict(policy), dict(inputs), scratch=job.scratch)
        owner = adapter.lease_owner
        if policy.get("kind") != KIND or policy.get("engine") != adapter.installation.engine:
            raise PaidSelectionError("target policy differs from the retained owner")
        pinned = policy.get("machine")

        def check_pin():
            if pinned is None:
                return
            record = owner.selection._read()
            lease = record.get("lease", {}) if record else {}
            live = ([record["pod_id"]] if record and record.get("state") == "claimed"
                    and lease.get("state") in {"active", "idle"}
                    and owner.clock() < lease.get("paid_expires_at", 0)
                    and (lease["state"] != "idle" or owner.clock() < lease.get("idle_expires_at", 0))
                    and record.get("pod_id") else [])
            if pinned not in live:
                ended = next((row for row in lease_rows(owner) if row["id"] == pinned), None)
                reason = f" (ended: {ended['ended']})" if ended and ended.get("ended") else ""
                raise PaidSelectionError(f"no live runpod lease for machine {pinned!r}{reason}; "
                                         f"live leases: {', '.join(live) or 'none'}")

        check_pin()
        consent = owner.job_limits(job.invocation_id, consent=tuple(policy.get("consent", ())))
        # Observe only after local admission: absent or expired claims never
        # reach the provider. Preserve the detailed pin diagnostic if it ended.
        owner.observe_liveness(observe=getattr(adapter, "observe_pod", None))
        check_pin()
        values = json.loads(inputs.get("workflow_inputs") or "{}")
        # The volume is sized by this job's manifest rows (the list align fetches on the pod), not the lock.
        manifest_rows = _job_manifest_rows(job.entry, values, mode=job.mode, execution=inputs)
        acquired: list[Any] = []

        timing = getattr(job, "timing", None)

        def on_acquired(lease: Any) -> None:
            acquired.append(lease)
            _stamp(timing, "claimed_at")
            _stamp(timing, "preparation_started_at")
            if self._begin is not None:
                self._begin(lease)

        def annotate_claim_failure(error: BaseException) -> None:
            if not acquired:
                return
            record = owner.selection._read() or {}
            info = record.get("lease") or {}
            failure = {
                "id": record.get("pod_id"), "lease": record.get("operation_id"),
                "generation": info.get("generation"), "device": record.get("gpu_type"),
                "after": ("released" if record.get("state") == "cleanup_complete" else
                          "kept" if info.get("state") == "idle" else "unknown"),
                "release_reason": info.get("ended") or info.get("release_reason") or "preparation_failed",
                "expires_at": info.get("idle_expires_at"),
                "cost_usd": record.get("estimated_cost_usd", 0) + max(0, owner.clock() - info.get("accounted_at", info.get("started_at", owner.clock()))) * info.get("hourly_usd", 0) / 3600,
                "preparation_state": (info.get("preparation") or {}).get("state"),
            }
            setattr(error, "machine_failure", failure)

        with staged_workflow_path(workflow=None, python=inputs["python"], companion=inputs["companion"],
                                  source=inputs["source"], scratch=job.scratch) as (workflow, _):
            request = RunPodPreparationRequest({"engine": adapter.installation.engine},
                                               workflow.with_name("source.json"), workflow, values,
                                               consent.consent, consent.max_usd, consent.deadline)
            owner.selection.wait_hook = lambda: _stamp(timing, "capacity_wait_started_at")
            try:
                prepared = prepare_retained_generation(
                    request, consent=consent, lease_owner=owner, placement=adapter.placement,
                    installation=adapter.installation, validate=adapter.validate,
                    requested_idle_seconds=min(policy.get("idle_timeout_s", consent.idle_seconds),
                                               consent.idle_seconds), on_acquired=on_acquired,
                    entry=None, pod_ready=True, observe_mounts=self._observe_mounts,
                    manifest_rows=manifest_rows,
                    **({"cancelled": cancelled} if cancelled is not None else {}),
                )
                _stamp(timing, "preparation_ended_at")
                for step in prepared.state.steps:
                    if step.get("step") == "attestation":
                        _attestation_timing(timing, step["status"], step.get("reason", "unavailable"))
                if timing is not None:
                    try:
                        timing.paid_started_at = float(prepared.lease.claim["lease"]["started_at"])
                    except Exception as exc:  # noqa: BLE001 - optional metadata or failed preparation must not bypass exact cleanup.
                        logging.getLogger(__name__).debug(
                            "Could not record paid start for job %s (%s)", job.invocation_id,
                            type(exc).__name__, exc_info=True)
                adapter.placement.begin_execution(deadline_seconds=(
                    prepared.lease.claim["lease"]["paid_expires_at"] - owner.clock()))
            except BaseException as exc:
                if acquired:
                    context = {"acquired": True, "preparation_job": False}
                    setattr(exc, "claim_context", context)
                    try:
                        # Read by the failure receipt: a bootstrap/install job was started if it was checkpointed.
                        journal = owner.selection._read() or {}
                        context["preparation_job"] = bool(
                            ((journal.get("lease") or {}).get("preparation") or {}).get("job"))
                    except Exception:  # noqa: BLE001 - receipt: metadata failure must not interrupt cleanup or the original error
                        _logger.debug("Could not annotate the preparation job context", exc_info=True)
                        pass
                    # Only a fully attested preparation can be reused. Failure
                    # before or during installation leaves unknown pod state.
                    self._finish(acquired[0])
                    try:
                        with owner.lock:
                            record = owner.preparation_claim(acquired[0])
                            preparation = record["lease"].get("preparation") or {}
                            safe = (not owner.closed and preparation.get("state") in {"prepared", "stale_after_failure"}
                                    and (preparation.get("state") == "stale_after_failure" or isinstance(preparation.get("installed"), dict))
                                    and record.get("pod_id") == acquired[0].claim.get("pod_id"))
                    except Exception:  # noqa: BLE001 - custody: any unverified preparation must still reach exact release
                        _logger.debug("Could not verify preparation custody", exc_info=True)
                        safe = False
                    if safe:
                        from .failure_diagnostics import host_summary
                        try:
                            owner.settle(acquired[0], outcome="failed",
                                         failure=host_summary(exc, stage=(
                                             failure_stage(exc, phase="claim")[0]
                                             if preparation.get("state") == "stale_after_failure" else "preparation")))
                        except Exception:  # noqa: BLE001 - custody: any settlement failure must still release the exact pod
                            _logger.debug("Preparation settlement failed; releasing the exact pod", exc_info=True)
                            owner.release(reason="preparation_settlement_unverified",
                                          _expected_operation=acquired[0].operation_id,
                                          expected_machine_id=acquired[0].claim.get("pod_id"))
                            raise
                    else:
                        from .failure_diagnostics import host_summary
                        try:
                            owner.note_failed_job(acquired[0], host_summary(exc, stage="preparation"))
                        except Exception:  # noqa: BLE001 - custody: diagnostic failure must not prevent exact release
                            _logger.debug("Could not record the failed preparation", exc_info=True)
                            pass
                        try:
                            owner.release(reason="preparation_unverified",
                                          _expected_operation=acquired[0].operation_id,
                                          expected_machine_id=acquired[0].claim.get("pod_id"))
                        except BaseException as cleanup_error:
                            annotate_claim_failure(cleanup_error)
                            raise
                else:
                    # acquire failed before on_acquired. Its locked failure
                    # snapshot names only an exact journal-created pod; this
                    # caller is outside generation's preparation lock.
                    identity = getattr(exc, "release_identity", None)
                    if identity is not None:
                        owner.release(reason="custody_changed", _expected_operation=identity[0],
                                      expected_machine_id=identity[1])
                annotate_claim_failure(exc)
                raise
            finally:
                owner.selection.wait_hook = None
        from .reuse_policy import saved_policy_notice

        return MachineLease(prepared.lease, prepared.claim, prepared.state, prepared.custody, prepared.reused,
                            timing=timing, policy_notice=saved_policy_notice(prepared.lease.claim))

    def describe(self, lease: MachineLease) -> dict[str, Any]:
        """Which machine runs this job: recorded on the attempt when the machine is claimed."""
        record = lease.lease.claim
        return {"placement": KIND, "machine": "runpod.runpod", "id": lease.claim.pod_id,
                "lease": lease.lease.operation_id, "generation": lease.lease.generation,
                "device": lease.custody.get("gpu_type") or record.get("gpu_type"), "warm": lease.warm,
                **({"policy_notice": lease.policy_notice} if lease.policy_notice is not None else {}),
                "idle_timeout_s": record["lease"]["idle_seconds"]}

    # -- start ---------------------------------------------------------------

    def start(self, lease: MachineLease, job: Any, *,
              cancelled: Callable[[], bool] | None = None) -> MachineRun:
        """Ship the job directory, checkpoint the job id, then start the pod-side command."""
        with _cancellable(lease, cancelled) as check_cancelled:
            return self._start(lease, job, cancelled=cancelled, check_cancelled=check_cancelled)

    def _start(self, lease: MachineLease, job: Any, *, cancelled: Callable[[], bool] | None,
               check_cancelled: Callable[[], None]) -> MachineRun:
        if job.policy.get("kind", KIND) != KIND:
            raise MachineError("job placement differs from the RunPod machine")
        body = job.worker_document()
        admission = body.get("admission")
        files = {key: Path(str(value)) for key, value in job.inputs.items() if key in job.files}
        for name, local in files.items():
            check_cancelled()
            if local.is_symlink() or not local.is_file():
                raise MachineError(f"job input {name!r} is not a regular file")
            if admission and sha256_file(local) != admission["input_identity"][name]:
                raise MachineError(f"job input {name!r} differs from its admitted digest")
        adapter = self._require()
        placement, state, ops = adapter.placement, lease.state, lease.claim.ops
        run_id = uuid.uuid4().hex
        remote_root = f"{RUNS_ROOT}/{run_id}"
        check_cancelled()
        staging = Path(job.scratch) / "machine"
        staging.mkdir(parents=True, exist_ok=True)

        # One handoff archive replaces the per-file uploads: its directory entries
        # replace the job-directory exec (Plan 132 CT-11a, re-derived from R17 CT-4).
        members: list[tuple[str, Path]] = []

        # Keep each job's existing input paths. Only immutable content identities cross jobs,
        # scoped to this paid claim and verified on the pod before a member is skipped from the
        # archive (Plan 132 CT-10 on R19).
        def _remote_input(name: str, local: Path) -> str:
            return f"in/{name}{''.join(local.suffixes)[-16:]}"

        for name, local in sorted(files.items()):
            check_cancelled()
            if name == "entry_inputs":
                continue  # this controller-side envelope becomes the job's public inputs below
            remote = f"{remote_root}/{_remote_input(name, local)}"
            if admission:
                admission["file_sha256"][remote] = admission["input_identity"][name]
            body["execution"][name] = remote
            members.append((_remote_input(name, local), local))
        if job.entry and "entry_inputs" in files:
            from astrid.core.generation.job_inputs import read_archive
            def ship(local):
                check_cancelled()
                remote = f"{remote_root}/in/entry-{local.name}"
                if admission:
                    admission["file_sha256"][remote] = sha256_file(local)
                members.append((f"in/entry-{local.name}", local))
                return remote
            archive = files["entry_inputs"]
            body["inputs"] = read_archive(archive, staging / "entry-inputs", map_file=ship)
            if admission and sha256_file(archive) != admission["input_identity"]["entry_inputs"]:
                raise MachineError("job entry inputs changed during staging")
        # Every input the handoff carries is named by content: its digest is the only identity
        # that crosses jobs, so a still the pod already holds under that digest is restored as
        # this job's private copy instead of crossing the wire again. A changed still, a pod
        # without the bytes (a reset or cold pod) and a failed restore each upload as today.
        cache_root = f"{RUNS_ROOT}/.inputs/{lease.lease.operation_id}"
        input_rows = [{"path": name, "sha256": sha256_file(local), "size": local.stat().st_size}
                      for name, local in members]
        ready = any(step.get("step") == "pod_ready" and step.get("status") == "ready"
                    for step in state.steps)
        reused = (placement.reuse_inputs(state, remote_root, cache_root, input_rows)
                  if input_rows and lease.warm and ready else set())
        store_rows = [row for row in input_rows if row["path"] not in reused]
        members = [member for member in members if member[0] not in reused]
        from astrid.core.generation.settings import model_trust_unchanged

        body["generation_settings"] = {"models": {"trust_unchanged": model_trust_unchanged()}}
        # A job whose own admission names a retained generation session is served
        # by the pod host's warm child: the document carries the tuple the host
        # reads (and the pod command admits under the job's stored key), and the
        # command below hands the job over instead of running it. Absent — every
        # job today — keeps the verified cold route. The tuple is part of the
        # pinned document, so the worker digest still binds it.
        session = retained_generation_session(job.policy)
        if session is not None:
            body[GENERATION_SESSION_KEY] = session
        record = lease.lease.claim
        size, mount = record.get("network_volume_size_gb"), record.get("volume_mount_path")
        if (record.get("network_volume_id") and type(size) is int and size > 0
                and isinstance(mount, str) and mount.startswith("/")):
            body["storage_volume"] = {"id": record["network_volume_id"], "size_gb": size,
                                      "mount_path": mount}
        local_job = staging / JOB_NAME
        # Pin the controller's in-memory document before transport can touch it.
        expected_digest = job.worker_digest(body)
        local_job.write_text(json.dumps(body, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        from .failure_diagnostics import graph_facts
        lease.node_ids, lease.node_names = graph_facts(job.inputs.get("source"))
        members.append((JOB_NAME, local_job))
        check_cancelled()
        # The active pack selection and the user entry ship with the job; the
        # pod-side run resolves its entry from them only.
        archive, selection = build_selection(job.entry, staging)
        members.append((SELECTION_NAME, archive))

        handoff = staging / "job-inputs.tar"
        remote_handoff = f"{remote_root}/{handoff.name}"
        try:
            # Media is already compressed. Stream one archive with the same member
            # paths and job envelope, then let the pod upload verify its digest.
            with tarfile.open(handoff, "w", dereference=True) as payload:
                for directory in ("in", "out"):
                    info = tarfile.TarInfo(directory)
                    info.type, info.mode = tarfile.DIRTYPE, 0o755
                    payload.addfile(info)
                for name, local in members:
                    check_cancelled()
                    if Path(name).is_absolute() or ".." in Path(name).parts:
                        raise MachineError(f"unsafe job input path {name!r}")
                    if local.is_symlink() or not local.is_file():
                        raise MachineError(f"job input {name!r} is not a regular file")
                    with local.open("rb") as stream:
                        info = payload.gettarinfo(fileobj=stream, arcname=name)
                        info.uid = info.gid = 0
                        info.uname = info.gname = "root"
                        info.mode = 0o600
                        payload.addfile(info, stream)
            check_cancelled()
            # put creates its parent directory and waits for pod-side digest verification.
            placement._put_checked(state, handoff, remote_handoff)
            check_cancelled()
        finally:
            handoff.unlink(missing_ok=True)
            archive.unlink(missing_ok=True)
        lease.state.note("selection", "shipped", packs=[row["pack_id"] for row in selection["packs"]],
                         entries=[row["id"] for row in selection["entries"]])
        # Extract inside the existing detached start: before the cache store and
        # before the entry check, on the prepared connection.
        command = (f"tar -xf {shlex.quote(remote_handoff)} -C {shlex.quote(remote_root)} || exit 3\n"
                   f"rm -f {shlex.quote(remote_handoff)} || exit 3\n")
        if store_rows:
            command += input_cache_command("store", remote_root, cache_root, store_rows) + " || exit 3\n"
        active_job = {"run_id": run_id, "task": job.task_id, "attempt": job.attempt_id}
        # The checkpointed identity is durable before the command is built, so the
        # warm route's one frame is named for the exact detached job it belongs to.
        job_id = uuid.uuid4().hex
        if session is not None:
            command += generation_admission_command(remote_root, active_job=active_job, job_id=job_id)
        else:
            command += generation_command(job.entry, remote_root, mode=job.mode, active_job=active_job)
        command = f"export {job.WORKER_DIGEST_ENV}={expected_digest}\n{command}"
        lease.run_dir = remote_root
        check_cancelled()
        # The exact detached identity is durable before launch; a lost ACK never
        # invents or retries another job, and recover() can cancel this one.
        self._checkpoint(lease, {"id": job_id, "state": "starting"})
        started = ops.job_start(command, job_id=job_id)
        check_cancelled()
        if started.get("id") != job_id:
            raise MachineError("detached job differs from the checkpointed job custody")
        self._checkpoint(lease, {"id": job_id, "state": "running"})
        _stamp(getattr(lease, "timing", None), "job_started_at")
        lease.job_dir = str(started.get("dir") or "") or None
        state.note("job", "started", job_id=job_id)
        return MachineRun(lease, job_id, str(started.get("dir") or ""), remote_root,
                          Path(job.progress_path), staging, task_id=job.task_id, attempt_id=job.attempt_id,
                          cancelled=cancelled, retained=session is not None)

    # -- poll ----------------------------------------------------------------

    def poll(self, run: MachineRun) -> dict[str, Any]:
        """One status read, then copy the job's progress file into the local attempt's."""
        with _cancellable(run.lease, run.cancelled):
            adapter = self._require()
            adapter.placement._check_deadline("job poll")
            record = run.lease.claim.ops.job_poll(run.job_id)
            progress = self._copy_progress(run)
            state = record.get("state")
            timing = getattr(run.lease, "timing", None)
            if timing is not None and isinstance(progress, Mapping):
                try:
                    timing.pod_phase(progress.get("phase"))
                except Exception:  # noqa: BLE001 - timing: optional telemetry must never fail polling
                    _logger.debug("Could not record the remote job phase", exc_info=True)
            if state == "exited":
                _stamp(timing, "job_ended_at", first=True)
                run.state = "exited"
            elif state in {"missing", "cancelled"}:
                run.state = str(state)
            return {"state": run.state, "exit_code": record.get("exit_code"), "progress": progress}

    def _copy_progress(self, run: MachineRun) -> dict[str, Any] | None:
        landing = run.scratch / ("progress-" + run.job_id + ".json")
        try:
            run.lease.claim.ops.get(f"{run.remote_root}/{PROGRESS_NAME}", landing)
        except Exception:  # noqa: BLE001 - progress: any transfer failure must preserve best-effort polling
            _logger.debug("Could not copy remote job progress", exc_info=True)
            return None  # the run has not written a phase yet
        try:
            if landing.is_symlink() or landing.stat().st_size > MAX_PROGRESS_BYTES:
                return None
            payload = json.loads(landing.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        finally:
            landing.unlink(missing_ok=True)
        if not isinstance(payload, Mapping):
            return None
        progress = {str(key): value for key, value in payload.items() if str(key) in PROGRESS_KEYS}
        if not progress:
            return None
        # Same file the local child writes; the host already sends it in its heartbeat.
        partial = run.progress_path.with_name(run.progress_path.name + ".machine")
        partial.write_text(json.dumps(progress, sort_keys=True), encoding="utf-8")
        os.replace(partial, run.progress_path)
        if not run.progress or run.progress[-1] != progress:
            run.progress.append(progress)
        return progress

    # -- cancel --------------------------------------------------------------

    def cancel(self, run: MachineRun) -> dict[str, Any]:
        """Stop the remote job and checkpoint its verified stop."""
        stopped = run.lease.claim.ops.job_cancel(run.job_id)
        if stopped.get("id") == run.job_id and stopped.get("state") in {"exited", "cancelled"}:
            self._checkpoint(run.lease, {"id": run.job_id, "state": stopped["state"]})
            run.state = "cancelled"
        else:
            run.lease.unsafe_job_stop = True
            raise MachineError("exact remote job stop could not be verified")
        return dict(stopped)

    # -- fetch ---------------------------------------------------------------

    def fetch(self, run: MachineRun, destination: Path) -> dict[str, Any]:
        """Copy the job's ``out`` directory back, every file against the pod's digest manifest."""
        try:
            return self._fetch(run, destination)
        except Exception as failure:  # noqa: BLE001 - every host refusal keeps its evidence
            run.lease.failure_progress_phase = next(
                (row.get("phase") for row in reversed(run.progress) if row.get("phase")), None)
            if getattr(run.lease, "failure_verification", None) is None:
                reason = getattr(failure, "reason", None)
                run.lease.failure_verification = {
                    "outcome": "not_observed",
                    **({"reason": reason.as_dict()} if isinstance(reason, Reason) else {}),
                }
            if getattr(run.lease, "failure_logs", None) is None:
                try:
                    run.lease.failure_logs = self._collect_fetch_failure_logs(run, destination)
                except Exception as log_error:  # noqa: BLE001 - keep the original refusal
                    run.lease.failure_logs = {"unavailable": type(log_error).__name__}
            raise

    def _fetch(self, run: MachineRun, destination: Path) -> dict[str, Any]:
        """Read the completed job and checkpoint its verified output."""
        adapter = self._require()
        placement, state, ops = adapter.placement, run.lease.state, run.lease.claim.ops
        record = ops.job_poll(run.job_id)
        self._checkpoint(run.lease, {"id": run.job_id, "state": "exited"})
        timing = getattr(run.lease, "timing", None)
        _stamp(timing, "job_ended_at", first=True)
        _stamp(timing, "collection_started_at")
        from .failure_diagnostics import parse_frame
        failed = type(record.get("exit_code")) is not int or record["exit_code"] != 0
        # The job's one return exchange: the archive the pod built at the end of
        # the run carries its report, its result document, the wrapped inventory
        # and the files the result manifest declares. Every read below is local.
        archive = self._read_return_archive(ops, run)
        try:
            stdout = (archive.root / REPORT_NAME).read_text(encoding="utf-8", errors="replace")
        except OSError:
            _logger.debug("Could not read the remote job's report", exc_info=True)
            if failed:
                raise MachineError("remote failure diagnostic unavailable") from None
            raise
        if failed:
            diagnostic = parse_frame(stdout, node_ids=getattr(run.lease, "node_ids", frozenset()),
                                     node_names=getattr(run.lease, "node_names", frozenset()))
            run.lease.failure_diagnostic = diagnostic
            exit_code = record.get("exit_code")
            safe_exit = exit_code if type(exit_code) is int and -255 <= exit_code <= 255 else "unknown"
            run.lease.failure_exit_code = safe_exit if type(safe_exit) is int else None
            run.lease.failure_logs = self._fetch_failure_logs(archive, run, stdout, destination)
            _stamp(timing, "collection_ended_at")
            from astrid.core.generation.model_storage import storage_refusal_message
            needed, free = diagnostic.get("needed_bytes"), diagnostic.get("free_bytes")
            if diagnostic["code"] == "insufficient_storage" and type(needed) is int and type(free) is int:
                refusal = MachineError(storage_refusal_message(needed, free, getattr(run, "task_id", "<task>")), code="insufficient_storage")
                setattr(refusal, "details", {"needed_bytes": needed, "free_bytes": free})
                raise refusal
            raise MachineError(f"remote generation failed (exit {safe_exit}; "
                               f"category={diagnostic['category']}; code={diagnostic['code']})")
        lines = stdout.splitlines()
        from .attestation import MARK
        for line in lines:
            if line.startswith(MARK) and len(line) <= 512:
                try:
                    observed = json.loads(line[len(MARK):])
                    _attestation_timing(timing, observed["decision"], observed["reason"])
                except (ValueError, KeyError, TypeError):
                    pass
        result_line = next((line for line in lines if line.startswith(RESULT_MARK)), None)
        manifest_line = next((line for line in lines if line.startswith(MANIFEST_MARK)), None)
        if result_line is None or manifest_line is None:
            raise MachineError("remote job did not report a result and manifest digest")
        try:
            result = json.loads(result_line[len(RESULT_MARK):])
        except ValueError:
            raise MachineError("remote result is not JSON") from None
        if run.retained:
            # A warm job's success is the admitted task's own settlement, never the
            # job's exit code: the shell job exits zero as soon as the host wrote a
            # result, including a refused admission or an outcome the host could not
            # observe (SP-42). Fail before anything is installed or the pod is kept.
            self._require_completed_admission(result)
        placement._check_deadline("fetch")
        logs_unavailable: dict[str, str] = {}
        not_fetched: list[dict[str, Any]] = []
        files = self._fetch_verified(archive, f"{run.remote_root}/out", destination, run.scratch,
                                     manifest_line[len(MANIFEST_MARK):].strip(),
                                     logs_unavailable=logs_unavailable, not_fetched=not_fetched)
        self._checkpoint_installed(run, files)
        state.note("fetch", "done", files=len(files))
        _stamp(timing, "collection_ended_at")
        pid = str(record.get("pid") or "").strip()
        return {"files": files, "result": result if isinstance(result, Mapping) else {},
                "not_fetched": not_fetched,
                **({"logs_unavailable": logs_unavailable} if logs_unavailable else {}),
                **({"policy_notice": run.lease.policy_notice} if run.lease.policy_notice is not None else {}),
                "manifest_sha256": manifest_line[len(MANIFEST_MARK):].strip(),
                "progress": list(run.progress),
                # The remote detached job's own process evidence (its pid on the pod).
                "process_id": int(pid) if pid.isdigit() else None, "returncode": 0}

    @staticmethod
    def _require_completed_admission(result: Any) -> None:
        """Report a warm job's result only from its admitted task's own settlement.

        Over the retained route the pod host writes the job's ``result.json`` from
        the admitted task's terminal record (``admitted_job.result_document``), and
        the job's own command echoes it after ``RESULT_MARK``. Only ``completed`` is
        a result: a task that settled ``failed`` and a task whose outcome is
        ``unknown`` — the host never answered within the transport deadline, or the
        Runtime refused the admission — are each a failure of this job, so nothing
        is installed and the caller's receipt names it. An unknown outcome is never
        retried by the machine: reconcile the one admission's request key, and only
        positive evidence that nothing was queued permits a new job (SP-42).
        """
        status = result.get("status") if isinstance(result, Mapping) else None
        if isinstance(status, str) and status.lower() == "completed" and result.get("ok") is True:
            return
        error = result.get("error") if isinstance(result, Mapping) else None
        detail = status if isinstance(status, str) and status.strip() else "no settlement record"
        if isinstance(error, str) and error.strip():
            detail = f"{detail}: {error}"
        if isinstance(status, str) and status.lower() == "unknown":
            raise MachineError(f"the admitted task did not settle ({detail}); "
                               "reconcile it and never resubmit")
        raise MachineError(f"the admitted task did not complete ({detail})")

    @staticmethod
    def _read_return_archive(ops: Any, run: MachineRun) -> _ReturnArchive:
        """The job's whole return path: one ``get`` of its archive, then unpack it.

        The archive is the one exchange the pod built at the end of the run; a
        member the pod could not build is absent, and a read of it fails closed
        exactly as the per-file transport did.
        """
        scratch = Path(run.scratch) / "return"
        scratch.mkdir(parents=True, exist_ok=True)
        archive = scratch / RETURN_ARCHIVE_NAME
        ops.get(f"{run.remote_root}/{RETURN_ARCHIVE_NAME}", archive)
        unpacked = scratch / "unpacked"
        unpacked.mkdir(exist_ok=True)
        try:
            with tarfile.open(archive) as payload:
                for member in payload.getmembers():
                    name = Path(member.name)
                    if not member.isfile() or name.is_absolute() or ".." in name.parts:
                        continue
                    source = payload.extractfile(member)
                    if source is None:
                        continue
                    target = unpacked / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with source, target.open("wb") as stream:
                        shutil.copyfileobj(source, stream)
        finally:
            archive.unlink(missing_ok=True)
        return _ReturnArchive(unpacked, run.remote_root, getattr(ops, "meter", None))

    def _collect_fetch_failure_logs(self, run: MachineRun, destination: Path) -> dict[str, Any]:
        """Collect host-refusal evidence before reset, within cancellable paid time."""
        owner = self._require().lease_owner
        observer_key = None
        ops = None
        try:
            started = time.monotonic()
            with owner.lock:
                current = owner.preparation_claim(run.lease.lease)
                remaining = current["lease"]["paid_expires_at"] - owner.clock()
                deadline = started + min(120, remaining)
                if remaining <= 0:
                    return {"unavailable": "paid_limit_exhausted"}
                observer_key, abort_event = owner.begin_failure_observation(
                    run.lease.lease, run.lease.claim.pod_id)
            original_ops = run.lease.claim.ops
            bounded = getattr(original_ops, "bounded", None)
            if bounded is None:
                return {"unavailable": "checkpoint_observer_unavailable"}
            transport_deadline = getattr(original_ops, "deadline", None)
            if transport_deadline is not None:
                deadline = min(deadline, transport_deadline)
            ops = bounded(deadline, abort_event=abort_event)
            return self._fetch_failure_logs(ops, run, "", destination)
        except Exception as exc:  # noqa: BLE001 - evidence must never mask the original refusal
            return {"unavailable": type(exc).__name__}
        finally:
            try:
                unreaped = getattr(ops, "unreaped_child", None)
                if ops is not None and unreaped is not None:
                    # If fencing itself fails, release still sees this exact
                    # handle through the lease's existing observer cleanup.
                    run.lease.claim.ops = ops
                    owner.fence_unreaped_observer(run.lease.lease, run.lease.claim.pod_id, unreaped)
                    run.lease.claim.ops = original_ops
            finally:
                if observer_key is not None:
                    owner.end_failure_observation(observer_key)

    def _fetch_failure_logs(self, ops: Any, run: MachineRun, stdout: str, destination: Path) -> dict[str, Any]:
        """Bring the failed job's declared logs back, digest-verified, before the reset.

        The logs digest normally sits in the stdout tail already read; when it
        does not (an oversized tail), one bounded grep reads just that marker
        line. Never masks the job's failure: any problem is recorded as
        ``{"unavailable": <exception type>}`` and the original error is raised.
        """
        try:
            line = _last_marked(stdout, LOGS_MANIFEST_MARK)
            if line is None and getattr(run, "directory", None) and hasattr(ops, "exec"):
                command = f"grep -a '^{LOGS_MANIFEST_MARK}' {shlex.quote(run.directory)}/stdout | tail -n 1"
                _code, output, _error = ops.exec(command, 120)
                line = _last_marked(output, LOGS_MANIFEST_MARK)
            if line is not None:
                from astrid.core._shared import run_logs

                local = Path(destination) / "logs"
                verified = self._fetch_verified(ops, f"{run.remote_root}/out/logs", local, run.scratch,
                                                line[len(LOGS_MANIFEST_MARK):].strip())
                rows = run_logs.read_index(Path(destination))
                for row in rows:
                    if row.get("role") == "run" and row.get("file") in verified:
                        try:
                            payload = json.loads(Path(verified[row["file"]]).read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            continue
                        report = payload.get("managed_engine_preparation") if isinstance(payload, dict) else None
                        installation = report.get("installation") if isinstance(report, dict) else None
                        if isinstance(installation, dict) and "receipt_sha256" in installation:
                            run.lease.failure_install_receipt = "sha256:" + str(installation["receipt_sha256"])
                return {"files": [{**row, "path": (str(local / row["file"])
                                                   if not row.get("missing") else None)} for row in rows]}
        except Exception as exc:  # noqa: BLE001 - receipt: log collection must never mask the job error
            _logger.debug("Could not collect failed job logs", exc_info=True)
            return {"unavailable": type(exc).__name__}
        return {"unavailable": "not_reported"}

    @staticmethod
    def _fetch_verified(ops: Any, remote_dir: str, destination: Path, scratch: Path,
                        manifest_digest: str, *,
                        logs_unavailable: dict[str, str] | None = None,
                        not_fetched: list[dict[str, Any]] | None = None) -> dict[str, str]:
        """Copy one pod folder back, every file against its digest manifest.

        The manifest is downloaded and checked against the digest the pod
        printed, then each file is downloaded over the same pod-agent transport,
        rejecting unsafe paths and any digest or size mismatch. Returns
        ``{relative path: local path}``. Shared by the output fetch and any
        later folder fetch (the failure folder).

        A completed result supplies ``not_fetched``: the authenticated pod
        inventory is the signed list of everything the pod kept, the result
        manifest (``manifest.json``) is fetched first, and only the entries it
        declares are collected. Every inventory row the job leaves behind is
        reported as ``not_fetched`` with its digest. Optional logs follow the
        result on their existing bounded per-file path; passing
        ``logs_unavailable`` keeps optional log failures separate, and only
        verified bytes are installed in the destination.
        """
        scratch.mkdir(parents=True, exist_ok=True)
        manifest_local = scratch / MANIFEST_NAME
        ops.get(f"{remote_dir}/{MANIFEST_NAME}", manifest_local)
        count_ops(ops, "hash_passes")
        if sha256_file(manifest_local) != manifest_digest:
            manifest_local.unlink(missing_ok=True)
            raise DigestMismatch("downloaded manifest does not match the digest the job reported")
        recorded = json.loads(manifest_local.read_text(encoding="utf-8")).get("files", {})
        if not isinstance(recorded, Mapping) or not recorded:
            raise MachineError("remote job reported no output files")
        destination = Path(destination)
        destination.mkdir(parents=True, exist_ok=True)

        def discard(path: Path) -> None:
            try:
                relative = path.relative_to(destination)
            except ValueError:
                return
            if ".." in relative.parts:  # an unsafe manifest path never wrote here
                return
            path.unlink(missing_ok=True)
            parent = path.parent
            while parent != destination:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent

        def fetch_file(relative: str, root: Path) -> Path:
            entry = recorded[relative]
            parts = Path(relative).parts
            if (not isinstance(entry, Mapping) or Path(relative).is_absolute() or not parts
                    or ".." in parts or relative != Path(relative).as_posix()):
                raise DigestMismatch(f"pod manifest names an unsafe path: {relative!r}")
            local = root / relative
            # Stage the transfer beside the destination: ``ops.get`` can write
            # part of a file before it fails, and unverified bytes must never
            # reach the destination the callers keep.
            with TemporaryDirectory(dir=scratch) as staging:
                staged = Path(staging) / relative
                staged.parent.mkdir(parents=True, exist_ok=True)
                ops.get(f"{remote_dir}/{relative}", staged)
                count_ops(ops, "hash_passes")
                if sha256_file(staged) != entry.get("sha256") or staged.stat().st_size != entry.get("size"):
                    raise DigestMismatch(f"downloaded {relative} does not match the pod manifest")
                local.parent.mkdir(parents=True, exist_ok=True)
                staged.replace(local)
            return local

        files: dict[str, str] = {}
        if not_fetched is not None:
            from astrid.core._shared.result_manifest import RESULT_MANIFEST_NAME

            def relative_path(value: Any) -> str:
                if (not isinstance(value, str) or not Path(value).parts
                        or Path(value).is_absolute() or ".." in Path(value).parts
                        or value != Path(value).as_posix()):
                    raise DigestMismatch(f"pod manifest names an unsafe path: {value!r}")
                return value

            # Validate the whole signed inventory, including rows not downloaded.
            for name, entry in recorded.items():
                relative_path(name)
                if (not isinstance(entry, Mapping)
                        or not isinstance(entry.get("sha256"), str)
                        or re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]) is None
                        or type(entry.get("size")) is not int or entry["size"] < 0):
                    raise DigestMismatch(f"pod manifest has invalid metadata: {name!r}")
            if RESULT_MANIFEST_NAME not in recorded:
                raise MachineError("remote job reported no result manifest")
            try:
                # Authenticate the result manifest first, then collect only its entries.
                files[RESULT_MANIFEST_NAME] = str(fetch_file(RESULT_MANIFEST_NAME, destination))
                payload = json.loads((destination / RESULT_MANIFEST_NAME).read_text(encoding="utf-8"))
                outputs = payload.get("outputs") if isinstance(payload, Mapping) else None
                if not isinstance(outputs, list):
                    raise MachineError("result manifest outputs must be a list")
                selected: set[str] = set()
                for output in outputs:
                    if not isinstance(output, Mapping):
                        raise MachineError("result manifest output must be an object")
                    parent = relative_path(output.get("path"))
                    children = output.get("entries")
                    if children is None:
                        names = [parent]
                    else:
                        if not isinstance(children, list):
                            raise MachineError("result manifest directory entries must be a list")
                        names = []
                        for child in children:
                            if not isinstance(child, Mapping):
                                raise MachineError("result manifest directory entry must be an object")
                            names.append(parent + "/" + relative_path(child.get("path")))
                    for name in names:
                        if name not in recorded:
                            raise DigestMismatch(f"result manifest names an unrecorded file: {name!r}")
                        selected.add(name)
                for name in sorted(selected):
                    files[name] = str(fetch_file(name, destination))
            except BaseException:
                # A failed or refused collection leaves nothing at the destination.
                for installed in list(files.values()):
                    discard(Path(installed))
                raise
        ordered = sorted(recorded)
        if not_fetched is not None:
            # Only optional logs remain after the manifest-selected result.
            ordered = [name for name in ordered if name not in files and name.split("/", 1)[0] == "logs"]
        if logs_unavailable is not None:
            ordered.sort(key=lambda relative: relative.split("/", 1)[0] == "logs")
        for relative in ordered:
            if logs_unavailable is not None and relative.split("/", 1)[0] == "logs":
                try:
                    # A partial or corrupt log must never appear among delivered outputs.
                    files[relative] = str(fetch_file(relative, destination))
                except Exception as exc:  # noqa: BLE001 - optional logs cannot change a completed result
                    logs_unavailable[relative] = type(exc).__name__
            else:
                try:
                    files[relative] = str(fetch_file(relative, destination))
                except BaseException:
                    # A failed output fetch leaves nothing at the destination.
                    for installed in list(files.values()):
                        discard(Path(installed))
                    discard(destination / relative)
                    raise
        if not_fetched is not None:
            not_fetched.extend({"path": name, "status": "not_fetched",
                                "sha256": recorded[name]["sha256"], "size": recorded[name]["size"]}
                               for name in sorted(set(recorded) - set(files)))
        return files

    @staticmethod
    def _save_installation(owner, lease, preparation, installed, *, job=None):
        """Save an observed installation only while the exact invocation still owns it."""
        with owner.lock:
            observed = _installation_claim(owner, lease)
            reason = None
            if observed["lease"].get("preparation") != preparation:
                reason = "checkpoint_installation_changed"
            elif job is not None and observed["lease"].get("job") != job:
                reason = "checkpoint_job_changed"
            elif owner.clock() >= observed["lease"]["paid_expires_at"]:
                reason = "checkpoint_paid_expired"
            elif observed.get("pod_id") != lease.claim.pod_id or owner.closed:
                reason = "checkpoint_custody_changed"
            if reason is not None:
                raise checkpoint_refusal(CustodyChanged("retained installation changed during verification"), reason)
            owner._save(observed, {**observed["lease"],
                                  "preparation": {**preparation, **installed}})

    def _checkpoint_installed(self, run: MachineRun, files: Mapping[str, str]) -> None:
        """Retain only the canonical receipt attested by this successful job.

        Managed alignment legitimately refreshes launch/health receipt bytes.
        Revalidate them before the reset removes the producer evidence; the next
        claim still compares the complete snapshot, including its receipt hash.
        """
        from astrid.core.generation.engine_contracts import EngineError

        from .worker_owner import RunPodWorkerOwnerError

        adapter = self._require()
        owner, placement, state = adapter.lease_owner, adapter.placement, run.lease.state
        with owner.lock:
            current = _installation_claim(owner, run.lease)
            preparation = current["lease"]["preparation"]
            previous = dict(preparation["installed"])
            if previous != state.installed or preparation["state"] != "prepared":
                raise checkpoint_refusal(MachineError("retained installation checkpoint changed during generation"),
                                         "checkpoint_installation_changed")
            if owner.closed or current.get("pod_id") != run.lease.claim.pod_id:
                raise checkpoint_refusal(CustodyChanged("retained installation custody changed"),
                                         "checkpoint_custody_changed")
            job = {"id": run.job_id, "state": "exited"}
            if current["lease"].get("job") != job:
                raise checkpoint_refusal(CustodyChanged("retained installation checkpoint job changed during generation"),
                                         "checkpoint_job_changed")
            # Sample monotonic time first so translating the paid wall-clock
            # expiry cannot grant observation any extra time.
            started = time.monotonic()
            remaining = current["lease"]["paid_expires_at"] - owner.clock()
            deadline = started + min(120, remaining)
            try:
                observer_key, abort_event = owner.begin_failure_observation(run.lease.lease, run.lease.claim.pod_id)
            except RunPodWorkerOwnerError as registration_error:
                # Registration uses the same exact lease fence. Explain an
                # expiry that races the entry checks through that same path.
                _installation_claim(owner, run.lease)
                raise checkpoint_refusal(registration_error, "checkpoint_custody_changed")
        original_ops = run.lease.claim.ops
        try:
            bounded = getattr(original_ops, "bounded", None)
            if bounded is None:
                raise checkpoint_refusal(MachineError("checkpoint transport cannot be bounded"),
                                         "checkpoint_observer_unavailable")
            transport_deadline = getattr(original_ops, "deadline", None)
            if transport_deadline is not None:
                deadline = min(deadline, transport_deadline)
            run.lease.claim.ops = bounded(deadline, abort_event=abort_event)
            try:
                comparison_start = len(state.steps)
                verified = (placement._attested_installed(
                    state, previous, verification_seconds=max(0, deadline - time.monotonic()))
                    or placement._canonical_installed(
                        state, verification_seconds=max(0, deadline - time.monotonic())))
                for step in state.steps[comparison_start:]:
                    if step.get("step") == "attestation":
                        _attestation_timing(run.lease.timing, step["status"], step.get("reason", "unavailable"))
                # Release verifies again; keep this observation on this attempt
                # before that later read can replace install_unverified.
                run.lease.failure_verification = verification_observation(
                    None if verified else installation_reason(state.install_unverified or "unclassified"))
            except (RemotePlacementError, EngineError, ValueError, TypeError, KeyError, OSError) as observation_error:
                why = getattr(observation_error, "install_unverified", None)
                if why is None:
                    transport_reason = getattr(observation_error, "reason", None)
                    why = ("checkpoint_observation_interrupted" if abort_event.is_set()
                           else "status_deadline_exhausted" if time.monotonic() >= deadline
                           or getattr(transport_reason, "code", None) == "deadline_exceeded"
                           else "checkpoint_observation_failed")
                checkpoint_refusal(observation_error, why)
                run.lease.failure_verification = verification_observation(getattr(observation_error, "reason"))
                raise
        finally:
            try:
                unreaped = getattr(run.lease.claim.ops, "unreaped_child", None)
                if unreaped is not None:
                    from .worker_preparation import AcquisitionUnresolvedError
                    owner.fence_unreaped_observer(run.lease.lease, run.lease.claim.pod_id, unreaped)
                    # The owner now holds the handle; failure release must not
                    # discover and transfer it a second time.
                    run.lease.claim.ops = original_ops
                    raise checkpoint_refusal(AcquisitionUnresolvedError("bounded pod observer remains alive"),
                                             "checkpoint_observer_unreaped")
                run.lease.claim.ops = original_ops
            finally:
                owner.end_failure_observation(observer_key)

        if not verified:
            why = state.install_unverified or "unclassified"
            raise checkpoint_refusal(MachineError("completed job has no verified canonical installation"), why)
        expected = previous
        if state.installed != previous:
            try:
                manifest = json.loads(Path(files["manifest.json"]).read_text(encoding="utf-8"))
                payload = manifest["managed_generation_result"]
                report = payload["evidence"]["producer"]["attempt"]["record"]["managed_engine_preparation"]
                installed = report["installation"]
                if (report["schema"] != "astrid.managed-engine-preparation.v1"
                        or any(value.get("task_id") != run.task_id or value.get("attempt_id") != run.attempt_id
                               for value in (payload, report))
                        or not run.task_id or not run.attempt_id
                        or installed["root"] != previous["root"]
                        or "sha256:" + installed["recipe_sha256"] != previous["compatibility"]["recipe_digest"]):
                    raise ValueError
                expected = {**previous, "receipt_sha256": "sha256:" + installed["receipt_sha256"]}
            except (KeyError, TypeError, ValueError, OSError):
                raise checkpoint_refusal(InstallationUnverified("changed installation has no matching completed-job attestation"),
                                         "checkpoint_attestation_missing") from None
            if state.installed != expected:
                raise checkpoint_refusal(InstallationUnverified("live installation differs from completed-job attestation"),
                                         "checkpoint_attestation_mismatch")
        # Recheck the same owner, generation and invocation after observation.
        if time.monotonic() >= deadline:
            run.lease.failure_verification = verification_observation(installation_reason("status_deadline_exhausted"))
            raise checkpoint_refusal(MachineError("checkpoint observation deadline expired"),
                                     "status_deadline_exhausted")
        self._save_installation(owner, run.lease, preparation, {"installed": dict(expected)}, job=job)

    # -- release -------------------------------------------------------------

    def release(self, lease: MachineLease, warm: bool, *, reason: str = "task_failed",
                failure: BaseException | None = None, stage: str = "execution") -> None:
        owner = self._require().lease_owner
        # Reserve handoff before verification. A concurrent cancellation must
        # not start a second observation or register a second finalizer.
        with owner.lock:
            if lease.cleanup_pending or lease.released:
                return
            lease.cleanup_pending = True
        _stamp(getattr(lease, "timing", None), "release_started_at", first=True)
        observer_key = abort_event = None
        if failure is not None and not lease.released:
            try:
                observer_key, abort_event = owner.begin_failure_observation(lease.lease, lease.claim.pod_id)
            except Exception:  # noqa: BLE001 - custody: observation setup failure must not prevent exact release
                _logger.debug("Could not begin failure observation; continuing release", exc_info=True)
                pass  # _release_impl still fences unsafe custody and reconciles exact release.
        def ended() -> None:
            try:
                _stamp(getattr(lease, "timing", None), "released_at")
                if observer_key is not None:
                    owner.end_failure_observation(observer_key)
            finally:
                with owner.lock:
                    lease.cleanup_pending = False

        deferred = False
        try:
            pending = self._release_impl(lease, warm, reason=reason, failure=failure, stage=stage,
                                         abort_event=abort_event, observer_key=observer_key)
            if pending is not None:
                def finalize(terminal_confirmed: bool) -> None:
                    nonlocal pending
                    with owner.lock:
                        cleanup, pending = pending, None
                    if cleanup is None:
                        return
                    try:
                        cleanup(terminal_confirmed)
                    finally:
                        ended()

                deferred = True
                try:
                    assert self._register_cleanup is not None
                    self._register_cleanup(finalize)
                except BaseException:
                    # A failed handoff must not strand the active lease.
                    finalize(False)
                    raise
        finally:
            if not deferred:
                ended()

    def settle_interrupted_job(self, invocation) -> None:
        """Reconnect the original invocation for failed-job verification and reset."""
        from .remote_placement import connect_claimed_for_preparation

        adapter = self._require()
        owner = adapter.lease_owner
        record = owner.preparation_claim(invocation)
        claim = connect_claimed_for_preparation(record)
        state = adapter.placement.begin_claimed(
            claim, out=owner.selection.path.parent / "preparation" / invocation.operation_id,
            deadline_seconds=record["lease"]["paid_expires_at"] - owner.clock())
        preparation = record["lease"]["preparation"]
        state.installation = adapter.installation
        state.installed = preparation["installed"]
        lease = MachineLease(invocation, claim, state, preparation["custody"], warm=False)
        lease.failure_diagnostic = {"code": "host_restarted_during_job", "category": "execution"}
        self.release(lease, warm=False, reason="host_restarted_during_job",
                     failure=MachineError("host restarted during the job"))

    def _release_impl(self, lease: MachineLease, warm: bool, *, reason: str,
                      failure: BaseException | None, stage: str,
                      abort_event: Any = None, observer_key: Any = None) -> Callable[[bool], None] | None:
        """Verify before publication; only reset and lease cleanup may be deferred."""
        from .worker_preparation import AcquisitionUnresolvedError

        adapter = self._require()
        if lease.released:
            return
        owner = adapter.lease_owner
        restart = reason == "host_restarted_during_job"
        original_ops = lease.claim.ops
        paid_expiry = None
        verify_deadline = None
        if failure is not None:
            try:
                with owner.lock:
                    initial = owner.preparation_claim(lease.lease)
                    paid_expiry = initial["lease"]["paid_expires_at"]
                remaining = max(0, paid_expiry - owner.clock())
                bounded = getattr(lease.claim.ops, "bounded", None)
                if remaining > 0 and bounded is not None:
                    # The first cancellation is part of the same one-shot
                    # observation budget as status, receipt and reset.
                    verify_deadline = time.monotonic() + min(FAILURE_VERIFY_SECONDS, remaining)
                    lease.claim.ops = bounded(verify_deadline, abort_event=abort_event)
            except Exception:  # noqa: BLE001 - custody: any observer setup failure must still reach exact release
                _logger.debug("Could not bound failure observation; continuing exact release", exc_info=True)
                pass  # Exact release below reconciles any unresolved job.
        # Poll/transport failures can leave a job running. Stop that exact
        # checkpointed job before deciding whether warm reuse is possible.
        try:
            with owner.lock:
                current = owner.preparation_claim(lease.lease)
                pending = current["lease"].get("job")
            if (pending is not None and pending.get("state") in {"starting", "running"}
                    and (failure is None or verify_deadline is not None)):
                stopped = lease.claim.ops.job_cancel(pending["id"])
                if stopped.get("id") == pending["id"] and stopped.get("state") in {"exited", "cancelled"}:
                    self._checkpoint(lease, {"id": pending["id"], "state": stopped["state"]})
        except Exception:  # noqa: BLE001 - custody: any failed stop must still reach unsafe-custody release
            _logger.debug("Could not confirm the checkpointed job stopped", exc_info=True)
            pass  # Unknown stop is classified unsafe below; exact release reconciles it.
        # Snapshot custody before remote verification, then fence it again before saving.
        rejection = None
        stale = False
        with owner.lock:
            try:
                record = owner.preparation_claim(lease.lease)
                job = record["lease"].get("job")
                preparation = record["lease"].get("preparation") or {}
                expected_install = dict(preparation.get("installed") or {})
                paid_expiry = record["lease"]["paid_expires_at"]
                if (owner.closed or record.get("pod_id") != lease.claim.pod_id
                        or preparation.get("state") != "prepared" or not expected_install
                        or lease.state.installed != expected_install):
                    rejection = "custody_changed"
                elif job is not None and job.get("state") not in {"exited", "cancelled"}:
                    rejection = "job_stop_unverified"
            except Exception:  # noqa: BLE001 - custody: any failed snapshot must refuse warm reuse and reach release
                _logger.debug("Could not verify the preparation custody snapshot", exc_info=True)
                rejection = "custody_changed"
                # preparation_claim also refuses an expired lease. Distinguish
                # that case only when the exact invocation still owns the pod.
                try:
                    record = owner._read()
                    info = record["lease"]
                    invocation = lease.lease
                    if (failure is not None and not owner.closed and record["state"] == "claimed"
                            and record.get("pod_id") == lease.claim.pod_id
                            and record["operation_id"] == invocation.operation_id
                            and info.get("state") == "active"
                            and info.get("owner_epoch") == invocation.owner_epoch == owner.epoch
                            and info.get("generation") == invocation.generation
                            and info.get("invocation_id") == invocation.invocation_id
                            and owner.clock() >= info["paid_expires_at"]):
                        paid_expiry = info["paid_expires_at"]
                        rejection = "paid_limit_exhausted"
                except Exception:  # noqa: BLE001 - custody: any failed expiry check must leave unknown custody unsafe
                    _logger.debug("Could not classify the exact lease expiry", exc_info=True)
                    pass
        if getattr(lease, "unsafe_job_stop", False):
            rejection = "job_stop_unverified"
        if isinstance(failure, CustodyChanged):
            rejection = "custody_changed"
        elif isinstance(failure, DigestMismatch):
            rejection = "output_digest_mismatch"
        elif isinstance(failure, InstallationUnverified):
            rejection = "installation_unverified"
        if failure is not None and owner.clock() >= (paid_expiry or 0):
            rejection = rejection or "paid_limit_exhausted"
        elif failure is not None and verify_deadline is None:
            rejection = rejection or "engine_unreachable"
        if rejection is None and failure is not None and job is not None:
            assert verify_deadline is not None
            try:
                remaining = min(paid_expiry - owner.clock(), verify_deadline - time.monotonic())
                if remaining <= 0:
                    if owner.clock() >= paid_expiry:
                        rejection = "paid_limit_exhausted"
                    else:
                        self._save_installation(owner, lease, preparation, {"state": "stale_after_failure"}, job=job)
                        reason = "verification_timeout"
                else:
                    try:
                        verified = adapter.placement._canonical_installed(
                            lease.state, verification_seconds=remaining)
                    except Exception as exc:  # noqa: BLE001 - custody: any other verification failure must reach the release classifier
                        _logger.debug("Installation verification raised an error", exc_info=True)
                        from .remote_placement import InstallationReceiptChanged
                        if isinstance(exc, InstallationReceiptChanged):
                            verified = False
                        else:
                            raise
                    if owner.clock() >= paid_expiry:
                        rejection = "paid_limit_exhausted"
                    elif time.monotonic() >= verify_deadline:
                        self._save_installation(owner, lease, preparation, {"state": "stale_after_failure"}, job=job)
                        reason = "verification_timeout"
                    elif not verified:
                        why = getattr(lease.state, "install_unverified", None) or ""
                        if why.startswith("status_exit_") or why in {"status_no_receipt", "status_deadline_exhausted"}:
                            rejection = "engine_unreachable"
                        else:
                            stale = True
                    elif lease.state.installed is None:
                        rejection = "installation_unverified"
                    elif {**lease.state.installed, "receipt_sha256": expected_install.get("receipt_sha256")} != expected_install:
                        rejection = "installation_unverified"
                    else:
                        attested = getattr(lease, "failure_install_receipt", None)
                        if attested is not None and attested != lease.state.installed.get("receipt_sha256"):
                            rejection = "installation_unverified"
                        else:
                            self._save_installation(owner, lease, preparation,
                                                    {"installed": dict(lease.state.installed)}, job=job)
            except CustodyChanged:
                rejection = "custody_changed"
            except Exception:  # noqa: BLE001 - custody: any verification failure must still reach release or safe settlement
                _logger.debug("Could not verify the installation after job failure", exc_info=True)
                if owner.clock() >= paid_expiry:
                    rejection = "paid_limit_exhausted"
                elif time.monotonic() >= verify_deadline:
                    self._save_installation(owner, lease, preparation, {"state": "stale_after_failure"}, job=job)
                    reason = "verification_timeout"
                else:
                    rejection = "engine_unreachable"
        if restart and reason == "verification_timeout":
            rejection = reason
        if restart and stale:
            rejection = "installation_unverified"
        if rejection is not None:
            warm, reason = False, rejection
        elif failure is not None:
            warm = True
        unreaped = getattr(lease.claim.ops, "unreaped_child", None)
        if unreaped is not None:
            owner.fence_unreaped_observer(lease.lease, lease.claim.pod_id, unreaped)
            lease.claim.ops = original_ops
            raise AcquisitionUnresolvedError("bounded pod observer remains alive; exact custody is pending")
        from astrid.core.execution.machine_run import MachineRunCancelled

        from .failure_diagnostics import host_summary
        summary = host_summary(failure, getattr(lease, "failure_diagnostic", None),
                               stage=stage, node_ids=lease.node_ids,
                               node_names=lease.node_names) if failure else None
        if summary is not None and failure is not None:
            summary["stage"], _basis = failure_stage(
                failure, phase=stage, exit_code=lease.failure_exit_code,
                category=summary.get("category") if lease.failure_diagnostic is not None else None,
                progress_phase=lease.failure_progress_phase)
        outcome = ("cancelled" if isinstance(failure, MachineRunCancelled) else
                   "failed" if failure else "success")

        def complete(terminal_confirmed: bool) -> None:
            nonlocal warm, reason
            if not terminal_confirmed:
                warm, reason = False, "settlement_unverified"
            if warm and job is not None and reason != "verification_timeout":
                try:
                    self._reset(lease, verify_deadline=verify_deadline, paid_expiry=paid_expiry)
                    if (verify_deadline is not None and time.monotonic() >= verify_deadline) or owner.clock() >= paid_expiry:
                        raise MachineError("failure reset exceeded the original paid limit")
                except Exception as exc:  # noqa: BLE001 - custody: any failed reset must release the exact pod
                    _logger.debug("Remote reset failed; releasing the exact pod", exc_info=True)
                    lease.state.note("reset", "failed", error=type(exc).__name__)
                    warm, reason = False, "reset_failed"
            if warm and stale:
                self._save_installation(owner, lease, preparation, {"state": "stale_after_failure"})
            unreaped = getattr(lease.claim.ops, "unreaped_child", None)
            if unreaped is not None:
                owner.fence_unreaped_observer(lease.lease, lease.claim.pod_id, unreaped)
                lease.claim.ops = original_ops
                raise AcquisitionUnresolvedError("bounded pod observer remains alive; exact custody is pending")
            if not warm and summary is not None:
                try:
                    owner.note_failed_job(lease.lease, summary, outcome=outcome, node_ids=lease.node_ids,
                                          node_names=lease.node_names)
                except Exception:  # noqa: BLE001 - custody: diagnostic failure must not prevent unsafe release
                    _logger.debug("Could not record the failed job before release", exc_info=True)
                    pass  # Unsafe release still has priority over a diagnostic read/write.
            self._finish(lease.lease)
            if warm:
                try:
                    owner.settle(lease.lease, outcome=outcome, failure=summary, node_ids=lease.node_ids,
                                 node_names=lease.node_names)
                except Exception:  # noqa: BLE001 - custody: any settlement failure must still release the exact pod
                    _logger.debug("Job settlement failed; releasing the exact pod", exc_info=True)
                    if observer_key is not None:
                        owner.end_failure_observation(observer_key)
                    owner.release(reason="settlement_unverified", _expected_operation=lease.lease.operation_id,
                                  expected_machine_id=lease.claim.pod_id)
                    raise
                lease.released = True
                lease.kept, lease.release_reason = True, reason if reason == "verification_timeout" else None
                record = owner._read()
                info = record["lease"]
                lease.expires_at = info.get("idle_expires_at")
                lease.cost_usd = record.get("estimated_cost_usd", 0) + max(0, owner.clock() - info.get("accounted_at", info["started_at"])) * info.get("hourly_usd", 0) / 3600
                lease.preparation_state = (info.get("preparation") or {}).get("state")
                return
            try:
                if observer_key is not None:
                    owner.end_failure_observation(observer_key)
                lease.kept, lease.release_reason = False, reason
                owner.release(reason=reason, _expected_operation=lease.lease.operation_id,
                              expected_machine_id=lease.claim.pod_id)
            except AcquisitionUnresolvedError:
                # A deadline or explicit release may already own the one terminal
                # transition while it waits for this exact drain.
                with owner.lock:
                    record = owner._read()
                    if not (owner._release_inflight and record is not None
                            and record.get("operation_id") == lease.lease.operation_id
                            and record.get("lease", {}).get("state") == "releasing"):
                        raise
            lease.released = True

        if (self._register_cleanup is not None and warm and job is not None
                and reason != "verification_timeout"):
            return complete
        complete(True)
        return None

    def _reset(self, lease: MachineLease, *, verify_deadline: float | None = None,
               paid_expiry: float | None = None) -> dict[str, Any]:
        """The detached in-place reset of the pod's one Runtime, checkpointed like a job."""
        import time

        ops = lease.claim.ops
        if (verify_deadline is not None and time.monotonic() >= verify_deadline) or (
                paid_expiry is not None and self._require().lease_owner.clock() >= paid_expiry):
            raise MachineError("failure verification exceeded the original paid limit")
        job_id = uuid.uuid4().hex
        self._checkpoint(lease, {"id": job_id, "state": "starting"})
        started = ops.job_start(reset_command(run_dir=lease.run_dir, job_dir=lease.job_dir), job_id=job_id)
        if started.get("id") != job_id:
            raise MachineError("reset job differs from the checkpointed job custody")
        self._checkpoint(lease, {"id": job_id, "state": "running"})
        limit = time.monotonic() + RESET_SECONDS
        poll = min(POLL_SECONDS, float(os.environ.get("ASTRID_MACHINE_POLL_SECONDS") or 1.0))
        while True:
            if (verify_deadline is not None and time.monotonic() >= verify_deadline) or (
                    paid_expiry is not None and self._require().lease_owner.clock() >= paid_expiry):
                raise MachineError("failure reset exceeded the original paid limit")
            record = ops.job_poll(job_id)
            if record.get("id") != job_id:
                if record.get("id") is not None:
                    raise MachineError("reset poll differs from the checkpointed job custody")
                # An incomplete poll cannot confirm completion. Still collect
                # fixed reset reasons from the exact folder returned at start.
                break
            if record.get("state") == "exited":
                break
            if record.get("state") in {"missing", "cancelled"}:
                raise MachineError(f"reset job is {record.get('state')}")
            if time.monotonic() > limit:
                stopped = ops.job_cancel(job_id)
                if stopped.get("id") != job_id or stopped.get("state") not in {"exited", "cancelled"}:
                    raise MachineError("exact reset job stop could not be verified")
                self._checkpoint(lease, {"id": job_id, "state": stopped["state"]})
                raise MachineError(f"reset did not finish in {RESET_SECONDS:.0f}s")
            sleep_for = poll
            if verify_deadline is not None:
                sleep_for = min(sleep_for, max(0, verify_deadline - time.monotonic()))
            if paid_expiry is not None:
                sleep_for = min(sleep_for, max(0, paid_expiry - self._require().lease_owner.clock()))
            if sleep_for <= 0:
                raise MachineError("failure reset exceeded the original paid limit")
            time.sleep(sleep_for)
        if record.get("id") == job_id:
            self._checkpoint(lease, {"id": job_id, "state": "exited"})
        directory = str(started.get("dir") or "")
        stdout = ""
        if directory:
            _c, stdout, _e = ops.exec(f"cat {shlex.quote(directory)}/stdout", 120)
        result = parse_reset(stdout)
        exit_code = record.get("exit_code")
        if (record.get("id") != job_id or type(exit_code) is not int
                or exit_code != 0 or result.get("reset") != "ok"):
            from .pod_reset import reset_failure_reason

            safe_code = exit_code if type(exit_code) is int and 0 <= exit_code <= 255 else "unknown"
            raise MachineError(f"pod reset failed (exit {safe_code}): {reset_failure_reason(result)}")
        if directory:
            ops.exec(f"rm -rf {shlex.quote(directory)}", 120)  # the agent keeps at most 128 job folders
        lease.state.note("reset", "done", removed=result.get("removed"))
        return result

    # -- helpers -------------------------------------------------------------

    def _finish(self, lease: Any) -> None:
        if self._done is not None:
            self._done(lease)

    def _checkpoint(self, lease: MachineLease, job: Mapping[str, Any]) -> None:
        owner = self._require().lease_owner
        with owner.lock:
            record = owner.preparation_claim(lease.lease)
            owner._save(record, {**record["lease"], "job": dict(job)})


def _agent_packs() -> Path:
    import astrid

    return (Path(astrid.__file__).resolve().parent / "packs")


def _active_sources() -> tuple[Any, ...]:
    try:
        from astrid.core.pack.source_setup import active_sources
        return tuple(active_sources(verify=False))
    except Exception:  # noqa: BLE001 - discovery: any source lookup failure must preserve the empty-selection fallback
        _logger.debug("Could not discover active sources; using an empty selection", exc_info=True)
        return ()


def _active_roots() -> list[Path]:
    return [Path(source.pack_root).resolve() for source in _active_sources()]


def _active_pack_ids() -> set[str]:
    return {source.pack_id for source in _active_sources()}


def unshipped_entry_reason(entry: str | None, *, registry: Any = None,
                           action_rows: Any = None) -> str | None:
    """Why ``entry`` cannot run on a rented machine, or None when its code ships.

    The pod receives the pinned source tuple (``remote_placement.SOURCE_DIRS``: the
    Agent with its built-in packs, the Runtime, runpod-lifecycle, VibeComfy with its
    ready templates) plus the job directory, which carries the active pack selection
    (Plan 06 ``active_sources``) and the user entry folder (``build_selection``). An
    entry from a pack outside that selection (user or project scope, ``--pack-root``,
    ``ASTRID_PACKS_PATH``) is not shipped and is refused before the claim.
    """
    if not entry:
        return None  # a bundle-only job: the bundle ships in the job directory
    packs = _agent_packs()
    if registry is None:
        try:
            from astrid.core.extensions.registry import ExtensionRegistry
            registry = ExtensionRegistry().load()
        except Exception:  # noqa: BLE001 - discovery: any registry failure must preserve the entry fallback checks
            _logger.debug("Could not load the entry registry; using fallback checks", exc_info=True)
            registry = None
    if registry is not None:
        from astrid.core.generation.workflows import POINT as WORKFLOWS
        for contribution in registry.contributions(WORKFLOWS):
            ids = {row.get("id") for row in (contribution.fields.get("entries") or []) if isinstance(row, Mapping)}
            if entry not in ids:
                continue
            path = Path(contribution.path).resolve()
            shipped = ((contribution.scope == "built-in" and path.is_relative_to(packs))
                       or any(path.is_relative_to(root) for root in _active_roots()))
            if not shipped:
                return (f"entry {entry!r} comes from {contribution.id} ({contribution.scope} pack at {path.parent}), "
                        "which is outside the active pack selection shipped to a rented machine; install it "
                        "with astrid packs (an active source), or run it locally")
            return None
    if action_rows is None:
        try:
            from astrid.core.generation.entries import action_entries
            action_rows = action_entries()
        except Exception:  # noqa: BLE001 - discovery: action discovery can raise arbitrary errors and must preserve its fallback
            _logger.debug("Could not discover action entries; using an empty list", exc_info=True)
            action_rows = []
    for row in action_rows:
        if row.get("id") == entry and row.get("action"):
            pack = str(row["action"]).split(".", 1)[0]
            if not (packs / pack / "pack.yaml").is_file() and pack not in _active_pack_ids():
                return (f"entry {entry!r} is an action of pack {pack!r}, which is outside the active pack "
                        "selection shipped to a rented machine; run it locally")
            return None
    return None


def lease_rows(owner: Any) -> list[dict[str, Any]]:
    """This account's lease (live or most recently ended), as ``astrid machines`` lists it."""
    record = owner.selection._read() if hasattr(owner, "selection") else owner
    return [lease_row(record)] if isinstance(record, Mapping) and record.get("pod_id") else []


def lease_row(record: Mapping[str, Any]) -> dict[str, Any]:
    from .failure_diagnostics import safe_stored_summary, stored_names, stored_node_ids
    lease = record.get("lease") or {}
    last = lease.get("last_job")
    last = last if isinstance(last, Mapping) else {}
    outcome = last.get("outcome") if last.get("outcome") in {"success", "failed", "cancelled"} else None
    safe_last = ({"outcome": outcome, "generation": last.get("generation") if type(last.get("generation")) is int else None,
                  "failure": safe_stored_summary(last.get("failure"),
                                                 node_ids=stored_node_ids(last.get("structural_node_ids")),
                                                 node_names=stored_names(last.get("structural_names")))
                  if outcome != "success" else None}
                 if outcome else None)
    # Live means custody still needs release, not that the pod is ready for reuse.
    # Only an exact cleanup receipt ends custody; failed preparation may still bill.
    live = bool(record.get("pod_id")) and record.get("state") != "cleanup_complete"
    if not live:
        state = "ended"
    elif lease.get("state") == "releasing":
        state = "releasing"
    elif record.get("state") == "claimed" and lease.get("state") in {"active", "idle", "preparing"}:
        state = lease["state"]
    else:
        state = "unresolved"
    now = time.time()
    hourly_usd = lease.get("hourly_usd")
    cost_usd = float(record.get("estimated_cost_usd", lease.get("estimated_cost_usd")) or 0)
    release_at = None
    minutes_left = None
    if live:
        release_at = (lease.get("idle_expires_at") if state == "idle"
                      else lease.get("paid_expires_at"))
        accounted_at = lease.get("accounted_at", lease.get("started_at"))
        if isinstance(hourly_usd, (int, float)) and isinstance(accounted_at, (int, float)):
            cost_usd += max(0, now - accounted_at) * hourly_usd / 3600
        if isinstance(release_at, (int, float)):
            minutes_left = max(0.0, round((release_at - now) / 60, 1))
    return {"id": record.get("pod_id"), "kind": KIND, "lease": record.get("operation_id"),
            "gpu": record.get("gpu_type"), "state": state,
            "release_capability_id": "runpod.release",
            "live": live, "idle_timeout_s": lease.get("idle_seconds"),
            "idle_expires_at": lease.get("idle_expires_at") if state == "idle" else None,
            "release_at": release_at, "minutes_left": minutes_left,
            "cost_usd": round(cost_usd, 4), "hourly_usd": hourly_usd,
            "preparation_state": (lease.get("preparation") or {}).get("state"),
            "release_reason": lease.get("release_reason") if state == "releasing" else None,
            "ended": None if live else (lease.get("ended") or lease.get("release_reason")),
            "last_job": safe_last,
            "self_stop": bool((record.get("self_stop") or {}).get("acknowledged")) if live else None}


def journal_leases(account: str | None = None) -> list[dict[str, Any]]:
    """Read-only lease listing; saved settings supply only the account locator."""
    from astrid.core.generation import settings

    from .target_selection import canonical_claim_path
    from .worker_owner import ended_leases_path

    try:
        account = account or (settings.machine_policy("runpod") or {}).get("provider_account_ref")
        if not isinstance(account, str) or not account:
            return []
        path = canonical_claim_path(account)
        record = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
        ended_path = ended_leases_path(path)
        ended = json.loads(ended_path.read_text(encoding="utf-8")) if ended_path.is_file() else []
    except Exception:  # noqa: BLE001 - listing: any settings or journal failure must preserve the empty-lease fallback
        _logger.debug("Could not read lease settings or journals; listing no leases", exc_info=True)
        return []
    current = [lease_row(record)] if isinstance(record, Mapping) and record.get("pod_id") else []
    seen = {row["lease"] for row in current}
    # The live (or latest) lease first, then recently ended ones, newest first.
    return with_failure_details(
        current + [row for row in reversed(ended) if isinstance(row, dict) and row.get("lease") not in seen])


def with_failure_details(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add the local failure receipt's reason and log folder to each failed last job."""
    from .failure_receipt import kept_failure_details

    for row in rows:
        last = row.get("last_job")
        if isinstance(last, dict) and last.get("outcome") == "failed" and isinstance(last.get("failure"), dict):
            last["failure"] = {**last["failure"], **kept_failure_details(row.get("lease"), last.get("generation"))}
    return rows


def observe_mounts_with(api_key: str) -> Callable[[str, str], Mapping[str, Any]]:
    """The typed provider mapping, from runpod-lifecycle's exact-pod observation."""
    def observe(pod_id: str, nonce: str) -> Mapping[str, Any]:
        from runpod_lifecycle.discovery import observe_pod_mounts

        from .worker_owner import _run_sync

        return _run_sync(observe_pod_mounts(pod_id, api_key, nonce))
    return observe


#: The registered ``generation.machine`` contribution (no host owner until ``for_host``).
MACHINE = RunPodMachine()

__all__ = ["MACHINE", "journal_leases", "with_failure_details", "unshipped_entry_reason", "lease_row", "lease_rows", "CustodyChanged", "MachineCancelled", "MachineError", "MachineLease", "MachineRun",
           "RunPodMachine", "custody_differences", "generation_argv", "machine_custody", "pin_storage",
           "ensure_pod_ready", "generation_command", "pod_state_command", "reset_command"]
