"""SW-1a: exercise the hosted binding commands and read actual loaded origins.

The selection checks deliberately work against the original workflow too: its
default succeeds, but it silently ignores both a peer and an invalid binding.
Run the HostedBindingTests only in the stock hosted proof environment.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import sysconfig
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/focused-proof.yml"
PEER = "48f4a0ddbffe2b444138854777552a1a9e9a3863"


def workflow():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def step(identifier):
    return next(row for row in workflow()["jobs"]["proof"]["steps"]
                if row.get("id") == identifier)


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class SelectionTests(unittest.TestCase):
    def select(self, requested):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "outputs"
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", step("runtime-pin")["run"]],
                cwd=ROOT, env={**os.environ, "REQUESTED_RUNTIME_REF": requested,
                               "GITHUB_OUTPUT": str(output)},
                text=True, capture_output=True, check=False,
            )
            values = dict(line.split("=", 1) for line in output.read_text().splitlines()) if output.exists() else {}
            return result, values

    def test_absent_binding_preserves_successful_lock_default(self):
        result, values = self.select("")
        locked = json.loads((ROOT / "runtime.lock.json").read_text())["source_commit"]
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(values["commit"], locked)
        installer = next(row for row in workflow()["jobs"]["proof"]["steps"]
                         if row.get("name") == "Install the pinned Runtime and client")
        self.assertEqual(installer["run"], "python scripts/ci_install_runtime.py")

    def test_explicit_peer_selects_exact_distinct_commit(self):
        locked = json.loads((ROOT / "runtime.lock.json").read_text())["source_commit"]
        self.assertNotEqual(PEER, locked)
        result, values = self.select(PEER)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(values["commit"], PEER)

    def test_invalid_binding_refuses_without_lock_fallback(self):
        for requested in ("invalid-runtime-binding", " ", "main", "refs/heads/main",
                          "https://github.com/other/runtime", "a" * 39, "a" * 41,
                          PEER.upper(), PEER + "\ncommit=bad", "$(touch forbidden)"):
            with self.subTest(requested=requested):
                result, values = self.select(requested)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("commit", values)


class HostedBindingTests(unittest.TestCase):
    def test_actual_checkout_and_import_identities(self):
        """The same default/peer selector reports facts from the hosted interpreter."""
        runtime = Path(os.environ["ASTRID_RUNTIME_CHECKOUT"]).resolve()
        lock_path = ROOT / "runtime.lock.json"
        locked = json.loads(lock_path.read_text())["source_commit"]
        requested = os.environ.get("FOCUSED_RUNTIME_REF", "")
        expected = requested or locked
        record = {
            "mode": "explicit" if requested else "locked",
            "stock_runtime": locked,
            "requested_runtime": requested,
            "expected_runtime": expected,
            "agent": {"head": git(ROOT, "rev-parse", "HEAD"),
                      "tree": git(ROOT, "rev-parse", "HEAD^{tree}"),
                      "origin": git(ROOT, "remote", "get-url", "origin")},
            "runtime": {"head": git(runtime, "rev-parse", "HEAD"),
                        "tree": git(runtime, "rev-parse", "HEAD^{tree}"),
                        "origin": git(runtime, "remote", "get-url", "origin")},
            "lock_sha256": sha256(lock_path),
            "modules": {}, "distributions": {},
        }
        self.assertEqual(record["runtime"]["head"], expected)
        self.assertEqual(record["agent"]["origin"].removesuffix(".git"),
                         "https://github.com/banodoco/astrid-agent")
        self.assertEqual(record["runtime"]["origin"].removesuffix(".git"),
                         "https://github.com/banodoco/astrid-runtime")
        self.assertEqual(lock_path.read_bytes(), subprocess.check_output(
            ["git", "-C", str(ROOT), "show", "HEAD:runtime.lock.json"]))
        expected_agent = os.environ.get("FOCUSED_AGENT_SHA", os.environ.get("GITHUB_SHA"))
        self.assertIsNotNone(expected_agent, "hosted Agent SHA is required")
        self.assertEqual(record["agent"]["head"], expected_agent)
        purelib = Path(sysconfig.get_path("purelib")).resolve()
        for name, relative in (
            ("runtime_protocol", "runtime_protocol/__init__.py"),
            ("runtime_protocol.platform", "runtime_protocol/platform.py"),
            ("astrid_runtime", "astrid_runtime/__init__.py"),
            ("astrid_runtime_client", "packages/python/astrid_runtime_client/__init__.py"),
            ("astrid_runtime_client.generated", "packages/python/astrid_runtime_client/generated.py"),
        ):
            module = importlib.import_module(name)
            origin = Path(module.__file__).resolve()
            source = runtime / relative
            record["modules"][name] = {"origin": str(origin), "sha256": sha256(origin),
                                       "checkout_source": str(source), "source_sha256": sha256(source)}
            self.assertEqual(origin.read_bytes(), source.read_bytes(), name)
            if requested:
                self.assertEqual(origin, source, name)
            elif name.startswith("astrid_runtime_client"):
                self.assertEqual(origin, ROOT / relative.removeprefix("packages/python/"), name)
            else:
                self.assertTrue(origin.is_relative_to(purelib), str(origin))
        for name in ("astrid-runtime", "astrid-runtime-client"):
            direct = json.loads(importlib.metadata.distribution(name).read_text("direct_url.json"))
            record["distributions"][name] = direct
            if not requested:
                self.assertEqual(direct["url"],
                                 f"https://github.com/banodoco/astrid-runtime/archive/{locked}.tar.gz")
        print("SW-1a actual binding: " + json.dumps(record, sort_keys=True), flush=True)


if __name__ == "__main__":
    unittest.main()
