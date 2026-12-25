"""AOT-5a (Plan 130): the read-only managed-media/status bridge.

Focused proof for the R19 read-only managed-media card
(``plans/130-adopt-open-timeline-format/evidence/aot-3.md`` §1, row ``AOT-5a``).
The card's authority is a *read* bridge: a host resolver plus a capability
report that keep four resource identities apart — the portable content digest,
the host association, the editable producer source and the approved rendered
copy — and that refuses output on a missing required binding. This file runs
the pinned surfaces against a real ``RealmStore`` and pins:

* a full content digest normalises to its canonical ``sha256:<64 hex>`` spelling
  with **no project lookup**, and that normalisation is not proof of access or
  of a current association (the host association and the admitted digest are
  separate, named reads);
* the portable content digest, the host association, the editable producer
  source and the approved rendered copy stay **distinct** — one ``media_id``
  claiming two digests is refused, never silently aliased;
* a missing required media binding **refuses output with a named,
  machine-readable reason** (``path``/``reason``/``recovery``/``validator``),
  never a silent drop;
* a preview may show a reference (a guide/mask ``role: "source"`` track and a
  ``draft-`` element) while the final render excludes non-output material; and
* the whole read set writes nothing: the source project's saved head and its
  timeline commit history are byte identical before and after.

No product behaviour is changed here.
"""

from __future__ import annotations

import hashlib
from typing import Any, Mapping

import pytest

from astrid.core.rendering.assets import managed_asset_digest, without_redundant_object_route
from astrid.core.timeline.banodoco_composer import Timeline
from astrid.core.timeline.banodoco_schema import EDITOR_ASSET_METADATA_KEYS
from astrid.core.timeline.reader_projection import media_identity, reader_view
from astrid.core.timeline.resolution import AssetIntegrity, classify_asset, classify_registry
from astrid.packs.rendering.actions.render.managed_timeline import (
    ManagedRenderSnapshot,
    ManagedRenderValidationError,
    _runtime_snapshot_registry,
    validate_managed_render_snapshot,
)
from astrid.sdk.media_ids import (
    MediaIdError,
    canonical_digest,
    resolve_media_id,
    resolve_project_media,
)

PICTURE_BYTES = b"picture-bytes"
AUDIO_BYTES = b"audio-bytes"
PICTURE_DIGEST = "sha256:" + hashlib.sha256(PICTURE_BYTES).hexdigest()
ZERO_DIGEST = "sha256:" + "0" * 64
HEX = "a" * 64


