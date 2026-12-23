from __future__ import annotations

import copy

import pytest

from astrid.sdk.timeline._command_state import present
from astrid.sdk.timeline._commit_errors import failure
from astrid.sdk.timeline._commit_preview import complete_preview
from tests.editing_conformance.test_doc_patch_v2 import change, patch, submit
from tests.sdk.test_timeline_commit_provider import DetachedRealm, detached


def test_failure_has_stable_structured_details_and_invalid_transport_shape():
    base = {"revision_id": "rev-0", "publication_id": "pub-0"}
    result = failure("invalid_path", "bad path", base, base, path=["clips", "0"])

    assert result["http_status"] == 422
    assert result["code"] == "validation_error"
    assert result["details"] == {
        "status": "invalid",
        "reason": "invalid_path",
        "code": "invalid_path",
        "path": ["clips", "0"],
        "hint": "Use a valid document path from the current timeline",
        "suggested_command": "timeline edit",
        "base": base,
        "current": base,
        "conflicts": [],
    }


def test_intervening_head_is_conflict_with_actual_current_head():
    realm = DetachedRealm()
    base = copy.deepcopy(realm.head)
    realm.call([realm.move()])
    from runtime_protocol.timeline_commit import CommitRejected

    with pytest.raises(CommitRejected) as raised:
        realm.call([realm.move(on=4.004)], base=base)

    details = raised.value.failure["details"]
    assert raised.value.failure["http_status"] == 409
    assert raised.value.failure["code"] == "conflict"
    assert details["status"] == "conflict"
    assert details["reason"] in {"intervening_write", "dependency_changed", "value_conflict"}
    assert details["current"] == realm.head
    assert isinstance(details["path"], list)
    assert isinstance(details["hint"], str) and details["hint"]
    assert isinstance(details["suggested_command"], str) and details["suggested_command"]


def test_wrong_previous_value_at_original_base_is_invalid_without_writes():
    realm = DetachedRealm()
    base = detached(realm.head)
    call = patch(change(["name"], present("wrong"), "B"))

    from runtime_protocol.timeline_commit import CommitRejected

    with pytest.raises(CommitRejected) as raised:
        submit(realm, call, reads=[])

    failure_body = raised.value.failure
    details = failure_body["details"]
    assert failure_body["http_status"] == 422
    assert failure_body["code"] == "validation_error"
    assert details["status"] == "invalid"
    assert details["reason"] == "previous_value_mismatch"
    assert details["path"] == ["name"]
    assert details["base"] == base
    assert details["current"] == base
    assert details["hint"]
    assert details["suggested_command"]
    assert realm.head == base
    assert realm.accepted == []
    assert realm.prepared == []


def test_changed_head_replay_remains_a_conflict():
    realm = DetachedRealm()
    base = detached(realm.head)
    submit(realm, patch(change(["name"], present("Renamed Film"), "B")), reads=[])

    from runtime_protocol.timeline_commit import CommitRejected

    with pytest.raises(CommitRejected) as raised:
        submit(realm, patch(change(["name"], present("Renamed Film"), "C")),
               reads=[], base=base)

    failure_body = raised.value.failure
    assert failure_body["http_status"] == 409
    assert failure_body["code"] == "conflict"
    assert failure_body["details"]["status"] == "conflict"
    assert failure_body["details"]["reason"] == "value_conflict"
    assert failure_body["details"]["current"] == realm.head
    assert len(realm.accepted) == 1


def test_malformed_command_at_base_is_invalid():
    realm = DetachedRealm()
    malformed = {
        "schema_version": 1,
        "op": "clip.move",
        "version": "1",
        "select": "parent/clip:clip-a",
        "args": {},
    }

    from runtime_protocol.timeline_commit import CommitRejected

    with pytest.raises(CommitRejected) as raised:
        realm.call([malformed])

    failure_body = raised.value.failure
    assert failure_body["http_status"] == 422
    assert failure_body["code"] == "validation_error"
    assert failure_body["details"]["status"] == "invalid"
    assert failure_body["details"]["reason"] == "invalid_edit_command"
    assert failure_body["details"]["path"] == ["commands"]
    assert failure_body["details"]["current"] is None


def test_preview_projects_landing_head_without_durable_writes():
    realm = DetachedRealm()
    before = {
        "head": detached(realm.head),
        "documents": detached(realm.documents),
        "entries": detached(realm.entries),
        "accepted": detached(realm.accepted),
        "prepared": detached(realm.prepared),
    }

    result = realm.call([realm.move()], dry_run=True)

    after = {
        "head": detached(realm.head),
        "documents": detached(realm.documents),
        "entries": detached(realm.entries),
        "accepted": detached(realm.accepted),
        "prepared": detached(realm.prepared),
    }
    assert after == before
    assert result["receipt"] is None
    assert result["data"]["status"] == "preview"
    assert result["data"]["would_status"] == "accepted"
    assert result["data"]["evaluated_head"] == before["head"]


