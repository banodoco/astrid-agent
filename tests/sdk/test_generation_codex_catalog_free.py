"""The public Codex image entry admits without a catalog model.

Codex drives its own ``image_generation`` tool, so no catalog ``(model, mode)``
cell selects anything. ``generate.image(execution="codex")`` must therefore admit
without a model, and a catalog model supplied for caller compatibility must still
reach the executor, which warns and keeps it out of every receipt.
"""

from __future__ import annotations

import json

import pytest

from astrid.sdk.generation import CapabilityValidationError, GenerationFacade


def _capture_invocations(monkeypatch):
    """Record the executor invocation the facade builds, without running it."""
    seen = []

    def fake_invoke(self, capability, **kwargs):
        seen.append({"capability": capability, "inputs": dict(kwargs["inputs"])})
        return {"ok": True}

    monkeypatch.setattr(GenerationFacade, "_invoke", fake_invoke)
    return seen


@pytest.mark.parametrize(
    "request_inputs",
    [
        {"mode": "t2i", "prompt": "a boat"},
        {"prompt": "a boat"},
        {"mode": "i2i", "prompt": "a boat", "image_ref": "sha256:" + "a" * 64},
    ],
)
def test_codex_image_entry_admits_without_a_catalog_model(monkeypatch, request_inputs):
    seen = _capture_invocations(monkeypatch)

    GenerationFacade().image(execution="codex", project="demo", wait=False, **request_inputs)

    assert len(seen) == 1
    assert seen[0]["capability"] == "generation.generate_image"
    assert "model" not in seen[0]["inputs"]
    assert seen[0]["inputs"]["execution"] == "codex"
    assert seen[0]["inputs"]["prompt"] == "a boat"


def test_codex_image_entry_routes_to_the_codex_profile_without_a_model(monkeypatch):
    import astrid.sdk as sdk

    routed = []
    real_get_capability = sdk.get_capability

    def spy(capability_id, **kwargs):
        routed.append(capability_id)
        return real_get_capability(capability_id, **kwargs)

    monkeypatch.setattr(sdk, "get_capability", spy)

    result = GenerationFacade().image(
        mode="t2i", execution="codex", prompt="a boat", project="demo", dry_run=True,
    )

    assert result.ok is True
    assert "generation.generate_image_codex" in routed


def test_codex_image_entry_forwards_a_catalog_model_for_the_executor_to_ignore(monkeypatch):
    seen = _capture_invocations(monkeypatch)

    GenerationFacade().image(
        model="flux-dev", mode="t2i", execution="codex", prompt="a boat",
        project="demo", wait=False,
    )

    assert seen[0]["inputs"]["model"] == "flux-dev"
    assert seen[0]["inputs"]["execution"] == "codex"


def test_non_codex_image_entry_still_requires_a_model():
    with pytest.raises(CapabilityValidationError, match="model is required"):
        GenerationFacade().image(
            mode="t2i", execution="cloud", prompt="a boat", project="demo", dry_run=True,
        )


def test_codex_image_entry_refuses_a_recipe_without_a_catalog_model():
    with pytest.raises(CapabilityValidationError, match="shot_generation_recipe"):
        GenerationFacade().image(
            mode="t2i", execution="codex", prompt="a boat", project="demo", dry_run=True,
            shot_generation_recipe={
                "schema": "astrid.shot-generation-recipe/v1",
                "project_id": "demo",
                "shot_id": "shot-1",
                "target_role": "primary_visual",
                "prompt_binding": {
                    "id": "binding-1", "head": 0, "media_id": "media-1",
                    "content_sha256": "0" * 64,
                },
                "generator": {
                    "capability_id": "generation.generate_image",
                    "model": "flux-dev", "mode": "t2i", "backend": "codex",
                    "settings": {},
                },
                "inputs": [],
            },
        )

def test_codex_image_entry_admits_with_the_cli_default_placement(monkeypatch):
    """The CLI always sends ``--placement auto``; a catalog-free Codex request must still admit."""
    seen = _capture_invocations(monkeypatch)

    GenerationFacade().image(
        execution="codex", placement="auto", mode="t2i", prompt="a boat",
        project="demo", wait=False,
    )

    assert len(seen) == 1
    assert seen[0]["capability"] == "generation.generate_image"
    assert "model" not in seen[0]["inputs"]
    assert seen[0]["inputs"]["execution"] == "codex"


def test_cli_generate_image_codex_admits_with_the_default_placement(capsys):
    """``astrid generate image --execution codex`` (default ``--placement auto``) is not refused."""
    from astrid.core.generation import cli

    code = cli.main([
        "image", "a boat", "--execution", "codex", "--mode", "t2i",
        "--project", "demo", "--dry-run", "--json",
    ])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["ok"] is True
    assert "input_rejected" not in json.dumps(payload)
