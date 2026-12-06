"""Enforce Agent ratchets against the required Git merge-base.

CI passes the event's exact base commit with --base (or RATCHET_BASE).
An ordinary one-commit local task may use the default HEAD^. A missing,
ambiguous or shallow-unavailable base is an error, never a skipped check.
Only the first introduction (neither ratchet nor corpus at the base) can
bootstrap the shape set. Future ratchets may use a non-increasing integer.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
CONFIG = "ratchets.json"
MANIFEST = "tests/fixtures/long_lived/manifest.json"
SHAPES = "long_lived_manifest_shapes"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def shape_set(value):
    require(isinstance(value, list) and all(isinstance(item, str) and item for item in value),
            "invalid shape set")
    require(value == sorted(set(value)), "shape set must be sorted and unique")
    return set(value)


def inventory(config, manifest):
    require(config.get("schema_version") == manifest.get("schema_version") == 1,
            "unsupported ratchet or manifest schema")
    ratchets = config["ratchets"]
    require(isinstance(ratchets, dict) and SHAPES in ratchets, "manifest shape ratchet missing")
    for name, row in ratchets.items():
        require(set(row) == {"kind", "value"}, f"invalid ratchet {name}")
        if row["kind"] == "exact_set":
            shape_set(row["value"])
        elif row["kind"] == "maximum":
            require(type(row["value"]) is int and row["value"] >= 0, f"invalid maximum {name}")
        else:
            raise ValueError(f"unknown ratchet kind: {name}")
    shapes = shape_set(manifest["shapes"])
    rows = manifest["documents"]
    require(isinstance(rows, list) and len(rows) >= 12, "corpus document inventory incomplete")
    actual = set().union(*(shape_set(row["shapes"]) for row in rows))
    require(shapes == actual, "manifest shape list differs from document inventory")
    require(ratchets[SHAPES]["kind"] == "exact_set" and shape_set(ratchets[SHAPES]["value"]) == shapes,
            "ratchet does not match the manifest shape inventory")
    return ratchets


def historical(root, revision, path):
    if not git(root, "ls-tree", "--name-only", revision, "--", path):
        return None
    return json.loads(git(root, "show", f"{revision}:{path}"))


def check(root, base):
    require(bool(base) and base != "0" * 40, "required base is missing")
    require(git(root, "rev-parse", "--is-shallow-repository") == "false",
            "required merge-base history is shallow")
    resolved = git(root, "rev-parse", "--verify", base + "^{commit}")
    bases = git(root, "merge-base", "--all", "HEAD", resolved).splitlines()
    require(len(bases) == 1, "required merge-base is missing or ambiguous")
    revision = bases[0]
    current = inventory(json.loads((root / CONFIG).read_text()), json.loads((root / MANIFEST).read_text()))
    old_config, old_manifest = historical(root, revision, CONFIG), historical(root, revision, MANIFEST)
    if old_config is None and old_manifest is None:
        return revision
    require(old_config is not None and old_manifest is not None, "incomplete historical ratchet inventory")
    previous = inventory(old_config, old_manifest)
    for name, old in previous.items():
        require(name in current, f"ratchet removed: {name}")
        new = current[name]
        require(new["kind"] == old["kind"], f"ratchet kind changed: {name}")
        if old["kind"] == "exact_set":
            before, after = shape_set(old["value"]), shape_set(new["value"])
            require(before == after, f"{name}: added={sorted(after - before)}, lost={sorted(before - after)}")
        else:
            require(new["value"] <= old["value"], f"{name}: maximum increased")
    return revision


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default=os.environ.get("RATCHET_BASE", "HEAD^"))
    args = parser.parse_args()
    try:
        revision = check(ROOT, args.base)
    except (OSError, ValueError, TypeError, KeyError, subprocess.CalledProcessError) as exc:
        print(f"ratchet check failed: {exc}", file=sys.stderr)
        return 1
    print(f"Agent ratchets pass against merge-base {revision}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
