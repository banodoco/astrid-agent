"""AOT-5 (Plan 130): accept the staged read candidate.

Focused proof for the combined R19 read-candidate card
(``plans/130-adopt-open-timeline-format/evidence/aot-3.md`` §1 row ``AOT-5``,
§6 ``RS1.2``).  The read surfaces proved separately by ``AOT-5a`` (the
managed-media resolver bridge), ``AOT-5b`` (the Agent read adapters and the
sheet/script views) and ``AOT-5d`` (the renderer bridge) must accept **one**
set of identical immutable inputs — one revision-pinned Runtime document plus
one ``timeline_snapshot`` (``{config, registry}``) projected from it.  This
file runs those pinned surfaces against one real document fixture and pins:

* **one admitted input set** — the renderer bridge admits exactly the frozen
  ``timeline_snapshot``; a missing, malformed or foreign snapshot is a typed
  ``RenderExportRefused``, and a snapshot whose ``config``/``registry`` differs
  from the pinned revision is refused by the admitted-source check instead of
  being silently re-derived (``_decode_spec``, ``mint_prepared_source``,
  ``VerifiedTimelineSource``);
* **fixture IDs agree** — the same authored clip resolves to the same stable
  identity through the Agent read adapter (``Checkout`` /
  ``astrid.sdk.timeline_address``), the sheet and script views
  (``astrid.sdk.timeline_sheet``, ``astrid.sdk.timeline_views.render_script``)
  and the renderer-bridge config, whose occurrence-namespaced clips carry the
  authored ``source_clip_id`` and the placement ``occurrence_id``; a
  formatting-only re-encoding of one revision yields the same addresses, sheet
  text and version digest;
* **pin drift is detected** — the document's own immutable payload digest, the
  admitted revision digest and the Runtime snapshot digest are each checked, so
  a changed pin is rejected rather than read from (``bundle_from_document``,
  ``mint_prepared_source``);
* **the mapping's exclusions are explicit refusals** — an operation absent from
  the exposed ``commands.operations()`` listing is ``unsupported_operation``,
  and a missing required media binding refuses output with a named,
  machine-readable reason (no silent engine downgrade, no shared-bus claim);
  and
* **inspection never publishes** — every read of the candidate leaves the pinned
  document byte identical.

No product behaviour is changed here.
"""

from __future__ import annotations

import copy
import hashlib
import json
from types import SimpleNamespace
from typing import Any, Mapping

import pytest

from astrid.core.rendering.verified_source import (
    VerifiedTimelineSource,
    mint_prepared_source,
)
from astrid.core.timeline.authoring_bundle import AuthoringBundleError
from astrid.core.timeline.shot_composition_projection import (
    ShotCompositionProjection,
    project_runtime_parent_composition,
)
from astrid.packs.rendering.actions.render.managed_timeline import (
    ManagedRenderValidationError,
    _runtime_snapshot_registry,
)
from astrid.packs.rendering.actions.render.task_adapter import (
    RenderExportRefused,
    _decode_spec,
)
from astrid.sdk import timeline_address as ta
from astrid.sdk.timeline import commands
from astrid.sdk.timeline._command_state import CommandError
from astrid.sdk.timeline.commit import bundle_from_document
from astrid.sdk.timeline.doc import _serialize
from astrid.sdk.timeline_checkout import Checkout
from astrid.sdk.timeline_sheet import parse_sheet, render_sheet, sheet_version
from astrid.sdk.timeline_views import render_script

from tests.timeline.test_authoring_bundle import _closure, _digest, _runtime_document

PROJECT = "project-1"
TIMELINE = "main"
PINNED_REVISION = "parent-1"
SHOT_REVISION = "shot-rev-1"
OTHER_DIGEST = "sha256:" + "b" * 64
SNAPSHOT_DIGEST = "sha256:" + "c" * 64
UNADMITTED_MEDIA = "sha256:" + "d" * 64


# --- the one pinned document and the one snapshot projected from it ---------


