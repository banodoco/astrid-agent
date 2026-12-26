"""R324.1 pin-regression guard: the measured installed core hivemind is a builtin launch root.

Restores focused coverage for ``_RuntimeSourceCustody._measured_hivemind_root`` and its
``select()`` branch, dropped by the ``release/18/r18-qual-harm-fixes`` chain that the R324.1
pin bump (``dba4fb42`` -> ``359cb667``) pulled in. Provenance: banodoco/astrid-agent#991
@ ``6109684812``. The logic lives in ``measured_hivemind_custody`` beside ``generic_host``;
no assertion is weakened.
"""
from __future__ import annotations

import types
from pathlib import Path
from typing import Any

import pytest

from astrid.core.execution import measured_hivemind_custody
from astrid.core.execution.generic_host import HostError, _RuntimeSourceCustody


def _checkout() -> Path:
    return Path(measured_hivemind_custody.__file__).absolute().parents[3]


def _closure(digest: str) -> dict[str, Any]:
    return {
        "digest": digest,
        "components": [
            {"component": "core", "path": "astrid/core"},
            {"component": "runtime_protocol", "path": "runtime_protocol"},
            {"component": "astrid_runtime", "path": "astrid_runtime"},
        ],
    }


def _profile(checkout: Path, digest: str) -> dict[str, Any]:
    return {
        "execution_mode": "host_only_cpu",
        "host_launch": {
            "source_checkout": str(checkout),
            "pack_root": str(checkout / "astrid" / "packs"),
        },
        "host_protocol": {"source_closure_digest": digest},
    }


def test_measured_hivemind_root_for_host_only_checkout(monkeypatch):
    checkout = _checkout()
    closure = _closure("deadbeef" * 8)
    monkeypatch.setattr(measured_hivemind_custody, "source_checkout_closure", lambda _path: closure)
    assert _RuntimeSourceCustody._measured_hivemind_root(_profile(checkout, closure["digest"])) == (
        checkout / "astrid" / "core" / "hivemind")


def test_measured_hivemind_root_refuses_non_host_only_and_stale_closure(monkeypatch):
    checkout = _checkout()
    closure = _closure("deadbeef" * 8)
    monkeypatch.setattr(measured_hivemind_custody, "source_checkout_closure", lambda _path: closure)
    editable = _profile(checkout, closure["digest"])
    editable["execution_mode"] = "editable"
    assert _RuntimeSourceCustody._measured_hivemind_root(editable) is None
    assert _RuntimeSourceCustody._measured_hivemind_root(_profile(checkout, "0" * 64)) is None


def test_select_accepts_measured_hivemind_executor_and_refuses_others(monkeypatch):
    checkout = _checkout()
    hivemind = checkout / "astrid" / "core" / "hivemind"
    custody = object.__new__(_RuntimeSourceCustody)
    custody._launch_roots = [None]
    custody._builtin_hivemind_root = hivemind
    monkeypatch.setattr(custody, "verify", lambda **kwargs: None)
    monkeypatch.setattr(custody, "source_for", lambda path: None)

    def record(capability_id: str):
        return types.SimpleNamespace(
            source_root=hivemind, manifest_path=hivemind / "pack.yaml", id=capability_id)

    assert custody.select(record("hivemind.echo"), capability_kind="executor") is None
    with pytest.raises(HostError, match="external source has no Runtime owner grant"):
        custody.select(record("other.echo"), capability_kind="executor")
