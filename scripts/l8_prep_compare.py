#!/usr/bin/env python3
"""Report the Agent's 17 Runtime mappings and the pin/ancestry gap.

Read-only. Nothing in either checkout is written, regenerated or re-vendored.

Usage: ``python scripts/l8_prep_compare.py [--runtime ../astrid-runtime]
[--runtime-ref 054a9fa9] [--check]``. ``--check`` exits 1 only when a
mapping digest differs between the root lock, the packaged lock or the
Runtime checkout; the pin and ancestry gap is always reported and is never a
failure, because the lock is allowed to pin an older producer.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
ROOT_LOCK = "runtime.lock.json"
PACKAGED_LOCK = "astrid/resources/runtime.lock.json"
DEFAULT_RUNTIME = ROOT.parent / "astrid-runtime"
DEFAULT_REF = "054a9fa9"


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise SystemExit(f"{path} must contain a JSON object")
    return value


def resolve_ref(repo: Path, ref: str) -> str:
    try:
        return git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"Runtime ref {ref!r} is not a commit in {repo}: {exc.stderr.decode().strip()}") from exc


def blob(repo: Path, ref: str, path: str) -> bytes | None:
    try:
        return git(repo, "show", f"{ref}:{path}")
    except subprocess.CalledProcessError:
        return None


def ancestry(repo: Path, pinned: str, ref: str) -> list[str]:
    lines = [f"pinned commit: {pinned}", f"runtime ref:   {ref}"]
    exists = subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"{pinned}^{{commit}}"],
                            capture_output=True).returncode == 0
    lines.append(f"pinned commit exists in Runtime checkout: {exists}")
    if not exists:
        lines.append("ancestry: unknown (pinned commit is absent)")
        return lines
    ancestor = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", pinned, ref],
                              capture_output=True).returncode == 0
    lines.append(f"pinned commit is an ancestor of the ref: {ancestor}")
    ahead = git(repo, "rev-list", "--count", f"{pinned}..{ref}").decode().strip()
    behind = git(repo, "rev-list", "--count", f"{ref}..{pinned}").decode().strip()
    lines.append(f"commits in ref not in pin: {ahead}; commits in pin not in ref: {behind}")
    for line in git(repo, "log", "--format=%H %s", f"{pinned}..{ref}").decode().splitlines():
        lines.append(f"  {line}")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, default=DEFAULT_RUNTIME,
                        help="Runtime checkout (read-only)")
    parser.add_argument("--runtime-ref", default=DEFAULT_REF,
                        help="Runtime commit, tag or branch to compare against")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 when any mapping digest or packaged lock differs")
    parser.add_argument("--json", action="store_true",
                        help="print the same observations as one JSON document")
    args = parser.parse_args(argv)

    root_lock_path = ROOT / ROOT_LOCK
    packaged_lock_path = ROOT / PACKAGED_LOCK
    runtime = args.runtime.resolve()
    if not (runtime / ".git").exists():
        raise SystemExit(f"Runtime checkout not found: {runtime}")
    lock = read_json(root_lock_path)
    ref = resolve_ref(runtime, args.runtime_ref)

    def emit(line: str = "") -> None:
        if not args.json:
            print(line)

    report: dict[str, Any] = {"agent_root": str(ROOT), "runtime_root": str(runtime),
                             "runtime_ref": ref, "lock": {}, "mappings": []}
    emit(f"agent root:     {ROOT}")
    emit(f"runtime root:   {runtime}")
    emit(f"runtime ref:    {args.runtime_ref} -> {ref}")
    emit()
    emit("== lock identity ==")
    emit(f"root lock:      {ROOT_LOCK}")
    emit(f"packaged lock:  {PACKAGED_LOCK}")
    emit(f"producer:       {lock.get('producer')}")
    emit(f"producer_version: {lock.get('producer_version')}")
    emit(f"source_commit:  {lock.get('source_commit')}")
    packaged_bytes = packaged_lock_path.read_bytes() if packaged_lock_path.is_file() else None
    report["lock"] = {"producer": lock.get("producer"), "producer_version": lock.get("producer_version"),
                      "source_commit": lock.get("source_commit"),
                      "packaged_byte_identical": packaged_bytes == root_lock_path.read_bytes()
                      if packaged_bytes is not None else False}
    emit(f"packaged lock present: {packaged_bytes is not None}")
    emit(f"packaged lock byte-identical to root: {report['lock']['packaged_byte_identical']}")
    if packaged_bytes is not None:
        packaged = json.loads(packaged_bytes)
        emit(f"packaged source_commit: {packaged.get('source_commit')}")
        emit(f"packaged producer_version: {packaged.get('producer_version')}")
    manifest_bytes = blob(runtime, ref, str(lock.get("manifest")))
    if manifest_bytes is None:
        emit(f"runtime manifest {lock.get('manifest')}: MISSING at {ref}")
        report["runtime_manifest"] = None
    else:
        manifest = json.loads(manifest_bytes)
        report["runtime_manifest"] = {"producer": manifest.get("producer"), "version": manifest.get("version"),
                                      "artifacts": len(manifest.get("artifacts") or {})}
        emit(f"runtime manifest: {lock.get('manifest')} producer={manifest.get('producer')} "
             f"version={manifest.get('version')} artifacts={len(manifest.get('artifacts') or {})}")
    emit()
    emit("== ancestry / pin ==")
    report["ancestry"] = ancestry(runtime, str(lock.get("source_commit")), ref)
    for line in report["ancestry"]:
        emit(line)
    emit()

    files = lock.get("files")
    if not isinstance(files, dict) or not files:
        raise SystemExit("root lock has no file mappings")
    emit(f"== mappings ({len(files)}) ==")
    emit(f"{'consumer':<58} {'root==packaged':<15} {'root==runtime':<15} status")
    mismatches: list[str] = []
    for consumer, entry in sorted(files.items()):
        source = entry.get("from")
        expected = entry.get("sha256")
        packaged_digest = None
        if packaged_bytes is not None:
            packaged_entry = json.loads(packaged_bytes).get("files", {}).get(consumer)
            packaged_digest = packaged_entry.get("sha256") if isinstance(packaged_entry, dict) else None
        payload = blob(runtime, ref, str(source)) if source else None
        runtime_digest = digest(payload) if payload is not None else None
        same_packaged = packaged_digest == expected
        same_runtime = runtime_digest == expected
        status = "ok" if same_packaged and same_runtime else "MISMATCH"
        emit(f"{consumer:<58} {str(same_packaged):<15} {str(same_runtime):<15} {status}")
        emit(f"{'  from':<58} {source}")
        emit(f"{'  root sha256':<58} {expected}")
        emit(f"{'  packaged sha256':<58} {packaged_digest if packaged_digest is not None else 'MISSING'}")
        emit(f"{'  runtime sha256':<58} {runtime_digest if runtime_digest is not None else 'MISSING'}")
        report["mappings"].append({"consumer": consumer, "from": source,
                                   "root": expected, "packaged": packaged_digest,
                                   "runtime": runtime_digest, "status": status})
        if not same_packaged:
            mismatches.append(f"{consumer}: packaged lock differs from root lock")
        if not same_runtime:
            mismatches.append(f"{consumer}: runtime {ref[:12]} {source} differs from root lock")
    report["mismatches"] = mismatches
    emit()
    if mismatches:
        emit(f"RESULT: {len(mismatches)} mapping difference(s)")
        for item in mismatches:
            emit(f"  - {item}")
    else:
        emit(f"RESULT: all {len(files)} mappings agree across root lock, packaged lock and runtime {ref[:12]}")
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    if args.check and mismatches:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
