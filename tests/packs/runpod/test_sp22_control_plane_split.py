"""Plan 54 SP-22: the control plane is one module, and a job only reads it.

Two things are proved here, both on CPU against the repo's own machine fakes:

* the import boundary — no module reaches control-plane verification
  (``astrid.packs.runpod.attestation`` and the installation comparison) except
  the control plane that owns it and the placement that implements it. The
  job-path modules named below must reach it only through
  ``astrid.packs.runpod.control_plane``, and the exact surface they use is
  asserted, so a job-path addition that starts verifying for itself fails here;
* a warm job performs exactly one control-plane update, and it is acknowledged
  before success is reported — a withheld acknowledgement is a withheld success.
"""

from __future__ import annotations

import ast
import pathlib
from typing import Any

import pytest

from astrid.core.execution.machine_run import run_on_machine
from astrid.packs.runpod import control_plane

from tests.packs.runpod.test_generation_preparation import retained as retained  # noqa: F401
from tests.packs.runpod.test_machine import machine_case as machine_case  # noqa: F401
from tests.packs.runpod.test_remote_placement import sources as sources  # noqa: F401
from tests.packs.runpod.test_sp6_end_of_job_ordering import warm_case as warm_case  # noqa: F401
from tests.packs.runpod.test_target_selection import case as case  # noqa: F401
from tests.packs.runpod.test_warm_session import (  # noqa: F401
    lease_selection_case as lease_selection_case, small_lease as small_lease,
)

REPO = pathlib.Path(__file__).resolve().parents[3]
ASTRID = REPO / "astrid"

#: The job path: the modules that run one job on a claimed machine and start one
#: engine on the pod. Neither may verify a control-plane fact for itself.
JOB_PATH_MODULES = (
    "astrid.packs.runpod.machine",
    "astrid.core.generation.managed_preparation",
)

#: The only modules that may reach control-plane verification: the control plane
#: that owns the lease, deadlines, idle expiry, attestation and reset, and the
#: placement that implements the installation comparison it calls.
CONTROL_PLANE_MODULES = (
    "astrid.packs.runpod.control_plane",
    "astrid.packs.runpod.remote_placement",
)

#: The exact control-plane surface each job-path module is allowed to use, and
#: nowhere else. A new call from the job path is a deliberate change here.
ALLOWED_JOB_PATH_SURFACE = {
    "astrid.packs.runpod.machine": frozenset({
        "JOB_ENV", "acknowledge_job", "attestation_command", "attestation_timing",
        "parse_decision", "reset", "save_job_facts", "verify_canonical_installation",
    }),
    "astrid.core.generation.managed_preparation": frozenset({
        "compare_warm", "install_stamp_exists", "invalidate_install", "note_decision",
        "record_engine_start", "warm_context",
    }),
}

#: The verification a job path must never reach. The D2 warm stamp is the whole
#: comparison of an installation; nothing else may read or write it.
VERIFICATION = ("astrid.packs.runpod.attestation",)
VERIFICATION_CALLS = ("_attested_installed", "_canonical_installed")


def _module_name(path: pathlib.Path) -> str:
    return str(path.relative_to(REPO).with_suffix("")).replace("/", ".")


def _from_base(node: ast.ImportFrom, module: str) -> str:
    """Resolve an ``ImportFrom`` to the module it names, relative or absolute."""
    base = node.module or ""
    if not node.level:
        return base
    parts = module.split(".")[:-node.level]
    return ".".join(parts + ([base] if base else []))


def _imported_modules(tree: ast.Module, module: str) -> set[str]:
    """Every module dotted name the tree imports, at any nesting depth."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = _from_base(node, module)
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names)
    return found


def _verification_reach(path: pathlib.Path) -> set[str]:
    """What this module does that only the control plane may do."""
    module = _module_name(path)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    reach: set[str] = set()
    for name in _imported_modules(tree, module):
        if name in VERIFICATION or name.startswith(tuple(m + "." for m in VERIFICATION)):
            reach.add("import:" + name)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in VERIFICATION_CALLS:
                reach.add("call:" + node.func.attr)
    return reach


def _rendered_control_plane_surface(path: pathlib.Path) -> frozenset[str]:
    """The names this module reads from ``control_plane`` (its alias name)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return frozenset(
        node.attr for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
        and node.value.id == "control_plane"
    )


