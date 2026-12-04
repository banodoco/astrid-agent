"""Real Runtime setup for moved-head custody tests."""
from astrid.sdk.timeline import Timeline
from tests.editing_conformance.test_commit_runtime_m1 import open_client


def moved_case(real_runtime, tmp_path):
    daemon = real_runtime(authoring_profile="astrid")
    project = daemon.service.create_project({"slug": "moved-custody", "name": "Moved custody"})["id"]
    client = open_client(daemon)
    created = client.timelines.create_empty(project=project, timeline_id="film", name="Film",
                                             idempotency_key="create-film")
    assert created.ok, created.as_dict()
    path = tmp_path / "outbox.json"
    tl = Timeline.open(project, "film", client=client, outbox_path=path)

    def seed(working):
        working.track("titles", kind="visual")
        working.add_text("Title", at=0, hold=1, track="titles", id="a")

    tl.commit(seed, label="Seed", idempotency_key="seed")
    return daemon, client, project, path, tl


def move_peer(real_runtime, client, project, tmp_path, base):
    peer = Timeline.open(project, "film", client=client, outbox_path=tmp_path / "peer-outbox.json")
    result = peer.commit(lambda working: working.move("parent/clip:a", 10),
                         label="Peer move", idempotency_key="peer")
    head = peer.session._state()["base"]
    assert head != base
    assert result["receipt"]["receipt_id"] == head["publication_id"]
    assert result["data"]["accepted_revision_id"] == head["revision_id"]
    return head
