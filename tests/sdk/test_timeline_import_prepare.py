from __future__ import annotations

import copy
import importlib.util
import json
import sys
import types
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.sdk.timeline._common import TimelineEditError
from astrid.sdk.timeline_duplicate import _duplicate, copy_content, id_map
from astrid.sdk.timeline_import_prepare import _document_id, _normalize_legacy_internal_assets, _retarget_owned_descriptor_scopes, check_import_manifest, prepare_import
from astrid.sdk.timeline_restructure import is_split


def test_legacy_internal_assets_are_reversible_and_registry_is_unchanged():
    original = {"a": {"media_id": "sha256:" + "a" * 64, "origin": "one"},
                "b": {"nested": {"arbitrary": [None, False]}}}
    registry = {"assets": {"a": {"media_id": "sha256:" + "b" * 64, "origin": "different"}}}
    source = {"shots": {"s": {"internal_timeline": {"assets": copy.deepcopy(original),
                                                         "registry": copy.deepcopy(registry)}}}}
    _normalize_legacy_internal_assets(source)
    result = source["shots"]["s"]["internal_timeline"]
    assert {entry["id"]: {k: v for k, v in entry.items() if k != "id"}
            for entry in result["assets"]} == original
    assert result["registry"] == registry


def test_legacy_import_canonicalizes_registry_and_internal_asset_dimensions():
    entry = {"media_id": "sha256:" + "a" * 64, "width": 1672, "height": 941, "resolution": "1672x941"}
    source = {"shots": {"s": {"internal_timeline": {
        "assets": {"a": copy.deepcopy(entry)},
        "registry": {"assets": {"a": copy.deepcopy(entry)}},
    }}}}
    _normalize_legacy_internal_assets(source)
    internal = source["shots"]["s"]["internal_timeline"]
    expected = {"media_id": entry["media_id"], "resolution": "1672x941"}
    assert {key: value for key, value in internal["assets"][0].items() if key != "id"} == expected
    assert internal["registry"]["assets"]["a"] == expected


@pytest.mark.parametrize("assets", [{"": {}}, {"a": None}, {"a": 2}, {"a": {"id": "a"}},
                                     {"a": {"id": "other"}}])
def test_legacy_internal_assets_refuse_ambiguous_or_invalid_entries(assets):
    source = {"shots": {"s": {"internal_timeline": {"assets": assets}}}}
    original = copy.deepcopy(source)
    with pytest.raises(TimelineEditError):
        _normalize_legacy_internal_assets(source)
    assert source == original


def test_legacy_asset_key_matching_source_shot_id_is_refused():
    source = {"shots": {"shot-one": {"internal_timeline": {"assets": {"shot-one": {"type": "image"}}}}}}
    with pytest.raises(TimelineEditError):
        _normalize_legacy_internal_assets(source)


def test_legacy_assets_normalization_preserves_media_discovery():
    from astrid.core.timeline.authoring_bundle import authoring_media_inventory

    source = _source_bundle()
    internal = source["shots"]["A"]["internal_timeline"]
    # A legacy mirror can differ from the registry without implying a new edit.
    internal["assets"] = {"P": {"media_id": "sha256:" + "b" * 64, "type": "image"}}
    before = authoring_media_inventory(source)
    _normalize_legacy_internal_assets(source)
    after = authoring_media_inventory(source)
    selected = lambda report: {row["media_id"] for row in report["media"] if row["selected"]}
    unresolved = lambda report: {(row["selector"], row["error"]) for row in report["unresolved"]}
    assert selected(before) == selected(after)
    assert unresolved(before) == unresolved(after)


def test_archive_retargets_only_declared_owned_scopes():
    source = {"project_id": "old", "shots": {"s": {"payload": {
        "audio": {"scope": {"project_id": "old", "realm": "retained"},
                  "source": {"scope": {"project_id": "provenance"}}},
        "assets": [{"scope": {"project_id": "old", "other": 3}, "object_id": "same"},
                   {"object_id": "unscoped"}],
        "opaque": {"project_id": "old"},
    }}}}
    _retarget_owned_descriptor_scopes(source, "new")
    payload = source["shots"]["s"]["payload"]
    assert payload["audio"]["scope"] == {"project_id": "new", "realm": "retained"}
    assert payload["audio"]["source"]["scope"]["project_id"] == "provenance"
    assert payload["assets"] == [{"scope": {"project_id": "new", "other": 3}, "object_id": "same"},
                                  {"object_id": "unscoped"}]
    assert payload["opaque"]["project_id"] == "old"


def test_archive_refuses_foreign_project_descriptor_scope():
    source = {"project_id": "old", "shots": {"s": {"payload": {
        "audio": {"scope": {"project_id": "someone-else"}}
    }}}}
    with pytest.raises(TimelineEditError, match="different source project"):
        _retarget_owned_descriptor_scopes(source, "new")


