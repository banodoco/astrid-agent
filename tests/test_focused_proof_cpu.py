"""Focused proof runs the three offline CPU integration files when selected whole."""
import runpy
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest

WRAPPER = Path(__file__).resolve().parents[1] / ".github" / "focused-proof.py"
LISTED = (
    "tests/integrations/test_machine_provider_contract_cpu.py",
    "tests/integrations/test_remote_machine_cpu.py",
    "tests/integrations/test_workflow_file_placements_cpu.py",
)
DEFAULT_EXPRESSION = "not integration and not gpu and not darwin_native"
OVERRIDE_EXPRESSION = "integration and not gpu and not darwin_native"
MIXED_BODY = (
    "import pytest\n"
    "def test_plain():\n    pass\n"
    "@pytest.mark.integration\n"
    "def test_integration():\n    pass\n"
    "@pytest.mark.integration\n"
    "@pytest.mark.gpu\n"
    "def test_integration_gpu():\n    pass\n"
)


def load_wrapper():
    return runpy.run_path(str(WRAPPER))


def write_project(tmp_path, expression=DEFAULT_EXPRESSION):
    (tmp_path / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\n"
        f"addopts = \"--strict-markers -m '{expression}'\"\n"
        "markers = [\n"
        '    "integration: synthetic integration case",\n'
        '    "gpu: synthetic gpu case",\n'
        '    "darwin_native: synthetic darwin case",\n'
        "]\n",
        encoding="utf-8",
    )


def write_file(tmp_path, relative, body=MIXED_BODY):
    target = tmp_path / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")


