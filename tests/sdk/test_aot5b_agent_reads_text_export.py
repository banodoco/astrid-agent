"""AOT-5b (Plan 130): the Agent's read adapters and the cut-sheet text export.

Focused proof for the R19 read-only Agent-reads/text-export card
(``plans/130-adopt-open-timeline-format/evidence/aot-3.md`` §1, row ``AOT-5b``):
*"Read adapters and capability listings for revision-pinned show/sheet/SDK/file
views; selection → stable-ID resolution; a file edit with no provider operation
stays a labelled draft."* The card's authority is a *read*: inspection maps
revision-pinned show, sheet, SDK and file views onto **stable ids**, never
positions, and never publishes. This file runs the pinned surfaces against a
real ``Checkout`` and pins:

* **stable ids, not positions** — the same authored object resolves to the same
  identity across two differently-formatted encodings of one revision (pretty
  content vs. compact key-sorted JSON, plus the saved file and the sheet text);
  a formatting-only pass changes no authoring meaning (``Checkout.document``);
* **selection → a stable occurrence** — a bare layer name used in two cuts is
  refused with every occurrence listed and timed; the per-cut address names the
  authored object (not a neighbour at the same start); a position-changing edit
  leaves the address and clip id alone; two independent reads of one
  revision-pinned view return the same id, for clips and for words (``s1:2``);
* **the capability listing is the authority** — ``commands.operations()`` is the
  read listing of exposed operations and their argument scopes, and no publish
  or producer operation is exposed; an operation *absent* from the listing is
  reported as ``unsupported_operation``, named, and never applied;
* **a labelled draft** — a free edit that no provider operation covers is
  refused with the unsupported action named and is presented as ``not_applied``
  (``_commit_wording.present_failure``), while a file edit stays a proposal
  against the pinned revision (``Checkout.changes``) that never moves it;
* **inspection never publishes** — every revision-pinned read leaves the source
  project byte identical, and a client whose only surface is the revision read
  refuses every write/producer invocation (mirroring AOT-5a's ``_LookupTripwire``);
* **sheet omissions and file bindings** — a missing bound sheet row is a
  proposed deletion of exactly that occurrence, and a saved working copy under
  Astrid's drafts root is a draft, never a committed change.

No product behaviour is changed here.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any, Mapping

import pytest

from astrid.sdk import timeline_address as ta
from astrid.sdk.contracts import DomainResult
from astrid.sdk.timeline import commands, store
from astrid.sdk.timeline._command_state import CommandError
from astrid.sdk.timeline._commit_wording import present_failure
from astrid.sdk.timeline.doc import _serialize
from astrid.sdk.timeline_checkout import Checkout
from astrid.sdk.timeline_sheet import apply_sheet, parse_sheet, render_sheet, sheet_version
from astrid.sdk.timeline_views import render_script

from tests.sdk.test_timeline_checkout import bundle

PROJECT = "p"
TIMELINE = "t"
PINNED_REVISION = "authoring-parent-revision-5b0a5b0a"


def _pinned() -> dict[str, Any]:
    """One revision-pinned timeline: two cuts (c1, c2), named layers, VO, music.

    Cut ``c1`` carries a ``plate`` and a ``rocket`` layer; ``c2`` a ``plate`` and
    a ``card``. ``base_parent.revision_id`` is the immutable revision every view
    reads (what ``Checkout.open(..., revision_id=...)`` pins).
    """
    data = bundle()
    a = data["shots"]["A"]["internal_timeline"]["clips"]
    b = data["shots"]["B"]["internal_timeline"]["clips"]
    a[0]["app"] = {"cut": "c1", "layer": "plate", "why": "the opener"}
    a[1]["app"] = {"cut": "c1", "layer": "rocket", "on": '"viral"'}
    a[1]["at"] = 1.3
    b[0]["app"] = {"cut": "c2", "layer": "plate", "why": "live"}
    b[1]["app"] = {"cut": "c2", "layer": "card", "for": 1.0}
    b[0]["at"], b[0]["hold"] = 0.0, 4.0
    a[2]["app"]["text"] = "It went viral."
    b[2]["app"]["text"] = "Live now."
    data["base_parent"] = {"revision_id": PINNED_REVISION}
    return data


def _two_rockets() -> dict[str, Any]:
    """``_pinned()`` plus a second ``rocket`` layer in ``c2``: one name, two cuts."""
    data = _pinned()
    data["shots"]["B"]["internal_timeline"]["clips"].append(
        {"id": "b-rocket", "clipType": "am-sprite", "track": "sprite", "asset": "R", "at": 0.5, "hold": 1.0,
         "params": {"x": 5}, "app": {"cut": "c2", "layer": "rocket"}}
    )
    return data


def _authored(tl: Checkout) -> dict[str, str]:
    """``{address: clip id}``: the stable identity every view of this revision must agree on."""
    return {clip.address: clip.id for clip in tl.clips()}


def _digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


class _ReadOnlyTimelineClient:
    """The Runtime client a revision-pinned read is handed: one read, no writes.

    ``open_bundle`` is the pinned revision read ``store.fetch_bundle`` performs.
    Every other attribute — a commit, a publish, a producer, project creation —
    is a hard failure, so a read path that tried to write could not pass.
    """

    def __init__(self, frozen: Mapping[str, Any]) -> None:
        self._frozen = copy.deepcopy(dict(frozen))
        self.reads: list[tuple[Any, ...]] = []

    class _Timelines:
        def __init__(self, frozen: Mapping[str, Any], reads: list[tuple[Any, ...]]) -> None:
            self._frozen = frozen
            self._reads = reads

        def open_bundle(self, project: str, timeline: str, *, revision_id: str | None = None,
                        publication_id: str | None = None) -> Any:
            self._reads.append(("open_bundle", project, timeline, revision_id, publication_id))
            return DomainResult.success({"bundle": copy.deepcopy(dict(self._frozen))})

        def __getattr__(self, name: str) -> Any:  # pragma: no cover - a write is the failure
            if name.startswith("__"):
                raise AttributeError(name)
            raise AssertionError(f"inspection touched the write/producer surface {name!r}")

    @property
    def timelines(self) -> "_ReadOnlyTimelineClient._Timelines":
        return _ReadOnlyTimelineClient._Timelines(self._frozen, self.reads)

    def __getattr__(self, name: str) -> Any:  # pragma: no cover - a write is the failure
        if name.startswith("__"):
            raise AttributeError(name)
        raise AssertionError(f"inspection touched the write/producer surface {name!r}")


def _pinned_read(frozen: Mapping[str, Any] | None = None) -> Checkout:
    """An independent read of the pinned revision through the real checkout adapter."""
    return Checkout.open(PROJECT, TIMELINE, revision_id=PINNED_REVISION,
                         client=_ReadOnlyTimelineClient(frozen if frozen is not None else _pinned()))


# --- stable ids, not positions ---------------------------------------------


def test_a_pinned_revision_names_the_same_stable_ids_in_every_view(tmp_path):
    """Two differently-formatted encodings of one revision agree, object for object."""

    tl = Checkout(copy.deepcopy(_pinned()))
    tl.resolve()
    authored = _authored(tl)
    assert authored["c1.rocket"] == "a-rocket" and authored["c2.card"] == "b-type"

    # Two encodings of the same revision: the writer's pretty content, and compact key-sorted JSON.
    document = tl.document()
    pretty = _serialize(document)
    compact = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert pretty != compact, "the two encodings must really differ"

    # The file view round-trips through the writer unchanged, and carries no authoring meaning beyond content.
    saved = tl.save(tmp_path / "working-copy.json", quiet=True)
    reloaded = Checkout.load(saved)
    assert _serialize(reloaded.document()) == pretty
    assert _authored(reloaded) == authored

    for text in (pretty, compact):
        view = Checkout(json.loads(text))
        assert view.document() == document, "formatting-only pass changed authoring meaning"
        assert _authored(view) == authored

    # The sheet view names the same cuts and layers as the file view.
    sheet = parse_sheet(render_sheet(tl))
    assert [cut["id"] for cut in sheet["cuts"]] == ["c1", "c2"]
    layers = [(cut["id"], layer["name"]) for cut in sheet["cuts"] for layer in cut["layers"]]
    assert layers == [("c1", "plate"), ("c1", "rocket"), ("c2", "plate"), ("c2", "card")]
    for cut_id, name in layers:
        assert ta.resolve(tl, f"{cut_id}.{name}").clip.id == authored[f"{cut_id}.{name}"]

    # The script view names the same clips, by their stable clip id.
    script = render_script(tl.bundle)
    assert "[a-rocket]" in script and "[b-type]" in script

    # A formatting-only pass yields the identical version digest and the identical sheet text.
    assert sheet_version(tl) == sheet_version(Checkout(json.loads(compact)))
    assert render_sheet(tl) == render_sheet(Checkout(json.loads(compact)))


# --- selection resolves to a stable occurrence ------------------------------


def test_a_selection_resolves_to_a_stable_occurrence_not_a_name_or_a_position():
    """A selection is an identity, never a name, a row number or a nearby clip."""

    tl = Checkout(copy.deepcopy(_two_rockets()))
    tl.resolve()

    # A bare name used in two cuts is refused, and every occurrence is listed with its own time.
    with pytest.raises(ta.AddressError) as ambiguous:
        ta.resolve(tl, "rocket")
    message = str(ambiguous.value)
    assert "c1.rocket" in message and "c2.rocket" in message
    assert "1.30" in message and "4.00" in message

    # The per-cut address names the authored object, and not the neighbour that starts with it.
    assert ta.resolve(tl, "c1.rocket").clip.id == "a-rocket"
    assert ta.resolve(tl, "c2.rocket").clip.id == "b-rocket"
    assert ta.resolve(tl, "c1.rocket").clip.id != ta.resolve(tl, "c1.plate").clip.id

    # A position-changing edit moves the object; its stable identity does not follow the position.
    moved = Checkout(copy.deepcopy(_pinned()))
    moved.resolve()
    before = ta.resolve(moved, "c1.rocket")
    address_before, id_before, start_before = before.address, before.clip.id, float(before.clip.start)
    moved.clip("c1.rocket").nudge(0.5)
    after = ta.resolve(moved, "c1.rocket")
    assert (after.address, after.clip.id) == (address_before, id_before)
    assert after.clip.start == pytest.approx(start_before + 0.5)

    # Two independent reads of one revision-pinned view return the same id, for clips and for words.
    first, second = _pinned_read(), _pinned_read()
    assert ta.resolve(first, "c1.rocket").clip.id == ta.resolve(second, "c1.rocket").clip.id
    assert [(w.id, w.text) for w in first.words()] == [(w.id, w.text) for w in second.words()]
    assert ta.resolve(first, "c1.rocket").clip.id == "a-rocket"
    assert first.word("viral").id == "s1:2"


# --- the capability listing is the authority --------------------------------


def test_the_operation_listing_is_the_authority_for_what_can_be_applied():
    """A read lists the exposed operations and their scopes; anything else is unsupported."""

    listing = commands.operations()
    assert isinstance(listing, Mapping) and listing
    assert {"clip.move", "clip.add", "doc.patch", "producer.guard"} <= set(listing)
    assert listing["track.create"].parameters is commands.TRACK_CREATE_PARAMETERS

    for name, operation in listing.items():
        assert isinstance(operation, commands.Operation)
        assert name == name.lower() and "." in name
        assert isinstance(operation.parameters, Mapping), name          # the exposed argument scope
        assert callable(operation.handler), name
        assert isinstance(operation.singleton, bool), name              # single-target scope flag
    # Both scopes are exposed: whole-timeline operations and single-target operations.
    assert {operation.singleton for operation in listing.values()} == {True, False}

    # Nothing that publishes or produces is exposed: inspection cannot commit.
    assert not [name for name in listing if "publish" in name]
    assert [name for name in listing if name.startswith("producer.")] == ["producer.guard"]

    # An operation absent from the listing is reported as unsupported, named, and never applied.
    for name in ("track.patch", "clip.rename", "document.publish", "render.start"):
        with pytest.raises(CommandError) as refused:
            commands.execute(copy.deepcopy(_pinned()),
                             [{"schema_version": 1, "op": name, "version": "1", "select": "parent", "args": {}}])
        assert refused.value.kind == "unsupported_operation"
        assert name in str(refused.value)

    # Every listed operation is past the listing check: it may fail later, on its arguments, never as unsupported.
    for name in listing:
        try:
            commands.validate_command({"schema_version": 1, "op": name, "version": "1", "select": None,
                                       "args": {"__aot5b_absent__": 1}})
        except CommandError as exc:
            assert exc.kind != "unsupported_operation", name
    # The only operations outside the listing are the two history commands.
    for name in ("timeline.inverse", "timeline.restore"):
        try:
            commands.validate_command({"schema_version": 1, "op": name, "version": "1", "select": None, "args": {}})
        except CommandError as exc:
            assert exc.kind != "unsupported_operation", name


# --- an edit with no provider operation is a labelled draft -----------------


def test_an_edit_with_no_provider_operation_stays_a_labelled_draft():
    """A file edit no provider operation covers is refused, named, and never committed."""

    base = Checkout(copy.deepcopy(_pinned()))
    base.resolve()
    document = copy.deepcopy(base.document())

    with pytest.raises(CommandError) as refused:
        commands.execute(copy.deepcopy(document),
                         [{"schema_version": 1, "op": "track.patch", "version": "1", "select": "parent",
                           "args": {"values": {"label": "B"}}}])
    assert refused.value.kind == "unsupported_operation"
    assert "track.patch" in str(refused.value)

    # The refusal is labelled for the person: not applied, with the unsupported action named.
    labelled = present_failure({"code": "invalid", "message": str(refused.value),
                                "details": {"status": "invalid", "reason": "unsupported_operation"}})
    assert labelled["outcome"] == "not_applied"
    assert "track.patch" in labelled["detail"]
    assert "nothing was committed" in labelled["headline"].lower()
    assert labelled["cause"]["details"]["reason"] == "unsupported_operation"

    # A file edit is a proposal against the pinned revision, and never moves the committed boundary.
    edited = Checkout(copy.deepcopy(_pinned()))
    edited.resolve()
    assert edited.changes(against=document) == []
    edited.clip("c1.rocket").hold_for(2.0)
    proposal = edited.changes(against=document)
    assert proposal and any("c1.rocket" in line for line in proposal)
    assert edited.base_revision == PINNED_REVISION
    assert edited.document() != document
    assert base.document() == document, "the pinned revision was rewritten"


# --- inspection never publishes ---------------------------------------------


def test_the_revision_pinned_read_adapters_write_nothing():
    """Every read leaves the source project byte identical, and no write surface is reachable."""

    source = _pinned()
    digest_before = _digest(source)

    client = _ReadOnlyTimelineClient(source)
    first = Checkout.open(PROJECT, TIMELINE, revision_id=PINNED_REVISION, client=client)
    second = Checkout.open(PROJECT, TIMELINE, revision_id=PINNED_REVISION, client=client)
    assert client.reads == [("open_bundle", PROJECT, TIMELINE, PINNED_REVISION, None)] * 2
    assert first.base_revision == second.base_revision == PINNED_REVISION

    # The show/sheet/SDK views over the pinned revision agree, and none of them writes.
    assert ta.resolve(first, "c1.rocket").clip.id == ta.resolve(second, "c1.rocket").clip.id
    assert ta.resolve(first, "c1.rocket").address == "c1.rocket"
    assert ta.resolve(first, "c2.card").address == "c2.card"
    assert "sprite  rocket" in render_sheet(first)
    assert "[a-rocket]" in render_script(first.bundle)
    assert parse_sheet(render_sheet(first))["cuts"][0]["id"] == "c1"
    assert [clip.address for clip in first.clips()] == [clip.address for clip in second.clips()]
    assert [word.id for word in first.words()] == ["s1:0", "s1:1", "s1:2", "s2:0", "s2:1"]
    assert "clip.move" in commands.operations()

    # The client refuses every write/producer surface, so a read that tried to write could not pass.
    with pytest.raises(AssertionError, match="write/producer surface"):
        client.commit([], label="inspection")
    with pytest.raises(AssertionError, match="write/producer surface"):
        client.timelines.publish(PROJECT, TIMELINE)

    # Read-only invariant: the source project and the pinned revision are byte identical.
    assert _digest(client._frozen) == digest_before
    assert _digest(source) == digest_before


# --- sheet omissions and file bindings --------------------------------------


def test_a_sheet_omission_is_a_proposed_deletion_and_a_file_copy_is_a_draft(tmp_path, monkeypatch):
    """A missing bound row proposes a deletion; a saved working copy is a draft, not a commit."""

    tl = Checkout(copy.deepcopy(_pinned()))
    tl.resolve()
    pinned = copy.deepcopy(tl.document())

    sheet = render_sheet(tl)
    assert "rocket" in sheet
    without = "\n".join(line for line in sheet.splitlines() if "rocket" not in line) + "\n"
    changes = apply_sheet(tl, without)

    # The omission is a proposed deletion of exactly that occurrence, named by its stable address.
    assert any("c1.rocket" in line and "removed" in line for line in changes)
    assert not [clip for clip in tl.clips() if clip.address == "c1.rocket"]
    assert "rocket" not in render_sheet(tl)

    # It is a proposal in this working copy: the pinned revision still holds the clip.
    assert [clip.id for clip in Checkout(copy.deepcopy(pinned)).clips() if clip.address == "c1.rocket"] == ["a-rocket"]

    # A saved working copy under Astrid's drafts root is a draft; a copy elsewhere is a plain file view.
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "data"))
    draft = store.draft_path(PROJECT, TIMELINE, "main")
    draft.parent.mkdir(parents=True, exist_ok=True)
    Checkout(copy.deepcopy(pinned)).save(draft, quiet=True)
    assert store._is_draft(draft) is True
    plain = tmp_path / "timeline.checkout.json"
    Checkout(copy.deepcopy(pinned)).save(plain, quiet=True)
    assert store._is_draft(plain) is False
