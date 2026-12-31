"""The declared pack host must import its product on the interpreter the Runtime gives it.

The Runtime starts a declared service on that interpreter with the caller's
``PYTHONPATH`` stripped, so a declaration made from checkouts alone has to carry the
import roots itself; one made beside an installation must stay exactly as it was.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from astrid.services import service_declaration

REPO_ROOT = Path(__file__).resolve().parents[1]


def _pack_host_argv(tmp_path: Path, python: Path) -> list[str]:
    declaration = service_declaration(
        source_checkout=REPO_ROOT, data_root=tmp_path / "data", python=str(python), bun=str(tmp_path / "bun")
    )
    return declaration["services"][0]["argv"]


def test_an_interpreter_that_imports_the_product_keeps_the_plain_module_form(tmp_path, monkeypatch):
    """An installation (editable included) answers for itself; its declaration does not change."""
    monkeypatch.setattr("astrid.services._declared_interpreter_imports_product", lambda _python: True)

    argv = _pack_host_argv(tmp_path, tmp_path / "installed environment" / "bin" / "python")

    assert argv[1:4] == ["-X", "utf8", "-m"]
    assert argv[4] == "astrid.core.execution.generic_host"


def test_a_bare_interpreter_starts_the_host_from_the_declared_roots(tmp_path, monkeypatch):
    """With nothing installed, the declaration alone must make the host importable."""
    checkout = tmp_path / "stub checkout"
    module = checkout / "astrid" / "core" / "execution" / "generic_host.py"
    module.parent.mkdir(parents=True)
    for package in ("astrid", "astrid/core", "astrid/core/execution"):
        (checkout / package / "__init__.py").write_text("", encoding="utf-8")
    marker = tmp_path / "started.json"
    module.write_text(
        "import json, sys\n"
        "json.dump({'name': __name__}, open(sys.argv[1], 'w'))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("astrid.services._imported_root", lambda _name: checkout)

    argv = _pack_host_argv(tmp_path, tmp_path / "bare environment" / "bin" / "python")

    assert argv[1:3] == ["-X", "utf8"] and argv[3] == "-c"
    assert json.loads(argv[5]) == [str(checkout)]

    # The declared command, run with no PYTHONPATH at all, must find the host at the
    # roots it carries and run it as __main__, the way `-m` would have.
    started = subprocess.run(
        [sys.executable, *argv[1:6], str(marker)],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        capture_output=True, text=True, check=False, timeout=60,
    )

    assert started.returncode == 0, started.stderr
    assert json.loads(marker.read_text(encoding="utf-8")) == {"name": "__main__"}
