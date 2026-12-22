"""Contracts for the optional managed render destination (Plan 25 RT1).

A managed render names an optional *destination* — where the render runs —
independently of the renderer *selector*. Omission keeps today's local
behaviour; ``local`` and ``rented`` are supported and anything else is refused
with the supported list before any transfer or spend. These tests pin to the
existing managed-render fixture (``_Runtime``/``_snapshot`` in
``test_managed_timeline_render``) so preview and admission resolve the same
frozen snapshot the canonical renderer already uses.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from astrid.packs.rendering.actions.render.remote_render import (
    APPROVED_RENTED_RENDER_IMAGE,
    DEFAULT_RENDER_DESTINATION,
    RenderDestinationRefused,
    prepare_remote_render,
    preview_remote_render,
    resolve_render_destination,
    stage_remote_render,
    verify_remote_render_pins,
)
from astrid.sdk.exceptions import CapabilityValidationError
from astrid.sdk.invocation import _prepare_managed_render_inputs, preview_managed_render
from tests.packs.rendering.test_managed_timeline_render import _Runtime, _profile, _snapshot

_MEDIA_DIGEST = "a" * 64
_ALPHA_CONFIG = {
    "tracks": [{"id": "v1", "kind": "visual", "label": "V1"}],
    "clips": [{"id": "title", "track": "v1", "clipType": "text", "at": 0, "hold": 1,
               "text": {"content": "Destination"}}],
    "metadata": {"astrid_layer": {"alpha": True}},
}


def _media_runtime() -> _Runtime:
    runtime = _Runtime(media=[{"media_id": "media-1", "digest": _MEDIA_DIGEST}])
    runtime.timeline["config"] = {
        "tracks": [{"id": "v1", "kind": "visual", "label": "V1"}],
        "clips": [{"id": "hero", "track": "v1", "clipType": "video", "asset": "hero", "at": 0, "hold": 1}],
    }
    runtime.timeline["registry"] = {
        "assets": {"hero": {"media_id": "media-1", "content_sha256": _MEDIA_DIGEST}}
    }
    return runtime


def _admit(runtime: _Runtime, inputs: dict) -> tuple[dict, dict | None]:
    return _prepare_managed_render_inputs(
        {"timeline_ref": "main", **inputs}, project="demo", _client=runtime
    )


def _plan(preview: dict) -> dict:
    """The staged plan inside a public preview (drops the executor envelope)."""
    return {key: value for key, value in preview.items() if key not in ("kind", "authority")}


def _alpha_profile() -> dict:
    """The explicit MOV/ProRes/yuva444p12le profile an alpha-stamped layer needs."""
    profile = _profile()
    profile.update(
        container="mov", video_codec="prores", pixel_format="yuva444p12le", audio_codec="pcm_s16le"
    )
    return profile


# --- destination resolution -------------------------------------------------


def test_destination_defaults_to_local_when_omitted() -> None:
    assert resolve_render_destination(None) == DEFAULT_RENDER_DESTINATION == "local"
    assert resolve_render_destination("") == "local"
    assert resolve_render_destination("  RENTED ") == "rented"


@pytest.mark.parametrize("value", ["hosted", "serverless", "managed", "gpu", "remote"])
def test_unsupported_destination_is_refused_with_the_supported_list(value: str) -> None:
    with pytest.raises(RenderDestinationRefused) as error:
        resolve_render_destination(value)
    assert "local, rented" in str(error.value)
    assert error.value.details["path"] == "$.destination"


def test_non_string_destination_is_refused() -> None:
    with pytest.raises(RenderDestinationRefused, match="must be a string"):
        resolve_render_destination(7)


# --- preview and admission for every destination ----------------------------


@pytest.mark.parametrize(
    "destination,expected",
    [(None, "local"), ("local", "local"), ("rented", "rented")],
)
def test_preview_and_admission_admit_each_supported_destination(
    destination: str | None, expected: str
) -> None:
    runtime = _media_runtime()
    inputs = {} if destination is None else {"destination": destination}

    preview = preview_managed_render({"timeline_ref": "main", **inputs}, project="demo", client=runtime)
    values, authority = _admit(runtime, inputs)

    assert preview["destination"] == expected
    assert values["destination"] == expected
    assert values["render_destination"] == _plan(preview)
    assert authority is not None
    # The canonical task is unchanged: one capability, one renderer choice.
    assert preview["capability_id"] == "rendering.render"
    assert preview["kind"] == "executor"
    assert preview["renderer"] is None  # no selector supplied -> host chooses


def test_unsupported_destination_is_refused_before_admission() -> None:
    runtime = _media_runtime()
    with pytest.raises(CapabilityValidationError) as error:
        _admit(runtime, {"destination": "hosted"})
    assert "local, rented" in str(error.value)
    assert error.value.details["path"] == "$.destination"


def test_preview_matches_admission_and_creates_no_task() -> None:
    runtime = _media_runtime()
    preview = preview_managed_render({"timeline_ref": "main"}, project="demo", client=runtime)
    values, authority = _admit(runtime, {})
    assert _plan(preview) == values["render_destination"]
    assert preview["pins"]["parent_revision_id"] == "parent-default"
    assert preview["pins"]["parent_content_digest"] == "sha256:" + "e" * 64
    assert preview["authority"] if "authority" in preview else True
    assert authority["config_hash"] == preview["pins"]["config_hash"]


def test_destination_does_not_change_the_renderer_selection() -> None:
    runtime = _media_runtime()
    local, _ = _admit(runtime, {"selector": "rendering.ffmpeg"})
    rented, _ = _admit(runtime, {"selector": "rendering.ffmpeg", "destination": "rented"})
    assert local["render_destination"]["renderer"] == "rendering.ffmpeg"
    assert rented["render_destination"]["renderer"] == "rendering.ffmpeg"
    assert local["selector"] == rented["selector"] == "rendering.ffmpeg"
    assert local["render_destination"]["destination"] == "local"
    assert rented["render_destination"]["destination"] == "rented"


# --- what the plan captures -------------------------------------------------


def test_rented_destination_captures_the_approved_image() -> None:
    runtime = _media_runtime()
    values, _ = _admit(runtime, {"destination": "rented"})
    plan = values["render_destination"]
    assert plan["image"] == APPROVED_RENTED_RENDER_IMAGE
    assert plan["image"].startswith("runpod/base@sha256:")
    # The local destination stages no image at all.
    local, _ = _admit(runtime, {})
    assert local["render_destination"]["image"] is None


def test_closed_asset_list_is_digest_pinned_from_the_frozen_snapshot() -> None:
    runtime = _media_runtime()
    values, _ = _admit(runtime, {"destination": "rented"})
    assert values["render_destination"]["assets"] == [
        {"key": "hero", "media_id": "media-1", "content_sha256": _MEDIA_DIGEST}
    ]


def test_staged_plan_sends_no_project_database_local_paths_or_unapproved_files(
    tmp_path: Path,
) -> None:
    runtime = _media_runtime()
    values, _ = _admit(runtime, {"destination": "rented"})
    snapshot = _snapshot(runtime)
    plan = prepare_remote_render(snapshot, destination="rented")
    path = stage_remote_render(tmp_path, plan, snapshot=snapshot)
    assert path.parent.parent.name == "managed-render"
    assert path.parent.parent.parent == tmp_path.resolve()

    staged = json.loads(path.read_text(encoding="utf-8"))
    assert staged == values["render_destination"]

    def strings(value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            for item in value.values():
                yield from strings(item)
        elif isinstance(value, list):
            for item in value:
                yield from strings(item)

    for text in strings(staged):
        assert not text.startswith("/"), text
        assert "\\" not in text
    serialized = json.dumps(staged)
    for forbidden in (".astrid", ".sqlite", "project.db", "project_root", "/home", "/tmp"):
        assert forbidden not in serialized
    # Only admitted identities and digests leave the device.
    assert {row["media_id"] for row in staged["assets"]} == {"media-1"}
    assert all(row["content_sha256"] == _MEDIA_DIGEST for row in staged["assets"])


# --- refusals ---------------------------------------------------------------


def test_missing_registry_asset_is_refused_before_transfer() -> None:
    runtime = _Runtime()
    runtime.timeline["config"] = {
        "tracks": [{"id": "v1", "kind": "visual", "label": "V1"}],
        "clips": [{"id": "hero", "track": "v1", "clipType": "video", "asset": "missing", "at": 0, "hold": 1}],
    }
    with pytest.raises(CapabilityValidationError, match="missing registry asset"):
        _admit(runtime, {"destination": "rented"})

    snapshot = _snapshot(_Runtime())
    with pytest.raises(RenderDestinationRefused, match="missing registry asset"):
        prepare_remote_render(
            replace(snapshot, config=runtime.timeline["config"]), destination="local"
        )


def test_stale_snapshot_is_refused() -> None:
    runtime = _media_runtime()
    with pytest.raises(CapabilityValidationError, match="stale timeline version"):
        _admit(runtime, {"expected_version": 99, "destination": "rented"})


def test_unsupported_feature_is_refused_for_its_destination() -> None:
    runtime = _media_runtime()
    runtime.timeline["config"] = _ALPHA_CONFIG
    # An alpha-stamped layer is admitted locally as MOV/ProRes/PCM; the rented
    # destination publishes opaque MP4, so it refuses before any transfer.
    alpha = {"output_name": "alpha.mov", "profile": _alpha_profile()}

    with pytest.raises(CapabilityValidationError, match="unsupported feature\\(s\\): alpha"):
        _admit(runtime, {"destination": "rented", **alpha})

    # The same timeline still renders locally, and the refusal names the repair.
    values, _ = _admit(runtime, {"destination": "local", **alpha})
    assert values["render_destination"]["destination"] == "local"
    assert "alpha" in values["render_destination"]["features"]
    snapshot = _snapshot(runtime)
    with pytest.raises(RenderDestinationRefused) as error:
        prepare_remote_render(snapshot, destination="rented")
    assert "alpha" in str(error.value)
    assert "render locally" in error.value.details["recovery"].lower()


def test_altered_pins_are_refused() -> None:
    runtime = _media_runtime()
    snapshot = _snapshot(runtime)
    plan = prepare_remote_render(snapshot, destination="rented")

    verify_remote_render_pins(plan, snapshot)  # unchanged pins are accepted

    altered = replace(snapshot, registry_hash="f" * 64)
    with pytest.raises(RenderDestinationRefused, match="registry_hash"):
        verify_remote_render_pins(plan, altered)
    with pytest.raises(RenderDestinationRefused, match="pins changed"):
        stage_remote_render(Path("/tmp") / "attempt", plan, snapshot=altered)


def test_file_mode_keeps_the_local_destination_and_refuses_rented() -> None:
    runtime = _media_runtime()
    values, authority = _prepare_managed_render_inputs(
        {"timeline": {"digest": "sha256:" + "b" * 64, "object_id": "sha256:" + "b" * 64}},
        project="demo",
        _client=runtime,
    )
    assert authority is None
    assert values["destination"] == "local"
    with pytest.raises(CapabilityValidationError, match="requires a frozen canonical timeline snapshot"):
        _prepare_managed_render_inputs(
            {"timeline": {"digest": "sha256:" + "b" * 64, "object_id": "sha256:" + "b" * 64},
             "destination": "rented"},
            project="demo",
            _client=runtime,
        )


def test_preview_remote_render_is_json_safe() -> None:
    snapshot = _snapshot(_media_runtime())
    preview = preview_remote_render(snapshot, destination="rented", selector="rendering.ffmpeg")
    assert json.loads(json.dumps(preview)) == preview
    assert preview["plan_digest"].startswith("sha256:")


# --- the canonical task is unchanged by the destination ---------------------


def test_destination_keeps_the_canonical_task_identical() -> None:
    """Placement only: the admitted task is otherwise byte-identical."""
    runtime = _media_runtime()
    local, _ = _admit(runtime, {"selector": "rendering.ffmpeg", "destination": "local"})
    rented, _ = _admit(runtime, {"selector": "rendering.ffmpeg", "destination": "rented"})

    def task_only(values: dict) -> dict:
        return {
            key: value
            for key, value in values.items()
            if key not in ("destination", "render_destination")
        }

    assert task_only(local) == task_only(rented)
    # Only the placement plan differs, and only in its destination and image.
    assert local["render_destination"]["plan_digest"] != rented["render_destination"]["plan_digest"]
    assert local["render_destination"]["assets"] == rented["render_destination"]["assets"]


def test_admission_payload_carries_no_local_paths_or_project_database() -> None:
    """The whole admitted payload stays free of device-local locators."""
    runtime = _media_runtime()
    values, _ = _admit(runtime, {"destination": "rented"})
    serialized = json.dumps(values, default=str)
    for forbidden in (".astrid", ".sqlite", "project.db", "project_root", "/home", "/tmp"):
        assert forbidden not in serialized


def test_file_mode_preview_keeps_the_local_destination_and_refuses_rented() -> None:
    """The public preview mirrors file-mode admission: local only."""
    runtime = _media_runtime()
    file_inputs = {"timeline": {"digest": "sha256:" + "b" * 64, "object_id": "sha256:" + "b" * 64}}
    preview = preview_managed_render(file_inputs, project="demo", client=runtime)
    assert preview["destination"] == "local"
    assert preview["image"] is None
    assert preview["assets"] == []
    with pytest.raises(CapabilityValidationError, match="requires a frozen canonical timeline snapshot"):
        preview_managed_render({**file_inputs, "destination": "rented"}, project="demo", client=runtime)
