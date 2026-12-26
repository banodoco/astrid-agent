"""D2: a lease-local witness of a completed managed alignment.

This is the same trusted-writer boundary as model-verification records. It
compares the receipt, process incarnations, declared model witnesses and the
native installers' mutation records, never an inventory of importable code.
It grants no process-control authority. A miss always takes the ordinary path.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import time
from pathlib import Path
from typing import Any, Mapping

SCHEMA = "astrid.runpod.attestation.v1"
JOB_ENV = "ASTRID_RUNPOD_ATTESTATION_JOB"
MARK = "ASTRID_ATTESTATION:"
REASONS = frozenset({"unchanged", "first_job", "cold_claim", "node_install", "pod_restart",
                     "new_requirement", "engine_restart", "model_witness_changed",
                     "receipt_changed", "invalid_stamp", "full_verification", "unavailable"})
STAMP = "warm-attestation.json"
CONTEXT = "warm-claim.json"
VOID = "warm-attestation-void.json"


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _path(root: str | Path, name: str) -> Path:
    return Path(root) / ".astrid-engine" / name


def _safe(path: Path) -> None:
    if not path.is_absolute() or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("unsafe attestation path")


def _bytes(path: Path) -> bytes:
    _safe(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024 * 1024:
            raise ValueError("invalid attestation file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(1024 * 1024 + 1)
        after = os.fstat(fd)
        if (len(data) > 1024 * 1024
                or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                != (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)):
            raise ValueError("attestation file changed")
        return data
    finally:
        os.close(fd)


def _read(path: Path) -> dict[str, Any]:
    value = json.loads(_bytes(path))
    if not isinstance(value, dict):
        raise ValueError("invalid attestation object")
    return value


def _write(path: Path, value: Mapping[str, Any]) -> None:
    import tempfile

    _safe(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".attestation-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def invalidate(root: str | Path, reason: str) -> None:
    """Called under installation custody, before a native mutation can begin."""
    if reason not in REASONS or reason == "unchanged":
        raise ValueError("invalid attestation void reason")
    path = _path(root, STAMP)
    # Retire an invalid leaf (including a symlink) without following it. Parent
    # custody still has to hold; an optional bad stamp must not block align.
    _safe(path.parent)
    path.unlink(missing_ok=True)
    _write(_path(root, VOID), {"reason": reason})




def _witness_stat(info: os.stat_result) -> list[int]:
    """The v3 record key: identity, size and high-resolution mtime and ctime.

    Kept in step with ``astrid.core.generation.model_verification._signature``; the
    pod compares against the same record that module writes.
    """
    return [info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino]


def _witnessable(info: os.stat_result) -> bool:
    """False when identity, mtime_ns or ctime_ns is unavailable or resolution-less.

    Kept in step with ``astrid.core.generation.model_verification._witnessable``: a
    whole-second timestamp cannot witness a restored edit, so it never licenses a hit.
    """
    return (info.st_ino != 0
            and info.st_mtime_ns > 0 and info.st_mtime_ns % 10 ** 9 != 0
            and info.st_ctime_ns > 0 and info.st_ctime_ns % 10 ** 9 != 0)

def _stat(path: Path) -> list[int] | None:
    _safe(path)
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _process(pid: int) -> str:
    if type(pid) is not int or pid <= 0:
        raise ValueError("invalid process witness")
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    if fields[0] in {"Z", "X"}:
        raise ValueError("dead process witness")
    return fields[19]


def _pod() -> dict[str, str]:
    return {"pod_id": os.environ.get("RUNPOD_POD_ID", ""),
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "init": _process(1)}


def _engine(root: Path, engine: str) -> dict[str, Any]:
    owner = _read(_path(root, "session/session.json"))
    launch = _read(root / "runtime/out/sessions" / engine / "launch.json")
    if (re.fullmatch(r"[0-9a-f]{32}", owner.get("owner_id", "")) is None
            or owner["identity"]["root"] != str(root) or owner["identity"]["engine"] != engine
            or launch["launch_token"] != owner["owner_id"]
            or launch["pid"] != owner["process"]["pid"]
            or _process(launch["pid"]) != str(launch["process_start_identity"])
            or _process(launch["comfy_pid"]) != str(launch["comfy_process_start_identity"])
            or owner["process"]["birth_id"] != _pod()["boot_id"] + ":" + _process(launch["pid"])):
        raise ValueError("engine incarnation changed")
    return {"owner": owner, "launch": launch}


def _native_mutations(root: Path) -> dict[str, Any]:
    """Native install sentinels survive as directory metadata after removal.

    Dependency sync writes preparation receipts and changes site-packages.
    Only these named mutation surfaces are observed; no source tree is walked.
    Managed mutations also invalidate explicitly before launching a command.
    """
    nodes = root / "runtime/ComfyUI/custom_nodes"
    receipts = root / "runtime/out/preparations"
    paths = [nodes, nodes / ".vibecomfy-install-state", receipts]
    if receipts.is_dir():
        paths += sorted(receipts.glob("*.json"))
    # The recipe's one environment, with the Python minor version chosen at install.
    paths += sorted((root / "runtime/venv/lib").glob("python*/site-packages"))
    return {str(path): _stat(path) for path in paths}


def _models(manifest: Mapping[str, Any]) -> dict[str, Any]:
    root = Path(manifest["models_root"])
    result = {}
    for row in manifest["models"]:
        relative = (Path(row["subdir"]) / row["name"]).as_posix()
        if Path(relative).is_absolute() or ".." in Path(relative).parts:
            raise ValueError("invalid model witness path")
        model = root / relative
        _safe(model)
        info = model.stat()
        expected = row["sha256"].removeprefix("sha256:")
        name = hashlib.sha256(relative.encode("utf-8", errors="surrogatepass")).hexdigest() + ".json"
        witness = _read(root / ".astrid/model-verification" / name)
        value = {"schema": "astrid.model-verification.v3", "path": relative,
                 "stat": _witness_stat(info),
                 "sha256": expected, "declared_sha256": expected}
        # Identity, size, high-resolution mtime and ctime must all agree: the owner's
        # 22 Dec 2026 fast-lane guardrail, so a same-name swap and an in-place edit
        # that restores the mtime both re-verify. Unavailable metadata never trusts.
        if (not stat.S_ISREG(info.st_mode) or not _witnessable(info)
                or info.st_size != row["size"]
                or re.fullmatch(r"[0-9a-f]{64}", expected) is None or witness != value):
            raise ValueError("model witness changed")
        result[relative] = value
    return result


def compare(root: str | Path, *, scope: Mapping[str, Any], installed: Mapping[str, Any],
            entry_sha256: str | None = None, preparation_sha256: str | None = None) -> tuple[dict | None, str]:
    """Read-only comparison. Callers hold the existing installation lock."""
    root = Path(root)
    try:
        stamp = _read(_path(root, STAMP))
    except FileNotFoundError:
        try:
            reason = _read(_path(root, VOID))["reason"]
            return None, reason if reason in REASONS else "invalid_stamp"
        except (OSError, ValueError, KeyError):
            return None, "first_job"
    except (OSError, ValueError):
        return None, "invalid_stamp"
    try:
        if (set(stamp) != {"schema", "scope", "entry_sha256", "manifest", "manifest_sha256",
                           "preparation_sha256", "receipt_sha256", "engine_owner_id", "installed",
                           "health", "pod", "engine", "native_mutations", "models"}
                or stamp["schema"] != SCHEMA
                or any(not isinstance(stamp[key], str) or re.fullmatch(r"[0-9a-f]{64}", stamp[key]) is None
                       for key in ("manifest_sha256", "entry_sha256", "preparation_sha256", "receipt_sha256"))
                or stamp["manifest_sha256"] != digest(stamp["manifest"])
                or stamp["engine_owner_id"] != stamp["engine"]["owner"]["owner_id"]
                or stamp["health"]["healthy"] is not True
                or stamp["health"]["required_nodes_present"] is not True
                or re.fullmatch(r"[0-9a-f]{64}", stamp["health"]["object_info_sha256"]) is None):
            return None, "invalid_stamp"
        if any(stamp["scope"][key] != scope[key] for key in ("lease", "pod_id")):
            return None, "cold_claim"
        if (stamp["scope"] != dict(scope)
                or entry_sha256 is not None and stamp["entry_sha256"] != entry_sha256
                or preparation_sha256 is not None and stamp["preparation_sha256"] != preparation_sha256):
            return None, "new_requirement"
        if stamp["pod"] != _pod():
            return None, "pod_restart"
        if stamp["native_mutations"] != _native_mutations(root):
            return None, "node_install"
        try:
            if stamp["engine"] != _engine(root, installed["engine"]):
                return None, "engine_restart"
        except (OSError, ValueError, KeyError, TypeError):
            return None, "engine_restart"
        expected = {**installed, "receipt_sha256": "sha256:" + stamp["receipt_sha256"]}
        if (stamp["installed"] != expected
                or hashlib.sha256(_bytes(_path(root, "install.json"))).hexdigest() != stamp["receipt_sha256"]):
            return None, "receipt_changed"
        try:
            if stamp["models"] != _models(stamp["manifest"]):
                return None, "model_witness_changed"
        except (OSError, ValueError, KeyError, TypeError):
            return None, "model_witness_changed"
        return stamp, "unchanged"
    except (OSError, ValueError, KeyError, TypeError):
        return None, "invalid_stamp"


def observe(root: str | Path, *, scope: Mapping[str, Any], installed: Mapping[str, Any],
            claim: bool = False, cold: bool = False) -> dict[str, Any]:
    if cold:
        invalidate(root, "cold_claim")
        stamp, reason = None, "cold_claim"
    else:
        stamp, reason = compare(root, scope=scope, installed=installed)
    if claim:
        _write(_path(root, CONTEXT), {"scope": dict(scope), "installed": dict(installed), "reason": reason})
    return {"schema": SCHEMA, "valid": stamp is not None, "reason": reason,
            "installed": stamp["installed"] if stamp is not None else None}


def _job_path() -> Path | None:
    value = os.environ.get(JOB_ENV)
    return Path(value) if value else None


def event(job: Path, decision: str, reason: str) -> None:
    if reason not in REASONS or decision not in {"check", "full"}:
        raise ValueError("invalid attestation event")
    path = job.with_name("attestation.json")
    value = _read(path) if path.exists() else {}
    _write(path, {**value, "decision": decision, "reason": reason})


def job_context(root: str | Path) -> dict[str, Any] | None:
    job = _job_path()
    if job is None:
        return None
    try:
        value = _read(job.with_name("attestation.json"))
        current = _read(_path(root, CONTEXT))
        if value["scope"] != current["scope"] or value["installed"] != current["installed"]:
            return None
        return value
    except (OSError, ValueError, KeyError):
        return None


def entry(root: str | Path, job: Path, selection: Path) -> bool:
    """Compare the exact shipped entry selection; a miss runs the old list/check."""
    try:
        context = _read(_path(root, CONTEXT))
        body = _read(job)
        key = digest({"selection": _read(selection), "entry": body["entry"], "mode": body["mode"],
                      "approvals": body.get("code_approvals", []),
                      "settings": body.get("generation_settings")})
        stamp, reason = compare(root, scope=context["scope"], installed=context["installed"], entry_sha256=key)
        if body["align"] == "trust" or body.get("generation_settings", {}).get("models", {}).get("trust_unchanged") is False:
            stamp, reason = None, "full_verification"
        value = {**context, "entry_sha256": key, "decision": "check" if stamp else "full", "reason": reason}
        _write(job.with_name("attestation.json"), value)
        return stamp is not None
    except (OSError, ValueError, KeyError, TypeError):
        return False


def retain(root: str | Path, context: Mapping[str, Any], *, manifest: Mapping[str, Any],
           preparation_sha256: str, receipt_sha256: str, engine_owner_id: str,
           health: Mapping[str, Any]) -> bool:
    """Publish only after a fully verified align, under the existing install lock."""
    root = Path(root)
    try:
        installed = {**context["installed"], "receipt_sha256": "sha256:" + receipt_sha256}
        engine = _engine(root, installed["engine"])
        if (engine["owner"]["owner_id"] != engine_owner_id
                or hashlib.sha256(_bytes(_path(root, "install.json"))).hexdigest() != receipt_sha256):
            raise ValueError("alignment evidence changed")
        value = {"schema": SCHEMA, "scope": context["scope"], "entry_sha256": context["entry_sha256"],
                 "manifest": dict(manifest), "manifest_sha256": digest(manifest),
                 "preparation_sha256": preparation_sha256, "receipt_sha256": receipt_sha256,
                 "engine_owner_id": engine_owner_id, "installed": installed, "health": dict(health),
                 "pod": _pod(), "engine": engine, "native_mutations": _native_mutations(root),
                 "models": _models(manifest)}
        _write(_path(root, STAMP), value)
        _path(root, VOID).unlink(missing_ok=True)
        return True
    except (OSError, ValueError, KeyError, TypeError):
        # A missing witness costs the optimization, never a successful job.
        from contextlib import suppress
        with suppress(OSError):
            _path(root, STAMP).unlink(missing_ok=True)
        return False


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    action = argv.pop(0)
    if action == "timing":
        try:
            value = _read(Path(argv[0]).with_name("attestation.json"))
            if value["reason"] in REASONS and value["decision"] in {"check", "full"}:
                print(MARK + json.dumps({"decision": value["decision"], "reason": value["reason"]}))
        except (OSError, ValueError, KeyError):
            pass
        return 0
    from astrid.core.generation.engine_platforms import platform_adapter

    if action == "entry":
        from astrid.core.generation.engine_local_endpoint import default_engine_root
        root, seconds = default_engine_root("comfyui"), 30.0
        request = {}
    else:
        request = json.loads(argv[0])
        root, seconds = request.pop("root"), request.pop("seconds")
    try:
        with platform_adapter("linux-x86_64-cu130").local_install_lock(root, deadline=time.monotonic() + seconds):
            if action == "entry":
                return 0 if entry(root, Path(argv[0]), Path(argv[1])) else 1
            print(json.dumps(observe(root, **request)))
            return 0
    except Exception:  # noqa: BLE001 - optional comparison falls back to canonical verification
        if action != "entry":
            print(json.dumps({"schema": SCHEMA, "valid": False, "reason": "unavailable", "installed": None}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
