"""Oversized accepted commits and redundant private captures through a real Runtime.

Every case runs against an isolated Runtime realm on a temporary root, through
its own commit store: the CLI product command, the durable history rows and the
Runtime's re-verification of accepted history.
"""
from __future__ import annotations

import hashlib
import json
import shlex

import pytest
from PIL import Image

from astrid.core.receipts.canonical import MAX_CANONICAL_OUTPUT_BYTES
from astrid.packs.timeline.cli import build_parser
from tests.editing_conformance.test_native_batch_ingress import runtime as batch_runtime  # noqa: F401

pytestmark = pytest.mark.integration

WORLD_BYTES = 943_000
"""The inline world the reported stall produced, mirrored into clips[] and config.clips[]."""


@pytest.fixture
def world(batch_runtime, monkeypatch):  # noqa: F811
    """The shared real-Runtime world, with this checkout's client facade signature.

    ``WorkspaceClient`` builds its generated transport with an explicit
    ``timeout``; the shared fixture's injection seam predates that argument, so
    re-inject a tolerant one here instead of editing another card's harness.
    """
    from astrid.sdk import workspace_client

    inner = workspace_client.GeneratedWorkspaceClient

    def tolerant(endpoint, credential, **kwargs):
        return inner(endpoint, credential)

    monkeypatch.setattr(workspace_client, "GeneratedWorkspaceClient", tolerant)
    return batch_runtime


@pytest.fixture
def plate(tmp_path):
    image = tmp_path / "plate.png"
    Image.new("RGB", (16, 16), "blue").save(image)
    return image


