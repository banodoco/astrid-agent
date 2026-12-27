"""Codex readiness (#2670): auth resolved from CODEX_HOME or the real home,
the failing message names the path searched, and ``astrid doctor`` reports
the Codex binary and auth paths it checked.

The Runtime may run with HOME set to the install home, so ``Path.home()``
(and any import-time frozen ``~/.codex`` path) can point at
``<install>/home/.codex`` while the user is logged in under the real home.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


def _fake_binary(tmp_path: Path) -> Path:
    binary = tmp_path / "codex"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    return binary


def _fake_pwd(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    import pwd

    monkeypatch.setattr(
        pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_dir=str(home))
    )


def test_codex_auth_file_prefers_codex_home_over_home_env(tmp_path, monkeypatch):
    from astrid.core.generation.backends.codex import codex_auth_file, codex_home

    configured = tmp_path / "configured-codex-home"
    monkeypatch.setenv("CODEX_HOME", str(configured))
    monkeypatch.setenv("HOME", str(tmp_path / "install-home"))

    assert codex_home() == configured
    assert codex_auth_file() == configured / "auth.json"


def test_codex_auth_file_falls_back_to_real_home_not_home_env(tmp_path, monkeypatch):
    from astrid.core.generation.backends.codex import codex_auth_file

    real_home = tmp_path / "real-home"
    (real_home / ".codex").mkdir(parents=True)
    (real_home / ".codex" / "auth.json").write_text("{}", encoding="utf-8")
    install_home = tmp_path / "install-home"
    install_home.mkdir()
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("HOME", str(install_home))
    _fake_pwd(monkeypatch, real_home)

    assert codex_auth_file() == real_home / ".codex" / "auth.json"


def test_codex_unavailable_reason_uses_codex_home_not_frozen_home(tmp_path, monkeypatch):
    from astrid.core.generation.backends.codex import codex_unavailable_reason

    binary = _fake_binary(tmp_path)
    codex_home = tmp_path / "configured-codex-home"
    codex_home.mkdir()
    (codex_home / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("ASTRID_CODEX_BIN", str(binary))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("HOME", str(tmp_path / "install-home"))

    assert codex_unavailable_reason() is None


def test_codex_unavailable_reason_names_searched_auth_path(tmp_path, monkeypatch):
    from astrid.core.generation.backends.codex import codex_unavailable_reason

    binary = _fake_binary(tmp_path)
    codex_home = tmp_path / "empty-codex-home"
    monkeypatch.setenv("ASTRID_CODEX_BIN", str(binary))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    reason = codex_unavailable_reason()

    assert reason is not None
    assert str(codex_home / "auth.json") in reason


def test_codex_readiness_reports_binary_and_auth_paths(tmp_path, monkeypatch):
    from astrid.core.generation.backends.codex import codex_readiness

    binary = _fake_binary(tmp_path)
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    auth = codex_home / "auth.json"
    auth.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("ASTRID_CODEX_BIN", str(binary))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    readiness = codex_readiness()

    assert readiness["status"] == "ready"
    assert readiness["ok"] is True
    assert readiness["binary"] == str(binary)
    assert readiness["binary_source"] == "ASTRID_CODEX_BIN"
    assert readiness["auth_file"] == str(auth)
    assert readiness["auth_present"] is True


def test_codex_readiness_reports_missing_auth_with_path(tmp_path, monkeypatch):
    from astrid.core.generation.backends.codex import codex_readiness

    binary = _fake_binary(tmp_path)
    codex_home = tmp_path / "codex-home"
    monkeypatch.setenv("ASTRID_CODEX_BIN", str(binary))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    readiness = codex_readiness()

    assert readiness["status"] == "missing_auth"
    assert readiness["ok"] is False
    assert readiness["auth_file"] == str(codex_home / "auth.json")
    assert readiness["auth_present"] is False
    assert "codex login" in readiness["fix"]


def test_codex_readiness_reports_missing_binary(tmp_path, monkeypatch):
    from astrid.core.generation.backends.codex import codex_readiness

    monkeypatch.delenv("ASTRID_CODEX_BIN", raising=False)
    monkeypatch.setattr(
        "astrid.core.generation.backends.codex.shutil.which", lambda _name: None
    )

    readiness = codex_readiness(codex_bin="astrid-test-codex-binary-that-does-not-exist")

    assert readiness["status"] == "missing_binary"
    assert readiness["ok"] is False
    assert readiness["binary"] == "astrid-test-codex-binary-that-does-not-exist"
    assert readiness["binary_source"] == "PATH"


def test_managed_codex_entrypoint_names_searched_auth_path(tmp_path, monkeypatch):
    codex_home = tmp_path / "empty-codex-home"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("HOME", str(tmp_path / "install-home"))
    monkeypatch.setattr(
        sys, "argv",
        ["generate_image_codex", "--model", "flux-dev", "--mode", "t2i",
         "--execution", "codex", "--prompt", "test", "--out", str(tmp_path / "out")],
    )

    from astrid.packs.generation.actions.generate_image_codex.run import main

    with pytest.raises(ValueError) as exc_info:
        main()

    message = str(exc_info.value)
    assert str(codex_home / "auth.json") in message
    assert "codex login" in message


def _patch_doctor_support(monkeypatch, root: Path, *, services=None) -> None:
    from astrid.runtime_cli import RuntimeResult
    from astrid_runtime_client.contract_metadata import PROTOCOL, SCHEMA_DIGEST

    class _HealthyRuntime:
        def inspect(self, *, support_root: str, timeout: float = 5.0) -> RuntimeResult:
            return RuntimeResult(("runtime", "workspace", "inspect"), 0, {"ok": True, "realm_id": "selected"})

        def observe(self, command: str, *, support_root: str, timeout: float = 5.0) -> RuntimeResult:
            if command == "doctor":
                return RuntimeResult(("runtime", "doctor"), 0, {"ok": True, "healthy": True, "issues": []})
            health = {"status": "ok", "protocol": PROTOCOL, "schema_digest": SCHEMA_DIGEST}
            if services is not None:
                health["services"] = services
            return RuntimeResult(("runtime", "status"), 0, {"ok": True, "health": health})

    monkeypatch.setattr("astrid.runtime_cli.RuntimeCLI", lambda: _HealthyRuntime())
    monkeypatch.setattr("astrid.sdk.storage_root.resolve_runtime_data_root", lambda: root)
    monkeypatch.setattr(
        "astrid.core.rendering.remotion_runtime.remotion_install_problem",
        lambda _project: None,
    )
    (root / "runtime").mkdir(parents=True, exist_ok=True)


def test_doctor_json_reports_codex_readiness(tmp_path, monkeypatch, capsys):
    from astrid.core.gateway import main

    root = tmp_path.resolve()
    _patch_doctor_support(monkeypatch, root)
    binary = _fake_binary(tmp_path)
    codex_home = tmp_path / "doctor-codex-home"
    codex_home.mkdir()
    (codex_home / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("ASTRID_CODEX_BIN", str(binary))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    assert main(["doctor", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)

    codex = report["codex"]
    assert codex["status"] == "ready"
    assert codex["ok"] is True
    assert codex["binary"] == str(binary)
    assert codex["auth_file"] == str(codex_home / "auth.json")
    # Codex is one optional backend; its absence must not fail doctor.
    assert report["healthy"] is True


def test_doctor_json_missing_codex_auth_stays_healthy(tmp_path, monkeypatch, capsys):
    from astrid.core.gateway import main

    root = tmp_path.resolve()
    _patch_doctor_support(monkeypatch, root)
    binary = _fake_binary(tmp_path)
    codex_home = tmp_path / "doctor-codex-home"
    codex_home.mkdir()
    monkeypatch.setenv("ASTRID_CODEX_BIN", str(binary))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    assert main(["doctor", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)

    assert report["codex"]["status"] == "missing_auth"
    # Codex is one optional backend; its absence must not fail doctor.
    assert report["healthy"] is True


def test_doctor_codex_permission_error_does_not_skip_service_health(
    tmp_path, monkeypatch, capsys
):
    from astrid.core.gateway import main

    root = tmp_path.resolve()
    _patch_doctor_support(
        monkeypatch,
        root,
        services=[
            {"name": "pack-host", "state": "restarting", "reason": "ready file timed out"}
        ],
    )
    binary = _fake_binary(tmp_path)
    codex_home = tmp_path / "doctor-codex-home"
    codex_home.mkdir()
    monkeypatch.setenv("ASTRID_CODEX_BIN", str(binary))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    original_is_file = Path.is_file

    def _raising_is_file(self):
        if self.name == "auth.json" and str(codex_home) in str(self):
            raise PermissionError("CODEX_HOME cannot be read")
        return original_is_file(self)

    monkeypatch.setattr(Path, "is_file", _raising_is_file)

    assert main(["doctor", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)

    assert report["codex"]["status"] == "error"
    assert report["healthy"] is False
    assert report["ok"] is False
    assert any(
        "service pack-host" in issue and "ready file timed out" in issue
        for issue in report["issues"]
    )


def test_doctor_text_reports_codex_section(tmp_path, monkeypatch, capsys):
    from astrid.core.gateway import main

    root = tmp_path.resolve()
    _patch_doctor_support(monkeypatch, root)
    binary = _fake_binary(tmp_path)
    codex_home = tmp_path / "doctor-codex-home"
    monkeypatch.setenv("ASTRID_CODEX_BIN", str(binary))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    assert main(["doctor"]) == 0

    out = capsys.readouterr().out
    assert "codex: missing_auth" in out
    assert str(codex_home / "auth.json") in out
