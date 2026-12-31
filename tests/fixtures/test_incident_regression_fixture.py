"""CC-24 (Agent half): the incident regression fixture builds, stays synthetic and loads.

The scene is the Agent half of the live-scene save incident
(``releases/19/evidence/2026-12-31-live-scene-save-failure.md``); CC-19 to CC-22
measure on it. These cases prove the three things every later row relies on: the
scene builds deterministically, it carries nothing from a real install, and it
opens under CC-13's harness contract.
"""
from __future__ import annotations

import hashlib

from astrid.packs.rendering.shared.live_scenes.package import validate_package
from astrid.sdk.timeline._command_state import present
from astrid.sdk.timeline.commit import bundle_from_document, document_from_bundle
from astrid.sdk.timeline.sync import TIMELINE_COMMIT_BODY_LIMIT
from tests.editing_conformance.test_doc_patch_v2 import change, patch
from tests.editing_conformance.test_provider_step_undo_v2 import undo
from tests.fixtures import incident_regression_fixture as fixture
from tests.sdk.test_timeline_commit_provider import DetachedRealm
from tests.sdk.test_timeline_commit_provider import runtime_abi as runtime_abi


def test_scene_builds_deterministically():
    first, second = fixture.scene_bytes(), fixture.scene_bytes()
    assert first == second
    assert hashlib.sha256(first).hexdigest() == fixture.SCENE_SHA256
    world = fixture.inline_world_html().encode("utf-8")
    assert hashlib.sha256(world).hexdigest() == fixture.INLINE_WORLD_SHA256


def test_scene_has_eight_clips_and_a_943_kb_inline_world():
    document = fixture.scene_document()
    clips = document["parent_revision"]["payload"]["clips"]
    assert len(clips) == fixture.CLIP_COUNT == 8

    world = clips[0]
    assert world["clipType"] == fixture.LIVE_SCENE_CLIP_TYPE
    package = world["app"]["liveScene"]
    assert len(package["html"].encode("utf-8")) == fixture.INLINE_WORLD_BYTES == 943_000
    validate_package(package)

    # The incident's mechanism: the delete carries the ~949 KB row twice, past
    # the Runtime's 1 MiB commit-body ceiling.
    row = fixture.encode(world)
    assert fixture.INLINE_WORLD_BYTES < len(row) < TIMELINE_COMMIT_BODY_LIMIT
    assert 2 * len(row) > TIMELINE_COMMIT_BODY_LIMIT


def test_scene_carries_no_real_install_data():
    """Only the fixture's own generated identifiers; nothing from the incident copy."""
    text = fixture.scene_bytes().decode("utf-8")
    for marker in fixture.REAL_INSTALL_MARKERS:
        assert marker not in text, marker

    document = fixture.scene_document()
    scope = (document["project_id"], document["timeline_id"])
    assert scope == (fixture.PROJECT_ID, fixture.TIMELINE_ID)
    revisions = [document["parent_revision"]["revision_id"],
                 *(row["revision_id"] for row in document["shot_revisions"]),
                 *(row["revision_id"] for row in document["internal_timeline_revisions"])]
    assert all(value.startswith("synthetic-") for value in revisions)

    html = fixture.live_scene_package()["html"]
    assert "http://" not in html and "https://" not in html


def test_scene_loads_under_the_cc13_harness_contract():
    """The real provider opens the scene, accepts, reads back and undoes one unrelated commit."""
    scene = fixture.scene_document()
    assert document_from_bundle(bundle_from_document(scene)) == scene

    realm = DetachedRealm(scene)
    name = scene["parent_revision"]["payload"]["name"]
    accepted = realm.call([patch(change(["name"], present(name), "Renamed synthetic scene"))])
    assert accepted["data"]["status"] == "accepted"
    landed = accepted["data"]["canonical_document"]
    assert landed["parent_revision"]["payload"]["name"] == "Renamed synthetic scene"

    undone = realm.call([undo(accepted["receipt"]["receipt_id"])])
    assert undone["data"]["status"] == "accepted"
    assert realm.documents[realm.head["revision_id"]] == scene
