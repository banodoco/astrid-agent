"""Retry durable timeline edits saved after a conflict."""
from __future__ import annotations

import copy
import hashlib
import json
import uuid
from pathlib import Path
from urllib.parse import quote

from astrid.core.receipts.canonical import canonical_json

from . import clash
from ._command_state import ABSENT, equal, present
from ._commit_patch import canonical_site
from ._doc_patch import value_at
from .sync import (_legacy_request_matches, _native_command, _part_identity, _release_preview, _response,
                   _retry_outbox_locks, _settle_pending, _settled_part, _uncertain_wire_failure)
from ._common import TimelineEditError
from .outbox import Outbox


def _pin(value):
    return {"revision_id": value["revision_id"], "publication_id": value["publication_id"]}


def _record_digest(record):
    # The lease binds every saved-record field except itself. Enrichment is
    # frozen while leased, so it cannot silently invalidate a returned preview.
    value = {key: value for key, value in record.items() if key != "retry_probe"}
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return hashlib.sha256(encoded).hexdigest()


class SavedRetryOutcomeUnknown(TimelineEditError):
    """The saved part is still owned by an unresolved retry."""

    outcome = "unknown"

    def __init__(self, cause=None):
        self.failure = {"code": getattr(cause, "code", "saved_retry_unknown"),
                        "message": str(cause) if cause is not None else "saved retry is unresolved",
                        "details": copy.deepcopy(getattr(cause, "details", {}))}
        super().__init__("Saved retry outcome is unknown or owned by another caller; "
                         "the original edit remains pending. Resolve its saved request first.")


def _lease_context(session, path, pending_id, caller=None):
    """Read both identities and the live owner record under ordered locks."""
    caller = session._state() if caller is None else caller
    same = Path(path).resolve() == session.outbox.path.resolve()
    owner = session.outbox if same else Outbox(Path(path))
    state = caller if same else owner.read()
    if not isinstance(state, dict):
        raise SavedRetryOutcomeUnknown()
    scope, caller_scope = state.get("scope"), caller.get("scope")
    if scope is not None or caller_scope is not None:
        if (not isinstance(scope, dict) or not isinstance(caller_scope, dict)
                or any(scope.get(key) != caller_scope.get(key)
                       for key in ("realm_id", "project_id", "timeline_id"))):
            raise SavedRetryOutcomeUnknown()
    record = state.get("pending_changes", {}).get(pending_id)
    if not isinstance(record, dict):
        raise SavedRetryOutcomeUnknown()
    return owner, state, record


def _checked_lease(session, path, state, record, *, token=None, phases=None, settlement=False):
    marker = record.get("retry_probe")
    if (not isinstance(marker, dict)
            or not isinstance(marker.get("token"), str) or not marker["token"]
            or marker.get("owner") != str(Path(path).resolve())
            or marker.get("caller") != str(session.outbox.path.resolve())
            or marker.get("identity") != session.identity
            or marker.get("owner_scope") != state.get("scope")
            or marker.get("part") != record.get("part", 0)
            or marker.get("part_identity") != _part_identity(record)
            or (not settlement and marker.get("record_digest") != _record_digest(record))
            or (token is not None and marker["token"] != token)
            or (phases is not None and marker.get("phase") not in phases)):
        raise SavedRetryOutcomeUnknown()
    return marker


def _new_lease(session, path, state, record, phase):
    return {"token": uuid.uuid4().hex, "phase": phase,
            "owner": str(Path(path).resolve()), "caller": str(session.outbox.path.resolve()),
            "identity": copy.deepcopy(session.identity), "owner_scope": copy.deepcopy(state.get("scope")),
            "part": record.get("part", 0), "part_identity": _part_identity(record),
            "record_digest": _record_digest(record)}


def _completed_result(record, marker):
    result = copy.deepcopy(marker.get("result"))
    if (not isinstance(result, dict)
            or marker.get("result_digest") != hashlib.sha256(canonical_json(result).encode()).hexdigest()):
        raise SavedRetryOutcomeUnknown()
    if marker.get("result_kind") == "retry_preview":
        part = _part(record)
        result["_retry_request"] = _request(record, part)
        result["data"]["commands"] = copy.deepcopy(part["commands"])
    return result


def _saved_lease(timeline, path, record, *, function=False):
    """Recover a completed result, or refuse an outstanding lease before work."""
    session = timeline.session
    with _retry_outbox_locks(session.outbox, path):
        owner, state, saved = _lease_context(session, path, record["id"])
        if "retry_probe" not in saved:
            return None
        marker = _checked_lease(session, path, state, saved)
        if marker.get("phase") == "completed":
            result = _completed_result(saved, marker)
            caller = state if owner is session.outbox else session._state()
            _recover_completed_preview(session, path, caller, saved, marker)
            return None if function else result
        caller = session._state()
        if marker.get("phase") == "commit" and any(
                isinstance(ack, dict) and ack.get("fence") == marker.get("fence")
                and ack.get("pending_id") == saved["id"]
                and Path(ack.get("pending_path") or session.outbox.path).resolve() == Path(path).resolve()
                and isinstance(ack.get("pending_ack"), dict)
                for ack in caller.get("acknowledged", {}).values()):
            return None  # _landed must verify and close the durable acknowledgement.
        flight = caller.get("flight")
        if (function and marker.get("phase") == "commit" and isinstance(flight, dict)
                and marker.get("fence") == flight.get("fence")
                and flight.get("pending_id") == saved["id"]):
            return None  # commit() must reconcile the exact durable flight first.
        raise SavedRetryOutcomeUnknown()


def _acquire_saved_lease(session, path, record, phase):
    with _retry_outbox_locks(session.outbox, path):
        owner, state, saved = _lease_context(session, path, record["id"])
        if saved.get("state") != "pending" or _record_digest(saved) != _record_digest(record):
            raise SavedRetryOutcomeUnknown()
        if "retry_probe" in saved:
            marker = _checked_lease(session, path, state, saved)
            if phase == "function" and marker.get("phase") == "commit":
                caller = session._state()
                flight = caller.get("flight")
                conflict = caller.get("conflict") or {}
                if (isinstance(flight, dict) and marker.get("fence") == flight.get("fence")
                        and flight.get("pending_id") == saved["id"]
                        and (conflict.get("details") or {}).get("outcome") == "moved"):
                    return copy.deepcopy(saved), marker["token"]
            if phase not in {"function", "commit"} or marker.get("phase") != "completed":
                raise SavedRetryOutcomeUnknown()
            _completed_result(saved, marker)
        marker = _new_lease(session, path, state, saved, phase)
        saved["retry_probe"] = marker
        owner.write(state)
        return copy.deepcopy(saved), marker["token"]


