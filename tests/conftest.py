from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
sys.dont_write_bytecode = True
if sys.pycache_prefix is None:
    _pycache_prefix = Path(tempfile.mkdtemp(prefix="astrid-pycache-"))
    # Only this process moves its bytecode; children inherit PYTHONDONTWRITEBYTECODE.
    sys.pycache_prefix = str(_pycache_prefix)
    atexit.register(lambda: shutil.rmtree(_pycache_prefix, ignore_errors=True))

from astrid.core.foundation import project_paths as paths
from astrid.core.pack import source_setup
from astrid.core.subprocess_env import (
    TASK_ITEM_ID_ENV,
    TASK_ITERATION_ENV,
    TASK_PROJECT_ENV,
    TASK_RUN_ID_ENV,
    TASK_STEP_ID_ENV,
)
from tests.lanes import pytest_collection_modifyitems, pytest_configure, pytest_ignore_collect  # noqa: F401  (lanes, skip registry and guard, fd guard)
from tests.process_groups import ProcessGroups
from tests import runpod_guard

# Repo-wide safety net: tests never reach RunPod (see tests/runpod_guard.py).
runpod_guard.scrub_credentials()
runpod_guard.install()


@pytest.fixture(autouse=True)
def _installer_private_home(request):
    """Keep installer state and service registrations inside each test's root."""
    path = request.path
    if path.parent != Path(__file__).parent or not path.name.startswith("test_installer_"):
        return

    request.getfixturevalue("_sandboxed_home_and_projects")
    monkeypatch = request.getfixturevalue("monkeypatch")
    home = Path(os.environ["HOME"])
    for name, relative in (
        ("XDG_CONFIG_HOME", ".config"),
        ("XDG_RUNTIME_DIR", "runtime"),
    ):
        directory = home / relative
        directory.mkdir(parents=True)
        monkeypatch.setenv(name, str(directory))
    if os.name == "nt":
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
        monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))

    # These tests model an interactive terminal; explicit opt-out cases pass
    # their own environment to style(). Hosted CI otherwise disables animation.
    if (path.name == "test_installer_progress.py" or
            (path.name == "test_installer_lifecycle.py" and
             request.node.name == "test_update_on_a_terminal_leaves_one_checked_line_per_phase")):
        monkeypatch.delenv("CI", raising=False)


@pytest.fixture(autouse=True)
def _no_runpod_network_or_credentials(request):
    """Name the running test in guard errors and keep RunPod credentials out of the env."""
    runpod_guard.scrub_credentials()
    runpod_guard.set_current_test(request.node.nodeid)
    try:
        yield
    finally:
        runpod_guard.set_current_test("<outside a test>")


@pytest.fixture(autouse=True)
def _editing_motion_pack(request, monkeypatch):
    """Editing fixtures retain R10 motion coverage through real pack discovery.

    Dependency tests can override ASTRID_PACKS_PATH to model absent/broken packs.
    Keep the collection out of pack-discovery tests, which own their inventories.
    """
    relative = request.path.relative_to(Path(__file__).parent)
    timeline_files = {"test_cli_add_layer.py", "test_cli_edit_flags.py",
                      "test_cli_native_sheet.py", "test_verbs_working_copy.py"}
    selected = (relative.parts[0] in {"sdk", "editing_conformance"}
                or (relative.parts[:2] == ("packs", "timeline") and relative.name in timeline_files)
                or (relative.as_posix() == "v10/test_domain_cli_projects_timelines.py"
                    and request.node.name.startswith("test_timeline_editing_guidance_consumes_its_json")))
    if not selected:
        yield
        return
    collection = str(Path(__file__).parent / "fixtures" / "packs")
    from astrid.core.element.registry import clear_default_registry_cache, load_default_registry

    monkeypatch.setenv("ASTRID_PACKS_PATH", collection)
    clear_default_registry_cache()
    try:
        registry = load_default_registry()
        assert {"am-sprite", "am-type", "am-snap-plate"} <= {item.id for item in registry.list("effects")}
        yield
    finally:
        clear_default_registry_cache()


