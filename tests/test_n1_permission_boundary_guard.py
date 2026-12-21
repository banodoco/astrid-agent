#
# AG-WC-CA21 verdict (read-only; no test, fixture or assertion changed).
#
# Guards: production code under astrid/ must make ownership and mode decisions
# through the platform boundary astrid/core/execution/platform_helpers.py
# (owned_by_current_user / runtime_protocol.platform), not with raw st_uid,
# S_IMODE or st_mode & 0o777 comparisons. The guard was added green on
# 2026-10-26 (14d97213b, "Use platform owner-only checks for host credentials")
# and scans every astrid/**/*.py except platform_helpers.py itself.
#
# Drift (test_production_uses_platform_boundary_for_permission_decisions, the
# only red id here): 35 raw predicates in 15 files. The other id in this file
# passes. current-uid: astrid/sdk/storage_ownership.py:158,
# astrid/core/engine_cli.py:156,165, astrid/installer/backend.py:105,112,117,
# 233,255,262,274, astrid/installer/boundary_registration.py:72,
# astrid/packs/runpod/release_control.py:181, astrid/packs/runpod/engine_snapshot.py:647,
# astrid/packs/rendering/rendering/renderers/remotion/root_preparation.py:126,
# astrid/core/generation/{engine_custody.py:143,engine_endpoint.py:284,291,
# engine_readiness.py:396,405}, astrid/core/pack/{release_manifest.py:62,
# cli_manage.py:210,262}, astrid/core/execution/generic_host.py:6586,6590,14343.
# s-imode: astrid/core/execution/_child_import_receipt.py:254,
# astrid/core/execution/generic_host.py:6588,6645,
# astrid/installer/boundary_registration.py:72, astrid/packs/cloud_tools/modal_worker.py:829,
# astrid/packs/runpod/engine_snapshot.py:647, astrid/core/generation/{engine_endpoint.py:285,293,
# engine_readiness.py:397,406}.
#
# Commits: the drift accumulated from the day after the guard landed, across
# 15 commits: 5b8bfbbaf7 (2026-10-27) engine_custody; 78880374fd and ee570f102b
# (2026-10-28) engine_endpoint/engine_readiness; 8d18787954 (2026-10-30)
# _child_import_receipt; b7e698e5b3 (2026-11-04) boundary_registration;
# 7f294f07e8 and b774d2319b (2026-11-05) installer/backend and cli_manage;
# 4b61f1272e (2026-11-13) release_control; bb63acb4c7, fe9fa3ffb2, 9a72c15163
# (2026-11-14) generic_host, engine_snapshot, storage_ownership; 175dcfa84b
# (2026-11-27) release_manifest; 3693e369ec (2026-11-30) generic_host;
# db07a85ac9 (2026-12-05) engine_cli; cb4f864131 (2026-12-13) modal_worker.
#
# Verdict: in code. Each predicate is a real owner-only / private-mode check
# (e.g. engine_custody.py:143, engine_readiness.py:396-406, installer/backend.py:105-117)
# that platform_helpers.owned_by_current_user already expresses, so the fix is
# to route them through the boundary, not to widen the guard. It is larger than
# a day across 15 files, so under D6 it is an issue plus an owner-accepted
# ceiling entry, not a Plan 91 card. No cited decision retires this invariant.
#
from __future__ import annotations

import ast
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
PLATFORM_HELPERS = "astrid/core/execution/platform_helpers.py"


def _attribute_has(node: ast.AST, name: str) -> bool:
    return any(isinstance(child, ast.Attribute) and child.attr == name for child in ast.walk(node))


def permission_predicates(source: str) -> list[str]:
    tree = ast.parse(source)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        operands = [node.left, *node.comparators]
        if any(
            isinstance(part, ast.BinOp)
            and isinstance(part.op, ast.BitAnd)
            and _attribute_has(part, "st_mode")
            and any(isinstance(value, ast.Constant) and value.value == 0o777 for value in ast.walk(part))
            for operand in operands for part in ast.walk(operand)
        ):
            found.append("mode-mask")
        if any(isinstance(op, (ast.Eq, ast.NotEq)) for op in node.ops) and any(
            isinstance(part, ast.Call)
            and ((isinstance(part.func, ast.Attribute) and part.func.attr == "S_IMODE")
                 or (isinstance(part.func, ast.Name) and part.func.id == "S_IMODE"))
            for operand in operands for part in ast.walk(operand)
        ):
            found.append("s-imode")
        if _attribute_has(node, "st_uid"):
            identity_tuple = (
                any(
                    isinstance(operand, (ast.Tuple, ast.List))
                    and all(any(isinstance(part, ast.Attribute) and part.attr == field for part in ast.walk(operand))
                            for field in ("st_dev", "st_ino", "st_uid"))
                    for operand in operands
                )
            )
            if not identity_tuple:
                found.append("current-uid")
    return found


def test_production_uses_platform_boundary_for_permission_decisions():
    violations = []
    for path in (REPO / "astrid").rglob("*.py"):
        relative = path.relative_to(REPO).as_posix()
        if relative == PLATFORM_HELPERS:
            continue
        for predicate in permission_predicates(path.read_text(encoding="utf-8")):
            violations.append(f"{relative}: {predicate}")
    assert violations == []


def test_guard_rejects_forbidden_permission_examples_and_keeps_identity_tuples():
    examples = [
        ("credential.stat().st_mode & 0o777 != 0o600", "mode-mask"),
        ("stat.S_IMODE(info.st_mode) == 0o700", "s-imode"),
        ("S_IMODE(info.st_mode) != 0o600", "s-imode"),
        ("facts.st_uid == os.getuid()", "current-uid"),
        ("facts.st_uid == os.geteuid()", "current-uid"),
        ("facts.st_uid != expected_uid", "current-uid"),
    ]
    for source, predicate in examples:
        assert predicate in permission_predicates(source)
    identity = "(before.st_dev, before.st_ino, before.st_uid) != (after.st_dev, after.st_ino, after.st_uid)"
    assert permission_predicates(identity) == []
