"""Contracts for canonical managed rendering through an explicit runtime client."""

from __future__ import annotations

import json
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest


from astrid.packs.rendering.actions.render import managed_timeline
from astrid.packs.rendering.actions.render.managed_timeline import (
    ManagedRenderValidationError,
    materialize_managed_render_snapshot,
    resolve_managed_render_snapshot,
    validate_managed_render_snapshot,
)
from astrid.core.execution.generic_host import GenericPackHost
from astrid.sdk.exceptions import CapabilityValidationError
from astrid.sdk.invocation import _prepare_managed_render_inputs


def test_projection_preserves_independent_clip_fit():
    config = {"tracks": [{"id": "v1", "kind": "visual", "label": "V1", "fit": "contain"}], "clips": [
        {"id": "fit", "track": "v1", "fit": "contain"},
        {"id": "fill", "track": "v1", "fit": "cover"},
    ]}
    projected, _ = managed_timeline._render_compatible_projection(config, {"assets": {}})
    assert projected == config
    assert projected is not config


@pytest.mark.parametrize("location", ["config", "duplicate", "payload"])
def test_saved_parent_clip_precedence_preserves_prepared_scene(location):
    from astrid.core.timeline.shot_composition_projection import project_runtime_parent_composition
    from tests.packs.rendering.test_live_scene_boundary import _package

    clips = [{"id": "scene", "clipType": "haus.astrid.liveScene", "track": "v1", "at": 50, "from": 63, "to": 70, "speed": 2, "app": {"liveScene": _package()}}]
    config = {"tracks": [{"id": "v1", "kind": "visual"}], "clips": clips if location != "payload" else [], "theme": "banodoco-default", "app": {"sentinel": 1}}
    parent = {"project_id": "project-demo", "timeline_id": "timeline-1", "revision_id": "saved", "payload": {"config": config, "clips": clips if location != "config" else [], "registry": {"assets": {}}, "occurrences": []}}
    projected = project_runtime_parent_composition(parent, shot_revisions=[], internal_timeline_revisions=[])
    assert projected.config["clips"] == clips
    assert projected.config["app"]["sentinel"] == 1
    assert projected.config["tracks"] == config["tracks"]


def test_saved_parent_disagreeing_populated_clips_fail_closed():
    from astrid.core.timeline.shot_composition_projection import (
        ShotCompositionProjectionError,
        project_runtime_parent_composition,
    )

    parent = {"project_id": "p", "timeline_id": "t", "revision_id": "r", "payload": {"config": {"clips": [{"id": "a"}]}, "clips": [{"id": "b"}], "occurrences": [], "registry": {"assets": {}}}}
    with pytest.raises(ShotCompositionProjectionError, match="disagree"):
        project_runtime_parent_composition(parent, shot_revisions=[], internal_timeline_revisions=[])


def test_managed_saved_prepared_scene_validates_and_corruption_fails():
    from tests.packs.rendering.test_live_scene_boundary import _package

    runtime = _Runtime()
    package = _package()
    runtime.timeline["config"] = {"tracks": [{"id": "v1", "kind": "visual", "label": "V1"}], "clips": [{"id": "scene", "track": "v1", "clipType": "haus.astrid.liveScene", "at": 0, "from": 0, "to": 1, "app": {"liveScene": package}}]}
    snapshot = resolve_managed_render_snapshot(project_ref="demo", timeline_ref="main", client=runtime)
    validate_managed_render_snapshot(snapshot)
    package["html"] += "corrupt"
    snapshot = resolve_managed_render_snapshot(project_ref="demo", timeline_ref="main", client=runtime)
    with pytest.raises(ManagedRenderValidationError, match="entry digest"):
        validate_managed_render_snapshot(snapshot)


def _remotion_project(tmp_path: Path, *, escaping: bool) -> Path:
    project = tmp_path / "remotion"
    package = project / "node_modules" / "@banodoco" / "timeline-composition"
    if escaping:
        outside = tmp_path / "elsewhere" / "timeline-composition"
        outside.mkdir(parents=True)
        (outside / "package.json").write_text("{}", encoding="utf-8")
        package.parent.mkdir(parents=True)
        package.symlink_to(outside, target_is_directory=True)
    else:
        package.mkdir(parents=True)
        (package / "package.json").write_text("{}", encoding="utf-8")
    return project


def _live_scene_snapshot():
    from tests.packs.rendering.test_live_scene_boundary import _package

    runtime = _Runtime()
    runtime.timeline["config"] = {"tracks": [{"id": "v1", "kind": "visual", "label": "V1"}], "clips": [{"id": "scene", "track": "v1", "clipType": "haus.astrid.liveScene", "at": 0, "from": 0, "to": 1, "app": {"liveScene": _package()}}]}
    return _snapshot(runtime)


def test_admission_refuses_remotion_package_escaping_the_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ASTRID_REMOTION_PROJECT_DIR", str(_remotion_project(tmp_path, escaping=True)))

    with pytest.raises(ValueError, match="escapes the project"):
        validate_managed_render_snapshot(_live_scene_snapshot())


def test_admission_admits_in_project_remotion_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ASTRID_REMOTION_PROJECT_DIR", str(_remotion_project(tmp_path, escaping=False)))

    validate_managed_render_snapshot(_live_scene_snapshot())


def _result(data: object = None, *, ok: bool = True) -> SimpleNamespace:
    return SimpleNamespace(ok=ok, data=data, error=None if ok else {"message": "not found"})


class _Runtime:
    def __init__(self, *, media: list[dict] | None = None, archived: bool = False) -> None:
        self.media_rows = media or []
        self.extra_timelines: dict[str, dict] = {}
        self.shot_rows: dict[str, dict] = {}
        self.text_binding_rows: list[dict] = []
        self.parent_revisions: dict[str, dict] = {}
        self.exact_shot_revisions: dict[tuple[str, str], dict] = {}
        self.internal_revisions: dict[str, dict] = {}
        self.project = {"id": "project-demo", "project_id": "project-demo", "slug": "demo"}
        self.timeline = {
            "timeline_id": "timeline-1",
            "timeline_ulid": "01J00000000000000000000001",
            "project_id": "project-demo",
            "project_slug": "demo",
            "slug": "main",
            "config_version": 1,
            "version": 1,
            "head_revision_id": "parent-default",
            "config": {"tracks": [], "clips": []},
            "registry": {"assets": {}},
            "archived_at": "archived" if archived else None,
        }
        self.projects = SimpleNamespace(show=lambda _ref: _result(self.project))
        self.timelines = SimpleNamespace(show=self._show_timeline, list=self._list_timelines, inspect=self._inspect_timeline)
        # Remote SDK list reads expose the generated client's JSON-safe page
        # pair, including the terminal null cursor.
        self.media = SimpleNamespace(
            list=lambda _project, **_kwargs: _result([self.media_rows, None])
        )
        self.shots = SimpleNamespace(show=self._show_shot, list_text_bindings=lambda _project, **kwargs: _result([[row for row in self.text_binding_rows if row["shot_id"] == kwargs["shot_id"]], None]))

    def _show_timeline(self, _project: str, ref: str):
        row = self.extra_timelines.get(ref)
        if row is None and ref not in {
            self.timeline["timeline_id"], self.timeline["timeline_ulid"], self.timeline["slug"],
            "11111111-1111-4111-8111-111111111111",
        }:
            row = next((item for item in self.extra_timelines.values() if ref in {
                item.get("timeline_id"), item.get("timeline_ulid"), item.get("slug")
            }), None)
        return _result(row or self.timeline)

    def _list_timelines(self, _project: str, **_kwargs: object):
        row = dict(self.timeline)
        row.setdefault("version", row.get("config_version", 1))
        row.setdefault("head_revision_id", "parent-default")
        return _result([[row, *self.extra_timelines.values()], None])

    def _inspect_timeline(self, _project: str, ref: str, **_kwargs: object):
        timeline_id = self.timeline["timeline_id"]
        if ref not in {timeline_id, self.timeline["slug"], self.timeline["timeline_ulid"]}:
            return _result(None, ok=False)
        head = self.timeline.get("head_revision_id") or "parent-default"
        if head == "parent-default":
            self.parent_revisions[head] = {
            "project_id": self.project["project_id"],
            "timeline_id": timeline_id,
            "revision_id": head,
            "content_digest": "sha256:" + "e" * 64,
            "payload": {
                "config": self.timeline.get("config", {"tracks": [], "clips": []}),
                "registry": self.timeline.get("registry", {"assets": {}}),
                "clips": self.timeline.get("config", {}).get("clips", []),
                "occurrences": self.timeline.get("occurrences", []),
            },
            }
        return _result({
            "timeline_id": timeline_id,
            "representation": "canonical_head",
            "is_current_head": True,
            "revision_id": head,
            "head_revision_id": head,
        })

    def _show_shot(self, _project: str, ref: str):
        row = self.shot_rows.get(ref)
        return _result(row, ok=row is not None)

    def get_project_parent_composition_revision(
        self, _project: str, _timeline: str, revision: str
    ):
        return self.parent_revisions[revision]

    def get_project_shot_revision(
        self, _project: str, shot_id: str, revision: str
    ):
        return self.exact_shot_revisions[(shot_id, revision)]

    def get_project_timeline_revision(
        self, _project: str, _timeline: str, revision: str
    ):
        return self.internal_revisions[revision]


def _snapshot(runtime: _Runtime, *, expected_version: int | None = None):
    return resolve_managed_render_snapshot(
        project_ref="demo",
        timeline_ref="main",
        expected_version=expected_version,
        client=runtime,
    )


def test_resolve_requires_explicit_runtime_client_and_pins_runtime_identity() -> None:
    runtime = _Runtime()
    snapshot = _snapshot(runtime, expected_version=1)
    assert snapshot.project_id == "project-demo"
    assert snapshot.timeline_id == "timeline-1"
    assert snapshot.registry == {"assets": {}}


def test_resolve_accepts_canonical_version_when_legacy_config_version_is_absent() -> None:
    runtime = _Runtime()
    runtime.timeline["version"] = runtime.timeline.pop("config_version")

    snapshot = _snapshot(runtime, expected_version=1)

    assert snapshot.config_version == 1


def test_admission_rejects_range_beyond_pinned_timeline() -> None:
    runtime = _Runtime()
    runtime.timeline["config"] = {
        "tracks": [{"id": "v1", "kind": "visual", "label": "V1"}],
        "clips": [{"id": "title", "track": "v1", "clipType": "text", "at": 0, "hold": 10,
                   "text": {"content": "Range"}}],
        "theme_overrides": {"visual": {"canvas": {"width": 320, "height": 180, "fps": 30}}},
    }

    with pytest.raises(CapabilityValidationError, match="beyond timeline duration 10s"):
        _prepare_managed_render_inputs(
            {"timeline_ref": "main", "range": [9, 11]}, project="demo", _client=runtime
        )