@pytest.fixture(scope="module")
def control_plane_reach() -> dict[str, set[str]]:
    """Every module in ``astrid/`` that verifies a control-plane fact."""
    reach: dict[str, set[str]] = {}
    for path in sorted(ASTRID.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        # Cheap pre-filter; the precise answer comes from the AST below.
        if not any(token in source for token in ("attestation",) + VERIFICATION_CALLS):
            continue
        found = _verification_reach(path)
        if found:
            reach[_module_name(path)] = found
    return reach


def test_no_job_path_module_reaches_control_plane_verification(control_plane_reach):
    """The card's named proof: the job path cannot verify for itself."""
    for module in JOB_PATH_MODULES:
        assert control_plane_reach.get(module, set()) == set(), (
            f"{module} reaches control-plane verification: {sorted(control_plane_reach.get(module, ()))}")


def test_only_the_control_plane_and_the_placement_may_verify_a_control_plane_fact(control_plane_reach):
    """The allow-set is exactly what it says: a new job path that verifies breaks this."""
    assert sorted(control_plane_reach) == sorted(CONTROL_PLANE_MODULES)
    assert control_plane_reach["astrid.packs.runpod.control_plane"] == {
        "call:_attested_installed", "call:_canonical_installed",
        "import:astrid.packs.runpod.attestation"}


def test_the_job_path_reaches_the_control_plane_through_one_named_surface():
    """The job path talks to the control plane, and to nothing else in it."""
    reach = {module: _rendered_control_plane_surface(REPO / (module.replace(".", "/") + ".py"))
             for module in JOB_PATH_MODULES}
    assert reach == ALLOWED_JOB_PATH_SURFACE
    # The surface is real: machine.py neither imports the stamp nor compares an
    # installation itself, and managed_preparation.py does not either.
    for module in JOB_PATH_MODULES:
        assert "acknowledge_job" in reach[module] or "compare_warm" in reach[module]


def test_a_warm_job_makes_exactly_one_acknowledged_control_plane_update(warm_case, monkeypatch):
    """One update per job, acknowledged before the job is reported as a success."""
    events: list[str] = []
    acks: list[Any] = []
    comparisons: list[Any] = []
    acknowledge, verify = control_plane.acknowledge_job, control_plane.verify_installation

    def counted_acknowledge(*args, **kwargs):
        ack = acknowledge(*args, **kwargs)
        acks.append(ack)
        events.append("acknowledged")
        return ack

    def counted_verify(*args, **kwargs):
        comparisons.append(kwargs.get("verification_seconds"))
        return verify(*args, **kwargs)

    monkeypatch.setattr(control_plane, "acknowledge_job", counted_acknowledge)
    monkeypatch.setattr(control_plane, "verify_installation", counted_verify)

    fetched = run_on_machine(warm_case.case.machine, warm_case.job,
                             destination=warm_case.output, cancelled=lambda: False)
    events.append("success")

    assert events == ["acknowledged", "success"]
    assert len(acks) == 1, "a warm job performs exactly one control-plane update"
    assert len(comparisons) == 1, "and the one comparison inside it is the control plane's"
    assert warm_case.settlement.starts, "the job really ran on the pod"

    record = warm_case.case.read()
    ack = acks[0]
    assert ack.operation_id == record["operation_id"]
    assert ack.job == {"id": warm_case.settlement.starts[0], "state": "exited"}
    assert ack.installed == record["lease"]["preparation"]["installed"]
    assert events.index("acknowledged") < events.index("success")
    assert fetched["result"]["status"] == "completed"


def test_a_warm_job_whose_acknowledgement_is_refused_is_not_reported_as_success(warm_case, monkeypatch):
    """An unacknowledged control-plane update is an unreported job, never a result."""
    def refuse(*args, **kwargs):
        raise RuntimeError("control-plane update refused")

    monkeypatch.setattr(control_plane, "acknowledge_job", refuse)

    with pytest.raises(RuntimeError, match="control-plane update refused"):
        run_on_machine(warm_case.case.machine, warm_case.job,
                       destination=warm_case.output, cancelled=lambda: False)
    # The job ran, and it is not reported as one: its lease records the failure.
    assert warm_case.settlement.starts, "the job really ran on the pod"
    assert warm_case.case.read()["lease"]["last_job"]["outcome"] == "failed"