@pytest.fixture(autouse=True)
def _installer_live_identity(request):
    """Hermetic installer runs: the live Runtime reports the selected version's identity.

    The run receipt (astrid.installer.outcome) probes the live Runtime over HTTP.
    No test daemon answers that, so by default the selected version stands in for
    it; a run that leaves the old version selected still fails its post-condition.
    Tests that model the live Runtime separately patch ``probe_live`` themselves.

    This stand-in hides a Runtime that never comes up on the selected version. A test
    that requests ``real_live_probe`` keeps the real probe and models the Runtime itself.
    """
    if "real_live_probe" in request.fixturenames:
        yield
        return
    try:
        from astrid.installer import installation
    except ImportError:
        yield
        return

    def selected_identity(_data_root, program_root=None):
        try:
            version = installation.current(program_root) if program_root is not None else None
        except Exception:  # noqa: BLE001 - an unreadable selection has no live identity
            return None
        if version is None:
            return None
        return {"release": version.release, "managed_by": version.managed_by, "instance_id": "test"}

    # Not the monkeypatch fixture: requesting it here would reorder every test's
    # monkeypatch teardown after the test's own fixtures.
    original = installation.probe_live
    installation.probe_live = selected_identity
    try:
        yield
    finally:
        installation.probe_live = original


@pytest.fixture
def real_live_probe():
    """Opt out of ``_installer_live_identity``: ``installation.probe_live`` stays the real probe."""
    return None


@pytest.fixture
def owned_process_groups():
    """Own process groups explicitly launched by this test until teardown."""
    owner = ProcessGroups()
    try:
        yield owner
    finally:
        owner.terminate_all()


@pytest.fixture
def real_runtime(tmp_path, owned_process_groups):
    """Start a real Runtime daemon on a temp realm; the one way a test gets one (testing plan AT-1).

    ``real_runtime()`` starts the daemon at ``tmp_path/realm`` with its support root at ``tmp_path/support``.
    ``real_runtime(realm, support_root=..., **daemon_options)`` starts one at a given realm (a restart reuses
    it; the support root is made owner-only like the launcher's); ``commit=`` runs the Runtime as of that commit. The Runtime comes from ``tests.helpers.runtime``'s
    locator (``ASTRID_RUNTIME_CHECKOUT``). Every daemon is stopped at teardown.
    """
    from tests.helpers.runtime import new_runtime_daemon

    def start(realm=None, *, support_root=None, commit=None, **daemon_options):
        if realm is None:
            realm, support_root = tmp_path / "realm", support_root or tmp_path / "support"
        if support_root is not None:
            # The installed launcher keeps the support root owner-only (0o700); the host refuses to read
            # discovery evidence from a wider directory.
            Path(support_root).mkdir(parents=True, exist_ok=True)
            Path(support_root).chmod(0o700)
            daemon_options["support_root"] = support_root
        daemon = new_runtime_daemon(realm, commit=commit, **daemon_options).start()
        owned_process_groups.add_cleanup(daemon.stop)
        return daemon

    return start