def test_retargeted_archive_descriptors_pass_composition_graph_validation():
    from astrid.core.timeline.shot_composition import ShotCompositionValidationError, validate_shot_composition

    path = Path(__file__).parents[1] / "fixtures" / "timeline" / "shot_composition.json"
    graph = json.loads(path.read_text(encoding="utf-8"))
    target = graph["project"]["project_id"]
    revision = graph["shot_revisions"][0]
    payload = {"audio": copy.deepcopy(revision["audio"]), "assets": copy.deepcopy(revision["assets"])}
    payload["audio"]["scope"]["project_id"] = "source-project"
    for asset in payload["assets"]:
        asset["scope"]["project_id"] = "source-project"
    revision["audio"], revision["assets"] = payload["audio"], payload["assets"]
    with pytest.raises(ShotCompositionValidationError, match="scope.project_id"):
        validate_shot_composition(graph)
    source = {"project_id": "source-project", "shots": {"s": {"payload": payload}}}
    _retarget_owned_descriptor_scopes(source, target)
    validate_shot_composition(graph)


def test_prepare_import_publishes_target_owned_descriptor_scopes(monkeypatch):
    source = _source_bundle()
    payload = source["shots"]["A"]["payload"]
    payload["audio"] = {"scope": {"project_id": source["project_id"], "realm": "kept"},
                        "source": {"project_id": "original-provenance"}}
    payload["assets"] = [{"scope": {"project_id": source["project_id"], "tag": "kept"},
                          "other": "unchanged"}]
    original = copy.deepcopy(source)
    _inventory(monkeypatch, [])
    result = prepare_import(source, {"format": "astrid.timeline/1", "elements": []}, {},
                            "target-project", elements=[], timeline_id="target-timeline")
    copied = result["publication"]["shot_revisions"][0]["payload"]
    assert copied["audio"]["scope"] == {"project_id": "target-project", "realm": "kept"}
    assert copied["assets"][0]["scope"] == {"project_id": "target-project", "tag": "kept"}
    assert copied["audio"]["source"]["project_id"] == "original-provenance"
    assert source == original


