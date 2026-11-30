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
EXPECTED_ID = f"{TEST_PATH}::test_operation"


@pytest.mark.parametrize(
    ("operation_source", "diagnostic", "expected_outcome"),
    [
        ("", "Missing operation test", None),
        ("def test_operation():\n    pytest.skip('injected skip')\n", "Skipped operation test", "skipped"),
        ("def test_operation():\n    assert False\n", None, "failed"),
        ("def test_operation(\n", "Missing operation test", None),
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
        json.dumps({"operations": [{"operation": "fixture", "state": "red (#2284)", "test_id": EXPECTED_ID}]}), encoding="utf-8"
    )
    test_file = tmp_path / TEST_PATH
    test_file.parent.mkdir(parents=True)
    test_file.write_text(
        "import pytest\n"
        "pytestmark = pytest.mark.app_checkout\n"
        "def test_other_operation():\n"
        "    pass\n"
        + operation_source,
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
    if expected_outcome is None:
        assert not by_id.exists()
    else:
        assert json.loads(by_id.read_text(encoding="utf-8"))[EXPECTED_ID] == expected_outcome
    assert next(ET.parse(report_dir / "junit.xml").iter("testcase"), None) is not None
    if expected_outcome == "skipped":
        assert "undeclared skip (Skipped: injected skip)" in result.stdout
