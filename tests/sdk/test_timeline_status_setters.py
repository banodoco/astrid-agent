import copy
import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest

from astrid.sdk.timeline_checkout import Checkout, TimelineEditError


@pytest.fixture
def timeline():
    fixture = Path(__file__).resolve().parents[1] / "fixtures/timeline_editing/tiny.json"
    bundle = json.loads(fixture.read_text(encoding="utf-8"))
    bundle["parent"]["config"]["meta"] = {"astrid": {"statuses": [{
        "id": "x-workprint", "label": "Workprint", "colour": "#704214",
        "renders": False, "description": "A temporary cut.",
    }]}}
    return Checkout(bundle)


@pytest.mark.parametrize("status", ["guide", "output", "x-workprint"])
def test_clip_tag_sets_and_clears_row_status(timeline, status):
    clip = timeline.clip("c1.rocket")
    assert clip.tag(status=status, style="rough") is clip
    assert clip.data["status"] == status
    assert clip.data["app"]["astrid"]["style"] == "rough"
    assert "status" not in clip.data["app"]["astrid"]

    clip.tag(status=None)
    assert "status" not in clip.data
    assert clip.data["app"]["astrid"]["style"] == "rough"


@pytest.mark.parametrize("unknown", ["source", "x-undeclared", ["draft"]])
def test_clip_tag_refuses_unknown_status_with_allowed_list(timeline, unknown):
    clip = timeline.clip("c1.rocket")
    before = timeline.document()
    with pytest.raises(TimelineEditError) as error:
        clip.tag(style="rough", status=unknown)
    message = str(error.value)
    assert repr(unknown) in message
    allowed = message.split("allowed: ")[1].split(", ")
    assert {"output", "reference", "previs", "guide", "draft", "x-workprint"} <= set(allowed)
    assert timeline.document() == before


def test_sdk_track_and_shot_status_use_the_selected_row(timeline):
    parent = timeline.track("picture")
    assert "role" not in parent.data and "status" not in parent.data
    parent.set_status("x-workprint")
    assert timeline.bundle["parent"]["config"]["tracks"][0]["status"] == "x-workprint"
    timeline.set_track_status("type", "guide", occurrence="occ-A")
    internal = timeline.bundle["shots"]["A"]["internal_timeline"]
    assert internal["tracks"][0]["status"] == "guide"
    assert "status" not in timeline.bundle["shots"]["B"]["internal_timeline"]["tracks"][0]

    first, second = timeline.bundle["placements"]
    second["shot_id"] = first["shot_id"]  # Two placements of the same shot.
    timeline.set_shot_status("occ-B", "previs")
    assert "status" not in first and second["status"] == "previs"
    assert "status" not in timeline.bundle["shots"]["A"]["payload"]
    timeline.set_shot_status("occ-B", None)
    parent.set_status(None)
    assert "status" not in second and "status" not in parent.data


@pytest.mark.parametrize("target", ["track", "occurrence"])
def test_sdk_track_and_shot_refuse_unknown_status(timeline, target):
    before = timeline.document()
    with pytest.raises(TimelineEditError, match="unknown status 'typo'; allowed: ") as exc:
        if target == "track":
            timeline.set_track_status("type", "typo", occurrence="occ-A")
        else:
            timeline.set_shot_status("occ-A", "typo")
    assert {"output", "draft", "guide", "reference", "previs", "x-workprint"} <= set(
        str(exc.value).split("allowed: ")[1].split(", "))
    assert timeline.document() == before