@pytest.mark.parametrize("canonical_record_only", [False, True])
def test_exact_parent_head_projects_pinned_children_with_unique_local_ids(
    canonical_record_only: bool, tmp_path: Path,
) -> None:
    media_bytes = [f"preview-{index}".encode() for index in range(3)]
    digests = [hashlib.sha256(data).hexdigest() for data in media_bytes]
    runtime = _Runtime(
        media=[
            {"media_id": digest, "digest": digest, "project_id": "project-demo"}
            for digest in digests
        ]
    )
    runtime.timeline["head_revision_id"] = "parent-committed"
    runtime.timeline["config"] = {
        "tracks": [{"id": "picture", "kind": "visual", "label": "Picture"}],
        "clips": [{
            "id": "mutable-shot-placeholder",
            "at": 0,
            "hold": 3,
            "track": "picture",
            "clipType": "shot",
            "params": {"shot_id": "mutable", "timeline_document_id": "mutable-child"},
        }],
    }
    runtime.extra_timelines["mutable-child"] = {
        "timeline_id": "mutable-child",
        "slug": "mutable-child",
        "config_version": 9,
        "config": {"tracks": [], "clips": [{"id": "mutable-only"}]},
        "registry": {"assets": {}},
        "archived_at": None,
    }
    occurrences = []
    for index, digest in enumerate(digests):
        shot_id = f"shot-{index}"
        shot_revision_id = f"shot-rev-{index}"
        internal_revision_id = f"internal-rev-{index}"
        occurrence_id = f"occ-{index}"
        occurrences.append({
            "occurrence_id": occurrence_id,
            "shot_id": shot_id,
            "shot_revision_id": shot_revision_id,
            "placement": {"start_ms": index * 1000, "track": "picture"},
            "duration_ms": 1000,
            "source_offset": 0,
            "speed": 1,
            "gain": 1,
            "mute": False,
            "track": "picture",
            "transform": {},
            "provenance": {},
        })
        runtime.exact_shot_revisions[(shot_id, shot_revision_id)] = {
            "project_id": "project-demo",
            "shot_id": shot_id,
            "revision_id": shot_revision_id,
            "internal_timeline_revision_id": internal_revision_id,
            "content_digest": f"sha256:{digest}",
            "payload": {
                "metadata": {"name": f"Pinned {index}"},
                "text_bindings": [],
            },
        }
        runtime.internal_revisions[internal_revision_id] = {
            "project_id": "project-demo",
            "timeline_id": "timeline-1",
            "revision_id": internal_revision_id,
            "content_digest": f"sha256:{digest}",
            "payload": {
                "output": {"resolution": "1920x1080", "fps": 30, "file": "fixture.mp4"},
                "tracks": [{"id": "picture", "kind": "visual", "label": "Picture"}],
                "clips": [{
                    "id": "charcoal-process-preview",
                    "asset": "preview",
                    "at": 0,
                    "hold": 1,
                    "track": "picture",
                    "clipType": "image",
                }],
                "registry": {"assets": {"preview": {
                    "media_id": digest,
                    "content_sha256": digest,
                    "type": "image",
                }}},
            },
        }
    runtime.parent_revisions["parent-committed"] = {
        "project_id": "project-demo",
        "timeline_id": "timeline-1",
        "revision_id": "parent-committed",
        "content_digest": f"sha256:{'d' * 64}",
        "payload": {
            "config": {
                "output": {"resolution": "1920x1080", "fps": 30, "file": "fixture.mp4"},
                "tracks": [{"id": "picture", "kind": "visual", "label": "Picture"}],
                "clips": [],
            },
            "registry": {"assets": {}},
            "clips": [],
            "occurrences": occurrences,
        },
    }
    if canonical_record_only:
        # The public Runtime read used by the A06 canary exposes the canonical
        # timeline head/version without the legacy document or display slug.
        runtime.timelines.show = lambda _project, _ref: _result({
            "timeline_id": "timeline-1",
            "project_id": "project-demo",
            "head_revision_id": "parent-committed",
            "version": 1,
        })

    snapshot = _snapshot(runtime)
    assert snapshot.timeline_slug == "main"
    if canonical_record_only:
        preview_base = resolve_managed_render_snapshot(
            project_ref="demo", timeline_ref="main", client=runtime,
            candidate_preview=True,
        )
        assert preview_base.project_id == "project-demo"
        assert preview_base.timeline_id == "timeline-1"
        assert preview_base.head_event_id == "parent-committed"
        assert preview_base.head_hash == "d" * 64
        assert preview_base.config["clips"] == []
        assert preview_base.expansion is None

    clips = snapshot.config["clips"]
    assert [clip["id"] for clip in clips] == [
        "occ-0:charcoal-process-preview",
        "occ-1:charcoal-process-preview",
        "occ-2:charcoal-process-preview",
    ]
    assert len({clip["id"] for clip in clips}) == 3
    assert [clip["at"] for clip in clips] == [0, 1, 2]
    assert "mutable-shot-placeholder" not in {clip["id"] for clip in clips}
    assert [clip["asset"] for clip in clips] == [
        "occ-0:preview",
        "occ-1:preview",
        "occ-2:preview",
    ]
    assert [clip["at"] for clip in clips] == [0.0, 1.0, 2.0]
    assert [row["at_ms"] for row in snapshot.expansion["outputs"]] == [0, 1000, 2000]
    assert [
        snapshot.registry["assets"][clip["asset"]]["media_id"] for clip in clips
    ] == digests
    assert snapshot.expansion["parent_revision_id"] == "parent-committed"
    assert snapshot.head_event_id == "parent-committed"

    prepared, authority = _prepare_managed_render_inputs(
        {"timeline_ref": "main"}, project="demo", _client=runtime
    )
    assert [
        clip["id"] for clip in prepared["timeline_snapshot"]["config"]["clips"]
    ] == [
        "occ-0:charcoal-process-preview",
        "occ-1:charcoal-process-preview",
        "occ-2:charcoal-process-preview",
    ]
    assert authority["head_event_id"] == "parent-committed"
    assert authority["parent_revision_id"] == "parent-committed"
    assert prepared["timeline_snapshot"]["metadata"] == {
        "host_transition_contract": "runtime-parent-closure/v1",
    }

    # Exercise the normal render producer through the real GenericPackHost
    # snapshot hydration and verified-source binding boundary.
    snapshot_bytes = json.dumps(
        prepared["timeline_snapshot"], sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    snapshot_digest = hashlib.sha256(snapshot_bytes).hexdigest()
    ref = {
        "project_id": authority["project_id"],
        "timeline_id": authority["timeline_id"],
        "revision_id": authority["parent_revision_id"],
        "revision_digest": authority["parent_content_digest"],
        "source_kind": "revision",
        "digest": "sha256:" + snapshot_digest,
    }
    runtime_objects = {snapshot_digest: snapshot_bytes}
    runtime_objects.update(zip(digests, media_bytes))
    host = GenericPackHost(
        pack_roots=[tmp_path],
        client=SimpleNamespace(get_object=lambda key: runtime_objects[key]),
    )
    values = host._materialize_inputs(
        {
            "input_object_ids": [snapshot_digest, *digests],
            "spec": {"inputs": {
                "timeline_snapshot_ref": ref,
                "timeline_authority": authority,
            }},
        },
        tmp_path / "managed-render-attempt",
    )
    assert values.timeline_source.read()["transition_contract"] == "runtime-parent-closure/v1"


def test_materialize_writes_deterministic_private_snapshot(tmp_path: Path) -> None:
    timeline_path, registry_path, authority = materialize_managed_render_snapshot(
        tmp_path, _snapshot(_Runtime())
    )
    materialized = json.loads(timeline_path.read_text())
    assert materialized["tracks"] == [] and materialized["clips"] == []
    assert materialized["app"]["astrid_shot_composition"]["parent_revision_id"] == "parent-default"
    assert json.loads(registry_path.read_text()) == {"assets": {}}
    assert authority["authority"] == "kernel"
    assert authority["project_slug"] == "demo"
    assert timeline_path.parent.name == registry_path.parent.name


def test_runtime_admitted_media_stays_an_identity_not_a_local_cas_path(tmp_path: Path) -> None:
    digest = "a" * 64
    runtime = _Runtime(media=[{"media_id": "media-1", "digest": digest}])
    runtime.timeline["registry"] = {"assets": {"hero": {"media_id": "media-1", "content_sha256": digest}}}
    snapshot = _snapshot(runtime)
    asset = snapshot.registry["assets"]["hero"]
    assert asset["media_id"] == "media-1"
    assert asset["content_sha256"] == digest
    assert "file" not in asset
    assert ".astrid" not in json.dumps(snapshot.registry)


@pytest.mark.parametrize("page", [
    [{"media_id": "media-1"}],
    {"items": [{"media_id": "media-1"}], "next_cursor": None},
    [[{"media_id": "media-1"}], "cursor-1"],
])
def test_runtime_media_admission_requires_terminal_canonical_page(page) -> None:
    class Client:
        media = SimpleNamespace(list=lambda _project: _result(page))

    assert managed_timeline._runtime_media_admissions(Client(), "demo") == {}


def test_runtime_media_identity_mismatch_fails_closed() -> None:
    runtime = _Runtime(media=[{"media_id": "media-1", "digest": "a" * 64}])
    runtime.timeline["registry"] = {"assets": {"hero": {"media_id": "media-1", "content_sha256": "b" * 64}}}
    with pytest.raises(ManagedRenderValidationError, match="claims digest.*runtime admitted") as error:
        _snapshot(runtime)
    assert error.value.details["validator"] == "managed_media_runtime_admission"
    assert error.value.details["reason"] == (
        "authored media identity does not match project runtime admission"
    )


@pytest.mark.parametrize("timeline_ref", [
    "main",
    "timeline-1",
    "01J00000000000000000000001",
])
def test_resolve_accepts_slug_uuid_and_ulid_runtime_references(timeline_ref: str) -> None:
    runtime = _Runtime()
    snapshot = resolve_managed_render_snapshot(
        project_ref="demo", timeline_ref=timeline_ref, client=runtime
    )
    assert snapshot.timeline_id == "timeline-1"
    assert snapshot.timeline_slug == "main"


def test_materialization_records_authority_and_content_hashes(tmp_path: Path) -> None:
    snapshot = _snapshot(_Runtime())
    timeline_path, registry_path, authority = materialize_managed_render_snapshot(tmp_path, snapshot)
    assert timeline_path.is_file() and registry_path.is_file()
    assert authority["head_event_id"] == "parent-default"
    for field in ("head_hash", "config_hash", "registry_hash", "materialized_registry_hash"):
        assert len(authority[field]) == 64
    assert authority["config_hash"] == snapshot.config_hash
    assert authority["registry_hash"] == snapshot.registry_hash


def test_authority_uses_immutable_parent_head_even_when_event_log_exists() -> None:
    runtime = _Runtime()
    runtime.app = SimpleNamespace(event_log=SimpleNamespace(list_events=lambda **_kwargs: [
        SimpleNamespace(subject_id="timeline-1", seq=1, event_id="event-1", event_hash="f" * 64)
    ]))
    snapshot = _snapshot(runtime)
    assert snapshot.head_event_id == "parent-default"
    assert snapshot.head_hash == "e" * 64
    assert snapshot.authority()["parent_revision_id"] == "parent-default"
    # The snapshot reference carries the parent's digest; the Runtime refuses a revision ref without it.
    assert snapshot.authority()["parent_content_digest"] == "sha256:" + "e" * 64


def test_candidate_authority_does_not_label_base_parent_as_saved_candidate() -> None:
    from dataclasses import replace

    candidate = replace(_snapshot(_Runtime()), authoring_preview={
        "candidate_parent_revision_id": "unpublished-parent",
        "candidate_digest": "sha256:" + "a" * 64,
    })
    authority = candidate.authority()
    assert "parent_revision_id" not in authority
    assert authority["head_event_id"] == "parent-default"
    assert authority["render_mode"] == "authoring_candidate_preview"
    assert authority["authoring_preview"]["candidate_parent_revision_id"] == "unpublished-parent"


def test_unadmitted_and_foreign_runtime_media_fail_closed() -> None:
    timeline = _Runtime()
    timeline.timeline["registry"] = {"assets": {"hero": {"media_id": "m1", "content_sha256": "a" * 64}}}
    with pytest.raises(ManagedRenderValidationError, match="not admitted"):
        _snapshot(timeline)

    foreign = _Runtime(media=[{"media_id": "m1", "digest": "a" * 64, "project_slug": "other"}])
    foreign.timeline["registry"] = timeline.timeline["registry"]
    with pytest.raises(ManagedRenderValidationError, match="not admitted"):
        _snapshot(foreign)


def test_conflicting_runtime_media_aliases_fail_closed() -> None:
    runtime = _Runtime(media=[{"media_id": "m1", "digest": "a" * 64}])
    runtime.timeline["registry"] = {"assets": {
        "one": {"media_id": "m1", "content_sha256": "a" * 64},
        "two": {"media_id": "m1", "content_sha256": "b" * 64},
    }}
    with pytest.raises(ManagedRenderValidationError, match="conflicting entries"):
        _snapshot(runtime)


def test_retired_locator_is_rejected_before_runtime_materialization() -> None:
    runtime = _Runtime()
    runtime.timeline["registry"] = {"assets": {"hero": {"file": "/tmp/hero.mp4", "media_id": "media-1"}}}
    with pytest.raises(ManagedRenderValidationError, match="retired media locator"):
        _snapshot(runtime)


_ROUTE_HEX = "4ab84c47567ab892fe2e8620042523c2f9a242d495793c5c590cc448046d625d"


def test_editor_object_route_for_the_entrys_own_media_is_dropped() -> None:
    # banodoco/astrid-dev#1238: the editor stores ``file: /v1/objects/<media_id>``
    # on imported media. It repeats the admitted identity, so it is dropped
    # from the child snapshot instead of failing every view of the timeline.
    runtime = _Runtime(media=[{"media_id": "sha256:" + _ROUTE_HEX, "digest": _ROUTE_HEX}])
    runtime.timeline["registry"] = {"assets": {"still": {
        "file": "/v1/objects/sha256%3A" + _ROUTE_HEX,
        "media_id": "sha256:" + _ROUTE_HEX,
        "type": "image/png",
    }}}
    snapshot = _snapshot(runtime)
    assert snapshot.registry["assets"]["still"] == {
        "media_id": "sha256:" + _ROUTE_HEX,
        "content_sha256": _ROUTE_HEX,
        "type": "image/png",
    }


def test_editor_object_route_for_digestless_object_id_is_dropped() -> None:
    runtime = _Runtime(media=[{"media_id": "sha256:" + _ROUTE_HEX, "digest": _ROUTE_HEX}])
    runtime.timeline["registry"] = {"assets": {"still": {
        "file": "/v1/objects/sha256%3A" + _ROUTE_HEX,
        "object_id": "sha256:" + _ROUTE_HEX,
        "type": "image/png",
    }}}
    snapshot = _snapshot(runtime)
    assert snapshot.registry["assets"]["still"] == {
        "media_id": "sha256:" + _ROUTE_HEX,
        "content_sha256": _ROUTE_HEX,
        "type": "image/png",
    }


@pytest.mark.parametrize(
    ("clips", "usage"),
    [
        ([], "not used by any clip"),
        ([{"id": "clip-alias", "asset": "still"}], "used by clip(s) clip-alias"),
    ],
)
def test_route_matching_legacy_media_alias_is_refused_for_different_object(
    clips, usage,
) -> None:
    # The object_id is the identity checked against Runtime admission. A route
    # that only matches the legacy media_id alias must remain visible to the
    # managed locator refusal, even when both ids share the admitted digest.
    object_id = "runtime-object-b"
    runtime = _Runtime(media=[{"media_id": object_id, "digest": _ROUTE_HEX}])
    runtime.timeline["config"] = {"tracks": [], "clips": clips}
    runtime.timeline["registry"] = {"assets": {"still": {
        "file": "/v1/objects/sha256%3A" + _ROUTE_HEX,
        "media_id": "sha256:" + _ROUTE_HEX,
        "object_id": object_id,
        "content_sha256": _ROUTE_HEX,
        "thumbnail_url": "/api/runtime/v1/objects/thumbnail",
    }}}
    with pytest.raises(ManagedRenderValidationError) as caught:
        _snapshot(runtime)
    assert "canonical registry asset 'still'" in str(caught.value)
    assert "file" in str(caught.value)
    assert usage in str(caught.value)


@pytest.mark.parametrize("thumbnail_field", ["thumbnailUrl", "thumbnail_url"])
def test_render_projection_drops_thumbnail_presentation_metadata(thumbnail_field) -> None:
    runtime = _Runtime(media=[{"media_id": "sha256:" + _ROUTE_HEX, "digest": _ROUTE_HEX}])
    entry = {"media_id": "sha256:" + _ROUTE_HEX, "type": "image/png",
             thumbnail_field: "/api/runtime/v1/objects/thumbnail"}
    runtime.timeline["registry"] = {"assets": {"still": entry.copy()}}
    snapshot = _snapshot(runtime)
    assert thumbnail_field not in snapshot.registry["assets"]["still"]
    # Projection must never rewrite the pinned authored entry.
    assert runtime.timeline["registry"]["assets"]["still"] == entry


@pytest.mark.parametrize("field", ["sourceUrl", "remoteUrl", "uri", "path", "source_path", "locator"])
def test_render_projection_drops_only_own_object_locators(field) -> None:
    runtime = _Runtime(media=[{"media_id": "sha256:" + _ROUTE_HEX, "digest": _ROUTE_HEX}])
    runtime.timeline["registry"] = {"assets": {"still": {
        "media_id": "sha256:" + _ROUTE_HEX,
        field: "/api/runtime/v1/objects/sha256%3A" + _ROUTE_HEX,
    }}}
    assert field not in _snapshot(runtime).registry["assets"]["still"]
    runtime.timeline["registry"]["assets"]["still"][field] = "/v1/objects/sha256%3A" + "b" * 64
    with pytest.raises(ManagedRenderValidationError, match="retired media locator"):
        _snapshot(runtime)


def test_capture_precheck_keeps_the_route_and_names_unused_entries() -> None:
    # Composed capture sends its registry to the generic host unchanged, and
    # the host refuses every locator, so its pre-check must not drop routes.
    from astrid.packs.rendering.actions.render.managed_timeline import _runtime_snapshot_registry

    runtime = _Runtime(media=[{"media_id": "sha256:" + _ROUTE_HEX, "digest": _ROUTE_HEX}])
    registry = {"assets": {"stray": {
        "file": "/v1/objects/sha256%3A" + _ROUTE_HEX,
        "media_id": "sha256:" + _ROUTE_HEX,
    }}}
    with pytest.raises(ManagedRenderValidationError, match=r"file \(not used by any clip\)"):
        _runtime_snapshot_registry(
            registry, project_ref="demo", client=runtime,
            config={"tracks": [], "clips": []}, drop_redundant_object_routes=False,
        )


def test_visualize_prune_drops_stale_unused_asset_but_keeps_used_refusal() -> None:
    # banodoco/astrid-dev#1238: one stale registry entry no clip uses must not
    # block every visualize frame; a stale entry a clip does use still refuses.
    from astrid.packs.rendering.actions.render.managed_timeline import _runtime_snapshot_registry

    digest = "a" * 64
    runtime = _Runtime(media=[{"media_id": "m-good", "digest": digest}])
    registry = {"assets": {
        "good": {"media_id": "m-good", "content_sha256": digest},
        "stale": {"file": "/tmp/stale.mp4", "media_id": "m-stale", "content_sha256": "b" * 64},
    }}
    config = {"tracks": [], "clips": [{"id": "clip-good", "asset": "good"}]}
    pruned = _runtime_snapshot_registry(
        registry, project_ref="demo", client=runtime, config=config,
        drop_redundant_object_routes=False, prune_unused_invalid=True,
    )
    assert set(pruned["assets"]) == {"good"}
    assert pruned["assets"]["good"]["media_id"] == "m-good"
    assert pruned["assets"]["good"]["content_sha256"] == digest
    used_config = {"tracks": [], "clips": [{"id": "clip-stale", "asset": "stale"}]}
    with pytest.raises(ManagedRenderValidationError, match="clip-stale"):
        _runtime_snapshot_registry(
            registry, project_ref="demo", client=runtime, config=used_config,
            drop_redundant_object_routes=False, prune_unused_invalid=True,
        )
    # A clip reaches a registry asset through more than ``asset``: every form
    # must keep the stale entry (and the refusal must name that clip) instead
    # of pruning an asset the timeline actually plays.
    for clip in (
        {"id": "clip-source", "source": "stale"},
        {"id": "clip-source-map", "source": {"asset": "stale"}},
        {"id": "clip-assets", "assets": ["stale"]},
        {"id": "clip-bind", "params": {"mediaBindings": {"bg": "stale"}}},
        {"id": "clip-slots", "params": {"__astridAssets": {"badge": "stale"}}},
    ):
        with pytest.raises(ManagedRenderValidationError, match=clip["id"]):
            _runtime_snapshot_registry(
                registry, project_ref="demo", client=runtime,
                config={"tracks": [], "clips": [clip]},
                drop_redundant_object_routes=False, prune_unused_invalid=True,
            )


def test_route_to_another_object_is_still_a_retired_locator() -> None:
    runtime = _Runtime(media=[{"media_id": "sha256:" + _ROUTE_HEX, "digest": _ROUTE_HEX}])
    runtime.timeline["registry"] = {"assets": {"still": {
        "file": "/v1/objects/sha256%3A" + "b" * 64,
        "media_id": "sha256:" + _ROUTE_HEX,
    }}}
    with pytest.raises(ManagedRenderValidationError, match="retired media locator"):
        _snapshot(runtime)


def test_retired_locator_error_names_the_clip_and_the_repair() -> None:
    runtime = _Runtime()
    runtime.timeline["config"] = {
        "tracks": [{"id": "v1", "kind": "visual", "label": "V1"}],
        "clips": [{"id": "clip-1", "track": "v1", "clipType": "hold", "at": 0, "hold": 2, "asset": "hero"}],
    }
    runtime.timeline["registry"] = {"assets": {"hero": {"file": "/tmp/hero.png", "media_id": "media-1"}}}
    with pytest.raises(ManagedRenderValidationError, match=r"used by clip\(s\) clip-1") as caught:
        _snapshot(runtime)
    assert "--replace-asset hero=" in caught.value.details["recovery"]


def test_stale_and_archived_timelines_are_rejected() -> None:
    with pytest.raises(ValueError, match="stale timeline version"):
        _snapshot(_Runtime(), expected_version=2)
    with pytest.raises(ValueError, match="is archived"):
        _snapshot(_Runtime(archived=True))


def test_managed_preflight_requires_runtime_ref_and_rejects_file_mode(tmp_path: Path) -> None:
    with pytest.raises(CapabilityValidationError, match=r"requires timeline=.*timeline_ref="):
        _prepare_managed_render_inputs({}, project="demo")
    with pytest.raises(CapabilityValidationError, match="mutually exclusive"):
        _prepare_managed_render_inputs(
            {"timeline": "export.json", "timeline_ref": "main"},
            project="demo",
        )


def test_managed_preflight_resolves_selected_project_default_timeline() -> None:
    runtime = _Runtime()
    runtime.project["metadata"] = {"default_timeline_id": "main"}
    runtime.projects.current = lambda: _result(
        {"project": {"project_id": "project-demo", "slug": "demo"}}
    )
    prepared, authority = _prepare_managed_render_inputs(
        {}, project=None, _client=runtime
    )
    assert prepared["timeline_ref"] == "main"
    assert authority["project_slug"] == "demo"


def test_managed_preflight_rejects_malformed_frozen_speech_before_admission() -> None:
    runtime = _Runtime()
    speech = {
        "speech_annotations": [{
            "annotation_id": "speech-shotless-01",
            "start": 248.0,
            "end": 252.5,
            "text": "We stay with the ending.",
            "source_type": "verified_speech",
        }],
        "speech_occurrences": [{
            "occurrence_id": "speech-occurrence-speech-shotless-01",
            "annotation_id": "speech-shotless-01",
            "from": 0,
            "to": 297,
            "placement": 0,
            "speed": 1,
        }],
        "source_audio_digest": "sha256:" + "a" * 64,
        "annotation_digest": "sha256:" + "b" * 63,
    }
    with pytest.raises(CapabilityValidationError, match="annotation_digest must be a sha256 digest"):
        _prepare_managed_render_inputs(
            {"timeline_ref": "main", **speech}, project="demo", _client=runtime
        )


def test_managed_preflight_rejects_unmatched_speech_linkage() -> None:
    runtime = _Runtime()
    with pytest.raises(CapabilityValidationError, match="no matching annotation"):
        _prepare_managed_render_inputs(
            {
                "timeline_ref": "main",
                "speech_annotations": [{
                    "annotation_id": "segment_id=speech-shotless-01",
                    "start": 248.0,
                    "end": 252.5,
                    "text": "We stay with the ending.",
                    "source_type": "verified_speech",
                }],
                "speech_occurrences": [{
                    "occurrence_id": "speech-occurrence-speech-shotless-01",
                    "annotation_id": "speech-shotless-01",
                    "from": 0,
                    "to": 297,
                    "placement": 0,
                    "speed": 1,
                }],
            },
            project="demo",
            _client=runtime,
        )


def test_snapshot_validation_rejects_missing_registry_asset() -> None:
    runtime = _Runtime()
    runtime.timeline["config"] = {
        "output": {"resolution": "1920x1080", "fps": 30, "file": "fixture.mp4"},
        "tracks": [{"id": "visual", "kind": "visual", "label": "Visual"}],
        "clips": [{"id": "source", "at": 0, "track": "visual", "clipType": "video", "asset": "missing"}],
    }
    with pytest.raises(ValueError, match="missing registry asset"):
        validate_managed_render_snapshot(_snapshot(runtime))


def test_snapshot_validation_accepts_revision_pinned_astrid_element() -> None:
    from astrid.core.element import catalog as element_catalog

    descriptor = next(item for item in element_catalog.list_element_descriptors() if item["kind"] == "effect")
    runtime = _Runtime()
    runtime.timeline["config"] = {
        "tracks": [{"id": "visual", "kind": "visual", "label": "Visual"}],
        "clips": [{
            "id": "overlay",
            "at": 0,
            "hold": 1,
            "track": "visual",
            "clipType": descriptor["id"],
            "elementRef": {
                "id": descriptor["id"],
                "kind": "effect",
                "revision": descriptor["revision"],
            },
        }],
    }
    validate_managed_render_snapshot(_snapshot(runtime))


def test_snapshot_validation_rejects_stale_or_draft_pinned_element() -> None:
    from astrid.core.element import catalog as element_catalog

    descriptor = next(item for item in element_catalog.list_element_descriptors() if item["kind"] == "effect")
    runtime = _Runtime()
    base_clip = {
        "id": "overlay",
        "at": 0,
        "hold": 1,
        "track": "visual",
        "clipType": descriptor["id"],
    }
    runtime.timeline["config"] = {
        "tracks": [{"id": "visual", "kind": "visual", "label": "Visual"}],
        "clips": [{**base_clip, "elementRef": {"id": descriptor["id"], "kind": "effect", "revision": "sha256:stale"}}],
    }
    with pytest.raises(ManagedRenderValidationError, match="stale revision"):
        validate_managed_render_snapshot(_snapshot(runtime))

    runtime.timeline["config"]["clips"] = [{
        **base_clip,
        "elementRef": {"id": descriptor["id"], "kind": "effect", "revision": "draft-local"},
    }]
    with pytest.raises(ManagedRenderValidationError, match="preview-only"):
        validate_managed_render_snapshot(_snapshot(runtime))


def _render_clock() -> dict[str, object]:
    return {
        "authored_duration_frames": 8910,
        "render_duration_frames": 9000,
        "tail": {
            "policy": "unmapped_excess_rendered_region",
            "source_asset": "tail",
            "start_frame": 8910,
            "end_frame": 9000,
            "source_start_frame": 8910,
            "source_end_frame": 9000,
        },
    }


def _clock_runtime() -> _Runtime:
    digest = "a" * 64
    runtime = _Runtime(media=[{"media_id": "media-tail", "digest": digest}])
    runtime.timeline["config"] = {
        "tracks": [{"id": "visual", "kind": "visual", "label": "Visual"}],
        "clips": [{
            "id": "base", "track": "visual", "at": 0, "hold": 297,
            "clipType": "media", "asset": "base",
        }],
        "app": {"astrid_render_clock": _render_clock()},
        "output": {"resolution": "640x360", "fps": 30, "file": "fixture.mp4"},
    }
    runtime.timeline["registry"] = {
        "assets": {
            "base": {"media_id": "media-tail", "content_sha256": digest},
            "tail": {"media_id": "media-tail", "content_sha256": digest},
        }
    }
    return runtime


def test_render_clock_keeps_authored_and_rendered_extents_distinct() -> None:
    from astrid.core.timeline.duration import (
        render_clock,
        timeline_duration_frames,
        timeline_render_duration_frames,
    )

    timeline = {
        "clips": [{"at": 0, "hold": 297}],
        "app": {"astrid_render_clock": _render_clock()},
    }
    assert timeline_duration_frames(timeline, 30) == 8910
    assert timeline_render_duration_frames(timeline, 30) == 9000
    assert render_clock(timeline, 30)["tail"]["source_asset"] == "tail"


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda clock: clock.update(render_duration_frames=8910), "longer than authored"),
        (lambda clock: clock["tail"].update(end_frame=8999), "cover exactly"),
        (lambda clock: clock["tail"].update(policy="hold"), "policy"),
        (lambda clock: clock["tail"].update(source_asset=""), "source_asset"),
    ],
)
def test_render_clock_rejects_ambiguous_or_short_tail(mutate, message) -> None:
    from astrid.core.timeline.duration import timeline_render_duration_frames

    clock = _render_clock()
    mutate(clock)
    with pytest.raises(ValueError, match=message):
        timeline_render_duration_frames(
            {"clips": [{"at": 0, "hold": 297}], "app": {"astrid_render_clock": clock}},
            30,
        )


