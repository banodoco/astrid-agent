"""CR-3 copy lookup over the real Runtime task/attempt/object ledger."""

from __future__ import annotations

import base64
import hashlib
import time
from types import SimpleNamespace

import pytest

from astrid.packs.rendering.actions.render.task_adapter import (
    CLIP_COPY_CAPABILITY, RenderExportRefused, select_clip,
)
from astrid.sdk.invocation import lookup_clip_copy
from runtime_protocol.errors import LeaseError
from runtime_protocol.service import RuntimeService
from runtime_protocol.store import RealmStore


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@pytest.fixture
def ledger(tmp_path):
    root = tmp_path / "realm"
    RealmStore.initialize(root).close()
    service = RuntimeService(root)
    project = service.create_project({"slug": "clip-fixture", "name": "Clip Fixture"}, idempotency_key="project")["id"]
    capability_digest = _digest(CLIP_COPY_CAPABILITY.encode())
    service.register_capability({"capability_id": CLIP_COPY_CAPABILITY, "definition_digest": capability_digest})
    for worker in ("a", "b"):
        service.register_executor({"executor_id": worker, "capabilities": [CLIP_COPY_CAPABILITY]},
                                  idempotency_key="worker-" + worker)

    def tasks(project, **kwargs):
        page = service.list_project_tasks(project, **kwargs)
        return page["items"], page.get("next_cursor")

    client = SimpleNamespace(tasks=SimpleNamespace(list=tasks, list_managed_outputs=service.managed_outputs),
                             media=SimpleNamespace(read_bytes=lambda digest: service.object(digest)[1]))

    def admit(key, identity, version, worker="a"):
        values = {"clip": "clip-1", "expected_identity": identity,
                  "timeline_authority": {"timeline_id": "timeline-1", "config_version": version}}
        created = service.create_task({"project": project, "capability_id": CLIP_COPY_CAPABILITY,
                                       "capability_digest": capability_digest, "input_object_ids": [],
                                       "idempotency_key": key, "spec": {"inputs": values}})
        attempt = service.claim_next({"executor_id": worker, "capability_ids": [CLIP_COPY_CAPABILITY],
                                      "runtime_epoch": service.health()["runtime_epoch"]},
                                     idempotency_key=key + "-claim")
        assert attempt["task_id"] == created["task"]["id"]
        return created["task"]["id"], attempt

    def lookup(identity):
        return lookup_clip_copy(client, project=project, timeline_id="timeline-1",
                                clip_id="clip-1", render_identity=identity)

    try:
        yield service, admit, lookup
    finally:
        service.close()


def _output(port, data, filename, media_type, ordinal):
    return {"name": port, "output_port": port, "filename": filename, "kind": "object",
            "digest": _digest(data), "media_type": media_type, "size": len(data),
            "data_base64": base64.b64encode(data).decode("ascii"),
            "role": "result", "durability": "durable", "ordinal": ordinal}


def _outputs(key):
    return [_output("clip_copy", (key + "-video").encode(), "clip.webm", "video/webm", 0),
            _output("contact_sheet", (key + "-sheet").encode(), "contact-sheet.png", "image/png", 1)]


def _lease(attempt):
    return {key: attempt[key] for key in ("lease_id", "fence", "runtime_epoch")}


def _settle(service, attempt, key):
    service.settle_attempt(attempt["attempt_id"], {**_lease(attempt), "outputs": _outputs(key)},
                           idempotency_key=key + "-settle")


def test_fenced_copy_lookup_stale_and_missing(ledger):
    service, admit, lookup = ledger
    task, attempt = admit("first", "a" * 64, 1)
    assert lookup("a" * 64) is None
    with pytest.raises(LeaseError):
        service.settle_attempt(attempt["attempt_id"],
                               {**_lease(attempt), "fence": attempt["fence"] + 1,
                                "outputs": _outputs("first")}, idempotency_key="wrong-fence")
    assert lookup("a" * 64) is None
    _settle(service, attempt, "first")
    found = lookup("a" * 64)
    assert found["current"] is True
    assert found["task"]["task_id"] == task
    assert set(found["outputs"]) == {"clip_copy", "contact_sheet"}
    assert lookup("b" * 64)["current"] is False
    service.cas.path_for(_digest(b"first-sheet").removeprefix("sha256:")).unlink()
    assert lookup("a" * 64) is None


def test_newer_identity_fences_late_result_and_preserves_prior_copy_on_failure(ledger):
    service, admit, lookup = ledger
    first, a = admit("first", "a" * 64, 1)
    _settle(service, a, "first")
    time.sleep(0.02)
    _, late = admit("late", "b" * 64, 2)
    time.sleep(0.02)
    _, failed = admit("failed", "c" * 64, 3, worker="b")
    service.fail_attempt(failed["attempt_id"], {**_lease(failed), "reason": "fixture failure"},
                         idempotency_key="failed-settle")
    time.sleep(0.02)
    _settle(service, late, "late")
    found = lookup("c" * 64)
    assert found["task"]["task_id"] == first
    assert found["current"] is False
    newest, attempt = admit("newest", "c" * 64, 3, worker="b")
    _settle(service, attempt, "newest")
    assert lookup("c" * 64)["task"]["task_id"] == newest
    assert lookup("c" * 64)["current"] is True


@pytest.mark.parametrize("kind", ["video", "image", "audio", "text", "shot"])
def test_native_clip_refused_with_inspection_and_range_guidance(kind):
    with pytest.raises(RenderExportRefused, match="timelines show --clip.*timelines render --range"):
        select_clip({"clips": [{"id": "native", "clipType": kind}]}, "native")