def pytest_sessionfinish(session, exitstatus):
    """Fail after killing runtime daemons/hosts rooted in pytest basetemp."""
    _ = exitstatus
    import signal
    import subprocess
    import time

    try:
        basetemp = Path(session.config._tmp_path_factory.getbasetemp()).resolve()
        listing = subprocess.run(["ps", "-axo", "pid=,pgid=,command="], capture_output=True, text=True, check=True).stdout
    except (AttributeError, OSError, subprocess.CalledProcessError) as exc:
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_line(f"WARNING: daemon/host session guard could not inspect processes: {exc}")
        return
    leaked = []
    for line in listing.splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) != 3:
            continue
        try:
            pid, pgid = int(fields[0]), int(fields[1])
        except ValueError:
            continue
        command = fields[2]
        is_runtime = "runtime_protocol" in command and "start" in command and "--root" in command
        is_host = "generic_host" in command and "--support-root" in command
        if not (is_runtime or is_host):
            continue
        tokens = command.split()
        roots = []
        for option in ("--root", "--support-root"):
            if option in tokens and tokens.index(option) + 1 < len(tokens):
                roots.append(tokens[tokens.index(option) + 1].strip("'\""))
            roots.extend(token.split("=", 1)[1].strip("'\"") for token in tokens if token.startswith(option + "="))
        if any(_under_basetemp(root, basetemp) for root in roots):
            leaked.append((pid, pgid, command))
    if not leaked:
        return
    groups = {pgid for _, pgid, _ in leaked if pgid != os.getpgrp()}
    for pgid in groups:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            # PermissionError: seccomp sandboxes (e.g. OpenShell) deny process-group
            # kills; still report the leak below instead of losing the summary.
            pass
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and any(_group_exists(pgid) for pgid in groups):
        time.sleep(0.02)
    for pgid in groups:
        if _group_exists(pgid):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    session.config.pluginmanager.get_plugin("terminalreporter").write_line(
        f"ERROR: killed daemon/host processes left under pytest basetemp: {leaked!r}"
    )
    session.exitstatus = pytest.ExitCode.TESTS_FAILED


def _under_basetemp(candidate: str, parent: Path) -> bool:
    try:
        return Path(candidate).resolve().is_relative_to(parent)
    except (OSError, ValueError):
        return False


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False

if "ASTRID_TIMELINE_COMPOSITION_SRC" not in os.environ:
    _package_src = Path(tempfile.mkdtemp(prefix="astrid-timeline-composition-src-"))
    os.environ["ASTRID_TIMELINE_COMPOSITION_SRC"] = str(_package_src)
    atexit.register(lambda: shutil.rmtree(_package_src, ignore_errors=True))


# v10 prep (Fix #1, brief caveat): each pack's ``run.py`` now calls
# ``guard_canonical_entrypoint()`` at module-top, so any test that imports
# ``astrid.packs.<X>.run`` would otherwise exit with code 2. Set the marker
# env var once at conftest load so test collection (and any internal
# import chain that brushes a pack's run module) flows through cleanly.
# Production callers continue to set this in the subprocess env via the
# canonical runners.
os.environ.setdefault("ASTRID_INTERNAL_INVOCATION", "1")


def _clear_task_env() -> None:
    """Scrub raw task-run env that tests may mutate outside monkeypatch."""

    for name in (
        TASK_RUN_ID_ENV,
        TASK_PROJECT_ENV,
        TASK_STEP_ID_ENV,
        TASK_ITEM_ID_ENV,
        TASK_ITERATION_ENV,
    ):
        os.environ.pop(name, None)


