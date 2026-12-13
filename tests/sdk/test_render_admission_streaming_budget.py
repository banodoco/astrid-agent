from __future__ import annotations

from types import SimpleNamespace

import pytest

from astrid.sdk import invocation
import astrid.core.rendering.storage as storage_module
from astrid.core.rendering.storage import estimate_managed_render_storage
from astrid.sdk.exceptions import CapabilityPreconditionError


def _timeline() -> dict:
    return {
        "tracks": [
            {"id": "video", "kind": "visual", "label": "Video"},
            {"id": "audio", "kind": "audio", "label": "Audio"},
        ],
        "clips": [
            {"id": "picture", "track": "video", "at": 0, "hold": 75},
            {"id": "sound", "track": "audio", "at": 0, "hold": 75},
        ],
        "theme_overrides": {
            "visual": {"canvas": {"width": 1920, "height": 1080, "fps": 30}}
        },
    }


def _free(monkeypatch, free_bytes: int) -> None:
    monkeypatch.setattr(
        invocation.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(total=free_bytes, used=0, free=free_bytes),
    )


def test_streamed_render_admission_charges_streamed_estimate_not_disk_frames(monkeypatch) -> None:
    budget = 8 * 1024**3
    monkeypatch.setenv("ASTRID_REMOTION_STREAM_MEMORY_BUDGET_BYTES", str(budget))
    timeline = _timeline()
    registry = {"assets": {}}
    streamed = estimate_managed_render_storage(
        timeline=timeline, registry=registry, object_sizes={},
        streaming_memory_budget_bytes=budget,
    )
    disk = estimate_managed_render_storage(
        timeline=timeline, registry=registry, object_sizes={},
    )
    # The disk-fallback frame sequence alone is the reported ~1.17 GB charge.
    assert disk["frame_sequence_bytes"] > 1_000_000_000
    assert streamed["streams_frames"] is True
    assert streamed["estimated_total_bytes"] < disk["estimated_total_bytes"] - 1_000_000_000

    capability = SimpleNamespace(
        id="rendering.render",
        capability_type="executor",
        native_kind="built_in",
        inputs=(),
        definition={"id": "rendering.render", "metadata": {}},
    )
    executor_definition = SimpleNamespace(to_dict=lambda: {"id": "rendering.render"})
    fake_sdk = SimpleNamespace(
        _load_registries=lambda **_: ({"rendering.render": executor_definition}, None, None),
        get_capability=lambda *_, **__: capability,
    )
    monkeypatch.setattr(invocation, "_sdk_module", lambda: fake_sdk)

    snapshot = {
        "timeline_id": "timeline-1",
        "project_id": "project-1",
        "config_version": 2,
        "config": timeline,
        "registry": registry,
    }
    prepared = {
        "timeline_ref": "timeline-1",
        "timeline_snapshot": snapshot,
        "timeline_authority": {"timeline_id": "timeline-1", "config_version": 2},
    }
    monkeypatch.setattr(
        invocation,
        "_prepare_managed_render_inputs",
        lambda inputs, **_: (prepared, {"timeline_id": "timeline-1"}),
    )
    monkeypatch.setattr(storage_module, "used_effect_asset_sizes", lambda *_: {})

    captured: dict[str, object] = {}

    def fake_kernel(capability, **kwargs):
        captured.update(kwargs)
        return "run-1", "task-1", "attempt-1", None, {"ok": True}, True, None

    monkeypatch.setattr(invocation, "_kernel_invoke", fake_kernel)
    # Free space covers the streamed need but not the disk-frame sequence.
    _free(monkeypatch, streamed["estimated_total_bytes"] + 1)

    client = SimpleNamespace(
        media=SimpleNamespace(list=lambda *_args, **_kwargs: [[], None])
    )
    result = invocation.invoke(
        "rendering.render",
        kind="executor",
        project="project-1",
        inputs={"timeline_ref": "timeline-1"},
        client=client,
    )

    assert result.ok, result.error
    estimate = captured["admission_metadata"]["storage_estimate"]
    assert estimate["streams_frames"] is True
    assert estimate["frame_scratch_mode"] == "streaming"
    assert estimate["estimated_total_bytes"] == streamed["estimated_total_bytes"]
    assert captured["storage_estimate"] == {
        "scratch_bytes": streamed["estimated_scratch_bytes"],
        "output_bytes": streamed["estimated_output_bytes"],
    }
    assert (
        captured["storage_estimate"]["scratch_bytes"]
        + captured["storage_estimate"]["output_bytes"]
        < 600_000_000
    )


def test_too_large_streamed_render_is_still_refused_with_byte_breakdown(monkeypatch) -> None:
    estimate = estimate_managed_render_storage(
        timeline=_timeline(), registry={"assets": {}}, object_sizes={},
        streaming_memory_budget_bytes=8 * 1024**3,
    )
    _free(monkeypatch, estimate["estimated_total_bytes"] - 1)

    with pytest.raises(CapabilityPreconditionError) as failure:
        invocation._assert_render_disk_preflight(estimate, volume="/scratch")

    message = str(failure.value)
    breakdown = {
        key: estimate[key]
        for key in (
            "estimated_scratch_bytes",
            "estimated_output_bytes",
            "estimated_total_bytes",
            "managed_input_bytes",
            "effect_asset_bytes",
            "snapshot_bytes",
            "audio_pcm_working_bytes",
            "inline_audio_mix_working_bytes",
            "frame_sequence_bytes",
            "operational_guard_bytes",
            "remotion_runtime_workspace_bytes",
        )
        if key in estimate
    }
    for key, value in breakdown.items():
        assert f"{key}={value}" in message
    details = getattr(failure.value, "details", {}) or {}
    detail_breakdown = details.get("breakdown") or details.get("storage_estimate_breakdown") or details
    for key, value in breakdown.items():
        assert detail_breakdown[key] == value
    assert details.get("required_bytes") == (
        estimate["estimated_scratch_bytes"] + estimate["estimated_output_bytes"]
    )
    assert details.get("free_bytes") == estimate["estimated_total_bytes"] - 1