def test_preview_exposes_authoritative_steps_and_merge_mode_from_prepared_records():
    request = {
        "base_revision_id": "rev-0",
        "base_publication_id": "pub-0",
    }
    prepared = {
        "records": {
            "label": "One note",
            "steps": [{"id": "note", "patch": []}],
            "merge_mode": "atomic",
        }
    }
    result = complete_preview(
        {"data": {"status": "preview"}, "receipt": None},
        prepared,
        request,
        {"revision_id": "rev-1", "publication_id": "pub-1"},
    )

    assert result["receipt"] is None
    assert result["data"]["evaluated_head"] == {
        "revision_id": "rev-1", "publication_id": "pub-1"
    }
    assert result["data"]["would_status"] == "merged"
    assert result["data"]["steps"] == prepared["records"]["steps"]
    assert result["data"]["merge_mode"] == "atomic"


def _preview_scope(prepared):
    result = complete_preview(
        {"data": {"status": "preview"}, "receipt": None},
        prepared,
        {"base_revision_id": "rev-0", "base_publication_id": "pub-0"},
        {"revision_id": "rev-0", "publication_id": "pub-0"},
    )
    return result["data"]


def test_preview_scope_list_remove_distinguishes_target_from_order_assertions():
    change = {
        "op": "list.remove", "ref": "internal-revision:rev-1", "path": ["clips"],
        "id": "clip-b", "before": present({"id": "clip-b"}),
        "order_before": ["clip-a", "clip-b", "clip-c"],
    }
    prepared = {"records": {
        "label": "Remove clip",
        "steps": [{
            "id": "s0", "label": "Remove clip", "intent": "", "tags": [],
            "command_ordinals": [0], "patch": [change],
            "dependencies": [{
                "kind": "collection", "ref": "internal-revision:rev-1", "path": ["clips"],
                "members": ["clip-a", "clip-b", "clip-c"],
                "order": ["clip-a", "clip-b", "clip-c"],
            }],
        }],
        "commands": [{
            "command": {"op": "doc.patch", "select": None, "args": {"changes": [change]}},
            "writes": [{
                "ref": "internal-revision:rev-1", "path": ["clips", "id:clip-b"],
                "before": present({"id": "clip-b"}), "after": {"state": "absent"},
            }],
            "derived_writes": [], "reads": [], "selections": [], "created": [],
        }],
    }}

    data = _preview_scope(prepared)

    assert data["scope"]["targets"] == ["clip-b"]
    assert data["scope"]["assertions"] == ["clip-a", "clip-c"]
    assert data["scope"]["complete"] is True
    assert data["scope"]["unattributed"] == []


def test_preview_scope_set_element_distinguishes_target_from_selection_assertions():
    prepared = {"records": {
        "label": "Set effect",
        "steps": [{
            "id": "s0", "label": "Set effect", "intent": "", "tags": [],
            "command_ordinals": [0],
            "patch": [{
                "op": "set", "ref": "internal-revision:rev-1",
                "path": ["clips", "id:picture-1", "elementRef"],
                "before": present({"id": "reveal"}), "value": {"id": "reveal2"},
            }],
            "dependencies": [{
                "kind": "collection", "ref": "internal-revision:rev-1", "path": ["clips"],
                "members": ["picture-1", "voice-1"], "order": ["picture-1", "voice-1"],
            }],
        }],
        "commands": [{
            "command": {
                "op": "clip.set-element", "select": "occurrence:occ-1/clip:picture-1",
                "resolved": ["occurrence:occ-1/clip:picture-1"], "args": {},
            },
            "writes": [{
                "ref": "occurrence:occ-1/clip:picture-1", "path": ["elementRef"],
                "before": present({"id": "reveal"}), "after": present({"id": "reveal2"}),
            }],
            "derived_writes": [],
            "reads": [{
                "ref": "occurrence:occ-1/clip:picture-1", "path": ["elementRef"],
                "state": present({"id": "reveal"}),
            }],
            "selections": [{
                "key": "element.targets", "owner": "occurrence:occ-1",
                "members": ["occurrence:occ-1/clip:picture-1", "occurrence:occ-1/clip:voice-1"],
                "order": ["occurrence:occ-1/clip:picture-1", "occurrence:occ-1/clip:voice-1"],
                "boundaries": ["occurrence:occ-1/clip:picture-1", "occurrence:occ-1/clip:voice-1"],
                "policy": "guard-membership", "query_version": 1,
            }],
            "created": [],
        }],
    }}

    data = _preview_scope(prepared)

    assert data["scope"]["targets"] == ["picture-1"]
    assert data["scope"]["assertions"] == ["voice-1"]
    assert data["scope"]["complete"] is True