@pytest.mark.parametrize(("selector", "target"), [
    (["--clip", "a-rocket"], "clip"),
    (["--track", "picture"], "parent-track"),
    (["--track", "type", "--occurrence", "occ-B"], "internal-track"),
    (["--shot", "occ-A"], "occurrence"),
])
def test_cli_status_persists_to_selected_row_and_refuses_unknown(tmp_path, capsys, selector, target):
    from astrid.packs.timeline.cli import build_parser
    from tests.editing_conformance.app_open.fixture_recipe import build

    doc = build(tmp_path)
    doc.save(quiet=True)
    parser = build_parser(None)
    args = ["edit", "--file", str(doc.path), *selector]
    parsed = parser.parse_args([*args, "--status=guide"])
    assert parsed.handler(parsed) == 0
    saved = Checkout.load(doc.path)
    if target == "clip":
        row = saved.clip("a-rocket").data
    elif target == "parent-track":
        row = saved.bundle["parent"]["config"]["tracks"][0]
    elif target == "internal-track":
        occurrence = next(row for row in saved.bundle["placements"] if row["occurrence_id"] == "occ-B")
        row = saved.bundle["shots"][occurrence["shot_id"]]["internal_timeline"]["tracks"][0]
    else:
        row = saved.bundle["placements"][0]
    assert row["status"] == "guide"

    previous = doc.path.read_bytes()
    parsed = parser.parse_args([*args, "--status", "x-unknown"])
    assert parsed.handler(parsed) == 2
    error = capsys.readouterr().err
    assert "unknown status 'x-unknown'" in error
    assert "allowed: draft, guide, output, previs, reference" in error
    assert doc.path.read_bytes() == previous


@pytest.fixture
def publish_tiny(tmp_path, monkeypatch):
    """Use tiny's pinned fixture recipe and the Agent provider with an in-memory commit port."""
    from astrid.sdk.timeline import store
    from astrid.sdk.timeline.sync import TimelineSession
    from tests.editing_conformance.app_open.fixture_recipe import build
    from tests.sdk.test_p1_doc_patch_provider import DetachedRealm, _service_call

    checkout = build(tmp_path)
    base = copy.deepcopy(checkout.bundle)
    realm = DetachedRealm(base["source_mapping"]["_runtime_document"])
    session = Mock()
    session.outbox.locked.return_value = nullcontext()
    session._state.return_value = {"flight": None, "pending": []}
    client = Mock()
    client.timelines.history.return_value.data = {"items": realm.entries, "next_cursor": None}
    monkeypatch.setattr(TimelineSession, "open", lambda *args, **kwargs: session)
    monkeypatch.setattr(store, "fetch_bundle", lambda *args, **kwargs: copy.deepcopy(base))

    def submit(commands, *, base, label, merge, steps, **kwargs):
        return _service_call(realm, commands, base=base, controls={"label": label, "merge": merge, "steps": steps})

    session.submit.side_effect = submit
    return checkout, realm, session, client


def test_occurrence_status_publishes_through_guarded_doc_patch(publish_tiny):
    checkout, realm, session, client = publish_tiny
    checkout.set_shot_status("occ-A", "guide")
    receipt = checkout._commit_document(checkout.stored_document(), "Set guide", idempotency_key=None, client=client)
    expected = {"op": "set", "ref": "parent", "path": ["occurrences", "occurrence_id:occ-A", "status"],
                "before": {"state": "absent"}, "value": "guide"}
    assert session.submit.call_args.args[0] == [
        {"schema_version": 1, "op": "doc.patch", "version": "1", "select": None, "args": {"changes": [expected]}}]
    assert receipt["receipt"]["result"]["status"] == "accepted"
    original = realm.documents["rev-0"]
    accepted = realm.documents[receipt["new_head"]]
    wanted = copy.deepcopy(original["parent_revision"]["payload"])
    wanted["occurrences"][0]["status"] = "guide"
    assert accepted["parent_revision"]["payload"] == wanted
    assert accepted["shot_revisions"] == original["shot_revisions"]
    assert accepted["internal_timeline_revisions"] == original["internal_timeline_revisions"]


