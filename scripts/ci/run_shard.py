#!/usr/bin/env python3
"""The one way a CI job or a proof host runs one pytest shard.

Both runners call this script, so a suite's selector, split, durations and
Runtime binding are written once:

* GitHub Actions (``.github/workflows/ci.yml`` unit shards, ``lanes.yml``
  integration and opt-in) installs the pinned Runtime archive and runs
  ``--runtime-mode archive``.
* An EC2/proof host working from source checkouts runs ``--runtime-mode
  editable``; the same selectors, splitting and leak guard then apply.

The Runtime binding is never guessed. ``--runtime-mode`` is required, and the
mode is verified against what the interpreter actually imports before pytest
starts: an ``archive`` run whose ``runtime_protocol`` comes from a source
checkout fails, and an ``editable`` run whose Runtime is not the named checkout
fails. Nothing falls back to the other mode, and no verification is skipped.

Stdlib only; run with the interpreter that will run pytest.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNTIME_INSTALLER = ROOT / "scripts" / "ci_install_runtime.py"
SOURCE_COMMIT_ENV = "ASTRID_RUNTIME_CHECKOUT"

DEFAULT_SPLITS = 8
DEFAULT_DURATIONS_PATH = "tests/.test_durations"
# The pinned Runtime declares no requirements of its own; --no-deps is what keeps
# the agent's lock authoritative for everything else.
NO_DEPS = ("--disable-pip-version-check", "--no-input", "--no-deps")

# One selector per suite, exactly as the workflows ran them before this script:
# the unit lane is the pyproject default (no -m at all), integration excludes its
# sibling lanes, and opt-in is its own lane marker.
SUITE_SELECTORS: dict[str, str] = {
    "unit": "",
    "integration": "integration and not opt_in and not app_checkout",
    "opt-in": "opt_in",
}

# The probe reads what this interpreter imports, not what is configured. An
# editable install of a checkout is ``{"dir_info": {"editable": true}, "url":
# "file:///.../checkout"}``; a pinned archive install is a URL whose last path
# segment is the commit. ``tests/helpers/runtime.py`` reads the same field.
_PROBE = """
import json
import importlib.metadata as metadata
import json as _json
import pathlib
import sys

try:
    import runtime_protocol
except Exception as exc:  # pragma: no cover - reported, never hidden
    module_file = ""
    module_error = f"{type(exc).__name__}: {exc}"
else:
    module_file = str(pathlib.Path(runtime_protocol.__file__).resolve())
    module_error = ""

distributions = []
for distribution in metadata.distributions():
    try:
        name = distribution.metadata["Name"]
    except Exception:
        name = None
    if name is None or name.lower().replace("_", "-") != "astrid-runtime":
        continue
    distributions.append({
        "root": str(pathlib.Path(distribution.locate_file("")).resolve()),
        "direct_url": distribution.read_text("direct_url.json"),
    })

