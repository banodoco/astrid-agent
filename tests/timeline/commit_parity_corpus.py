"""PC-1: record the Agent commit corpus against the lock-pinned Runtime fixture.

    python -m tests.timeline.commit_parity_corpus --fixture /tmp/fixture.json
    python -m tests.timeline.commit_parity_corpus --compare /tmp/fixture.json /tmp/peer.json

The fixture command uses the same pytest realm, guards and cases as focused proof.
This is source-fixture evidence, not an installed-pair or loaded-module identity
attestation. Comparisons are deliberately exact (including request serialization,
pins, ordinals and numeric representations); no IDs, paths, or timestamps are
silently discarded. Q5 owns the installed adapter and matching/correlating its
inputs and identities before comparing.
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
    """Observe the real fixture writer; only the one lost acknowledgement is injected."""

    def __init__(self, writer, service):
        self.writer = writer
        self.service = service
        self.calls = []
        self.lose_ack = False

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
        self.calls.append(call)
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
    for source in (video, audio):
        metadata = _metadata(source)
        service.import_media(
            project, source.read_bytes(), original_name=source.name,
            actor_id="author", idempotency_key=source.name,
            **{key: metadata[key] for key in ("media_type", "duration_seconds", "width", "height")
               if key in metadata},
        )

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
