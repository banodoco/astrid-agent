"""The core/pack boundary ratchet is enforced by the suite, not only by a manual run."""
#
# AG-WC-CA21 verdict (read-only; no test, fixture or assertion changed).
#
# Guards: core-facing Python (astrid/core, astrid/sdk, astrid/*.py) must not
# name a non-core pack, and the coupling may only shrink. The ratchet is the
# committed baseline scripts/reshape/baselines/core_pack_boundary.json, whose
# own comment says "Adding a file or increasing a count requires an explicit
# architecture review".
#
# Drift (test_core_pack_boundary_ratchet_holds, the only red id here): the
# tree carries 19 couplings absent from the baseline, which was last rebuilt
# on 2026-11-12 (cb5de6f23). runpod: astrid/core/cli/domain_tasks.py
# (pack_import), astrid/core/execution/{execution_contract_helpers,machine_host,
# target_provider}.py (target_provider x4), astrid/core/gateway/dispatch.py,
# astrid/core/generation/{entries,local_job,placement,requirements,
# requirements_apply_io}.py, astrid/sdk/invocation.py (x2). cloud_tools:
# astrid/sdk/generation.py (x3). The other four ids in this file pass.
#
# Commits: not one change; the portable-generation / machine-host work landing
# runpod and cloud_tools coupling in core. cef4da11e (2026-11-09) and
# e26c4bd09 (2026-11-10) Placement; 16701fe58 (2026-11-22) execution contract
# helpers; 9bbbf9c90 (2026-11-24) VibeComfy node recognition; 99704b1bf,
# dae6a80c6, 9ca09c812, 131d0b116 (2026-12-12, Plan 32 R18-2..R18-5.1);
# cec907eed (2026-12-02) and 363f7e5d3 (2026-12-15, Plan 90) requirements;
# cc6087efb (2026-12-14, Plan 66) domain_tasks; eadbbaa2e, 2109c2f77,
# 5909af431 (2026-12-19) cloud_tools.
#
# Verdict: split, and the ratchet's own contract decides it. The machine-host
# files the plan names as Plan 32's (astrid/core/execution/{machine_host,
# target_provider}.py, astrid/core/generation/placement.py,
# astrid/sdk/{generation,invocation}.py) name runpod by design, so those rows
# are a cited decision: rebuild the baseline in one architecture review under
# the plan's portable-generation section (Plan 32). The remaining rows are
# leaks a review should reject and are fixed in code:
#   astrid/core/cli/domain_tasks.py:253 imports astrid.packs.runpod.failure_receipt;
#   astrid/core/gateway/dispatch.py:625 builds f"astrid.packs.{pack}.cli";
#   astrid/core/execution/execution_contract_helpers.py:245 names "runpod";
#   astrid/core/generation/{entries,local_job,requirements,requirements_apply_io}.py
#     name "runpod" as a placement literal.
#
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_core_pack_boundary_ratchet_holds() -> None:
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_core_pack_boundary.py"), "--check"],
        cwd=ROOT, capture_output=True, text=True, timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_core_vocabulary_is_exactly_the_declared_union() -> None:
    from astrid.core.generation.placement import BUILTIN_KINDS
    from astrid.omp_agent import _PACK_ROUTE_BLOCKLIST
    from scripts.check_core_pack_boundary import _core_vocabulary

    assert _core_vocabulary() == set(BUILTIN_KINDS) | set(_PACK_ROUTE_BLOCKLIST)
    assert "unrelated_pack" not in _core_vocabulary()


def test_only_core_vocabulary_pack_literals_are_exempt() -> None:
    from scripts.check_core_pack_boundary import _core_vocabulary, scan_source

    findings = scan_source(
        "astrid/core/example.py", 'a = "local"\nb = "setup"\nc = "unrelated_pack"',
        {"local", "setup", "unrelated_pack"}, set(), _core_vocabulary(),
    )
    assert findings == {("astrid/core/example.py", "pack_name_literal", "unrelated_pack"): 1}


def test_vocabulary_does_not_exempt_other_finding_kinds() -> None:
    from scripts.check_core_pack_boundary import _core_vocabulary, scan_source

    findings = scan_source(
        "astrid/core/example.py",
        'import astrid.packs.local\na = "astrid.packs.local.module"\n'
        'b = "astrid/packs/local/file"\nc = "local.action"',
        {"local"}, {"local.action"}, _core_vocabulary(),
    )
    assert findings == {
        ("astrid/core/example.py", "pack_import", "astrid.packs.local"): 1,
        ("astrid/core/example.py", "dynamic_pack_import", "astrid.packs.local.module"): 1,
        ("astrid/core/example.py", "repo_pack_path", "astrid/packs/local/file"): 1,
        ("astrid/core/example.py", "capability_id", "local.action"): 1,
    }


def test_core_vocabulary_declarations_are_pinned() -> None:
    """Each declaration the exemption reads is pinned on its own, so widening either one is a visible change.

    A word added to ``BUILTIN_KINDS`` or ``_PACK_ROUTE_BLOCKLIST`` stops the boundary scanner from reporting
    that word as a pack dependency. Changing either set must therefore be deliberate: update the fingerprint
    here in the same change, and say in its review that the boundary exemption widens or narrows.
    """
    import hashlib

    from astrid.core.generation.placement import BUILTIN_KINDS
    from astrid.omp_agent import _PACK_ROUTE_BLOCKLIST

    def fingerprint(words) -> str:
        return hashlib.sha256("\n".join(sorted(words)).encode()).hexdigest()

    assert fingerprint(BUILTIN_KINDS) == "65e5abdff97f7c7a4bcfdd216d9fcfd7a46acc50adf8d016e0bce7aa42279199"
    assert fingerprint(_PACK_ROUTE_BLOCKLIST) == "1ffba8a7de096d6b59e16647ed6a95f71c3f3df514e54ea03c534e76640ba894"
