"""PATH-shadowed ``astrid-runtime`` is diagnosed, never worked around."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest

from astrid import runtime_cli
from astrid.sdk import autobootstrap

GOOD_JSON = {"ok": True, "state": "ready"}


def _script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class Layout:
    def __init__(self, root: Path) -> None:
        self.shim_dir = root / "shim"
        self.venv_bin = root / "venv" / "bin"
        self.calls = root / "shim-calls"
        self.shim = _script(
            self.shim_dir / "astrid-runtime",
            f'echo x >> "{self.calls}"\necho "stale shim: cannot start" >&2\nexit 3',
        )
        self.venv_python = _script(self.venv_bin / "python", "exit 0")
        self.sibling = _script(
            self.venv_bin / "astrid-runtime", f"echo '{json.dumps(GOOD_JSON)}'"
        )

    def shim_calls(self) -> int:
        return len(self.calls.read_text().split()) if self.calls.exists() else 0


@pytest.fixture
def layout(tmp_path, monkeypatch) -> Layout:
    built = Layout(tmp_path)
    # The shim is earlier on PATH than the working venv sibling.
    monkeypatch.setenv("PATH", f"{built.shim_dir}:{built.venv_bin}:/usr/bin:/bin")
    monkeypatch.setattr(sys, "executable", str(built.venv_python))
    monkeypatch.delenv("ASTRID_RUNTIME_CLI", raising=False)
    monkeypatch.delenv("ASTRID_RUNTIME_LAUNCHER", raising=False)
    return built


# --- runtime_cli -----------------------------------------------------------


def test_cli_failure_names_shim_sibling_and_override_without_switching(layout):
    cli = runtime_cli.RuntimeCLI()
    result = cli.invoke(["workspace", "inspect", "--json"])

    assert result.argv[0] == str(layout.shim)  # PATH precedence unchanged
    assert result.returncode == 3
    assert not result.ok
    assert layout.shim_calls() == 1  # no retry, no switch to the sibling
    error = result.data["error"]
    assert "stale shim: cannot start" in error  # original diagnostic kept
    assert "shadow" in error.lower()
    assert str(layout.shim) in error
    assert str(layout.sibling) in error
    assert f"ASTRID_RUNTIME_CLI={layout.sibling}" in error
    assert result.data["problem_code"] == "runtime_unavailable"


def test_cli_valid_json_from_path_selection_is_untouched(layout):
    _script(layout.shim, f"echo '{json.dumps(GOOD_JSON)}'")
    result = runtime_cli.RuntimeCLI().invoke(["status"])
    assert result.data == GOOD_JSON
    assert result.argv == (str(layout.shim), "status")


def test_cli_json_error_from_shim_is_the_runtimes_own_answer(layout):
    refusal = {"ok": False, "problem_code": "workspace_missing", "error": "no workspace"}
    _script(layout.shim, f"echo '{json.dumps(refusal)}'\nexit 2")
    result = runtime_cli.RuntimeCLI().invoke(["status"])
    assert result.data == refusal


def test_cli_explicit_override_failure_is_not_attributed_to_path(layout, monkeypatch):
    monkeypatch.setenv("ASTRID_RUNTIME_CLI", str(layout.shim))
    result = runtime_cli.RuntimeCLI().invoke(["status"])
    assert result.argv[0] == str(layout.shim)
    assert result.data["error"] == "stale shim: cannot start"


def test_cli_explicit_command_argument_is_not_attributed_to_path(layout):
    result = runtime_cli.RuntimeCLI(command=[str(layout.shim)]).invoke(["status"])
    assert result.data["error"] == "stale shim: cannot start"


def test_cli_failure_without_distinct_runnable_sibling_is_unchanged(layout):
    layout.sibling.unlink()
    result = runtime_cli.RuntimeCLI().invoke(["status"])
    assert result.data["error"] == "stale shim: cannot start"


def test_cli_failing_sibling_selected_first_is_not_shadowing(layout, monkeypatch):
    _script(layout.sibling, 'echo "sibling broke" >&2\nexit 4')
    monkeypatch.setenv("PATH", f"{layout.venv_bin}:{layout.shim_dir}:/usr/bin:/bin")
    result = runtime_cli.RuntimeCLI().invoke(["status"])
    assert result.argv[0] == str(layout.sibling)
    assert result.data["error"] == "sibling broke"


def test_cli_unexecutable_path_selection_names_shadowing(layout):
    layout.shim.write_text("#!/nonexistent/interpreter\n", encoding="utf-8")
    with pytest.raises(runtime_cli.RuntimeCLIError) as caught:
        runtime_cli.RuntimeCLI().invoke(["status"])
    message = str(caught.value)
    assert str(layout.shim) in message
    assert str(layout.sibling) in message
    assert "ASTRID_RUNTIME_CLI" in message


def test_cli_missing_runtime_still_falls_back_to_module(layout, monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    assert runtime_cli._runtime_command() == (sys.executable, "-m", "astrid_runtime")


def test_cli_path_selection_precedence_is_unchanged(layout):
    assert runtime_cli._runtime_command() == (str(layout.shim),)


# --- autobootstrap ---------------------------------------------------------


def _launch(layout: Layout) -> None:
    autobootstrap._invoke_launcher(
        [*autobootstrap._launcher_command(), "up", "--json"],
        action="bootstrap",
        allowed_statuses=frozenset({"started"}),
    )


def test_launcher_failure_names_shim_sibling_and_override_without_switching(layout):
    assert autobootstrap._launcher_command() == [str(layout.shim)]
    with pytest.raises(autobootstrap.AutoBootstrapError) as caught:
        _launch(layout)

    message = str(caught.value)
    assert "invalid JSON" in message
    assert "shadow" in message.lower()
    assert str(layout.shim) in message
    assert str(layout.sibling) in message
    assert f"ASTRID_RUNTIME_LAUNCHER={layout.sibling}" in message
    assert caught.value.next_action == autobootstrap.RECONFIGURE_ACTION
    assert layout.shim_calls() == 1


def test_launcher_nonzero_exit_with_json_output_is_not_attributed_to_path(layout):
    _script(layout.shim, "echo '{\"status\": \"started\"}'\nexit 5")
    with pytest.raises(autobootstrap.AutoBootstrapError) as caught:
        _launch(layout)
    # Valid JSON that is not a runtime refusal: the existing exit-status
    # diagnostic is unchanged by the shadowing note.
    assert "exited with status 5" in str(caught.value)
    assert "shadow" not in str(caught.value).lower()


def test_launcher_explicit_override_failure_is_not_attributed_to_path(layout, monkeypatch):
    monkeypatch.setenv("ASTRID_RUNTIME_LAUNCHER", str(layout.shim))
    with pytest.raises(autobootstrap.AutoBootstrapError) as caught:
        _launch(layout)
    assert "shadow" not in str(caught.value).lower()
    assert str(caught.value) == (
        f"neutral runtime bootstrap returned invalid JSON; {autobootstrap.RECONFIGURE_ACTION}"
    )


def test_launcher_failure_without_sibling_is_unchanged(layout):
    layout.sibling.unlink()
    with pytest.raises(autobootstrap.AutoBootstrapError) as caught:
        _launch(layout)
    assert str(caught.value) == (
        f"neutral runtime bootstrap returned invalid JSON; {autobootstrap.RECONFIGURE_ACTION}"
    )


def test_launcher_missing_runtime_is_unchanged(layout, monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    monkeypatch.setattr(autobootstrap, "find_spec", lambda _name: None)
    with pytest.raises(autobootstrap.AutoBootstrapError) as caught:
        autobootstrap._launcher_command()
    assert str(caught.value) == "the Astrid Runtime is not installed"
    assert caught.value.next_action == autobootstrap.INSTALL_RUNTIME_ACTION


def test_launcher_unexecutable_path_selection_names_shadowing(layout):
    layout.shim.write_text("#!/nonexistent/interpreter\n", encoding="utf-8")
    with pytest.raises(autobootstrap.AutoBootstrapError) as caught:
        _launch(layout)
    assert caught.value.code == "runtime_launcher_unavailable"
    assert str(layout.shim) in str(caught.value)
    assert f"ASTRID_RUNTIME_LAUNCHER={layout.sibling}" in str(caught.value)
    assert caught.value.details["shadowed_sibling"] == str(layout.sibling)
