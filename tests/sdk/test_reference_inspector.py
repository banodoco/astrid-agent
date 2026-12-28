"""Optional host interface for SM-9. No application route or executor is registered."""
import copy
import json

import pytest

from astrid.sdk import reference_edits, shot_plan
from astrid.sdk.reference_inspector import ReferenceInspectorPort
from astrid.sdk.remote import RemoteMedia
from astrid.sdk.timeline import Timeline
from astrid.sdk.workspace_client import WorkspaceClientError
from tests.sdk import test_reference_edits as fixtures

public_inventory = fixtures.public_inventory
runtime = fixtures.runtime

TARGET = {"shot_occurrence": "occ-film", "input_id": "street", "component": "image", "expected_revision": "r12"}
CHANGE = {**TARGET, "request_id": "gesture", "value": .65, "provider": "p", "selection_revision": "s"}


def test_missing_scope_or_client_cannot_be_bound():
    for args in ((None, "p", "t"), (object(), " ", "t"), (object(), "p", None)):
        with pytest.raises(ValueError):
            ReferenceInspectorPort(*args)


def test_refuse_untrusted_scope_pins_tools_malformed_values_and_flags_before_client_use():
    class NoAccess:
        def __getattr__(self, attr):
            pytest.fail(f"invalid inspector input accessed the client at {attr}")

    port = ReferenceInspectorPort(NoAccess(), "p", "t")

    def refused(call, payload):
        result = call(payload)
        assert set(result) == {"ok", "data", "error", "idempotency_key", "receipt"}
        assert not result["ok"] and result["data"] is None and result["receipt"] is None
        assert result["error"]["code"] == "validation_error"

    for field in ("project_id", "timeline_id", "actor", "outbox_path", "client", "host", "entry", "operation",
                  "version", "digest", "binding", "slot", "command", "args", "controls", "credentials"):
        refused(port.preview, {**TARGET, field: "foreign"})
        refused(port.edit, {**CHANGE, field: "foreign"})
    for malformed in (None, [], "shot", {}, {**TARGET, "component": "unknown"}, {**TARGET, "input_id": 1},
                      {**TARGET, "expected_revision": " "}, {**TARGET, "as_reference": "true"}):
        refused(port.preview, malformed)
        refused(port.edit, malformed)
    for field in ("value", "provider", "selection_revision", "request_id"):
        refused(port.edit, {k: v for k, v in CHANGE.items() if k != field})
    for value in (True, "0.65", float("nan"), -1, 1.01):
        refused(port.edit, {**CHANGE, "value": value})
    for flag in ("replace_provider", "reset", "as_reference"):
        refused(port.edit, {**CHANGE, flag: 1})
    for field in ("provider", "selection_revision", "value", "as_reference", "replace_provider"):
        refused(port.edit, {**TARGET, "request_id": "g", "reset": True, field: False})
    refused(port.preview, CHANGE)


def test_port_previews_edits_and_reconciles_real_publications(runtime, public_inventory, tmp_path, monkeypatch):
    env = runtime

    def objects(project, **kwargs):
        page = env.service.list_project_objects(project, **kwargs)
        return page["items"], page["next_cursor"]

    env.generated.list_project_objects = objects
    env.client.media = RemoteMedia(env.client._remote._transport)
    digest = next(row["digest"] for row in env.service.list_project_objects(env.project)["items"]
                  if row["media_type"] == "image/png")
    source = {"media": "sha256:" + digest.removeprefix("sha256:"), "use": "look", "note": "The same image."}
    initial = {"version": 2, "inputs": [{"input_id": "actor", **source}, {"input_id": "street", **source}]}
    outbox = tmp_path / "outbox.json"
    timeline = Timeline.open(env.project, "t", client=env.client, outbox_path=outbox)

    def seed(t):
        t.bundle["shots"]["film"]["payload"]["metadata"]["plan"] = initial

    base = timeline.commit(seed, label="Shared placements", key="base")["data"]["accepted_revision_id"]
    port = ReferenceInspectorPort(env.client, env.project, "t", outbox_path=outbox)
    baseline = len(env.calls)
    target = {**TARGET, "expected_revision": base}
    offer = port.preview(target)
    assert offer["ok"] and offer["data"]["status"] == "choose"
    assert offer["data"]["query"]["expected_revision"] == base
    choice = next(row for row in offer["data"]["choices"] if row["provider"] == "ramp.ramp")
    change = {**target, "request_id": "edit-9", "value": .65, "provider": choice["provider"],
              "selection_revision": offer["data"]["selection_revision"], "reset": False}
    before = copy.deepcopy(change)
    assert port.edit({**change, "selection_revision": "old"})["error"]["code"] == "conflict"
    assert len(env.calls) == baseline
    first = port.edit(change)
    assert first["ok"] and first["data"]["request_id"] == "edit-9" and change == before
    control, = first["data"]["controls"]
    assert control["binding"] == {"operation": "reference.strength", "version": 1,
                                  "provider": choice["provider"], "digest": choice["digest"]}
    assert control["values"] == [{"input_id": "street", "component": "image", "value": .65}]
    assert json.loads(json.dumps(first)) == first
    assert port.edit(change) == first
    assert env.calls[-2] == env.calls[-1] and env.replies[-2] == env.replies[-1]
    assert port.preview(target)["error"]["code"] == "conflict"
    assert port.edit({**change, "request_id": "moved"})["error"]["code"] == "conflict"
    assert len(env.calls) == baseline + 2
    current = {**target, "expected_revision": first["data"]["revision"]}

    def unavailable():
        raise reference_edits._Unavailable("restore the installed host")

    monkeypatch.setattr(reference_edits, "_inventory", unavailable)
    disabled = port.preview(current)
    assert disabled["ok"] and disabled["data"]["status"] == "unavailable"
    assert disabled["data"]["choices"] == [] and disabled["data"]["saved"] == control

    # Construct outside the send path so a malformed fixture cannot masquerade as a lost reply.
    lost_reply = WorkspaceClientError(0, "unavailable", "lost reply")

    def lost(*args, **kwargs):
        env.send(*args, **kwargs)
        raise lost_reply

    reset = {**current, "request_id": "reset-9", "reset": True}
    env.generated.commit_timeline = lost
    unknown = port.edit(reset)
    assert unknown["error"]["code"] == "outcome_unknown"
    assert unknown["error"]["details"]["request_id"] == reset["request_id"]
    env.generated.commit_timeline = env.send
    accepted = port.edit(reset)
    assert accepted["ok"] and accepted["data"]["controls"] == [] and accepted["data"]["revision"] == base
    assert env.calls[-2] == env.calls[-1] and env.replies[-2] == env.replies[-1]
    assert len(env.calls) == baseline + 4
    history = env.service.list_timeline_commits(env.project, "t", authorize=lambda: None)["items"]
    for result, native in ((first, env.replies[-3]), (accepted, env.replies[-1])):
        publication = result["data"]["publication_id"]
        row, = [item for item in history if item["publication_id"] == publication]
        assert row["receipt"] == native["receipt"] and row["receipt"]["result"] == native["data"]
        assert row["revision_id"] == native["data"]["accepted_revision_id"] == result["data"]["revision"]
    assert first["data"]["publication_id"] != accepted["data"]["publication_id"]
    head = shot_plan._open(env.client, env.project, "t")
    assert shot_plan.read_plan(head["shots"]["film"]) == initial
