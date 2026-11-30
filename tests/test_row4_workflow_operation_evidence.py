"""Exercise the Row 4 workflow's evidence writer with synthetic pytest runs."""

import json
import os
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest
import yaml


REPO = Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github/workflows/row4-agent-writes-open.yml"
TEST_PATH = "tests/editing_conformance/test_agent_writes_open_in_app.py"
EXPECTED_ID = f"{TEST_PATH}::test_operation[clip.move]"
OBSERVED_ID = f"{TEST_PATH}::test_operation[clip.add]"


@pytest.mark.parametrize(
    ("operation_source", "diagnostic", "expected_outcome"),
    [
        ("", "Missing operation test", "missing"),
        ("if operation == 'clip.move': pytest.skip('injected skip')", "Skipped operation test", "skipped"),
        ("if operation == 'clip.move': assert False", None, "failed"),
        (None, "Missing operation test", "missing"),
    ],
    ids=["omitted-operation", "skipped-operation", "failed-operation", "collection-error"],
)
def test_row4_workflow_operation_evidence(tmp_path, operation_source, diagnostic, expected_outcome):
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    step = next(
        step for step in workflow["jobs"]["proof"]["steps"]
        if step.get("name") == "Run the App-open tests offline"
    )
    runner = step["run"].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    report_dir = tmp_path / "report"
    report_dir.mkdir()
    (report_dir / "coverage.json").write_text(
        json.dumps({"operations": [
            {"operation": "clip.add", "state": "red (#2284)", "test_id": OBSERVED_ID},
            {"operation": "clip.move", "state": "red (#2284)", "test_id": EXPECTED_ID},
        ]}), encoding="utf-8"
    )
    test_file = tmp_path / TEST_PATH
    test_file.parent.mkdir(parents=True)
    test_file.write_text(
        "import pytest\n"
        "pytestmark = pytest.mark.app_checkout\n"
        + ("def test_operation(\n" if operation_source is None else
           "@pytest.mark.parametrize('operation', "
           + ("['clip.add']" if not operation_source else "['clip.add', 'clip.move']") + ")\n"
           + "def test_operation(operation):\n    " + (operation_source or "pass") + "\n"),
        encoding="utf-8",
    )
    (tmp_path / "conftest.py").write_text(
        "from tests.lanes import pytest_collection_modifyitems, pytest_configure, pytest_ignore_collect\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, "-"],
        input=runner,
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": str(REPO),
            "REPORT_DIR": str(report_dir),
            "PYTEST_ADDOPTS": "",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0, result.stdout
    by_id = report_dir / "by-id.json"
    if diagnostic is not None:
        assert f"{diagnostic}: {EXPECTED_ID}" in result.stderr, result.stdout
    outcomes = json.loads(by_id.read_text(encoding="utf-8"))
    assert outcomes[EXPECTED_ID] == expected_outcome
    if operation_source is not None:
        assert outcomes[OBSERVED_ID] == "passed"
    assert next(ET.parse(report_dir / "junit.xml").iter("testcase"), None) is not None
    if expected_outcome == "skipped":
        assert "undeclared skip (Skipped: injected skip)" in result.stdout
