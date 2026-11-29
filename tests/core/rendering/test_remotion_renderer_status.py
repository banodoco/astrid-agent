"""Renderer install guidance and the one-line renderer status in ``astrid status``."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.gateway import dispatch
from astrid.core.rendering import _remotion_package
from astrid.core.rendering import remotion_runtime

CHECKOUT_PIN = "v20.19.4"


def _checkout(root: Path, *, installed: bool) -> Path:
    """A fake Remotion project pinned like the checkout; ``installed`` adds the locked files."""
    project = root / "remotion"
    project.mkdir(parents=True)
    (project / "package.json").write_text(json.dumps({"engines": {"node": "=20.19.4"}}), encoding="utf-8")
    if installed:
        cli = project / "node_modules" / "@remotion" / "cli" / "remotion-cli.js"
        cli.parent.mkdir(parents=True)
        cli.write_text("", encoding="utf-8")
        package = project / "node_modules" / "@banodoco" / "timeline-composition" / "package.json"
        package.parent.mkdir(parents=True)
        package.write_text("{}", encoding="utf-8")
    return project


def _stub_node(bin_dir: Path, version: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    node = bin_dir / "node"
    node.write_text(f"#!/bin/sh\necho {version}\n", encoding="utf-8")
    node.chmod(0o755)
    return node


@pytest.fixture
def project_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Point the server-owned project at a fake checkout and take Node from a stub PATH."""
    monkeypatch.delenv("ASTRID_NODE_EXECUTABLE", raising=False)

    def configure(*, installed: bool, node_version: str | None) -> Path:
        project = _checkout(tmp_path / "checkout", installed=installed)
        monkeypatch.setenv("ASTRID_REMOTION_PROJECT_DIR", str(project))
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir(exist_ok=True)
        if node_version is not None:
            _stub_node(bin_dir, node_version)
        monkeypatch.setenv("PATH", str(bin_dir))
        return project

    return configure


def test_missing_composition_package_names_fix_pin_and_restart(tmp_path: Path) -> None:
    project = _checkout(tmp_path, installed=False)
    package = project / "node_modules" / "@banodoco" / "timeline-composition" / "package.json"
    problem = _remotion_package.composition_package_problem(project)
    assert problem.startswith(f"installed Remotion package is missing: {package}")
    assert "python3 scripts/reshape/remotion_gate.py install" in problem
    assert "Node 20.19.4 on PATH" in problem
    assert "restart the Astrid Runtime" in problem


def test_status_reports_not_installed_for_checkout_without_node_modules(project_env) -> None:
    project_env(installed=False, node_version=CHECKOUT_PIN)
    status = remotion_runtime.renderer_status()
    assert status["state"] == "not_installed"
    assert status["detail"].startswith("Remotion not installed (run `python3 scripts/reshape/remotion_gate.py install`")
    assert "restart the Astrid Runtime" in status["detail"]


def test_status_reports_node_mismatch_with_pin_and_found_version(project_env) -> None:
    project_env(installed=True, node_version="v22.1.0")
    status = remotion_runtime.renderer_status()
    assert status == {"state": "node_mismatch",
                      "detail": "Node version mismatch (need 20.19.4, found 22.1.0)"}


def test_status_reports_missing_node_as_mismatch(project_env) -> None:
    project_env(installed=True, node_version=None)
    assert remotion_runtime.renderer_status()["detail"] == "Node version mismatch (need 20.19.4, found none)"


def test_status_reports_ready_when_installed_and_pinned_node_matches(project_env) -> None:
    project_env(installed=True, node_version=CHECKOUT_PIN)
    assert remotion_runtime.renderer_status() == {"state": "ready", "detail": "Remotion ready"}


def _fake_status_world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Runtime stubs that let ``astrid status`` reach its readiness output without a live Runtime."""
    not_ok = SimpleNamespace(ok=False, data={})
    diagnostic = {"problemCode": "runtime_unavailable"}
    monkeypatch.setattr("astrid.core.gateway.diagnostics.collect_diagnostic",
                        lambda *a, **k: (diagnostic, not_ok, not_ok))
    monkeypatch.setattr("astrid.runtime_cli.RuntimeCLI", lambda: object())
    monkeypatch.setattr("astrid.sdk.storage_root.resolve_runtime_data_root", lambda: tmp_path / "support")


def test_astrid_status_text_and_json_carry_the_renderer_line(project_env, monkeypatch, tmp_path, capsys) -> None:
    project_env(installed=False, node_version=CHECKOUT_PIN)
    _fake_status_world(monkeypatch, tmp_path)

    assert dispatch._dispatch_status([]) == 1
    text = capsys.readouterr().out
    assert "renderer: Remotion not installed (run `python3 scripts/reshape/remotion_gate.py install`" in text

    assert dispatch._dispatch_status(["--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["renderer"]["state"] == "not_installed"


def test_astrid_status_text_reports_node_mismatch(project_env, monkeypatch, tmp_path, capsys) -> None:
    project_env(installed=True, node_version="v22.1.0")
    _fake_status_world(monkeypatch, tmp_path)

    dispatch._dispatch_status([])
    assert "renderer: Node version mismatch (need 20.19.4, found 22.1.0)" in capsys.readouterr().out
