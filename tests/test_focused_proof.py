"""Exercise the focused-proof wrapper against a tiny, isolated pytest project."""
import json
import os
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


def test_splits_input_builds_a_matrix_and_defaults_to_one_job():
    workflows = Path(__file__).resolve().parents[1] / ".github" / "workflows"
    data = yaml.safe_load((workflows / "focused-proof.yml").read_text())
    dispatch = data.get("on", data.get(True))["workflow_dispatch"]["inputs"]
    assert dispatch["splits"]["required"] is False
    assert dispatch["splits"]["type"] == "string"
    assert dispatch["splits"]["default"] == "1"

    prepare = data["jobs"]["prepare"]
    assert prepare["outputs"]["matrix"] == "${{ steps.splits.outputs.matrix }}"
    step = next(row for row in prepare["steps"] if row.get("id") == "splits")
    assert step["env"]["REQUESTED_SPLITS"] == "${{ inputs.splits }}"

    proof = data["jobs"]["proof"]
    assert proof["needs"] == "prepare"
    assert proof["name"] == "proof${{ matrix.label }}"
    assert proof["strategy"]["fail-fast"] is False
    assert proof["strategy"]["matrix"] == "${{ fromJSON(needs.prepare.outputs.matrix) }}"
    runner = next(row for row in proof["steps"] if row.get("name") == "Run focused proof")
    assert runner["run"] == "python3 .github/focused-proof.py"
    assert runner["env"]["PROOF_SPLITS"] == "${{ matrix.splits }}"
    assert runner["env"]["PROOF_GROUP"] == "${{ matrix.group }}"
    upload = next(row for row in proof["steps"] if row.get("name") == "Upload per-test reports")
    assert upload["with"]["name"].endswith("${{ matrix.artifact_suffix }}")


@pytest.mark.parametrize("raw,expected", [("", 1), ("1", 1), ("3", 3), (" 2 ", 2)])
def test_prepare_step_builds_one_matrix_entry_per_group(tmp_path, raw, expected):
    workflows = Path(__file__).resolve().parents[1] / ".github" / "workflows"
    data = yaml.safe_load((workflows / "focused-proof.yml").read_text())
    step = next(row for row in data["jobs"]["prepare"]["steps"] if row.get("id") == "splits")
    script = step["run"].split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    output = tmp_path / "github-output"
    output.write_text("", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "REQUESTED_SPLITS": raw, "GITHUB_OUTPUT": str(output)},
        text=True, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    include = json.loads(output.read_text().split("matrix=", 1)[1])["include"]
    assert [row["group"] for row in include] == list(range(1, expected + 1))
    assert [row["splits"] for row in include] == [expected] * expected
    assert [row["label"] for row in include] == [
        "" if expected == 1 else f" ({group}/{expected})" for group in range(1, expected + 1)
    ]
    assert [row["artifact_suffix"] for row in include] == [
        "" if expected == 1 else f"-{group}-of-{expected}" for group in range(1, expected + 1)
    ]


@pytest.mark.parametrize("raw", ["0", "-1", "x", "2.5", "+2"])
def test_prepare_step_refuses_a_non_positive_integer(tmp_path, raw):
    workflows = Path(__file__).resolve().parents[1] / ".github" / "workflows"
    data = yaml.safe_load((workflows / "focused-proof.yml").read_text())
    step = next(row for row in data["jobs"]["prepare"]["steps"] if row.get("id") == "splits")
    script = step["run"].split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    output = tmp_path / "github-output"
    output.write_text("", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "REQUESTED_SPLITS": raw, "GITHUB_OUTPUT": str(output)},
        text=True, capture_output=True, check=False,
    )
    assert result.returncode != 0
    assert "splits must be a positive integer" in result.stderr
    assert "matrix=" not in output.read_text()