def _store_completed_lease(marker, result):
    # Persist only the result. The request and commands are reconstructed from
    # the bound saved part; no probe body or idempotency key is stored here.
    stored = copy.deepcopy(result)
    kind = "result"
    if "_retry_request" in stored:
        kind = "retry_preview"
        stored.pop("_retry_request")
        stored["data"].pop("commands", None)
    marker.update(phase="completed", result_kind=kind, result=stored,
                  result_digest=hashlib.sha256(canonical_json(stored).encode()).hexdigest())


def _complete_saved_lease(session, path, record, token, result, *, phases=("probe",)):
    with _retry_outbox_locks(session.outbox, path):
        owner, state, saved = _lease_context(session, path, record["id"])
        marker = _checked_lease(session, path, state, saved, token=token, phases=phases)
        _store_completed_lease(marker, result)
        owner.write(state)
    return result


def _complete_local_function_failure(session, path, record, token, message):
    """Complete only a proven local failure before a replacement flight exists.

    The caller invokes this at explicit validation boundaries, never from an
    exception handler. Keep the saved part and its exact owner binding; a
    later explicit retry may acquire a new token, or the owner may drop it.
    """
    with _retry_outbox_locks(session.outbox, path):
        owner, state, saved = _lease_context(session, path, record["id"])
        marker = _checked_lease(session, path, state, saved, token=token,
                               phases={"function", "commit"})
        # A previous evaluation may already have staged a durable request.
        # Even a definitive local failure of this evaluation cannot retire it.
        caller = state if owner is session.outbox else session._state()
        flight = caller.get("flight")
        if (marker["phase"] != "function" or "fence" in marker
                or (isinstance(flight, dict) and flight.get("pending_id") == saved["id"])
                or any(isinstance(ack, dict) and ack.get("pending_id") == saved["id"]
                       for ack in caller.get("acknowledged", {}).values())):
            return
        _store_completed_lease(marker, {
            "status": "refused", "pending_id": saved["id"],
            "data": {"code": "saved_function_local_failure", "message": message},
            "summary": f"{message}. The saved edit remains pending; retry the function or drop it.",
            "next": f'tl.retry({saved["id"]!r}, your_function)',
        })
        owner.write(state)


def _recover_completed_preview(session, path, caller, saved, marker):
    """Finish caller cleanup after the owner's completed result was durable first."""
    flight = caller.get("flight")
    if not isinstance(flight, dict) or flight.get("pending_id") != saved["id"]:
        return
    if (marker.get("phase") != "completed" or not marker.get("fence")
            or marker["fence"] != flight.get("fence")
            or Path(flight.get("pending_path") or session.outbox.path).resolve() != Path(path).resolve()
            or flight.get("pending_part") != saved.get("part", 0)
            or flight.get("pending_identity") != _part_identity(saved)):
        raise SavedRetryOutcomeUnknown()
    session._flight_body(caller, flight, None, True)
    _release_preview(caller, flight, refused=True)
    session.outbox.write(caller)


def _validate_saved_flight(session, path, state, saved, flight):
    """Legacy unmarked flights remain recoverable; a new lease cannot be bypassed."""
    if "retry_probe" in saved:
        marker = _checked_lease(session, path, state, saved, phases={"commit"})
        if (marker.get("fence") != flight.get("fence")
                or saved.get("id") != flight.get("pending_id")
                or saved.get("part", 0) != flight.get("pending_part")
                or _part_identity(saved) != flight.get("pending_identity")):
            raise SavedRetryOutcomeUnknown()


def _stage_saved_lease(session, path, caller, flight, *, token=None, new=False):
    """Validate and fence a staged flight while both owner and caller are locked."""
    owner, state, saved = _lease_context(session, path, flight["pending_id"], caller)
    if not new:
        if "retry_probe" not in saved and json.loads(flight["body"]).get("dry_run", False):
            # Adopt a pre-lease preview only for its exact still-pending part.
            # Legacy commit/refusal replay keeps its existing receipt guards.
            if (saved.get("state") != "pending" or saved.get("part", 0) != flight.get("pending_part")
                    or _part_identity(saved) != flight.get("pending_identity")):
                raise SavedRetryOutcomeUnknown()
            marker = _new_lease(session, path, state, saved, "commit")
            marker["fence"] = flight["fence"]
            saved["retry_probe"] = marker
            owner.write(state)
        _validate_saved_flight(session, path, state, saved, flight)
        return
    if (saved.get("state") != "pending" or saved.get("part", 0) != flight.get("pending_part")
            or _part_identity(saved) != flight.get("pending_identity")):
        raise SavedRetryOutcomeUnknown()
    if "retry_probe" in saved:
        marker = _checked_lease(session, path, state, saved, token=token)
        if marker.get("phase") == "completed":
            _completed_result(saved, marker)
        elif token is None or marker.get("phase") not in {"function", "commit"}:
            raise SavedRetryOutcomeUnknown()
    else:
        if token is not None:
            raise SavedRetryOutcomeUnknown()
        marker = _new_lease(session, path, state, saved, "commit")
        saved["retry_probe"] = marker
    marker.update(phase="commit", fence=flight["fence"])
    for field in ("result", "result_kind", "result_digest"):
        marker.pop(field, None)
    if owner is not session.outbox:
        owner.write(state)


