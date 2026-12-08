"""Short media ids: display, the one resolver, never-persist, classification."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from astrid.sdk import media_ids
from astrid.sdk.media_ids import (
    MediaIdError,
    listed_by_default,
    resolve_media_digest,
    normalize_media_ref,
    require_canonical_digest,
    resolve_media_id,
    resolve_media_ref,
    resolve_project_media,
    short_media_id,
    short_media_ids,
)
from astrid.sdk.remote import RemoteReferences, RemoteShots

A = "sha256:74b9c3d7" + "a" * 56
B = "sha256:74b9c3d7" + "b" * 56        # shares 8 chars with A
C = "sha256:1234abcd" + "0" * 56
D = "sha256:74b9c3d6" + "0" * 56        # shares 7 chars with A and B
OUT = "sha256:99999999" + "1" * 56      # a run output
REFIMG = "sha256:55555555" + "2" * 56    # a reference's primary image


def _row(digest, name="x.png", media_type="image/png"):
    return {"digest": digest, "object_id": digest, "filename": name, "media_type": media_type, "size": 3}


ROWS = [_row(A, "a.png"), _row(B, "b.png"), _row(C, "c.png"), _row(OUT, "out.png"), _row(REFIMG, "ref.png")]


def _ok(data):
    return SimpleNamespace(ok=True, data=data, error=None)


def _fail(code, message, details=None):
    return SimpleNamespace(ok=False, data=None, error=SimpleNamespace(code=code, message=message, details=details or {}))


class FakeClient:
    def __init__(self, rows=ROWS):
        self.rows = rows
        self.shown: list[str] = []

        def show(project, ref):
            self.shown.append(ref)
            try:
                return _ok(dict(resolve_project_media(self.rows, project, ref)))
            except MediaIdError as exc:
                return _fail(exc.code, exc.message, {"kind": exc.kind, "matches": exc.matches, "total": exc.total})

        self.media = SimpleNamespace(show=show)
        self.runs = SimpleNamespace(
            show=lambda run: _ok({"task_ids": ["t1"]}) if run == "r1" else _fail("not_found", f"no run {run}"))
        self.tasks = SimpleNamespace(list_managed_outputs=lambda task: _ok([
            {"role": "result", "output_port": "image", "ordinal": 0, "digest": OUT, "run_id": "r1", "task_id": "t1"},
            {"role": "result", "output_port": "image", "ordinal": 1, "digest": C, "run_id": "r1", "task_id": "t1"},
        ]))
        self.references = SimpleNamespace(show=lambda project, ref: _ok({
            "reference_id": "ref-1", "name": "Presenter",
            "media_references": [{"association_id": "a", "media_id": REFIMG, "ordinal": 0, "is_primary": True},
                                 {"association_id": "b", "media_id": C, "ordinal": 1}],
        }) if ref == "Presenter" else _fail("not_found", "no reference"))


# -- display ----------------------------------------------------------------------------------

def test_short_ids_are_eight_hex_without_label_when_unique():
    assert short_media_ids([A, C, OUT]) == {A: "74b9c3d7", C: "1234abcd", OUT: "99999999"}


def test_short_ids_grow_on_collision_until_unique():
    shorts = short_media_ids([A, B, C])
    assert shorts[A] == "74b9c3d7a" and shorts[B] == "74b9c3d7b"
    assert shorts[C] == "1234abcd"
    assert len(set(shorts.values())) == 3


def test_short_ids_grow_with_longer_shared_prefix():
    x = "sha256:" + "ab" * 4 + "cd" * 28
    y = "sha256:" + "ab" * 4 + "cd" * 2 + "ef" + "00" * 25
    shorts = short_media_ids([x, y])
    assert shorts[x] == "abababab" + "cdcd" + "c"
    assert shorts[y] == "abababab" + "cdcd" + "e"


def test_short_ids_accept_spellings_and_ignore_duplicates_and_non_digests():
    shorts = short_media_ids([A.upper(), A.removeprefix("sha256:"), "not-a-digest", None])
    assert shorts == {A: "74b9c3d7"}


def test_short_media_id_uses_the_project_set_and_the_digest_itself():
    assert short_media_id(A, [A, B, C]) == "74b9c3d7a"
    assert short_media_id(A, [A]) == "74b9c3d7"
    assert short_media_id(A, [B, C]) == "74b9c3d7a"      # A counts even when the set omits it
    assert short_media_id(D, [A, B, C]) == "74b9c3d6"
    assert short_media_id("junk", [A]) is None


# -- resolver ---------------------------------------------------------------------------------

@pytest.mark.parametrize("ref", [
    C, C.removeprefix("sha256:"), C.upper(), "1234abcd", "sha256:1234abcd", "1234ABCD", "1234abcd00",
])
def test_resolver_accepts_digest_and_prefix_forms(ref):
    assert resolve_media_digest(FakeClient(), "demo", ref) == C
    record = resolve_media_ref(FakeClient(), "demo", ref)
    assert (record.digest, record.short_id, record.filename, record.media_type) == (C, "1234abcd", "c.png", "image/png")


def test_full_digest_needs_no_lookup():
    client = FakeClient()
    assert resolve_media_digest(client, "demo", A) == A and client.shown == []


@pytest.mark.parametrize("ref,expected", [
    ("run:r1", OUT), ("run:r1/image", OUT), ("run:r1/image#1", C), ("task:t1/image#0", OUT),
    ("ref:Presenter", REFIMG), ("ref:Presenter#1", C),
])
def test_resolver_accepts_handles(ref, expected):
    record = resolve_media_ref(FakeClient(), "demo", ref)
    assert record.digest == expected and record.source_handle == ref


def test_ambiguous_prefix_is_refused_listing_short_ids_and_filenames():
    with pytest.raises(MediaIdError) as caught:
        resolve_media_ref(FakeClient(), "demo", "74b9c3d7")
    assert caught.value.kind == "ambiguous" and caught.value.total == 2
    assert [m["short_id"] for m in caught.value.matches] == ["74b9c3d7a", "74b9c3d7b"]
    assert caught.value.matches[0]["digest"] == A and caught.value.matches[0]["filename"] == "a.png"
    text = str(caught.value)
    assert "74b9c3d7a  a.png" in text and "74b9c3d7b  b.png" in text
    assert "a" * 56 not in text      # the 64-hex digest is not shown to people


def test_miss_and_malformed_are_distinct_errors():
    with pytest.raises(MediaIdError) as miss:
        resolve_media_ref(FakeClient(), "demo", "ffffffff")
    with pytest.raises(MediaIdError) as malformed:
        resolve_media_ref(FakeClient(), "demo", "not a media id!")
    with pytest.raises(MediaIdError) as short:
        resolve_media_ref(FakeClient(), "demo", "1234ab")
    assert (miss.value.kind, malformed.value.kind, short.value.kind) == ("miss", "malformed", "too_short")
    assert miss.value.code == "not_found"
    assert "no media in project demo matches ffffffff" in str(miss.value)


def test_handle_miss_is_a_miss_and_bad_handle_shape_is_malformed():
    with pytest.raises(MediaIdError) as miss:
        resolve_media_ref(FakeClient(), "demo", "run:nope")
    assert miss.value.kind == "miss"
    with pytest.raises(MediaIdError) as bad:
        resolve_media_ref(FakeClient(), "demo", "run:bad id/")
    assert bad.value.kind == "malformed"
    with pytest.raises(MediaIdError) as empty:
        resolve_media_ref(FakeClient(), "demo", "  ")
    assert empty.value.kind == "empty"


# -- never persist a prefix or a handle -------------------------------------------------------

@pytest.mark.parametrize("ref", ["1234abcd", "sha256:1234abcd", C.upper(), "run:r1#1", "task:t1/image", "ref:Presenter"])
def test_resolver_always_returns_the_canonical_full_digest(ref):
    out = resolve_media_digest(FakeClient(), "demo", ref)
    assert resolve_media_ref(FakeClient(), "demo", ref).digest == out
    assert media_ids.canonical_digest(out) == out and len(out) == len("sha256:") + 64


def test_a_prefix_returned_by_a_client_is_never_passed_through():
    class Prefixing(FakeClient):
        def __init__(self):
            super().__init__()
            self.media = SimpleNamespace(show=lambda project, ref: _ok({"digest": "74b9c3d7", "object_id": "74b9c3d7"}))

    with pytest.raises(MediaIdError):
        resolve_media_ref(Prefixing(), "demo", "74b9c3d7")


def test_require_canonical_digest_guard():
    assert require_canonical_digest(A.upper()) == A
    for bad in ("74b9c3d7", "sha256:74b9c3d7", "run:r1", "ref:x", None, ""):
        with pytest.raises(MediaIdError):
            require_canonical_digest(bad)


def test_resolve_media_id_is_the_same_resolver():
    assert resolve_media_id(FakeClient(), "demo", "ref:Presenter") == REFIMG
    assert resolve_media_id(FakeClient(), "demo", "1234abcd") == C


# -- normalisation ----------------------------------------------------------------------------

@pytest.mark.parametrize("typed", ["  1234ABCD  ", "1234abcd.", "1234abcd,", "(1234abcd)", "1234abcd\u2026", "1234abcd...", "'1234abcd'"])
def test_text_is_normalised_before_matching(typed):
    assert normalize_media_ref(typed) == "1234abcd"
    assert resolve_media_digest(FakeClient(), "demo", typed) == C


def test_handles_keep_their_case():
    assert normalize_media_ref(" ref:My Name#1 ") == "ref:My Name#1"


# -- classification ---------------------------------------------------------------------------

@pytest.mark.parametrize("row,expected", [
    ({"media_type": "image/png"}, True), ({"media_type": "video/mp4"}, True), ({"media_type": "audio/wav"}, True),
    ({"media_type": "IMAGE/JPEG"}, True), ({"media_type": "image/png", "role": "mask"}, True),
    ({"media_type": "image/png", "role": "thumbnail"}, False), ({"media_type": "image/png", "relation": "derived"}, False),
    ({"media_type": "application/json"}, False), ({"media_type": "application/zip"}, False),
    ({"media_type": "text/plain"}, False), ({"media_type": "text/x-python"}, False),
    ({"media_type": ""}, False), ({"media_type": None}, False), ({}, False), (None, False),
])
def test_listed_by_default_decides_by_media_type_and_artefact_role(row, expected):
    assert listed_by_default(row) is expected


def test_listed_by_default_never_blocks_resolution():
    rows = [_row(C, "log.json", "application/json")]
    assert listed_by_default(rows[0]) is False
    assert resolve_media_digest(FakeClient(rows), "demo", "1234abcd") == C


# -- write boundary: every write path we own refuses a prefix or handle -----------------------

class _Transport:
    def __init__(self):
        self.sent = []

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.sent.append((name, args, kwargs))
            return {"ok": True}
        return call


WRITES = [
    ("references.create", lambda t, m: RemoteReferences(t).create(project="demo", name="n", media_id=m)),
    ("references.associate", lambda t, m: RemoteReferences(t).associate(None, "r", media_id=m)),
    ("shots.add_item", lambda t, m: RemoteShots(t).add_item("demo", "s", media_id=m)),
]


@pytest.mark.parametrize("name,write", WRITES, ids=[w[0] for w in WRITES])
@pytest.mark.parametrize("bad", ["1234abcd", "sha256:1234abcd", "run:r1", "ref:Presenter", "task:t1/image#1"])
def test_write_paths_refuse_prefixes_and_handles(name, write, bad):
    transport = _Transport()
    result = write(transport, bad)
    assert not result.ok
    assert not any(a for a in transport.sent if "create_project_reference" in a[0] or "associate_reference" in a[0] or "add_shot_item" in a[0])


@pytest.mark.parametrize("name,write", [WRITES[0], WRITES[2]], ids=["references.create", "shots.add_item"])
def test_write_paths_store_the_canonical_digest(name, write):
    transport = _Transport()
    write(transport, C.upper())
    stored = [a for a in transport.sent if a[0] in ("create_project_reference", "add_shot_item")][0]
    assert C in repr(stored) and C.upper() not in repr(stored)