def test_run_refuses_an_invalid_splits_value(tmp_path, monkeypatch):
    wrapper = Path(__file__).resolve().parents[1] / ".github" / "focused-proof.py"
    run = runpy.run_path(str(wrapper))["run"]
    monkeypatch.setitem(
        run.__globals__, "subprocess",
        SimpleNamespace(run=subprocess.run, check_output=lambda *args, **kwargs: ""),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REPORT_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("PROOF_SELECTORS", "tests/test_example.py")
    monkeypatch.setenv("PROOF_SPLITS", "0")
    monkeypatch.delenv("PROOF_GROUP", raising=False)
    with pytest.raises(ValueError, match="splits must be a positive integer"):
        run()


def test_split_groups_partition_the_unsplit_run(tmp_path, monkeypatch):
    wrapper = Path(__file__).resolve().parents[1] / ".github" / "focused-proof.py"
    run = runpy.run_path(str(wrapper))["run"]
    commands = []

    def record_run(command, **kwargs):
        commands.append(command)
        return subprocess.run(command, **kwargs)

    monkeypatch.setitem(
        run.__globals__, "subprocess",
        SimpleNamespace(run=record_run, check_output=lambda *args, **kwargs: ""),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PROOF_DESELECT", raising=False)
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_multi.py").write_text(
        "".join(f"def test_{name}():\n    pass\n" for name in ("a", "b", "c", "d")), encoding="utf-8",
    )
    (tmp_path / "tests" / "test_single.py").write_text("def test_only():\n    pass\n", encoding="utf-8")
    selectors = "tests/test_multi.py tests/test_single.py"

    def run_proof(label, splits=None, group=None):
        reports = tmp_path / label
        monkeypatch.setenv("REPORT_DIR", str(reports))
        monkeypatch.setenv("PROOF_SELECTORS", selectors)
        if splits is None:
            monkeypatch.delenv("PROOF_SPLITS", raising=False)
            monkeypatch.delenv("PROOF_GROUP", raising=False)
        else:
            monkeypatch.setenv("PROOF_SPLITS", str(splits))
            monkeypatch.setenv("PROOF_GROUP", str(group))
        assert run() == 0
        names = set()
        for report in sorted(reports.glob("proof-*.xml")):
            for case in ET.parse(report).findall(".//testcase"):
                names.add(case.attrib["name"])
        return names

    unsplit = run_proof("unsplit")
    assert unsplit == {"test_a", "test_b", "test_c", "test_d", "test_only"}
    grouped = [run_proof(f"group-{group}", splits=3, group=group) for group in (1, 2, 3)]
    assert set().union(*grouped) == unsplit
    assert sum(len(names) for names in grouped) == len(unsplit)
    assert any(
        command[i:i + 2] == ["--splits", "3"] for command in commands for i in range(len(command) - 1)
    )


def test_split_selector_that_selects_nothing_fails_every_group(tmp_path, monkeypatch, capfd):
    wrapper = Path(__file__).resolve().parents[1] / ".github" / "focused-proof.py"
    run = runpy.run_path(str(wrapper))["run"]
    monkeypatch.setitem(
        run.__globals__, "subprocess",
        SimpleNamespace(run=subprocess.run, check_output=lambda *args, **kwargs: ""),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PROOF_DESELECT", raising=False)
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\naddopts = --strict-markers -m 'not integration'\n"
        "markers = integration: synthetic integration case\n", encoding="utf-8"
    )
    (tmp_path / "tests").mkdir()
    file = "tests/test_allint.py"
    (tmp_path / file).write_text(
        "import pytest\n"
        "@pytest.mark.integration\n"
        "def test_one():\n    pass\n"
        "@pytest.mark.integration\n"
        "def test_two():\n    pass\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PROOF_SELECTORS", file)
    monkeypatch.setenv("PROOF_SPLITS", "2")
    for group in (1, 2):
        monkeypatch.setenv("REPORT_DIR", str(tmp_path / f"group-{group}"))
        monkeypatch.setenv("PROOF_GROUP", str(group))
        assert run() == 1
        assert f"{file}: no test ran" in capfd.readouterr().err


def test_split_deselect_all_fails_every_group(tmp_path, monkeypatch, capfd):
    wrapper = Path(__file__).resolve().parents[1] / ".github" / "focused-proof.py"
    run = runpy.run_path(str(wrapper))["run"]
    monkeypatch.setitem(
        run.__globals__, "subprocess",
        SimpleNamespace(run=subprocess.run, check_output=lambda *args, **kwargs: ""),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    file = "tests/test_example.py"
    (tmp_path / file).write_text("def test_only():\n    pass\n", encoding="utf-8")
    monkeypatch.setenv("PROOF_SELECTORS", file)
    monkeypatch.setenv("PROOF_DESELECT", f"{file}::test_only")
    monkeypatch.setenv("PROOF_SPLITS", "2")
    for group in (1, 2):
        monkeypatch.setenv("REPORT_DIR", str(tmp_path / f"group-{group}"))
        monkeypatch.setenv("PROOF_GROUP", str(group))
        assert run() == 1
        assert f"{file}: no test ran" in capfd.readouterr().err


def test_split_one_test_eight_groups_runs_it_once(tmp_path, monkeypatch):
    wrapper = Path(__file__).resolve().parents[1] / ".github" / "focused-proof.py"
    run = runpy.run_path(str(wrapper))["run"]
    monkeypatch.setitem(
        run.__globals__, "subprocess",
        SimpleNamespace(run=subprocess.run, check_output=lambda *args, **kwargs: ""),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PROOF_DESELECT", raising=False)
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    file = "tests/test_single.py"
    (tmp_path / file).write_text("def test_only():\n    pass\n", encoding="utf-8")
    monkeypatch.setenv("PROOF_SELECTORS", file)
    monkeypatch.setenv("PROOF_SPLITS", "8")
    grouped = []
    for group in range(1, 9):
        reports = tmp_path / f"group-{group}"
        monkeypatch.setenv("REPORT_DIR", str(reports))
        monkeypatch.setenv("PROOF_GROUP", str(group))
        assert run() == 0
        names = {
            case.attrib["name"]
            for case in ET.parse(reports / "proof-1.xml").findall(".//testcase")
        }
        grouped.append(names)
    assert set().union(*grouped) == {"test_only"}
    assert sum(len(names) for names in grouped) == 1