def test_managed_render_clock_requires_runtime_admitted_tail_identity() -> None:
    runtime = _clock_runtime()
    snapshot = _snapshot(runtime)
    validate_managed_render_snapshot(snapshot)
    assert snapshot.authority()["render_clock"]["render_duration_frames"] == 9000

    runtime.timeline["registry"]["assets"].pop("tail")
    with pytest.raises(ManagedRenderValidationError, match="tail source asset"):
        validate_managed_render_snapshot(_snapshot(runtime))


def test_snapshot_validation_accepts_music_bed_and_visible_title_tracks() -> None:
    digest = "b" * 64
    runtime = _Runtime(media=[{"media_id": "media-music", "digest": digest}])
    runtime.timeline["config"] = {
        "tracks": [
            {"id": "visual", "kind": "visual", "label": "Visual"},
            {"id": "titles", "kind": "visual", "label": "Titles"},
            {"id": "music", "kind": "audio", "label": "Music"},
        ],
        "clips": [
            {"id": "music-bed", "track": "music", "at": 0, "hold": 90, "clipType": "media",
             "asset": "music-bed", "volume": 1},
            {"id": "visible-title", "track": "titles", "at": 0, "hold": 60, "clipType": "text",
             "text": {"content": "Astrid"}},
        ],
        "output": {"resolution": "640x360", "fps": 30, "file": "fixture.mp4"},
    }
    runtime.timeline["registry"] = {
        "assets": {"music-bed": {"media_id": "media-music", "content_sha256": digest}}
    }

    snapshot = _snapshot(runtime)
    validate_managed_render_snapshot(snapshot)

    clips = {row["id"]: row for row in snapshot.config["clips"]}
    assert clips["music-bed"]["track"] == "music"
    assert clips["music-bed"]["asset"] in snapshot.registry["assets"]
    assert clips["visible-title"]["track"] == "titles"
    assert clips["visible-title"]["text"]["content"] == "Astrid"
    assert {"music", "titles"} <= {row["id"] for row in snapshot.config["tracks"]}


