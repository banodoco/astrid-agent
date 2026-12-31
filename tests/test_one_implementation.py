"""Plan 38: account for every Agent identity and source-closure observation."""

from dataclasses import dataclass, replace
from pathlib import Path
import re
import shutil

import pytest


REPO = Path(__file__).resolve().parents[1]
SOURCE_DIRS = ("astrid", "scripts")
PRIMITIVES = (
    "LOCAL_PEERTOKEN", "LOCAL_PEERPID", "SO_PEERCRED", "SO_PEERPIDFD",
    "getpeereid", "audit_token_to_pid", "proc_signal_with_audittoken",
    "task_name_for_pid", "pidfd_open(", "pidfd_send_signal(",
    "kernel/random/boot_id", "proc-start-ticks:", "ps-lstart:",
    "windows-creation:",
)
CLOSURE_PATHS = (
    "astrid/core/execution/generic_host.py",
    "astrid/omp_agent.py", "astrid/__init__.py", "astrid/version.py",
    "astrid/__main__.py", "astrid/runtime_cli.py",
)
PROC_STAT = "/proc/<pid>/stat"


@dataclass(frozen=True)
class Pair:
    path: str
    primitive: str
    count: int
    kind: str
    reason: str
    owner: str | None = None
    due: str | None = None
    owner_status: str | None = None


