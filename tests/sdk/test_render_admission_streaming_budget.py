from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import astrid.core.rendering.storage as storage_module
from astrid.core.rendering.storage import estimate_managed_render_storage
from astrid.sdk import invocation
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


def _element_timeline() -> dict:
    return {
        "tracks": [
            {"id": "titles", "kind": "visual", "label": "Titles"},
            {"id": "video", "kind": "visual", "label": "Video"},
            {"id": "music", "kind": "audio", "label": "Music"},
        ],
        "clips": [
            {"id": "base", "track": "video", "clipType": "media", "asset": "base",
             "at": 0, "from": 0, "to": 6, "volume": 0},
            {"id": "a", "track": "titles", "clipType": "chapter-card", "at": 1, "hold": 1,
             "params": {"titleLines": ["Hello"]}},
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
    assert "frame_scratch_mode=streaming" in message
    assert "storage_estimate_breakdown" not in details
    assert "estimated_total_bytes" not in details


def test_ffmpeg_element_pass_render_is_charged_the_full_frame_sequence(monkeypatch) -> None:
    monkeypatch.setenv("ASTRID_REMOTION_STREAM_MEMORY_BUDGET_BYTES", str(8 * 1024**3))
    timeline = _element_timeline()
    registry = {"assets": {}}
    disk = estimate_managed_render_storage(
        timeline=timeline, registry=registry, object_sizes={},
    )
    assert disk["streams_frames"] is False
    assert disk["frame_sequence_bytes"] > 0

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
    _free(monkeypatch, disk["estimated_total_bytes"] + 1)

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
    assert estimate["streams_frames"] is False
    assert estimate["frame_scratch_mode"] == "disk_fallback"
    assert estimate["streaming_memory_budget_bytes"] == 0
    assert estimate["estimated_total_bytes"] == disk["estimated_total_bytes"]


def test_explicit_smaller_profile_threshold_uses_capture_canvas() -> None:
    from dataclasses import replace

    from astrid.core.rendering.profile import resolve_render_profile

    timeline = _timeline()
    small = replace(
        resolve_render_profile(timeline, {"assets": {}}), width=640, height=360
    )
    profile_threshold = 640 * 360 * 1000 + 2 * 1024**3
    canvas_threshold = 1920 * 1080 * 1000 + 2 * 1024**3
    budget = (profile_threshold + canvas_threshold) // 2
    assert profile_threshold < budget < canvas_threshold

    estimate = estimate_managed_render_storage(
        timeline=timeline, registry={"assets": {}}, object_sizes={},
        requested_profile=small, streaming_memory_budget_bytes=budget,
    )
    assert estimate["streaming_memory_required_bytes"] == canvas_threshold
    assert estimate["streams_frames"] is False
    assert estimate["frame_scratch_mode"] == "disk_fallback"

    # An implicit review render still streams on the scaled size.
    review = estimate_managed_render_storage(
        timeline=timeline, registry={"assets": {}}, object_sizes={},
        review_render=True, streaming_memory_budget_bytes=budget,
    )
    assert review["streaming_memory_required_bytes"] == profile_threshold
    assert review["streams_frames"] is True


def _admit_render(monkeypatch, timeline: dict, *, inputs: dict | None = None) -> dict:
    """Run managed render admission and return the kernel request it built."""

    registry = {"assets": {}}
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

    def prepare(inputs, **_):
        return (
            {
                **dict(inputs or {}),
                "timeline_snapshot": snapshot,
                "timeline_authority": {"timeline_id": "timeline-1", "config_version": 2},
            },
            {"timeline_id": "timeline-1"},
        )

    monkeypatch.setattr(invocation, "_prepare_managed_render_inputs", prepare)
    monkeypatch.setattr(storage_module, "used_effect_asset_sizes", lambda *_: {})
    captured: dict = {}

    def fake_kernel(capability, **kwargs):
        captured.update(kwargs)
        return "run-1", "task-1", "attempt-1", None, {"ok": True}, True, None

    monkeypatch.setattr(invocation, "_kernel_invoke", fake_kernel)
    _free(monkeypatch, 1 << 50)
    client = SimpleNamespace(media=SimpleNamespace(list=lambda *_a, **_k: [[], None]))
    result = invocation.invoke(
        "rendering.render",
        kind="executor",
        project="project-1",
        inputs={"timeline_ref": "timeline-1", **(inputs or {})},
        client=client,
    )
    assert result.ok, result.error
    return captured


def _renderer_stream_env(monkeypatch, tmp_path, backend_config: dict) -> dict:
    """Drive the Remotion protocol render to its child command; return its env."""

    import json

    from astrid.core.rendering.contracts import (
        SCHEMA_VERSION,
        RenderProfile,
        RenderRequest,
        SupportReport,
    )
    from astrid.packs.rendering.rendering.renderers.remotion import run as remotion

    profile = RenderProfile(
        width=320, height=180, fps_rational=(30, 1), time_base=(1, 90000),
        video_codec="h264", pixel_format="yuv420p",
    )
    timeline_path = tmp_path / "timeline.json"
    timeline_path.write_text(json.dumps({
        "theme": "banodoco-default",
        "tracks": [{"id": "v", "kind": "visual", "label": "Visual"}],
        "clips": [{"id": "sprite", "clipType": "am-sprite", "at": 0, "hold": 2,
                   "track": "v", "params": {}}],
    }))
    assets_path = tmp_path / "assets.json"
    assets_path.write_text('{"assets":{}}')
    project = tmp_path / "project"
    project.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = {key: dict(value) for key, value in backend_config.items()}
    config.setdefault(remotion.BACKEND_ID, {})["project_dir"] = str(project)
    request = RenderRequest(
        SCHEMA_VERSION, str(timeline_path), "out.mp4",
        assets_registry_path=str(assets_path), backend_config=config,
    )
    runtime = SimpleNamespace(
        node_executable=Path("/qualified/node"),
        remotion_cli=Path("/qualified/remotion-cli.js"),
        node_version="v20.19.4",
    )
    monkeypatch.setattr(remotion, "support", lambda *a, **k: SupportReport(
        schema_version=SCHEMA_VERSION, supported=True, reasons=[], features={},
        alternatives=[], backend=remotion.BACKEND_ID, backend_version=remotion.BACKEND_VERSION))
    monkeypatch.setattr(remotion, "_canonical_profile", lambda *a: profile)
    monkeypatch.setattr(remotion, "_validate_project_dir", lambda *a: runtime)
    monkeypatch.setattr(remotion, "_regenerate_element_registries", lambda *a: None)
    monkeypatch.setattr(remotion, "_validate_renderer_effect_registry", lambda *a: None)
    monkeypatch.setattr(remotion, "_effective_registry_state", lambda *a: {"hash": "registry"})
    monkeypatch.setattr(remotion, "_resolved_theme_for_render", lambda *a: {
        "id": "banodoco-default",
        "visual": {"canvas": {"width": 320, "height": 180, "fps": 30}}})
    monkeypatch.setattr(remotion, "_stage_effect_assets_for_timeline", lambda *a, **k: {
        "root": None, "effects": [], "animations": [], "transitions": []})
    monkeypatch.setattr(remotion, "_available_remotion_port", lambda: 32101)
    monkeypatch.delenv("ASTRID_PROGRESS_PATH", raising=False)
    # Skip only the process-wide lock; the real locked command assembly runs.
    monkeypatch.setattr(
        remotion, "_execute_remotion",
        lambda *args, **kwargs: remotion._execute_remotion_locked(*args, **kwargs),
    )

    class StopBeforeNativeAllocation(Exception):
        pass

    seen: dict = {}

    def command(argv, **kwargs):
        seen.update(kwargs["env"])
        raise StopBeforeNativeAllocation()

    monkeypatch.setattr(remotion.subprocess, "run", command)
    with pytest.raises(StopBeforeNativeAllocation):
        remotion._protocol_render(request, workspace=workspace)
    return seen


@pytest.mark.parametrize(
    ("admission_env", "renderer_env"),
    [(str(8 * 1024**3), "0"), ("0", str(8 * 1024**3)), (str(8 * 1024**3), str(9 * 1024**3))],
    ids=["host-without-budget", "client-without-budget", "different-budgets"],
)
def test_renderer_streams_only_with_the_admitted_budget_not_its_own_environment(
    monkeypatch, tmp_path, admission_env: str, renderer_env: str
) -> None:
    # Admission runs where the client runs and reads that environment.
    monkeypatch.setenv("ASTRID_REMOTION_STREAM_MEMORY_BUDGET_BYTES", admission_env)
    captured = _admit_render(monkeypatch, _timeline())
    estimate = captured["admission_metadata"]["storage_estimate"]
    admitted = estimate["streaming_memory_budget_bytes"]
    assert admitted == int(admission_env)

    # The pack host was declared with a different environment.
    monkeypatch.setenv("ASTRID_REMOTION_STREAM_MEMORY_BUDGET_BYTES", renderer_env)
    env = _renderer_stream_env(
        monkeypatch, tmp_path, dict(captured["inputs"].get("backend_config") or {})
    )

    renderer_streams = env.get("ASTRID_REMOTION_STREAM_FRAMES") == "1"
    assert renderer_streams is (admitted > 0)
    renderer_budget = int(env.get("ASTRID_REMOTION_STREAM_MEMORY_BUDGET_BYTES", "0"))
    assert renderer_budget == admitted
    # Admission charged the streamed estimate exactly when the renderer
    # received a budget large enough to stream this canvas.
    assert estimate["streams_frames"] is (
        renderer_streams and renderer_budget >= estimate["streaming_memory_required_bytes"]
    )


@pytest.mark.parametrize("as_json_text", [False, True], ids=["object", "json-text"])
def test_caller_backend_config_cannot_supply_its_own_streaming_budget(
    monkeypatch, as_json_text: bool
) -> None:
    import json

    monkeypatch.setenv("ASTRID_REMOTION_STREAM_MEMORY_BUDGET_BYTES", "0")
    smuggled = {"rendering.remotion": {"streaming_memory_budget_bytes": 8 * 1024**3}}
    captured = _admit_render(
        monkeypatch,
        _timeline(),
        inputs={"backend_config": json.dumps(smuggled) if as_json_text else smuggled},
    )
    assert captured["admission_metadata"]["storage_estimate"]["streams_frames"] is False
    remotion_config = (captured["inputs"].get("backend_config") or {}).get(
        "rendering.remotion", {}
    )
    assert remotion_config.get("streaming_memory_budget_bytes", 0) == 0


def test_alpha_timeline_routed_to_remotion_is_admitted_with_no_streaming_budget(
    monkeypatch,
) -> None:
    from astrid.core.rendering.routing import choose_renderer

    monkeypatch.setenv("ASTRID_REMOTION_STREAM_MEMORY_BUDGET_BYTES", str(8 * 1024**3))
    timeline = _timeline()
    timeline["metadata"] = {"astrid_layer": {"alpha": True, "z": 1}}
    assert choose_renderer(timeline, remotion_ok=True)[0] == "rendering.remotion"

    captured = _admit_render(monkeypatch, timeline)

    estimate = captured["admission_metadata"]["storage_estimate"]
    assert estimate["streaming_memory_budget_bytes"] == 0
    assert estimate["streams_frames"] is False
    assert estimate["frame_scratch_mode"] == "disk_fallback"
    remotion_config = (captured["inputs"].get("backend_config") or {}).get(
        "rendering.remotion", {}
    )
    assert remotion_config.get("streaming_memory_budget_bytes", 0) == 0


def _admit_file_mode_render(monkeypatch, inputs: dict) -> dict:
    """Run file-mode render invocation (no managed authority) to the kernel."""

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
    monkeypatch.setattr(
        invocation,
        "_prepare_managed_render_inputs",
        lambda inputs, **_: (dict(inputs or {}), None),
    )
    captured: dict = {}

    def fake_kernel(capability, **kwargs):
        captured.update(kwargs)
        return "run-1", "task-1", "attempt-1", None, {"ok": True}, True, None

    monkeypatch.setattr(invocation, "_kernel_invoke", fake_kernel)
    result = invocation.invoke(
        "rendering.render",
        kind="executor",
        project="project-1",
        inputs=inputs,
        client=SimpleNamespace(),
    )
    assert result.ok, result.error
    return captured


@pytest.mark.parametrize("as_json_text", [False, True], ids=["object", "json-text"])
def test_file_mode_render_cannot_carry_a_caller_streaming_budget(
    monkeypatch, as_json_text: bool
) -> None:
    import json

    # Even with an owner allocation present, file mode has no admission
    # charge for streaming, so no budget may reach the renderer.
    monkeypatch.setenv("ASTRID_REMOTION_STREAM_MEMORY_BUDGET_BYTES", str(8 * 1024**3))
    smuggled = {"rendering.remotion": {
        "streaming_memory_budget_bytes": 8 * 1024**3, "composition_id": "Kept"}}
    captured = _admit_file_mode_render(
        monkeypatch,
        {"timeline": "timeline.json",
         "backend_config": json.dumps(smuggled) if as_json_text else smuggled},
    )
    backend_config = captured["inputs"].get("backend_config")
    assert isinstance(backend_config, dict)
    remotion_config = backend_config.get("rendering.remotion", {})
    assert "streaming_memory_budget_bytes" not in remotion_config
    assert remotion_config.get("composition_id") == "Kept"


@pytest.mark.parametrize(
    "backend_config",
    [["rendering.remotion"], '["rendering.remotion"]', "not json",
     {"rendering.remotion": ["streaming_memory_budget_bytes"]}],
    ids=["list", "json-list-text", "non-json-text", "non-object-namespace"],
)
@pytest.mark.parametrize("mode", ["managed", "file"])
def test_non_object_backend_config_is_refused(monkeypatch, backend_config, mode) -> None:
    from astrid.sdk.exceptions import CapabilityValidationError

    monkeypatch.setenv("ASTRID_REMOTION_STREAM_MEMORY_BUDGET_BYTES", str(8 * 1024**3))
    with pytest.raises(CapabilityValidationError, match="backend_config"):
        if mode == "managed":
            _admit_render(monkeypatch, _timeline(), inputs={"backend_config": backend_config})
        else:
            _admit_file_mode_render(
                monkeypatch, {"timeline": "timeline.json", "backend_config": backend_config}
            )