def _recover_saved_winner(timeline, path, record):
    """Retire a legacy losing flight only against its exact durable winning part."""
    session = timeline.session
    with _retry_outbox_locks(session.outbox, path):
        caller = session._state()
        _, _, saved = _lease_context(session, path, record["id"], caller)
        flight = caller.get("flight")
        if (not isinstance(flight, dict) or flight.get("pending_id") != saved["id"]
                or not flight.get("pending_path")
                or Path(flight["pending_path"]).resolve() != Path(path).resolve()
                or not flight.get("pending_identity")):
            return None
        index = flight.get("pending_part")
        settled = _settled_part(saved, index, flight["pending_identity"])
        parts = saved.get("parts", [])
        if not settled or type(index) is not int or not 0 <= index < len(parts):
            return None
        receipt = settled.get("receipt")
        result = receipt.get("result") if isinstance(receipt, dict) else None
        if (not isinstance(result, dict) or result.get("status") not in {"accepted", "merged", "rebased"}
                or receipt.get("receipt_id") != settled.get("publication_id")
                or receipt.get("receipt_id") != settled.get("receipt_id")
                or receipt.get("project_id") != session.project_id
                or receipt.get("command_kind") != "timeline.commit"
                or not result.get("accepted_revision_id")):
            return None
        request = _request(saved, parts[index])
        expected = {key: copy.deepcopy(value) for key, value in request.items() if key != "imports"}
        expected.update(api_version=1, project_id=session.project_id, timeline_id=session.timeline_id,
                        dry_run=False, steps=request.get("steps", []),
                        group_id=request.get("group_id", saved["id"]))
        invocation = {"operation": "commitTimeline", "path": session.path,
                      "publisher": result.get("publisher"), "request": expected}
        if (not isinstance(result.get("publisher"), str) or not result["publisher"]
                or not receipt.get("idempotency_key")
                or receipt.get("request_hash") != hashlib.sha256(canonical_json(invocation).encode()).hexdigest()):
            return None
        try:
            if flight.get("path") != session.path or canonical_json(json.loads(flight["body"])) != canonical_json(expected):
                return None
            session._flight_body(caller, flight, None, False)
        except (KeyError, TypeError, ValueError):
            return None
        del caller["pending"][:flight["count"]]
        caller["flight"] = None
        caller["base"] = {"revision_id": result["accepted_revision_id"],
                          "publication_id": settled["publication_id"]}
        for field in ("conflict", "commit_options", "evaluation", "rationale", "group_id",
                      "media_input", "media_imports", "pending_close", "pending_close_path",
                      "pending_how", "pending_part", "pending_identity"):
            caller.pop(field, None)
        session.outbox.write(caller)
        return _part_result(saved, {"publication_id": settled["publication_id"], "receipt": receipt,
                                    "publisher": result.get("publisher"), "part": index}, already=True)


def _record(timeline, ref):
    if not isinstance(ref, str):
        ref = getattr(ref, "pending_id", None)
    if not isinstance(ref, str) or not ref:
        raise ValueError("retry requires a pending id or key")
    actors = "self" if getattr(timeline.session, "_explicit_outbox", False) else "all"
    found = [(path, record) for path, record in timeline._pending_records_with_paths(actors)
             if record.get("id") == ref or record.get("key") == ref]
    if not found:
        raise ValueError(f"no pending change with id or key {ref!r}")
    if len(found) > 1:
        raise ValueError(f"pending key {ref!r} is ambiguous; use a pending id")
    return found[0]


def _close(path, record, session, entry, how):
    publication = entry.get("publication_id")
    receipt = entry.get("receipt", {}).get("receipt_id") or publication
    actor = entry.get("publisher")
    base = _pin(entry)
    outbox = session.outbox if Path(path) == Path(session.outbox.path) else Outbox(Path(path))
    with _retry_outbox_locks(session.outbox, path):
        outbox, state, saved = _lease_context(session, path, record["id"])
        if "retry_probe" in saved:
            token = (record.get("retry_probe") or {}).get("token")
            if token is None:
                raise SavedRetryOutcomeUnknown()
            _checked_lease(session, path, state, saved, token=token,
                           phases={"probe", "commit", "completed"}, settlement=True)
        if "parts" not in record:
            try:
                if "parts" in saved or _request(saved, saved) != _request(record, record):
                    return copy.deepcopy(saved)
            except (KeyError, TypeError, ValueError):
                return copy.deepcopy(saved)
        if _settle_pending(saved, expected_part=record.get("part", 0), actor_id=actor,
                           publication_id=publication, receipt_id=receipt, how=how, base=base,
                           expected_identity=_part_identity(record), receipt=entry.get("receipt")):
            if saved.get("state") == "pending":
                saved["attempts"] = int(saved.get("attempts", 1))
            outbox.write(state)
        return copy.deepcopy(saved)


def _part_result(record, accepted_part=None, *, result=None, summary=None, already=False,
                 durable_status=False, include_receipt=True, sync_data_summary=False):
    """Format a landed part from its durable transition and accepted receipt."""
    record = copy.deepcopy(record)
    accepted_part = accepted_part or {}
    publication = accepted_part.get("publication_id")
    receipt = accepted_part.get("receipt")
    part_index = accepted_part.get("part", record.get("part", 0) - 1)
    actor = accepted_part.get("publisher")
    label = record.get("label") or "Timeline edit"
    suffix = f" (by {actor})" if actor else ""
    data = copy.deepcopy(result.get("data", {})) if isinstance(result, dict) else {}
    if publication is not None:
        data["publication_id"] = publication
    if include_receipt and isinstance(receipt, dict):
        data["receipt"] = copy.deepcopy(receipt)
    elif include_receipt and isinstance(receipt, str):
        data["receipt"] = {"receipt_id": receipt}

    if record.get("state") == "landed":
        status = ("landed" if durable_status or already or not isinstance(result, dict)
                  else result.get("status", "landed"))
        next_action = None
        if summary is None:
            if isinstance(result, dict) and result.get("summary"):
                summary = result["summary"]
            elif already:
                summary = (f'"{label}" already landed as {publication}{suffix}; '
                           f'{record["id"]} is closed. Nothing was sent.')
            else:
                summary = f'"{label}" landed as {publication}{suffix}; {record["id"]} is closed.'
    else:
        status = "part_landed"
        next_action = f'tl.retry({record["id"]!r})'
        if summary is None:
            if isinstance(result, dict) and result.get("status") == "part_landed":
                summary = result.get("summary")
            if summary is None:
                ordinal = f"Part {part_index + 1} of " if type(part_index) is int and part_index >= 0 else "Part of "
                summary = (f'{ordinal}"{label}" landed as {publication}{suffix}; '
                           f'{record["id"]} still has saved work.')
        data["part"] = record.get("part")

    formatted = result if isinstance(result, dict) else {}
    formatted.update(status=status, pending_id=record.get("id"), data=data,
                     summary=summary, next=next_action, record=record)
    if sync_data_summary and isinstance(formatted.get("data"), dict) and summary is not None:
        formatted["data"]["summary"] = summary
    return formatted


