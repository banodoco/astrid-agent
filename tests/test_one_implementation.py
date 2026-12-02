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
    "astrid/core/execution/generic_host.py",
    "astrid/omp_agent.py", "astrid/__init__.py", "astrid/version.py",
    "astrid/__main__.py", "astrid/runtime_cli.py",
)
PROC_STAT = "/proc/<pid>/stat"

# (file, token): (expected occurrence count, owner row, reason). Counts make
# adding another copy in an already-pending file fail just like adding a file.
PENDING = {('astrid/console.py', '/proc/<pid>/stat'): (1,
                                             'console observer owner',
                                             'Console self-process status retains its stdlib proc observer.'),
 ('astrid/core/execution/custody_broker.py', 'LOCAL_PEERTOKEN'): (3,
                                                                  'Release 17',
                                                                  'Darwin-only native credential or task '
                                                                  'primitive deferred to Release 17.'),
 ('astrid/core/execution/custody_broker.py', 'audit_token_to_pid'): (6,
                                                                     'Release 17',
                                                                     'Darwin-only native credential or task '
                                                                     'primitive deferred to Release 17.'),
 ('astrid/core/execution/custody_broker.py', 'pidfd_open('): (1,
                                                              'A1/A2 / 38-07 and 38-06',
                                                              'Custody broker identity observation remains '
                                                              'until A1/A2 provider migration completes.'),
 ('astrid/core/execution/custody_broker.py', 'pidfd_send_signal('): (1,
                                                                     'A1/A2 / 38-07 and 38-06',
                                                                     'Custody broker identity observation '
                                                                     'remains until A1/A2 provider migration '
                                                                     'completes.'),
 ('astrid/core/execution/custody_broker.py', 'proc_signal_with_audittoken'): (5,
                                                                              'Release 17',
                                                                              'Darwin-only native credential '
                                                                              'or task primitive deferred to '
                                                                              'Release 17.'),
 ('astrid/core/execution/custody_broker.py', 'ps-lstart:'): (2,
                                                             'A1/A2 / 38-07 and 38-06',
                                                             'Custody broker identity observation remains '
                                                             'until A1/A2 provider migration completes.'),
 ('astrid/core/execution/custody_broker.py', 'task_name_for_pid'): (8,
                                                                    'Release 17',
                                                                    'Darwin-only native credential or task '
                                                                    'primitive deferred to Release 17.'),
 ('astrid/core/execution/platform_helpers.py', 'pidfd_open('): (1,
                                                                'A2 / 38-06',
                                                                'A2 birth or process-group observer remains '
                                                                'pending provider migration.'),
 ('astrid/core/execution/process_group.py', '/proc/<pid>/stat'): (1,
                                                                  'A2 / 38-06',
                                                                  'A2 birth or process-group observer '
                                                                  'remains pending provider migration.'),
 ('astrid/core/execution/process_group.py', 'proc-start-ticks:'): (1,
                                                                   'A2 / 38-06',
                                                                   'A2 birth or process-group observer '
                                                                   'remains pending provider migration.'),
 ('astrid/core/execution/process_group.py', 'ps-lstart:'): (1,
                                                            'A2 / 38-06',
                                                            'A2 birth or process-group observer remains '
                                                            'pending provider migration.'),
 ('astrid/core/execution/task_scope.py', 'pidfd_open('): (1,
                                                          'A2 / 38-06',
                                                          'A2 birth or process-group observer remains '
                                                          'pending provider migration.'),
 ('astrid/core/execution/vibecomfy_engine_adapter.py', 'ps-lstart:'): (3,
                                                                       'A2 / 38-06',
                                                                       'A2 birth or process-group observer '
                                                                       'remains pending provider migration.'),
 ('astrid/core/generation/engine_bootstrap.py', 'astrid/__init__.py'): (1,
                                                                        'source closure owner',
                                                                        'This source file names a component '
                                                                        'in the host source-closure '
                                                                        'definition.'),
 ('astrid/core/generation/engine_bootstrap.py', 'astrid/version.py'): (1,
                                                                       'source closure owner',
                                                                       'This source file names a component '
                                                                       'in the host source-closure '
                                                                       'definition.'),
 ('astrid/core/generation/engine_custody.py', 'SO_PEERCRED'): (1,
                                                               '38-11 F4',
                                                               'moving to provider in triage-3 (38-11 F4)'),
 ('astrid/core/rendering/_local_schema.py', 'astrid/__init__.py'): (1,
                                                                    'source closure owner',
                                                                    'This source file names a component in '
                                                                    'the host source-closure definition.'),
 ('astrid/core/rendering/_registry_origin.py', 'astrid/__init__.py'): (1,
                                                                       'source closure owner',
                                                                       'This source file names a component '
                                                                       'in the host source-closure '
                                                                       'definition.'),
 ('astrid/packs/runpod/worker_process.py', '/proc/<pid>/stat'): (1,
                                                                 'RunPod worker owner',
                                                                 'RunPod worker owns peer-bound cleanup and '
                                                                 'its process observer pending provider '
                                                                 'migration.'),
 ('astrid/packs/runpod/worker_process.py', 'pidfd_open('): (1,
                                                            'RunPod worker owner',
                                                            'RunPod worker owns peer-bound cleanup and its '
                                                            'process observer pending provider migration.'),
 ('astrid/packs/runpod/worker_process.py', 'pidfd_send_signal('): (1,
                                                                   'RunPod worker owner',
                                                                   'RunPod worker owns peer-bound cleanup '
                                                                   'and its process observer pending '
                                                                   'provider migration.'),
 ('astrid/sdk/host_bootstrap.py', '/proc/<pid>/stat'): (1,
                                                        '38-11 F4',
                                                        'moving to provider in triage-3 (38-11 F4)'),
 ('astrid/sdk/host_bootstrap.py', 'windows-creation:'): (3,
                                                         'Release 17',
                                                         'Windows-only process birth encoding deferred to '
                                                         'Release 17.'),
 ('scripts/check_core_pack_boundary.py', 'astrid/omp_agent.py'): (1,
                                                                  '38-09 script owner',
                                                                  'check_core_pack_boundary.py contains the '
                                                                  'declared closure component path for its '
                                                                  'boundary or qualification check.'),
 ('scripts/ci_windows_journey.py', 'astrid/core/execution/generic_host.py'): (2,
                                                                              '38-09 script owner',
                                                                              'ci_windows_journey.py '
                                                                              'contains the declared closure '
                                                                              'component path for its '
                                                                              'boundary or qualification '
                                                                              'check.'),
 ('scripts/failure_mode_executor.py', 'astrid/__init__.py'): (1,
                                                              '38-09 script owner',
                                                              'failure_mode_executor.py contains the '
                                                              'declared closure component path for its '
                                                              'boundary or qualification check.'),
 ('scripts/failure_mode_executor.py', 'astrid/version.py'): (1,
                                                             '38-09 script owner',
                                                             'failure_mode_executor.py contains the declared '
                                                             'closure component path for its boundary or '
                                                             'qualification check.'),
 ('scripts/installed_product_surface.py', '/proc/<pid>/stat'): (1,
                                                                '38-09 script owner',
                                                                'installed_product_surface.py retains this '
                                                                'process-identity observer for its '
                                                                'qualification job.'),
 ('scripts/m4_6_process_observer.py', '/proc/<pid>/stat'): (1,
                                                            '38-09 script owner',
                                                            'm4_6_process_observer.py retains this '
                                                            'process-identity observer for its qualification '
                                                            'job.'),
 ('scripts/native_service_adapter.py', '/proc/<pid>/stat'): (1,
                                                             '38-09 script owner',
                                                             'native_service_adapter.py retains this '
                                                             'process-identity observer for its '
                                                             'qualification job.'),
 ('scripts/pinokio_platform_adapter.py', '/proc/<pid>/stat'): (1,
                                                               '38-09 script owner',
                                                               'pinokio_platform_adapter.py retains this '
                                                               'process-identity observer for its '
                                                               'qualification job.'),
 ('scripts/reshape/authority_lint.py', 'astrid/__init__.py'): (1,
                                                               '38-09 script owner',
                                                               'authority_lint.py contains the declared '
                                                               'closure component path for its boundary or '
                                                               'qualification check.'),
 ('scripts/reshape/authority_lint.py', 'astrid/core/execution/generic_host.py'): (2,
                                                                                  '38-09 script owner',
                                                                                  'authority_lint.py '
                                                                                  'contains the declared '
                                                                                  'closure component path '
                                                                                  'for its boundary or '
                                                                                  'qualification check.')}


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


def test_shared_provider_api_call_is_allowed(source_copy):
    path = source_copy / "astrid/core/execution/engine_custody.py"
    with path.open("a", encoding="utf-8") as stream:
        stream.write("\nidentity = provider.observe_process_identity(pid)\n")
    found = scan(source_copy)
    assert not found.get(("astrid/core/execution/engine_custody.py", "SO_PEERCRED"))
    assert not found.get(("astrid/core/execution/engine_custody.py", "pidfd_open("))
    _assert_one_implementation(found)
