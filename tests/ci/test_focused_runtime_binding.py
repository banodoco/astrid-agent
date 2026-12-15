"""SW-1a: exercise the hosted binding commands and read actual loaded origins.

The selection checks deliberately work against the original workflow too: its
default succeeds, but it silently ignores both a peer and an invalid binding.
HostedBindingTests use the focused workflow's actual environment or prepare
a private stock binding in a fresh interpreter for the ordinary unit shard.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import textwrap
import unittest
from unittest.mock import patch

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

    def test_existing_workflow_guards_and_selector_runner_are_preserved(self):
        data = workflow()
        dispatch = data.get("on", data.get(True))["workflow_dispatch"]["inputs"]
        self.assertFalse(dispatch["runtime_ref"]["required"])
        self.assertEqual(dispatch["runtime_ref"]["type"], "string")
        self.assertEqual(data["permissions"], {"contents": "read"})
        job = data["jobs"]["proof"]
        # The os input picks the runner; a push run has no inputs and keeps ubuntu-latest.
        self.assertEqual(dispatch["os"]["default"], "ubuntu-latest")
        self.assertEqual(dispatch["os"]["options"], ["ubuntu-latest", "macos-latest", "windows-latest"])
        self.assertEqual(job["runs-on"], "${{ inputs.os || 'ubuntu-latest' }}")
        self.assertEqual(job["env"]["ASTRID_CI_JOB"], "unit-shard-${{ inputs.os || 'ubuntu-latest' }}")
        self.assertEqual(job["env"]["ASTRID_PYTEST_HARD_EXIT_ON_LEAKED_THREADS"], 1)
        self.assertEqual(job["env"]["PYTEST_ADDOPTS"], "-rA")
        checkout = next(row for row in job["steps"] if row.get("with", {}).get("path") == "astrid-runtime")
        self.assertEqual(checkout["with"]["repository"], "banodoco/astrid-runtime")
        self.assertEqual(checkout["with"]["ref"], "${{ steps.runtime-pin.outputs.commit }}")
        self.assertFalse(checkout["with"]["persist-credentials"])
        runner = next(row for row in job["steps"] if row.get("name") == "Run focused proof")
        self.assertEqual(runner["run"], "python3 .github/focused-proof.py")
        result = subprocess.run([sys.executable, str(ROOT / ".github/focused-proof.py"), "--self-test"],
                                text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class SourceBindingTests(unittest.TestCase):
    """Run the actual checkout guard on disposable, local Git fixture objects."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.agent = self.root / "agent"
        self.runtime = self.root / "runtime"
        for name, root in (("agent", self.agent), ("runtime", self.runtime)):
            root.mkdir()
            git(root, "init", "-q")
            git(root, "remote", "add", "origin", f"https://github.com/banodoco/astrid-{name}.git")
        (self.runtime / "source.txt").write_text("stock\n")
        self.locked = self.commit(self.runtime)
        (self.runtime / "source.txt").write_text("peer\n")
        self.peer = self.commit(self.runtime)
        for relative in ("runtime.lock.json", "astrid/resources/runtime.lock.json"):
            path = self.agent / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"source_commit": self.locked}) + "\n")
        self.agent_sha = self.commit(self.agent)

    def commit(self, root):
        git(root, "add", ".")
        git(root, "-c", "user.name=SW-1a fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-qm", "fixture")
        return git(root, "rev-parse", "HEAD")

    def bind(self, **overrides):
        output = self.root / "github-env"
        output.write_text("")
        env = {**os.environ, "EXPECTED_AGENT_REF": self.agent_sha,
               "EXPECTED_RUNTIME_SHA": self.peer, "LOCKED_RUNTIME_SHA": self.locked,
               "FOCUSED_RUNTIME_REF": self.peer, "BINDING_MODE": "explicit",
               "ASTRID_RUNTIME_CHECKOUT": str(self.runtime), "RUNNER_TEMP": str(self.root / "reports"),
               "GITHUB_ENV": str(output), "PYTEST_ADDOPTS": "-rA", **overrides}
        result = subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", step("source-binding")["run"]],
            cwd=self.agent, env=env, text=True, capture_output=True, check=False,
        )
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        return result, values

    def test_explicit_binding_exports_exact_sources_without_changing_locks(self):
        before = (self.agent / "runtime.lock.json").read_bytes()
        result, values = self.bind()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotEqual(self.peer, self.locked)
        self.assertEqual(values["FOCUSED_AGENT_SHA"], self.agent_sha)
        self.assertEqual(values["FOCUSED_RUNTIME_SHA"], self.peer)
        self.assertEqual(values["ASTRID_TEST_RUNTIME_COMMIT"], self.peer)
        self.assertEqual(values["PYTHONPATH"].split(os.pathsep),
                         [str(self.runtime / "packages/python"), str(self.runtime), str(self.agent)])
        self.assertEqual(values["PYTHONSAFEPATH"], "1")
        self.assertEqual(values["PYTEST_ADDOPTS"], "-rA --import-mode=importlib")
        self.assertEqual((self.agent / "runtime.lock.json").read_bytes(), before)
        self.assertEqual(git(self.agent, "status", "--porcelain"), "")

    def test_default_binding_keeps_stock_import_configuration(self):
        git(self.runtime, "checkout", "-q", self.locked)
        result, values = self.bind(EXPECTED_RUNTIME_SHA=self.locked,
                                   FOCUSED_RUNTIME_REF="", BINDING_MODE="locked")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(values["FOCUSED_RUNTIME_SHA"], self.locked)
        for key in ("PYTHONPATH", "PYTHONSAFEPATH", "PYTEST_ADDOPTS", "ASTRID_TEST_RUNTIME_COMMIT"):
            self.assertNotIn(key, values)

    def test_mismatched_selection_refuses_before_export(self):
        for overrides in ({"FOCUSED_RUNTIME_REF": "f" * 40},
                          {"BINDING_MODE": "locked"}, {"BINDING_MODE": "other"}):
            with self.subTest(overrides=overrides):
                result, values = self.bind(**overrides)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(values, {})

    def test_wrong_head_refuses_before_export(self):
        for overrides in ({"EXPECTED_AGENT_REF": "0" * 40},
                          {"EXPECTED_RUNTIME_SHA": self.locked, "FOCUSED_RUNTIME_REF": self.locked}):
            with self.subTest(overrides=overrides):
                result, values = self.bind(**overrides)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(values, {})
                self.assertIn("checkout", result.stderr)

    def test_wrong_repository_refuses_before_export(self):
        for root in (self.agent, self.runtime):
            with self.subTest(root=root.name):
                original = git(root, "remote", "get-url", "origin")
                git(root, "remote", "set-url", "origin", "https://github.com/other/astrid-runtime.git")
                result, values = self.bind()
                git(root, "remote", "set-url", "origin", original)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(values, {})
                self.assertIn("origin", result.stderr)

    def test_modified_source_refuses_before_export(self):
        (self.runtime / "source.txt").write_text("changed after checkout\n")
        result, values = self.bind()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(values, {})
        self.assertIn("modified runtime checkout", result.stderr)