def format_cli_result(result):
    """Format a completed retry for the CLI from its durable transition."""
    record = result.get("record") if isinstance(result, dict) else None
    if not isinstance(record, dict):
        return result
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    return _part_result(record, {"publication_id": data.get("publication_id"),
                                 "receipt": data.get("receipt")},
                        result=result, durable_status=True)


def _legacy_flight_entry(session, record, flights, entries):
    """Confirm a legacy flight against one saved part and one history receipt."""
    if len(flights) != 1:
        return None
    matches = []
    for flight in flights:
        try:
            body = json.loads(flight["body"])
            if not isinstance(body, dict) or not flight["key"] or flight["path"] != session.path:
                continue
            part_matches = []
            if ("parts" not in record and flight.get("pending_part") in (None, 0)
                    and _legacy_request_matches(record, flight, session)):
                part_matches.append(0)
            for index, part in enumerate(record.get("parts", [])):
                request = _request(record, part)
                expected = {"api_version": 1, "project_id": session.project_id,
                            "timeline_id": session.timeline_id,
                            "base_revision_id": request["base_revision_id"],
                            "base_publication_id": request["base_publication_id"],
                            "commands": [_native_command(command) for command in request["commands"]],
                            "source": {"via": "python"}, "dry_run": False,
                            "label": request["label"], "steps": request.get("steps", []),
                            "merge": request["merge"],
                            "group_id": request.get("group_id", record["id"])}
                if "reads" in request:
                    expected["reads"] = request["reads"]
                if request.get("rationale") is not None:
                    expected["rationale"] = request["rationale"]
                if canonical_json(body) == canonical_json(expected):
                    part_matches.append(index)
            index = record.get("part", 0)
            if (flight.get("pending_part") not in (None, index)
                    or part_matches != [index]):
                continue
            invocation = {"operation": "commitTimeline", "path": flight["path"],
                          "publisher": session.identity["actor_id"], "request": body}
            digest = hashlib.sha256(canonical_json(invocation).encode()).hexdigest()
            found = [entry for entry in entries if isinstance(entry.get("receipt"), dict)
                     and entry["receipt"].get("idempotency_key") == flight["key"]]
            result = found[0]["receipt"].get("result") if len(found) == 1 else None
            if (len(found) == 1 and isinstance(result, dict)
                    and result.get("status") in {"accepted", "merged", "rebased"}
                    and result.get("publisher") == session.identity["actor_id"]
                    and result.get("accepted_revision_id") == found[0].get("revision_id")
                    and found[0].get("publisher") == session.identity["actor_id"]
                    and found[0]["receipt"].get("request_hash") == digest
                    and found[0]["receipt"].get("command_kind") == "timeline.commit"
                    and found[0]["receipt"].get("project_id") == session.project_id
                    and found[0]["receipt"].get("receipt_id") == found[0].get("publication_id")
                    and found[0].get("publication_id") and found[0].get("revision_id")):
                matches.append(found[0])
        except (KeyError, TypeError, ValueError):
            continue
    return matches[0] if len(matches) == 1 else None


def _landed(timeline, path, record):
    if "retry_probe" in record:
        with _retry_outbox_locks(timeline.session.outbox, path):
            _, state, saved = _lease_context(timeline.session, path, record["id"])
            _checked_lease(timeline.session, path, state, saved,
                           token=record["retry_probe"].get("token"),
                           phases={"probe", "commit", "completed"}, settlement=True)
    recovered = _recover_saved_winner(timeline, path, record)
    if recovered is not None:
        return recovered
    if record.get("state") == "landed":
        closed = record.get("closed_by") or {}
        receipts = record.get("receipts") or []
        return _part_result(record, {"publication_id": closed.get("publication_id"),
                                     "publisher": closed.get("actor_id"),
                                     "receipt": receipts[-1] if receipts else None}, already=True)
    # An acknowledged cross-actor flight identifies the exact owner and part;
    # its group may predate this pending record and is not a unique marker.
    with timeline.session.outbox.locked():
        state = timeline.session._state()
        flights = copy.deepcopy(list(state.get("acknowledged", {}).values()))
    for flight in flights:
        owner = flight.get("pending_path")
        entry = flight.get("pending_ack")
        if (flight.get("pending_id") == record["id"] and owner
                and Path(owner).resolve() == Path(path).resolve()
                and flight.get("pending_part") in (None, record.get("part", 0))
                and _part_identity(record) is not None
                and flight.get("pending_identity") == _part_identity(record)
                and isinstance(entry, dict) and entry.get("revision_id")
                and entry.get("publication_id") and entry.get("publisher") == timeline.session.identity["actor_id"]):
            closed = _close(path, record, timeline.session, entry, flight.get("pending_how", "retry"))
            publication = entry["publication_id"]
            if closed.get("state") == "pending" and closed.get("part", 0) == record.get("part", 0):
                return None
            return _part_result(closed, {"publication_id": publication,
                                         "receipt": entry.get("receipt"),
                                         "publisher": entry.get("publisher"),
                                         "part": record.get("part", 0)}, already=True)
    if "parts" not in record:
        try:
            base = _pin(record["base"])
        except (KeyError, TypeError, ValueError):
            return None
    else:
        base = _pin(record["parts"][0]["base"])
    try:
        _, entries = clash._history(timeline.session, base)
    except Exception:  # noqa: BLE001 - history is only a recovery confirmation path
        return None
    index = record.get("part", 0)
    entry = None
    legacy_flights = [flight for flight in flights
                      if flight.get("pending_id") == record["id"]
                      and flight.get("pending_path")
                      and Path(flight["pending_path"]).resolve() == Path(path).resolve()
                      and flight.get("pending_identity") is None]
    if legacy_flights:
        entry = _legacy_flight_entry(timeline.session, record, legacy_flights, entries)
        if entry is None:
            return None
    for flight in flights:
        if entry is not None:
            break
        owner = flight.get("pending_path")
        if (flight.get("pending_id") != record["id"] or not owner
                or Path(owner).resolve() != Path(path).resolve()
                or flight.get("pending_part") not in (None, index) or not flight.get("key")
                or flight.get("pending_identity") is None
                or flight["pending_identity"] != _part_identity(record)):
            continue
        matches = [item for item in entries
                   if item.get("publisher") == timeline.session.identity["actor_id"]
                   and isinstance(item.get("receipt"), dict)
                   and item["receipt"].get("idempotency_key") == flight["key"]]
        if len(matches) == 1:
            entry = matches[0]
            break
    if entry is None:
        if "parts" not in record:
            return None
        # A group identifies the saved record, not a subsequently refused request.
        if record.get("last_refusal_request") or record.get("versions"):
            return None
        matches = [item for item in entries if item.get("group_id") == record["id"]]
        if type(index) is not int or index < 0 or len(matches) <= index:
            return None
        entry = matches[index]
    publication = entry.get("publication_id")
    if publication is None:
        publication = entry.get("receipt", {}).get("receipt_id")
    closed = _close(path, record, timeline.session, entry, "retry")
    if closed.get("state") == "pending" and closed.get("part", 0) == index:
        return None
    return _part_result(closed, {"publication_id": publication,
                                 "receipt": entry.get("receipt"),
                                 "publisher": entry.get("publisher"), "part": index},
                        already=True)