@pytest.fixture(autouse=True)
def _sandboxed_home_and_projects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Sandbox home, managed pack sources, workspace config, and projects.

    Every test gets tmp-backed state roots so no test writes into the real
    ``~/.astrid`` or the user's projects directory. The legacy session
    autouse seed (identity and session) was retired
    with the task-mode session layer.
    """

    _clear_task_env()
    # This fixture is function-scoped, so keep all state roots under the
    # function-scoped tmp_path. Using tmp_path_factory here retained three
    # roots for every test until session end and exhausted disk in the full
    # 7,000+ test suite before the installed-artifact lanes could start.
    astrid_home = tmp_path / "astrid-home"
    home = tmp_path / "home"
    xdg_state_home = tmp_path / "xdg-state"
    xdg_data_home = tmp_path / "xdg-data"
    projects_root = tmp_path / "projects"
    workspace_config_dir = tmp_path / "workspace-config"
    for root in (astrid_home, home, xdg_state_home, xdg_data_home, projects_root, workspace_config_dir):
        root.mkdir()
    monkeypatch.setenv("ASTRID_HOME", str(astrid_home))
    # Child processes may intentionally receive only HOME after the subprocess
    # environment filter removes XDG/source selectors. Keep that fallback local.
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ASTRID_WORKSPACE_CONFIG_DIR", str(workspace_config_dir))
    # Managed pack discovery reads these XDG roots directly; ASTRID_HOME does
    # not redirect pack-sources.json or the managed pack cache. Ignore ambient
    # source selectors so a developer's active ~/.local/state inventory cannot
    # leak into otherwise isolated tests. Tests that exercise source setup can
    # still opt in by setting these values after this autouse fixture runs.
    monkeypatch.setenv("XDG_STATE_HOME", str(xdg_state_home))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data_home))
    for name in (
        source_setup.SOURCE_DECLARATIONS_ENV,
        source_setup.SOURCE_STATE_ENV,
        source_setup.SOURCE_DATA_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    # Seed PROJECTS_ROOT to a tmp dir so tests never touch the real
    # projects root. Tests that need their own projects-root override this
    # with their own monkeypatch.setenv.
    monkeypatch.setenv(paths.PROJECTS_ROOT_ENV, str(projects_root))
    yield
    _clear_task_env()


class InMemoryAppState:
    """A stand-in for the Runtime's per-user app-state store (versioned, idempotent writes)."""

    def __init__(self):
        self.documents = {}
        self.receipts = {}

    def get_user_app_state(self, key):
        content, version = self.documents.get(key, (None, 0))
        return {"content": None if content is None else __import__("copy").deepcopy(content), "version": version}

    def update_user_app_state(self, key, content, *, expected_version, idempotency_key):
        import copy
        from astrid.sdk.workspace_client import WorkspaceClientError

        if (key, idempotency_key) in self.receipts:
            return self.receipts[(key, idempotency_key)]
        _, version = self.documents.get(key, (None, 0))
        if version != expected_version:
            raise WorkspaceClientError(409, "version_conflict", "app-state version changed")
        self.documents[key] = (copy.deepcopy(dict(content)), version + 1)
        result = {"content": copy.deepcopy(dict(content)), "version": version + 1}
        self.receipts[(key, idempotency_key)] = result
        return result


@pytest.fixture(autouse=True)
def generation_settings_store():
    """Generation settings live in the Runtime; every test gets an empty in-memory one."""
    from astrid.core.generation import settings

    store = InMemoryAppState()
    settings.set_store_factory(lambda: store)
    yield store
    settings.set_store_factory(None)


@pytest.fixture(autouse=True)
def _h3_engine_facts():
    """h3_av imports nothing from Astrid; its host installs the engine facts (production: each run.py)."""
    from astrid.core.generation.engine_facts import comfyui_facts
    from astrid.packs.h3_av.shared import engine_facts
    engine_facts.install(comfyui_facts())


# 38-L proof-only observation. Original predicates run once, on their original
# arguments. Only allowlisted categories are written to the pytest summary.
_R17_OBSERVATIONS = {}
_R17_REASONS = {
    "Linux PID namespace observation unavailable", "Linux effective UID observation unavailable",
    "Linux process record interrupted after stat observation",
    "Linux process incarnation, effective UID or topology changed during observation",
    "Linux process incarnation or topology changed across census",
    "Linux process topology interrupted after stat observation",
    "Linux process topology unavailable or changed", "process appeared during census",
    "process disappeared during census", "enumerated process disappeared",
    "dying process is not a zombie witness", "malformed Linux process stat",
    "malformed Linux process topology", "negative Linux process topology",
    "unknown Linux process state", "malformed Linux process status uid",
    "Linux process status uid out of range", "Linux PID namespace observation malformed",
}


def _r17_reason(reason):
    if reason in _R17_REASONS:
        return reason
    if isinstance(reason, str) and reason.startswith("[Errno 13]"):
        return "permission-denied"
    if isinstance(reason, str) and reason.startswith("[Errno 2]"):
        return "not-found"
    return "other-redacted" if reason else "none"


