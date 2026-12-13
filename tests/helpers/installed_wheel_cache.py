"""Session-scoped Astrid wheel build and shared pip cache for installed tests.

The installed-wheel tests used to rebuild the wheel and download every
dependency from a cold cache in each test, which pushed them past the
suite timeout under load.  This helper builds the wheel once per pytest
session (under the pytest basetemp) and gives every pip install in the
session the same cache directory (also under the basetemp, never the
user's cache), so wheels downloaded by an earlier install in the session
are reused instead of re-downloaded.  Hash checking is unchanged: the
wheel build still installs the hashed build lock, and the per-test venv
still installs the hashed runtime lock with ``--require-hashes``; pip
verifies cached wheels against those hashes exactly as downloaded ones.

Each test still gets its own fresh venv from :func:`build_installed_harness`,
because a test may mutate its installed copy.  The harness is then attached
(:meth:`InstalledArtifactHarness.attach`), which verifies that every hashed
file in the wheel's RECORD matches the installed copy.

The venv/install steps are done here, test-side, rather than by
``InstalledArtifactHarness.build``: that method builds its dependency
install environment from a workspace-local ``HOME`` and does not forward
``PIP_CACHE_DIR``, so a session cache set in the pytest environment cannot
reach its hashed dependency install.  Setting the cache explicitly on each
pip subprocess run from here is what makes the shared cache reach pip.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from astrid.core.foundation.paths import venv_python
from scripts.reshape.installed_artifact import (
    BUILD_LOCK,
    RUNTIME_LOCK,
    InstalledArtifactError,
    InstalledArtifactHarness,
    _copy_ignore,
    _pip_network_environment,
    _redact_output,
    inspect_wheel,
    select_single_wheel,
)

ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True, slots=True)
class InstalledWheelSession:
    """The once-per-session wheel, its hashed runtime lock, and the pip cache."""

    root: Path
    pip_cache_dir: Path
    wheel: Path
    runtime_lock: Path


def _pip_environment(home: Path, tmp: Path, pip_cache_dir: Path) -> dict[str, str]:
    """Environment for a pip subprocess that must use the session cache."""
    home.mkdir(parents=True, exist_ok=True)
    tmp.mkdir(parents=True, exist_ok=True)
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "TMPDIR": str(tmp),
        "TMP": str(tmp),
        "TEMP": str(tmp),
        "PYTHONNOUSERSITE": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        # The shared session cache: pip reuses wheels already downloaded by
        # an earlier install in this session instead of fetching them again.
        "PIP_CACHE_DIR": str(pip_cache_dir),
        **_pip_network_environment(),
    }


def _run_checked(command: list[str], *, cwd: Path, env: dict[str, str], what: str) -> None:
    result = subprocess.run(
        command, cwd=cwd, env=env, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise InstalledArtifactError(
            f"{what} failed:\n{_redact_output(result.stdout + result.stderr)}"
        )


def _build_wheel_once(
    session_root: Path, pip_cache_dir: Path
) -> tuple[Path, Path]:
    """Build the Astrid wheel once, with the hashed build lock, for the session."""
    workspace = session_root / "wheel-build"
    source_snapshot = workspace / "source"
    dist_dir = workspace / "dist"
    build_venv_dir = workspace / "build-venv"
    shutil.copytree(ROOT, source_snapshot, ignore=_copy_ignore)
    dist_dir.mkdir(parents=True, exist_ok=True)
    build_lock = source_snapshot / BUILD_LOCK
    runtime_lock = source_snapshot / RUNTIME_LOCK
    assert build_lock.is_file(), build_lock
    assert runtime_lock.is_file(), runtime_lock

    pip_cache_dir.mkdir(parents=True, exist_ok=True)
    env = _pip_environment(
        workspace / "pip-home", workspace / "pip-tmp", pip_cache_dir
    )
    _run_checked(
        [sys.executable, "-m", "venv", str(build_venv_dir)],
        cwd=workspace,
        env=env,
        what="isolated build venv creation",
    )
    build_python = venv_python(build_venv_dir)
    _run_checked(
        [
            str(build_python),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-input",
            "--require-hashes",
            "-r",
            str(build_lock),
        ],
        cwd=workspace,
        env=env,
        what="hashed build-tool installation",
    )
    _run_checked(
        [
            str(build_python),
            "-m",
            "build",
            "--wheel",
            "--no-isolation",
            "--outdir",
            str(dist_dir),
        ],
        cwd=source_snapshot,
        env=env,
        what="wheel build",
    )
    wheel = select_single_wheel(dist_dir)
    artifact = inspect_wheel(wheel)
    assert artifact.distribution.lower().replace("-", "_") == "astrid", artifact
    return wheel, runtime_lock


# One build per pytest session, keyed by that session's basetemp.  The
# fixture below is normally registered once for the whole session (via
# ``pytest_plugins`` in the test modules), but this guard keeps the
# build-once/shared-cache property even if the fixture is ever reached
# through more than one module.
_SESSION_CACHE: dict[str, InstalledWheelSession] = {}


@pytest.fixture(scope="session")
def installed_wheel_session(tmp_path_factory: pytest.TempPathFactory) -> InstalledWheelSession:
    """Build the wheel once per session and provide the shared pip cache.

    The session root comes from ``tmp_path_factory.mktemp``, so the wheel
    and the pip cache live under the pytest basetemp for this session and
    nowhere else (in particular, not in the user's own pip cache).
    """
    basetemp = str(Path(tmp_path_factory.getbasetemp()).resolve())
    if basetemp in _SESSION_CACHE:
        return _SESSION_CACHE[basetemp]
    root = tmp_path_factory.mktemp("installed-wheel-cache")
    pip_cache_dir = root / "pip-cache"
    wheel, runtime_lock = _build_wheel_once(root, pip_cache_dir)
    session = InstalledWheelSession(
        root=root, pip_cache_dir=pip_cache_dir, wheel=wheel, runtime_lock=runtime_lock
    )
    _SESSION_CACHE[basetemp] = session
    return session


def build_installed_harness(
    session: InstalledWheelSession, *, workspace: Path
) -> InstalledArtifactHarness:
    """Create one fresh venv in ``workspace`` from the session wheel.

    The venv is new on every call (a test may mutate its installed copy);
    only the wheel file and the pip cache are shared.  Dependencies come
    from the hashed runtime lock with ``--require-hashes``, as before.
    """
    workspace_path = Path(workspace).expanduser().resolve()
    workspace_path.mkdir(parents=True, exist_ok=True)
    venv_dir = workspace_path / "venv"
    env = _pip_environment(
        workspace_path / "pip-home",
        workspace_path / "pip-tmp",
        session.pip_cache_dir,
    )
    _run_checked(
        [sys.executable, "-m", "venv", str(venv_dir)],
        cwd=workspace_path,
        env=env,
        what="isolated venv creation",
    )
    child_python = venv_python(venv_dir)
    assert child_python.is_file(), child_python
    _run_checked(
        [
            str(child_python),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-input",
            "--require-hashes",
            "-r",
            str(session.runtime_lock),
        ],
        cwd=workspace_path,
        env=env,
        what="hashed runtime dependency installation",
    )
    _run_checked(
        [
            str(child_python),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-input",
            "--no-deps",
            "--no-index",
            str(session.wheel),
        ],
        cwd=workspace_path,
        env=env,
        what="wheel installation",
    )
    _run_checked(
        [str(child_python), "-m", "pip", "check"],
        cwd=workspace_path,
        env=env,
        what="locked installed environment pip check",
    )
    return InstalledArtifactHarness.attach(
        ROOT, wheel=session.wheel, venv_dir=venv_dir, workspace=workspace_path
    )
