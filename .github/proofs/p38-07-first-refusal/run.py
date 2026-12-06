"""One exact [ready] diagnostic, with all observation output in artifacts.

Run only through the separately reviewed hosted workflow. A successful pytest
exit without a captured original refusal is inconclusive, never qualification.
"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from observe import Observer

AGENT = "d0dcd68185066213703bc54ce2d0147f2daeea44"
AGENT_TREE = "97f2ddb1fc52de08c6d3f2f8dd34ee726c269974"
RUNTIME = "3e8b4156d4a4c00fc3688c05284124d345fe228c"
RUNTIME_TREE = "038db0730adee7cbaba679fcd71db7e49e7d63ab"
SELECTOR = ("tests/integrations/test_generic_host_activation_acceptance.py::"
            "test_precommit_failure_revokes_before_stopping_exact_host[ready]")
MARKER = ("integration and not darwin_native and not windows_native and not opt_in "
          "and not installed and not gpu and not workstation and not app_checkout")


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def main():
    agent = Path.cwd().resolve()
    runtime = Path(os.environ["ASTRID_RUNTIME_CHECKOUT"]).resolve()
    report = Path(os.environ["REPORT_DIR"]).resolve()
    assert not report.is_relative_to(agent) and not report.is_relative_to(runtime)
    assert not Path(__file__).resolve().is_relative_to(agent)
    assert sys.platform == "linux"
    for root, commit, tree in ((agent, AGENT, AGENT_TREE), (runtime, RUNTIME, RUNTIME_TREE)):
        assert git(root, "rev-parse", "HEAD") == commit
        assert git(root, "rev-parse", "HEAD^{tree}") == tree
        assert not git(root, "status", "--porcelain", "--untracked-files=no")
    sys.path.insert(0, str(agent))  # Same import root as the prior python -c wrapper.
    from astrid.core.execution import platform_helpers, process_group, custody_broker
    from runtime_protocol import process_binding, linux_process_binding
    from tests.helpers import runtime as helper
    import pytest

    for module, root in ((platform_helpers, agent), (process_group, agent), (custody_broker, agent),
                         (process_binding, runtime), (linux_process_binding, runtime)):
        assert Path(module.__file__).resolve().is_relative_to(root)
    assert helper.locate_runtime() == runtime
    assert helper.vendored_runtime_commit() == RUNTIME
    target = platform_helpers._validate_linux_zombies
    assert target.__code__.co_firstlineno == 324
    for path in ("runtime.lock.json", "astrid/resources/runtime.lock.json"):
        assert hashlib.sha256((agent / path).read_bytes()).hexdigest() == (
            "262aa1f1ad65cff23ef1d49f91000f97275328fd0e4ed9a00cca15a8060510bb")
    # This inherited check is a venue preflight, not a resample at refusal.
    assert process_binding.supported()
    observer = Observer(target, process_group.CleanupUncertainError, custody_broker,
                        report / "first-refusal.json")

    class Collection:
        valid = False
        held = []

        def pytest_deselected(self, items):
            self.held.extend(item.nodeid for item in items)

        def pytest_collection_finish(self, session):
            ids = [item.nodeid for item in session.items]
            self.valid = ids == [SELECTOR] and not self.held
            (report / "collection.json").write_text(json.dumps({
                "selected": ids, "deselected": self.held, "exact": self.valid}, indent=2) + "\n")
            if not self.valid:
                pytest.exit("Exact diagnostic collection mismatch", returncode=4)

    receipt = Collection()
    observer.start()
    try:
        code = pytest.main(["-q", "-rA", SELECTOR, "--junitxml=" + str(report / "ready.xml"),
                            "-m", MARKER], plugins=[receipt])
    finally:
        observer.stop()
    result = {
        "agent": AGENT, "agent_tree": AGENT_TREE, "runtime": RUNTIME, "runtime_tree": RUNTIME_TREE,
        "selector": SELECTOR, "marker": MARKER, "pytest_exit": int(code),
        "collection_exact": receipt.valid, "first_refusal_seen": observer.seen,
        "capture_failed": observer.failed, "qualifying_proof": False,
        "outcome": ("capture-incomplete-inconclusive" if observer.failed else
                    "first-refusal-captured-for-triage" if observer.seen else
                    "nonreproduction-inconclusive"),
    }
    (report / "diagnostic-result.json").write_text(json.dumps(result, indent=2) + "\n")
    # Preserve the pytest failure. Zero never means the card is qualified.
    return int(code) or (4 if observer.failed or not receipt.valid or not observer.seen else 0)


if __name__ == "__main__":
    sys.exit(main())
