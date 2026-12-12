"""38-L8 prep: the 17 Runtime mappings and their read-only comparison report.

The Agent records its Runtime mappings in ``runtime.lock.json`` and the
byte-identical packaged copy ``astrid/resources/runtime.lock.json``.  Every
mapping must exist as vendored bytes, match its root digest and its packaged
digest.  ``scripts/l8_prep_compare.py`` reports each mapping against the
Runtime checkout without writing anything.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LOCK = ROOT / "runtime.lock.json"
PACKAGED = ROOT / "astrid" / "resources" / "runtime.lock.json"
SCRIPT = ROOT / "scripts" / "l8_prep_compare.py"
LOCK_DATA = json.loads(LOCK.read_text(encoding="utf-8"))
MAPPINGS = LOCK_DATA["files"]


def _digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def test_the_agent_records_exactly_17_runtime_mappings():
    assert len(MAPPINGS) == 17
    assert set(MAPPINGS) == {
        "astrid/core/execution/host-source-closure-v1.json",
        "astrid/core/timeline/schema/timeline-config.schema.json",
        "astrid_runtime_client/__init__.py",
        "astrid_runtime_client/contract_metadata.py",
        "astrid_runtime_client/generated.py",
        "astrid_runtime_client/timeline_commit_types.py",
        "tests/fixtures/visual-boundary-v1.json",
        *[f"tests/fixtures/runtime-responses/{name}.json" for name in (
            "commit_conflict_409", "events_page_1_200", "events_page_2_200",
            "invalid_cursor_400", "managed_outputs_200", "not_found_404",
            "retired_route_410", "task_admission_201", "task_read_200",
            "validation_error_422",
        )],
    }


@pytest.mark.parametrize("consumer", sorted(MAPPINGS), ids=lambda value: value)
def test_mapping_is_vendored_and_packaged(consumer):
    entry = MAPPINGS[consumer]
    assert set(entry) == {"from", "sha256"}
    vendored = ROOT / consumer
    assert vendored.is_file(), consumer
    assert _digest(vendored) == entry["sha256"], consumer
    packaged = json.loads(PACKAGED.read_text(encoding="utf-8"))["files"][consumer]
    assert packaged == entry, consumer


def test_packaged_lock_is_byte_identical_to_the_root_lock():
    assert PACKAGED.read_bytes() == LOCK.read_bytes()


def test_lock_and_packaged_copy_pin_the_same_full_commit():
    assert LOCK_DATA["producer"] == "astrid-runtime"
    assert LOCK_DATA["manifest"] == "contract/artifacts.json"
    assert len(LOCK_DATA["source_commit"]) == 40
    assert LOCK_DATA["source_commit"] == LOCK_DATA["source_commit"].lower()
    packaged = json.loads(PACKAGED.read_text(encoding="utf-8"))
    assert packaged["source_commit"] == LOCK_DATA["source_commit"]
    assert packaged["producer_version"] == LOCK_DATA["producer_version"]
    assert LOCK_DATA["producer_version"].startswith("sha256:")


def _runtime_checkout(tmp_path: Path) -> Path:
    """A local Runtime producer holding exactly the 17 mapped artifacts."""
    runtime = tmp_path / "runtime"
    artifacts = {}
    for entry in MAPPINGS.values():
        target = runtime / entry["from"]
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = (ROOT / next(name for name, item in MAPPINGS.items()
                               if item is entry)).read_bytes()
        target.write_bytes(payload)
        artifacts[entry["from"]] = entry["sha256"]
    (runtime / "contract").mkdir(parents=True, exist_ok=True)
    (runtime / "contract" / "artifacts.json").write_text(json.dumps({
        "producer": LOCK_DATA["producer"], "version": LOCK_DATA["producer_version"],
        "artifacts": artifacts,
    }, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(runtime), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(runtime), "add", "."], check=True)
    subprocess.run(["git", "-C", str(runtime), "-c", "user.name=L8 Prep",
                    "-c", "user.email=l8@example.invalid", "commit", "-q", "-m", "fixture"],
                   check=True)
    return runtime


def _compare(runtime: Path, *extra: str) -> tuple[int, dict]:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--runtime", str(runtime), "--json", *extra],
        capture_output=True, text=True, check=False)
    assert result.returncode in (0, 1), result.stderr
    return result.returncode, json.loads(result.stdout)


def test_compare_reports_all_17_mappings_without_writing(tmp_path):
    runtime = _runtime_checkout(tmp_path)
    before = (LOCK.read_bytes(), PACKAGED.read_bytes())
    status = subprocess.run(["git", "-C", str(runtime), "status", "--porcelain"],
                             capture_output=True, text=True, check=True).stdout

    code, report = _compare(runtime, "--runtime-ref", "HEAD", "--check")

    assert code == 0, report["mismatches"]
    assert report["mismatches"] == []
    assert len(report["mappings"]) == 17
    assert all(row["status"] == "ok" for row in report["mappings"])
    assert all(row["root"] == row["packaged"] == row["runtime"] for row in report["mappings"])
    assert report["lock"]["packaged_byte_identical"] is True
    assert (LOCK.read_bytes(), PACKAGED.read_bytes()) == before
    assert subprocess.run(["git", "-C", str(runtime), "status", "--porcelain"],
                          capture_output=True, text=True, check=True).stdout == status


def test_compare_detects_a_drifted_runtime_artifact(tmp_path):
    runtime = _runtime_checkout(tmp_path)
    drifted = runtime / MAPPINGS["astrid_runtime_client/generated.py"]["from"]
    drifted.write_bytes(drifted.read_bytes() + b"# drift\n")
    subprocess.run(["git", "-C", str(runtime), "add", "."], check=True)
    subprocess.run(["git", "-C", str(runtime), "-c", "user.name=L8 Prep",
                    "-c", "user.email=l8@example.invalid", "commit", "-q", "-m", "drift"],
                   check=True)

    code, report = _compare(runtime, "--runtime-ref", "HEAD", "--check")

    assert code == 1
    assert any("astrid_runtime_client/generated.py" in item for item in report["mismatches"])


def test_compare_is_read_only_when_the_runtime_ref_is_unknown(tmp_path):
    runtime = _runtime_checkout(tmp_path)
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--runtime", str(runtime), "--runtime-ref", "0" * 40],
        capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "not a commit" in result.stderr
