"""Recast checklist convergence against a real Runtime daemon (banodoco/astrid-dev#2525).

Two agents that both list scene checklists before either creates one must
converge on one document: the stable derived ID plus the Runtime primary key
make the second creator receive the existing document. Different content for
the same scene and timeline is a typed conflict instead.
"""
from __future__ import annotations

import threading

import pytest

pytestmark = pytest.mark.integration  # needs the Runtime from a second checkout (real_runtime fixture)


def _content(scene, timeline="timeline-1", note="after every change"):
    return ("# Retake checklist\n\n"
            "| Scene | Project ID | Timeline | Document ID | Feedback cadence |\n"
            "| --- | --- | --- | --- | --- |\n"
            f"| {scene} | project-a | {timeline} |  | {note} |\n")


def _open(daemon):
    from astrid.sdk.client import AstridClient

    return AstridClient.open(
        endpoint=daemon.endpoint,
        credential=daemon.credential_path,
        realm_id=daemon.service.realm["id"],
        actor_id="owner",
        client_name="recast-checklist-runtime-tests",
        client_version="1",
        protocol_version="workspace.v1",
    )


@pytest.fixture
def runtime_project(real_runtime, tmp_path):
    daemon = real_runtime(tmp_path / "realm", support_root=tmp_path / "support")
    project = daemon.service.create_project({"slug": "recast-checklist", "name": "Recast checklist"})["id"]
    return daemon, project


def test_recast_checklist_parallel_create_converges_on_one_row(runtime_project):
    daemon, project = runtime_project
    content = _content("Kitchen recast")
    clients = [_open(daemon), _open(daemon)]
    # Both agents list before either creates: both see no checklist for the scene.
    for client in clients:
        assert client.documents.list(project=project, kind="h3_av.recast-checklist").data == []

    barrier = threading.Barrier(2)
    results = [None, None]

    def create_at_barrier(index):
        barrier.wait(timeout=30)
        results[index] = clients[index].documents.create(
            project=project, kind="h3_av.recast-checklist", content=content)

    threads = [threading.Thread(target=create_at_barrier, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert all(not thread.is_alive() for thread in threads)
    first, second = results
    assert first.ok and second.ok, (first.as_dict(), second.as_dict())
    assert second.data["document_id"] == first.data["document_id"]

    listed = clients[0].documents.list(project=project, kind="h3_av.recast-checklist")
    assert listed.ok
    assert len(listed.data) == 1
    assert listed.data[0]["document_id"] == first.data["document_id"]
    assert listed.data[0]["content"] == content


def test_recast_checklist_different_content_same_scene_conflicts(runtime_project):
    daemon, project = runtime_project
    client = _open(daemon)
    first = client.documents.create(project=project, kind="h3_av.recast-checklist",
                                    content=_content("Kitchen recast"))
    assert first.ok, first.as_dict()
    second = client.documents.create(project=project, kind="h3_av.recast-checklist",
                                     content=_content("Kitchen recast", note="only on Fridays"))
    assert not second.ok
    assert second.error.code == "conflict"
    assert second.error.details["document_id"] == first.data["document_id"]

    listed = client.documents.list(project=project, kind="h3_av.recast-checklist")
    assert listed.ok
    assert len(listed.data) == 1
    assert listed.data[0]["content"] == _content("Kitchen recast")
