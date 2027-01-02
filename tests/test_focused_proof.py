"""Exercise the focused-proof wrapper against a tiny, isolated pytest project."""
import runpy
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml


def test_proof_job_exposes_pinned_comfyui_checkout():
    workflows = Path(__file__).resolve().parents[1] / ".github" / "workflows"
    proof = yaml.safe_load((workflows / "focused-proof.yml").read_text())["jobs"]["proof"]
    lanes = yaml.safe_load((workflows / "lanes.yml").read_text())["jobs"]["integration"]
    steps = proof["steps"]
    run_proof = next(step for step in steps if step.get("name") == "Run focused proof")
    environment = {**proof["env"], **run_proof.get("env", {})}
    assert environment["ASTRID_TEST_COMFY_SOURCE"] == "${{ github.workspace }}/comfyui-checkout"

    pin = next(step for step in steps if step.get("id") == "comfyui-pin")
    lane_pin = next(step for step in lanes["steps"] if step.get("id") == "comfyui-pin")
    assert pin["run"] == lane_pin["run"]
    checkout = next(
        step for step in steps if step.get("with", {}).get("path") == "comfyui-checkout"
    )
    assert checkout["uses"] == "actions/checkout@v4"
    assert checkout["with"]["repository"] == "${{ steps.comfyui-pin.outputs.repository }}"
    assert checkout["with"]["ref"] == "${{ steps.comfyui-pin.outputs.revision }}"
    verify = next(step for step in steps if step.get("name") == "Record ComfyUI checkout")
    lane_verify = next(
        step for step in lanes["steps"] if step.get("name") == "Record ComfyUI checkout"
    )
    assert verify["env"] == lane_verify["env"]
    assert verify["run"] == lane_verify["run"]
    assert steps.index(pin) < steps.index(checkout) < steps.index(verify) < steps.index(run_proof)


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


FOLDED_NODES = [
    "tests/a/test_folded.py::test_case[image/t2i]",
    "tests/a/test_folded.py::test_case[audio/transcribe]",
]


def test_folded_trailer_splits_slash_parameter_ids(tmp_path, monkeypatch):
    """A Proof: trailer git folded onto one line still yields one selector per id."""
    wrapper = Path(__file__).resolve().parents[1] / ".github" / "focused-proof.py"
    run = runpy.run_path(str(wrapper))["run"]
    commands = []

    def record_run(command, **kwargs):
        if command[:3] == [sys.executable, "-m", "pytest"]:
            commands.append(command)
        return subprocess.run(command, **kwargs)

    monkeypatch.setitem(
        run.__globals__, "subprocess",
        SimpleNamespace(
            run=record_run,
            # git interpret-trailers folds a multi-line trailer value onto one line.
            check_output=lambda *args, **kwargs: f"Subject\n\nProof: {' '.join(FOLDED_NODES)}\n",
        ),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PROOF_SELECTORS", raising=False)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("REPORT_DIR", "reports")
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\naddopts = --strict-markers -m 'not integration'\n"
        "markers = integration: synthetic integration case\n", encoding="utf-8"
    )
    file = tmp_path / "tests" / "a" / "test_folded.py"
    file.parent.mkdir(parents=True)
    file.write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('case', ['image/t2i', 'audio/transcribe', 'other'])\n"
        "def test_case(case):\n"
        "    assert case in ('image/t2i', 'audio/transcribe')\n",
        encoding="utf-8",
    )

    assert run() == 0
    assert commands == [
        [sys.executable, "-m", "pytest", "-q", "-rA", "-m", "", node,
         f"--junitxml=reports/proof-{index + 1}.xml"]
        for index, node in enumerate(FOLDED_NODES)
    ]
    assert [
        [case.attrib["name"] for case in ET.parse(f"reports/proof-{index + 1}.xml").findall(".//testcase")]
        for index in range(len(FOLDED_NODES))
    ] == [["test_case[image/t2i]"], ["test_case[audio/transcribe]"]]


SLASH_SELECTOR = (
    "tests/integrations/test_runpod_dry_live_seam.py"
    "::test_runpod_dry_live_shipped_t2i[video/h3]"
)


def test_slash_parameter_selector():
    wrapper = Path(__file__).resolve().parents[1] / ".github" / "focused-proof.py"
    selectors = runpy.run_path(str(wrapper))["selectors"]
    assert selectors(SLASH_SELECTOR) == [SLASH_SELECTOR]


@pytest.mark.parametrize("selector", [
    "tests/a/../b.py::t[x]",
    "tests/x.py::t[a/b",
    "tests/x.py::t/a",
    "tests/x.py::t[a]/b",
])
def test_slash_selector_rejects_malformed(selector):
    wrapper = Path(__file__).resolve().parents[1] / ".github" / "focused-proof.py"
    selectors = runpy.run_path(str(wrapper))["selectors"]
    with pytest.raises(ValueError, match="invalid selector"):
        selectors(selector)


def test_slash_parameter_marker_override(tmp_path, monkeypatch):
    wrapper = Path(__file__).resolve().parents[1] / ".github" / "focused-proof.py"
    run = runpy.run_path(str(wrapper))["run"]
    commands = []

    def record_run(command, **kwargs):
        if command[:3] == [sys.executable, "-m", "pytest"]:
            commands.append(command)
        return subprocess.run(command, **kwargs)

    monkeypatch.setitem(
        run.__globals__, "subprocess",
        SimpleNamespace(
            run=record_run,
            check_output=lambda *args, **kwargs: f"Subject\n\nProof: {SLASH_SELECTOR}\n",
        ),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PROOF_SELECTORS", raising=False)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("REPORT_DIR", "reports")
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\naddopts = --strict-markers -m 'not integration'\n"
        "markers = integration: synthetic integration case\n", encoding="utf-8"
    )
    file = tmp_path / SLASH_SELECTOR.split("::", 1)[0]
    file.parent.mkdir(parents=True)
    file.write_text(
        "import pytest\n"
        "@pytest.mark.integration\n"
        "@pytest.mark.parametrize('case', ['video/h3', 'other'])\n"
        "def test_runpod_dry_live_shipped_t2i(case):\n"
        "    assert case == 'video/h3'\n",
        encoding="utf-8",
    )
    assert run() == 0
    assert commands == [[
        sys.executable, "-m", "pytest", "-q", "-rA", "-m", "",
        SLASH_SELECTOR, "--junitxml=reports/proof-1.xml",
    ]]
    print(f"pytest argv: {commands[0]!r}")
    cases = ET.parse("reports/proof-1.xml").findall(".//testcase")
    assert [case.attrib["name"] for case in cases] == [
        "test_runpod_dry_live_shipped_t2i[video/h3]"
    ]