def _part(record):
    parts = record.get("parts") or []
    index = record.get("part", 0)
    if type(index) is not int or index < 0 or index >= len(parts):
        raise ValueError("pending change has no retryable part")
    return parts[index]


def _refresh_function_base(timeline, record, path=None):
    """Move an exhausted function retry's empty outbox to a verified head."""
    session = timeline.session
    path = path or session.outbox.path
    _saved_lease(timeline, path, record, function=True)
    with _retry_outbox_locks(session.outbox, path):
        _, owner_state, saved = _lease_context(session, path, record["id"])
        if saved != record:
            raise SavedRetryOutcomeUnknown()
        state = copy.deepcopy(session._state())
        # A flight may have an unknown outcome. Let commit() reconcile it; never
        # replace it with a fresh evaluation. Likewise, don't move a queued tail.
        if state.get("flight") is not None or state.get("pending"):
            return False
        base = _pin(_part(record)["base"])
    head, _ = clash._history(session, base)
    with _retry_outbox_locks(session.outbox, path):
        _, current_owner, saved = _lease_context(session, path, record["id"])
        if saved != record or current_owner.get("scope") != owner_state.get("scope") or session._state() != state:
            raise SavedRetryOutcomeUnknown()
        state["base"] = _pin(head)
        state.pop("conflict", None)
        state.pop("evaluation", None)
        session.outbox.write(state)
    return True


def _request(record, part):
    options = copy.deepcopy(part.get("commit_options") or {})
    base = _pin(part["base"])
    request = {"base_revision_id": base["revision_id"],
               "base_publication_id": base["publication_id"],
               "commands": copy.deepcopy(part["commands"]),
               "label": options.pop("label", record.get("label") or "Timeline edit"),
               **options}
    request.setdefault("merge", "fields")
    if "reads" not in request and request.get("merge") != "atomic":
        request["reads"] = []
    if part.get("rationale") is not None:
        request["rationale"] = copy.deepcopy(part["rationale"])
    if part.get("group_id") is not None:
        request["group_id"] = copy.deepcopy(part["group_id"])
    request["imports"] = copy.deepcopy(part.get("imports", []))
    request["source"] = {"via": "python"}
    return request


def _probe(session, request):
    """Probe the saved request, preserving an intentionally omitted read set."""
    body = {key: copy.deepcopy(value) for key, value in request.items()
            if key not in {"base", "reads", "merge", "commands", "key", "origin", "imports"}}
    body.update(api_version=1, project_id=session.project_id, timeline_id=session.timeline_id,
                commands=copy.deepcopy(request["commands"]), merge=request["merge"], dry_run=True)
    if "reads" in request:
        body["reads"] = copy.deepcopy(request["reads"])
    body.setdefault("source", {"via": "python"})
    try:
        remote = getattr(session.client, "_remote", None)
        transport = getattr(remote, "_transport", None)
        generated = getattr(transport, "_generated", None)
        raw_request = getattr(generated, "_request", None)
        if callable(raw_request):
            # The generated CommitPreview DTO only admits accepted/merged
            # previews. A conflict preview is valid for retry and must reach
            # the re-derive branch instead of becoming invalid_response.
            path = (f"/v1/projects/{quote(session.project_id, safe='')}"
                    f"/timelines/{quote(session.timeline_id, safe='')}/commit")
            _, _, payload = raw_request(
                "POST", path,
                body=json.dumps(body, separators=(",", ":"), allow_nan=False).encode(),
                headers={"Content-Type": "application/json",
                         "Idempotency-Key": "clash-probe-" + uuid.uuid4().hex})
            data = generated._json(payload)["data"]
        else:
            data = _response(session.client.timelines.commit(
                session.project_id, session.timeline_id, body,
                idempotency_key="clash-probe-" + uuid.uuid4().hex))["data"]
    except Exception as exc:  # noqa: BLE001 - unattributable probes retain their lease
        details = getattr(exc, "details", None)
        if _uncertain_wire_failure(exc, body) is None and isinstance(details, dict) and details:
            if details.get("outcome") == "refused":
                # Keep the verified terminal error distinct from a successful JSON
                # preview, including its original diagnostic message and code.
                return ("refused", {"code": getattr(exc, "code", "conflict"),
                                    "message": str(getattr(exc, "message", exc)),
                                    "details": copy.deepcopy(details)})
            return exc.details
        raise SavedRetryOutcomeUnknown(exc) from exc
    if (not isinstance(data, dict)
            or (data.get("would_status", data.get("status")) in {"accepted", "merged"}
                and not isinstance(data.get("canonical_document"), dict))):
        raise SavedRetryOutcomeUnknown()
    return data