def test_snapshot_validation_rejects_incomplete_config_output() -> None:
    runtime = _Runtime()
    runtime.timeline["config"] = {"tracks": [], "clips": [], "output": {"resolution": [1920, 1080]}}
    with pytest.raises(ValueError, match="config.output is incomplete.*fps.*file"):
        validate_managed_render_snapshot(_snapshot(runtime))


def _profile() -> dict[str, object]:
    return {
        "width": 1920, "height": 1080, "fps_rational": [30, 1],
        "time_base": [1, 90000], "container": "mp4", "video_codec": "h264",
        "video_profile": None, "video_level": None, "pixel_format": "yuv420p",
        "audio_codec": "aac", "audio_sample_rate": 48000,
        "audio_channel_layout": "stereo", "duration_tolerance": 1,
    }


def test_render_profile_shape_type_and_canvas_mismatch_are_actionable(tmp_path: Path) -> None:
    runtime = _Runtime()
    with pytest.raises(CapabilityValidationError, match="flat RenderProfile v1"):
        _prepare_managed_render_inputs({"timeline_ref": "main", "profile": {"video": {}}}, project="demo", _client=runtime)
    bad_type = _profile(); bad_type["width"] = "1920"
    with pytest.raises(CapabilityValidationError, match="width must be an integer"):
        _prepare_managed_render_inputs({"timeline_ref": "main", "profile": bad_type}, project="demo", _client=runtime)
    bad_canvas = _profile(); bad_canvas.update(width=320, height=180, fps_rational=[24, 1])
    with pytest.raises(CapabilityValidationError, match="authored timeline canvas"):
        _prepare_managed_render_inputs({"timeline_ref": "main", "profile": bad_canvas}, project="demo", _client=runtime)


def test_legacy_shot_shell_is_rejected_before_render_admission() -> None:
    runtime = _Runtime()
    runtime.timeline["config"] = {"tracks": [], "clips": [{
        "id": "shot", "at": 0, "hold": 1, "clipType": "shot",
        "track": "picture",
        "params": {"shot_id": "shot-1", "timeline_document_id": "child"},
    }]}
    with pytest.raises(CapabilityValidationError, match="legacy clipType=shot"):
        _prepare_managed_render_inputs({"timeline_ref": "main"}, project="demo", _client=runtime)


def test_legacy_shot_review_context_is_rejected_before_projection() -> None:
    runtime = _Runtime()
    runtime.timeline["config"] = {"tracks": [], "clips": [{
        "id": "shot", "at": 1.25, "hold": 2.75, "clipType": "shot",
        "track": "picture",
        "params": {"shot_id": "shot-1", "timeline_document_id": "child"},
    }]}
    with pytest.raises(CapabilityValidationError, match="legacy clipType=shot"):
        _prepare_managed_render_inputs(
            {"timeline_ref": "main", "review": True, "review_context": {"shots": ["forged"]}},
            project="demo", _client=runtime,
        )


def test_unknown_effect_structured_schema_and_opaque_params_contracts() -> None:
    runtime = _Runtime()
    runtime.timeline["config"] = {"tracks": [{"id": "v", "kind": "visual", "label": "Visual"}], "clips": [{
        "id": "unknown", "at": 0, "track": "v", "clipType": "missing-effect", "hold": 1,
        "params": {"vendor": {"effect": "not-an-element"}},
    }]}
    with pytest.raises(ManagedRenderValidationError, match="unregistered reusable visual element"):
        validate_managed_render_snapshot(_snapshot(runtime))

    runtime.timeline["config"]["clips"][0].update(
        clipType="text",
        # Keep this a valid built-in text clip so the assertion below reaches
        # the deliberately malformed reusable-effect payload.
        text={"content": "fixture"},
    )
    runtime.timeline["config"]["clips"][0]["effects"] = [{"id": "bad", "params": {"amount": 1}}]
    with pytest.raises(ManagedRenderValidationError) as error:
        validate_managed_render_snapshot(_snapshot(runtime))
    assert error.value.details["path"].startswith("$.clips[0].effects")

    runtime.timeline["config"]["clips"][0].pop("effects")
    validate_managed_render_snapshot(_snapshot(runtime))


