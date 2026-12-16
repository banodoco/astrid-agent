"""A stock built-in transition selected through the SDK must resolve its schema.

Applying a shipped transition (the rendering pack's cross-fade) between two
clips selects the stock element on the outgoing clip. No project-pack pin
retains a stock element, so the provider's selected-element admission must
resolve the schema from the normal element registry instead of refusing the
edit with ``selected project element has no unique retained schema``.
"""
from __future__ import annotations

import copy
import json

import pytest

from astrid.core.element.registry import clear_default_registry_cache
from astrid.sdk.timeline.commit import bundle_from_document
from astrid.sdk.timeline.validation import FinalCandidateError, validate_final_candidate
from tests.sdk.test_timeline_commit_provider_document import document_fixture


@pytest.fixture(autouse=True)
def _isolate_registry_cache():
    clear_default_registry_cache()
    yield
    clear_default_registry_cache()


def _stock_transition_ref(element_id="cross-fade"):
    from astrid.core.element.catalog import _element_descriptor
    from astrid.core.element.registry import lookup_default_registry

    def find(registry):
        return registry.get("transitions", element_id)

    definition, _registry = lookup_default_registry(find)
    descriptor = _element_descriptor(definition)
    return {key: descriptor[key] for key in ("packId", "id", "kind", "revision")}


def _apply_stock_transition(bundle, ref, *, duration_frames=12):
    clip = bundle["parent"]["clips"][0]
    assert clip["id"] == "clip-a"
    clip["elementRef"] = copy.deepcopy(ref)
    clip["transition"] = {"id": ref["id"], "durationFrames": duration_frames}
    clip["params"] = {"durationFrames": duration_frames}
    config = bundle["parent"]["config"]
    if isinstance(config.get("clips"), list):
        mirror = next(row for row in config["clips"] if row["id"] == "clip-a")
        mirror["elementRef"] = copy.deepcopy(ref)
        mirror["transition"] = copy.deepcopy(clip["transition"])
        mirror["params"] = copy.deepcopy(clip["params"])
    return bundle


def _custom_transition_ref(collection, element_id="zz-custom-fade"):
    """Write a custom v3 transition pack into *collection* and mint its ref."""
    pack_id = "zz_custom_pack"
    prefix = f"rendering/elements/transitions/{element_id}"
    element = collection / pack_id / prefix
    element.mkdir(parents=True)
    (element / "component.tsx").write_text("export default function Fade() { return null; }\n")
    (element / "element.yaml").write_text(json.dumps({
        "id": element_id, "kind": "transition", "runtime": {"adapter": "remotion"},
        "schema": {"type": "object", "properties": {
            "durationFrames": {"type": "number", "minimum": 1}}},
        "defaults": {"durationFrames": 8},
    }))
    (collection / pack_id / "pack.yaml").write_text(json.dumps({
        "schema_version": 3, "pack_api": "2.0", "id": pack_id, "name": pack_id, "version": "1.0.0",
        "status": "active", "documentation": {"kind": "none", "reason": "Test fixture."},
        "rendering": {f"transitions/{element_id}": {
            "type": "element", "path": f"{prefix}/element.yaml",
            "resources": [{"path": f"{prefix}/component.tsx", "kind": "implementation"}],
        }},
    }))
    return _stock_transition_ref(element_id)


def test_unretained_custom_pack_transition_is_still_refused(tmp_path, monkeypatch):
    # A custom pack installed only on this machine (ASTRID_PACKS_PATH) is not a
    # shipped stock pack: without a retained project-pack pin its transition
    # must still be refused, even with the right pack, kind, id and revision.
    monkeypatch.setenv("ASTRID_PACKS_PATH", str(tmp_path / "installed"))
    clear_default_registry_cache()
    ref = _custom_transition_ref(tmp_path / "installed")
    baseline = bundle_from_document(document_fixture(shared=False))
    candidate = _apply_stock_transition(copy.deepcopy(baseline), ref)
    with pytest.raises(FinalCandidateError) as caught:
        validate_final_candidate(candidate, baseline=baseline, schema_inputs=(), realm_id="realm")
    assert str(caught.value).startswith("elementRef:")


