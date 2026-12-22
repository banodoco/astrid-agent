"""Ownership and bounded reclaim for Astrid's disposable filesystem roots.

Only the explicitly registered roots below are inspected. Durable workspace
state (realm, CAS, drafts and production files) is deliberately outside this
registry.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

_OWNED_ROOTS_FILE = "storage-owned-roots.json"
# Shared by the host's private incarnation directories and their reclaim policy.
ATTEMPT_ROOT_PREFIX = "astrid-attempt-"
_ATTEMPT_POLICIES = frozenset({"attempt-roots", "private-attempt-roots"})


@dataclass(frozen=True)
class RootPolicy:
    name: str
    purpose: str
    reader: str
    lifecycle: str
    path: Path
    ttl_seconds: int
    selector: Callable[[Path], bool]


def _tree_bytes(path: Path) -> int:
    total = 0
    if path.is_file() and not path.is_symlink():
        return path.stat().st_size
    if path.is_dir() and not path.is_symlink():
        for root, dirs, files in os.walk(path, followlinks=False):
            dirs[:] = [name for name in dirs if not (Path(root) / name).is_symlink()]
            for name in files:
                item = Path(root) / name
                try:
                    if not item.is_symlink():
                        total += item.stat().st_size
                except OSError:
                    pass
    return total


def _older_than(path: Path, cutoff: float) -> bool:
    try:
        return path.stat().st_mtime < cutoff
    except OSError:
        return False


def registered_roots(data_root: Path, *, temporary_root: Path | None = None, cache_root: Path | None = None) -> list[RootPolicy]:
    """Return only roots whose writer and consumer have an explicit policy."""
    data_root = Path(data_root).expanduser().absolute()
    temp = Path(temporary_root or tempfile.gettempdir())
    cache = Path(cache_root or (Path.home() / "Library" / "Caches" / "Astrid"))
    policies = [
        RootPolicy("media-view", "named convenience views of Runtime media", "SDK media handles", "expire after 30 days", data_root / "media-view", 30 * 86400, lambda p: p.is_file()),
        RootPolicy("astrid-open", "temporary media-open materializations", "media open caller", "expire after 1 day", data_root / "astrid-open", 86400, lambda p: p.is_file()),
        RootPolicy("astrid-open-temp", "fallback temporary media-open materializations", "media open caller", "expire after 1 day", temp / "astrid-open", 86400, lambda p: p.is_file()),
        RootPolicy("timeline-visualize", "timeline preview evidence cache", "timelines visualize", "existing LRU byte and directory cap; expire after 30 days", data_root / "timeline-visualize", 30 * 86400, lambda p: p.is_dir() and re.fullmatch(r"[0-9a-f]{64}", p.name) is not None),
        RootPolicy("fast-lane-objects", "fast timeline frame input cache", "timeline visualize fast lane", "size capped by fast-lane writer; expire after 14 days", temp / "astrid-fast-lane" / "objects", 14 * 86400, lambda p: p.is_file()),
        RootPolicy("fast-lane-capture", "per-call frame capture work", "timeline visualize fast lane", "expire after 1 day", temp / "astrid-fast-lane", 86400, lambda p: p.is_dir() and p.name.startswith("capture-")),
        RootPolicy("fast-lane-verify", "per-call timeline verification work", "timeline visualize fast lane", "expire after 7 days", temp / "astrid-fast-lane", 7 * 86400, lambda p: p.is_dir() and p.name.startswith("verify-")),
        RootPolicy("attempt-roots", "crash-abandoned executor attempts", "generic pack host", "expire after 2 days", temp, 2 * 86400, lambda p: p.is_dir() and p.name.startswith(ATTEMPT_ROOT_PREFIX)),
        RootPolicy("private-attempt-roots", "kept or crash-abandoned private executor attempts and their short runtime folders", "generic pack host", "expire together after 2 days; retain unresolved evidence", data_root / "attempts", 2 * 86400, lambda p: p.is_dir() and p.name.startswith(ATTEMPT_ROOT_PREFIX)),
        RootPolicy("host-log-archives", "rotated host logs", "runtime operator diagnostics", "expire after 30 days", data_root, 30 * 86400, lambda p: p.is_file() and (p.name.endswith(".gz") or ".log." in p.name)),
        RootPolicy("runtime-presentations", "named copy-on-write render views", "runs open desktop media reader", "expire after 30 days", data_root / "runtime" / "realms", 30 * 86400, lambda p: p.is_file()),
        RootPolicy("replay-output", "renderer replay outputs", "renderer replay tooling", "expire after 7 days", data_root / "renderer", 7 * 86400, lambda p: p.is_dir() and p.name.endswith(".replay-output")),
        RootPolicy("replay-workdir", "renderer replay work directories", "renderer replay tooling", "expire after 2 days", data_root / "renderer", 2 * 86400, lambda p: p.is_dir() and p.name.endswith(".replay-workdir")),
        RootPolicy("legacy-cache", "unused pre data-root Astrid cache", "none (retired)", "remove after 30 days", cache, 30 * 86400, lambda p: p.is_dir() and p.name == "Astrid"),
    ]
    policies.extend(_registered_external_roots(data_root))
    return policies


def _registered_external_roots(data_root: Path) -> list[RootPolicy]:
    manifest = data_root / _OWNED_ROOTS_FILE
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    rows = payload.get("roots") if isinstance(payload, dict) else None
    policies = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("kind") not in {"replay-output", "replay-workdir"}:
            continue
        path = Path(str(row.get("path") or "")).expanduser()
        kind = str(row["kind"])
        # Never register production content or paths with symlinked ancestry.
        suffix = ".replay-output" if kind == "replay-output" else ".replay-workdir"
        if not path.is_absolute() or "production" in path.parts or not path.name.endswith(suffix):
            continue
        current = path
        if any(part.is_symlink() for part in (current, *current.parents)):
            continue
        ttl = 7 * 86400 if kind == "replay-output" else 2 * 86400
        policies.append(RootPolicy(kind, "renderer replay artifact", "renderer replay tooling", f"expire after {ttl // 86400} days", path, ttl, lambda p, suffix="." + kind: p.is_dir() and p.name.endswith(suffix)))
    return policies


def register_owned_root(data_root: Path, path: Path, kind: str) -> None:
    """Record a replay scratch root whose established location is beside its bundle."""
    data_root = Path(data_root).expanduser().absolute()
    path = Path(path).expanduser().absolute()
    if kind not in {"replay-output", "replay-workdir"} or "production" in path.parts:
        return
    expected_suffix = ".replay-output" if kind == "replay-output" else ".replay-workdir"
    if not path.name.endswith(expected_suffix) or path.is_symlink() or not path.is_dir():
        return
    manifest = data_root / _OWNED_ROOTS_FILE
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {"version": 1, "roots": []}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        payload = {"version": 1, "roots": []}
    rows = payload.get("roots") if isinstance(payload, dict) else []
    rows = [row for row in rows if isinstance(row, dict) and row.get("path") != str(path)]
    rows.append({"kind": kind, "path": str(path)})
    data_root.mkdir(parents=True, exist_ok=True)
    temporary = manifest.with_name(f".{manifest.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps({"version": 1, "roots": rows}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, manifest)


def _compact_owned_roots(data_root: Path) -> None:
    manifest = Path(data_root) / _OWNED_ROOTS_FILE
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return
    rows = payload.get("roots") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return
    kept = [row for row in rows if isinstance(row, dict) and Path(str(row.get("path") or "")).exists()]
    if len(kept) == len(rows):
        return
    temporary = manifest.with_name(f".{manifest.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps({"version": 1, "roots": kept}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, manifest)


def _reclaimable_attempt_root(path: Path) -> bool:
    """Admit owned scratch only; marker presence preserves every evidence byte."""
    try:
        metadata = path.lstat()
        if (not stat.S_ISDIR(metadata.st_mode)
                or getattr(metadata, "st_file_attributes", 0) & 0x400
                or (os.name == "posix" and (metadata.st_uid != os.getuid()
                    or metadata.st_mode & 0o022))):
            return False
        # recovery_blocked is in-memory status, not a persisted marker. Never
        # parse these signals: corrupt, empty and symlink markers retain custody.
        if any(os.path.lexists(path / name) for name in ("fail-request.json", "cancel-request.json")):
            return False
        return not any(child.name.endswith(".reconciliation.json") for child in path.iterdir())
    except OSError:
        return False


def _candidates(policy: RootPolicy) -> list[Path]:
    root = policy.path
    if not root.exists() or root.is_symlink():
        return []
    if policy.name == "private-attempt-roots":
        if not _reclaimable_attempt_root(root):
            return []
        try:
            return [attempt
                    for base in root.iterdir()
                    if re.fullmatch(r"[0-9a-f]{16}", base.name) and _reclaimable_attempt_root(base)
                    for attempt in base.glob(ATTEMPT_ROOT_PREFIX + "*")
                    if _reclaimable_attempt_root(attempt)]
        except OSError:
            return []
    if policy.name in {"fast-lane-capture", "fast-lane-verify", "attempt-roots", "replay-output", "replay-workdir"}:
        if policy.name in {"replay-output", "replay-workdir"}:
            return [root] if policy.selector(root) and not root.is_symlink() else []
        try:
            prefixes = {
                "fast-lane-capture": ("capture-",),
                "fast-lane-verify": ("verify-",),
                "attempt-roots": (ATTEMPT_ROOT_PREFIX,),
            }[policy.name]
            candidates = root.iterdir() if not prefixes else (p for prefix in prefixes for p in root.glob(prefix + "*"))
            if policy.name == "attempt-roots":
                # Filter parents before traversing them. A parent with children
                # is a legacy spool base, never an expiry candidate itself: even
                # an unsafe/retained child must keep its containing base alive.
                attempts = []
                for parent in candidates:
                    if not _reclaimable_attempt_root(parent):
                        continue
                    children = list(parent.glob(ATTEMPT_ROOT_PREFIX + "*"))
                    attempts.extend(p for p in children if _reclaimable_attempt_root(p))
                    if not children:
                        attempts.append(parent)
                return attempts
            selected = [p for p in candidates if not p.is_symlink() and policy.selector(p)]
            return selected
        except OSError:
            return []
    if policy.name == "legacy-cache":
        return [root] if policy.selector(root) else []
    if policy.name == "host-log-archives":
        try:
            return [p for p in root.iterdir() if not p.is_symlink() and policy.selector(p)]
        except OSError:
            return []
    if policy.name == "runtime-presentations":
        found = []
        try:
            for realm in root.iterdir():
                views = realm / "presentations" / "renders"
                if realm.is_symlink() or not realm.is_dir() or views.is_symlink() or not views.is_dir():
                    continue
                found.extend(p for p in views.iterdir() if not p.is_symlink() and policy.selector(p))
        except OSError:
            return []
        return found
    if policy.name == "timeline-visualize":
        found = []
        for project in root.iterdir():
            if project.is_symlink() or not project.is_dir():
                continue
            found.extend(p for p in project.iterdir() if not p.is_symlink() and policy.selector(p))
        return found
    return [p for p in root.rglob("*") if not p.is_symlink() and policy.selector(p)]


def _visualize_cache():
    """The guard-aware visualize LRU module, when this checkout has one."""
    try:
        from . import visualize_cache
    except ImportError:
        return None
    return visualize_cache


def reclaim(data_root: Path, *, dry_run: bool = False, now: float | None = None,
            temporary_root: Path | None = None, cache_root: Path | None = None) -> dict:
    """Report owned stale roots and optionally delete them, without following symlinks."""
    clock = time.time() if now is None else float(now)
    results = []
    lru_reclaimable = 0
    for policy in registered_roots(data_root, temporary_root=temporary_root, cache_root=cache_root):
        items = []
        for path in _candidates(policy):
            is_attempt = policy.name in _ATTEMPT_POLICIES
            if is_attempt and not _reclaimable_attempt_root(path):
                continue
            short_runtime = None
            if is_attempt:
                from astrid.core.generation.vibecomfy_runtime_root import (
                    remove_windows_runtime_root,
                    vibecomfy_runtime_root,
                )
                runtime_root = Path(vibecomfy_runtime_root(path / "outputs"))
                # POSIX runtime scratch is already counted inside the attempt.
                if not runtime_root.is_relative_to(path):
                    if os.path.lexists(runtime_root.parent) and not _reclaimable_attempt_root(runtime_root.parent):
                        continue
                    if os.path.lexists(runtime_root) and not _reclaimable_attempt_root(runtime_root):
                        continue
                    short_runtime = runtime_root
            size = _tree_bytes(path)
            if short_runtime is not None:
                size += _tree_bytes(short_runtime)
            stale = _older_than(path, clock - policy.ttl_seconds)
            removed = False
            if stale and not dry_run:
                if is_attempt and not _reclaimable_attempt_root(path):
                    continue
                try:
                    if is_attempt:
                        # Keep the attempt's identity when short-root deletion
                        # fails, so the next reclaim can retry the same pair.
                        remove_windows_runtime_root(path / "outputs")
                        if short_runtime is not None and os.path.lexists(short_runtime):
                            raise OSError("short runtime cleanup was not verified")
                    shutil.rmtree(path) if path.is_dir() else path.unlink()
                    removed = not path.exists()
                except OSError:
                    removed = False
            items.append({"path": str(path), "bytes": size, "age_seconds": max(0, int(clock - path.stat().st_mtime)) if path.exists() else None, "expired": stale, "removed": removed})
        results.append({"name": policy.name, "purpose": policy.purpose, "reader": policy.reader, "lifecycle": policy.lifecycle, "count": len(items), "bytes": sum(row["bytes"] for row in items), "expired_count": sum(row["expired"] for row in items), "reclaimed_bytes": sum(row["bytes"] for row in items if row["removed"]), "roots": items})
        if policy.name == "timeline-visualize" and _visualize_cache() is not None:
            # Keep the established guard-aware LRU policy as the enforcement
            # path for preview captures; calculate the same candidates here so
            # doctor and --dry-run report the cap reclaimable total.
            visualize_cache = _visualize_cache()
            captures = visualize_cache.list_capture_dirs(policy.path)
            cap_bytes = visualize_cache.max_cache_bytes()
            total_bytes, total_dirs = sum(item.bytes for item in captures), len(captures)
            expired = {Path(item["path"]).resolve() for item in items if item["expired"]}
            planned = 0
            planned_by_lru = 0
            for capture in captures:
                if total_bytes <= cap_bytes and total_dirs <= visualize_cache.DEFAULT_MAX_DIRS:
                    break
                guarded = clock - capture.mtime < visualize_cache.GUARD_SECONDS
                if capture.path.resolve() in expired:
                    planned += capture.bytes
                    total_bytes -= capture.bytes
                    total_dirs -= 1
                elif not guarded:
                    planned += capture.bytes
                    planned_by_lru += capture.bytes
                    total_bytes -= capture.bytes
                    total_dirs -= 1
            lru_reclaimable += planned_by_lru
            results[-1]["lru_reclaimable_bytes"] = planned_by_lru
            if not dry_run:
                report = visualize_cache.prune_visualize_cache(policy.path, max_bytes=cap_bytes, max_dirs=visualize_cache.DEFAULT_MAX_DIRS, now=clock)
                results[-1]["lru_reclaimed_bytes"] = report.freed_bytes
    expired_total = sum(item["bytes"] for row in results for item in row["roots"] if item["expired"])
    if not dry_run:
        _compact_owned_roots(data_root)
    return {"dry_run": dry_run, "roots": results, "bytes": sum(row["bytes"] for row in results), "count": sum(row["count"] for row in results), "reclaimable_bytes": expired_total + lru_reclaimable, "reclaimed_bytes": sum(row["reclaimed_bytes"] for row in results) + sum(row.get("lru_reclaimed_bytes", 0) for row in results)}


# The one explicit route that removes failed/cancelled attempt scratch. The
# Runtime's storage refusal names this same command; nothing calls it for you.
FAILED_ATTEMPT_RECLAIM_COMMAND = "astrid dev reclaim-attempts"
_RECLAIMABLE_TASK_STATES = frozenset({"failed", "cancelled", "canceled"})
_LIVE_TASK_STATES = frozenset({"queued", "pending", "claimed", "running", "cancel_requested"})
# A just-failed attempt can still be settling its receipt; leave it alone.
FRESH_ATTEMPT_SECONDS = 15 * 60
_RECEIPT_MAX_BYTES = 16 * 1024 * 1024


def default_attempts_root() -> Path:
    """The private attempt spool the generic host allocates under.

    Mirrors the host's default attempt base selection: the configured data
    root, else the XDG runtime root, else ``~/.cache/astrid``; then ``attempts``.
    """
    from astrid.sdk.storage_root import resolve_runtime_data_root, resolve_xdg_runtime_root

    private = resolve_runtime_data_root(fallback=False)
    if private is None:
        private = resolve_xdg_runtime_root() or Path.home() / ".cache" / "astrid"
    return Path(private) / "attempts"


def _attempt_receipt_identity(root: Path) -> tuple[str | None, str | None]:
    """(task_id, attempt_id) from the host's ``result.json``; unknown otherwise."""
    receipt = root / "result.json"
    try:
        metadata = receipt.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > _RECEIPT_MAX_BYTES:
            return None, None
        payload = json.loads(receipt.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None, None
    if not isinstance(payload, dict):
        return None, None
    task_id, attempt_id = payload.get("task_id"), payload.get("attempt_id")
    return (task_id if isinstance(task_id, str) and task_id else None,
            attempt_id if isinstance(attempt_id, str) and attempt_id else None)


def _newest_mtime(*paths: Path) -> float | None:
    times = []
    for path in paths:
        try:
            times.append(path.lstat().st_mtime)
        except OSError:
            continue
    return max(times) if times else None


def reclaim_failed_attempts(attempts_root: Path, *, task_state: Callable[[str], str | None],
                            apply: bool = False, now: float | None = None) -> dict:
    """List private attempt roots and, only with ``apply``, remove the eligible ones.

    A root is eligible only when its receipt names a task, the Runtime ledger
    (``task_state``) answers that the task is failed or cancelled, it is older
    than ``FRESH_ATTEMPT_SECONDS``, and neither it, its attempt base, the spool
    nor a short runtime folder carries an unresolved marker
    (``_reclaimable_attempt_root``). Everything else is kept and reported.
    """
    clock = time.time() if now is None else float(now)
    attempts_root = Path(attempts_root)
    states: dict[str, str | None] = {}

    def ledger(task_id: str) -> str | None:
        if task_id not in states:
            try:
                answer = task_state(task_id)
            except Exception:  # noqa: BLE001 - a ledger lookup that raises is treated as unknown; the evidence is kept
                answer = None
            states[task_id] = answer.strip().lower() if isinstance(answer, str) and answer.strip() else None
        return states[task_id]

    found: list[tuple[Path, bool]] = []
    if os.path.lexists(attempts_root) and not attempts_root.is_symlink() and attempts_root.is_dir():
        spool_ok = _reclaimable_attempt_root(attempts_root)
        try:
            bases = sorted(p for p in attempts_root.iterdir() if re.fullmatch(r"[0-9a-f]{16}", p.name))
        except OSError:
            bases = []
        for base in bases:
            if base.is_symlink() or not base.is_dir():
                continue
            base_ok = spool_ok and _reclaimable_attempt_root(base)
            try:
                found.extend((root, base_ok) for root in sorted(base.glob(ATTEMPT_ROOT_PREFIX + "*")))
            except OSError:
                continue

    rows = []
    for root, parents_ok in found:
        if root.is_symlink() or not root.is_dir():
            continue
        task_id, attempt_id = _attempt_receipt_identity(root)
        short_runtime = None
        marked = not parents_ok or not _reclaimable_attempt_root(root)
        if not marked:
            from astrid.core.generation.vibecomfy_runtime_root import vibecomfy_runtime_root

            runtime_root = Path(vibecomfy_runtime_root(root / "outputs"))
            if not runtime_root.is_relative_to(root):
                if ((os.path.lexists(runtime_root.parent) and not _reclaimable_attempt_root(runtime_root.parent))
                        or (os.path.lexists(runtime_root) and not _reclaimable_attempt_root(runtime_root))):
                    marked = True
                else:
                    short_runtime = runtime_root
        size = _tree_bytes(root) + (_tree_bytes(short_runtime) if short_runtime is not None else 0)
        newest = _newest_mtime(root, root / "result.json")
        age = None if newest is None else max(0, int(clock - newest))
        state = ledger(task_id) if task_id is not None and not marked else None
        if marked:
            decision, reason = "marked", "unresolved marker or unowned path; evidence kept"
        elif task_id is None:
            decision, reason = "unknown", "no readable receipt names this attempt's task"
        elif state is None:
            decision, reason = "unknown", "the Runtime ledger did not answer for this task"
        elif state in _LIVE_TASK_STATES:
            decision, reason = "running", f"task is {state}"
        elif state not in _RECLAIMABLE_TASK_STATES:
            decision, reason = "not_failed", f"task is {state}, not failed or cancelled"
        elif newest is None or clock - newest < FRESH_ATTEMPT_SECONDS:
            decision, reason = "fresh", f"changed less than {FRESH_ATTEMPT_SECONDS // 60} minutes ago"
        else:
            decision, reason = "reclaim", f"task is {state}"
        eligible = decision == "reclaim"
        removed = False
        # Re-read every marker holder right before removal: spool, base, root.
        if (eligible and apply and _reclaimable_attempt_root(attempts_root)
                and _reclaimable_attempt_root(root.parent) and _reclaimable_attempt_root(root)):
            from astrid.core.generation.vibecomfy_runtime_root import remove_windows_runtime_root

            try:
                remove_windows_runtime_root(root / "outputs")
                if short_runtime is not None and os.path.lexists(short_runtime):
                    raise OSError("short runtime cleanup was not verified")
                shutil.rmtree(root)
                removed = not os.path.lexists(root)
            except OSError:
                removed = False
        rows.append({"path": str(root), "task_id": task_id, "attempt_id": attempt_id, "ledger_state": state,
                     "bytes": size, "age_seconds": age, "eligible": eligible, "decision": decision,
                     "reason": reason, "removed": removed})
    return {"dry_run": not apply, "attempts_root": str(attempts_root), "roots": rows,
            "count": len(rows), "bytes": sum(row["bytes"] for row in rows),
            "reclaimable_bytes": sum(row["bytes"] for row in rows if row["eligible"]),
            "reclaimed_bytes": sum(row["bytes"] for row in rows if row["removed"])}


__all__ = ["FAILED_ATTEMPT_RECLAIM_COMMAND", "RootPolicy", "default_attempts_root", "reclaim",
           "reclaim_failed_attempts", "register_owned_root", "registered_roots"]
