"""P90 TR-1 draft: consume live P35 grants, not approval command receipts.

No HTTP, credential storage, target I/O or generic app-state access here. The
eventual P35 client must authenticate the owner and enforce durable revocation
replay before serving status. This is a draft adapter contract, not its wire
schema. WS-9 must derive keys from admitted effective requirements, and WS-3
must digest the observations with the exact selected plan and recheck under its
target guard immediately before EACH new write. This module does not approve
a plan, validate a target, authorize paid/user-env effects or verify model bytes.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Literal, Mapping, Protocol
from urllib.parse import urlsplit

GrantState = Literal["absent", "approved", "revoked", "unavailable"]
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _canonical(value) -> bytes:
    # Matches Runtime canonical_json for the service grant ID.
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _source(value: str) -> str:
    # Preserve the admitted source spelling; never merge aliases or store
    # credentials/signed query strings as reusable grant subjects.
    if not isinstance(value, str) or not value or any(
        c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in value
    ):
        raise ValueError("grant requires an admitted credential-free HTTPS source")
    try:
        parts = urlsplit(value)
        valid = (parts.scheme == "https" and parts.hostname and parts.path
                 and parts.username is None and parts.password is None
                 and "?" not in value and "#" not in value)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("grant requires an admitted credential-free HTTPS source")
    return value


@dataclass(frozen=True)
class GrantKey:
    """Canonical reusable identity; constructing data never constitutes consent."""

    kind: Literal["pack", "model"]
    subject: str
    digest: str

    def __post_init__(self):
        if self.kind not in ("pack", "model"):
            raise ValueError("unsupported requirements grant kind")
        _source(self.subject)
        if not isinstance(self.digest, str) or not _SHA256.fullmatch(self.digest):
            raise ValueError("grant requires a canonical SHA-256 digest")

    @property
    def grant_id(self) -> str:
        # Same kind/subject/digest derivation as P35 _grant_identity. Actor
        # isolation is separate; identical grant IDs across owners are possible.
        return f"{self.kind}-{hashlib.sha256(_canonical([self.kind, self.subject, self.digest])).hexdigest()[:24]}"


def pack_grant_key(node: Mapping, *, placement_class: str) -> GrantKey:
    """Reuse the P56 approval identity of the effective, not requested, recipe."""
    from vibecomfy.node_approvals import approval_record

    record = approval_record(node, placement_class=placement_class)
    return GrantKey("pack", record["identity"]["repo"], record["approval_sha256"])


def model_grant_key(*, source: str, destination: str, sha256: str) -> GrantKey:
    """Project an admitted model source/relative destination/known hash.

    The caller still owns canonical model validation, size and loader policy.
    Unknown hashes, ambiguous paths and query-bearing sources cannot receive
    this reusable grant; a download receipt is not a grant.
    """
    _source(source)
    if (not isinstance(destination, str) or not destination
            or "\\" in destination or ":" in destination
            or any(ord(c) < 32 or ord(c) == 127 for c in destination)
            or any(part in ("", ".", "..") for part in destination.split("/"))):
        raise ValueError("grant requires a normalized relative model destination")
    if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
        raise ValueError("grant requires a known model SHA-256")
    digest = hashlib.sha256(
        b"astrid.model-grant.v1\0" + _canonical([source, destination, sha256])
    ).hexdigest()
    return GrantKey("model", source, digest)


@dataclass(frozen=True)
class CurrentGrantStatus:
    """Normalized live response, not the current Runtime wire payload.

    Actor and restore_reconciled must come from the authenticated P35 boundary,
    not authored workflow fields, a local preference, or a cached receipt.
    """

    actor_id: str
    grant_id: str
    state: Literal["absent", "approved", "revoked"]
    authorized: bool
    generation: int
    restore_reconciled: bool


class GrantReader(Protocol):
    def current_status(self, key: GrantKey) -> CurrentGrantStatus:
        """Read current owner-scoped status after the durable restore barrier.

        Never use approve/reapprove/list receipts or cached status to implement
        this call. Raise when authority or the restore barrier is unavailable.
        No owner is selected from the requested key.
        """
        ...


@dataclass(frozen=True)
class GrantObservation:
    actor_id: str
    key: GrantKey
    state: GrantState
    generation: int | None

    @property
    def grant_id(self) -> str:
        return self.key.grant_id

    @property
    def authorized(self) -> bool:
        return self.state == "approved"

    @property
    def blocks_new_writes(self) -> bool:
        # Exact revoked identity overrides old sidecars/tokens, even if a
        # separate exact-approval record exists. Absent is not an approval:
        # the caller must still check independent P56 consent/reviewed pins.
        return self.state in ("revoked", "unavailable")


@dataclass(frozen=True)
class PlanGrantAssessment:
    grant: GrantObservation
    target_ready: bool
    target_issues: tuple[str, ...]


class GrantRefused(ValueError):
    """No new write under the supplied plan's reusable grant observation."""


class GrantConsumer:
    def __init__(self, *, actor_id: str, reader: GrantReader):
        # Trusted authenticated invocation context, not a workflow parameter.
        if not isinstance(actor_id, str) or not actor_id.strip():
            raise ValueError("grant consumer requires an authenticated actor")
        self._actor_id = actor_id
        self._reader = reader

    def observe(self, key: GrantKey) -> GrantObservation:
        """Always read live status; malformed/failed/restore-pending reads close."""
        unavailable = GrantObservation(self._actor_id, key, "unavailable", None)
        try:
            status = self._reader.current_status(key)
            if (not isinstance(status, CurrentGrantStatus)
                    or status.actor_id != self._actor_id
                    or status.grant_id != key.grant_id
                    or status.restore_reconciled is not True
                    or status.state not in ("absent", "approved", "revoked")
                    or status.authorized is not (status.state == "approved")
                    or type(status.generation) is not int
                    or (status.generation != 0 if status.state == "absent"
                        else status.generation < 1)):
                return unavailable
            return GrantObservation(self._actor_id, key, status.state, status.generation)
        except Exception:
            # Do not expose service exceptions (which may contain credentials).
            # A read failure is not absence and cannot fall back to saved consent.
            return unavailable

    def assess_plan(self, key: GrantKey, *, target_ready: bool,
                    target_issues: tuple[str, ...]) -> PlanGrantAssessment:
        """Pass through the existing readiness result; trust cannot make it ready."""
        return PlanGrantAssessment(self.observe(key), target_ready, target_issues)

    def recheck_before_write(self, planned: GrantObservation,
                             current_key: GrantKey) -> GrantObservation:
        """Require the same live identity and generation immediately before I/O.

        Call for every new action, including independent consent paths; a
        returned absent observation is NOT authority to write. The caller must
        still establish exact independent approval and all WS-3 target gates.
        A new grant/regrant requires a fresh plan, not an update to this snapshot.
        """
        if (planned.actor_id != self._actor_id or planned.key != current_key):
            raise GrantRefused("grant actor or identity changed; create a new plan")
        current = self.observe(current_key)
        if current.blocks_new_writes or planned.blocks_new_writes:
            raise GrantRefused("grant revoked or unavailable; check current approval and create a new plan")
        if current != planned:
            raise GrantRefused("grant status or generation changed; create a new plan")
        return current

    def require_current_grant(self, planned: GrantObservation, current_key: GrantKey) -> None:
        """Reusable grant gate only; not a substitute for selected-target gates."""
        if not self.recheck_before_write(planned, current_key).authorized:
            raise GrantRefused("no reusable grant; obtain exact approval")