print(json.dumps({
    "executable": sys.executable,
    "module_file": module_file,
    "module_error": module_error,
    "distributions": distributions,
}))
"""

# The commit of a pinned GitHub archive URL, e.g. astrid-runtime/archive/<sha>.tar.gz.
_ARCHIVE_SUFFIXES = (".tar.gz", ".zip")


def _direct_url_info(direct_url: str | None) -> dict:
    if not direct_url:
        return {}
    try:
        info = json.loads(direct_url)
    except (json.JSONDecodeError, TypeError):
        return {}
    return info if isinstance(info, dict) else {}


def _archive_commit(direct_url: str | None) -> str | None:
    """The commit a pinned archive ``direct_url.json`` names, or None.

    Only the final path segment may name the commit: an archive URL ends in
    ``<sha>.tar.gz``, and a directory further up must not be read as one.
    """
    info = _direct_url_info(direct_url)
    vcs_info = info.get("vcs_info")
    if isinstance(vcs_info, dict) and isinstance(vcs_info.get("commit_id"), str):
        return vcs_info["commit_id"]
    url = info.get("url")
    if not isinstance(url, str):
        return None
    last = url.rsplit("#", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    for suffix in _ARCHIVE_SUFFIXES:
        if last.endswith(suffix):
            last = last[: -len(suffix)]
            break
    return last if len(last) == 40 and all(c in "0123456789abcdef" for c in last) else None


def _editable_checkout(direct_url: str | None) -> Path | None:
    """The checkout an editable ``direct_url.json`` points at, or None."""
    info = _direct_url_info(direct_url)
    if not isinstance(info.get("dir_info"), dict) or not info["dir_info"].get("editable"):
        return None
    url = info.get("url")
    if not isinstance(url, str) or not url.startswith("file:"):
        return None
    from urllib.parse import unquote, urlparse

    parsed = urlparse(url)
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
        return None
    return Path(unquote(parsed.path)).resolve()


class RuntimeModeError(RuntimeError):
    """The installed Runtime does not match the requested --runtime-mode."""



def installed_runtime(expected_commit: str, runtime: Path | None) -> tuple[list[str], dict]:
    """Install the Runtime for ``mode`` and prove which mode the interpreter imports.

    ``archive`` installs the pinned Runtime archive (tarballs, so it never needs a
    source checkout); ``editable`` installs the ``ASTRID_RUNTIME_CHECKOUT`` tree
    and its client. The probe runs before pytest, and a mismatch raises rather
    than falling back.
    """
    if expected_commit:
        archive = f"https://github.com/banodoco/astrid-runtime/archive/{expected_commit}.tar.gz"
        target = [f"astrid-runtime @ {archive}",
                  f"astrid-runtime-client @ {archive}#subdirectory=packages/python"]
    else:
        if runtime is None:
            raise RuntimeModeError(
                "editable mode needs a Runtime checkout: set ASTRID_RUNTIME_CHECKOUT "
                f"(or pass --runtime-checkout); read {RUNTIME_INSTALLER}")
        target = ["--editable", str(runtime),
                  "--editable", str(runtime / "packages" / "python")]
    return [sys.executable, "-m", "pip", "install", *NO_DEPS, *target], _probe()


def _probe() -> dict:
    result = subprocess.run([sys.executable, "-c", _PROBE], text=True, capture_output=True, check=False)
    if result.returncode != 0:
        raise RuntimeModeError(f"Runtime probe failed: {result.stdout}{result.stderr}")
    return json.loads(result.stdout)


def verify(mode: str, expected_commit: str, runtime: Path | None, report: dict) -> list[str]:
    """Assert the imported Runtime is the one ``mode`` promises; return evidence lines.

    Raises :class:`RuntimeModeError` on any doubt. Both modes require an
    ``astrid-runtime`` distribution to be installed, so this never passes because
    nothing was installed, and the probe's ``runtime_protocol`` is what decides.
    """
    module_file = report["module_file"]
    if not module_file:
        raise RuntimeModeError(
            f"{mode} mode: runtime_protocol is not importable ({report['module_error']})")
    module_path = Path(module_file)
    distributions = report["distributions"]
    if not distributions:
        raise RuntimeModeError(f"{mode} mode: no astrid-runtime distribution is installed")

    if mode == "editable":
        if runtime is None:
            raise RuntimeModeError(
                "editable mode needs a Runtime checkout: set ASTRID_RUNTIME_CHECKOUT "
                f"(or pass --runtime-checkout); read {RUNTIME_INSTALLER}")
        checkout = runtime.resolve()
        match = next((item for item in distributions
                      if _editable_checkout(item["direct_url"]) == checkout), None)
        if match is None:
            raise RuntimeModeError(
                f"editable mode: no astrid-runtime distribution is an editable install of the "
                f"checkout {checkout} (installed: "
                f"{[(_editable_checkout(item['direct_url']), _archive_commit(item['direct_url'])) for item in distributions]})")
        return [f"- Runtime mode: editable (source checkout {checkout})",
                f"- Runtime module: {module_path}"]

    match = next((item for item in distributions
                  if _archive_commit(item["direct_url"]) == expected_commit), None)
    if match is None:
        raise RuntimeModeError(
            "archive mode: the installed astrid-runtime is not the pinned archive "
            f"{expected_commit} (installed: "
            f"{[(_editable_checkout(i['direct_url']), _archive_commit(i['direct_url'])) for i in distributions]}). "
            "An editable Runtime checkout is the wrong mode here: run inside a virtualenv whose "
            "site-packages this script owns, or pass --runtime-mode editable")
    return [f"- Runtime mode: archive (pinned commit {expected_commit})",
            f"- Runtime module: {module_path}"]


def pinned_commit(root: Path = ROOT) -> str:
    lock = json.loads((root / "runtime.lock.json").read_text(encoding="utf-8"))
    commit = lock["source_commit"]
    if not isinstance(commit, str) or len(commit) != 40:
        raise RuntimeModeError(f"runtime.lock.json source_commit is not a 40-hex commit: {commit!r}")
    return commit


def pytest_command(args: argparse.Namespace) -> list[str]:
    """The pytest argv for one shard; ``--dry-run``/``--print-cmd`` print exactly this."""
    command = [sys.executable, "-m", "pytest", "-v", "-rA", "--durations=40"]
    selector = SUITE_SELECTORS[args.suite]
    if selector:
        command += ["-m", selector]
    if args.splits > 1:
        command += ["--splits", str(args.splits), "--group", str(args.group),
                    "--splitting-algorithm", "least_duration"]
    elif args.group != 1:
        raise ValueError(f"--group {args.group} needs --splits (suite {args.suite} has no shards)")
    if args.durations_path:
        command += ["--durations-path", str(args.durations_path)]
        if args.store_durations:
            command += ["--store-durations", "--clean-durations"]
    elif args.store_durations:
        raise ValueError("--store-durations needs --durations-path")
    if args.junit_xml:
        command.append(f"--junitxml={args.junit_xml}")
    return command


def run(args: argparse.Namespace) -> int:
    runtime = args.runtime_checkout
    commit = "" if args.runtime_mode == "editable" else (args.runtime_commit or pinned_commit())
    if args.runtime_mode == "editable" and runtime is None:
        override = os.environ.get(SOURCE_COMMIT_ENV)
        runtime = Path(override) if override else None
    if runtime is not None:
        runtime = runtime.expanduser().resolve()

    command = pytest_command(args)
    environment = dict(os.environ)
    environment["ASTRID_PYTEST_HARD_EXIT_ON_LEAKED_THREADS"] = "1"
    environment.setdefault("PYTHONUNBUFFERED", "1")

    print(f"run_shard: suite={args.suite} splits={args.splits} group={args.group} "
          f"runtime-mode={args.runtime_mode}", flush=True)
    print(f"run_shard: {' '.join(shlex.quote(part) for part in command)}", flush=True)
    if args.dry_run:
        # Deterministic, offline: nothing is installed and pytest is not started,
        # so a proof host can preflight the exact command in milliseconds.
        print("run_shard: dry run; nothing installed or executed", flush=True)
        return 0

    install, report = installed_runtime(commit, runtime)
    print(f"run_shard: {' '.join(shlex.quote(part) for part in install)}", flush=True)
    subprocess.run(install, check=True)
    report = _probe()
    for line in verify(args.runtime_mode, commit, runtime, report):
        print(f"run_shard: {line}", flush=True)
    result = subprocess.run(command, env=environment, check=False)
    return result.returncode


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--suite", required=True, choices=sorted(SUITE_SELECTORS))
    parser.add_argument("--runtime-mode", required=True, choices=("archive", "editable"),
                        help="archive: install the pinned Runtime tarball; "
                             "editable: install ASTRID_RUNTIME_CHECKOUT and require it to be imported")
    parser.add_argument("--splits", type=int, default=DEFAULT_SPLITS)
    parser.add_argument("--group", type=int, default=1)
    parser.add_argument("--durations-path", default=DEFAULT_DURATIONS_PATH)
    parser.add_argument("--store-durations", action="store_true")
    parser.add_argument("--junit-xml")
    parser.add_argument("--runtime-checkout", type=Path,
                        help=f"editable source tree; defaults to ${SOURCE_COMMIT_ENV}")
    parser.add_argument("--runtime-commit",
                        help="archive commit to install; defaults to runtime.lock.json source_commit")
    parser.add_argument("--dry-run", "--print-cmd", dest="dry_run", action="store_true",
                        help="print the pytest command and exit without installing or running")
    args = parser.parse_args(argv)
    if args.splits < 1:
        parser.error("--splits must be at least 1")
    if not 1 <= args.group <= args.splits:
        parser.error(f"--group must be between 1 and --splits ({args.splits})")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return run(parse_args(argv))
    except (RuntimeModeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"run_shard: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
