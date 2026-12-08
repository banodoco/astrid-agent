"""PC-1: record the Agent commit corpus against the lock-pinned Runtime fixture.

    python -m tests.timeline.commit_parity_corpus --fixture /tmp/fixture.json
    python -m tests.timeline.commit_parity_corpus --compare /tmp/fixture.json /tmp/peer.json

The fixture command uses the same pytest realm, guards and cases as focused proof.
This is source-fixture evidence, not an installed-pair or loaded-module identity
attestation. Comparisons are deliberately exact (including request serialization,
pins, ordinals and numeric representations); no IDs, paths, or timestamps are
silently discarded. Q5 owns the installed adapter and matching/correlating its
inputs and identities before comparing.

R1.4 keeps the original twelve observations and reconciles the R17-0 minimum
in SOURCE_FAMILIES / SOURCE_DISPOSITIONS below. ``unresolved`` always means an
acknowledgement lost AFTER acceptance. ``unavailable`` is a separate Runtime
failure before acceptance; both leave the SDK outcome unknown. Legacy reply
fixtures are explicitly identified on the recorded call, never attributed to
the current Runtime. This does not implement the deferred R1.5/Q5 validator.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
OUTPUT_ENV = "ASTRID_PC1_FIXTURE_OUTPUT"
ROW_IDS = (
    "add-only", "moved", "refused", "mixed", "trim-zero", "undo-zero",
    "redo-zero", "trim-nonzero", "undo-nonzero", "redo-nonzero",
    "unresolved", "replay",
)
LEGACY_REPLY_IDS = (
    "legacy-head-busy", "legacy-untyped-409", "legacy-no-outcome",
    "legacy-refused-no-outcome", "old-runtime-401",
)
ROW_IDS += (
    "unavailable", "unavailable-retry",
    *(name for case in LEGACY_REPLY_IDS for name in (case, case + "-retry")),
    "raw-pin-tamper", "selected-pin-tamper", "unused-explicit", "explicit-only",
    "trim-before-audio-zero", "undo-before-audio-zero", "redo-before-audio-zero",
    "trim-before-audio-nonzero", "undo-before-audio-nonzero", "redo-before-audio-nonzero",
    "writer-a-unresolved", "writer-b", "writer-a-replay",
    "stale-base", "stale-winner", "stale-disjoint", "stale-overlap",
    "auth-refusal", "auth-restored",
)
# This is the source-corpus reconciliation, not an installed qualification claim.
# Every executed family points to observations in the common comparison file.
SOURCE_FAMILIES = {
    "fresh-add-and-duplicate-reuse": ("add-only",),
    "free-edit-between-adds": ("mixed",),
    "native-explicit-admission-combinations": ("add-only", "mixed", "explicit-only"),
    "trim-both-orderings-zero-nonzero": (
        "trim-zero", "trim-nonzero", "trim-before-audio-zero", "trim-before-audio-nonzero"),
    "all-four-wire-outcomes": ("add-only", "moved", "refused", "unavailable"),
    "older-no-outcome-replies": LEGACY_REPLY_IDS,
    "raw-and-selected-pin-tampering": ("raw-pin-tamper", "selected-pin-tamper"),
    "unused-explicit-evidence": ("unused-explicit",),
    "two-same-actor-writers": ("writer-a-unresolved", "writer-b", "writer-a-replay"),
    "stale-disjoint-versus-overlap": ("stale-winner", "stale-disjoint", "stale-overlap"),
    "empty-stage-exact-inverse": ("trim-zero", "undo-zero", "trim-nonzero", "undo-nonzero"),
    "restart-and-exact-replay": ("unresolved", "replay", "unavailable-retry", "writer-a-replay"),
    "auth-refusal-no-writes": ("auth-refusal",),
}
SOURCE_DISPOSITIONS = {
    "unrelated-legacy-edit": {
        "owner": "core-orchestrator (Plan 121, CC-3 source fixture)",
        "remaining": "Add a real historical incomplete-registry seed and its unchanged-versus-touched "
                     "controls to this corpus. The fresh registered-provider realm cannot author that "
                     "invalid legacy seed through today's guarded commit route.",
        "evidence": "tests/timeline/test_registry_association_preexisting.py; its detached boundary "
                    "controls remain separate evidence, not common-corpus observations.",
    },
    "oversized-dry-run-1246": {
        "owner": "core-orchestrator (Plan 121 source reproduction; Plan 124 Q5 installed follow-through)",
        "remaining": "R17-0 makes #1246 conditional on reproduction. No captured oversized request "
                     "or source reproduction is supplied by PC-1; recover the incident input and "
                     "size boundary before adding an exact dry-run/no-write row. Not reproduced here.",
        "evidence": "astrid-dev plans/121-timeline-commit-contract/evidence/r17-0-source-inventory.md, PC-1",
    },
    "detached-abi-control": {
        "owner": "core-orchestrator (Plan 121 provider controls)",
        "remaining": "The separate DetachedRealm ABI control is not a real Runtime observation. "
                     "Keep its source selector as a separate control; a separately labelled adapter "
                     "would be required to include it without misrepresenting the real fixture.",
        "evidence": "tests/sdk/test_timeline_commit_provider.py::test_stale_disjoint_rebases_and_same_clip_conflicts",
    },
}
IDENTITY_KEYS = {"agent_commit", "runtime_commit", "runtime_lock_sha256", "producer_version"}
ROW_KEYS = {"id", "outcome", "before", "after", "requests"}
STATE_KEYS = {"head", "history", "document", "catalog", "catalog_pins", "outbox"}


class CorpusMismatch(ValueError):
    """A missing, invalid or unequal piece of parity evidence."""


def canonical(value):
    # Do not let Python's numeric equality conflate 0 and 0.0 (or True and 1).
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise CorpusMismatch(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def read_corpus(path):
    return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_unique_pairs)


def validate(corpus):
    if not isinstance(corpus, dict) or set(corpus) != {"schema", "mode", "identity", "rows"}:
        raise CorpusMismatch("invalid corpus envelope")
    if type(corpus["schema"]) is not int or corpus["schema"] != 1:
        raise CorpusMismatch("unsupported corpus schema")
    if corpus["mode"] not in ("fixture", "installed"):
        raise CorpusMismatch("unknown corpus mode")
    identity = corpus["identity"]
    if (not isinstance(identity, dict) or set(identity) != IDENTITY_KEYS
            or not all(isinstance(v, str) and v for v in identity.values())):
        raise CorpusMismatch("incomplete source identity")
    rows = corpus["rows"]
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise CorpusMismatch("invalid corpus rows")
    ids = [row.get("id") for row in rows]
    if ids != list(ROW_IDS):
        raise CorpusMismatch(f"missing, duplicate, extra or reordered rows: {ids!r}")
    for row in rows:
        if set(row) != ROW_KEYS or not row["requests"] or not isinstance(row["requests"], list):
            raise CorpusMismatch(f"incomplete row: {row['id']}")
        for side in ("before", "after"):
            if not isinstance(row[side], dict) or set(row[side]) != STATE_KEYS:
                raise CorpusMismatch(f"incomplete {side} state: {row['id']}")


def compare(expected, actual):
    """Reject incomplete evidence even if both files omit the same row."""
    validate(expected)
    validate(actual)
    if canonical(expected["identity"]) != canonical(actual["identity"]):
        raise CorpusMismatch("source identity mismatch")
    for left, right in zip(expected["rows"], actual["rows"]):
        for field in sorted(ROW_KEYS - {"id"}):
            if canonical(left[field]) != canonical(right[field]):
                raise CorpusMismatch(f"row {left['id']}: {field} mismatch")


def _git_head(path):
    return subprocess.check_output(
        ["git", "-C", str(path), "rev-parse", "HEAD"], text=True
    ).strip()


def fixture_identity(service):
    """Check the fixture's checkout against its lock, not the installed route."""
    import inspect

    from tests.helpers.runtime import locate_runtime

    lock_bytes = (ROOT / "runtime.lock.json").read_bytes()
    lock = json.loads(lock_bytes)
    checkout = locate_runtime()
    assert checkout is not None, "PC-1 requires the lock-pinned Runtime checkout"
    runtime_head = _git_head(checkout)
    assert runtime_head == lock["source_commit"]
    # Hosted setup installs from the pinned archive; the module may therefore
    # live in site-packages rather than in the checkout. Check source bytes.
    assert Path(inspect.getfile(type(service))).read_bytes() == (
        checkout / "runtime_protocol/service.py").read_bytes()
    return {
        "agent_commit": _git_head(ROOT),
        "runtime_commit": runtime_head,
        "runtime_lock_sha256": hashlib.sha256(lock_bytes).hexdigest(),
        "producer_version": lock["producer_version"],
    }


