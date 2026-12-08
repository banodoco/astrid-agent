from __future__ import annotations

from types import SimpleNamespace

import pytest

from astrid.core.generation.backends.codex import _build_codex_prompt
from astrid.sdk.media_handles import MediaHandleError, apply_media_handles, resolve_media_handle
from astrid.sdk.results import InvocationResult


IMAGE = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64


def _ok(data):
    return SimpleNamespace(ok=True, data=data, error=None)


class _Runtime:
    def __init__(self) -> None:
        self.associations: list[dict[str, object]] = []
        self.reference = {
            "reference_id": "ref-1",
            "name": "Presenter",
            "media_references": [
                {"association_id": "assoc-1", "media_id": IMAGE, "ordinal": 0, "is_primary": True}
            ],
        }
        self.references = SimpleNamespace(
            show=lambda project, ref: _ok(self.reference),
            associate=self._associate,
        )
        self.media = SimpleNamespace(
            show=lambda project, digest: _ok(
                {"digest": digest, "filename": "generated_images", "media_type": "image/png", "size": 11}
            )
        )

    def _associate(self, project, ref, *, media_id, role, metadata=None, idempotency_key=None):
        self.associations.append(
            {"project": project, "ref": ref, "media_id": media_id, "role": role,
             "metadata": metadata, "idempotency_key": idempotency_key}
        )
        return _ok({})


def _capability():
    return SimpleNamespace(
        id="generation.generate_image_codex",
        inputs=(
            SimpleNamespace(name="image_ref", type="file"),
            SimpleNamespace(name="style_ref", type="file"),
            SimpleNamespace(name="brand_ref", type="file"),
        ),
    )


def test_invocation_result_outputs_are_ordinal_handles_and_skip_thumbnails() -> None:
    result = InvocationResult(
        capability_id="demo",
        capability_type="executor",
        native_kind="action",
        ok=True,
        outputs={
            "managed_outputs": [
                {"output_port": "thumbnail", "role": "thumbnail", "ordinal": 0},
                {"output_port": "images", "role": "log", "ordinal": 0, "digest": "log-digest"},
                {"output_port": "images", "role": "result", "ordinal": 1, "digest": IMAGE},
                {"output_port": "images", "role": "result", "ordinal": 0, "digest": OTHER},
            ]
        },
    )

    assert [row["digest"] for row in result.output_rows()] == [OTHER, IMAGE]
    assert result.output("images", 1)["digest"] == IMAGE
    assert "log-digest" not in str(result)
    with pytest.raises(LookupError, match=r"images\[result\]"):
        result.output("images", 2)


def test_reference_and_digest_handles_resolve_to_named_project_descriptors() -> None:
    runtime = _Runtime()

    descriptor, lineage = resolve_media_handle(runtime, "demo", "ref:Presenter")
    assert descriptor == {
        "digest": IMAGE,
        "filename": "Presenter.png",
        "media_type": "image/png",
        "size_bytes": 11,
    }
    assert lineage["reference"]["id"] == "ref-1"

    digest_descriptor, digest_lineage = resolve_media_handle(runtime, "demo", IMAGE)
    assert digest_descriptor["digest"] == IMAGE
    assert digest_lineage == {"handle": IMAGE, "digest": IMAGE}


def test_reference_roles_expand_to_distinct_file_ports() -> None:
    runtime = _Runtime()
    values, lineage, links = apply_media_handles(
        runtime,
        "demo",
        _capability(),
        {"references": [
            {"ref": OTHER, "role": "source"},
            {"ref": "Presenter", "role": "character", "depicts": True},
        ]},
    )

    assert values["image_ref"]["digest"] == OTHER
    assert values["style_ref"]["digest"] == IMAGE
    assert [entry["role"] for entry in lineage] == ["source", "character"]
    assert links[0]["role"] == "character"
    with pytest.raises(MediaHandleError, match="same image"):
        apply_media_handles(
            runtime,
            "demo",
            _capability(),
            {"references": [
                {"ref": IMAGE, "role": "source"},
                {"ref": IMAGE, "role": "character"},
            ]},
        )


def test_repeatable_file_handles_resolve_in_order() -> None:
    runtime = _Runtime()
    capability = SimpleNamespace(
        id="pixel.strip",
        inputs=(SimpleNamespace(name="frame", type="file"),),
    )

    values, lineage, _links = apply_media_handles(
        runtime, "demo", capability, {"frame": [IMAGE, OTHER]}
    )

    assert [row["digest"] for row in values["frame"]] == [IMAGE, OTHER]
    assert [(row["port"], row["index"], row["handle"]) for row in lineage] == [
        ("frame", 0, IMAGE),
        ("frame", 1, OTHER),
    ]


def test_codex_prompt_preserves_the_current_role_for_partial_references(tmp_path) -> None:
    character = tmp_path / "character.png"
    character.write_bytes(b"png")

    prompt = _build_codex_prompt({"prompt": "a new scene", "style_ref": str(character)})

    assert "1) the character/style reference" in prompt
    assert "source image" not in prompt


