"""Plan 38: keep native identity and source-closure primitives in one home."""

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
    "astrid/core/execution/generic_host.py", "astrid/core", "astrid/sdk",
    "astrid/omp_agent.py", "astrid/__init__.py", "astrid/version.py",
    "astrid/__main__.py", "astrid/runtime_cli.py",
)
PROC_STAT = "/proc/<pid>/stat"

# (file, token): (expected occurrence count, owner row, reason). Counts make
# adding another copy in an already-pending file fail just like adding a file.
PENDING = {
    ('astrid/console.py', '/proc/<pid>/stat'): (1, 'console observer owner', 'Console self-process status retains its stdlib proc observer.'),
    ('astrid/core/cli/domain_media.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/cli/domain_output.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/cli/domain_references.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/execution/custody_broker.py', 'LOCAL_PEERTOKEN'): (3, 'A1 / 38-07', 'A1 Darwin custody primitive remains until the Runtime backend is proved and adopted.'),
    ('astrid/core/execution/custody_broker.py', 'audit_token_to_pid'): (6, 'A1 / 38-07', 'A1 Darwin custody primitive remains until the Runtime backend is proved and adopted.'),
    ('astrid/core/execution/custody_broker.py', 'pidfd_open('): (1, 'A1/A2 / 38-07 and 38-06', 'Custody broker identity observation remains until A1/A2 provider migration completes.'),
    ('astrid/core/execution/custody_broker.py', 'pidfd_send_signal('): (1, 'A1/A2 / 38-07 and 38-06', 'Custody broker identity observation remains until A1/A2 provider migration completes.'),
    ('astrid/core/execution/custody_broker.py', 'proc_signal_with_audittoken'): (5, 'A1 / 38-07', 'A1 Darwin custody primitive remains until the Runtime backend is proved and adopted.'),
    ('astrid/core/execution/custody_broker.py', 'ps-lstart:'): (2, 'A1/A2 / 38-07 and 38-06', 'Custody broker identity observation remains until A1/A2 provider migration completes.'),
    ('astrid/core/execution/custody_broker.py', 'task_name_for_pid'): (8, 'A1 / 38-07', 'A1 Darwin custody primitive remains until the Runtime backend is proved and adopted.'),
    ('astrid/core/execution/platform_helpers.py', 'pidfd_open('): (1, 'A2 / 38-06', 'A2 birth or process-group observer remains pending provider migration.'),
    ('astrid/core/execution/process_group.py', '/proc/<pid>/stat'): (1, 'A2 / 38-06', 'A2 birth or process-group observer remains pending provider migration.'),
    ('astrid/core/execution/process_group.py', 'proc-start-ticks:'): (1, 'A2 / 38-06', 'A2 birth or process-group observer remains pending provider migration.'),
    ('astrid/core/execution/process_group.py', 'ps-lstart:'): (1, 'A2 / 38-06', 'A2 birth or process-group observer remains pending provider migration.'),
    ('astrid/core/execution/task_scope.py', 'pidfd_open('): (1, 'A2 / 38-06', 'A2 birth or process-group observer remains pending provider migration.'),
    ('astrid/core/execution/vibecomfy_engine_adapter.py', 'ps-lstart:'): (3, 'A2 / 38-06', 'A2 birth or process-group observer remains pending provider migration.'),
    ('astrid/core/foundation/paths.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/gateway/help.py', 'astrid/core'): (2, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/generation/_engine_release_entry.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/generation/engine_bootstrap.py', 'astrid/__init__.py'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/generation/engine_bootstrap.py', 'astrid/core'): (10, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/generation/engine_bootstrap.py', 'astrid/version.py'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/generation/engine_custody.py', 'SO_PEERCRED'): (1, 'engine peer owner', 'Engine peer handshake retains its credential observation pending provider migration.'),
    ('astrid/core/generation/engine_readiness.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/generation/engine_release.py', 'astrid/core'): (13, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/generation/verbs.py', 'astrid/sdk'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/media.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/pack/_cli_shared.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/pack/cli_basic.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/pack/cli_parser.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/pack/cli_search.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/pack/imports.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/pack/loader.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/pack/validate_layout.py', 'astrid/core'): (3, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/registry/base.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/rendering/_local_schema.py', 'astrid/__init__.py'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/rendering/_local_schema.py', 'astrid/core'): (8, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/rendering/_registry_origin.py', 'astrid/__init__.py'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/rendering/_registry_origin.py', 'astrid/core'): (4, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/rendering/fixtures/renderer_parity/remotion_backend_wrapper.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/rendering/remotion_runtime.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/rendering/scaffold.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/core/structure.py', 'astrid/core'): (6, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/installer/backend.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/packs/__init__.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/packs/rendering/actions/timeline_visualize/composed_frame.py', 'astrid/core'): (2, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/packs/runpod/pod_bootstrap.py', 'astrid/core'): (2, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/packs/runpod/worker_process.py', '/proc/<pid>/stat'): (1, 'RunPod worker owner', 'RunPod worker owns peer-bound cleanup and its process observer pending provider migration.'),
    ('astrid/packs/runpod/worker_process.py', 'pidfd_open('): (1, 'RunPod worker owner', 'RunPod worker owns peer-bound cleanup and its process observer pending provider migration.'),
    ('astrid/packs/runpod/worker_process.py', 'pidfd_send_signal('): (1, 'RunPod worker owner', 'RunPod worker owns peer-bound cleanup and its process observer pending provider migration.'),
    ('astrid/packs/timeline/cli.py', 'astrid/core'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/packs/timeline/cli_find.py', 'astrid/sdk'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/sdk/host_bootstrap.py', '/proc/<pid>/stat'): (1, 'A2 / 38-06', 'A2 host-bootstrap zombie and platform birth observers remain pending provider migration.'),
    ('astrid/sdk/host_bootstrap.py', 'windows-creation:'): (3, 'A2 / 38-06', 'A2 host-bootstrap zombie and platform birth observers remain pending provider migration.'),
    ('astrid/sdk/timeline/model.py', 'astrid/sdk'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/sdk/timeline/words.py', 'astrid/sdk'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('astrid/sdk/timeline_checkout.py', 'astrid/sdk'): (1, 'source closure owner', 'Package source-closure, import, or layout code references this component path.'),
    ('scripts/check_core_pack_boundary.py', 'astrid/core'): (7, '38-09 script owner', 'check_core_pack_boundary.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/check_core_pack_boundary.py', 'astrid/omp_agent.py'): (1, '38-09 script owner', 'check_core_pack_boundary.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/check_core_pack_boundary.py', 'astrid/sdk'): (1, '38-09 script owner', 'check_core_pack_boundary.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/ci_windows_journey.py', 'astrid/core'): (2, '38-09 script owner', 'ci_windows_journey.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/ci_windows_journey.py', 'astrid/core/execution/generic_host.py'): (2, '38-09 script owner', 'ci_windows_journey.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/failure_mode_executor.py', 'astrid/__init__.py'): (1, '38-09 script owner', 'failure_mode_executor.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/failure_mode_executor.py', 'astrid/version.py'): (1, '38-09 script owner', 'failure_mode_executor.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/gen_audio_curves.py', 'astrid/core'): (3, '38-09 script owner', 'gen_audio_curves.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/gen_doc_patch_schema.py', 'astrid/core'): (1, '38-09 script owner', 'gen_doc_patch_schema.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/gen_remotion_types.py', 'astrid/core'): (1, '38-09 script owner', 'gen_remotion_types.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/installed_product_surface.py', '/proc/<pid>/stat'): (1, '38-09 script owner', 'installed product surface process observer retains a stdlib /proc stat read for its qualification job.'),
    ('scripts/journey_windows_acl_capture.py', 'astrid/core'): (1, '38-09 script owner', 'journey_windows_acl_capture.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/m4_6_process_observer.py', '/proc/<pid>/stat'): (1, '38-09 script owner', 'M4.6 native process observer retains a stdlib /proc stat read for its qualification job.'),
    ('scripts/native_service_adapter.py', '/proc/<pid>/stat'): (1, '38-09 script owner', 'native service adapter observer retains a stdlib /proc stat read for its qualification job.'),
    ('scripts/pinokio_platform_adapter.py', '/proc/<pid>/stat'): (1, '38-09 script owner', 'Pinokio platform adapter observer retains a stdlib /proc stat read for its qualification job.'),
    ('scripts/project_astrid_motion.py', 'astrid/core'): (2, '38-09 script owner', 'project_astrid_motion.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/reshape/authority_lint.py', 'astrid/__init__.py'): (1, '38-09 script owner', 'authority_lint.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/reshape/authority_lint.py', 'astrid/core'): (24, '38-09 script owner', 'authority_lint.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/reshape/authority_lint.py', 'astrid/core/execution/generic_host.py'): (2, '38-09 script owner', 'authority_lint.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/reshape/authority_lint.py', 'astrid/sdk'): (3, '38-09 script owner', 'authority_lint.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/reshape/check_doc_references.py', 'astrid/core'): (1, '38-09 script owner', 'check_doc_references.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/reshape/check_repo_hygiene.py', 'astrid/core'): (2, '38-09 script owner', 'check_repo_hygiene.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/reshape/compare_execution_size.py', 'astrid/core'): (1, '38-09 script owner', 'compare_execution_size.py uses this closure path in its own boundary, generation, or journey check.'),
    ('scripts/reshape/import_cycles.py', 'astrid/core'): (2, '38-09 script owner', 'import_cycles.py uses this closure path in its own boundary, generation, or journey check.'),
}


def _reads_proc_stat(source: str) -> bool:
    # Detect inline paths and split Path("/proc") / pid / "stat" constructions.
    return bool(
        re.search(r"/proc/[^\r\n]*?/stat\b", source)
        or (
            re.search(r"['\"]/proc(?:/[^'\"\r\n]*)?['\"]", source)
            and re.search(r"['\"]stat['\"]", source)
        )
    )


def scan(root: Path) -> dict[tuple[str, str], int]:
    """Return all primitive and closure-path occurrences in Agent source."""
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


def _outside_home(found: dict[tuple[str, str], int]) -> set[tuple[str, str]]:
    # The Agent has no primitive home yet: every match must be an explicit
    # pending entry until its owning row moves or removes that occurrence.
    return set(found)


def _describe(pairs: set[tuple[str, str]]) -> str:
    return "\n".join(f"{path}: {token}" for path, token in sorted(pairs))


def _assert_pending_current(found: dict[tuple[str, str], int]) -> None:
    stale = {
        pair for pair, (count, _owner, _reason) in PENDING.items()
        if found.get(pair) != count
    }
    assert not stale, "stale Plan 38 exceptions (remove or update them):\n" + _describe(stale)


def _assert_one_implementation(found: dict[tuple[str, str], int]) -> None:
    unexpected = _outside_home(found) - set(PENDING)
    assert not unexpected, "primitives outside their home:\n" + _describe(unexpected)
    _assert_pending_current(found)


def test_no_primitive_outside_its_home():
    _assert_one_implementation(scan(REPO))


def test_pending_exceptions_are_not_stale():
    _assert_pending_current(scan(REPO))


@pytest.fixture
def source_copy(tmp_path):
    for directory in SOURCE_DIRS:
        shutil.copytree(REPO / directory, tmp_path / directory)
    return tmp_path


@pytest.mark.parametrize(
    ("line", "token"),
    [
        ("LOCAL_PEERTOKEN = 6", "LOCAL_PEERTOKEN"),
        ('path = f"/proc/{pid}/stat"', PROC_STAT),
        ('path = Path("/proc") / str(pid) / "stat"', PROC_STAT),
        ('component = "astrid/core/execution/generic_host.py"',
         "astrid/core/execution/generic_host.py"),
    ],
)
def test_planted_copy_is_caught(source_copy, line, token):
    relative = (
        "astrid/core/generation/engine_custody.py"
        if token == PROC_STAT else "astrid/console.py"
    )
    path = source_copy / relative
    with path.open("a", encoding="utf-8") as stream:
        stream.write("\n" + line + "\n")
    found = scan(source_copy)
    assert (relative, token) in found
    with pytest.raises(AssertionError, match="primitives outside their home") as failure:
        _assert_one_implementation(found)
    assert f"{relative}: {token}" in str(failure.value)


def test_removed_primitive_makes_exception_stale(source_copy):
    # Mutate only the temporary tree; the checkout remains untouched.
    relative, token = ("astrid/core/execution/custody_broker.py", "LOCAL_PEERTOKEN")
    path = source_copy / relative
    assert (relative, token) in scan(source_copy)
    source = path.read_text(encoding="utf-8")
    path.write_text(source.replace(token, "REMOVED_PRIMITIVE"), encoding="utf-8")
    found = scan(source_copy)
    assert (relative, token) not in found
    with pytest.raises(AssertionError, match="stale Plan 38 exceptions") as failure:
        _assert_pending_current(found)
    assert f"{relative}: {token}" in str(failure.value)
    with pytest.raises(AssertionError, match="stale Plan 38 exceptions"):
        _assert_one_implementation(found)
