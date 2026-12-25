"""The Agent emits the Runtime's canonical Linux birth identity (astrid-dev#5967).

The ``prepared`` frame carries ``process_birth_identity()`` to the Runtime, whose
``process_birth_matches()`` refuses a token that lacks the PID-namespace scope.
These tests pin the emitted form and the reconciliation it must satisfy.
"""

import os
import re
import sys
import time
from pathlib import Path

import pytest
from runtime_protocol import platform

from astrid.core.execution import process_group as groups

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc birth identity")

_CANONICAL = re.compile(r"proc-start-ticks:[0-9]+;boot:[^;:]+;pidns:[0-9]+")


def _is_zombie(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
    except (OSError, IndexError):
        return False


def test_process_birth_identity_is_the_canonical_runtime_scope():
    birth = groups.process_birth_identity()
    assert _CANONICAL.fullmatch(birth), birth
    assert groups.linux_birth_scope(birth) is not None


def test_canonical_birth_matches_itself():
    birth = groups.process_birth_identity()
    assert platform.process_birth_matches(birth, birth) is True


def test_legacy_compact_birth_is_not_proof():
    birth = groups.process_birth_identity()
    ticks, boot, _pidns = groups.linux_birth_scope(birth)
    assert platform.process_birth_matches(f"{boot}:{ticks}", birth) is None


def test_zombie_birth_identity_is_the_canonical_runtime_scope():
    pid = os.fork()
    if pid == 0:  # pragma: no cover - the child never returns
        os._exit(0)
    try:
        deadline = time.monotonic() + 5
        while not _is_zombie(pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        birth = groups._zombie_birth_identity(pid)
        assert _CANONICAL.fullmatch(birth), birth
        assert groups.linux_birth_scope(birth) is not None
    finally:
        os.waitpid(pid, 0)