# Every identity primitive and source-closure observation under `astrid/` and
# `scripts/` is accounted for here. The identity residues (PRIMITIVES plus the
# /proc stat read) are duplicates awaiting the approved 38-15 migration onto the
# single reviewed provider home, `runtime_protocol/`: 38-09 pinned 21 of them
# with owner_status `carry-approved`, and 38-LAND-F2 recorded three
# release/19/main arrivals (RunPod warm attestation boot identity, RunPod warm
# attestation process observation, RunPod worker birth-scope format) against the
# same named owner with owner_status `open`, because that owner has not accepted
# them yet. This checked-in owner-status snapshot must be changed to `closed`
# when the owner record closes; the guard then fails until the residue is
# removed or reassigned. The declarative entries are source-path strings in data
# or prose, not measuring logic, and intentionally have no owner or due release;
# 38-LAND-F2 recorded three release/19/main arrivals of that kind.
PAIRS = (
    Pair("astrid/console.py", PROC_STAT, 1, "duplicate-pending-38-15",
         "console.py::process_started_at retains its /proc self-stat observer.",
         "38-15", "Release 18", "carry-approved"),
    Pair("astrid/core/execution/custody_broker.py", "LOCAL_PEERTOKEN", 3,
         "duplicate-pending-38-15", "Darwin peer credential primitive remains in custody broker.",
         "38-15", "Release 18", "carry-approved"),
    Pair("astrid/core/execution/custody_broker.py", "audit_token_to_pid", 6,
         "duplicate-pending-38-15", "Darwin audit-token identity primitive remains in custody broker.",
         "38-15", "Release 18", "carry-approved"),
    Pair("astrid/core/execution/custody_broker.py", "proc_signal_with_audittoken", 5,
         "duplicate-pending-38-15", "Darwin audit-token signalling primitive remains in custody broker.",
         "38-15", "Release 18", "carry-approved"),
    Pair("astrid/core/execution/custody_broker.py", "task_name_for_pid", 8,
         "duplicate-pending-38-15", "Darwin task identity primitive remains in custody broker.",
         "38-15", "Release 18", "carry-approved"),
    Pair("astrid/core/execution/custody_broker.py", "ps-lstart:", 2,
         "duplicate-pending-38-15", "Custody broker process identity observation remains pending migration.",
         "38-15", "Release 18", "carry-approved"),
    Pair("astrid/core/execution/custody_broker.py", "pidfd_open(", 1,
         "duplicate-pending-38-15", "Custody broker pidfd identity observation remains pending migration.",
         "38-15", "Release 18", "carry-approved"),
    Pair("astrid/core/execution/custody_broker.py", "pidfd_send_signal(", 1,
         "duplicate-pending-38-15", "Custody broker pidfd signalling remains pending migration.",
         "38-15", "Release 18", "carry-approved"),
    Pair("astrid/core/execution/platform_helpers.py", "pidfd_open(", 1,
         "duplicate-pending-38-15", "Platform-helper pidfd anchor (a reaped leader's pinned pid) remains pending migration.",
         "38-15", "Release 18", "open"),
    Pair("astrid/core/execution/process_group.py", "proc-start-ticks:", 1,
         "duplicate-pending-38-15", "Process-group birth observation remains pending migration.",
         "38-15", "Release 18", "carry-approved"),
    Pair("astrid/core/execution/process_group.py", "ps-lstart:", 1,
         "duplicate-pending-38-15", "Process-group process observation remains pending migration.",
         "38-15", "Release 18", "carry-approved"),
    Pair("astrid/core/execution/vibecomfy_engine_adapter.py", "ps-lstart:", 3,
         "duplicate-pending-38-15", "VibeComfy engine process observation remains pending migration.",
         "38-15", "Release 18", "carry-approved"),
    Pair("astrid/core/generation/engine_custody.py", "SO_PEERCRED", 1,
         "duplicate-pending-38-15", "Engine peer credential observation remains pending migration.",
         "38-15", "Release 18", "carry-approved"),
    Pair("astrid/packs/runpod/attestation.py", "kernel/random/boot_id", 1,
         "duplicate-pending-38-15", "RunPod warm-attestation pod boot identity observation remains pending migration to the runtime_protocol provider home.",
         "38-15", "Release 18", "open"),
    Pair("astrid/packs/runpod/attestation.py", PROC_STAT, 1,
         "duplicate-pending-38-15", "RunPod warm-attestation process start identity observation remains pending migration to the runtime_protocol provider home.",
         "38-15", "Release 18", "open"),
    Pair("astrid/packs/runpod/worker_process.py", PROC_STAT, 1,
         "duplicate-pending-38-15", "RunPod worker process identity observation remains pending migration.",
         "38-15", "Release 18", "carry-approved"),
    Pair("astrid/packs/runpod/worker_process.py", "pidfd_open(", 1,
         "duplicate-pending-38-15", "RunPod worker pidfd identity observation remains pending migration.",
         "38-15", "Release 18", "carry-approved"),
    Pair("astrid/packs/runpod/worker_process.py", "pidfd_send_signal(", 1,
         "duplicate-pending-38-15", "RunPod worker pidfd signalling remains pending migration.",
         "38-15", "Release 18", "carry-approved"),
    Pair("astrid/packs/runpod/worker_process.py", "proc-start-ticks:", 1,
         "duplicate-pending-38-15", "RunPod worker birth-scope format description remains pending migration to the runtime_protocol provider home.",
         "38-15", "Release 18", "open"),
    Pair("astrid/sdk/host_bootstrap.py", "windows-creation:", 3,
         "duplicate-pending-38-15", "Windows process creation identity encoding remains pending migration.",
         "38-15", "Release 18", "carry-approved"),
    Pair("astrid/sdk/host_bootstrap.py", PROC_STAT, 1,
         "duplicate-pending-38-15", "Host bootstrap process observer remains pending migration.",
         "38-15", "Release 18", "carry-approved"),
    Pair("scripts/installed_product_surface.py", PROC_STAT, 1,
         "duplicate-pending-38-15", "Installed product surface process observer remains pending migration.",
         "38-15", "Release 18", "carry-approved"),
    Pair("scripts/m4_6_process_observer.py", PROC_STAT, 1,
         "duplicate-pending-38-15", "M4.6 process observer remains pending migration.",
         "38-15", "Release 18", "carry-approved"),
    Pair("scripts/native_service_adapter.py", PROC_STAT, 1,
         "duplicate-pending-38-15", "Native service adapter process observer remains pending migration.",
         "38-15", "Release 18", "carry-approved"),
    Pair("scripts/pinokio_platform_adapter.py", PROC_STAT, 1,
         "duplicate-pending-38-15", "Pinokio platform adapter process observer remains pending migration.",
         "38-15", "Release 18", "carry-approved"),
    Pair("astrid/core/execution/managed_step_support.py",
         "astrid/core/execution/generic_host.py", 1, "declarative-reference",
         "managed_step_support.py docstring names the composition module beside it; prose, not an identity measurement."),
    Pair("astrid/core/execution/measured_hivemind_custody.py",
         "astrid/core/execution/generic_host.py", 1, "declarative-reference",
         "measured_hivemind_custody.py docstring names the composition module beside it; prose, not an identity measurement."),
    Pair("astrid/core/generation/engine_bootstrap.py", "astrid/__init__.py", 1,
         "declarative-reference", "engine_bootstrap.py::_FILES declares a source path string."),
    Pair("astrid/core/generation/engine_bootstrap.py", "astrid/version.py", 1,
         "declarative-reference", "engine_bootstrap.py::_FILES declares a source path string."),
    Pair("astrid/core/rendering/_local_schema.py", "astrid/__init__.py", 1,
         "declarative-reference", "_local_schema.py::READER_INPUTS declares a source path string."),
    Pair("astrid/core/rendering/_registry_origin.py", "astrid/__init__.py", 1,
         "declarative-reference", "_registry_origin.py::carrier_origins declares a source path string."),
    Pair("astrid/packs/cloud_tools/modal_worker.py", "astrid/version.py", 1,
         "declarative-reference", "modal_worker.py comment explains pyproject.toml as a repo input by naming the module that reads it; prose, not an identity measurement."),
    Pair("scripts/check_core_pack_boundary.py", "astrid/omp_agent.py", 1,
         "declarative-reference", "check_core_pack_boundary.py blocklist declares a source path string."),
    Pair("scripts/ci_windows_journey.py", "astrid/core/execution/generic_host.py", 2,
         "declarative-reference", "ci_windows_journey.py checks declared source paths; it does not measure identity."),
    Pair("scripts/failure_mode_executor.py", "astrid/__init__.py", 1,
         "declarative-reference", "failure_mode_executor.py declares a source path string."),
    Pair("scripts/failure_mode_executor.py", "astrid/version.py", 1,
         "declarative-reference", "failure_mode_executor.py declares a source path string."),
    Pair("scripts/reshape/authority_lint.py", "astrid/__init__.py", 1,
         "declarative-reference", "authority_lint.py declares a source path string."),
    Pair("scripts/reshape/authority_lint.py", "astrid/core/execution/generic_host.py", 2,
         "declarative-reference", "authority_lint.py names the composition module in prose/configuration."),
)