def _source_bundle() -> dict:
    path = Path(__file__).parents[1] / "editing_scenarios" / "fixtures" / "empty.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _chapter_bundle() -> dict:
    helper_path = Path(__file__).with_name("test_timeline_restructure.py")
    spec = importlib.util.spec_from_file_location("timeline_restructure_fixture", helper_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    flat = module.flat_film()
    for shot in flat["shots"].values():
        assets = shot["internal_timeline"]["registry"]["assets"]
        for index, asset in enumerate(assets.values(), start=1):
            asset["media_id"] = "sha256:" + f"{index:064x}"
        shot["base_internal_timeline"] = copy.deepcopy(shot["internal_timeline"])
    flat["project_id"] = "source-project"
    stored = module.split(flat)
    stored["parent"]["config"]["bundle"] = {
        "transcriptReferences": {
            "schema": "media.transcript.references/v1",
            "associations": [{"assetId": "P", "documentId": "transcript:source"}],
        },
    }
    return stored


def _inventory(monkeypatch, entries):
    module = types.ModuleType("astrid.sdk.timeline_export")
    module.inventory_elements = lambda _bundle, *, elements=None: copy.deepcopy(entries)
    monkeypatch.setitem(sys.modules, "astrid.sdk.timeline_export", module)


def test_copy_content_accepts_a_bundle_file(tmp_path):
    source = _source_bundle()
    path = tmp_path / "timeline.json"
    path.write_text(json.dumps(source), encoding="utf-8")
    copied, _ = copy_content(path, copy.deepcopy(source), new_slug="file-copy")
    assert list(copied["shots"]) == ["file-copy-A"]


def test_copy_content_preserves_parent_extensions_and_remaps_ids():
    source = _source_bundle()
    source_shot = source["placements"][0]["shot_id"]
    source_occurrence = source["placements"][0]["occurrence_id"]
    source["parent"]["extension"] = {
        "shot": source_shot,
        "occurrence": source_occurrence,
        "nested": [{"shot": source_shot}],
    }
    source["parent"]["occurrences"] = [{"shot_id": source_shot, "occurrence_id": source_occurrence}]

    copied, _ = copy_content(source, {"parent": {}, "shots": {}, "placements": []}, new_slug="extension-copy")
    target_shot = copied["placements"][0]["shot_id"]
    target_occurrence = copied["placements"][0]["occurrence_id"]
    assert copied["parent"]["extension"] == {
        "shot": target_shot,
        "occurrence": target_occurrence,
        "nested": [{"shot": target_shot}],
    }
    assert "occurrences" not in copied["parent"]


def test_duplicate_accepts_a_file_source_through_shared_copy_path(tmp_path, monkeypatch):
    source = _source_bundle()
    path = tmp_path / "timeline.json"
    path.write_text(json.dumps(source), encoding="utf-8")

    calls = []

    class Timelines:
        def import_timeline(self, project, body, **kwargs):
            calls.append((project, body, kwargs))
            return SimpleNamespace(ok=True, data={"timeline_id": body["timeline_id"], "new_head": "new-head"})

    class Client:
        timelines = Timelines()
        projects = SimpleNamespace(show=lambda ref: SimpleNamespace(ok=True, data={"project_id": ref}))

    monkeypatch.setattr("astrid.sdk.timeline_export._list_transcript_documents", lambda *_args: [])
    result = _duplicate(Client(), "p", path, slug="file-duplicate", name=None, revision_id=None)
    assert result["timeline_id"] == "file-duplicate"
    assert result["shots"] == 1
    assert calls[0][1]["source"] == {"via": "python"}
    assert calls[0][1]["publication"]["expected_head"] is None


def test_check_import_manifest_reports_unpinned_missing_and_different():
    manifest = {
        "format": "astrid.timeline/1",
        "elements": [
            {"packId": "astrid_motion", "kind": "effect", "id": "gone", "revision": "sha256:old", "pinned": False},
            {"packId": "astrid_motion", "kind": "effect", "id": "changed", "revision": "sha256:old", "pinned": False},
        ],
    }
    result = check_import_manifest(manifest, elements=[
        {"packId": "astrid_motion", "kind": "effect", "id": "changed", "revision": "sha256:new"},
    ])
    assert [row["id"] for row in result["missing_effects"]] == ["gone"]
    assert [row["id"] for row in result["different_effects"]] == ["changed"]


def test_check_import_manifest_accepts_only_unpinned_unresolved_empty_pack_identity():
    unresolved = {"packId": "", "kind": "effect", "id": "not-installed", "revision": "", "pinned": False}
    result = check_import_manifest({"format": "astrid.timeline/1", "elements": [unresolved]}, elements=[])
    assert result == {"missing_effects": [unresolved], "different_effects": []}

    for invalid in (
        {"kind": "effect", "id": "not-installed", "pinned": False},
        {"packId": None, "kind": "effect", "id": "not-installed", "pinned": False},
        {"packId": 7, "kind": "effect", "id": "not-installed", "pinned": False},
    ):
        with pytest.raises(TimelineEditError, match="packId to be a string"):
            check_import_manifest({"format": "astrid.timeline/1", "elements": [invalid]}, elements=[])

    for invalid in (
        {**unresolved, "revision": "rev-a", "pinned": True},
        {key: value for key, value in unresolved.items() if key != "pinned"},
    ):
        with pytest.raises(TimelineEditError, match="requires pinned=false when packId is empty"):
            check_import_manifest({"format": "astrid.timeline/1", "elements": [invalid]}, elements=[])


def test_blank_manifest_pack_cannot_hide_catalogued_project_pack_element():
    source = _source_bundle()
    clip = {"id": "project-effect", "clipType": "project-glow", "track": "effects", "at": 0, "hold": 1}
    source["parent"]["clips"] = [clip]
    source["parent"]["config"]["clips"] = [copy.deepcopy(clip)]
    manifest = {"format": "astrid.timeline/1", "elements": [
        {"packId": "", "kind": "effect", "id": "project-glow", "revision": "", "pinned": False},
    ]}
    with pytest.raises(TimelineEditError, match="inventory does not match"):
        prepare_import(
            source, manifest, {}, "target", elements=[
                {"packId": "project_0123456789abcdefabcd", "kind": "effect", "id": "project-glow", "revision": "rev"},
            ], timeline_id="target-timeline",
        )


def test_builtin_hold_clip_round_trips_through_inventory_and_prepare():
    from astrid.core.element.catalog import list_element_descriptors
    from astrid.sdk.timeline_export import inventory_elements

    source = _source_bundle()
    builtins = [
        {"id": "legacy-hold", "clipType": "hold", "track": "type", "at": 0, "hold": 1},
        {"id": "effect-layer", "clipType": "effect-layer", "track": "effects", "at": 0, "hold": 1},
    ]
    source["parent"]["clips"] = builtins
    source["parent"]["config"]["clips"] = copy.deepcopy(builtins)
    catalog = list_element_descriptors()
    elements = inventory_elements(source, elements=catalog)
    manifest = {"format": "astrid.timeline/1", "name": "Hold fixture", "elements": elements}

    prepared = prepare_import(source, manifest, {}, "target", elements=catalog, timeline_id="target-timeline")

    assert not any(row["id"] in {"hold", "effect-layer", "legacy-hold"} for row in elements)
    assert all(row["packId"] for row in elements)
    assert prepared["differences"] == {"missing_effects": [], "different_effects": []}
    assert prepared["publication"]["parent_composition"]["clips"] == builtins


def test_embedded_live_scene_import_is_not_reported_missing():
    from astrid.core.element.catalog import list_element_descriptors
    from astrid.sdk.timeline_export import inventory_elements

    import hashlib

    html = "<canvas></canvas>"
    html_digest = "sha256:" + hashlib.sha256(html.encode()).hexdigest()
    package = json.dumps({"manifest": {"formatVersion": 1, "entry": "scene.html", "duration": 1, "authoredFps": 30},
                          "entry": {"object_id": html_digest, "digest": html_digest, "media_type": "text/html",
                                    "size": len(html.encode()), "filename": "scene.html"}, "assets": []})
    revision = "sha256:" + hashlib.sha256(package.encode()).hexdigest()
    source = _source_bundle()
    clip = {"id": "scene", "clipType": "haus.astrid.liveScene", "track": "V1", "at": 0, "hold": 1,
            "app": {"liveScene": {"revision": revision, "source": {"objectId": revision, "revision": revision},
                                  "packageBody": package, "html": html}}}
    source["parent"]["clips"] = [clip]
    source["parent"]["config"]["clips"] = [copy.deepcopy(clip)]
    catalog = list_element_descriptors()
    rows = inventory_elements(source, elements=catalog)
    assert [row for row in rows if row["id"] == "haus.astrid.liveScene"] == [
        {"packId": "", "kind": "effect", "id": "haus.astrid.liveScene", "revision": "", "pinned": False}
    ]
    manifest = {"format": "astrid.timeline/1", "name": "Scene", "elements": rows}
    prepared = prepare_import(source, manifest, {}, "target", elements=catalog, timeline_id="restored")
    assert prepared["differences"] == {"missing_effects": [], "different_effects": []}
    assert prepared["publication"]["parent_composition"]["clips"] == [clip]


def test_unknown_uninstalled_effects_are_still_reported_missing():
    embedded = {"packId": "", "kind": "effect", "id": "haus.astrid.liveScene", "revision": "", "pinned": False}
    unknown_pack = {"packId": "external", "kind": "effect", "id": "haus.astrid.liveScene", "revision": "", "pinned": False}
    unknown_plain = {"packId": "external", "kind": "effect", "id": "nope-effect", "revision": "", "pinned": False}
    result = check_import_manifest(
        {"format": "astrid.timeline/1", "elements": [embedded, unknown_pack, unknown_plain]},
        elements=[],
    )
    assert result["missing_effects"] == [unknown_pack, unknown_plain]
    # Near-miss embedded shapes stay reported: wrong kind or a revision.
    wrong_kind = dict(embedded, kind="animation")
    with_revision = dict(embedded, revision="v1")
    result = check_import_manifest(
        {"format": "astrid.timeline/1", "elements": [wrong_kind, with_revision]},
        elements=[],
    )
    assert result["missing_effects"] == [wrong_kind, with_revision]


def test_inventory_to_prepare_reports_unknown_unpinned_transition_from_source_pack():
    from astrid.core.element.catalog import list_element_descriptors
    from astrid.sdk.timeline_export import inventory_elements

    source = _source_bundle()
    clip = {
        "id": "legacy-unknown", "clipType": "media", "track": "v1", "at": 0, "hold": 1,
        "transition": {"packId": "source_motion", "id": "not-installed-transition", "revision": ""},
    }
    source["parent"]["clips"] = [clip]
    source["parent"]["config"]["clips"] = [copy.deepcopy(clip)]
    catalog = list_element_descriptors()
    elements = inventory_elements(source, elements=catalog)
    manifest = {"format": "astrid.timeline/1", "name": "Missing effect fixture", "elements": elements}

    prepared = prepare_import(source, manifest, {}, "target", elements=catalog, timeline_id="target-timeline")

    assert {"packId", "kind", "id", "revision", "pinned"} <= set(elements[0])
    assert {row["id"] for row in elements} == {"not-installed-transition", "am-snap-plate"}
    assert next(row for row in elements if row["id"] == "not-installed-transition") == {
        "packId": "source_motion", "kind": "transition", "id": "not-installed-transition", "revision": "", "pinned": False,
    }
    assert prepared["differences"]["missing_effects"] == [
        next(row for row in elements if row["id"] == "not-installed-transition")
    ]


def test_check_import_manifest_refuses_unknown_format_and_unsatisfied_pin():
    with pytest.raises(TimelineEditError, match="newer Astrid"):
        check_import_manifest({"format": "astrid.timeline/2", "elements": []}, elements=[])
    manifest = {"format": "astrid.timeline/1", "elements": [
        {"packId": "astrid_motion", "kind": "effect", "id": "pinned", "revision": "sha256:old", "pinned": True},
    ]}
    with pytest.raises(TimelineEditError, match="pins pinned"):
        check_import_manifest(manifest, elements=[])
    with pytest.raises(TimelineEditError, match="pins pinned without a revision"):
        check_import_manifest({"format": "astrid.timeline/1", "elements": [
            {"packId": "astrid_motion", "kind": "effect", "id": "pinned", "pinned": True},
        ]}, elements=[{"packId": "astrid_motion", "kind": "effect", "id": "pinned", "revision": "sha256:old"}])
    with pytest.raises(TimelineEditError, match="different revision"):
        check_import_manifest({"format": "astrid.timeline/1", "elements": [
            {"packId": "astrid_motion", "kind": "effect", "id": "pinned", "revision": "sha256:old", "pinned": True},
        ]}, elements=[{"packId": "astrid_motion", "kind": "effect", "id": "pinned"}])
    with pytest.raises(TimelineEditError, match="custom effect custom"):
        check_import_manifest({"format": "astrid.timeline/1", "elements": [
            {"packId": "project_custom", "kind": "effect", "id": "custom", "pinned": False},
        ]}, elements=[])


def test_prepare_import_rejects_manifest_that_hides_a_source_pin(monkeypatch):
    source = _source_bundle()
    _inventory(monkeypatch, [
        {"packId": "astrid_motion", "kind": "effect", "id": "pinned-effect", "revision": "sha256:" + "a" * 64, "pinned": True},
    ])
    with pytest.raises(TimelineEditError, match="inventory does not match"):
        prepare_import(source, {"format": "astrid.timeline/1", "elements": []}, {}, "target", elements=[], timeline_id="target-timeline")


def test_manifest_inventory_allows_target_revision_difference_for_unpinned_element(monkeypatch):
    source = _source_bundle()
    current = {"packId": "astrid_motion", "kind": "effect", "id": "unPinned", "revision": "sha256:new", "pinned": False}
    _inventory(monkeypatch, [current])
    manifest = {"format": "astrid.timeline/1", "name": "Fixture", "elements": [
        {**current, "revision": "sha256:old"},
    ]}
    result = prepare_import(source, manifest, {}, "target", elements=[current], timeline_id="target-timeline")
    assert result["differences"]["different_effects"][0]["id"] == "unPinned"


def test_prepare_import_builds_fresh_children_and_target_transcript_ids(monkeypatch):
    source = _chapter_bundle()
    source_project = source["project_id"]
    # Use the chapter whose selected internal media is singular, so the new
    # shot-item mirror names the same selected media rather than competing
    # with a cross-chapter piece.
    first_shot_id = source["placements"][-1]["shot_id"]
    first_shot = source["shots"][first_shot_id]
    media_id = next(iter(first_shot["internal_timeline"]["registry"]["assets"].values()))["media_id"]
    source_document_id = _document_id(source_project, media_id, "default")
    source["parent"]["config"]["bundle"]["transcriptReferences"]["associations"][0]["documentId"] = source_document_id
    first_shot["payload"]["text_bindings"] = [{
        "binding_id": "source-binding",
        "kind": "voiceover_script",
        "slot": None,
        "head": 8,
        "media_id": media_id,
        "content_hash": media_id,
        "byte_size": 12,
        "mime_type": "text/plain; charset=utf-8",
        "created_at": "source timestamp",
        "updated_at": "source timestamp",
    }]
    first_shot["payload"]["items"] = [{
        "item_id": "source-item",
        "media_id": media_id,
        "metadata": {"role": "primary_visual"},
    }]
    _inventory(monkeypatch, [])
    manifest = {"format": "astrid.timeline/1", "name": "Fixture", "elements": []}
    content = {"schema": "media.transcript/v1", "media_id": media_id, "source_id": "default", "segments": []}
    unreferenced = {"schema": "media.transcript/v1", "media_id": media_id, "source_id": "other", "segments": []}
    result = prepare_import(
        source,
        manifest,
        {"transcripts/fixture.json": {"document_id": source_document_id, "kind": "media.transcript", "content": content},
         "transcripts/unreferenced.json": unreferenced},
        "target-project",
        timeline_id="target-timeline",
    )
    assert result["timeline_id"] == "target-timeline"
    assert result["publication"]["expected_head"] is None
    assert result["publication"]["internal_timeline_revisions"]
    assert all(row["timeline_id"] == "target-timeline" for row in result["publication"]["internal_timeline_revisions"])
    assert len(result["publication"]["shot_revisions"]) == len(source["placements"])
    assert {row["shot_id"] for row in result["publication"]["shot_revisions"]}.isdisjoint(
        {row["shot_id"] for row in source["placements"]}
    )
    new_document_id = next(row["document_id"] for row in result["transcripts"] if row["content"]["source_id"] == "default")
    assert len(result["transcripts"]) == 2
    assert new_document_id != source_document_id
    assert result["publication"]["parent_composition"]["config"]["bundle"]["transcriptReferences"]["associations"][0]["documentId"] == new_document_id
    registration = result["text_bindings"][0]
    assert registration["media_id"] == media_id and registration["shot_id"] != first_shot_id
    copied_pin = next(row["payload"]["text_bindings"][0] for row in result["publication"]["shot_revisions"]
                      if row["payload"].get("text_bindings"))
    assert copied_pin["head"] == 1 and copied_pin["binding_id"] != "source-binding"
    assert "created_at" not in copied_pin and "updated_at" not in copied_pin
    assert {row["media_id"] for row in result["publication"]["dependency_manifest"]["media"]} >= {media_id}
    copied_item = next(row["payload"]["items"][0] for row in result["publication"]["shot_revisions"]
                       if row["payload"].get("items"))
    assert copied_item["item_id"] != "source-item"
    assert copied_item["media_id"] == media_id
    assert "selected_item_id" not in copied_item
    assert source_project != "target-project"


def test_prepare_import_preserves_split_parent_authoring_fields(monkeypatch):
    source = _chapter_bundle()
    assert is_split(source)
    source_project = source["project_id"]
    shot_id = source["placements"][0]["shot_id"]
    occurrence_id = source["placements"][0]["occurrence_id"]
    media_id = next(iter(source["shots"][shot_id]["internal_timeline"]["registry"]["assets"].values()))["media_id"]
    source_document_id = _document_id(source_project, media_id, "default")
    source["parent"]["config"]["bundle"]["transcriptReferences"]["associations"][0]["documentId"] = source_document_id
    legacy_chapters = [{"name": "Opening", "shotId": shot_id, "occurrenceId": occurrence_id, "opaque": {"keep": True}}]
    source["parent"]["config"].setdefault("app", {})["astrid"] = {"chapters": copy.deepcopy(legacy_chapters)}
    source["parent"]["config"]["clips"] = copy.deepcopy(source["parent"]["clips"])
    source["parent"]["opaque_authoring"] = {
        "shot": shot_id,
        "occurrence": occurrence_id,
        "nested": [{"shot": shot_id, "occurrence": occurrence_id}],
    }
    _inventory(monkeypatch, [])
    content = {"schema": "media.transcript/v1", "media_id": media_id, "source_id": "default", "segments": []}
    prepared = prepare_import(
        source,
        {"format": "astrid.timeline/1", "name": "Split source", "elements": []},
        {"transcripts/source.json": {"document_id": source_document_id, "kind": "media.transcript", "content": content}},
        "target-project",
        timeline_id="target-timeline",
    )

    parent = prepared["publication"]["parent_composition"]
    target_shot = id_map([row["shot_id"] for row in source["placements"]], "target-timeline")[shot_id]
    target_occurrence = id_map([row["occurrence_id"] for row in source["placements"]], "occ-target-timeline")[occurrence_id]
    target_document_id = prepared["transcripts"][0]["document_id"]
    id_mapping = {
        **id_map([row["shot_id"] for row in source["placements"]], "target-timeline"),
        **id_map([row["occurrence_id"] for row in source["placements"]], "occ-target-timeline"),
    }

    def remap_parent(value):
        if isinstance(value, str):
            return id_mapping.get(value, value)
        if isinstance(value, list):
            return [remap_parent(item) for item in value]
        if isinstance(value, dict):
            return {key: remap_parent(item) for key, item in value.items()}
        return value

    expected_parent = remap_parent(source["parent"])
    expected_parent.pop("occurrences", None)
    expected_parent["config"]["bundle"]["transcriptReferences"]["associations"][0]["documentId"] = target_document_id
    parent_without_compiler_occurrences = {key: value for key, value in parent.items() if key != "occurrences"}
    assert parent_without_compiler_occurrences == expected_parent
    assert parent["config"]["app"]["astrid"]["chapters"] == [{
        "name": "Opening", "shotId": target_shot, "occurrenceId": target_occurrence, "opaque": {"keep": True},
    }]
    assert parent["config"]["clips"] == source["parent"]["config"]["clips"]
    assert parent["opaque_authoring"] == {
        "shot": target_shot,
        "occurrence": target_occurrence,
        "nested": [{"shot": target_shot, "occurrence": target_occurrence}],
    }
    assert parent["config"]["bundle"]["transcriptReferences"]["associations"][0]["documentId"] == target_document_id
    assert len(prepared["publication"]["shot_revisions"]) == len(source["placements"])
    assert {row["shot_id"] for row in prepared["publication"]["shot_revisions"]}.isdisjoint(
        {row["shot_id"] for row in source["placements"]}
    )


def test_prepare_import_requires_every_transcript_reference(monkeypatch):
    source = _source_bundle()
    source["parent"]["config"]["bundle"] = {"transcriptReferences": {
        "schema": "media.transcript.references/v1",
        "associations": [{"assetId": "P", "documentId": "transcript:missing"}],
    }}
    _inventory(monkeypatch, [])
    with pytest.raises(TimelineEditError, match="no carried transcript"):
        prepare_import(source, {"format": "astrid.timeline/1", "elements": []}, {}, "target", timeline_id=str(uuid.uuid4()))


def test_prepare_import_remaps_only_declared_transcript_references(monkeypatch):
    # ARC-4b (Plan 137, fields.md P1): the declared association at
    # /parent/config/bundle/transcriptReferences is remapped into the new
    # project; same-name opaque controls are preserved verbatim.
    source = _chapter_bundle()
    source_project = source["project_id"]
    shot_id = source["placements"][-1]["shot_id"]
    media_id = next(iter(source["shots"][shot_id]["internal_timeline"]["registry"]["assets"].values()))["media_id"]
    source_document_id = _document_id(source_project, media_id, "default")
    row = {"assetId": "asset-arc2-a", "documentId": source_document_id}
    opaque_parent = {"schema": "media.transcript.references/v1", "associations": [dict(row)]}
    opaque_shot = {"associations": [{"documentId": "transcript:opaque-only"}]}
    source["parent"]["config"]["bundle"]["transcriptReferences"] = {
        "schema": "media.transcript.references/v1",
        "associations": [dict(row)],
    }
    source["parent"]["opaque_authoring"] = {"transcriptReferences": copy.deepcopy(opaque_parent)}
    source["shots"][shot_id]["payload"]["opaque"] = {"transcriptReferences": copy.deepcopy(opaque_shot)}
    _inventory(monkeypatch, [])
    content = {"schema": "media.transcript/v1", "media_id": media_id, "source_id": "default", "segments": []}
    result = prepare_import(
        source,
        {"format": "astrid.timeline/1", "name": "Opaque twin", "elements": []},
        {"transcripts/source.json": {"document_id": source_document_id, "kind": "media.transcript", "content": content}},
        "target-project",
        timeline_id="target-timeline",
    )
    new_document_id = _document_id("target-project", media_id, "default")
    assert new_document_id != source_document_id
    parent = result["publication"]["parent_composition"]
    assert parent["config"]["bundle"]["transcriptReferences"]["associations"] == [
        {"assetId": "asset-arc2-a", "documentId": new_document_id}
    ]
    assert parent["opaque_authoring"]["transcriptReferences"] == opaque_parent
    copied_opaque = next(row for row in result["publication"]["shot_revisions"] if "opaque" in row["payload"])
    assert copied_opaque["payload"]["opaque"] == {"transcriptReferences": opaque_shot}
    assert [row["document_id"] for row in result["transcripts"]] == [new_document_id]


def test_prepare_import_ignores_opaque_transcript_references_without_declared_slot(monkeypatch):
    # Without a declared association, opaque same-name data selects nothing:
    # its missing document and absent schema must not refuse the import.
    source = _source_bundle()
    opaque = {"associations": [{"documentId": "transcript:missing-opaque"}]}
    source["parent"]["opaque_authoring"] = {"transcriptReferences": copy.deepcopy(opaque)}
    _inventory(monkeypatch, [])
    result = prepare_import(source, {"format": "astrid.timeline/1", "elements": []}, {}, "target-project",
                            elements=[], timeline_id="target-timeline")
    parent = result["publication"]["parent_composition"]
    assert parent["opaque_authoring"]["transcriptReferences"] == opaque
    assert result["transcripts"] == []


_ARC4C_BASE = [{"packId": "", "kind": "effect", "id": "am-snap-plate", "revision": "", "pinned": False}]


def _arc4c_legacy_source() -> tuple[dict, list[dict], list[dict]]:
    """A source with one real transition and opaque twins a legacy export counted."""
    source = _source_bundle()
    clip = {"id": "real", "clipType": "media", "track": "v1", "at": 0, "hold": 1,
            "transition": {"packId": "arc4c.pack", "id": "real-transition", "revision": ""}}
    source["parent"]["clips"] = [clip]
    source["parent"]["config"]["clips"] = [copy.deepcopy(clip)]
    opaque = {"transition": {"packId": "gone.opaque-pack", "id": "opaque-fx", "revision": "sha256:" + "1" * 64},
              "clipType": "note-only-clip"}
    source["parent"]["extension_fields"] = {"urn:arc4c:opaque": copy.deepcopy(opaque)}
    source["extensions"] = {"urn:arc4c:opaque": copy.deepcopy(opaque)}
    # The empty fixture's own clips contribute their rows; the real transition is ours.
    strict = sorted(_ARC4C_BASE + [
        {"packId": "arc4c.pack", "kind": "transition", "id": "real-transition", "revision": "", "pinned": False},
    ], key=lambda row: (row["packId"], row["kind"], row["id"]))
    opaque_rows = [
        {"packId": "", "kind": "effect", "id": "note-only-clip", "revision": "", "pinned": False},
        {"packId": "gone.opaque-pack", "kind": "transition", "id": "opaque-fx",
         "revision": "sha256:" + "1" * 64, "pinned": True},
    ]
    return source, strict, opaque_rows


def test_legacy_manifest_crosscheck_returns_the_strict_inventory_and_dependencies():
    from astrid.sdk.timeline_export import inventory_elements
    from astrid.sdk.timeline_import_prepare import _crosscheck_inventory

    source, strict, opaque_rows = _arc4c_legacy_source()
    assert inventory_elements(source, elements=[]) == strict
    legacy = {"format": "astrid.timeline/1", "name": "Legacy", "elements": opaque_rows + strict}
    current = {"format": "astrid.timeline/1", "name": "Current", "elements": copy.deepcopy(strict)}

    # Accepted, and the inventory it returns is the strict one, not the recount.
    assert _crosscheck_inventory(source, legacy, elements=[]) == strict
    assert _crosscheck_inventory(source, current, elements=[]) == strict

    # The dependency list prepare_import reports is the strict one too: the
    # opaque pin on a pack this installation lacks neither refuses nor appears.
    legacy_result = prepare_import(source, legacy, {}, "target", elements=[], timeline_id="target-timeline")
    current_result = prepare_import(source, current, {}, "target", elements=[], timeline_id="target-timeline")
    assert legacy_result["differences"] == {"missing_effects": strict, "different_effects": []}
    assert legacy_result["differences"] == current_result["differences"]
    assert legacy_result["publication"] == current_result["publication"]

    # Wrong counts still refuse, before any candidate is built.
    for rows in (opaque_rows + strict + [{"packId": "", "kind": "effect", "id": "extra", "revision": "", "pinned": False}],
                 opaque_rows[1:] + strict,
                 [{**opaque_rows[0], "id": "renamed"}] + opaque_rows[1:] + strict):
        with pytest.raises(TimelineEditError, match="inventory does not match"):
            _crosscheck_inventory(source, {**legacy, "elements": rows}, elements=[])
        with pytest.raises(TimelineEditError):
            prepare_import(source, {**legacy, "elements": rows}, {}, "target", elements=[], timeline_id="target-timeline")


def test_legacy_manifest_strict_rows_keep_installation_checks():
    from astrid.sdk.timeline_import_prepare import import_differences

    source, strict, opaque_rows = _arc4c_legacy_source()
    real = next(row for row in strict if row["id"] == "real-transition")
    installed = {"packId": "arc4c.pack", "kind": "transition", "id": "real-transition", "revision": "sha256:new"}
    legacy = {"format": "astrid.timeline/1",
              "elements": opaque_rows + _ARC4C_BASE + [{**real, "revision": "sha256:old"}]}
    # The strict rows are checked against the installation as before (here a
    # newer unpinned revision, and a missing unpinned effect); the opaque rows are not.
    assert import_differences(source, legacy, elements=[installed]) == {
        "missing_effects": _ARC4C_BASE, "different_effects": [{**real, "revision": "sha256:old"}]}

    # A strict pin this installation cannot provide still refuses.
    pinned_clip = source["parent"]["clips"][0]
    for clip in (pinned_clip, source["parent"]["config"]["clips"][0]):
        clip["transition"]["revision"] = "sha256:" + "2" * 64
    strict_pin = {**real, "revision": "sha256:" + "2" * 64, "pinned": True}
    for rows in (opaque_rows + _ARC4C_BASE + [strict_pin], _ARC4C_BASE + [strict_pin]):
        with pytest.raises(TimelineEditError, match="pins real-transition at a revision"):
            import_differences(source, {"format": "astrid.timeline/1", "elements": rows}, elements=[])
        with pytest.raises(TimelineEditError, match="pins real-transition at a revision"):
            prepare_import(source, {"format": "astrid.timeline/1", "elements": rows}, {}, "target",
                           elements=[], timeline_id="target-timeline")