class RecordingWriter:
    """Observe Runtime calls; explicitly label legacy replies and lost ACK faults."""

    def __init__(self, writer, service):
        self.writer = writer
        self.service = service
        self.calls = []
        self.lose_ack = False
        self.reply_case = None
        self.wire_errors = False
        self.outbox = None

    def __getattr__(self, name):
        return getattr(self.writer, name)

    def commit_timeline(self, project, timeline, body, **kwargs):
        from astrid.sdk.timeline.outbox import request_bytes
        from runtime_protocol.errors import RuntimeErrorBase
        from runtime_protocol.server import RuntimeHandler

        class ErrorCapture(RuntimeHandler):
            def _send(self, status, payload=None, **kw):
                self.reply = {"http_status": status, "error": kw.get("error")}

            def _request_id(self):
                return "pc1-fixture"

        call = {
            "request": request_bytes(body).decode(),
            "idempotency_key": kwargs["idempotency_key"],
        }
        if self.outbox is not None:
            call["outbox_at_send"] = copy.deepcopy(self.outbox.read())
        self.calls.append(call)
        if self.reply_case is not None:
            from astrid.sdk.workspace_client import WorkspaceClientError

            case = self.reply_case
            call["fixture"] = {"path": "tests/fixtures/runtime-responses/commit_outcomes.json",
                               "id": case["id"]}
            call["response"] = {"http_status": case["http_status"], "error": {
                "code": case["code"], "message": case["message"],
                "details": copy.deepcopy(case["details"]),
            }}
            call["delivery"] = "fixture-error-before-runtime"
            raise WorkspaceClientError(case["http_status"], case["code"], case["message"],
                                       copy.deepcopy(case["details"]))
        try:
            response = self.writer.commit_timeline(project, timeline, body, **kwargs)
        except RuntimeErrorBase as exc:
            handler = object.__new__(ErrorCapture)
            handler.server = SimpleNamespace(runtime=self.service)
            handler.command = "POST"
            handler.path = f"/v1/projects/{project}/timelines/{timeline}/commit"
            handler._error(exc)
            call["response"] = copy.deepcopy(handler.reply)
            call["delivery"] = "error"
            if self.wire_errors:
                from astrid.sdk.workspace_client import WorkspaceClientError

                error = handler.reply["error"]
                raise WorkspaceClientError(handler.reply["http_status"], error["code"],
                                           error["message"], error.get("details", {})) from exc
            raise
        call["response"] = copy.deepcopy(response)
        if self.lose_ack:
            self.lose_ack = False
            call["delivery"] = "lost"
            raise ConnectionError("PC-1 lost acknowledgement after Runtime acceptance")
        call["delivery"] = "reply"
        return response


