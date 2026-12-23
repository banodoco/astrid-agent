"""A successful local generation's measured duration survives receipt rehydration.

The local VibeComfy backend measures wall-clock duration around its run and
the executor records that measurement in the generation manifest
(``duration_ms``). When a settled Runtime result carries only the manifest,
the SDK rehydrates the receipt as ``GenerationResult.from_dict({"manifest":
...})`` (see ``astrid.sdk.results._reconstruct_generation_result``); the
measured duration must survive that rehydration instead of defaulting to 0.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from astrid.core.generation.backends.base import GenerationResult
from astrid.core.generation.backends.vibecomfy import VibeComfyBackend
from astrid.packs.generation.shared._common import build_generation_manifest

MEASURED_MS = 2500


def _entry():
    return SimpleNamespace(
        id="test-model",
        modality="image",
        modes={
            "t2i": SimpleNamespace(
                supports=["prompt", "seed"],
                backends={"local": SimpleNamespace(template="image/test")},
            )
        },
    )


def test_local_backend_measured_duration_survives_manifest_rehydration(
    tmp_path, monkeypatch
):
    source = tmp_path / "source.png"
    source.write_bytes(b"fake-png-bytes")
    fake_run_result = SimpleNamespace(outputs=[str(source)])

    backend = VibeComfyBackend()
    monkeypatch.setattr(
        backend,
        "prepare_catalog_workflow",
        lambda entry, mode, params, resolve_target=False: (object(), None, None),
    )
    monkeypatch.setattr(
        backend,
        "_run_workflow",
        lambda workflow, schema_provider=None: fake_run_result,
    )
    ticks = iter([100.0, 100.0 + MEASURED_MS / 1000])
    monkeypatch.setattr(
        "astrid.core.generation.backends.vibecomfy.time.monotonic",
        lambda: next(ticks),
    )

    result = backend.generate(
        _entry(), "t2i", {"prompt": "a boat", "seed": 7}, tmp_path / "out"
    )
    assert result.duration_ms == MEASURED_MS

    # The executor's receipt construction: the measured duration is recorded
    # in the generation manifest.
    manifest = build_generation_manifest(
        kind="generation.generate_image",
        inputs={"model": "test-model", "mode": "t2i", "prompt": "a boat"},
        outputs=[
            {
                "path": "out/source.png",
                "name": "generated_images",
                "ordinal": 0,
                "role": "result",
                "is_primary": True,
                "content_hash": "sha256:" + "0" * 64,
                "bytes": len(b"fake-png-bytes"),
            }
        ],
        created=datetime.now(timezone.utc).isoformat(),
        warnings=[],
        modality="image",
        model="test-model",
        mode_used="t2i",
        model_actual=result.model_actual,
        execution="local",
        request={"prompt": "a boat", "seed": 7},
        seed=result.seed_used,
        duration_ms=result.duration_ms,
    )
    assert manifest["duration_ms"] == MEASURED_MS

    # Receipt rehydration from the settled payload shape that carries only
    # the manifest must not drop the measured duration back to 0.
    receipt = GenerationResult.from_dict({"manifest": manifest})
    assert receipt.duration_ms == MEASURED_MS
