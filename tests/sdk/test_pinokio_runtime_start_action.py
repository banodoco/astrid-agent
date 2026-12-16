"""Pinokio-managed installs must be told to start via ``program/run``.

Running the Astrid install line again does not start a Pinokio-owned
Runtime. The supported start is the install's own launcher, so the
bootstrap and runtime-CLI guidance must name ``program/run`` (with the
door port) instead of the install line.
"""

from __future__ import annotations

import json
import time

import pytest

from astrid import runtime_cli
from astrid.sdk.autobootstrap import AutoBootstrapError, _lifecycle_result

PINOKIO_REASON = "Pinokio owns this Astrid installation; use its controls."


def test_bootstrap_pinokio_refusal_names_program_run(monkeypatch, tmp_path):
    monkeypatch.setenv("ASTRID_INSTALL_MANAGED_BY", "pinokio")
    monkeypatch.setenv("ASTRID_INSTALL_PROGRAM_ROOT", str(tmp_path / "program"))
    value = {"ok": False, "error": {"code": "conflict", "message": PINOKIO_REASON}}

    with pytest.raises(AutoBootstrapError) as caught:
        _lifecycle_result(
            value,
            action="bootstrap",
            started=time.monotonic(),
            allowed_statuses=frozenset({"started"}),
        )

    error = caught.value
    assert "program/run" in str(error)
    assert "program/run" in error.next_action
    assert "--door-port" in error.next_action
    assert "install line" not in str(error)
    assert "install line" not in error.next_action


def test_bootstrap_pinokio_reason_without_env_still_names_program_run(monkeypatch):
    monkeypatch.delenv("ASTRID_INSTALL_MANAGED_BY", raising=False)
    monkeypatch.delenv("ASTRID_INSTALL_PROGRAM_ROOT", raising=False)
    value = {"ok": False, "error": {"code": "conflict", "message": PINOKIO_REASON}}

    with pytest.raises(AutoBootstrapError) as caught:
        _lifecycle_result(
            value,
            action="bootstrap",
            started=time.monotonic(),
            allowed_statuses=frozenset({"started"}),
        )

    assert "program/run" in caught.value.next_action
    assert "install line" not in caught.value.next_action


def test_runtime_cli_pinokio_unavailable_names_program_run(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("ASTRID_INSTALL_MANAGED_BY", "pinokio")
    monkeypatch.setenv("ASTRID_INSTALL_PROGRAM_ROOT", str(tmp_path / "program"))
    monkeypatch.setattr(runtime_cli, "resolve_runtime_data_root", lambda: tmp_path / "support")
    monkeypatch.setattr(runtime_cli, "ensure_no_unmigrated_runtime", lambda *_a, **_k: None)

    class _Runtime:
        def inspect(self, **_kwargs):
            raise runtime_cli.RuntimeCLIError(PINOKIO_REASON, code="runtime_unavailable")

    monkeypatch.setattr(runtime_cli, "RuntimeCLI", _Runtime)

    assert runtime_cli.main(["up", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert "program/run" in payload["next_action"]
    assert "--door-port" in payload["next_action"]
    assert "install line" not in payload["next_action"]


def test_runtime_cli_generic_unavailable_keeps_install_line(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("ASTRID_INSTALL_MANAGED_BY", raising=False)
    monkeypatch.setattr(runtime_cli, "resolve_runtime_data_root", lambda: tmp_path / "support")
    monkeypatch.setattr(runtime_cli, "ensure_no_unmigrated_runtime", lambda *_a, **_k: None)

    class _Runtime:
        def inspect(self, **_kwargs):
            raise runtime_cli.RuntimeCLIError("runtime unavailable", code="runtime_unavailable")

    monkeypatch.setattr(runtime_cli, "RuntimeCLI", _Runtime)

    assert runtime_cli.main(["up", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["next_action"] == "run the Astrid install line again"


# --- launcher path quoting -------------------------------------------------

import shlex

from astrid.sdk import autobootstrap, pinokio_start


def _both_actions(monkeypatch, root):
    monkeypatch.setenv("ASTRID_INSTALL_MANAGED_BY", "pinokio")
    monkeypatch.setenv("ASTRID_INSTALL_PROGRAM_ROOT", root)
    return {"bootstrap": autobootstrap._pinokio_start_action(), "runtime_cli": runtime_cli._pinokio_start_action()}


@pytest.mark.parametrize("which", ["bootstrap", "runtime_cli"])
def test_pinokio_start_action_quotes_launcher_with_spaces(monkeypatch, which):
    root = "/Users/some one/pinokio/api/astrid/program"
    action = _both_actions(monkeypatch, root)[which]
    expected = shlex.quote(root + "/run")
    assert expected.startswith("'")
    assert f"`{expected} --door-port <port>`" in action
    # Pasteable: the backticked command parses to the real launcher + args.
    command = action.split("`")[-2]
    assert shlex.split(command) == [root + "/run", "--door-port", "<port>"]


@pytest.mark.parametrize("which", ["bootstrap", "runtime_cli"])
@pytest.mark.parametrize("root", ["/tmp/a`touch x`/program", "/tmp/a\nb/program", "/tmp/a\rb", "/tmp/a\x1bb"])
def test_pinokio_start_action_refuses_unsafe_root(monkeypatch, which, root):
    action = _both_actions(monkeypatch, root)[which]
    assert "`program/run --door-port <port>`" in action
    assert "touch x" not in action
    assert "\n" not in action and "\r" not in action and "\x00" not in action and "\x1b" not in action
    assert action.count("`") == 4


def test_pinokio_start_action_refuses_nul_in_root_mapping():
    # A NUL cannot live in a real process environment; an injected mapping can.
    env = {"ASTRID_INSTALL_PROGRAM_ROOT": "/tmp/a\x00b/program"}
    for action in (runtime_cli._pinokio_start_action(env), pinokio_start.pinokio_start_action(env)):
        assert "`program/run --door-port <port>`" in action
        assert "\x00" not in action


@pytest.mark.parametrize("which", ["bootstrap", "runtime_cli"])
@pytest.mark.parametrize(
    "root",
    ["C:\\Users\\some one\\pinokio\\program", "C:\\a & b\\program", "C:\\100%\\program", 'C:\\a"b\\program'],
)
def test_pinokio_start_action_windows_never_echoes_root(monkeypatch, which, root):
    _both_actions(monkeypatch, root)
    monkeypatch.setattr(pinokio_start.os, "name", "nt")
    action = {"bootstrap": autobootstrap._pinokio_start_action, "runtime_cli": runtime_cli._pinokio_start_action}[which]()
    assert "`program\\run.cmd --door-port <port>`" in action
    for fragment in ("some one", "a & b", "100%", 'a"b', "C:"):
        assert fragment not in action
    assert action.count("`") == 4