def test_preview_scope_parent_cleanup_set_targets_only_removed_clip():
    before = [{"id": "clip-a"}, {"id": "clip-b"}, {"id": "clip-c"}]
    after = [{"id": "clip-a"}, {"id": "clip-c"}]
    prepared = {"records": {
        "label": "Clean parent clips",
        "steps": [{
            "id": "s0", "label": "Clean parent clips", "intent": "", "tags": [],
            "command_ordinals": [0],
            "patch": [{
                "op": "set", "ref": "parent", "path": ["config", "clips"],
                "before": present(before), "value": after,
            }],
            "dependencies": [{
                "kind": "collection", "ref": "parent", "path": ["config", "clips"],
                "members": ["clip-a", "clip-b", "clip-c"],
                "order": ["clip-a", "clip-b", "clip-c"],
            }],
        }],
        "commands": [{
            "command": {"op": "doc.patch", "select": None, "args": {"changes": []}},
            "writes": [{
                "ref": "parent", "path": ["config", "clips"],
                "before": present(before), "after": present(after),
            }],
            "derived_writes": [], "reads": [], "selections": [], "created": [],
        }],
    }}

    data = _preview_scope(prepared)

    assert data["scope"]["targets"] == ["clip-b"]
    assert data["scope"]["assertions"] == ["clip-a", "clip-c"]


def _scope_of(change=None, write=None):
    step = {"id": "s0", "label": "x", "intent": "", "tags": [], "command_ordinals": [0],
            "patch": [change] if change else [], "dependencies": []}
    command = {"command": {"op": "doc.patch", "select": None, "args": {}},
               "writes": [write] if write else [], "derived_writes": [],
               "reads": [], "selections": [], "created": []}
    return _preview_scope({"records": {"label": "x", "steps": [step], "commands": [command]}})["scope"]


def _written(scope):
    return set(scope["targets"]) | set(scope["unattributed"])


def _set_collection(before, after, path=("config", "clips")):
    path = list(path)
    return dict(
        change={"op": "set", "ref": "parent", "path": path,
                "before": present(before), "value": after},
        write={"ref": "parent", "path": path,
               "before": present(before), "after": present(after)},
    )


def test_preview_scope_reorder_set_is_not_dropped():
    scope = _scope_of(**_set_collection([{"id": "a"}, {"id": "b"}], [{"id": "b"}, {"id": "a"}]))
    assert _written(scope) >= {"a", "b"}
    assert not set(scope["assertions"]) & _written(scope)


def test_preview_scope_row_content_change_is_target():
    scope = _scope_of(**_set_collection([{"id": "a", "x": 1}, {"id": "b"}],
                                        [{"id": "a", "x": 2}, {"id": "b"}]))
    assert scope["targets"] == ["a"]
    assert scope["complete"] is True


def test_preview_scope_plain_string_rows_are_not_dropped():
    scope = _scope_of(**_set_collection(["a", "b"], ["a", "c"]))
    assert scope["complete"] is False
    assert scope["unattributed"]


def test_preview_scope_scalar_write_on_shot_and_occurrence_refs():
    for ref, expected in (("shot:s1", "s1"), ("occurrence:occ-1", "occ-1")):
        write = {"ref": ref, "path": ["duration"], "before": present(1), "after": present(2)}
        change = {"op": "set", "ref": ref, "path": ["duration"], "before": present(1), "value": 2}
        scope = _scope_of(change=change, write=write)
        assert scope["targets"] == [expected]
        assert expected not in scope["assertions"]


def test_preview_scope_list_change_without_id_is_not_dropped_or_asserted():
    change = {"op": "list.reorder", "ref": "internal-revision:rev-1", "path": ["clips"],
              "order_before": ["clip-a", "clip-b"]}
    scope = _scope_of(change=change)
    assert scope["unattributed"]
    assert scope["complete"] is False
    assert scope["assertions"] == []


def test_preview_scope_empty_is_emitted_and_complete():
    scope = _scope_of()
    assert scope == {"targets": [], "assertions": [], "unattributed": [], "complete": True}


def test_preview_scope_summary_is_capped_but_scope_is_full():
    ids = [f"clip-{n}" for n in range(60)]
    data = _preview_scope({"records": {"label": "x", "steps": [], "commands": [{
        "command": {"op": "doc.patch", "select": None, "args": {}},
        "writes": [], "derived_writes": [], "reads": [], "created": [],
        "selections": [{"members": ids}]}]}})
    assert data["scope"]["assertions"] == ids
    assert len(data["scope_summary"]) < 400


def _absent_vs_empty(ref, path, before, after):
    write = {"ref": ref, "path": path, "before": before, "after": after}
    return _scope_of(write=write)


def test_preview_scope_absent_to_empty_collection_on_entity_ref_targets_owner():
    scope = _absent_vs_empty("shot:s1", ["items"], {"state": "absent"}, present([]))
    assert scope["targets"] == ["s1"]


def test_preview_scope_empty_to_absent_collection_on_entity_ref_targets_owner():
    scope = _absent_vs_empty("shot:s1", ["items"], present([]), {"state": "absent"})
    assert scope["targets"] == ["s1"]


def test_preview_scope_absent_vs_empty_on_parent_ref_is_unattributed():
    for before, after in (({"state": "absent"}, present([])), (present([]), {"state": "absent"})):
        scope = _absent_vs_empty("parent", ["config", "clips"], before, after)
        assert scope["complete"] is False
        assert scope["unattributed"]