def _digest(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def world_package(size: int = WORLD_BYTES) -> dict:
    """One immutable live-scene package holding an inline ``size``-byte entry."""
    html = "<html><body>" + ("x" * size) + "</body></html>"
    html_bytes = html.encode("utf-8")
    body = {
        "manifest": {"formatVersion": 1, "entry": "scene.html", "duration": 100, "authoredFps": 30},
        "entry": {"object_id": "entry-object", "digest": _digest(html_bytes), "media_type": "text/html",
                  "size": len(html_bytes), "filename": "scene.html"},
        "assets": [],
    }
    package_body = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
    revision = _digest(package_body.encode("utf-8"))
    return {"revision": revision, "source": {"objectId": "package-object", "revision": revision},
            "packageBody": package_body, "html": html}


def command(op, select, args, **metadata):
    return {"schema_version": 1, "op": op, "version": "1", "select": select, "args": args, **metadata}


def add_world(session, identity="world"):
    """Commit one mirrored inline world onto the parent timeline."""
    clip = {"id": identity, "clipType": "haus.astrid.liveScene", "track": "V1", "at": 0, "hold": 5,
            "app": {"liveScene": world_package()}}
    return session.commit_many([command("clip.add", "parent", {"row": clip})],
                               idempotency_key="world-add-" + identity)


def current_base(world):
    """The head a fresh session must start from."""
    head = world.history()["head"]
    return {"base_revision_id": head["revision_id"], "base_publication_id": head["publication_id"]}


def media_add(world, capsys, image, *, track, key, dry_run=False):
    """Run the native media add as the operator would, returning code and stdout."""
    capsys.readouterr()
    parsed = build_parser(world.client(real_http=True)).parse_args([
        "edit", "film", "--add-layer", "media", "--layer-asset", str(image),
        "--on", "0", "--for", "2", "--track", track, "--idempotency-key", key,
        "--project", world.project, "--json", *(["--dry-run"] if dry_run else []),
    ])
    code = parsed.handler(parsed)
    return code, capsys.readouterr().out


def run_advertised(world, capsys, command_line):
    """Run one command line exactly as the CLI advertised it."""
    argv = shlex.split(command_line)
    assert argv[:2] == ["astrid", "timelines"], command_line
    capsys.readouterr()
    parsed = build_parser(world.client(real_http=True)).parse_args(argv[2:])
    code = parsed.handler(parsed)
    return code, capsys.readouterr().out


def history_count(world) -> int:
    return world.service().store.conn.execute(
        "SELECT COUNT(*) FROM timeline_commit_history").fetchone()[0]


def latest_row(world):
    publication, raw_metadata = world.service().store.conn.execute(
        "SELECT publication_id, metadata_json FROM timeline_commit_history ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    return publication, raw_metadata, json.loads(raw_metadata)


def clip_ids(document):
    return [row["id"] for row in document["parent_revision"]["payload"]["clips"]]


@pytest.mark.parametrize("track", ["V1", "V2"])
def test_oversized_accepted_commit_prints_one_bounded_publication(world, capsys, plate, track):
    """A result above the 4 MiB cap still exits 0, naming exactly one publication."""
    add_world(world.session(base=world.base))
    before = history_count(world)

    code, text = media_add(world, capsys, plate, track=track, key="oversized-media")

    assert code == 0, text
    assert len(text.encode("utf-8")) < MAX_CANONICAL_OUTPUT_BYTES
    envelope = json.loads(text)
    assert envelope["ok"] is True and envelope["error"] is None
    data = envelope["data"]
    head = world.history()["head"]
    assert data["summary_truncated"] is True
    assert data["truncation_reason"] == "canonical_json_output_limit"
    assert data["status"] == "accepted"
    assert data["revision"] == data["accepted_revision_id"] == head["revision_id"]
    assert data["publication"] == data["accepted_publication_id"] == head["publication_id"]
    assert data["idempotency_key"] == "oversized-media"
    assert data["digest"].startswith("sha256:") and len(data["digest"]) == len("sha256:") + 64
    assert data["undo"] == {"publications": [data["publication"]]}
    assert data["history_command"].endswith("--json") and "history" in data["history_command"]
    assert data["show_command"].startswith("astrid timelines show")
    assert any(ref.startswith("parent/clip:") for ref in data["affected_ids"])
    assert "liveScene" not in json.dumps(data)
    assert envelope["receipt"]["receipt_id"] == data["publication"]
    assert envelope["receipt"]["result"] == data
    assert history_count(world) == before + 1

    # The advertised command really retrieves the revision and publication it names.
    history_code, history_text = run_advertised(world, capsys, data["history_command"])
    assert history_code == 0, history_text
    history = json.loads(history_text)
    assert history["ok"] is True
    listed = {(row["id"], row["publication_id"]) for row in history["data"]["revisions"]}
    assert (data["revision"], data["publication"]) in listed

    # The same key after a restart replays the accepted publication, once.
    world.restart()
    replayed_code, replayed_text = media_add(world, capsys, plate, track=track, key="oversized-media")
    assert replayed_code == 0, replayed_text
    assert len(replayed_text.encode("utf-8")) < MAX_CANONICAL_OUTPUT_BYTES
    replayed = json.loads(replayed_text)
    assert replayed["ok"] is True and replayed["error"] is None
    assert replayed["data"]["replayed"] is True
    assert replayed["data"]["publication"] == data["publication"]
    assert replayed["data"]["revision"] == data["revision"]
    assert replayed["data"]["idempotency_key"] == "oversized-media"
    assert replayed["receipt"]["result"] == replayed["data"]
    assert history_count(world) == before + 1


def test_oversized_dry_run_preview_never_claims_a_publication(world, capsys, plate):
    """A preview above the cap stays a preview: exit 0, no publication, nothing durable.

    Two inline worlds put the previewed document well over the canonical output
    cap while every request stays under the transport's own request limit.
    """
    add_world(world.session(base=world.base), identity="world-1")
    add_world(world.session(name="second-world", base=current_base(world)), identity="world-2")
    before = history_count(world)

    code, text = media_add(world, capsys, plate, track="V2", key="preview-media", dry_run=True)

    assert code == 0, text
    assert len(text.encode("utf-8")) < MAX_CANONICAL_OUTPUT_BYTES
    envelope = json.loads(text)
    assert envelope["ok"] is True and envelope["error"] is None
    assert envelope["receipt"] is None
    data = envelope["data"]
    assert data["status"] == "preview"
    assert data.get("preview_truncated") is True and data.get("dry_run") is True
    assert not {"publication", "accepted_publication_id", "accepted_revision_id"} & set(data)
    assert "nothing was committed" in data["notice"].lower()
    assert "durable" not in json.dumps(data)
    assert history_count(world) == before


def test_media_batch_row_carries_no_private_capture_and_still_undoes(world, capsys, plate):
    """A same-head parent-only batch stores no carrier and stays reversible."""
    add_world(world.session(base=world.base))

    code, text = media_add(world, capsys, plate, track="V2", key="batch-media")

    assert code == 0, text
    publication, raw_metadata, metadata = latest_row(world)
    assert publication == json.loads(text)["data"]["publication"]
    assert len(raw_metadata) < 4096
    assert "_sequential_execution" not in metadata
    # Runtime re-verifies the capture-free row through its own store on undo/redo.
    undone = world.session(name="undo").undo([publication])
    assert clip_ids(undone["data"]["canonical_document"]) == ["world"]
    redone = world.session(name="redo").undo([undone["receipt"]["receipt_id"]])
    assert len(clip_ids(redone["data"]["canonical_document"])) == 2
    assert "world" in clip_ids(redone["data"]["canonical_document"])


def test_capture_free_history_row_still_fails_closed_when_forged(world, monkeypatch, capsys, plate):
    """Dropping the carrier never weakens history integrity: a forged row is refused."""
    from runtime_protocol.errors import RuntimeErrorBase
    from tests.helpers.runtime import runtime_checkout

    monkeypatch.syspath_prepend(str(runtime_checkout() / "tests"))
    from history_forgery import forge_history_row
    add_world(world.session(base=world.base))
    code, text = media_add(world, capsys, plate, track="V2", key="forged-media")
    assert code == 0, text
    publication = json.loads(text)["data"]["publication"]

    forge_history_row(world.service().store.conn,
                      "UPDATE timeline_commit_history SET records_json='{}' WHERE publication_id=?",
                      (publication,))

    with pytest.raises(RuntimeErrorBase):
        world.history()
