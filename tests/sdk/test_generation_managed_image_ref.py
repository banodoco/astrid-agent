"""Codex generation imports local image references into managed project media."""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.sdk.generation import CapabilityValidationError, GenerationFacade


def test_codex_image_ref_imports_local_file_idempotently(tmp_path: Path, monkeypatch) -> None:
    image = tmp_path / "reference.png"
    image.write_bytes(b"reference image bytes")
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    imports = []
    invocations = []

    def import_file(*, project, path, idempotency_key):
        imports.append((project, path, idempotency_key))
        return SimpleNamespace(ok=True, data={"object_id": "sha256:" + digest,
                                              "filename": path.name})

    client = SimpleNamespace(media=SimpleNamespace(import_file=import_file))
    monkeypatch.setattr(GenerationFacade, "_invoke", lambda self, capability, **kwargs:
                        invocations.append(kwargs) or {"ok": True})
    facade = GenerationFacade()

    for _ in range(2):
        facade.image(model="flux-dev", mode="i2i", execution="codex", prompt="a boat",
                     image_ref=str(image), client=client, project="demo", wait=False)

    assert imports == [
        ("demo", image.resolve(), "generation-image-ref-" + digest),
        ("demo", image.resolve(), "generation-image-ref-" + digest),
    ]
    assert all(call["project"] == "demo" for call in invocations)
    assert all(call["inputs"]["image_ref"]["object_id"] == "sha256:" + digest
               for call in invocations)


def test_codex_image_ref_digest_passes_through_without_import(tmp_path: Path, monkeypatch) -> None:
    invocations = []
    monkeypatch.setattr(GenerationFacade, "_invoke", lambda self, capability, **kwargs:
                        invocations.append(kwargs) or {"ok": True})
    client = SimpleNamespace(media=SimpleNamespace(
        import_file=lambda **kwargs: pytest.fail("digest should not be imported")))
    digest = "sha256:" + "a" * 64

    GenerationFacade().image(model="flux-dev", mode="i2i", execution="codex", prompt="a boat",
                             image_ref=digest, client=client, project="demo", wait=False)

    assert invocations[0]["inputs"]["image_ref"] == digest


def test_codex_image_ref_dry_run_reports_managed_digest_requirement(tmp_path: Path) -> None:
    image = tmp_path / "reference.png"
    image.write_bytes(b"reference image bytes")

    with pytest.raises(CapabilityValidationError,
                       match="caller-local paths are not available to executor workers"):
        GenerationFacade().image(model="flux-dev", mode="i2i", execution="codex", prompt="a boat",
                                 image_ref=str(image), dry_run=True)