class InstallationProvenanceTests(unittest.TestCase):
    """Source build metadata must not shadow the installed provenance receipt."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = self.root / "runtime"
        self.installed = self.root / "site-packages"
        self.installed.mkdir()
        self.records = {}
        for name, version, source in (
            ("astrid-runtime", "0.1.0", self.runtime),
            ("astrid-runtime-client", "0.2.15", self.runtime / "packages/python"),
        ):
            normalized = name.replace("-", "_")
            metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
            shadow = source / f"{normalized}.egg-info"
            shadow.mkdir(parents=True)
            (shadow / "PKG-INFO").write_text(metadata)
            installed = self.installed / f"{normalized}-{version}.dist-info"
            installed.mkdir()
            (installed / "METADATA").write_text(metadata)
            (installed / "direct_url.json").write_text(json.dumps({"url": source.as_uri(), "dir_info": {}}))
            self.records[name] = installed

    def read_workflow_provenance(self, *, explicit=True):
        script = step("runtime-origins")["run"].split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        start = script.index('record["distributions"] = {}')
        end = script.index('record["modules"] = {}', start)
        namespace = {"record": {"stock_runtime": "a" * 40}, "runtime": self.runtime,
                     "explicit": explicit, "importlib": importlib, "sysconfig": sysconfig, "json": json}
        paths = [str(self.runtime / "packages/python"), str(self.runtime), str(self.installed), *sys.path]
        with patch.object(sys, "path", paths), patch.object(sysconfig, "get_path", return_value=str(self.installed)):
            # Reproduce the failed hosted lookup before executing the actual
            # workflow's provenance block, including every URL/refusal check.
            self.assertIsNone(importlib.metadata.distribution("astrid-runtime").read_text("direct_url.json"))
            exec(compile(script[start:end], "workflow installation provenance", "exec"), namespace)
        return namespace["record"]["distributions"]

    def test_source_egg_info_does_not_shadow_installed_peer_provenance(self):
        actual = self.read_workflow_provenance()
        self.assertEqual(actual["astrid-runtime"]["url"], self.runtime.as_uri())
        self.assertEqual(actual["astrid-runtime-client"]["url"], (self.runtime / "packages/python").as_uri())

    def test_locked_archive_provenance_is_preserved(self):
        url = f"https://github.com/banodoco/astrid-runtime/archive/{'a' * 40}.tar.gz"
        for name, directory in self.records.items():
            direct = {"url": url, "archive_info": {}}
            if name == "astrid-runtime-client":
                direct["subdirectory"] = "packages/python"
            (directory / "direct_url.json").write_text(json.dumps(direct))
        actual = self.read_workflow_provenance(explicit=False)
        self.assertEqual(actual["astrid-runtime"]["url"], url)
        self.assertEqual(actual["astrid-runtime-client"]["subdirectory"], "packages/python")

    def test_missing_installed_distribution_refuses_despite_source_metadata(self):
        shutil.rmtree(self.records["astrid-runtime"])
        with self.assertRaisesRegex(SystemExit, "expected one installed astrid-runtime distribution"):
            self.read_workflow_provenance()

    def test_missing_installed_provenance_refuses(self):
        (self.records["astrid-runtime"] / "direct_url.json").unlink()
        with self.assertRaisesRegex(SystemExit, "missing astrid-runtime installation provenance"):
            self.read_workflow_provenance()

    def test_wrong_installed_provenance_refuses(self):
        (self.records["astrid-runtime"] / "direct_url.json").write_text(json.dumps({"url": "file:///wrong-runtime"}))
        with self.assertRaisesRegex(SystemExit, "wrong astrid-runtime installation origin"):
            self.read_workflow_provenance()

    def test_ambiguous_installed_distribution_refuses(self):
        duplicate = self.installed / "astrid_runtime-9.9.9.dist-info"
        duplicate.mkdir()
        (duplicate / "METADATA").write_text("Metadata-Version: 2.1\nName: astrid-runtime\nVersion: 9.9.9\n")
        with self.assertRaisesRegex(SystemExit, "expected one installed astrid-runtime distribution"):
            self.read_workflow_provenance()


class HostedBindingTests(unittest.TestCase):
    # The focused workflow has already checked and recorded its sources.
    # A default unit shard has the same locked installation, but its process
    # can have loaded checkout modules while collecting other tests.
    FOCUSED_KEYS = ("FOCUSED_AGENT_SHA", "FOCUSED_RUNTIME_SHA", "FOCUSED_RUNTIME_REF")

    def _run_unit_check(self, check, env):
        locked = json.loads((ROOT / "runtime.lock.json").read_text())["source_commit"]
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "github-env"
            output.write_text("")
            # Use the stock import configuration, not the unit shard's
            # checkout imports or any focused peer path overrides.
            for key in ("PYTHONPATH", "PYTHONSAFEPATH", "ASTRID_TEST_RUNTIME_COMMIT"):
                env.pop(key, None)
            env.update(EXPECTED_AGENT_REF=env["GITHUB_SHA"],
                       EXPECTED_RUNTIME_SHA=locked, LOCKED_RUNTIME_SHA=locked,
                       BINDING_MODE="locked", RUNNER_TEMP=temporary, GITHUB_ENV=str(output))
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", step("source-binding")["run"]],
                cwd=ROOT, env=env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
            self.assertEqual(values, {"FOCUSED_AGENT_SHA": env["GITHUB_SHA"],
                                      "FOCUSED_RUNTIME_SHA": locked})
            env.update(values)
            # Do not import pytest/conftest (or inherit its sys.modules).
            # Exercise the original assertions with the same interpreter,
            # installed packages, real checkout, and freshly verified receipt.
            result = subprocess.run(
                [sys.executable, "-c",
                 "import runpy, sys; "
                 "case = runpy.run_path(sys.argv[1])['HostedBindingTests'](); "
                 "getattr(case, sys.argv[2])()",
                 str(Path(__file__).resolve()), check],
                cwd=ROOT, env=env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            print(result.stdout, end="")
            print(f"SW-1a ordinary unit setup: {check} passed", flush=True)

    def _run_hosted_check(self, check, env=None):
        if env is None:
            env = os.environ.copy()
        focused = env.get("GITHUB_WORKFLOW") == "Focused proof" or any(
            key in env for key in self.FOCUSED_KEYS
        )
        if not focused:
            self._run_unit_check(check, env)
            return
        # A partial focused environment is an error, never a unit fallback.
        for key in self.FOCUSED_KEYS:
            self.assertIn(key, env)
        self.assertTrue((Path(env["RUNNER_TEMP"]) / "focused-proof/source-binding.json").is_file())
        getattr(self, check)()
        print(f"SW-1a focused setup: {check} passed", flush=True)
        if not env["FOCUSED_RUNTIME_REF"]:
            # The stock focused job has exactly the installation the unit job
            # uses. Also execute the unit setup with no focused receipt or
            # exports; its private receipt must be produced by source-binding.
            # An explicit peer job must keep its peer installation instead.
            for key in self.FOCUSED_KEYS:
                env.pop(key)
            env.pop("GITHUB_WORKFLOW", None)
            env["GITHUB_SHA"] = os.environ["FOCUSED_AGENT_SHA"]
            self._run_hosted_check(check, env)

    def test_actual_checkout_and_import_identities(self):
        self._run_hosted_check("_check_actual_checkout_and_import_identities")

    def _check_actual_checkout_and_import_identities(self):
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
            paths = list(dict.fromkeys(sysconfig.get_path(key) for key in ("purelib", "platlib")))
            installed = list(importlib.metadata.Distribution.discover(name=name, path=paths))
            self.assertEqual(len(installed), 1, f"expected one installed {name} distribution")
            provenance = installed[0].read_text("direct_url.json")
            self.assertIsNotNone(provenance, f"missing {name} installation provenance")
            direct = json.loads(provenance)
            record["distributions"][name] = direct
            if not requested:
                self.assertEqual(direct["url"],
                                 f"https://github.com/banodoco/astrid-runtime/archive/{locked}.tar.gz")
            else:
                source = runtime if name == "astrid-runtime" else runtime / "packages/python"
                self.assertEqual(direct["url"], source.as_uri())
        print("SW-1a actual binding: " + json.dumps(record, sort_keys=True), flush=True)

    def test_wrong_import_origin_refuses_before_tests(self):
        self._run_hosted_check("_check_wrong_import_origin_refuses_before_tests")

    def _check_wrong_import_origin_refuses_before_tests(self):
        """Matching bytes at an unbound location must not satisfy the import guard."""
        runtime = Path(os.environ["ASTRID_RUNTIME_CHECKOUT"]).resolve()
        with tempfile.TemporaryDirectory() as temporary:
            private = Path(temporary)
            reports = private / "focused-proof"
            reports.mkdir()
            shutil.copy2(Path(os.environ["RUNNER_TEMP"]) / "focused-proof/source-binding.json",
                         reports / "source-binding.json")
            shadow = private / "shadow"
            shutil.copytree(runtime / "packages/python/astrid_runtime_client", shadow / "astrid_runtime_client")
            roots = [shadow]
            if os.environ.get("FOCUSED_RUNTIME_REF"):
                roots.extend((runtime / "packages/python", runtime))
            roots.append(ROOT)
            env = {**os.environ, "RUNNER_TEMP": str(private), "PYTHONSAFEPATH": "1",
                   "PYTHONPATH": os.pathsep.join(map(str, roots))}
            result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", step("runtime-origins")["run"]],
                                    cwd=ROOT, env=env, text=True, capture_output=True, check=False)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            # Default Runtime remains installed; peer Runtime comes from source.
            # Keep its origin correct so the negative is specifically the client.
            self.assertIn("wrong astrid_runtime_client imported source", result.stderr)
            self.assertFalse((reports / "runtime-imports.json").exists())
        print("SW-1a wrong-origin refusal: " + result.stderr.strip(), flush=True)


class FixtureBindingTests(unittest.TestCase):
    """Exercise the existing acceptance fixture's guards without a live daemon."""

    def probe(self, scenario):
        code = textwrap.dedent('''
            import importlib, importlib.util, json, os, subprocess, sys
            from pathlib import Path
            # Bind Agent's test package without reordering Runtime/client imports.
            spec = importlib.util.spec_from_file_location("tests", Path("tests/__init__.py").resolve())
            agent_tests = importlib.util.module_from_spec(spec)
            sys.modules["tests"] = agent_tests
            spec.loader.exec_module(agent_tests)
            scenario = sys.argv[1]
            runtime = Path(os.environ["ASTRID_RUNTIME_CHECKOUT"]).resolve()
            actual = subprocess.check_output(["git", "-C", str(runtime), "rev-parse", "HEAD"], text=True).strip()
            stock = json.loads(Path("runtime.lock.json").read_text())["source_commit"]
            if scenario == "wrong-head":
                os.environ["ASTRID_TEST_RUNTIME_COMMIT"] = "0" * 40
            elif scenario == "invalid":
                os.environ["ASTRID_TEST_RUNTIME_COMMIT"] = "invalid"
            try:
                fixture = importlib.import_module("tests.sdk.test_timeline_editing_acceptance_runtime")
            except ValueError as exc:
                assert scenario == "invalid" and "exact Runtime commit" in str(exc), str(exc)
                print("SW-1a fixture: invalid explicit identity refused before setup")
                raise SystemExit(0)
            assert scenario != "invalid", "invalid identity was accepted"
            assert fixture.STOCK_RUNTIME_COMMIT == stock
            if scenario == "wrong-head":
                assert fixture.RUNTIME_COMMIT == "0" * 40
            else:
                assert fixture.RUNTIME_COMMIT == actual
            if scenario == "wrong-origin":
                from tests.helpers.runtime import use_runtime
                use_runtime()
                from runtime_protocol import timeline_commit_store
                timeline_commit_store.__file__ = str(runtime / "wrong-source.py")
            called = []
            class ReachedDaemon(Exception):
                pass
            def no_daemon(**kwargs):
                called.append(kwargs)
                raise ReachedDaemon
            class Environment:
                def setenv(self, key, value):
                    os.environ[key] = value
            try:
                fixture.editing_case.__wrapped__(None, Environment(), no_daemon)
            except ReachedDaemon:
                assert scenario == "matched" and len(called) == 1, (scenario, called)
                print("SW-1a fixture: original HEAD and import-origin assertions passed; daemon not started")
            except AssertionError:
                assert scenario in {"wrong-head", "wrong-origin"} and not called, (scenario, called)
                print("SW-1a fixture: " + scenario + " refused by original assertion before daemon")
            else:
                raise AssertionError("fixture guard did not execute")
            print(json.dumps({"stock": stock, "expected": fixture.RUNTIME_COMMIT, "actual": actual}))
        ''')
        result = subprocess.run([sys.executable, "-c", code, scenario], cwd=ROOT,
                                env=os.environ.copy(), text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        print(result.stdout, end="")

    def test_matching_source_executes_original_head_and_origin_assertions(self):
        self.probe("matched")

    def test_wrong_head_refused_by_original_fixture_assertion(self):
        self.probe("wrong-head")

    def test_wrong_origin_refused_by_original_fixture_assertion(self):
        self.probe("wrong-origin")

    def test_invalid_fixture_binding_never_falls_back(self):
        self.probe("invalid")


if __name__ == "__main__":
    unittest.main()