def _pinned_document() -> dict[str, Any]:
    """One revision-pinned Runtime document: a shared shot placed twice.

    The single shot ``shot-shared`` is pinned by occurrences ``occ-1`` and
    ``occ-2``, and its internal timeline carries ``picture-1`` and ``voice-1``
    under cut ``c1``; the parent carries its own clip ``direct``.  Both
    ``parent_revision.content_digest`` and every closure image digest are the
    real payload digests (``_digest``), so the document is a genuine
    immutable-revision image and not a hand-written approximation.
    """
    parent, shots, internals = _closure(shared=True)
    internal_clips = internals[0]["payload"]["clips"]
    internal_clips[0]["app"] = {"cut": "c1", "layer": "picture"}
    internal_clips[1]["app"] = {"cut": "c1", "layer": "voice"}
    for image in (parent, shots[0], internals[0]):
        image["content_digest"] = _digest(image["payload"])
    return _runtime_document(parent, shots, internals)


def _pinned_read() -> Checkout:
    """The Agent's read adapter over the pinned revision, without a Runtime."""
    return Checkout(bundle_from_document(_pinned_document()))


def _parent_revision(document: Mapping[str, Any]) -> dict[str, Any]:
    """The exact parent image the projection and the bridge read, pinned by id."""
    return {
        **document["parent_revision"],
        "project_id": document["project_id"],
        "timeline_id": document["timeline_id"],
    }


def _projection(document: Mapping[str, Any] | None = None) -> ShotCompositionProjection:
    """The renderer-face projection of the pinned closure: one document, one result."""
    source = _pinned_document() if document is None else document
    return project_runtime_parent_composition(
        _parent_revision(source),
        shot_revisions=source["shot_revisions"],
        internal_timeline_revisions=source["internal_timeline_revisions"],
    )