@pytest.mark.parametrize("target", ["clip", "track", "occurrence"])
def test_connected_status_commit_is_readable(publish_tiny, target):
    from astrid.sdk.timeline.commit import bundle_from_document
    from astrid.sdk.timeline.commit_session import Timeline
    from tests.sdk.test_p1_doc_patch_provider import _service_call

    _, realm, session, _ = publish_tiny
    session.identity = {"realm_id": "realm-1"}
    bundle = bundle_from_document(realm.documents[realm.head["revision_id"]])
    timeline = Timeline(session, bundle, realm.head)
    if target == "clip":
        timeline.clip("a-rocket").tag(status="guide")
    elif target == "track":
        timeline.set_track_status("picture", "guide")
    else:
        timeline.set_shot_status("occ-A", "guide")

    timeline._capture_free_edits()
    commands, steps = timeline._submission_batch()
    result = _service_call(realm, commands, controls={"label": "Set guide", "merge": "fields", "steps": steps})
    saved = Checkout(bundle_from_document(result["data"]["canonical_document"]))
    if target == "clip":
        row = saved.clip("a-rocket").data
    elif target == "track":
        row = saved.track("picture").data
    else:
        row = next(item for item in saved.bundle["placements"] if item["occurrence_id"] == "occ-A")
    assert row["status"] == "guide"


@pytest.mark.parametrize("damage", ["membership", "order", "shot", "timing", "provenance"])
def test_status_never_admits_unrelated_placement_edits(publish_tiny, damage):
    checkout, realm, session, client = publish_tiny
    stored = checkout.stored_document()
    rows = stored["placements"]
    rows[0]["status"] = "guide"
    if damage == "membership":
        rows.pop()
    elif damage == "order":
        rows.reverse()
    elif damage == "shot":
        rows[0]["shot_id"] = rows[1]["shot_id"]
    elif damage == "timing":
        rows[0]["duration_ms"] += 1
    else:
        stored["source_mapping"]["shots"].clear()
    with pytest.raises(TimelineEditError, match="closure membership changes require a semantic command"):
        checkout._commit_document(stored, "Set guide", idempotency_key=None, client=client)
    session.submit.assert_not_called()
    assert realm.head["revision_id"] == "rev-0"


@pytest.fixture
def installed_pack_status(tmp_path, monkeypatch):
    """Install a real discoverable pack, not a patched status registry."""
    from dataclasses import asdict

    from astrid.core.timeline.status_vocabulary import load_status_vocabulary

    row = {
        "id": "x-pack-final", "label": "Pack final", "colour": "#123456",
        "renders": True, "description": "Approved for delivery.",
    }
    root = tmp_path / "packs"
    pack = root / "rs112status"
    pack.mkdir(parents=True)
    (pack / "pack.yaml").write_text(json.dumps({
        "schema_version": 3,
        "id": "rs112status",
        "name": "RS1.12 status fixture",
        "version": "1.0.0",
        "pack_api": "2.0",
        "documentation": {"kind": "none", "reason": "Fixture pack."},
        "extensions": {"astrid": {"statuses": [row]}},
    }), encoding="utf-8")
    monkeypatch.setenv("ASTRID_PACKS_PATH", str(root))

    # Prove discovery really admitted the manifest before adding the document copy.
    assert asdict(load_status_vocabulary()["x-pack-final"]) == row
    return row


@pytest.mark.parametrize("status", ["output", "x-pack-final"])
def test_installed_pack_document_status_setters(timeline, installed_pack_status, status):
    timeline.bundle["parent"]["config"]["meta"]["astrid"]["statuses"].append(dict(installed_pack_status))
    clip = timeline.clip("c1.rocket")
    assert clip.tag(status=status) is clip
    assert clip.data["status"] == status

    parent = timeline.track("picture")
    parent.set_status(status)
    assert parent.data["status"] == status
    timeline.set_track_status("type", status, occurrence="occ-A")
    assert timeline.bundle["shots"]["A"]["internal_timeline"]["tracks"][0]["status"] == status
    timeline.set_shot_status("occ-B", status)
    assert timeline.bundle["placements"][1]["status"] == status


@pytest.mark.parametrize("status", ["output", "x-pack-final"])
def test_installed_pack_document_status_conflict_refuses_setter(timeline, installed_pack_status, status):
    timeline.bundle["parent"]["config"]["meta"]["astrid"]["statuses"].append(
        dict(installed_pack_status, renders=False)
    )
    before = timeline.document()
    with pytest.raises(TimelineEditError, match=r"pack 'rs112status'.*duplicate vocabulary id 'x-pack-final'"):
        timeline.clip("c1.rocket").tag(status=status)
    assert timeline.document() == before