def _r17_capture(stage, snapshot, predicate, state):
    unknown = getattr(snapshot, "unknown", {})
    pid = state.get("pid")
    row = state.get("row")
    classification = next((name for name in ("unknown", "outside_scope", "identity_unavailable",
                          "unverified_parents") if pid in getattr(snapshot, name, ())), "none")
    clock = getattr(snapshot, "topology_clock", None)
    scope = getattr(snapshot, "topology_scope", None)
    scope_ok = bool(clock) and scope == {"boot_id": clock.get("boot_id"), "pidns_inode": clock.get("pidns_inode")}
    if predicate == "row-age-or-link" and isinstance(row, dict):
        tick = row.get("start_ticks")
        if not isinstance(tick, str) or not tick.isascii() or not tick.isdigit():
            predicate = "tick-unavailable"
        elif int(tick) >= state["oldest"]:
            predicate = "same-or-newer"
        elif row["parent_pid"] in state["owned"]:
            predicate = "owned-parent"
        else:
            predicate = "private-group-or-session"
    elif predicate == "row-or-owned":
        predicate = "owned" if pid in state.get("owned", ()) else "no-topology"
    first = next(iter(unknown), None)
    summary = (stage, predicate, classification, _r17_reason(unknown.get(first)),
               _r17_reason(unknown.get(pid)), "clock-scope-match" if scope_ok else "clock-scope-missing-or-different",
               "unknown-with-topology" if first in getattr(snapshot, "topology", {}) else "no-unknown-topology")
    _R17_OBSERVATIONS.setdefault((stage, bool(unknown)), summary)


@pytest.fixture(scope="session", autouse=True)
def _r17_observe_coverage():
    from astrid.core.execution import process_group as pg, platform_helpers as ph
    original_tree, original_global = pg._tree_census_complete, pg._census_complete
    cases = {207: "unavailable", 212: "scope-clock-or-anchor", 215: "birth-clock-mismatch",
             223: "row-or-owned", 228: "malformed-topology", 233: "row-age-or-link",
             240: "live-mismatch", 245: "exit-mismatch"}
    def observe(frame, event, result):
        if event != "return" or result is not False:
            return
        if frame.f_code is ph._scoped_linux_rows_excludable.__code__:
            state = frame.f_locals
            _r17_capture("launch", state["snapshot"], cases.get(frame.f_lineno, "other-refusal"), state)
        elif frame.f_code is original_tree.__code__ and frame.f_lineno in (316, 320):
            _r17_capture("tree", frame.f_locals["snapshot"], "custody" if frame.f_lineno == 316 else "root-binding", {})
        elif frame.f_code is ph._scoped_linux_census_complete.__code__ and frame.f_lineno in (190, 196):
            _r17_capture("tree", frame.f_locals["snapshot"], "unavailable-or-unexplained", {})
    def tree(process, snapshot):
        if sys.getprofile() is not None:
            return original_tree(process, snapshot)
        sys.setprofile(observe)
        try:
            return original_tree(process, snapshot)
        finally:
            sys.setprofile(None)
    def complete(snapshot):
        result = original_global(snapshot)
        caller = sys._getframe(1).f_code
        if not result and caller.co_filename.endswith("/sdk/host_bootstrap.py"):
            _r17_capture("host", snapshot, "global-completeness", {})
        return result
    pg._tree_census_complete, pg._census_complete = tree, complete
    try:
        yield
    finally:
        pg._tree_census_complete, pg._census_complete = original_tree, original_global


def pytest_terminal_summary(terminalreporter):
    for summary in _R17_OBSERVATIONS.values():
        terminalreporter.write_line("R17-OBS " + " | ".join(summary))
    if not _R17_OBSERVATIONS:
        terminalreporter.write_line("R17-OBS no in-process coverage refusal observed")
