"""Focused validation for the pack-owned ``target`` / ``operator`` extension keys (Plan 149 MOD-8).

A pack declares targets and operators in ``pack.yaml`` under
``extensions.target.targets`` and ``extensions.operator.operators``. The manifest
surface is normalised through the SDK descriptors
(:class:`astrid.sdk.signals.TargetDescriptor` /
:class:`astrid.sdk.signals.OperatorDeclaration`), so a pack-namespaced target
reaches agent discovery (``astrid.sdk.discover``) with no core target kind, no
closed kind list, and no new core adapter, while an unknown extension key or an
ill-formed descriptor is still refused by name.

CPU only: no host, no engine, no network, no rendering.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from astrid.core.pack import PackValidationError, load_pack_manifest
from astrid.core.pack.permissions import (
    _normalize_operator_extensions,
    _normalize_target_extensions,
)
from astrid.sdk import discover


def _write_pack(root: Path, extensions: dict) -> Path:
    pack_root = root / "acme"
    pack_root.mkdir()
    (pack_root / "pack.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 3,
                "id": "acme",
                "name": "Acme",
                "version": "1.0.0",
                "pack_api": "2.0",
                "documentation": {"kind": "none", "reason": "Fixture pack."},
                "extensions": extensions,
            }
        ),
        encoding="utf-8",
    )
    return pack_root / "pack.yaml"


def test_normalizes_target_and_operator_beside_their_siblings() -> None:
    normalized = _normalize_target_extensions(
        {
            "targets": [
                {
                    "target": "acme.dial@1",
                    "sampling": {"cells": "group", "reduction": "mean"},
                    "lowering": {"preset": "scalar_per_group"},
                }
            ]
        },
        path="pack.extensions.target",
    )
    assert normalized == {
        "targets": [
            {
                "target": "acme.dial@1",
                "sampling": {
                    "stage": "project",
                    "axis": "frame",
                    "origin": "clip_start",
                    "cells": "group",
                    "reduction": "mean",
                    "interpolation": "hold",
                    "event_assignment": "floor",
                    "precision": "f32",
                    "held": "repeat_value_no_refire",
                    "kept": "keep_event_ids",
                    "padded": "pad_with_last_value",
                    "outside": "clamp",
                },
                "lowering": {"preset": "scalar_per_group"},
            }
        ]
    }

    assert _normalize_operator_extensions(
        {"operators": [{"name": "acme.envelope", "version": "2", "inputs": ["primary"]}]},
        path="pack.extensions.operator",
    ) == {
        "operators": [
            {"name": "acme.envelope", "version": "2", "inputs": ["primary"]},
        ]
    }


@pytest.mark.parametrize(
    ("extensions", "error_path"),
    [
        ({"unknown": {}}, "pack.extensions has unknown field"),
        ({"target": {"bogus": []}}, "pack.extensions.target has unknown field"),
        ({"operator": {"bogus": []}}, "pack.extensions.operator has unknown field"),
        (
            {"target": {"targets": [{"target": "acme.dial@1", "sampling": {"cells": "g"}, "extra": 1}]}},
            r"pack\.extensions\.target\.targets\[0\].*unknown field",
        ),
        (
            {"target": {"targets": [{"target": "foo", "sampling": {"cells": "g"}}]}},
            r"pack\.extensions\.target\.targets\[0\].*namespaced, versioned reference",
        ),
        (
            {"target": {"targets": [{"target": "acme.dial@1"}]}},
            r"pack\.extensions\.target\.targets\[0\].*missing required field",
        ),
        (
            {"target": {"targets": [{"target": "acme.dial@1", "sampling": {"cells": "g", "reduction": "sum"}}]}},
            r"pack\.extensions\.target\.targets\[0\].*reduction",
        ),
        (
            {"operator": {"operators": [{"name": "acme.op", "io": True}]}},
            r"pack\.extensions\.operator\.operators\[0\].*declares I/O",
        ),
        (
            {"operator": {"operators": [{"name": "acme.op", "randomness": "yes"}]}},
            r"pack\.extensions\.operator\.operators\[0\].*undeclared randomness",
        ),
    ],
)
def test_loader_keeps_target_and_operator_validation(
    tmp_path: Path, extensions: dict, error_path: str
) -> None:
    manifest = _write_pack(tmp_path, extensions)
    with pytest.raises(PackValidationError, match=error_path):
        load_pack_manifest(manifest)


def test_pack_declared_namespaced_target_reaches_agent_discovery(tmp_path: Path) -> None:
    _write_pack(
        tmp_path,
        {
            "target": {
                "targets": [
                    {
                        "target": "acme.dial@1",
                        "sampling": {"cells": "group", "reduction": "peak"},
                        "lowering": {"preset": "scalar_per_group"},
                    }
                ]
            },
            "operator": {
                "operators": [
                    {"name": "acme.envelope", "version": "2", "inputs": ["primary", "sidechain"]}
                ]
            },
        },
    )

    result = discover(project_root=str(tmp_path / "project"), extra_pack_roots=(str(tmp_path),))

    targets = [dict(record) for record in result.targets if record["pack_id"] == "acme"]
    assert targets == [
        {
            "pack_id": "acme",
            "target": "acme.dial@1",
            "sampling": {
                "stage": "project",
                "axis": "frame",
                "origin": "clip_start",
                "cells": "group",
                "reduction": "peak",
                "interpolation": "hold",
                "event_assignment": "floor",
                "precision": "f32",
                "held": "repeat_value_no_refire",
                "kept": "keep_event_ids",
                "padded": "pad_with_last_value",
                "outside": "clamp",
            },
            "lowering": {"preset": "scalar_per_group"},
        }
    ]

    operators = [dict(record) for record in result.operators if record["pack_id"] == "acme"]
    assert operators == [
        {"pack_id": "acme", "name": "acme.envelope", "version": "2", "inputs": ["primary", "sidechain"]}
    ]

    # The same descriptors are part of the JSON-safe discovery payload.
    payload = result.to_dict()
    assert payload["targets"][0]["pack_id"] == "acme"
    assert payload["operators"][0]["pack_id"] == "acme"