def capture_fixture(realm, tmp_path):
    """Execute actual SDK commits, authoring, inverse and replay on one fresh realm."""
    import pytest

    from astrid.sdk.authoring_media import _metadata
    from astrid.sdk.timeline.authoring_commit import authoring_commit_request
    from astrid.sdk.timeline.sync import CommitOutcomeUnknown
    from runtime_protocol.errors import RuntimeErrorBase
    from tests.timeline.test_audio_import_runtime import session_for, wav
    from tests.timeline.test_function_media_replay import opened

    service, raw_writer, candidate = realm
    identity = fixture_identity(service)
    writer = RecordingWriter(raw_writer, service)
    project = candidate["project_id"]
    store = service._timeline_commits()[0]
    rows = []

    video = tmp_path / "picture.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=red:s=16x16:d=1", "-c:v", "libx264", str(video)], check=True)
    audio = wav(tmp_path / "voice.wav")
    imported = {}
    for source in (video, audio):
        metadata = _metadata(source)
        imported[source.name] = service.import_media(
            project, source.read_bytes(), original_name=source.name,
            actor_id="author", idempotency_key=source.name,
            **{key: metadata[key] for key in ("media_type", "duration_seconds", "width", "height")
               if key in metadata},
        )["data"]

    def fresh(name):
        service.create_timeline(project, name, idempotency_key="create-" + name)
        return session_for(service, writer, {**candidate, "timeline_id": name},
                           tmp_path / (name + ".json"))

    def snapshot(session):
        timeline = session.timeline_id
        history = writer.list_timeline_commits(project, timeline, limit=100)
        assert not history.get("next_cursor"), "corpus unexpectedly exceeds history page"
        head = history["head"]
        document = store.revision_closure(project, timeline, head["revision_id"])
        catalog = service.list_generations(project)
        assert not catalog.get("next_cursor"), "corpus unexpectedly exceeds catalog page"
        assets = document["parent_revision"]["payload"].get("registry", {}).get("assets", {})
        pins = {}
        for asset_id, asset in assets.items():
            pins[asset_id] = writer.get_project_media_selection(project, {
                "asset": asset_id, "generation_id": asset["generationId"],
                "variant_id": asset["variantId"],
            })
        return copy.deepcopy({
            "head": head, "history": history, "document": document,
            "catalog": catalog, "catalog_pins": pins, "outbox": session.outbox.read(),
        })

    def record(name, session, action, expected="accepted"):
        before = snapshot(session)
        index = len(writer.calls)
        result = None
        if expected in ("moved", "refused"):
            with pytest.raises(RuntimeErrorBase):
                action()
        elif expected == "unknown":
            with pytest.raises(CommitOutcomeUnknown):
                action()
        else:
            result = action()
            assert result["data"]["status"] == "accepted"
            assert result["receipt"]["receipt_id"]
        calls = copy.deepcopy(writer.calls[index:])
        assert calls, name
        after = snapshot(session)
        if expected in ("moved", "refused"):
            assert calls[-1]["response"]["error"]["details"]["outcome"] == expected
            assert after["head"] == before["head"]
            assert canonical(after["history"]) == canonical(before["history"])
            assert canonical(after["document"]) == canonical(before["document"])
        elif expected == "unknown":
            assert calls[-1]["delivery"] == "lost"
            flight = after["outbox"]["flight"]
            assert flight["body"] == calls[-1]["request"]
            assert flight["key"] == calls[-1]["idempotency_key"]
            assert flight["fence"]
            assert not after["outbox"].get("pending_changes")
            assert len(after["history"]["items"]) == len(before["history"]["items"]) + 1
        else:
            assert after["outbox"]["flight"] is None
            assert not after["outbox"].get("pending_changes")
            assert canonical(after["document"]) == canonical(result["data"]["canonical_document"])
            entry = store.history_entry(project, session.timeline_id, result["receipt"]["receipt_id"])
            records = entry["records"]
            commands, steps = records["commands"], records["steps"]
            assert [r["ordinal"] for r in commands] == list(range(len(commands)))
            assert [i for step in steps for i in step["command_ordinals"]] == list(range(len(commands)))
            assert after["head"]["publication_id"] == result["receipt"]["receipt_id"]
            count = 0 if name == "replay" else 1
            assert len(after["history"]["items"]) == len(before["history"]["items"]) + count
        rows.append({"id": name, "outcome": expected, "before": before,
                     "after": after, "requests": calls})
        return result

    # A clean timeline, literal preimported adds, and genuine stale/key refusals.
    session = session_for(service, writer, candidate, tmp_path / "add-only.json")
    stale_candidate = copy.deepcopy(candidate)
    stale_candidate["parent"]["config"]["authoring_note"] = "stale writer"
    stale = authoring_commit_request(stale_candidate, writer)

    def add_only(t):
        t.add(video, at=0, track="V1", id="video")
        t.add(audio, at=0, track="A1", id="audio")
        t.add(video, at=2, track="V1", id="video-again")

    added = record("add-only", session, lambda: opened(session).commit(add_only, key="add-only"))
    parent = added["data"]["canonical_document"]["parent_revision"]["payload"]
    assert [clip["id"] for clip in parent["clips"]] == ["video", "audio", "video-again"]
    assert parent["clips"][0]["asset"] == parent["clips"][2]["asset"]
    assert not added.get("imports")
    assert not any(c["op"] == "media.admit" for c in json.loads(
        rows[-1]["requests"][-1]["request"])["commands"])
    submitted = json.loads(rows[-1]["requests"][-1]["request"])
    submitted_key = rows[-1]["requests"][-1]["idempotency_key"]
    record("moved", session, lambda: writer.commit_timeline(
        project, session.timeline_id, stale, idempotency_key="stale"), "moved")
    record("refused", session, lambda: writer.commit_timeline(
        project, session.timeline_id, {**submitted, "label": "changed request"},
        idempotency_key=submitted_key), "refused")

    session = fresh("mixed")

    def mixed(t):
        t.add(video, at=0, track="V1", id="video")
        t.bundle["parent"]["config"]["authoring_note"] = "Between adds"
        t.add(audio, at=0, track="A1", id="audio")
        t.add(video, at=2, track="V1", id="video-again")

    mixed_result = record("mixed", session, lambda: opened(session).commit(mixed, key="mixed"))
    assert mixed_result["data"]["canonical_document"]["parent_revision"]["payload"]["config"][
        "authoring_note"] == "Between adds"
    assert any(c["op"] == "media.admit" for c in json.loads(
        rows[-1]["requests"][-1]["request"])["commands"])

    # Preserve the zero/nonzero forward, exact inverse and redo images.
    for name, start, end in (("zero", 0, 0.5), ("nonzero", 0.25, 0.75)):
        session = fresh("trim-" + name)
        initial = snapshot(session)

        def trim(t):
            t.add(video, at=0, track="V1", id="video")
            t.add(audio, at=0, track="A1", id="audio")
            t.add(video, at=2, track="V1", id="video-again").trim(start, end)

        result = record("trim-" + name, session,
                        lambda: opened(session).commit(trim, key="trim-" + name))
        published = result["data"]["canonical_document"]
        clip = next(c for c in published["parent_revision"]["payload"]["clips"]
                    if c["id"] == "video-again")
        assert (clip["from"], clip["to"], clip["hold"]) == (start, end, end - start)
        undone = record("undo-" + name, session, lambda: opened(session).undo(
            publications=[result["receipt"]["receipt_id"]], idempotency_key="undo-" + name))
        assert canonical(undone["data"]["canonical_document"]) == canonical(initial["document"])
        redone = record("redo-" + name, session, lambda: opened(session).undo(
            publications=[undone["receipt"]["receipt_id"]], idempotency_key="redo-" + name))
        assert canonical(redone["data"]["canonical_document"]) == canonical(published)
        assert canonical(snapshot(session)["catalog"]) == canonical(initial["catalog"])

    # Commit, lose the reply, then reopen the same durable outbox. The callback
    # must not be evaluated again and the actual outgoing bytes/key must match.
    session = fresh("lost")
    writer.lose_ack = True
    evaluations = []

    def lost(t):
        evaluations.append(t.head)
        t.add(audio, at=0, track="A1", id="audio")

    record("unresolved", session, lambda: opened(session).commit(lost, key="lost"), "unknown")
    first = rows[-1]["requests"][-1]
    session = session_for(service, writer, {**candidate, "timeline_id": "lost"},
                          tmp_path / "lost.json")

    def forbidden(_):
        pytest.fail("unresolved flight re-evaluated the callback")

    record("replay", session, lambda: opened(session).commit(forbidden, key="lost"))
    last = rows[-1]["requests"][-1]
    assert (last["request"], last["idempotency_key"]) == (first["request"], first["idempotency_key"])
    assert canonical(last["response"]["receipt"]) == canonical(first["response"]["receipt"])
    assert len(evaluations) == 1
    assert canonical(rows[-1]["before"]["history"]) == canonical(rows[-1]["after"]["history"])

    # R1.4 additions use the same realm, recorder and complete snapshots. Keep
    # the original twelve rows and their assertions above unchanged.
    from astrid.sdk.timeline.capture import capture_move
    from astrid.sdk.timeline.commit import bundle_from_document
    from astrid.sdk.timeline.sync import TimelineSession
    from tests.timeline.test_authoring_commit_media import _timeline_state

    def extra(name, current, action, *, error=None, outcome="accepted", delta=1,
              status="accepted", replay=None, raw_failure=False):
        before = snapshot(current)
        database = _timeline_state(service)
        index = len(writer.calls)
        writer.outbox = current.outbox
        result = None
        try:
            if error is not None:
                with pytest.raises(error) as caught:
                    action()
            else:
                result = action()
                assert result["data"]["status"] == status
                assert result["receipt"]["receipt_id"]
        finally:
            writer.outbox = None
        calls = copy.deepcopy(writer.calls[index:])
        assert len(calls) == 1, name
        after = snapshot(current)
        assert len(after["history"]["items"]) == len(before["history"]["items"]) + delta
        assert canonical(after["catalog"]) == canonical(before["catalog"])
        if delta == 0:
            assert _timeline_state(service) == database
            for field in ("head", "history", "document", "catalog_pins"):
                assert canonical(after[field]) == canonical(before[field]), (name, field)
        if error is not None:
            if raw_failure:
                assert canonical(after["outbox"]) == canonical(before["outbox"])
            else:
                assert isinstance(caught.value, CommitOutcomeUnknown)
                assert caught.value.presentation["outcome"] == "unknown"
                flight = after["outbox"]["flight"]
                assert flight["body"] == calls[0]["request"]
                assert flight["key"] == calls[0]["idempotency_key"]
                assert flight["fence"]
                assert not after["outbox"].get("pending_changes")
                assert canonical(after["outbox"]) == canonical(calls[0]["outbox_at_send"])
                if delta:
                    assert calls[0]["delivery"] == "lost"
                    assert after["head"]["publication_id"] == calls[0]["response"]["receipt"]["receipt_id"]
                else:
                    assert calls[0]["delivery"] in ("error", "fixture-error-before-runtime")
                    assert caught.value.failure["details"] == calls[0]["response"]["error"]["details"]
        else:
            assert after["outbox"]["flight"] is None
            assert not after["outbox"].get("pending_changes")
            if replay is None:
                assert canonical(after["document"]) == canonical(result["data"]["canonical_document"])
                assert after["head"]["publication_id"] == result["receipt"]["receipt_id"]
            else:
                assert canonical(result["receipt"]) == canonical(replay["receipt"])
                assert canonical(result["data"]["canonical_document"]) == canonical(
                    replay["data"]["canonical_document"])
            records = store.history_entry(project, current.timeline_id,
                                          result["receipt"]["receipt_id"])["records"]
            commands, steps = records["commands"], records["steps"]
            assert [command["ordinal"] for command in commands] == list(range(len(commands)))
            assert [i for step in steps for i in step["command_ordinals"]] == list(range(len(commands)))
        rows.append({"id": name, "outcome": outcome, "before": before,
                     "after": after, "requests": calls})
        return result

    def reopen(current):
        frozen = current.outbox.path.read_bytes()
        restored = session_for(service, writer, {**candidate, "timeline_id": current.timeline_id},
                               current.outbox.path)
        # A pending/unknown request must survive reopening byte for byte.
        assert restored.outbox.path.read_bytes() == frozen
        return restored

    def current_bundle(current):
        state = snapshot(current)
        bundle = bundle_from_document(state["document"])
        bundle["base_parent"]["publication_id"] = state["head"]["publication_id"]
        return bundle

    def assert_exact_retry(first, last):
        assert (last["request"], last["idempotency_key"]) == (first["request"], first["idempotency_key"])
        assert canonical(last["outbox_at_send"]["flight"]) == canonical(
            first["outbox_at_send"]["flight"])

    # Actual current Runtime unavailable, through its normal HTTP error mapper.
    # Removing the fixture provider is the fault: the real service must refuse
    # before publication, and restoring it must permit ONLY the frozen request.
    session = fresh("unavailable")
    unavailable_evaluations = []

    def unavailable_edit(t):
        unavailable_evaluations.append(t.head)
        t.add(audio, at=0, track="A1", id="audio")

    with pytest.MonkeyPatch.context() as fault:
        fault.setattr(service, "_timeline_commit_provider", None)
        fault.setattr(writer, "wire_errors", True)
        extra("unavailable", session, lambda: opened(session).commit(unavailable_edit, key="unavailable"),
              error=CommitOutcomeUnknown, outcome="unknown", delta=0)
    unavailable_call = rows[-1]["requests"][0]
    assert unavailable_call["response"]["error"]["details"]["outcome"] == "unavailable"
    assert "fixture" not in unavailable_call
    session = reopen(session)
    extra("unavailable-retry", session, lambda: opened(session).commit(forbidden, key="unavailable"))
    assert_exact_retry(unavailable_call, rows[-1]["requests"][0])
    assert len(unavailable_evaluations) == 1

    # Old peers cannot be recreated by relabelling a current response. Inject
    # the retained wire fixtures before Runtime, disclose that origin, and
    # exercise the real SDK's freeze/reopen/retry path into the current service.
    reply_path = ROOT / "tests/fixtures/runtime-responses/commit_outcomes.json"
    reply_cases = {case["id"]: case for case in json.loads(reply_path.read_text())}
    for name in LEGACY_REPLY_IDS:
        session = fresh(name)
        calls_evaluated = []

        def legacy_edit(t):
            calls_evaluated.append(t.head)
            t.add(audio, at=0, track="A1", id="audio")

        with pytest.MonkeyPatch.context() as fault:
            fault.setattr(writer, "reply_case", reply_cases[name])
            extra(name, session, lambda: opened(session).commit(legacy_edit, key=name),
                  error=CommitOutcomeUnknown, outcome="unknown", delta=0)
        first = rows[-1]["requests"][0]
        assert "outcome" not in first["response"]["error"]["details"]
        assert first["fixture"]["id"] == name
        session = reopen(session)
        extra(name + "-retry", session, lambda: opened(session).commit(forbidden, key=name))
        assert_exact_retry(first, rows[-1]["requests"][0])
        assert len(calls_evaluated) == 1

    # Tampered raw pin, tampered selected catalog pin, and unused authenticated
    # evidence are independent no-write controls. The exact untampered selected
    # request then succeeds as an explicit-only admission (no native add).
    session = fresh("evidence")
    base = current_bundle(session)
    raw = copy.deepcopy(base)
    raw["parent"]["registry"] = {"assets": {"raw": {
        "media_id": imported[audio.name]["asset_id"], "type": "audio"}}}
    raw_request = authoring_commit_request(raw, writer)
    assert raw_request["commands"][-1]["op"] == "media.admit"
    forged = copy.deepcopy(raw_request)
    forged["commands"][-1]["args"]["inputs"][0]["pin"]["content_digest"] = "sha256:" + "f" * 64
    extra("raw-pin-tamper", session, lambda: writer.commit_timeline(
        project, session.timeline_id, forged, idempotency_key="raw-pin-tamper"),
        error=RuntimeErrorBase, outcome="refused", delta=0, raw_failure=True)
    assert rows[-1]["requests"][0]["response"]["error"]["details"]["outcome"] == "refused"

    selected = copy.deepcopy(base)
    selected["parent"]["registry"] = {"assets": {"selected": {
        "media_id": imported[audio.name]["asset_id"], "type": "audio",
        "generationId": imported[audio.name]["generation_id"],
        "variantId": imported[audio.name]["variant_id"],
    }}}
    selected_request = authoring_commit_request(selected, writer)
    forged_selection = copy.deepcopy(selected_request)
    forged_selection["commands"][-1]["args"]["inputs"][0]["selection"]["catalog_digest"] = "sha256:" + "f" * 64
    extra("selected-pin-tamper", session, lambda: writer.commit_timeline(
        project, session.timeline_id, forged_selection, idempotency_key="selected-pin-tamper"),
        error=RuntimeErrorBase, outcome="unknown", delta=0, raw_failure=True)
    selected_error = rows[-1]["requests"][0]["response"]["error"]
    assert "catalog digest changed" in selected_error["message"]
    assert selected_error["details"]["reason"] == "dependency_changed"
    assert "outcome" not in selected_error["details"]

    unused = copy.deepcopy(raw_request)
    unrelated = {"op": "set", "ref": "parent", "path": ["config", "unrelated"],
                 "before": {"state": "absent"}, "value": True}
    unused["commands"][0]["args"]["changes"] = [unrelated]
    unused["commands"][0].pop("created", None)
    unused["steps"][0]["patch"] = [unrelated]
    extra("unused-explicit", session, lambda: writer.commit_timeline(
        project, session.timeline_id, unused, idempotency_key="unused-explicit"),
        error=RuntimeErrorBase, outcome="refused", delta=0, raw_failure=True)
    assert "not referenced" in rows[-1]["requests"][0]["response"]["error"]["message"]
    explicit = extra("explicit-only", session, lambda: writer.commit_timeline(
        project, session.timeline_id, selected_request, idempotency_key="explicit-only"))
    assert explicit["data"]["canonical_document"]["parent_revision"]["payload"]["registry"] == (
        selected["parent"]["registry"])
    assert [command["op"] for command in selected_request["commands"]] == ["doc.patch", "media.admit"]

    # The original #2608 rows already carry the full records. Assert the actual
    # effect-free stage and its authenticated inverse boundary explicitly.
    for name in ("zero", "nonzero"):
        forward = next(row for row in rows if row["id"] == "trim-" + name)
        inverse = next(row for row in rows if row["id"] == "undo-" + name)
        timeline = json.loads(forward["requests"][0]["request"])["timeline_id"]
        forward_id = forward["after"]["head"]["publication_id"]
        records = store.history_entry(project, timeline, forward_id)["records"]
        stage = records["steps"][-1]
        assert stage["patch"] == [] and stage["command_ordinals"]
        assert all(records["commands"][ordinal]["command"]["op"] == "media.admit"
                   and not records["commands"][ordinal]["writes"]
                   and not records["commands"][ordinal]["derived_writes"]
                   for ordinal in stage["command_ordinals"])
        undo_records = store.history_entry(project, timeline,
            inverse["after"]["head"]["publication_id"])["records"]
        boundaries = [binding["boundary"] for binding in undo_records["commands"][0]["bindings"]
                      if binding["key"] == "inverse.stage"]
        assert [(item["publication_id"], item["step_id"], item["command_ordinals"])
                for item in boundaries] == [(forward_id, item["id"], item["command_ordinals"])
                                           for item in reversed(records["steps"])]
        assert boundaries[0]["native_write_range"] == boundaries[0]["effect_range"] == [0, 0]

    # #2595 is the other ordering, at both numeric boundaries. Reopen between
    # forward/inverse/redo so inverse proof cannot depend on the authoring object.
    for name, start, end in (("zero", 0, 0.5), ("nonzero", 0.25, 0.75)):
        session = fresh("trim-before-audio-" + name)
        initial = snapshot(session)

        def trim_before_audio(t):
            t.add(video, at=0, track="V1", id="video")
            t.add(video, at=2, track="V1", id="video-again").trim(start, end)
            t.add(audio, at=0, track="A1", id="audio")

        result = extra("trim-before-audio-" + name, session,
                       lambda: opened(session).commit(trim_before_audio, key="trim-before-audio-" + name))
        published = result["data"]["canonical_document"]
        clips = published["parent_revision"]["payload"]["clips"]
        assert [clip["id"] for clip in clips] == ["video", "video-again", "audio"]
        assert (clips[1]["from"], clips[1]["to"], clips[1]["hold"]) == (start, end, end - start)
        session = session_for(service, writer, {**candidate, "timeline_id": session.timeline_id},
                              session.outbox.path)
        undone = extra("undo-before-audio-" + name, session, lambda: opened(session).undo(
            publications=[result["receipt"]["receipt_id"]], idempotency_key="undo-before-audio-" + name))
        assert canonical(undone["data"]["canonical_document"]) == canonical(initial["document"])
        session = session_for(service, writer, {**candidate, "timeline_id": session.timeline_id},
                              session.outbox.path)
        redone = extra("redo-before-audio-" + name, session, lambda: opened(session).undo(
            publications=[undone["receipt"]["receipt_id"]], idempotency_key="redo-before-audio-" + name))
        assert canonical(redone["data"]["canonical_document"]) == canonical(published)

    # Real same-actor writers choose separate DEFAULT outboxes. A's accepted
    # but unacknowledged request survives B's publication and A's new handshake.
    seed = fresh("same-actor")
    with pytest.MonkeyPatch.context() as context:
        context.setattr("astrid.sdk.storage_root.resolve_runtime_data_root", lambda: tmp_path / "writers")
        context.setenv("ASTRID_SESSION", "pc1-writer-a")
        first = TimelineSession.open(project, seed.timeline_id, client=seed.client)
        writer.lose_ack = True
        extra("writer-a-unresolved", first, lambda: opened(first).commit(
            lambda t: t.add(audio, at=0, track="A1", id="writer-a"), key="writer-a"),
            error=CommitOutcomeUnknown, outcome="unknown")
        first_call = rows[-1]["requests"][0]
        first_bytes = first.outbox.path.read_bytes()
        first_flight = first.outbox.read()["flight"]
        context.setenv("ASTRID_SESSION", "pc1-writer-b")
        second = TimelineSession.open(project, seed.timeline_id, client=seed.client)
        assert second.outbox.path != first.outbox.path
        assert second.outbox.read()["scope"] == first.outbox.read()["scope"]
        extra("writer-b", second, lambda: opened(second).commit(
            lambda t: t.add(audio, at=2, track="A1", id="writer-b"), key="writer-b"))
        assert first.outbox.path.read_bytes() == first_bytes
        second_bytes = second.outbox.path.read_bytes()
        context.setenv("ASTRID_SESSION", "pc1-writer-a")
        transport = seed.client._remote._transport
        context.setattr(transport, "_last_handshake", {**transport._last_handshake, "session_id": "new-handshake"})
        restarted = TimelineSession.open(project, seed.timeline_id, client=seed.client)
        assert restarted.outbox.path == first.outbox.path
        assert restarted.outbox.path.read_bytes() == first_bytes
        extra("writer-a-replay", restarted, lambda: opened(restarted).commit(forbidden, key="writer-a"),
              delta=0, replay=first_call["response"])
        assert_exact_retry(first_call, rows[-1]["requests"][0])
        assert restarted.outbox.read()["acknowledged"]["writer-a"] == first_flight
        assert second.outbox.path.read_bytes() == second_bytes

    # Capture BOTH stale edits at the same real base before an intervening
    # native edit. Disjoint fields rebase; overlapping guarded values refuse.
    session = fresh("stale-edits")
    extra("stale-base", session, lambda: opened(session).commit(add_only, key="stale-base"))
    base = current_bundle(session)

    def move_request(ref, at):
        return {"api_version": 1, "project_id": project, "timeline_id": session.timeline_id,
                "base_revision_id": base["base_parent"]["revision_id"],
                "base_publication_id": base["base_parent"]["publication_id"],
                "commands": [capture_move(base, ref, at)], "source": {"via": "python"}}

    winner = move_request("parent/clip:video", 4)
    disjoint = move_request("parent/clip:video-again", 6)
    overlapping = move_request("parent/clip:video", 8)
    accepted = extra("stale-winner", session, lambda: writer.commit_timeline(
        project, session.timeline_id, winner, idempotency_key="stale-winner"))
    rebased = extra("stale-disjoint", session, lambda: writer.commit_timeline(
        project, session.timeline_id, disjoint, idempotency_key="stale-disjoint"), status="merged")
    assert rebased["data"]["rebased_onto"]["publication_id"] == accepted["receipt"]["receipt_id"]
    positions = {clip["id"]: clip["at"] for clip in rebased["data"]["canonical_document"][
        "parent_revision"]["payload"]["clips"]}
    assert positions == {"video": 4, "audio": 0, "video-again": 6}
    extra("stale-overlap", session, lambda: writer.commit_timeline(
        project, session.timeline_id, overlapping, idempotency_key="stale-overlap"),
        error=RuntimeErrorBase, outcome="moved", delta=0, raw_failure=True)
    conflict = rows[-1]["requests"][0]["response"]["error"]["details"]
    # Native replay reports its changed captured guard as dependency_changed;
    # doc.patch's value_conflict is a different (already retained) control.
    assert conflict["outcome"] == "moved" and conflict["reason"] == "dependency_changed", conflict
    assert conflict["conflicts"]
    assert conflict["base"]["publication_id"] == base["base_parent"]["publication_id"]
    assert conflict["current"] == rows[-1]["before"]["head"]

    # Exercise Runtime's actual authorization callback, including no database or
    # outbox writes. A 403 remains untyped; it must not be relabelled terminal.
    from runtime_protocol.errors import ForbiddenError

    session = fresh("auth")
    authorized = current_bundle(session)
    authorized["parent"]["config"]["authoring_note"] = "authorized edit"
    auth_request = authoring_commit_request(authorized, writer)
    auth_checks = []

    def deny():
        auth_checks.append(True)
        raise ForbiddenError("PC-1 denied writer")

    def denied_commit(project_id, timeline_id, body, **kwargs):
        return service.commit_timeline(project_id, timeline_id, body, publisher="author",
            invocation_path=f"/v1/projects/{project_id}/timelines/{timeline_id}/commit",
            authorize=deny, **kwargs)

    with pytest.MonkeyPatch.context() as fault:
        fault.setattr(raw_writer, "commit_timeline", denied_commit)
        extra("auth-refusal", session, lambda: writer.commit_timeline(
            project, session.timeline_id, auth_request, idempotency_key="auth"),
            error=RuntimeErrorBase, outcome="unknown", delta=0, raw_failure=True)
    assert auth_checks
    auth_reply = rows[-1]["requests"][0]["response"]
    assert auth_reply["http_status"] == 403 and auth_reply["error"]["code"] == "forbidden"
    assert "outcome" not in auth_reply["error"].get("details", {})
    extra("auth-restored", session, lambda: writer.commit_timeline(
        project, session.timeline_id, auth_request, idempotency_key="auth"))
    assert rows[-1]["requests"][0]["request"] == rows[-2]["requests"][0]["request"]

    corpus = {"schema": 1, "mode": "fixture", "identity": identity, "rows": rows}
    validate(corpus)
    return corpus


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--fixture", metavar="OUTPUT")
    modes.add_argument("--compare", nargs=2, metavar=("EXPECTED", "ACTUAL"))
    args = parser.parse_args(argv)
    if args.fixture is not None:
        env = dict(os.environ, **{OUTPUT_ENV: str(Path(args.fixture).resolve())})
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-q",
             "tests/timeline/test_commit_parity_corpus.py::test_fixture_corpus"],
            cwd=ROOT, env=env, check=False,
        ).returncode
    try:
        compare(*(read_corpus(path) for path in args.compare))
    except (OSError, ValueError, TypeError) as exc:
        print(f"PC-1 compare failed: {exc}", file=sys.stderr)
        return 1
    print("PC-1 compare passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