def load_run(tmp_path, monkeypatch, commands):
    run = load_wrapper()["run"]

    def record_run(command, **kwargs):
        if command[:3] == [sys.executable, "-m", "pytest"]:
            commands.append(command)
        return subprocess.run(command, **kwargs)

    monkeypatch.setitem(
        run.__globals__, "subprocess",
        SimpleNamespace(run=record_run, check_output=lambda *args, **kwargs: ""),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PROOF_DESELECT", raising=False)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    return run


def names(report):
    return [case.attrib["name"] for case in ET.parse(report).findall(".//testcase")]


def original_argv(selector, report):
    return [sys.executable, "-m", "pytest", "-q", "-rA", selector, f"--junitxml={report}"]


def override_argv(selector, report):
    return [sys.executable, "-m", "pytest", "-q", "-rA", "-m", OVERRIDE_EXPRESSION,
            selector, f"--junitxml={report}"]


@pytest.mark.parametrize("relative", LISTED)
def test_each_listed_file_selects_integration_only(tmp_path, monkeypatch, relative):
    commands = []
    run = load_run(tmp_path, monkeypatch, commands)
    write_project(tmp_path)
    write_file(tmp_path, relative)
    reports = tmp_path / "reports"
    monkeypatch.setenv("REPORT_DIR", str(reports))
    monkeypatch.setenv("PROOF_SELECTORS", relative)
    assert run() == 0
    assert names(reports / "proof-1.xml") == ["test_integration"]
    assert commands == [override_argv(relative, reports / "proof-1.xml")]


def test_unlisted_similar_file_keeps_default_exclusion(tmp_path, monkeypatch, capfd):
    commands = []
    run = load_run(tmp_path, monkeypatch, commands)
    write_project(tmp_path)
    relative = "tests/integrations/test_machine_provider_contract_cpu_extra.py"
    write_file(tmp_path, relative)
    reports = tmp_path / "reports"
    monkeypatch.setenv("REPORT_DIR", str(reports))
    monkeypatch.setenv("PROOF_SELECTORS", relative)
    assert run() == 0
    assert names(reports / "proof-1.xml") == ["test_plain"]
    assert commands == [original_argv(relative, reports / "proof-1.xml")]


def test_mixed_run_applies_override_per_selector(tmp_path, monkeypatch):
    commands = []
    run = load_run(tmp_path, monkeypatch, commands)
    write_project(tmp_path)
    listed = LISTED[1]
    plain = "tests/test_plain_example.py"
    write_file(tmp_path, listed)
    write_file(tmp_path, plain)
    reports = tmp_path / "reports"
    monkeypatch.setenv("REPORT_DIR", str(reports))
    monkeypatch.setenv("PROOF_SELECTORS", f"{listed} {plain}")
    assert run() == 0
    assert names(reports / "proof-1.xml") == ["test_integration"]
    assert names(reports / "proof-2.xml") == ["test_plain"]
    assert commands == [
        override_argv(listed, reports / "proof-1.xml"),
        original_argv(plain, reports / "proof-2.xml"),
    ]


def test_second_excluded_marker_stays_excluded(tmp_path, monkeypatch):
    commands = []
    run = load_run(tmp_path, monkeypatch, commands)
    write_project(tmp_path)
    relative = LISTED[2]
    write_file(tmp_path, relative, (
        "import pytest\n"
        "@pytest.mark.integration\n"
        "def test_integration():\n    pass\n"
        "@pytest.mark.integration\n"
        "@pytest.mark.darwin_native\n"
        "def test_integration_darwin():\n    pass\n"
    ))
    reports = tmp_path / "reports"
    monkeypatch.setenv("REPORT_DIR", str(reports))
    monkeypatch.setenv("PROOF_SELECTORS", relative)
    assert run() == 0
    assert names(reports / "proof-1.xml") == ["test_integration"]
    assert commands == [override_argv(relative, reports / "proof-1.xml")]


def test_empty_result_for_listed_file_still_fails(tmp_path, monkeypatch, capfd):
    commands = []
    run = load_run(tmp_path, monkeypatch, commands)
    write_project(tmp_path)
    relative = LISTED[0]
    write_file(tmp_path, relative, "def test_plain():\n    pass\n")
    reports = tmp_path / "reports"
    monkeypatch.setenv("REPORT_DIR", str(reports))
    monkeypatch.setenv("PROOF_SELECTORS", relative)
    assert run() == 1
    assert names(reports / "proof-1.xml") == []
    assert f"{relative}: no test ran" in capfd.readouterr().err
    assert commands == [override_argv(relative, reports / "proof-1.xml")]


def test_node_selector_overrides_default_marker(tmp_path, monkeypatch):
    commands = []
    run = load_run(tmp_path, monkeypatch, commands)
    write_project(tmp_path)
    listed = LISTED[0]
    write_file(tmp_path, listed)
    selector = f"{listed}::test_integration"
    reports = tmp_path / "reports"
    monkeypatch.setenv("REPORT_DIR", str(reports))
    monkeypatch.setenv("PROOF_SELECTORS", selector)
    assert run() == 0
    assert names(reports / "proof-1.xml") == ["test_integration"]
    assert commands == [[sys.executable, "-m", "pytest", "-q", "-rA", "-m", "",
                         selector, f"--junitxml={reports / 'proof-1.xml'}"]]


def test_pytest_command_exact_node_overrides_default_marker(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pytest_command = load_wrapper()["pytest_command"]
    for selector in (
        f"{LISTED[0]}::test_integration",
        f"{LISTED[1]}::TestThing::test_remote[param]",
        f"{LISTED[2]}::test_workflow[video/h3]",
        LISTED[0][:-3] + "_extra.py",
        "tests/test_example.py",
    ):
        expected = original_argv(selector, "r.xml")
        if "::" in selector:
            expected[5:5] = ["-m", ""]
        assert pytest_command(selector, "r.xml") == expected


def test_marker_override_derives_from_default_filter(tmp_path, monkeypatch):
    write_project(tmp_path, "not darwin_native and not integration and not gpu")
    monkeypatch.chdir(tmp_path)
    pytest_command = load_wrapper()["pytest_command"]
    command = pytest_command(LISTED[0], "r.xml", ["tests/x.py::test_y"])
    assert command == [
        sys.executable, "-m", "pytest", "-q", "-rA", "-m",
        "not darwin_native and integration and not gpu",
        LISTED[0], "--deselect", "tests/x.py::test_y", "--junitxml=r.xml",
    ]


@pytest.mark.parametrize("expression", [
    "not integration or not gpu",
    "integration and not gpu",
    "not gpu and not darwin_native",
    "not integration and gpu",
    "(not integration) and (not gpu)",
    "not integration and not integration",
    "",
])
def test_unrecognized_default_filter_fails_closed(tmp_path, monkeypatch, expression):
    write_project(tmp_path, expression)
    monkeypatch.chdir(tmp_path)
    pytest_command = load_wrapper()["pytest_command"]
    with pytest.raises(ValueError, match="unrecognized default marker filter"):
        pytest_command(LISTED[0], "r.xml")


def test_missing_default_filter_fails_closed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pytest_command = load_wrapper()["pytest_command"]
    with pytest.raises(ValueError, match="missing default pytest configuration"):
        pytest_command(LISTED[0], "r.xml")


def test_missing_marker_option_fails_closed(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\naddopts = \"--strict-markers\"\nmarkers = []\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    pytest_command = load_wrapper()["pytest_command"]
    with pytest.raises(ValueError, match="unrecognized default marker filter"):
        pytest_command(LISTED[0], "r.xml")
