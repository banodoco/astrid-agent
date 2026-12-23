"""One shard command, one Runtime binding: what CI and a proof host both call.

The command construction is asserted exactly, because it is the whole contract
between the two runners; the verification tests only exercise the pure
``verify`` seam, so they never need a Runtime installed to prove that a mismatch
fails instead of silently running against the wrong mode.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))

import run_shard  # noqa: E402


def args(**overrides) -> Namespace:
    values = {
        "suite": "unit", "runtime_mode": "archive", "splits": 8, "group": 3,
        "durations_path": "tests/.test_durations", "store_durations": True,
        "junit_xml": None, "runtime_checkout": None, "runtime_commit": None, "dry_run": False,
    }
    values.update(overrides)
    return Namespace(**values)


def report(module_file: str, roots: dict[str, str | None]) -> dict:
    return {
        "executable": sys.executable,
        "module_file": module_file,
        "module_error": "",
        "distributions": [{"root": root, "direct_url": direct_url} for root, direct_url in roots.items()],
    }


COMMIT = "7" * 40


def resolved(path: Path) -> Path:
    """macOS /var is a symlink to /private/var: compare the paths the probe would print."""
    return Path(os.path.realpath(path))


class PytestCommandTests(unittest.TestCase):
    def test_unit_shard_matches_the_default_lane_selector(self):
        command = run_shard.pytest_command(args(suite="unit", group=3))
        self.assertEqual(command[:5], [sys.executable, "-m", "pytest", "-v", "-rA"])
        self.assertIn("--durations=40", command)
        # The unit lane is exactly the pyproject default: no -m marker expression at all.
        self.assertNotIn("-m", command[3:])
        self.assertEqual(command[command.index("--splits"):], [
            "--splits", "8", "--group", "3", "--splitting-algorithm", "least_duration",
            "--durations-path", "tests/.test_durations", "--store-durations", "--clean-durations",
        ])
        self.assertNotIn("--junitxml", command)

    def test_integration_selector_excludes_its_sibling_lanes(self):
        command = run_shard.pytest_command(args(suite="integration", splits=4, group=2,
                                                 durations_path=None, store_durations=False))
        self.assertEqual(command[command.index("-m", 3) + 1],
                         "integration and not opt_in and not app_checkout")
        self.assertEqual(command[command.index("--splits"):],
                         ["--splits", "4", "--group", "2", "--splitting-algorithm", "least_duration"])

    def test_opt_in_shard_and_unsharded_suite(self):
        sharded = run_shard.pytest_command(args(suite="opt-in", splits=2, group=2,
                                                 durations_path=None, store_durations=False))
        self.assertEqual(sharded[sharded.index("-m", 3) + 1], "opt_in")
        self.assertEqual(sharded[sharded.index("--splits"):],
                         ["--splits", "2", "--group", "2", "--splitting-algorithm", "least_duration"])
        # A suite with no shards omits the split flags rather than inventing group 1.
        single = run_shard.pytest_command(args(suite="opt-in", splits=1, group=1,
                                                durations_path=None, store_durations=False))
        self.assertNotIn("--splits", single)
        self.assertNotIn("--group", single)

    def test_junit_report_is_appended_when_requested(self):
        command = run_shard.pytest_command(args(junit_xml="shard-3.xml", store_durations=False))
        self.assertEqual(command[-1], "--junitxml=shard-3.xml")

    def test_group_without_splits_and_store_without_path_are_refused(self):
        with self.assertRaises(ValueError):
            run_shard.pytest_command(args(suite="opt-in", splits=1, group=2))
        with self.assertRaises(ValueError):
            run_shard.pytest_command(args(durations_path=None, store_durations=True))


class DryRunTests(unittest.TestCase):
    def run_dry(self, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "ci" / "run_shard.py"), *extra],
            text=True, capture_output=True, check=False, cwd=str(ROOT),
        )

    def test_dry_run_prints_the_command_without_installing_or_running(self):
        result = self.run_dry("--suite", "integration", "--splits", "4", "--group", "2",
                              "--runtime-mode", "archive", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        printed = [line for line in result.stdout.splitlines() if line.startswith("run_shard: ") and "pytest" in line]
        self.assertEqual(len(printed), 1, result.stdout)
        command = printed[0].removeprefix("run_shard: ")
        self.assertIn("-m 'integration and not opt_in and not app_checkout'", command)
        self.assertIn("--splits 4 --group 2 --splitting-algorithm least_duration", command)
        self.assertIn("dry run", result.stdout)

    def test_print_cmd_prints_the_same_line_as_dry_run(self):
        result = self.run_dry("--suite", "unit", "--group", "1", "--runtime-mode", "archive", "--print-cmd")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("pip install", result.stdout)

    def test_runtime_mode_is_required(self):
        result = self.run_dry("--suite", "unit")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--runtime-mode", result.stderr)

    def test_unknown_suite_is_refused(self):
        result = self.run_dry("--suite", "nightly", "--runtime-mode", "archive")
        self.assertEqual(result.returncode, 2)


class VerificationTests(unittest.TestCase):
    """PEP 610 origin decides the mode; nothing here needs a Runtime installed."""

    def archive_report(self, root: str, commit: str = COMMIT) -> dict:
        url = f"https://github.com/banodoco/astrid-runtime/archive/{commit}.tar.gz"
        return report(f"{root}/runtime_protocol/__init__.py", {root: json.dumps({"url": url})})

    def editable_report(self, checkout: Path) -> dict:
        return report(str(checkout / "runtime_protocol" / "__init__.py"),
                      {"/venv/lib/python3.11/site-packages":
                       json.dumps({"dir_info": {"editable": True}, "url": checkout.as_uri()})})

    def test_archive_accepts_the_pinned_archive_and_reports_it(self):
        root = "/venv/lib/python3.11/site-packages"
        evidence = run_shard.verify("archive", COMMIT, None, self.archive_report(root))
        self.assertTrue(any(COMMIT in line for line in evidence), evidence)

    def test_archive_rejects_an_editable_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = resolved(Path(directory))
            with self.assertRaises(run_shard.RuntimeModeError) as caught:
                run_shard.verify("archive", COMMIT, None, self.editable_report(checkout))
        self.assertIn("archive mode", str(caught.exception))

    def test_archive_rejects_a_different_commit(self):
        with self.assertRaises(run_shard.RuntimeModeError):
            run_shard.verify("archive", COMMIT, None,
                             self.archive_report("/venv/lib/python3.11/site-packages", commit="8" * 40))

    def test_archive_does_not_read_a_commit_out_of_a_directory_name(self):
        """A URL whose directory names a commit must not be mistaken for the pinned archive."""
        root = "/venv/lib/python3.11/site-packages"
        url = f"https://github.com/banodoco/astrid-runtime/archive/{COMMIT}/tree.zip"
        with self.assertRaises(run_shard.RuntimeModeError):
            run_shard.verify("archive", COMMIT, None,
                             report(f"{root}/runtime_protocol/__init__.py",
                                    {root: json.dumps({"url": url})}))

    def test_editable_requires_the_named_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = resolved(Path(directory))
            evidence = run_shard.verify("editable", "", checkout, self.editable_report(checkout))
            self.assertTrue(any("editable" in line for line in evidence), evidence)
            # The same checkout can still be refused when it is not the one named.
            other = resolved(Path(directory)) / "other"
            with self.assertRaises(run_shard.RuntimeModeError):
                run_shard.verify("editable", "", other, self.editable_report(checkout))

    def test_editable_rejects_an_archive_install(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = resolved(Path(directory))
            with self.assertRaises(run_shard.RuntimeModeError):
                run_shard.verify("editable", "", checkout,
                                 self.archive_report("/venv/lib/python3.11/site-packages"))

    def test_missing_runtime_and_missing_checkout_are_refused(self):
        absent = report("", {})
        absent["module_error"] = "ModuleNotFoundError: No module named 'runtime_protocol'"
        with self.assertRaises(run_shard.RuntimeModeError):
            run_shard.verify("archive", COMMIT, None, absent)
        with self.assertRaises(run_shard.RuntimeModeError):
            run_shard.verify("editable", "", None, absent)

    def test_no_distribution_is_not_a_pass(self):
        with self.assertRaises(run_shard.RuntimeModeError):
            run_shard.verify("archive", COMMIT, None,
                             report("/somewhere/runtime_protocol/__init__.py", {}))

    def test_pinned_commit_comes_from_the_lock(self):
        locked = json.loads((ROOT / "runtime.lock.json").read_text())["source_commit"]
        self.assertEqual(run_shard.pinned_commit(), locked)


class RuntimeInstallTests(unittest.TestCase):
    def test_archive_install_uses_the_lock_commit_and_no_deps(self):
        command, _report = run_shard.installed_runtime(COMMIT, None)
        self.assertEqual(command[:4], [sys.executable, "-m", "pip", "install"])
        self.assertIn("--no-deps", command)
        archive = f"https://github.com/banodoco/astrid-runtime/archive/{COMMIT}.tar.gz"
        self.assertIn(f"astrid-runtime @ {archive}", command)
        self.assertIn(f"astrid-runtime-client @ {archive}#subdirectory=packages/python", command)

    def test_editable_install_targets_the_checkout_and_its_client(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = resolved(Path(directory))
            command, _report = run_shard.installed_runtime("", checkout)
            self.assertEqual(command[6:], ["--no-deps", "--editable", str(checkout),
                                           "--editable", str(checkout / "packages" / "python")])
        with self.assertRaises(run_shard.RuntimeModeError):
            run_shard.installed_runtime("", None)


class WorkflowTests(unittest.TestCase):
    """Both runners call this script; neither keeps its own pytest invocation."""

    def workflow(self, name: str) -> dict:
        return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))

    def commands(self, name: str) -> list[str]:
        steps = [step for job in self.workflow(name)["jobs"].values() for step in job.get("steps", [])]
        return [step["run"] for step in steps if isinstance(step.get("run"), str)]

    def test_workflows_run_shards_through_this_script(self):
        runs = {name: self.commands(name) for name in ("ci.yml", "lanes.yml")}
        shard_runs = [run for runs_for_file in runs.values() for run in runs_for_file
                      if "scripts/ci/run_shard.py" in run]
        self.assertEqual(len(shard_runs), 3, shard_runs)
        for run in shard_runs:
            self.assertIn("--runtime-mode archive", run)
            self.assertNotIn("python -m pytest", run)
        suites = {run.split("--suite", 1)[1].split()[0] for run in shard_runs}
        self.assertEqual(suites, {"unit", "integration", "opt-in"})


if __name__ == "__main__":
    unittest.main()