@pytest.mark.parametrize("clip_type,expected_pack", [("am-discord", True), ("am-invented", False)])
def test_unresolved_effect_reports_only_exact_moved_pack(clip_type, expected_pack, monkeypatch) -> None:
    from astrid.core.element import catalog

    monkeypatch.setattr(catalog, "list_effect_ids", lambda: [])
    runtime = _Runtime()
    runtime.timeline["config"] = {"tracks": [{"id": "v", "kind": "visual", "label": "V"}],
        "clips": [{"id": "missing", "at": 0, "track": "v", "clipType": clip_type, "hold": 1}]}
    with pytest.raises(ManagedRenderValidationError) as error:
        validate_managed_render_snapshot(_snapshot(runtime))
    assert error.value.details["path"] == "$.clips[0].clipType"
    assert error.value.details["validator"] == "registered_element_reference"
    assert ("astrid_motion" in str(error.value)) is expected_pack
    if expected_pack:
        assert "requires pack" in str(error.value)
        assert "ensure its element loads" in str(error.value)


def test_forged_animation_pin_does_not_nominate_project_snapshot() -> None:
    from astrid.core.rendering.project_elements import CARRIER

    runtime = _Runtime()
    ref = {"id": "am-invented", "kind": "animation", "packId": "astrid_motion",
           "revision": "sha256:" + "f" * 64}
    runtime.timeline["config"] = {"tracks": [{"id": "v", "kind": "visual", "label": "V"}],
        "clips": [{"id": "fake", "at": 0, "track": "v", "clipType": ref["id"], "hold": 1, "elementRef": ref}],
        "app": {CARRIER: [{"reference": ref}]}}
    with pytest.raises(ValueError, match="Project element snapshot missing") as error:
        _snapshot(runtime)
    assert "unsupported for managed render" not in str(error.value)


def test_alpha_mov_compatibility_requires_matching_profile(tmp_path: Path) -> None:
    runtime = _Runtime()
    runtime.timeline["config"] = {"metadata": {"astrid_layer": {"alpha": True}}, "tracks": [], "clips": []}
    with pytest.raises(CapabilityValidationError, match="incompatible explicit render profile"):
        profile = _profile(); profile["container"] = "mov"
        _prepare_managed_render_inputs({"timeline_ref": "main", "output_name": "alpha.mov", "profile": profile}, project="demo", _client=runtime)
    profile = _profile(); profile.update(container="mov", video_codec="prores", pixel_format="yuva444p12le", audio_codec="pcm_s16le")
    prepared, _authority = _prepare_managed_render_inputs({"timeline_ref": "main", "output_name": "alpha.mov", "profile": profile}, project="demo", _client=runtime)
    assert prepared["profile"] == profile


@pytest.mark.parametrize('data', [None, [[], 'more'], [[{'binding_id': 'bad'}], None]])
def test_render_rejects_incomplete_or_invalid_shot_text_snapshot(data):
    from astrid.sdk.render_shot_snapshot import shot_text_snapshot
    client = SimpleNamespace(shots=SimpleNamespace(list_text_bindings=lambda *args, **kwargs: _result(data)))
    with pytest.raises(CapabilityValidationError):
        shot_text_snapshot(client, 'project', 'shot')


def test_unsupported_clip_property_names_clip_and_property():
    from astrid.core.timeline.validators.timeline import validate_timeline

    with pytest.raises(ValueError, match=r"clip 'my-clip'.*unexpectedAppearance"):
        validate_timeline({'tracks': [{'id': 'v', 'kind': 'visual', 'label': 'V'}], 'clips': [
            {'id': 'my-clip', 'track': 'v', 'at': 0, 'unexpectedAppearance': 1}]})


@pytest.mark.parametrize('kind', ['text', 'effect-layer', 'example.effect', 'audio'])
def test_explicit_fit_on_nonmedia_names_clip_and_kind(kind):
    snapshot = SimpleNamespace(timeline_slug='main', registry={'assets': {}})
    config = {'tracks': [{'id': 'v', 'kind': 'visual'}],
              'clips': [{'id': 'bad', 'track': 'v', 'clipType': kind, 'fit': 'cover'}]}
    with pytest.raises(ManagedRenderValidationError, match=rf"bad.*fit.*{kind}"):
        managed_timeline._validate_render_element_clip_types(snapshot, config)


@pytest.mark.parametrize('kind', ['image', 'video', 'media'])
def test_visual_media_fit_is_admitted(kind):
    snapshot = SimpleNamespace(timeline_slug='main', registry={'assets': {'a': {'type': 'video/mp4'}}})
    config = {'tracks': [{'id': 'v', 'kind': 'visual', 'fit': 'cover'}],
              'clips': [{'id': 'good', 'track': 'v', 'clipType': kind, 'asset': 'a', 'fit': 'contain'}]}
    managed_timeline._validate_render_element_clip_types(snapshot, config)


# --- Plan 136 SWN-7: verify the cut-and-mix fixture through a real render ---
# The fixed SWN-2a request (V4) places one shared shot twice at 24 fps: u1
# frames [0, 72), u2 frames [72, 144) cut to [72, 132). A loose score clip
# spans [0, 144) throughout. V7 is excluded (bus gain is not implemented).
# Recipe, content hashes and expected frames live in the receipt fixture.
# The render lasts until the end of the last clip on any track, audio
# included (Plan 136 SWN-10): 144 frames, the score's end. The picture's
# content ends at frame 131 and frames 132 to 143 are black.
#
# Claims left (also in the receipt's ``claims_left``):
# 1. The ffmpeg renderer joins audio clips end to end instead of mixing them
#    at their timeline positions (the full mix holds 11.5 s of audio under
#    5.5 s of picture). That defect is scheduled as SWN-9 (Lead ruling
#    https://github.com/banodoco/astrid-dev/issues/4341#issuecomment-7674481289,
#    issue https://github.com/banodoco/astrid-dev/issues/4612). SWN-7
#    therefore proves the cut per stem and asserts nothing about the final
#    mix; the final-mix checks (u2 ends at frame 132, [132, 144) holds the
#    score alone, an overlap test) move to SWN-9.
# 2. Whether the Remotion path sums clips is SWN-8.
# 3. TF-1: installed edit, retry and undo; TF-1 must hear the full mix on the
#    installed build.

_SWN7_RECEIPT = Path(__file__).parent / "fixtures" / "swn7_v4_receipt.json"
_SWN7_W, _SWN7_H, _SWN7_FPS = 160, 90, 24


def _swn7_receipt() -> dict:
    return json.loads(_SWN7_RECEIPT.read_text(encoding="utf-8"))


def _swn7_ffmpeg(*args, inp: bytes | None = None) -> bytes:
    import subprocess

    return subprocess.run(
        ["ffmpeg", "-v", "error", "-y", *args], input=inp, check=True, capture_output=True
    ).stdout