CLAIMS_LEFT = (
    "38-15 (approved Release 18 carry): migrate the listed duplicate observations "
    "to their single provider home. The declarative path references are not "
    "identity measurements and remain outside that migration claim. 38-LAND-F2 "
    "reconciled this inventory with release/19/main: three arrivals carry the same "
    "named owner with owner_status `open` until 38-15 accepts them, and three are "
    "declarative path references. The 38-LAND remediation recorded one further "
    "arrival against the same owner: the platform-helper pidfd anchor."
)


def _reads_proc_stat(source: str) -> bool:
    return bool(
        re.search(r"/proc/[^\r\n]*?/stat\b", source)
        or (
            re.search(r"['\"]/proc(?:/[^'\"\r\n]*)?['\"]", source)
            and re.search(r"['\"]stat['\"]", source)
        )
    )


def scan(root: Path) -> dict[tuple[str, str], int]:
    """Return every identity primitive and exact source-path reference."""
    found: dict[tuple[str, str], int] = {}
    for directory in SOURCE_DIRS:
        package = root / directory
        assert package.is_dir(), f"missing source directory: {directory}"
        for path in sorted(package.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            relative = path.relative_to(root).as_posix()
            source = path.read_text(encoding="utf-8")
            for token in (*PRIMITIVES, *CLOSURE_PATHS):
                count = source.count(token)
                if count:
                    found[(relative, token)] = count
            if _reads_proc_stat(source):
                found[(relative, PROC_STAT)] = 1
    return found


def _describe(pairs: set[tuple[str, str]]) -> str:
    return "\n".join(f"{path}: {primitive}" for path, primitive in sorted(pairs))


def _assert_inventory_current(
    found: dict[tuple[str, str], int], pairs: tuple[Pair, ...] = PAIRS,
) -> None:
    keys = [(pair.path, pair.primitive) for pair in pairs]
    assert len(keys) == len(set(keys)), "duplicate exact-pair metadata entries"
    expected = {(pair.path, pair.primitive): pair.count for pair in pairs}
    unexpected = set(found) - set(expected)
    stale = {
        key for key, count in expected.items()
        if found.get(key) != count
    }
    assert not unexpected, "new identity/source pairs:\n" + _describe(unexpected)
    assert not stale, "missing or changed exact pairs:\n" + _describe(stale)
    for pair in pairs:
        if pair.kind == "duplicate-pending-38-15":
            assert (pair.owner == "38-15" and pair.due == "Release 18"
                    and pair.owner_status in {"carry-approved", "open"}), (
                f"invalid or closed owner for {pair.path}: {pair.primitive} "
                f"({pair.owner_status})"
            )
        else:
            assert (pair.kind == "declarative-reference" and pair.owner is None
                    and pair.due is None and pair.owner_status is None), (
                f"declarative reference has an owner/due: {pair.path}: {pair.primitive}"
            )


def test_exact_inventory_has_no_new_or_stale_pairs():
    assert len([p for p in PAIRS if p.kind == "duplicate-pending-38-15"]) == 25
    assert len([p for p in PAIRS if p.kind == "declarative-reference"]) == 13
    assert CLAIMS_LEFT.startswith("38-15 (approved Release 18 carry)")
    _assert_inventory_current(scan(REPO))


def test_closed_pending_owner_is_rejected():
    closed = tuple(
        replace(pair, owner_status="closed") if pair.owner == "38-15" else pair
        for pair in PAIRS
    )
    with pytest.raises(AssertionError, match="invalid or closed owner"):
        _assert_inventory_current(scan(REPO), closed)


@pytest.fixture
def source_copy(tmp_path):
    for directory in SOURCE_DIRS:
        (tmp_path / directory).mkdir()
    for relative in {pair.path for pair in PAIRS}:
        source = REPO / relative
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    return tmp_path


@pytest.mark.parametrize(
    ("line", "primitive"),
    [
        pytest.param("peer = 'SO_PEERCRED'", "SO_PEERCRED", id="peer-credential"),
        pytest.param("os.pidfd_send_signal(pidfd, signal.SIGTERM)",
                     "pidfd_send_signal(", id="pidfd-signal"),
        pytest.param('path = f"/proc/{pid}/stat"', PROC_STAT, id="proc-stat"),
        pytest.param('module = "astrid/core/execution/generic_host.py"',
                     "astrid/core/execution/generic_host.py", id="closure-path"),
    ],
)
def test_planted_copy_fails_with_file_and_primitive(source_copy, line, primitive):
    relative = "scripts/planted_copy.py"
    path = source_copy / relative
    path.write_text(line + "\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="new identity/source pairs") as failure:
        _assert_inventory_current(scan(source_copy))
    assert f"{relative}: {primitive}" in str(failure.value)


def test_stale_source_pair_is_rejected(source_copy):
    relative, primitive = ("astrid/core/execution/custody_broker.py", "LOCAL_PEERTOKEN")
    path = source_copy / relative
    source = path.read_text(encoding="utf-8")
    path.write_text(source.replace(primitive, "REMOVED_PRIMITIVE"), encoding="utf-8")
    with pytest.raises(AssertionError, match="missing or changed exact pairs") as failure:
        _assert_inventory_current(scan(source_copy))
    assert f"{relative}: {primitive}" in str(failure.value)