def _preview_diff(timeline, data, evaluated_head):
    """Diff the canonical preview document against its evaluated head."""
    document = data.get("canonical_document")
    if not isinstance(document, dict):
        raise ValueError("retry preview did not include canonical_document")
    from .commit import bundle_from_document
    from .emitter import _diff, _payload_for_emit, _root_pairs
    from .store import fetch_bundle

    before = fetch_bundle(timeline.session.project_id, timeline.session.timeline_id,
                          revision_id=evaluated_head["revision_id"],
                          publication_id=evaluated_head["publication_id"],
                          client=timeline.session.client)
    after = bundle_from_document(document)
    changes = []
    for ref, old, new in _root_pairs(before, after):
        _diff(_payload_for_emit(ref, old), _payload_for_emit(ref, new), ref, (), changes)
    if not changes:
        changes = [{"op": command["op"], "ref": command.get("select"),
                    "args": copy.deepcopy(command["args"])}
                   for command in data.get("commands", [])]
    return {"changes": changes}


def _summary_rederive(record, packet, session):
    label = record.get("label") or "Timeline edit"
    receipts = packet.get("receipts") or []
    receipt = next((item for item in receipts if item.get("touches_conflict")), None)
    conflicts = ((record.get("failure") or {}).get("details") or {}).get("conflicts", [])
    conflict = conflicts[0] if conflicts else {}
    try:
        site = clash.friendly_target(session, record, conflict)
    except Exception:  # noqa: BLE001 - keep a plain fallback when history is unavailable
        site = "the changed part"
    cause = "the timeline changed"
    if receipt:
        cause = f'"{receipt.get("label") or "Another edit"}"'
        publisher = clash.publisher_name(receipt.get("publisher"))
        if publisher:
            cause += f' ({publisher})'
        cause += f' changed {site}'
    return (f'"{label}" can no longer apply as reviewed: {cause}. '
            f'Run what produced the list again on the newest timeline, preview it, then commit it '
            f'with pending="{record["id"]}".')


def _already_applied(timeline, path, record, packet):
    """Close a reviewed edit when every Runtime conflict now has its desired value."""
    conflicts = ((record.get("failure") or {}).get("details") or {}).get("conflicts") or []
    changes = record.get("diff")
    if not conflicts or not isinstance(changes, list) or not changes:
        return None

    part = _part(record)
    base = _pin(part.get("base") or record.get("base"))
    try:
        head, entries = clash._history(timeline.session, base)
        base_closure, head_closure = clash._closures(timeline.session, base, head, entries)
    except Exception:  # noqa: BLE001 - same best-effort boundary as clash enrichment
        return None
    if head_closure is None:
        return None

    expected = {}
    for change in changes:
        if not isinstance(change, dict) or change.get("op") not in {"set", "remove"}:
            return None
        try:
            ref, site_path = canonical_site(base_closure, change["ref"], change.get("path", []))
            address = (ref, tuple(site_path))
            value = (present(change["value"]) if change["op"] == "set" else ABSENT)
        except Exception:  # noqa: BLE001 - malformed or stale enrichment must fall back safely
            return None
        expected[address] = value

    matching_receipts = [receipt for receipt in packet.get("receipts") or []
                         if receipt.get("touches_conflict") and receipt.get("publication_id")]
    if not matching_receipts:
        return None

    # Closing discards the whole part, so non-conflicting authored fields must
    # already be present too; checking conflicts alone could lose that work.
    for (ref, site_path), desired in expected.items():
        try:
            current = value_at(head_closure.images[ref]["payload"], ref, list(site_path))
        except Exception:  # noqa: BLE001 - unverifiable edits stay pending
            return None
        if not equal(desired, current):
            return None

    matched_fields = []
    for conflict in conflicts:
        try:
            ref, site_path = canonical_site(base_closure, conflict["ref"], conflict.get("path", []))
            site = (ref, tuple(site_path))
            desired = expected[site]
            current = value_at(head_closure.images[ref]["payload"], ref, site_path)
        except Exception:  # noqa: BLE001 - malformed or stale enrichment must fall back safely
            return None
        if not equal(desired, current):
            return None
        named = clash._target(conflict, base_closure)
        marker = " already has "
        matched_fields.append(named.partition(marker)[0] if marker in named else named)

    # The user-facing wording names the peer whose receipt is the verified
    # source of the already-applied value. Leave ambiguous multi-writer cases
    # on the ordinary re-derive path.
    receipt_ids = {receipt["publication_id"] for receipt in matching_receipts}
    actors = {receipt.get("publisher") for receipt in matching_receipts}
    if len(receipt_ids) != 1 or len(actors) != 1 or not next(iter(actors)):
        return None
    publication_id = next(iter(receipt_ids))
    entry = next((item for item in entries if item.get("publication_id") == publication_id), None)
    if entry is None:
        return None

    closed = _close(path, record, timeline.session, entry, "already_applied")
    if closed.get("state") != "landed":
        if closed.get("part", 0) == record.get("part", 0):
            return None
    return _part_result(
        closed, {"publication_id": publication_id, "receipt": entry.get("receipt"),
                 "publisher": entry.get("publisher"), "part": record.get("part", 0)},
        summary=(f"Nothing to do: {', '.join(matched_fields)} already has your value "
                 f"(set by {next(iter(actors))}); {record['id']} is closed."
                 if closed.get("state") == "landed" else
                 f'Part of "{record.get("label") or "Timeline edit"}" already landed; '
                 f'{record["id"]} still has saved work.'),
        already=True, include_receipt=closed.get("state") == "landed",
    )


def _refused(record, failure, data):
    from ._commit_wording import present_failure

    presentation = present_failure(failure)
    next_action = f'tl.pending_show({record["id"]!r})'
    return {"status": "refused", "pending_id": record["id"], "data": copy.deepcopy(data),
            "summary": (f'{presentation["headline"]}. {presentation["detail"]} '
                        'Inspect the saved edit and fix it or drop it.'),
            "next": next_action}