def _swn7_media(tmp_path: Path, receipt: dict) -> dict[str, Path]:
    """Generate the fixed request's media from the receipt recipe."""
    recipe = receipt["recipe"]
    width, height, fps = recipe["width"], recipe["height"], recipe["fps"]
    raw_frames = b"".join(
        bytes([recipe["ramp_luma_base"] + n]) * (width * height)
        + bytes([128]) * (width * height // 2)
        for n in range(recipe["ramp_frames"])
    )
    tags = ["-color_range", "pc", "-colorspace", "bt709",
            "-color_primaries", "bt709", "-color_trc", "bt709"]
    ramp = tmp_path / "ramp.mp4"
    _swn7_ffmpeg(
        "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{width}x{height}",
        "-r", str(fps), *tags, "-i", "-", "-c:v", "libx264", "-crf", "0",
        "-pix_fmt", "yuv420p", *tags, "-r", str(fps), str(ramp),
        inp=raw_frames,
    )
    media = {"ramp": ramp}
    for name in ("tone", "score"):
        spec = recipe[name]
        path = tmp_path / f"{name}.wav"
        _swn7_ffmpeg(
            "-f", "lavfi", "-i",
            f"sine=frequency={spec['frequency_hz']}:sample_rate=48000:duration={spec['duration_s']}",
            "-af", f"volume={spec['volume']}", "-c:a", "pcm_s16le", str(path),
        )
        media[name] = path
    # Picture hashes are portable (lossless x264 of fixed raw frames, read
    # back as gray) and stay exact.
    decoded = {
        "ramp_raw_frames_sha256": hashlib.sha256(raw_frames).hexdigest(),
        "ramp_decoded_gray_sha256": hashlib.sha256(_swn7_ffmpeg(
            "-i", str(ramp), "-f", "rawvideo", "-pix_fmt", "gray", "-")).hexdigest(),
    }
    assert decoded == receipt["hashes"]["media"], decoded
    # Sound hashes are not: ffmpeg builds generate and resample the sine with
    # slightly different sample values, so the stored audio hashes are
    # informational (the environment the receipt was recorded in) and the
    # sources are checked by length, frequency and level instead.
    for name in ("tone", "score"):
        spec = recipe[name]
        pcm = _swn7_pcm(media[name])
        peak = _SWN7_SINE_FULL_SCALE * spec["volume"]
        _swn7_assert_tone(
            pcm, name=name, length=round(48000 * spec["duration_s"]),
            onset=0, end=round(48000 * spec["duration_s"]),
            frequency=spec["frequency_hz"], peak=peak,
        )
    return media


# ffmpeg's ``sine`` source peaks at 1/8 of 16-bit full scale (4096) before
# the recipe's ``volume``.
_SWN7_SINE_FULL_SCALE = 32768 / 8
_SWN7_RATE = 48000
_SWN7_SAMPLES_PER_FRAME = _SWN7_RATE // _SWN7_FPS  # 2,000 samples per video frame
# Stem length tolerance: AAC codes 1,024-sample frames, adds 1,024 samples of
# encoder priming and pads the tail to a frame boundary. Builds differ in how
# much of that the mp4 edit list trims on decode, so a stem may read up to
# two AAC frames (2,048 samples, about one video frame) long or short.
_SWN7_LENGTH_TOLERANCE = 2048
# Onset and end of a tone must round to the expected video frame: within
# half a frame (1,000 samples). The detected edge sits within a fraction of
# one 220 Hz or 110 Hz period (218 or 436 samples) of the true edge, AAC
# pre-echo is shorter, and decoders trim the encoder priming through the mp4
# edit list (observed edges here are within 20 samples). A one-frame shift
# of the cut (2,000 samples) fails with a 1,000-sample margin.
_SWN7_EDGE_TOLERANCE = _SWN7_SAMPLES_PER_FRAME // 2
# Level: RMS and peak within 10 percent of the expected sine level, which
# absorbs lossy coding at 192 kbit/s and generator rounding but not a
# changed gain (0.2 against 1.0, or the 0.8 tone at the score's 0.2).
_SWN7_LEVEL_TOLERANCE = 0.10


# Final-mix sample rule (audio.md, one rule for every level check): a mixed
# sample is within 0.001 of full scale (about 33 in 16-bit) of the sum it
# should equal. Mixing may requantise, so the mix is not bit-exact.
_SWN7_MIX_SAMPLE_TOLERANCE = 0.001 * 32768


def _swn7_difference(a, b) -> list[int]:
    """Sample-wise ``a - b`` over the shorter of the two."""
    return [x - y for x, y in zip(a, b)]


def _swn7_rms(values) -> float:
    import math

    return math.sqrt(sum(value * value for value in values) / len(values))


def _swn7_pcm(path: Path, *, channels: int = 1) -> "array.array":
    """Decode ``path``'s first audio stream to 16-bit PCM at 48 kHz and
    return its first channel (no downmix: a stereo stem is read as left)."""
    import array
    import sys

    pcm = array.array("h", _swn7_ffmpeg(
        "-i", str(path), "-map", "0:a:0", "-f", "s16le", "-ac", str(channels),
        "-ar", str(_SWN7_RATE), "-"))
    if sys.byteorder == "big":
        pcm.byteswap()
    return pcm[0::channels]


def _swn7_assert_tone(pcm, *, name: str, length: int, onset: int, end: int,
                      frequency: float, peak: float) -> None:
    """Check a decoded stem holds one sine at ``frequency`` and ``peak``
    on samples [onset, end) and silence elsewhere, within the build-portable
    tolerances above."""
    import math

    assert abs(len(pcm) - length) <= _SWN7_LENGTH_TOLERANCE, (name, len(pcm), length)
    threshold = peak * 0.25
    loud = [index for index, value in enumerate(pcm) if abs(value) > threshold]
    assert loud, (name, "silent")
    observed_onset, observed_end = loud[0], loud[-1] + 1
    assert abs(observed_onset - onset) <= _SWN7_EDGE_TOLERANCE, (name, observed_onset, onset)
    assert abs(observed_end - end) <= _SWN7_EDGE_TOLERANCE, (name, observed_end, end)
    # Level and frequency are read on the interior, one frame in from each
    # edge, so edge ramps and priming do not count.
    body = pcm[onset + _SWN7_EDGE_TOLERANCE:end - _SWN7_EDGE_TOLERANCE]
    rms = math.sqrt(sum(value * value for value in body) / len(body))
    assert abs(rms - peak / math.sqrt(2)) <= _SWN7_LEVEL_TOLERANCE * peak / math.sqrt(2), (
        name, "rms", rms, peak / math.sqrt(2))
    observed_peak = max(abs(value) for value in body)
    assert abs(observed_peak - peak) <= _SWN7_LEVEL_TOLERANCE * peak, (
        name, "peak", observed_peak, peak)
    crossings = sum(1 for a, b in zip(body, body[1:]) if (a < 0) != (b < 0))
    observed_frequency = crossings * _SWN7_RATE / (2 * len(body))
    assert abs(observed_frequency - frequency) <= 0.02 * frequency, (
        name, "frequency", observed_frequency, frequency)
    # Outside [onset, end) the stem is silent (beyond the edge tolerance).
    outside = list(pcm[:max(0, onset - _SWN7_EDGE_TOLERANCE)]) + list(
        pcm[end + _SWN7_EDGE_TOLERANCE:])
    assert all(abs(value) <= threshold for value in outside), (name, "not silent outside")


def _swn7_document(media_ids: dict[str, str]) -> dict:
    """The fixed SWN-2a request as a two-use document (V4, uncut)."""
    import copy as _copy

    from astrid.sdk.timeline.commit import _digest, _manifest
    from tests.sdk.test_timeline_commit_provider_document import document_fixture

    document = document_fixture()
    internal = document["internal_timeline_revisions"][0]
    payload = internal["payload"]
    payload["output"] = {"fps": _SWN7_FPS, "resolution": f"{_SWN7_W}x{_SWN7_H}"}
    payload["tracks"] = [
        {"id": "picture", "kind": "visual"},
        {"id": "audio", "kind": "audio", "volume": 0.2},
    ]
    payload["clips"] = [
        {"id": "pic", "track": "picture", "asset": "ramp", "clipType": "media", "at": 0, "hold": 3},
        {"id": "tone-a", "track": "audio", "asset": "tone-a", "clipType": "media", "at": 0, "hold": 3},
    ]
    payload["registry"]["assets"] = {
        "ramp": {"media_id": media_ids["ramp"], "type": "video", "file": "ramp.mp4"},
        "tone-a": {"media_id": media_ids["tone"], "type": "audio", "file": "tone.wav"},
    }
    internal["content_digest"] = _digest(payload)
    parent = document["parent_revision"]["payload"]
    parent["config"] = {
        "output": {"fps": _SWN7_FPS, "resolution": f"{_SWN7_W}x{_SWN7_H}"},
        "theme_overrides": {"visual": {"canvas": {"width": _SWN7_W, "height": _SWN7_H, "fps": _SWN7_FPS}}},
        "tracks": [{"id": "picture", "kind": "visual"}, {"id": "score", "kind": "audio"}],
        "clips": [{"id": "score", "clipType": "media", "track": "score",
                   "at": 0, "hold": 6, "asset": "score-source"}],
    }
    parent["clips"] = _copy.deepcopy(parent["config"]["clips"])
    parent["registry"] = {"assets": {
        "score-source": {"media_id": media_ids["score"], "type": "audio", "file": "score.wav"}}}
    for row, start_ms in zip(parent["occurrences"], (0, 3000)):
        row["placement"]["start_ms"] = start_ms
        row["duration_ms"] = 3000
        row["source_offset"] = {"start": 0, "end": 3000}
    document["parent_revision"]["content_digest"] = _digest(parent)
    fixture_media = "sha256:" + "1" * 64
    document["dependency_manifest"] = _manifest(
        document["shot_revisions"], document["internal_timeline_revisions"],
        [{"media_id": fixture_media, "content_digest": fixture_media}]
        + [{"media_id": media_ids[name], "content_digest": media_ids[name]}
           for name in ("ramp", "tone", "score")],
        [],
    )
    return document


def _swn7_project(document: dict):
    from astrid.core.timeline.shot_composition_projection import (
        project_runtime_parent_composition,
    )

    return project_runtime_parent_composition(
        {**document["parent_revision"], "project_id": document["project_id"],
         "timeline_id": document["timeline_id"]},
        shot_revisions=document["shot_revisions"],
        internal_timeline_revisions=document["internal_timeline_revisions"],
    )


def _swn7_timing_summary(config: dict) -> str:
    summary = {
        "tracks": [[track["id"], track["kind"]] for track in config["tracks"]],
        "clips": sorted(
            [clip["id"], clip["track"], clip.get("asset"), clip.get("at"),
             clip.get("hold"), clip.get("from"), clip.get("to")]
            for clip in config["clips"]
        ),
    }
    return hashlib.sha256(
        json.dumps(summary, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _swn7_clip(config: dict, clip_id: str) -> dict:
    return next(clip for clip in config["clips"] if clip["id"] == clip_id)


def _swn7_stem(tmp_path: Path, config: dict, registry: dict, clip_id: str):
    """Render ``config`` with its picture and only the audio clip ``clip_id``,
    and return that render's decoded sound."""
    import copy
    import subprocess

    from astrid.packs.rendering.rendering.renderers.ffmpeg.command import (
        RenderCommandInputs,
        build_render_command_from_inputs,
    )

    audio_tracks = {track["id"] for track in config["tracks"] if track["kind"] == "audio"}
    stem_config = copy.deepcopy(config)
    stem_config["clips"] = [
        clip for clip in stem_config["clips"]
        if clip["track"] not in audio_tracks or clip["id"] == clip_id
    ]
    assert sum(clip["track"] in audio_tracks for clip in stem_config["clips"]) == 1
    out = tmp_path / f"stem-{len(list(tmp_path.glob('stem-*.mp4')))}.mp4"
    subprocess.run(build_render_command_from_inputs(RenderCommandInputs(
        tmp_path / "stem-timeline.json", tmp_path / "stem-assets.json", out,
        stem_config, copy.deepcopy(registry),
    )), check=True, capture_output=True)
    return _swn7_pcm(out, channels=2)


def test_swn7_v4_cut_and_mix_fixture_renders_expected_frames(tmp_path: Path) -> None:
    import copy
    import shutil
    import subprocess

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg unavailable")

    from astrid.core.timeline.duration import clip_end_frame, clip_start_frame, timeline_duration_frames
    from astrid.packs.rendering.rendering.renderers.ffmpeg.command import (
        RenderCommandInputs,
        build_render_command_from_inputs,
    )
    from astrid.sdk.timeline._command_state import present
    from astrid.sdk.timeline.checkout import Checkout
    from astrid.sdk.timeline.commit import bundle_from_document, document_from_bundle
    from tests.editing_conformance.test_doc_patch_v2 import change, patch, submit
    from tests.sdk.test_timeline_commit_provider import DetachedRealm

    receipt = _swn7_receipt()
    expected = receipt["expected"]
    media = _swn7_media(tmp_path, receipt)
    media_ids = {
        name: "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        for name, path in media.items()
    }

    # Commit the fixed request, then the V4 cut (occ-b 3000 -> 2500 ms).
    document = _swn7_document(media_ids)
    before_projection = _swn7_project(document)
    before = before_projection.config
    realm = DetachedRealm(document)
    result = submit(
        realm,
        patch(change(["occurrences", "occurrence_id:occ-b", "duration_ms"],
                     present(3000), 2500)),
        reads=[],
    )
    assert result["data"]["status"] == "accepted"
    landed = realm.documents[realm.head["revision_id"]]

    # Save through Checkout, reload, and publish the stored document. The
    # cut last window is kept (Plan 136 SWN-3a); publish writes no window.
    checkout = Checkout(copy.deepcopy(bundle_from_document(landed)))
    assert checkout._sync_film_length() == []
    saved = checkout.save(tmp_path / "draft.json", quiet=True)
    reloaded = Checkout.load(saved)
    windows = {row["occurrence_id"]: row["duration_ms"] for row in reloaded.bundle["placements"]}
    assert windows == {"occ-a": 3000, "occ-b": 2500}
    published = document_from_bundle(copy.deepcopy(reloaded.bundle))
    landed_rows = {row["occurrence_id"]: row
                   for row in published["parent_revision"]["payload"]["occurrences"]}
    assert landed_rows["occ-b"]["duration_ms"] == 2500
    assert landed_rows["occ-a"]["duration_ms"] == 3000

    # Reloaded before rendering: timing vectors hold, the score and the
    # first use are untouched by the cut.
    projected = _swn7_project(published)
    assert _swn7_timing_summary(projected.config) == receipt["hashes"]["projected_timing_sha256"]
    placement = ("id", "track", "asset", "at", "hold", "from", "to")
    for clip_id in ("score", "occ-a:pic", "occ-a:tone-a"):
        assert {key: _swn7_clip(projected.config, clip_id).get(key) for key in placement} == {
            key: _swn7_clip(before, clip_id).get(key) for key in placement}
    u1_picture = _swn7_clip(projected.config, "occ-a:pic")
    u2_picture = _swn7_clip(projected.config, "occ-b:pic")
    u2_audio = _swn7_clip(projected.config, "occ-b:tone-a")
    score = _swn7_clip(projected.config, "score")
    assert (clip_start_frame(u1_picture, 24), clip_end_frame(u1_picture, 24)) == (0, 72)
    assert (clip_start_frame(u2_picture, 24), clip_end_frame(u2_picture, 24)) == (72, 132)
    assert (clip_start_frame(u2_audio, 24), clip_end_frame(u2_audio, 24)) == (72, 132)
    assert (clip_start_frame(score, 24), clip_end_frame(score, 24)) == (0, 144)

    # Render the reloaded projection through the ffmpeg backend and compare
    # the decoded luma at the V4 boundary frames. Frame 132 is past the
    # picture (black): the output runs to frame 144, the end of the score
    # clip above (SWN-10; it ended at frame 132 before).
    registry = copy.deepcopy(projected.registry)
    for entry in registry["assets"].values():
        entry["file"] = str(media[Path(entry["file"]).stem])
    inputs = RenderCommandInputs(
        tmp_path / "timeline.json", tmp_path / "assets.json", tmp_path / "out.mp4",
        copy.deepcopy(projected.config), registry,
    )
    rendered = subprocess.run(
        build_render_command_from_inputs(inputs), check=True, capture_output=True)
    assert rendered.returncode == 0
    decoded = _swn7_ffmpeg("-i", str(tmp_path / "out.mp4"),
                           "-f", "rawvideo", "-pix_fmt", "gray", "-")
    frame_size = _SWN7_W * _SWN7_H
    frame_count = len(decoded) // frame_size
    assert frame_count == expected["rendered_frame_count"] == 144
    assert frame_count == timeline_duration_frames(projected.config, 24)
    tolerance = expected["rendered_luma_tolerance"]
    for frame, luma in expected["frames"].items():
        if frame == "132":
            assert luma == "black"
            assert max(decoded[132 * frame_size:133 * frame_size]) <= _SWN10_BLACK_LUMA_MAX
        else:
            observed = decoded[int(frame) * frame_size]
            assert abs(observed - luma) <= tolerance, (frame, observed, luma)

    # Sound, read per stem (audio.md: each instance and the score are read
    # as separate per-track outputs). Each stem is the same reloaded
    # projection rendered with one audio clip kept, so placement comes from
    # the renderer, not from the test. u2's Tone A ends at frame 132; u1's
    # is whole on [0, 72); the score covers [0, 144) at its own level.
    tone, score_spec = receipt["recipe"]["tone"], receipt["recipe"]["score"]
    # The renderer lifts each mono source to stereo (aformat), and ffmpeg's
    # default mono-to-stereo rematrix puts the centre at -3 dB in each side.
    upmix = 1 / 2 ** 0.5
    tone_peak = _SWN7_SINE_FULL_SCALE * tone["volume"] * 0.2 * upmix  # track gain 0.2
    score_peak = _SWN7_SINE_FULL_SCALE * score_spec["volume"] * upmix  # gain 1.0
    frame = _SWN7_SAMPLES_PER_FRAME
    stems = {}
    for clip_id, start, end, frequency, peak in (
        ("occ-a:tone-a", 0, 72, tone["frequency_hz"], tone_peak),
        ("occ-b:tone-a", 72, 132, tone["frequency_hz"], tone_peak),
        ("score", 0, 144, score_spec["frequency_hz"], score_peak),
    ):
        stems[clip_id] = _swn7_stem(tmp_path, projected.config, registry, clip_id)
        _swn7_assert_tone(
            stems[clip_id], name=clip_id, length=max(end, 132) * frame,
            onset=start * frame, end=end * frame, frequency=frequency, peak=peak,
        )

    # The score is identical with and without the cut: the same score stem
    # rendered from the uncut request in this run, compared sample for
    # sample (exact, and portable because both renders share one ffmpeg).
    uncut_registry = copy.deepcopy(before_projection.registry)
    for entry in uncut_registry["assets"].values():
        entry["file"] = str(media[Path(entry["file"]).stem])
    uncut_score = _swn7_stem(tmp_path, before, uncut_registry, "score")
    assert len(uncut_score) == len(stems["score"])
    assert uncut_score == stems["score"]

    # Plan 136 SWN-9: the final mix (out.mp4's sound) sums the clips at
    # their timeline positions. Its length is the timeline's, 144 frames:
    # the score's end, which is also the score stem's length (the picture
    # ends at 132; a join end to end held 11.5 s here).
    mix = _swn7_pcm(tmp_path / "out.mp4", channels=2)
    assert abs(len(mix) - 144 * frame) <= _SWN7_LENGTH_TOLERANCE, (len(mix), 144 * frame)
    assert abs(len(mix) - len(stems["score"])) <= _SWN7_LENGTH_TOLERANCE
    # Taking the score stem away leaves Tone A alone, continuous from u1's
    # onset at 0 to u2's end at frame 132 and silent on [132, 144), at the
    # tone's own level and frequency (u1 and u2 are both Tone A at gain
    # 0.2, so the two uses read as one tone on [0, 132)).
    residual = _swn7_difference(mix, stems["score"])
    _swn7_assert_tone(
        residual, name="mix - score", length=144 * frame, onset=0, end=132 * frame,
        frequency=tone["frequency_hz"], peak=tone_peak,
    )
    # No gap and no doubling at the u1/u2 join (frame 72) or anywhere else
    # on [0, 132): every whole video frame of the residual holds the tone's
    # level. A use moved by one frame leaves a silent or doubled frame.
    for index in range(1, 131):
        rms = _swn7_rms(residual[index * frame:(index + 1) * frame])
        assert abs(rms - tone_peak / 2 ** 0.5) <= _SWN7_LEVEL_TOLERANCE * tone_peak / 2 ** 0.5, (
            "mix - score", "frame", index, rms)
    # [132, 144) holds the score alone: each sample within the level rule
    # (±0.001 of full scale) of the score stem, an edge tolerance in from
    # u2's end and from the stream's end.
    tail = range(132 * frame + _SWN7_EDGE_TOLERANCE, min(len(mix), len(stems["score"])) - _SWN7_EDGE_TOLERANCE)
    assert len(tail) >= 10 * frame
    worst = max(abs(mix[index] - stems["score"][index]) for index in tail)
    assert worst <= _SWN7_MIX_SAMPLE_TOLERANCE, ("score alone on [132, 144)", worst)

    # Informational: this environment's hashes, kept next to the recipe in
    # the receipt (``hashes.informational``), not compared.
    observed = {
        "tone_decoded_s16le_sha256": hashlib.sha256(_swn7_pcm(media["tone"]).tobytes()).hexdigest(),
        "score_decoded_s16le_sha256": hashlib.sha256(_swn7_pcm(media["score"]).tobytes()).hexdigest(),
        **{f"stem_{clip_id}_s16le_sha256": hashlib.sha256(pcm.tobytes()).hexdigest()
           for clip_id, pcm in stems.items()},
    }
    (tmp_path / "swn7_observed_hashes.json").write_text(
        json.dumps({"ffmpeg": _swn7_ffmpeg("-version").splitlines()[0].decode(),
                    "hashes": observed}, indent=2), encoding="utf-8")
    assert set(observed) == set(receipt["hashes"]["informational"]["values"])


def test_swn9_overlapping_audio_clips_sum_at_their_timeline_positions(tmp_path: Path) -> None:
    """Plan 136 SWN-9: two clips sounding together are summed on the
    timeline. Tone A (220 Hz, track gain 0.5) on frames [0, 48) and the
    score (110 Hz, gain 1.0) on [24, 72) under a 72-frame picture: the
    decoded mix is the sum of the two one-clip stems at every sample, the
    overlap [24, 48) reads both, and each clip sits at its own position."""
    import copy
    import shutil
    import subprocess

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg unavailable")

    from astrid.packs.rendering.rendering.renderers.ffmpeg.command import (
        RenderCommandInputs,
        build_render_command_from_inputs,
    )

    receipt = _swn7_receipt()
    media = _swn7_media(tmp_path, receipt)
    tone, score_spec = receipt["recipe"]["tone"], receipt["recipe"]["score"]
    config = {
        "output": {"fps": _SWN7_FPS, "resolution": f"{_SWN7_W}x{_SWN7_H}"},
        "theme_overrides": {"visual": {"canvas": {"width": _SWN7_W, "height": _SWN7_H, "fps": _SWN7_FPS}}},
        "tracks": [
            {"id": "picture", "kind": "visual"},
            {"id": "tone-track", "kind": "audio", "volume": 0.5},
            {"id": "score-track", "kind": "audio"},
        ],
        "clips": [
            {"id": "pic", "track": "picture", "asset": "ramp", "clipType": "media", "at": 0, "hold": 3},
            {"id": "tone", "track": "tone-track", "asset": "tone", "clipType": "media",
             "at": 0, "hold": 2, "from": 0},
            {"id": "score", "track": "score-track", "asset": "score", "clipType": "media",
             "at": 1, "hold": 2, "from": 0},
        ],
    }
    registry = {"assets": {
        "ramp": {"type": "video", "file": str(media["ramp"])},
        "tone": {"type": "audio", "file": str(media["tone"])},
        "score": {"type": "audio", "file": str(media["score"])},
    }}
    out = tmp_path / "overlap.mp4"
    subprocess.run(build_render_command_from_inputs(RenderCommandInputs(
        tmp_path / "timeline.json", tmp_path / "assets.json", out,
        copy.deepcopy(config), copy.deepcopy(registry),
    )), check=True, capture_output=True)
    mix = _swn7_pcm(out, channels=2)
    stem = {clip_id: _swn7_stem(tmp_path, config, registry, clip_id) for clip_id in ("tone", "score")}

    frame = _SWN7_SAMPLES_PER_FRAME
    upmix = 1 / 2 ** 0.5
    tone_peak = _SWN7_SINE_FULL_SCALE * tone["volume"] * 0.5 * upmix
    score_peak = _SWN7_SINE_FULL_SCALE * score_spec["volume"] * upmix
    # Each stem holds its clip alone at its position (the stems are the
    # reference the mix is compared with).
    _swn7_assert_tone(stem["tone"], name="tone stem", length=72 * frame, onset=0, end=48 * frame,
                      frequency=tone["frequency_hz"], peak=tone_peak)
    _swn7_assert_tone(stem["score"], name="score stem", length=72 * frame, onset=24 * frame,
                      end=72 * frame, frequency=score_spec["frequency_hz"], peak=score_peak)

    # The mix lasts as long as the picture and is the sum of the stems at
    # every sample, the overlap included. Before the overlap, where the
    # tone sounds alone, the level rule holds (±0.001 of full scale). From
    # the overlap on, the mix's AAC codes a two-tone signal the stems never
    # held, so its coding error differs from theirs (observed up to about
    # 0.002 of full scale here): there each sample is held to the file's
    # lossy-coding level tolerance (10 percent of the summed peak), which a
    # missing, doubled or one-frame-shifted clip (an error of a whole
    # clip's level) still fails.
    assert abs(len(mix) - 72 * frame) <= _SWN7_LENGTH_TOLERANCE, (len(mix), 72 * frame)
    length = min(len(mix), len(stem["tone"]), len(stem["score"]))
    error = [abs(mix[i] - stem["tone"][i] - stem["score"][i]) for i in range(length)]
    worst_alone = max(error[:24 * frame - _SWN7_EDGE_TOLERANCE])
    assert worst_alone <= _SWN7_MIX_SAMPLE_TOLERANCE, ("one clip alone: mix != stem", worst_alone)
    worst = max(error)
    assert worst <= _SWN7_LEVEL_TOLERANCE * (tone_peak + score_peak), ("mix != tone + score", worst)
    # Level at the overlap: two incoherent sines add in power.
    overlap = mix[24 * frame + _SWN7_EDGE_TOLERANCE:48 * frame - _SWN7_EDGE_TOLERANCE]
    expected_rms = ((tone_peak ** 2 + score_peak ** 2) / 2) ** 0.5
    assert abs(_swn7_rms(overlap) - expected_rms) <= _SWN7_LEVEL_TOLERANCE * expected_rms, (
        "overlap rms", _swn7_rms(overlap), expected_rms)
    # Positions, read from the mix: taking one stem away leaves the other
    # clip alone at its own onset and end.
    _swn7_assert_tone(_swn7_difference(mix, stem["score"]), name="mix - score", length=72 * frame,
                      onset=0, end=48 * frame, frequency=tone["frequency_hz"], peak=tone_peak)
    _swn7_assert_tone(_swn7_difference(mix, stem["tone"]), name="mix - tone", length=72 * frame,
                      onset=24 * frame, end=72 * frame, frequency=score_spec["frequency_hz"],
                      peak=score_peak)


# --- Plan 136 SWN-10: the real ffmpeg route admits overlapping audio and ---
# renders to the end of the last clip on any track, audio included (Lead
# ruling https://github.com/banodoco/astrid-dev/issues/4341, comment
# 7675517074; Remotion does the same, SWN-8 evidence/remotion-mix.md). V4's
# score ends at frame 144 and the picture at 132, so the render is 144
# frames: the picture's content to frame 131, black from 132, and the score
# alone under the black.

# Decoded gray of ffmpeg's black (limited-range Y 16) and of Remotion's
# black (luma 8 in SWN-8) both sit well under the ramp's darkest frame (24).
_SWN10_BLACK_LUMA_MAX = 16


def _swn10_render_through_ffmpeg_route(tmp_path: Path, monkeypatch, config: dict, registry: dict):
    """Render ``config`` through ``rendering.ffmpeg``'s own entry point (the
    route that checks ``structural_reasons`` and strict support before it
    builds the command), as the default route selection chooses it. Returns
    the render result and the output path."""
    import copy

    from astrid.core.rendering.contracts import FFMPEG_RENDERER_ID, SCHEMA_VERSION, RenderRequest
    from astrid.core.rendering.routing import choose_renderer
    from astrid.packs.rendering.rendering.renderers.ffmpeg import run as ffmpeg_run

    # The default route selection sends this timeline to ffmpeg even where
    # Remotion could run: structural_reasons has no refusal for it.
    assert choose_renderer(config, remotion_ok=True) == (FFMPEG_RENDERER_ID, None)
    # Provenance needs the installed Remotion composition package; it is not under test here.
    monkeypatch.setattr(ffmpeg_run.remotion_backend, "_render_provenance_payload", lambda **_kw: {})
    monkeypatch.setattr(ffmpeg_run.remotion_backend, "_effective_registry_state", lambda *_a, **_kw: None)
    workspace = tmp_path / "route"
    (workspace / "outputs").mkdir(parents=True)
    (workspace / "timeline.json").write_text(json.dumps(copy.deepcopy(config)), encoding="utf-8")
    (workspace / "assets.json").write_text(json.dumps(copy.deepcopy(registry)), encoding="utf-8")
    request = RenderRequest(
        schema_version=SCHEMA_VERSION,
        timeline_path=str(workspace / "timeline.json"),
        assets_registry_path=str(workspace / "assets.json"),
        output_name="out.mp4",
        backend_config={FFMPEG_RENDERER_ID: {}},
    )
    result = ffmpeg_run._protocol_render(request, workspace=workspace)
    assert result.backend_fragments[FFMPEG_RENDERER_ID]["render_path"] == "filter_graph"
    return result, workspace / "outputs" / "out.mp4"


def test_swn10_v4_renders_through_the_ffmpeg_route_to_the_end_of_the_last_clip(
    tmp_path: Path, monkeypatch
) -> None:
    import copy
    import shutil

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg unavailable")

    from astrid.core.timeline.duration import clip_end_frame, timeline_duration_frames
    from astrid.sdk.timeline._command_state import present
    from tests.editing_conformance.test_doc_patch_v2 import change, patch, submit
    from tests.sdk.test_timeline_commit_provider import DetachedRealm

    receipt = _swn7_receipt()
    expected = receipt["expected"]
    media = _swn7_media(tmp_path, receipt)
    media_ids = {
        name: "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        for name, path in media.items()
    }
    # V4: the fixed request with occ-b cut 3000 -> 2500 ms, projected; the
    # timing summary pins it to the receipt's (SWN-7 proves the save, reload
    # and publish of the same cut).
    realm = DetachedRealm(_swn7_document(media_ids))
    result = submit(
        realm,
        patch(change(["occurrences", "occurrence_id:occ-b", "duration_ms"], present(3000), 2500)),
        reads=[],
    )
    assert result["data"]["status"] == "accepted"
    projected = _swn7_project(realm.documents[realm.head["revision_id"]])
    assert _swn7_timing_summary(projected.config) == receipt["hashes"]["projected_timing_sha256"]
    config = copy.deepcopy(projected.config)
    registry = copy.deepcopy(projected.registry)
    for entry in registry["assets"].values():
        entry["file"] = str(media[Path(entry["file"]).stem])
    picture_end = max(clip_end_frame(clip, _SWN7_FPS) for clip in config["clips"]
                      if clip["id"] in ("occ-a:pic", "occ-b:pic"))
    assert picture_end == 132

    rendered, out = _swn10_render_through_ffmpeg_route(tmp_path, monkeypatch, config, registry)

    # Length: the end of the last clip on any track (the score's, 144), not
    # the picture's (132); the same as the fixture and the result's claim.
    decoded = _swn7_ffmpeg("-i", str(out), "-f", "rawvideo", "-pix_fmt", "gray", "-")
    frame_size = _SWN7_W * _SWN7_H
    assert len(decoded) % frame_size == 0
    frame_count = len(decoded) // frame_size
    assert frame_count == timeline_duration_frames(config, _SWN7_FPS) == expected["rendered_frame_count"] == 144
    assert rendered.video.duration_frames == 144
    # The picture's content ends at frame 131, then black to the end.
    tolerance = expected["rendered_luma_tolerance"]
    for frame, luma in expected["frames"].items():
        if luma != "black":
            observed = decoded[int(frame) * frame_size]
            assert abs(observed - luma) <= tolerance, (frame, observed, luma)
    assert decoded[131 * frame_size] > _SWN10_BLACK_LUMA_MAX + tolerance
    for frame in range(132, 144):
        pixels = decoded[frame * frame_size:(frame + 1) * frame_size]
        assert max(pixels) <= _SWN10_BLACK_LUMA_MAX, ("not black", frame, max(pixels))

    # The final mix, as SWN-9 asserts it: 144 frames long, Tone A from u1's
    # onset to u2's end at frame 132 at its own level with no gap or
    # doubling, and the score alone on [132, 144).
    tone, score_spec = receipt["recipe"]["tone"], receipt["recipe"]["score"]
    upmix = 1 / 2 ** 0.5
    tone_peak = _SWN7_SINE_FULL_SCALE * tone["volume"] * 0.2 * upmix  # track gain 0.2
    score_peak = _SWN7_SINE_FULL_SCALE * score_spec["volume"] * upmix
    frame = _SWN7_SAMPLES_PER_FRAME
    score_stem = _swn7_stem(tmp_path, config, registry, "score")
    _swn7_assert_tone(score_stem, name="score", length=144 * frame, onset=0, end=144 * frame,
                      frequency=score_spec["frequency_hz"], peak=score_peak)
    mix = _swn7_pcm(out, channels=2)
    assert abs(len(mix) - 144 * frame) <= _SWN7_LENGTH_TOLERANCE, (len(mix), 144 * frame)
    residual = _swn7_difference(mix, score_stem)
    _swn7_assert_tone(residual, name="mix - score", length=144 * frame, onset=0,
                      end=132 * frame, frequency=tone["frequency_hz"], peak=tone_peak)
    for index in range(1, 131):
        rms = _swn7_rms(residual[index * frame:(index + 1) * frame])
        assert abs(rms - tone_peak / 2 ** 0.5) <= _SWN7_LEVEL_TOLERANCE * tone_peak / 2 ** 0.5, (
            "mix - score", "frame", index, rms)
    tail = range(132 * frame + _SWN7_EDGE_TOLERANCE, min(len(mix), len(score_stem)) - _SWN7_EDGE_TOLERANCE)
    assert len(tail) >= 10 * frame
    worst = max(abs(mix[index] - score_stem[index]) for index in tail)
    assert worst <= _SWN7_MIX_SAMPLE_TOLERANCE, ("score alone on [132, 144)", worst)
    # And the score is really there under the black: its level, per frame.
    for index in range(133, 143):
        rms = _swn7_rms(mix[index * frame:(index + 1) * frame])
        assert abs(rms - score_peak / 2 ** 0.5) <= _SWN7_LEVEL_TOLERANCE * score_peak / 2 ** 0.5, (
            "score under black", index, rms)


def test_swn10_overlapping_audio_renders_through_the_ffmpeg_route(
    tmp_path: Path, monkeypatch
) -> None:
    """Tone A (frames [0, 48)) and the score ([24, 96)) overlap on [24, 48),
    and the score runs past the 72-frame picture to frame 96: the real
    ffmpeg route accepts the request, sums the clips at their positions and
    renders 96 frames, black after frame 71 (SWN-9's overlap, levels and
    tolerances, with the score lengthened past the picture)."""
    import shutil

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg unavailable")

    from astrid.packs.rendering.rendering.renderers.ffmpeg.support import structural_reasons

    receipt = _swn7_receipt()
    media = _swn7_media(tmp_path, receipt)
    tone, score_spec = receipt["recipe"]["tone"], receipt["recipe"]["score"]
    config = {
        "output": {"fps": _SWN7_FPS, "resolution": f"{_SWN7_W}x{_SWN7_H}"},
        "theme_overrides": {"visual": {"canvas": {"width": _SWN7_W, "height": _SWN7_H, "fps": _SWN7_FPS}}},
        "tracks": [
            {"id": "picture", "kind": "visual"},
            {"id": "tone-track", "kind": "audio", "volume": 0.5},
            {"id": "score-track", "kind": "audio"},
        ],
        "clips": [
            {"id": "pic", "track": "picture", "asset": "ramp", "clipType": "media", "at": 0, "hold": 3},
            {"id": "tone", "track": "tone-track", "asset": "tone", "clipType": "media",
             "at": 0, "hold": 2, "from": 0},
            {"id": "score", "track": "score-track", "asset": "score", "clipType": "media",
             "at": 1, "hold": 3, "from": 0},
        ],
    }
    registry = {"assets": {
        "ramp": {"type": "video", "file": str(media["ramp"])},
        "tone": {"type": "audio", "file": str(media["tone"])},
        "score": {"type": "audio", "file": str(media["score"])},
    }}
    assert structural_reasons(config) == []

    rendered, out = _swn10_render_through_ffmpeg_route(tmp_path, monkeypatch, config, registry)

    frame = _SWN7_SAMPLES_PER_FRAME
    decoded = _swn7_ffmpeg("-i", str(out), "-f", "rawvideo", "-pix_fmt", "gray", "-")
    frame_size = _SWN7_W * _SWN7_H
    assert len(decoded) // frame_size == rendered.video.duration_frames == 96
    assert abs(decoded[71 * frame_size] - 95) <= 1
    assert all(max(decoded[i * frame_size:(i + 1) * frame_size]) <= _SWN10_BLACK_LUMA_MAX
               for i in range(72, 96))

    mix = _swn7_pcm(out, channels=2)
    stem = {clip_id: _swn7_stem(tmp_path, config, registry, clip_id) for clip_id in ("tone", "score")}
    upmix = 1 / 2 ** 0.5
    tone_peak = _SWN7_SINE_FULL_SCALE * tone["volume"] * 0.5 * upmix
    score_peak = _SWN7_SINE_FULL_SCALE * score_spec["volume"] * upmix
    _swn7_assert_tone(stem["tone"], name="tone stem", length=72 * frame, onset=0, end=48 * frame,
                      frequency=tone["frequency_hz"], peak=tone_peak)
    _swn7_assert_tone(stem["score"], name="score stem", length=96 * frame, onset=24 * frame,
                      end=96 * frame, frequency=score_spec["frequency_hz"], peak=score_peak)
    assert abs(len(mix) - 96 * frame) <= _SWN7_LENGTH_TOLERANCE, (len(mix), 96 * frame)
    # The tone stem is as long as the picture (72 frames); past it, it is silence.
    tone_stem = list(stem["tone"]) + [0] * max(0, len(mix) - len(stem["tone"]))
    length = min(len(mix), len(stem["score"]))
    error = [abs(mix[i] - tone_stem[i] - stem["score"][i]) for i in range(length)]
    assert max(error[:24 * frame - _SWN7_EDGE_TOLERANCE]) <= _SWN7_MIX_SAMPLE_TOLERANCE
    assert max(error) <= _SWN7_LEVEL_TOLERANCE * (tone_peak + score_peak), ("mix != tone + score", max(error))
    overlap = mix[24 * frame + _SWN7_EDGE_TOLERANCE:48 * frame - _SWN7_EDGE_TOLERANCE]
    expected_rms = ((tone_peak ** 2 + score_peak ** 2) / 2) ** 0.5
    assert abs(_swn7_rms(overlap) - expected_rms) <= _SWN7_LEVEL_TOLERANCE * expected_rms, (
        "overlap rms", _swn7_rms(overlap), expected_rms)
    _swn7_assert_tone(_swn7_difference(mix, stem["score"]), name="mix - score", length=96 * frame,
                      onset=0, end=48 * frame, frequency=tone["frequency_hz"], peak=tone_peak)
    _swn7_assert_tone(_swn7_difference(mix, tone_stem), name="mix - tone", length=96 * frame,
                      onset=24 * frame, end=96 * frame, frequency=score_spec["frequency_hz"],
                      peak=score_peak)