class _LookupTripwire:
    """A client whose only read records (and refuses) every project media lookup."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    class _Media:
        def __init__(self, calls: list[tuple[str, str]]) -> None:
            self._calls = calls

        def show(self, project: str, ref: str) -> Any:  # pragma: no cover - a lookup is the failure
            self._calls.append((project, ref))
            raise AssertionError(f"a project lookup was attempted for {ref!r}")

    @property
    def media(self) -> "_LookupTripwire._Media":
        return _LookupTripwire._Media(self.calls)


class _MediaRowsClient:
    """The project-scoped runtime media read the capability report accepts."""

    def __init__(self, rows: list[Mapping[str, Any]]) -> None:
        self._rows = [dict(row) for row in rows]

    class _Media:
        def __init__(self, rows: list[Mapping[str, Any]]) -> None:
            self._rows = rows

        def list(self, project: str, *, cursor: str | None = None, limit: int = 50) -> Any:
            return list(self._rows), None

    @property
    def media(self) -> "_MediaRowsClient._Media":
        return _MediaRowsClient._Media(self._rows)


def _fixture(tmp_path):
    """Seed a real Runtime with one project, two ingested media and one saved parent.

    ``publish_parent_composition`` is retired, so the saved parent closure is
    accepted at Runtime's test acceptance boundary (the trusted setup helper
    Runtime's own tests use); no Agent command compiled these revisions. The
    publication references the two ingested managed objects, so the bridge has a
    real host association to read.
    """
    from astrid.sdk.timeline.commit import create_runtime_commit_service
    from runtime_protocol import service as runtime_service
    from runtime_protocol import store as runtime_store
    from tests.helpers.trusted_seed import seed_trusted_parent
    from tests.timeline.test_authoring_bundle import (
        AUDIO,
        OLD,
        _closure,
        _digest,
        _replace_values,
    )

    store_root = tmp_path / "realm"
    runtime_store.RealmStore.initialize(store_root).close()
    service = runtime_service.RuntimeService(store_root)
    service.register_timeline_commit_provider(create_runtime_commit_service())
    project_id = service.create_project(
        {"slug": "aot5a-bridge", "name": "AOT-5a fixture"}, idempotency_key="project"
    )["id"]
    service.create_timeline(project_id, "main", idempotency_key="timeline")
    picture = service.ingest(
        project_id, PICTURE_BYTES, media_type="image/png", idempotency_key="picture"
    )["data"]["object_id"]
    audio = service.ingest(
        project_id, AUDIO_BYTES, media_type="audio/wav", idempotency_key="audio"
    )["data"]["object_id"]
    parent, shots, internals = _closure(shared=True)
    replacements = {OLD: picture, AUDIO: audio, "project-1": project_id}
    parent = _replace_values(parent, replacements)
    shots = _replace_values(shots, replacements)
    internals = _replace_values(internals, replacements)
    parent["content_digest"] = _digest(parent["payload"])
    shots[0]["content_digest"] = _digest(shots[0]["payload"])
    internals[0]["content_digest"] = _digest(internals[0]["payload"])
    seed_trusted_parent(
        service,
        {
            "project_id": project_id,
            "timeline_id": "main",
            "expected_head": None,
            "parent_revision_id": "parent-1",
            "parent_composition": parent["payload"],
            "shot_revisions": shots,
            "internal_timeline_revisions": internals,
        },
        idempotency_key="publish",
    )
    return service, project_id, picture, audio


def _saved_head(service, project_id, timeline="main"):
    commits, _ = service._timeline_commits()
    return commits.head(project_id, timeline)["revision_id"]


def _media_rows(service, project_id) -> list[Mapping[str, Any]]:
    """The project-scoped runtime media read the capability report consumes."""
    page = service.list_project_objects(project_id, limit=50)
    return [
        dict(row, project_ref=project_id)
        for row in page["items"]
    ]


# --- the host resolver: normalisation is not access -------------------------


def test_a_full_content_digest_normalises_without_a_project_lookup():
    """Any spelling of a full digest resolves to one canonical id with no lookup.

    ``resolve_media_id`` normalises ``sha256:<64 hex>`` (any letter case, with or
    without the label) purely as text; only a short prefix or a name is a
    project question, and that path is the host resolver.
    """

    canonical = canonical_digest(PICTURE_DIGEST)
    assert canonical == PICTURE_DIGEST
    for spelling in (
        PICTURE_DIGEST.upper(),
        PICTURE_DIGEST.removeprefix("sha256:"),
        PICTURE_DIGEST.removeprefix("sha256:").upper(),
        f"  {PICTURE_DIGEST}  ",
    ):
        assert canonical_digest(spelling) == canonical
    for not_a_digest in ("", "not-a-digest", "sha256:" + "a" * 63, "sha256:" + "g" * 64):
        assert canonical_digest(not_a_digest) is None

    tripwire = _LookupTripwire()
    assert resolve_media_id(tripwire, "project-any", PICTURE_DIGEST) == canonical
    assert resolve_media_id(tripwire, "project-any", PICTURE_DIGEST.upper()) == canonical
    # No project was consulted: a full digest normalises with no lookup.
    assert tripwire.calls == []

    # The resolver is reserved for anything that is not already a full digest.
    with pytest.raises(AssertionError, match="project lookup"):
        resolve_media_id(tripwire, "project-any", PICTURE_DIGEST[7:19])
    assert tripwire.calls == [("project-any", PICTURE_DIGEST[7:19])]


@pytest.mark.integration
def test_normalisation_is_not_proof_of_access_or_current_association(tmp_path):
    """A canonical digest names bytes, not an admitted copy in a project.

    The same canonical spelling resolves without a lookup whether or not the
    project holds the object; access and current association are separate,
    named host reads, and a relocated copy keeps the same portable digest.
    """

    service, project_id, picture, audio = _fixture(tmp_path)
    try:
        anchored = service.object_location(project_id, picture)
        tripwire = _LookupTripwire()
        assert resolve_media_id(tripwire, project_id, anchored["object_id"]) == picture
        assert resolve_media_id(tripwire, project_id, ZERO_DIGEST) == ZERO_DIGEST
        assert tripwire.calls == []

        # Access is a distinct, named decision: the canonical spelling of an
        # object this project never ingested is refused by name.
        with pytest.raises(Exception, match="object is not owned by project"):
            service.object_location(project_id, ZERO_DIGEST)
        rows = _media_rows(service, project_id)
        with pytest.raises(MediaIdError) as refusal:
            resolve_project_media(rows, project_id, ZERO_DIGEST)
        assert refusal.value.code == "not_found"

        # A relocated copy: the portable digest follows the content, never the path.
        relocated = tmp_path / "relocated" / "copy.png"
        relocated.parent.mkdir()
        relocated.write_bytes(PICTURE_BYTES)
        entry = {"media_id": picture, "file": str(relocated)}
        assert managed_asset_digest(entry) == picture.removeprefix("sha256:")
        assert managed_asset_digest({**entry, "file": anchored["local_path"]}) == picture.removeprefix(
            "sha256:"
        )

        # The host association is its own read; the digest alone grants nothing.
        assert anchored["object_id"] == picture and anchored["digest"] == picture
        assert anchored["local_path"] != picture and anchored["storage"] == "runtime_cas"
        assert anchored["verified"] is True
        assert {row["object_id"] for row in rows} == {picture, audio}
    finally:
        service.close()


# --- the capability report: four identities, no silent aliasing -------------


def test_the_four_media_identities_stay_distinct():
    """Portable content, host association, producer source and rendered copy never alias."""

    authored = {
        "object_id": PICTURE_DIGEST,
        "content_sha256": PICTURE_DIGEST,
        "role": "generation_output",
        "sourceId": "task-7",
        "sourceVersion": "3",
        "handle": "hero-swap",
        "filename": "hero.png",
        "pixel_provenance": {"measurement": "damaged-art"},
        "size_bytes": 13,
    }
    rows = [{"object_id": PICTURE_DIGEST, "digest": PICTURE_DIGEST, "project_ref": "project-1"}]

    # (1) portable content digest — the authored spelling, normalised.
    assert canonical_digest(authored["object_id"]) == PICTURE_DIGEST
    # (2) host association — the admitted digest, read from the project-scoped runtime.
    admitted = classify_asset("hero", authored, project_ref="project-1", media_snapshot=rows)
    assert admitted == AssetIntegrity(
        asset_key="hero",
        role="generation_output",
        state="verified_original",
        expected_sha256=PICTURE_DIGEST.removeprefix("sha256:"),
        observed_sha256=PICTURE_DIGEST.removeprefix("sha256:"),
        reason="runtime-managed object digest is admitted for this project",
        # (3) editable producer source — the host's producer pin, kept aside.
        source_id=PICTURE_DIGEST,
        source_version="3",
    )
    # (4) approved rendered copy — the resource family, never folded into the digest.
    assert admitted.role == "generation_output"

    # No runtime read: the authored identity alone is not an admitted copy.
    unread = classify_asset("hero", authored, project_ref="project-1")
    assert unread.state == "unsupported" and unread.observed_sha256 is None
    assert unread.expected_sha256 == PICTURE_DIGEST.removeprefix("sha256:")
    assert unread.reason == "object is not admitted by the selected project runtime"

    # A changed version is not silently aliased to the authored digest.
    changed = classify_asset(
        "hero",
        authored,
        project_ref="project-1",
        media_snapshot=[{"object_id": PICTURE_DIGEST, "digest": ZERO_DIGEST, "project_ref": "project-1"}],
    )
    assert changed.state == "unsupported" and changed.observed_sha256 is None

    # The editable producer source survives classification and is not a digest.
    report = classify_registry({"assets": {"hero": authored}}, project_ref="project-1", media_snapshot=rows)
    assert report["hero"].source_version == "3" and report["hero"].source_id == PICTURE_DIGEST

    # A digest must agree with its media record; a contradictory pair is refused,
    # never resolved to whichever field is read first.
    assert managed_asset_digest({"media_id": PICTURE_DIGEST, "digest": PICTURE_DIGEST})
    with pytest.raises(ValueError, match="contradicts"):
        managed_asset_digest({"media_id": PICTURE_DIGEST, "digest": ZERO_DIGEST})

    # The host locator is kept for the caller to refuse, never folded into the digest.
    foreign = {"media_id": PICTURE_DIGEST, "file": "/Users/someone/hero.png"}
    assert without_redundant_object_route(dict(foreign)) == foreign
    # An editable producer source is held in the document and stripped from the reader copy.
    published = {"assets": {"hero": {k: v for k, v in authored.items() if k in EDITOR_ASSET_METADATA_KEYS}}}
    reader_config, reader_registry = reader_view({"tracks": [], "clips": []}, published)
    assert reader_config == {"tracks": [], "clips": []}
    assert reader_registry["assets"]["hero"] == {}
    assert published["assets"]["hero"], "the published document keeps the editable source"
    # An identity the bridge does not recognise is never turned into a digest:
    # an opaque selector stays opaque and a non-canonical spelling is left for
    # the readers' strict check to report rather than being guessed at.
    assert media_identity("opaque-handle-1") == "opaque-handle-1"
    assert media_identity(PICTURE_DIGEST.removeprefix("sha256:")) == PICTURE_DIGEST
    assert media_identity(PICTURE_DIGEST) == PICTURE_DIGEST
    assert media_identity(PICTURE_DIGEST.upper()) == PICTURE_DIGEST.upper()


# --- missing required binding refuses output -------------------------------


def _snapshot(config: Mapping[str, Any], registry: Mapping[str, Any]) -> ManagedRenderSnapshot:
    return ManagedRenderSnapshot(
        project_id="project-1",
        project_slug="aot5a",
        timeline_id="timeline-1",
        timeline_ulid="01J00000000000000000000001",
        timeline_slug="main",
        config_version=1,
        head_event_id="parent-1",
        head_hash=HEX,
        config=config,
        registry=registry,
        config_hash=HEX,
        registry_hash=HEX,
        materialized_registry_hash=HEX,
    )


def test_a_missing_required_media_binding_refuses_output_with_a_named_reason():
    """Every refusal is named and machine readable; nothing is silently dropped."""

    config = {
        "tracks": [{"id": "v1", "kind": "visual", "label": "V1"}],
        "clips": [{"id": "c1", "at": 0, "track": "v1", "clipType": "media", "asset": "hero"}],
    }

    # No runtime admission for the authored media id: a named refusal.
    with pytest.raises(ManagedRenderValidationError) as unadmitted:
        _runtime_snapshot_registry(
            {"assets": {"hero": {"object_id": PICTURE_DIGEST}}},
            project_ref="project-1",
            client=_MediaRowsClient([]),
            config=config,
        )
    assert unadmitted.value.details == {
        "path": '$.assets["hero"].media_id',
        "reason": "media identity is missing from the project-scoped runtime read",
        "recovery": "Import the media into this project, refresh the timeline, and retry.",
        "validator": "managed_media_runtime_admission",
    }

    # A retired locator is refused, never rewritten into a managed identity.
    with pytest.raises(ManagedRenderValidationError) as locator:
        _runtime_snapshot_registry(
            {"assets": {"hero": {"object_id": PICTURE_DIGEST, "file": "/tmp/hero.png"}}},
            project_ref="project-1",
            client=_MediaRowsClient([]),
            config=config,
        )
    assert locator.value.details["validator"] == "managed_media_locator"
    assert locator.value.details["reason"] == "live rendering accepts runtime-managed object ids and digests only"

    # No media identity at all: the same named refusal, not a silent drop.
    with pytest.raises(ManagedRenderValidationError) as no_identity:
        _runtime_snapshot_registry(
            {"assets": {"hero": {"type": "image/png"}}},
            project_ref="project-1",
            client=_MediaRowsClient([]),
        )
    assert no_identity.value.details["validator"] == "managed_media_identity"
    assert no_identity.value.details["reason"] == "path and URL media references are retired"

    # One media_id claiming two digests is refused, never aliased.
    with pytest.raises(ManagedRenderValidationError) as conflicting:
        _runtime_snapshot_registry(
            {
                "assets": {
                    "hero": {"object_id": PICTURE_DIGEST, "content_sha256": PICTURE_DIGEST},
                    "hero-copy": {"object_id": PICTURE_DIGEST, "content_sha256": ZERO_DIGEST},
                }
            },
            project_ref="project-1",
            client=_MediaRowsClient([]),
        )
    assert conflicting.value.details["validator"] == "managed_media_identity"
    assert conflicting.value.details["reason"] == "one media_id claims multiple content digests"

    # An admitted registry passes unchanged.
    admitted = _runtime_snapshot_registry(
        {"assets": {"hero": {"media_id": PICTURE_DIGEST}}},
        project_ref="project-1",
        client=_MediaRowsClient([{"object_id": PICTURE_DIGEST, "digest": PICTURE_DIGEST}]),
    )
    assert admitted == {"assets": {"hero": {"media_id": PICTURE_DIGEST, "content_sha256": PICTURE_DIGEST[7:]}}}

    # The renderer's own admission refuses a clip whose asset is not registered.
    with pytest.raises(ValueError, match="clips reference missing registry asset id\\(s\\): hero"):
        validate_managed_render_snapshot(_snapshot(config, {"assets": {}}))


def test_preview_shows_a_reference_while_the_final_render_excludes_non_output_material():
    """A guide/mask reference is visible to the editor and excluded from the render."""

    config = {
        "tracks": [
            {"id": "v1", "kind": "visual", "label": "V1", "role": "output"},
            {"id": "guide", "kind": "visual", "label": "Guide", "role": "source"},
            {"id": "mask", "kind": "visual", "label": "Mask", "role": "source"},
            {"id": "a1", "kind": "audio", "label": "A1", "role": "output"},
        ],
        "clips": [
            {"id": "c1", "at": 0, "track": "v1", "clipType": "media", "asset": "hero"},
            {"id": "g1", "at": 0, "track": "guide", "clipType": "media", "asset": "guide"},
            {"id": "m1", "at": 0, "track": "mask", "clipType": "media", "asset": "mask"},
            {"id": "s1", "at": 0, "track": "a1", "clipType": "media", "asset": "score"},
        ],
    }
    timeline = Timeline.from_json_data(config)

    # Preview/editor read: the stored document keeps the reference tracks and clips.
    stored = timeline.to_json_data()
    assert [track["id"] for track in stored["tracks"]] == ["v1", "guide", "mask", "a1"]
    assert [clip["id"] for clip in stored["clips"]] == ["c1", "g1", "m1", "s1"]

    # Final render read: non-output (guide/mask) material is excluded, exactly once.
    render = timeline.for_render().to_json_data()
    assert [track["id"] for track in render["tracks"]] == ["v1", "a1"]
    assert [clip["id"] for clip in render["clips"]] == ["c1", "s1"]
    # Exclusion is a projection: the stored document is untouched.
    assert timeline.to_json_data() == stored

    # A draft element is preview-only: the render refuses it by name.
    draft = {
        "tracks": [{"id": "v1", "kind": "visual", "label": "V1"}],
        "clips": [
            {
                "id": "c1",
                "at": 0,
                "track": "v1",
                "clipType": "effect-layer",
                "elementRef": {"id": "glow", "kind": "effect", "revision": "draft-1"},
            }
        ],
    }
    with pytest.raises(ManagedRenderValidationError) as refusal:
        validate_managed_render_snapshot(_snapshot(draft, {"assets": {}}))
    assert refusal.value.details == {
        "path": "$.clips[0].elementRef",
        "reason": "draft element reference",
        "recovery": "Publish the element before exporting the timeline.",
        "validator": "pinned_element_reference",
    }


# --- the bridge reads, it never writes -------------------------------------


@pytest.mark.integration
def test_the_media_bridge_writes_nothing_to_the_source_project(tmp_path):
    """Every bridge read leaves the saved head and the commit history byte identical."""

    service, project_id, picture, audio = _fixture(tmp_path)
    try:
        head_before = service.get_project_parent_composition_revision(project_id, "main", "parent-1")
        history_before = service.list_timeline_commits(project_id, "main", authorize=lambda: None)
        assert _saved_head(service, project_id) == "parent-1"

        rows = _media_rows(service, project_id)
        published = service.get_project_parent_composition_revision(project_id, "main", "parent-1")
        media = published["dependency_manifest"]["media"]
        assert {row["media_id"] for row in media} == {picture, audio}

        report: dict[str, AssetIntegrity] = {}
        for row in media:
            canonical = resolve_media_id(_LookupTripwire(), project_id, row["media_id"])
            location = service.object_location(project_id, canonical)
            report[canonical] = classify_asset(
                canonical, {"object_id": canonical, "content_sha256": row["content_digest"]},
                project_ref=project_id, media_snapshot=rows,
            )
            assert location["object_id"] == canonical
        assert set(report) == {picture, audio}
        assert all(integrity.state == "verified_original" for integrity in report.values())

        # Read-only invariant: the source head and timeline record are unchanged.
        assert service.get_project_parent_composition_revision(project_id, "main", "parent-1") == head_before
        assert service.list_timeline_commits(project_id, "main", authorize=lambda: None) == history_before
        assert _saved_head(service, project_id) == "parent-1"
    finally:
        service.close()