def _snapshot(document: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The **one** frozen ``timeline_snapshot`` every surface in this file reads."""
    projected = _projection(document)
    return {"config": copy.deepcopy(dict(projected.config)),
            "registry": copy.deepcopy(dict(projected.registry))}


def _task(snapshot: Mapping[str, Any], *, params: Mapping[str, Any] | None = None) -> Any:
    return SimpleNamespace(spec={
        "family": "render_export",
        "project_slug": "aot5-candidate",
        "timeline_snapshot": dict(snapshot),
        "params": {} if params is None else dict(params),
    })


def _digest_of(value: Any) -> str:
    return "sha256:" + hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _clip_identity(tl: Checkout) -> dict[str, str]:
    """``{address: clip id}``: the identity every view of this revision must agree on."""
    return {clip.address: clip.id for clip in tl.clips()}


def _face(clip: Mapping[str, Any]) -> Mapping[str, Any]:
    """The authored-provenance face of one projected renderer-bridge clip."""
    return clip["app"]["astrid_shot_composition"]


class _MediaRowsClient:
    """The project-scoped runtime media read the resolver bridge accepts."""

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


def _mint(document: Mapping[str, Any], snapshot: Mapping[str, Any], attempt, **overrides: Any):
    """Mint the Runtime-admitted source for the pinned revision exactly once."""
    timeline_path = attempt / "inputs" / "timeline.json"
    assets_path = attempt / "inputs" / "assets.json"
    timeline_path.parent.mkdir(parents=True, exist_ok=True)
    timeline_path.write_text(json.dumps(snapshot["config"], sort_keys=True), encoding="utf-8")
    assets_path.write_text(json.dumps(snapshot["registry"], sort_keys=True), encoding="utf-8")
    authority: dict[str, Any] = {
        "project_id": PROJECT,
        "timeline_id": TIMELINE,
        "parent_revision_id": PINNED_REVISION,
        "parent_content_digest": document["parent_revision"]["content_digest"],
        "snapshot_digest": SNAPSHOT_DIGEST,
        "expansion": {"children": [], "shots": [], "occurrences": []},
    }
    ref: dict[str, Any] = {
        "source_kind": "revision",
        "project_id": PROJECT,
        "timeline_id": TIMELINE,
        "revision_id": PINNED_REVISION,
        "revision_digest": document["parent_revision"]["content_digest"],
        "digest": SNAPSHOT_DIGEST,
    }
    ref.update(overrides.get("ref", {}))
    authority.update(overrides.get("authority", {}))
    return mint_prepared_source(
        ref=ref, authority=authority, snapshot=dict(snapshot),
        timeline_path=timeline_path, assets_path=assets_path, attempt=attempt,
    )


# --- one admitted input set -------------------------------------------------


def test_the_pinned_snapshot_is_the_sole_admitted_input() -> None:
    """The bridge admits exactly the frozen snapshot, and nothing it did not pin."""
    document = _pinned_document()
    snapshot = _snapshot(document)

    slug, config, registry, params = _decode_spec(_task(snapshot))
    assert slug == "aot5-candidate"
    assert config == snapshot["config"] and registry == snapshot["registry"]
    assert params == {}
    # The admitted input really is the pinned revision's projection, occurrence faces and all.
    assert [clip["id"] for clip in config["clips"]] == [
        "direct", "occ-1:picture-1", "occ-1:voice-1", "occ-2:picture-1", "occ-2:voice-1"]
    assert config["clips"][0] == document["parent_revision"]["payload"]["config"]["clips"][0]

    # A task with no frozen snapshot, or with a snapshot this bridge cannot read, is refused by name.
    no_snapshot = _task(snapshot)
    no_snapshot.spec.pop("timeline_snapshot")
    cases: list[tuple[Any, str]] = [
        (no_snapshot, "missing its timeline snapshot"),
        (_task({"config": [], "registry": {"assets": {}}}), "snapshot config is invalid"),
        (_task({"config": config, "registry": {}}), "snapshot registry is invalid"),
        (_task({"config": config, "registry": {"assets": []}}), "snapshot registry is invalid"),
    ]
    for task, message in cases:
        with pytest.raises(RenderExportRefused, match=message):
            _decode_spec(task)

    # A foreign family is refused by name rather than re-derived as this candidate.
    foreign = _task(snapshot)
    foreign.spec["family"] = "render_export_other"
    with pytest.raises(RenderExportRefused, match="family is incompatible"):
        _decode_spec(foreign)


def test_a_drifted_snapshot_is_refused_by_the_admitted_source(tmp_path) -> None:
    """The admitted source compares the snapshot it is handed against the pin it minted."""

    document = _pinned_document()
    snapshot = _snapshot(document)
    source = _mint(document, snapshot, tmp_path)

    # The exact pinned snapshot validates: the pin and the capture agree.
    source.validate_snapshot(copy.deepcopy(snapshot))

    # A snapshot re-derived from another revision is refused, never used.
    for drifted in (
        {**snapshot, "config": {**snapshot["config"],
                                "clips": [{**snapshot["config"]["clips"][0], "at": 99},
                                          *snapshot["config"]["clips"][1:]]}},
        {**snapshot, "registry": {"assets": {}}},
    ):
        with pytest.raises(ValueError, match="verified source capture (config|registry) differs"):
            source.validate_snapshot(drifted)


# --- fixture IDs agree across the read surfaces -----------------------------


def test_the_same_authored_object_keeps_one_identity_across_the_read_surfaces() -> None:
    """Agent reads, sheet/script views and the renderer-bridge config name one identity."""
    document = _pinned_document()
    tl = Checkout(bundle_from_document(document))
    authored = _clip_identity(tl)

    # (1) The Agent read adapter: clips keep their authored ids and addresses.
    assert authored == {"c1.picture": "picture-1", "c1.voice": "voice-1", "direct": "direct"}
    assert tl.base_revision == PINNED_REVISION

    # (2) The sheet view names the same cut and the same authored layers.
    sheet = parse_sheet(render_sheet(tl))
    assert [cut["id"] for cut in sheet["cuts"]] == ["c1"]
    assert [layer["name"] for layer in sheet["cuts"][0]["layers"]] == [
        "picture", "picture", "voice", "voice"]

    # (3) The script view names the same authored picture clip id, once per placed cut.
    script = render_script(tl.bundle)
    assert "CUT 1  picture-1" in script and "CUT 2  picture-1" in script

    # (4) The renderer-bridge config names each placed copy by the occurrence it
    # belongs to, and keeps the authored id verbatim beside it.
    config = _snapshot(document)["config"]
    occurrences = {row["occurrence_id"] for row in document["parent_revision"]["payload"]["occurrences"]}
    assert occurrences == {"occ-1", "occ-2"}
    placed = [clip for clip in config["clips"] if "astrid_shot_composition" in clip.get("app", {})]
    assert [(clip["id"], _face(clip)["source_clip_id"], _face(clip)["occurrence_id"]) for clip in placed] == [
        ("occ-1:picture-1", "picture-1", "occ-1"),
        ("occ-1:voice-1", "voice-1", "occ-1"),
        ("occ-2:picture-1", "picture-1", "occ-2"),
        ("occ-2:voice-1", "voice-1", "occ-2"),
    ]
    for clip in placed:
        face = _face(clip)
        assert clip["id"] == f"{face['occurrence_id']}:{face['source_clip_id']}"
        # Every renderer-bridge identity is an identity the Agent read adapter already reported.
        assert face["source_clip_id"] in set(authored.values())
        assert face["occurrence_id"] in occurrences
        assert face["shot_revision_id"] == SHOT_REVISION
        assert face["internal_timeline_revision_id"] == document["internal_timeline_revisions"][0]["revision_id"]

    # (5) The renderer identity carries the pin itself: the same revision, per occurrence.
    outputs = _projection(document).outputs
    assert [output["occurrence_id"] for output in outputs] == ["occ-1", "occ-2"]
    assert {output["output_identity"] for output in outputs} == {
        f"{PINNED_REVISION}:occ-1", f"{PINNED_REVISION}:occ-2"}


def test_a_shared_occurrence_is_refused_as_a_name_and_named_as_an_address() -> None:
    """One authored object placed twice: the read refuses a bare name and lists every copy."""
    tl = _pinned_read()

    # A bare clip id used by two placements is refused, with every occurrence listed and timed.
    with pytest.raises(ta.AddressError) as ambiguous:
        ta.resolve(tl, "picture-1")
    listing = str(ambiguous.value)
    assert listing.count("clip id picture-1") == 2
    assert "0.00–1.00 s" in listing and "1.00–2.00 s" in listing

    # The per-cut address is equally ambiguous here (the same cut is placed twice),
    # and one unplaced parent clip still resolves to exactly one target.
    with pytest.raises(ta.AddressError, match="c1.picture"):
        ta.resolve(tl, "c1.picture")
    assert ta.resolve(tl, "direct").clip.id == "direct"
    assert ta.resolve(tl, "direct").address == "direct"

    # The renderer-bridge config is the disambiguation: it names every copy by the
    # occurrence it belongs to, and the copies still share the one authored id.
    config = _snapshot()["config"]
    placed = [clip for clip in config["clips"] if "astrid_shot_composition" in clip.get("app", {})]
    assert [(_face(clip)["occurrence_id"], _face(clip)["source_clip_id"], clip["id"]) for clip in placed] == [
        ("occ-1", "picture-1", "occ-1:picture-1"),
        ("occ-1", "voice-1", "occ-1:voice-1"),
        ("occ-2", "picture-1", "occ-2:picture-1"),
        ("occ-2", "voice-1", "occ-2:voice-1"),
    ]
    assert len({clip["id"] for clip in config["clips"]}) == len(config["clips"]), "ids are unique"


def test_a_formatting_only_re_encoding_of_one_revision_keeps_the_same_ids(tmp_path) -> None:
    """Pretty content, compact key-sorted JSON and the saved file all name the same objects."""
    document = _pinned_document()
    tl = Checkout(bundle_from_document(document))
    authored = _clip_identity(tl)

    pretty = _serialize(tl.document())
    compact = json.dumps(tl.document(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert pretty != compact, "the two encodings must really differ"

    for text in (pretty, compact):
        view = Checkout(json.loads(text))
        assert view.document() == tl.document(), "a formatting-only pass changed authoring meaning"
        assert _clip_identity(view) == authored
        assert sheet_version(view) == sheet_version(tl)
        assert render_sheet(view) == render_sheet(tl)

    saved = tl.save(tmp_path / "working-copy.json", quiet=True)
    reloaded = Checkout.load(saved)
    assert _clip_identity(reloaded) == authored
    assert render_script(reloaded.bundle) == render_script(tl.bundle)


# --- pin drift is detected, never re-derived --------------------------------


@pytest.mark.parametrize(
    ("drift", "message"),
    [
        ("document-payload", "immutable payload digest mismatch"),
        ("revision-digest", "verified source revision digest differs"),
        ("snapshot-digest", "verified source snapshot digest differs from Runtime authority"),
        ("project-scope", "verified source project_id differs from admitted authority"),
    ],
)
def test_pin_drift_is_reported_by_the_document_or_the_admitted_source(
    tmp_path, drift: str, message: str,
) -> None:
    """A changed pin is rejected by name; the dependent read never falls back."""
    document = _pinned_document()
    snapshot = _snapshot(document)

    if drift == "document-payload":
        # The pinned payload changes but keeps its recorded digest: the document is refused.
        drifted = copy.deepcopy(document)
        drifted["parent_revision"]["payload"]["config"]["clips"][0]["at"] = 99
        with pytest.raises(AuthoringBundleError, match=message):
            bundle_from_document(drifted)
        return

    overrides = {
        "revision-digest": {"ref": {"revision_digest": OTHER_DIGEST}},
        "snapshot-digest": {"ref": {"digest": OTHER_DIGEST}},
        "project-scope": {"ref": {"project_id": "project-other"}},
    }[drift]
    with pytest.raises(ValueError, match=message):
        _mint(document, snapshot, tmp_path, **overrides)

    # The exact pin still mints and validates: the refusal is about the drifted pin, not the gate.
    _mint(document, snapshot, tmp_path / "exact").validate_snapshot(copy.deepcopy(snapshot))


def test_the_pinned_revision_digest_is_the_document_payload_digest() -> None:
    """The pin the bridge carries is the immutable payload digest, not a display value."""
    document = _pinned_document()
    parent = document["parent_revision"]
    assert parent["content_digest"] == _digest(parent["payload"])
    assert parent["revision_id"] == PINNED_REVISION

    # The digest is content-addressed, so a formatting-only re-encoding keeps the same pin ...
    compact = json.loads(json.dumps(document, sort_keys=True, separators=(",", ":")))
    assert _digest(compact["parent_revision"]["payload"]) == parent["content_digest"]
    assert _digest_of(compact) == _digest_of(document)
    # ... while a changed payload is a different pin, not a re-formatted one.
    changed = copy.deepcopy(document)
    changed["parent_revision"]["payload"]["config"]["clips"][0]["at"] = 99
    assert _digest(changed["parent_revision"]["payload"]) != parent["content_digest"]


# --- the mapping's exclusions are explicit refusals -------------------------


def test_the_operation_listing_is_the_authority_and_nothing_else_applies() -> None:
    """Outside the exposed listing nothing is applied; nothing that publishes is exposed."""
    listing = commands.operations()
    assert isinstance(listing, Mapping) and listing
    assert {"clip.move", "clip.add", "doc.patch", "producer.guard"} <= set(listing)
    assert not [name for name in listing if "publish" in name]
    assert [name for name in listing if name.startswith("producer.")] == ["producer.guard"]


@pytest.mark.parametrize("operation", ["track.patch", "clip.rename", "document.publish", "render.start"])
def test_an_operation_absent_from_the_listing_is_unsupported(operation: str) -> None:
    """An operation the read listing does not expose is refused by kind, never applied."""
    document = _pinned_document()
    before = _digest_of(document)
    with pytest.raises(CommandError) as refused:
        commands.execute(copy.deepcopy(document), [
            {"schema_version": 1, "op": operation, "version": "1", "select": "parent", "args": {}}])
    assert refused.value.kind == "unsupported_operation"
    assert operation in str(refused.value)
    assert _digest_of(document) == before


def test_a_missing_required_binding_refuses_output_by_name() -> None:
    """A binding the admitted runtime read cannot supply refuses output; nothing is dropped."""
    config = _snapshot()["config"]

    # No runtime admission for the authored media identity: a named, machine-readable refusal.
    with pytest.raises(ManagedRenderValidationError) as unadmitted:
        _runtime_snapshot_registry(
            {"assets": {"occ-1:old-picture": {"object_id": UNADMITTED_MEDIA}}},
            project_ref=PROJECT, client=_MediaRowsClient([]), config=config,
        )
    assert unadmitted.value.details["validator"] == "managed_media_runtime_admission"
    assert unadmitted.value.details["reason"] == (
        "media identity is missing from the project-scoped runtime read")
    assert unadmitted.value.details["path"] == '$.assets["occ-1:old-picture"].media_id'

    # No identity at all is the same refusal class, not a silent fall back to a path.
    with pytest.raises(ManagedRenderValidationError) as no_identity:
        _runtime_snapshot_registry(
            {"assets": {"occ-1:old-picture": {"type": "image/png"}}},
            project_ref=PROJECT, client=_MediaRowsClient([]), config=config,
        )
    assert no_identity.value.details["validator"] == "managed_media_identity"
    assert no_identity.value.details["reason"] == "path and URL media references are retired"

    # An admitted binding passes unchanged: the refusal is about the missing binding.
    admitted = _runtime_snapshot_registry(
        {"assets": {"occ-1:old-picture": {"object_id": UNADMITTED_MEDIA}}},
        project_ref=PROJECT,
        client=_MediaRowsClient([{"object_id": UNADMITTED_MEDIA, "digest": UNADMITTED_MEDIA}]),
        config=config,
    )
    assert admitted == {"assets": {"occ-1:old-picture": {
        "media_id": UNADMITTED_MEDIA, "content_sha256": UNADMITTED_MEDIA.removeprefix("sha256:")}}}


# --- inspection never publishes ---------------------------------------------


def test_the_combined_read_candidate_writes_nothing(tmp_path) -> None:
    """Every combined read leaves the pinned document and its closure byte identical."""
    document = _pinned_document()
    closure = _closure(shared=True)[0]
    document_before, closure_before = _digest_of(document), _digest_of(closure)

    tl = Checkout(bundle_from_document(copy.deepcopy(document)))
    snapshot = _snapshot(document)
    source = _mint(document, snapshot, tmp_path)

    # Every read surface this card combines, exercised in one pass.
    assert _clip_identity(tl) == {"c1.picture": "picture-1", "c1.voice": "voice-1", "direct": "direct"}
    assert [cut["id"] for cut in parse_sheet(render_sheet(tl))["cuts"]] == ["c1"]
    assert "picture-1" in render_script(tl.bundle)
    assert _decode_spec(_task(snapshot))[1] == snapshot["config"]
    source.validate_snapshot(copy.deepcopy(snapshot))
    assert _projection(document).outputs[0]["occurrence_id"] == "occ-1"
    assert ta.resolve(tl, "direct").clip.id == "direct"
    # An inspection is not an edit: the working copy reports no change against the pin.
    assert tl.changes(against=tl.document()) == []
    assert tl.base_revision == PINNED_REVISION

    # Read-only invariant: the pinned document, its closure input and the snapshot are unchanged.
    assert _digest_of(document) == document_before
    assert _digest_of(closure) == closure_before
    assert _digest_of(_snapshot(document)) == _digest_of(snapshot)


def test_the_admitted_source_reads_the_pinned_pair_it_was_minted_with(tmp_path) -> None:
    """The admitted source is an anchor to the exact pinned bytes, checked on every read."""
    document = _pinned_document()
    snapshot = _snapshot(document)
    source = _mint(document, snapshot, tmp_path)
    assert isinstance(source, VerifiedTimelineSource)

    binding = source.read()
    assert binding["ref"]["revision_id"] == PINNED_REVISION
    assert binding["ref"]["revision_digest"] == document["parent_revision"]["content_digest"]
    assert binding["authority"]["parent_content_digest"] == document["parent_revision"]["content_digest"]
    assert binding["snapshot"]["config"] == snapshot["config"]
    assert binding["snapshot"]["registry"] == snapshot["registry"]

    # The prepared pair the renderer would consume is the snapshot, byte for byte.
    source.validate(tmp_path / "inputs" / "timeline.json", tmp_path / "inputs" / "assets.json")

    # A binding file that changed under the anchor is refused, not re-read.
    (tmp_path / "inputs" / "assets.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="verified source prepared registry bytes differ"):
        source.validate(tmp_path / "inputs" / "timeline.json", tmp_path / "inputs" / "assets.json")
    # The anchor is host-owned: a caller cannot mint or forge one for a prepared pair.
    with pytest.raises(ValueError, match="verified timeline source is host-owned"):
        VerifiedTimelineSource(json.dumps([str(tmp_path / "inputs"), "sha256:" + "e" * 64]))