def test_timeline_asset_resolver_carries_pixel_sprites_report() -> None:
    import hashlib
    import json

    from astrid.sdk.media_handles import resolve_timeline_asset

    def digest(blob: bytes) -> str:
        return "sha256:" + hashlib.sha256(blob).hexdigest()

    report = json.dumps({"pieces": [{"index": 0, "drawn_block": 3.5,
                                     "lattice": {"detected": True, "block": 3.5},
                                     "outline_integrity": {"fraction": 0.70}}]}).encode()
    sprite = b"sprite-png"
    rows = [
        {"run_id": "r-00", "task_id": "t-00", "output_port": "sprites", "ordinal": 0, "role": "result",
         "filename": "sprite-00.png", "media_type": "image/png", "size": len(sprite), "digest": digest(sprite)},
        {"run_id": "r-00", "task_id": "t-00", "output_port": "report", "ordinal": 0, "role": "auxiliary",
         "filename": "report.json", "media_type": "application/json", "size": len(report), "digest": digest(report)},
    ]
    objects = {digest(sprite): sprite, digest(report): report}
    media = {row["digest"]: {"digest": row["digest"], "filename": row["filename"],
                             "media_type": row["media_type"], "size": row["size"]} for row in rows}
    runtime = SimpleNamespace(
        runs=SimpleNamespace(show=lambda run_id: _ok({"task_ids": ["t-00"]})),
        tasks=SimpleNamespace(list_managed_outputs=lambda task_id: _ok(rows)),
        media=SimpleNamespace(show=lambda project, d: _ok(media[d]), read_bytes=lambda d: objects[d]),
    )
    entry = resolve_timeline_asset(runtime, "demo", "run:r-00/sprites#0")
    assert entry["key"] == "sprite-00"
    assert entry["pixel_provenance"] == {
        "executor": "pixel.sprites", "run_id": "r-00", "lattice": {"detected": True, "block": 3.5},
        "drawn_block": 3.5, "outline_integrity": {"fraction": 0.70},
    }


def test_timeline_asset_resolver_probes_video_resolution(tmp_path) -> None:
    import hashlib
    import shutil
    import subprocess

    from astrid.sdk.media_handles import resolve_timeline_asset

    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg and ffprobe are required to generate and inspect the video fixture")
    clip = tmp_path / "source.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=1344x768:d=0.1",
         "-frames:v", "1", "-pix_fmt", "yuv420p", str(clip)],
        check=True,
    )
    payload = clip.read_bytes()
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    runtime = SimpleNamespace(
        references=SimpleNamespace(show=lambda *_args: _ok({})),
        media=SimpleNamespace(
            show=lambda _project, _digest: _ok({"digest": digest, "filename": "source.mp4",
                                                "media_type": "video/mp4", "size": len(payload)}),
            read_bytes=lambda _digest: payload,
        ),
    )

    entry = resolve_timeline_asset(runtime, "demo", digest)

    assert entry["resolution"] == "1344x768"


def test_timeline_asset_resolver_skips_video_probe_over_view_limit() -> None:
    import hashlib

    from astrid.sdk.media_handles import VIEW_MAX_BYTES, resolve_timeline_asset

    payload = b"video"
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    read_called = False

    def fail_read(_digest):
        nonlocal read_called
        read_called = True
        raise AssertionError("oversized video must not be downloaded for probing")

    runtime = SimpleNamespace(
        references=SimpleNamespace(show=lambda *_args: _ok({})),
        media=SimpleNamespace(
            show=lambda _project, _digest: _ok({"digest": digest, "filename": "large.mp4",
                                                "media_type": "video/mp4", "size": VIEW_MAX_BYTES + 1}),
            read_bytes=fail_read,
        ),
    )

    entry = resolve_timeline_asset(runtime, "demo", digest)

    assert not read_called
    assert "resolution" not in entry


def test_generated_take_handle_resolves_to_a_registry_entry_readers_accept() -> None:
    """#3471: a handle to a generated take (an H3 mkv) must give a registry entry whose
    content_sha256 is the bare 64-hex digest the readers' asset registry schema requires."""
    import hashlib

    from astrid.core.timeline.validators.registry import validate_registry
    from astrid.sdk.media_handles import VIEW_MAX_BYTES, resolve_timeline_asset

    payload = b"generated take"
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    runtime = SimpleNamespace(
        references=SimpleNamespace(show=lambda *_args: _ok({})),
        media=SimpleNamespace(
            show=lambda _project, _digest: _ok({"digest": digest, "filename": "generated_00001-audio.mkv",
                                                "media_type": "video/x-matroska", "size": VIEW_MAX_BYTES + 1}),
            read_bytes=lambda _digest: payload,
        ),
    )

    entry = resolve_timeline_asset(runtime, "demo", digest)

    assert (entry["key"], entry["filename"]) == ("generated_00001-audio", "generated_00001-audio.mkv")
    assert entry["media_id"] == digest
    assert entry["content_sha256"] == digest.removeprefix("sha256:")
    registered = {key: value for key, value in entry.items() if key not in {"key", "handle", "filename"}}
    validate_registry({"assets": {entry["key"]: registered}})
