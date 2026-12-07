"""Exercise the focused-proof wrapper against a tiny, isolated pytest project."""
import runpy
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace


def test_exact_node_marker_override_is_per_selector(tmp_path, monkeypatch, capfd):
    wrapper = Path(__file__).resolve().parents[1] / ".github" / "focused-proof.py"
    run = runpy.run_path(str(wrapper))["run"]
    # Only the unused git message lookup is stubbed; pytest runs for real.
    monkeypatch.setitem(
        run.__globals__, "subprocess",
        SimpleNamespace(run=subprocess.run, check_output=lambda *args, **kwargs: ""),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\naddopts = --strict-markers -m 'not integration'\n"
        "markers = integration: synthetic integration case\n", encoding="utf-8"
    )
    (tmp_path / "tests").mkdir()
    file = "tests/test_example.py"
    (tmp_path / file).write_text(
        "import pytest\n"
        "def test_plain():\n    pass\n"
        "@pytest.mark.integration\n"
        "def test_marked():\n    pass\n"
        "@pytest.mark.integration\n"
        "@pytest.mark.parametrize('case', ['selected', 'other'])\n"
        "def test_parameter(case):\n    assert case == 'selected'\n",
        encoding="utf-8",
    )
    node = file + "::test_marked"
    parameter = file + "::test_parameter[selected]"

    def names(report):
        return [case.attrib["name"] for case in ET.parse(report).findall(".//testcase")]

    # The following file selector must still deselect all integration cases.
    reports = tmp_path / "enabled"
    monkeypatch.setenv("REPORT_DIR", str(reports))
    monkeypatch.setenv("PROOF_SELECTORS", f"{node} {parameter} {file}")
    assert run() == 0
    assert names(reports / "proof-1.xml") == ["test_marked"]
    assert names(reports / "proof-2.xml") == ["test_parameter[selected]"]
    assert names(reports / "proof-3.xml") == ["test_plain"]

    for index, selector in enumerate((node, parameter)):
        reports = tmp_path / f"disabled-{index}"
        monkeypatch.setenv("REPORT_DIR", str(reports))
        monkeypatch.setenv("PROOF_SELECTORS", selector)
        assert run(exact_node_marker_override=False) == 1
        assert names(reports / "proof-1.xml") == []
        assert f"{selector}: no test ran" in capfd.readouterr().err

    # An opted-in case that really fails must still fail the wrapper.
    reports = tmp_path / "failed"
    monkeypatch.setenv("REPORT_DIR", str(reports))
    monkeypatch.setenv("PROOF_SELECTORS", file + "::test_parameter[other]")
    assert run() == 1
    assert ET.parse(reports / "proof-1.xml").find(".//testcase/failure") is not None