def retry(timeline, ref, fn=None, *, overwrite=False):
    """Retry a saved record, returning a reviewable preview or terminal state."""
    if fn is None and callable(getattr(ref, "retry_fn", None)):
        fn = ref.retry_fn
    path, record = _record(timeline, ref)
    if record.get("state") not in {"pending", "landed"}:
        return {"status": "refused", "pending_id": record.get("id"),
                "summary": f'Cannot retry a pending change in state {record.get("state")!r}.',
                "next": None}
    recovered = _saved_lease(timeline, path, record, function=fn is not None)
    if recovered is not None:
        return recovered
    landed = _landed(timeline, path, record)
    if landed is not None:
        return landed
    if overwrite and fn is None:
        raise ValueError("overwrite requires the original edit function")
    failure = record.get("failure") or {}
    details = failure.get("details") or {}
    from astrid.sdk.workspace_client import WorkspaceClientError
    terminal = isinstance(details, dict) and (
        ("outcome" not in details and details.get("status") in {"refused", "invalid"})
        or (details.get("outcome") == "refused"
            and _uncertain_wire_failure(WorkspaceClientError(
                0, failure.get("code", "conflict"), failure.get("message", "refused"), details), {}) is None))
    if terminal and (record.get("origin") != "function" or fn is None):
        result = _refused(record, failure, failure)
        if record.get("origin") == "function":
            result["summary"] += " The original edit function is needed to re-run this saved edit."
            result["next"] = f'tl.retry({record["id"]!r}, your_function)'
        return result
    captured_function_list = record.get("origin") == "function" and fn is None
    if fn is not None:
        refreshed = _refresh_function_base(timeline, record, path)
        options = {"_overwrite": True} if overwrite else {}
        result = timeline.commit(fn, label=record.get("label"), key=record.get("key"),
                                 pending=record["id"], **options)
        if isinstance(result, dict) and result.get("status") in {"accepted", "merged", "rebased"}:
            saved = next((item for record_path, item in timeline._pending_records_with_paths("all")
                          if item.get("id") == record["id"] and Path(record_path) == Path(path)), None)
            if saved is None:
                raise ValueError("saved retry record missing after function commit")
            if saved.get("state") == "pending" and saved.get("part", 0) > record.get("part", 0):
                receipt = result.get("receipt") if isinstance(result, dict) else None
                return _part_result(saved, {"publication_id": (receipt or {}).get("receipt_id"),
                                            "receipt": receipt, "part": record.get("part", 0)},
                                    result=result,
                                    summary=(f'Part of "{saved.get("label") or "Timeline edit"}" landed; '
                                             f'{record["id"]} still has saved work.'))
            if saved.get("state") != "landed":
                raise ValueError("function commit did not settle the saved retry part")
        receipt = result.get("receipt") if isinstance(result, dict) else None
        receipt_id = receipt.get("receipt_id") if isinstance(receipt, dict) else None
        if receipt_id and result.get("status") in {"accepted", "merged", "rebased"}:
            summary = None
            if refreshed or overwrite:
                label = record.get("label") or "Timeline edit"
                summary = (f'Committed "{label}" as {receipt_id} after re-running it on the '
                           f'newest timeline; {record["id"]} is closed.')
            if overwrite:
                result["status"] = "rebased"
                conflicts = ((record.get("failure") or {}).get("details") or {}).get("conflicts", [])
                sites = [f'{item.get("ref", "?")} (/{"/".join(map(str, item.get("path", [])))})'
                         for item in conflicts]
                summary = (f'Rebased "{label}" as {receipt_id}; overwrote '
                           f'{", ".join(sites) if sites else "the saved conflicting edits"}. '
                           f'{record["id"]} is closed.')
            saved = next((item for record_path, item in timeline._pending_records_with_paths("all")
                          if item.get("id") == record["id"] and Path(record_path) == Path(path)), None)
            if saved is not None:
                return _part_result(saved, {"publication_id": receipt_id, "receipt": receipt,
                                            "part": record.get("part", 0)},
                                    result=result, summary=summary, sync_data_summary=True)
        return result

    failure_details = ((record.get("failure") or {}).get("details") or {})
    if failure_details.get("status") == "conflict":
        packet = record.get("clash") or clash.explain(timeline.session, record)
        already_applied = _already_applied(timeline, path, record, packet)
        if already_applied is not None:
            return already_applied

    part = _part(record)
    request = _request(record, part)
    record, lease_token = _acquire_saved_lease(timeline.session, path, record, "probe")
    data = _probe(timeline.session, request)
    if isinstance(data, tuple) and len(data) == 2 and data[0] == "refused":
        failure = data[1]
        return _complete_saved_lease(timeline.session, path, record, lease_token,
                                     _refused(record, failure, failure["details"]))
    if not isinstance(data, dict):
        raise SavedRetryOutcomeUnknown()
    details = data.get("details", data) if isinstance(data, dict) else {}
    if not isinstance(details, dict):
        raise SavedRetryOutcomeUnknown()
    status = data.get("would_status", data.get("status", details.get("status")))
    if status in {"accepted", "merged"}:
        head = data.get("evaluated_head")
        if (not isinstance(head, dict)
                or not all(isinstance(head.get(key), str) and head[key]
                           for key in ("revision_id", "publication_id"))):
            raise SavedRetryOutcomeUnknown()
        head = _pin(head)
        token_data = json.dumps([record["id"], record.get("attempts", 1), head],
                                sort_keys=True, separators=(",", ":")).encode()
        token = hashlib.sha256(token_data).hexdigest()
        label = record.get("label") or "Timeline edit"
        result = {"status": "preview", "pending_id": record["id"],
                  "data": {"commands": copy.deepcopy(part["commands"]),
                           "diff": _preview_diff(timeline, data, head), "head": head,
                           "retry": {"pending_id": record["id"], "token": token}},
                  "summary": f'"{label}" still applies to the newest timeline. Show this diff to '
                             "whoever approves it, then commit.",
                  "next": "tl.commit(r)",
                  "_retry_request": request, "_retry_path": str(path), "_retry_token": token,
                  "_retry_record_rev": record.get("rev"), "_retry_attempts": record.get("attempts", 1),
                  "_retry_record_digest": _record_digest(record)}
        if captured_function_list:
            result["data"]["captured_list_requires_approval"] = True
            result["summary"] = (
                f'"{label}" is available as its saved captured command list. Review this diff '
                "and explicitly commit the preview to approve it; the edit function was not rerun."
            )
        return _complete_saved_lease(timeline.session, path, record, lease_token, result)
    if status == "conflict":
        packet = clash.explain(timeline.session, record)
        already_applied = _already_applied(timeline, path, record, packet)
        if already_applied is not None:
            return already_applied
        result = {"status": "re_derive", "pending_id": record["id"],
                  "data": {"conflicts": copy.deepcopy(details.get("conflicts", [])),
                           "receipts": copy.deepcopy(packet.get("receipts"))},
                  "summary": _summary_rederive(record, packet, timeline.session),
                  "next": (f'# make_edit is your function; re-run it on the newest timeline and review the preview.\n'
                         f'preview = tl.commit(make_edit, label={record.get("label")!r}, dry_run=True)\n'
                         f'tl.commit(preview["data"]["commands"], label={record.get("label")!r},\n'
                         f'          idempotency_key={record.get("key")!r}, pending={record["id"]!r})')}
        if captured_function_list:
            result["data"]["captured_list_requires_approval"] = True
            result["summary"] += (
                " The saved function edit is only available as captured commands, so they were "
                "not replayed; re-run the original function on the newest timeline and review "
                "the result."
            )
            result["next"] = (
                f'# The saved function edit is only a captured command list. It conflicts with '
                f'the current timeline and was not submitted. If available, re-run the original '
                f'function on the newest timeline.\n'
                f'tl.retry({record["id"]!r}, your_function)'
            )
        return _complete_saved_lease(timeline.session, path, record, lease_token, result)
    if status not in {"refused", "invalid"}:
        raise SavedRetryOutcomeUnknown()
    failure = {"message": data.get("message") or details.get("message"), "details": details}
    return _complete_saved_lease(timeline.session, path, record, lease_token,
                                 _refused(record, failure, data))


