"""Every param_map-consuming catalog route declares its own ``param_map``.

Plan 55 ``LS-19`` removed the mode-wide ``DEFAULT_PARAM_MAP`` fallback that
:class:`~astrid.core.generation.backends.vibecomfy.VibeComfyBackend` and
:class:`~astrid.core.generation.backends.fal.FalBackend` used when a route's
``BackendSpec.param_map`` was empty.  ``models.yaml`` is now the single source
of the canonical→backend translation, so this test fails if any ``local``,
``cloud`` or ``wavespeed`` route is left without one.

Codex backends never read ``param_map`` (SD-002) and the openai backend
resolves its inputs directly (``astrid/core/generation/backends/openai.py``),
so neither consumes a ``param_map`` and both are exempt.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from astrid.core.model_catalog.registry import _load_yaml

_MODELS_YAML = (
    Path(__file__).resolve().parents[3]
    / "astrid" / "core" / "model_catalog" / "models.yaml"
)
_CATALOG = _load_yaml(_MODELS_YAML)

#: Backend ids whose adapters resolve a canonical→backend ``param_map``.
_PARAM_MAP_BACKENDS = ("local", "cloud", "wavespeed")

#: The three routes named in astrid-agent#610 whose per-entry manifest map won
#: over the (now removed) adapter default.  Pinned so a payload cannot change
#: silently: these are the entries the parity test failed on.
_PARAM_MAP_ROUTES: dict[tuple[str, str, str], dict[str, str]] = {
    ("qwen-image-2.1-turbo-edit", "edit", "local"): {
        "prompt": "prompt",
        "negative_prompt": "negative_prompt",
        "seed": "seed",
        "count": "count",
        "image_ref": "image",
    },
    ("z-image", "i2i", "local"): {
        "prompt": "prompt",
        "seed": "seed",
        "image_ref": "image",
        "size": "size",
        "strength": "strength",
        "guidance_scale": "guidance",
        "steps": "steps",
    },
    ("hunyuan-foley-local", "sfx", "local"): {
        "video_ref": "video_ref",
        "prompt": "prompt",
        "seed": "seed",
    },
}


def _route_specs() -> dict[tuple[str, str, str], tuple[dict, dict]]:
    """Map ``(model_id, mode, backend_id)`` to ``(mode_spec, backend_spec)``."""
    out: dict[tuple[str, str, str], tuple[dict, dict]] = {}
    for model in _CATALOG.get("models", []):
        for mode, mode_spec in (model.get("modes") or {}).items():
            for backend_id, backend_spec in (mode_spec.get("backends") or {}).items():
                out[(model["id"], mode, backend_id)] = (mode_spec, backend_spec or {})
    return out


_SPECS = _route_specs()
_DECLARED_KEYS = sorted(key for key in _SPECS if key[2] in _PARAM_MAP_BACKENDS)


@pytest.mark.parametrize("model_id,mode,backend_id", _DECLARED_KEYS, ids=lambda value: value)
def test_every_param_map_route_declares_a_map(
    model_id: str, mode: str, backend_id: str
) -> None:
    """A route with no ``param_map`` would silently map nothing now."""
    mode_spec, backend_spec = _SPECS[(model_id, mode, backend_id)]
    param_map = backend_spec.get("param_map") or {}
    assert param_map, (
        f"[{model_id}/{mode}/{backend_id}] declares no param_map; the adapter "
        f"DEFAULT_PARAM_MAP fallback was removed (Plan 55 LS-19)"
    )

    supports = set(mode_spec.get("supports") or [])
    stray = sorted(set(param_map) - supports)
    assert not stray, (
        f"[{model_id}/{mode}/{backend_id}] param_map keys not in supports: {stray}"
    )

    empty = sorted(key for key, value in param_map.items()
                   if not (isinstance(value, str) and value.strip()))
    assert not empty, (
        f"[{model_id}/{mode}/{backend_id}] param_map values must be non-empty: {empty}"
    )


def test_610_entries_declare_their_source_of_truth_map() -> None:
    """The three astrid-agent#610 entries keep their exact declared map."""
    declared = {key: (_SPECS[key][1].get("param_map") or {}) for key in _SPECS}
    for key, expected in _PARAM_MAP_ROUTES.items():
        assert declared.get(key) == expected, (
            f"[{key[0]}/{key[1]}/{key[2]}] param_map changed: "
            f"{declared.get(key)!r} != {expected!r}"
        )