def test_stock_transition_between_clips_resolves_retained_schema():
    baseline = bundle_from_document(document_fixture(shared=False))
    candidate = _apply_stock_transition(copy.deepcopy(baseline), _stock_transition_ref())
    # No retained project-pack input carries a stock element.
    validate_final_candidate(candidate, baseline=baseline, schema_inputs=(), realm_id="realm")


def test_stock_transition_schema_still_validates_params():
    baseline = bundle_from_document(document_fixture(shared=False))
    candidate = _apply_stock_transition(
        copy.deepcopy(baseline), _stock_transition_ref(), duration_frames=0)
    with pytest.raises(FinalCandidateError) as caught:
        validate_final_candidate(candidate, baseline=baseline, schema_inputs=(), realm_id="realm")
    assert ".params.durationFrames:" in str(caught.value)


def test_stock_ref_with_unknown_revision_is_still_refused():
    baseline = bundle_from_document(document_fixture(shared=False))
    ref = _stock_transition_ref()
    ref["revision"] = "sha256:" + "0" * 64
    candidate = _apply_stock_transition(copy.deepcopy(baseline), ref)
    with pytest.raises(FinalCandidateError) as caught:
        validate_final_candidate(candidate, baseline=baseline, schema_inputs=(), realm_id="realm")
    assert str(caught.value).startswith("elementRef:")


def test_ambiguous_retained_declarations_are_still_refused(monkeypatch):
    from astrid.sdk.timeline.validation import _schema_for_selected

    ref = {"packId": "pack_a", "id": "shared", "kind": "effect",
           "revision": "sha256:" + "a" * 64}

    def verified(object_id):
        return {"document": {"content": {
            "pack_id": "pack_a",
            "admissions": [{"id": "shared", "kind": "effect", "revision": ref["revision"],
                            "snapshot_object": {"object_id": object_id}}],
        }}}

    schemas = {
        "sha256:one": {"properties": {"seed": {"maximum": 10}}},
        "sha256:two": {"properties": {"seed": {"maximum": 20}}},
    }

    def descriptor(_realm, _project, _reference, _verified, snapshot):
        return {"schema": schemas[snapshot["object_id"]]}

    monkeypatch.setattr(
        "astrid.core.element.project_packs.admitted_element_snapshot_descriptor", descriptor)
    inputs = [
        (verified("sha256:one"), {"sha256:one": {"object_id": "sha256:one"}}),
        (verified("sha256:two"), {"sha256:two": {"object_id": "sha256:two"}}),
    ]
    with pytest.raises(FinalCandidateError) as caught:
        _schema_for_selected(
            {"elementRef": ref}, schema_inputs=inputs, realm_id="realm", project="project-1")
    assert str(caught.value).startswith("elementRef:")
    assert "ambiguous" in str(caught.value)


def test_ambiguous_installed_stock_definitions_are_still_refused(monkeypatch):
    # The stock fallback itself must fail closed when several installed
    # definitions match the reference but declare different schemas.
    from astrid.core.element.schema import ElementDefinition
    from astrid.core.pack.loader import packs_root
    from astrid.sdk.timeline.validation import _schema_for_selected

    root = packs_root() / "rendering" / "rendering" / "elements" / "transitions" / "cross-fade"
    revision = "sha256:" + "a" * 64

    def fake(schema):
        return ElementDefinition(
            id="cross-fade", kind="transitions", root=root,
            source="pack:rendering", editable=False, priority=30,
            component=root / "component.tsx", schema=schema, defaults={},
            metadata={"pack_id": "rendering", "render_revision": revision},
        )

    items = (
        fake({"properties": {"durationFrames": {"maximum": 10}}}),
        fake({"properties": {"durationFrames": {"maximum": 20}}}),
    )

    class FakeRegistry:
        def list(self, kind=None, include_shadowed=False):
            return items

    fake_registry = FakeRegistry()
    monkeypatch.setattr(
        "astrid.core.element.registry.lookup_default_registry",
        lambda find: (find(fake_registry), fake_registry))
    ref = {"packId": "rendering", "id": "cross-fade", "kind": "transition",
           "revision": revision}
    with pytest.raises(FinalCandidateError) as caught:
        _schema_for_selected(
            {"elementRef": ref}, schema_inputs=(), realm_id="realm", project="project-1")
    assert str(caught.value).startswith("elementRef:")
    assert "ambiguous" in str(caught.value)
