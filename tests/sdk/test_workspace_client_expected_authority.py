"""Bound enumeration reads carry the connection's verified receiving authority.

The workspace-v1 contract requires ``expected_authority`` on ``listProjects``,
``listProjectTasks``, ``listTimelines``, ``listRunEvents`` and ``listEvents``: the
verified handshake's actor and realm plus the Runtime instance and boot session
reported by health.  An omitted condition is refused with 400 and never becomes
an ordinary authenticated read.
"""
from __future__ import annotations

import io
import json
from urllib.parse import parse_qs, urlsplit

from astrid_runtime_client import generated
from astrid_runtime_client.contract_metadata import SCHEMA_DIGEST

from astrid.core.project.guidance import FIRST_PROJECT_NAME, FIRST_PROJECT_SLUG
from astrid.sdk.client import AstridClient
from astrid.sdk.generation import _resolve_invoke_destination

REALM, ACTOR = "realm-7f3a", "owner"
PROJECT_ID = "project-1"
# The Runtime's live identity: the authenticated actor, its realm, instance and boot.
LIVE = {
    "actor_id": ACTOR,
    "realm_id": REALM,
    "runtime_instance_id": "instance-4c9e",
    "runtime_session_id": "boot-51b0",
}
SCOPES = ["projects:read", "projects:write", "objects:read", "objects:write", "tasks:read", "tasks:write"]
PROJECT = {
    "project_id": PROJECT_ID, "realm_id": REALM, "slug": FIRST_PROJECT_SLUG, "name": FIRST_PROJECT_NAME,
    "metadata": {}, "version": 1, "created_at": "2026-12-26T00:00:00Z", "updated_at": "2026-12-26T00:00:00Z",
    "archived": False,
}
BOUND_READS = (
    "/v1/projects",
    f"/v1/projects/{PROJECT_ID}/tasks",
    f"/v1/projects/{PROJECT_ID}/timelines",
    "/v1/events",
    "/v1/runs/run-1/events",
)


class _Response(io.BytesIO):
    headers = {"Content-Type": "application/json"}

    def __init__(self, status, payload):
        super().__init__(json.dumps(payload).encode())
        self.status = status


def test_bound_reads_carry_the_verified_authority(monkeypatch):
    requests = []

    def runtime(request, *, timeout):
        url = urlsplit(request.full_url)
        query = parse_qs(url.query)
        requests.append((request.method, url.path, query))
        if url.path == "/v1/health":
            return _Response(200, {
                "status": "ok", "protocol": "workspace.v1", "runtime_epoch": 1,
                "runtime_instance_id": LIVE["runtime_instance_id"],
                "runtime_session_id": LIVE["runtime_session_id"],
                "schema_digest": SCHEMA_DIGEST, "identity": None,
            })
        if url.path == "/v1/handshake":
            return _Response(200, {
                "protocol": "workspace.v1", "schema_digest": SCHEMA_DIGEST, "session_id": "session-1",
                "actor_id": ACTOR, "realm_id": REALM, "scopes": SCOPES,
                "capabilities": ["execution_binding.targeted.v1"],
            })
        if url.path == "/v1/projects/selection":
            return _Response(404, {"code": "not_found", "message": "no project is selected"})
        if request.method == "GET" and url.path in BOUND_READS:
            # The Runtime's read_history rule: an omitted condition is refused
            # like a malformed one, before any lookup.
            condition = query.get("expected_authority")
            if condition is None:
                return _Response(400, {
                    "code": "protocol_error", "message": "expected_authority query parameter is required",
                })
            if json.loads(condition[0]) != LIVE:
                return _Response(409, {
                    "code": "conflict", "message": "generation-history authority mismatch",
                    "details": {"reason": "generation_history_authority_mismatch"},
                })
            return _Response(200, {"items": [PROJECT] if url.path == "/v1/projects" else [], "next_cursor": None})
        raise AssertionError(f"unexpected Runtime request {request.method} {url.path}")

    monkeypatch.setattr(generated, "_urlopen_loopback", runtime)
    client = AstridClient.open(
        endpoint="http://127.0.0.1:8123", credential="owner-token", realm_id=REALM, actor_id=ACTOR,
        client_name="bound-read-test", client_version="test", protocol_version="workspace.v1",
    )

    # With no project selected, the generation resolver enumerates projects.
    assert _resolve_invoke_destination(
        client=client, out=None, project=None, project_root=None, dry_run=True,
    ) == (None, PROJECT_ID)

    transport = client._remote._transport
    transport.list_project_tasks(PROJECT_ID)
    transport.list_timelines(PROJECT_ID)
    transport.list_events(aggregate_id="task-1")
    transport.list_run_events("run-1")

    bound = [(path, query) for method, path, query in requests if method == "GET" and path in BOUND_READS]
    assert [path for path, _ in bound] == list(BOUND_READS)
    for _, query in bound:
        assert json.loads(query["expected_authority"][0]) == LIVE
        assert len(query["expected_authority"]) == 1