def commit_preview(timeline, result):
    """Durably send the exact base-B request represented by a retry preview."""
    if not isinstance(result, dict) or result.get("status") != "preview" or "_retry_request" not in result:
        raise ValueError("commit_preview requires a retry preview returned by retry()")
    request = copy.deepcopy(result["_retry_request"])
    pending_id = result["pending_id"]
    path = result["_retry_path"]
    token = result.get("data", {}).get("retry", {}).get("token")
    if token != result.get("_retry_token"):
        raise ValueError("retry preview token is stale or invalid")
    current = next((record for record_path, record in timeline._pending_records_with_paths("all")
                    if record.get("id") == pending_id and str(record_path) == path), None)
    if current is not None:
        landed = _landed(timeline, Path(path), current)
        if landed is not None:
            return landed
    if (current is None or current.get("state") != "pending"
            or current.get("rev") != result.get("_retry_record_rev")
            or current.get("attempts", 1) != result.get("_retry_attempts")
            or _record_digest(current) != result.get("_retry_record_digest")):
        raise ValueError("pending change changed after this retry preview; preview it again")
    check = json.dumps([pending_id, result["_retry_attempts"], result["data"]["head"]],
                       sort_keys=True, separators=(",", ":")).encode()
    if hashlib.sha256(check).hexdigest() != token:
        raise ValueError("retry preview token is stale or invalid")
    with timeline.session.outbox.locked():
        expected = timeline.session._state()
    part = _part(current)
    expected_request = _request(current, part)
    if request != expected_request:
        raise ValueError("retry preview request no longer matches its saved part; preview it again")
    lease_token = None
    with _retry_outbox_locks(timeline.session.outbox, path):
        _, state, saved = _lease_context(timeline.session, path, pending_id)
        if "retry_probe" in saved:
            marker = _checked_lease(timeline.session, path, state, saved, phases={"completed"})
            if _completed_result(saved, marker) != result:
                raise ValueError("retry preview differs from its completed result")
            lease_token = marker["token"]
    options = {key: copy.deepcopy(request[key]) for key in ("merge", "reads") if key in request}
    group_id = request.get("group_id", current["id"])
    try:
        submitted = timeline.session.submit(
            request["commands"], label=request["label"], steps=request.get("steps", []),
            merge=options.get("merge", "fields"), reads=options.get("reads"),
            idempotency_key=str(uuid.uuid4()),
            logical_key=current["key"], group_id=group_id,
            rationale=copy.deepcopy(request.get("rationale")),
            imports=copy.deepcopy(part.get("imports", [])),
            expected_state=expected, base={"revision_id": request["base_revision_id"],
                                            "publication_id": request["base_publication_id"]},
            pending_id=pending_id, pending_path=path, pending_part=current.get("part", 0), pending_how="retry",
            pending_identity=_part_identity(current),
            **({"_retry_lease": lease_token} if lease_token is not None else {}))
        accepted = timeline._accepted(submitted)
        saved = next((record for record_path, record in timeline._pending_records_with_paths("all")
                      if record.get("id") == pending_id and str(record_path) == path), None)
        if (saved is not None and saved.get("state") == "pending"
                and saved.get("part", 0) > current.get("part", 0)):
            receipt = accepted.get("receipt") if isinstance(accepted, dict) else None
            return _part_result(saved, {"publication_id": (receipt or {}).get("receipt_id"),
                                        "receipt": receipt, "part": current.get("part", 0)},
                                result=accepted,
                                summary=(f'Part of "{saved.get("label") or "Timeline edit"}" landed; '
                                         f'{pending_id} still has saved work.'))
        if saved is not None and saved.get("state") == "landed":
            receipt = accepted.get("receipt") if isinstance(accepted, dict) else None
            return _part_result(saved, {"publication_id": (receipt or {}).get("receipt_id"),
                                        "receipt": receipt, "part": current.get("part", 0)},
                                result=accepted)
        return accepted
    except Exception as exc:
        # Re-read the owner: another actor may have closed it while this request ran.
        if getattr(exc, "failure", {}).get("details", {}).get("status") not in {"conflict", "refused", "invalid"}:
            raise
        latest = next((record for record_path, record in timeline._pending_records_with_paths("all")
                       if record.get("id") == pending_id and str(record_path) == path), current)
        settled = _settled_part(latest, current.get("part", 0), _part_identity(current))
        if settled and latest.get("state") == "pending":
            return _part_result(
                latest, {"publication_id": settled["publication_id"],
                         "receipt": settled.get("receipt") or {"receipt_id": settled["receipt_id"]},
                         "part": current.get("part", 0)},
                summary=(f'Part of "{latest.get("label") or "Timeline edit"}" landed; '
                         f'{pending_id} still has saved work.'),
            )
        landed = _landed(timeline, Path(path), latest)
        if landed is not None:
            return landed
        raise
