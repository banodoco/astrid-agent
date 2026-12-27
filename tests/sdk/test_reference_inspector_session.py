"""The local host can only carry the SDK's verified receiving authority."""
from astrid.sdk.client import AstridClient
from astrid.sdk.reference_inspector import ReferenceInspectorPort
from astrid.sdk.remote import RemoteAstridClient
from astrid.sdk.workspace_client import WorkspaceClient


def test_verified_session_requires_opening_handshake_and_bound_workspace():
    endpoint = "http://127.0.0.1:17391"
    ws = WorkspaceClient.__new__(WorkspaceClient)
    ws.endpoint, ws.actor_id = endpoint, "editor"
    ws._last_handshake = {"actor_id": "editor", "realm_id": "realm", "session_id": "opening"}
    port = ReferenceInspectorPort(AstridClient(remote=RemoteAstridClient(ws)), "p", "t")
    # Decline both a pre-R19 WorkspaceClient and an unverified connection.
    ws.expected_authority = None
    assert port.verified_session(endpoint=endpoint) is None
    ws.expected_authority = lambda: None
    assert port.verified_session(endpoint=endpoint) is None
    authority = {"actor_id": "editor", "realm_id": "realm",
                 "runtime_instance_id": "instance", "runtime_session_id": "boot"}
    ws.expected_authority = lambda: authority
    observed = port.verified_session(endpoint=endpoint)
    assert observed == (authority, "opening")
    assert observed[0] is not authority
    assert port.verified_session(endpoint="http://127.0.0.1:17392") is None
    for name in ("realm_id", "actor_id", "session_id"):
        old = ws._last_handshake.pop(name)
        assert port.verified_session(endpoint=endpoint) is None
        ws._last_handshake[name] = old
    ws.actor_id = "other"
    assert port.verified_session(endpoint=endpoint) is None
    assert ReferenceInspectorPort(object(), "p", "t").verified_session(endpoint=endpoint) is None
