"""Typed reference inspector for an authenticated host's current project and timeline.

This module does not publish an HTTP route. The binding host owns authentication,
authorization, actor identity and access to the existing SDK client and outbox.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from astrid.core.pack.relationships import SHARED_CALLER_FIXTURE
from astrid.sdk import reference_edits
from astrid.sdk.shot_plan import ShotPlanError, _failure

_TARGET = frozenset({"shot_occurrence", "input_id", "component", "expected_revision"})


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ShotPlanError(f"reference inspector needs a nonempty {name}")
    return value


def _target(body: dict[str, Any]) -> dict[str, str]:
    if not isinstance(body, dict):
        raise ShotPlanError("reference input must be a JSON object")
    target = {key: _text(body.get(key), key) for key in sorted(_TARGET)}
    reference_edits._query(target["shot_occurrence"], target["expected_revision"],
                           target["input_id"], target["component"])
    return target


def _flags(body: dict[str, Any], names: set[str], extra: set[str]) -> None:
    if set(body) - _TARGET - names - extra:
        raise ShotPlanError("unexpected reference input field")
    for flag in sorted(names):
        if flag in body and type(body[flag]) is not bool:
            raise ShotPlanError(f"{flag} must be a boolean")


@dataclass(frozen=True, slots=True)
class ReferenceInspectorPort:
    """Bind on the trusted side for one authorized scope, with no arbitrary tool dispatch."""

    client: Any = field(repr=False)
    project_id: str
    timeline_id: str
    outbox_path: Path | None = field(default=None, repr=False)

    def __post_init__(self):
        if self.client is None:
            raise ValueError("the reference inspector needs an authenticated SDK client")
        _text(self.project_id, "project_id")
        _text(self.timeline_id, "timeline_id")

    def preview(self, body: dict[str, Any]) -> dict[str, Any]:
        """Resolve the same current reference and provider choices as the CLI."""
        try:
            target = _target(body)
            _flags(body, {"as_reference"}, set())
        except ShotPlanError as exc:
            return _failure("validation_error", str(exc)).as_dict()
        return reference_edits.preview_reference(
            self.client, self.project_id, self.timeline_id,
            target["shot_occurrence"], target["input_id"], target["component"],
            expected_revision=target["expected_revision"], as_reference=body.get("as_reference", False),
        ).as_dict()

    def edit(self, body: dict[str, Any]) -> dict[str, Any]:
        """Submit one set/reset gesture, preserving the caller's key across an exact retry."""
        try:
            target = _target(body)
            reset = body.get("reset", False)
            if reset is True:
                _flags(body, {"reset"}, {"request_id"})
            else:
                _flags(body, {"reset", "as_reference", "replace_provider"},
                       {"request_id", "value", "provider", "selection_revision"})
            edit: dict[str, Any] = {
                **target,
                "operation": SHARED_CALLER_FIXTURE.operation,
                "version": SHARED_CALLER_FIXTURE.version,
                "request_id": _text(body.get("request_id"), "request_id"),
            }
            if not reset:
                edit.update(value=body.get("value"), provider=body.get("provider"),
                            selection_revision=body.get("selection_revision"))
        except ShotPlanError as exc:
            return _failure("validation_error", str(exc)).as_dict()
        return reference_edits.edit_reference(
            self.client, self.project_id, self.timeline_id, edit, reset=reset,
            as_reference=body.get("as_reference", False), replace_provider=body.get("replace_provider", False),
            outbox_path=self.outbox_path,
        ).as_dict()

    def matches_session(self, *, endpoint: str, actor: str, realm_id: str) -> bool:
        """Only an already authenticated SDK session on this exact Runtime may serve a local request."""
        from astrid.sdk.client import AstridClient
        from astrid.sdk.remote import RemoteAstridClient
        from astrid.sdk.workspace_client import WorkspaceClient

        if not isinstance(self.client, AstridClient) or not isinstance(self.client._remote, RemoteAstridClient):
            return False
        session = self.client._remote._transport
        if not isinstance(session, WorkspaceClient) or session.endpoint != endpoint or session.actor_id != actor:
            return False
        handshake = session._last_handshake
        return (isinstance(handshake, dict) and handshake.get("realm_id") == realm_id
                and handshake.get("actor_id") == actor)

    def verified_session(self, *, endpoint: str) -> tuple[dict[str, str], str] | None:
        """Return the validated live SDK identities, never a credential.

        A pre-authority workspace client cannot advertise a scoped editor.
        The local Runtime owner still verifies its own instance, boot and selection.
        """
        from astrid.sdk.client import AstridClient
        from astrid.sdk.remote import RemoteAstridClient
        from astrid.sdk.workspace_client import WorkspaceClient

        if not isinstance(self.client, AstridClient) or not isinstance(self.client._remote, RemoteAstridClient):
            return None
        workspace = self.client._remote._transport
        if not isinstance(workspace, WorkspaceClient) or not callable(getattr(workspace, "expected_authority", None)):
            return None
        authority = workspace.expected_authority()
        if not authority:
            return None
        try:
            handshake = self.client.session_identity()
        except ValueError:
            return None
        if not self.matches_session(endpoint=endpoint, actor=authority["actor_id"], realm_id=authority["realm_id"]):
            return None
        return dict(authority), handshake["session_id"]
