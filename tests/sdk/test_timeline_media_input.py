"""Media placed within a shot, or swapped, takes any media id form and stores only the canonical digest."""
from __future__ import annotations

import pytest

from astrid.sdk.timeline import edits, media_swap
from astrid.sdk.timeline._common import TimelineEditError
from astrid.sdk.timeline_checkout import Checkout

from tests.sdk.test_timeline_checkout import bundle

HEX = "74b9c3d7" + "a" * 56
DIGEST = f"sha256:{HEX}"


@pytest.fixture
def tl():
    return Checkout(bundle())


def register(tl, asset, **kw):
    shot = tl._shot_ids()[0]
    key = tl._register_asset(shot, asset, **kw)
    return tl._registry(shot)[key], key


def test_dict_entry_with_a_bare_digest_is_stored_canonical(tl):
    entry, key = register(tl, {"key": "BROOM", "media_id": HEX.upper(), "type": "image/png"})
    assert key == "BROOM"
    assert entry["media_id"] == DIGEST
    assert entry["content_sha256"] == HEX  # the readers' registry spelling


def test_dict_entry_with_a_short_id_resolves_through_the_shared_resolver(tl, monkeypatch):
    seen = []

    def resolve(project, handle, **_kw):
        seen.append(handle)
        return {"key": "x", "media_id": DIGEST, "content_sha256": HEX, "type": "image/png"}

    monkeypatch.setattr(edits._store, "resolve_handle_entry", resolve)
    entry, _ = register(tl, {"key": "BROOM", "media_id": "74b9c3d7", "type": "image/png"})
    assert seen == ["74b9c3d7"]
    assert entry["media_id"] == DIGEST and entry["content_sha256"] == HEX


def test_dict_entry_with_a_run_handle_in_content_sha256_resolves_too(tl, monkeypatch):
    monkeypatch.setattr(edits._store, "resolve_handle_entry",
                        lambda project, handle, **_kw: {"key": "x", "media_id": DIGEST})
    entry, _ = register(tl, {"key": "BROOM", "media_id": DIGEST, "content_sha256": "run:r1/video#0"})
    assert entry["media_id"] == DIGEST and entry["content_sha256"] == HEX


def test_nothing_that_is_not_a_full_digest_is_ever_written(tl, monkeypatch):
    monkeypatch.setattr(edits._store, "resolve_handle_entry", lambda project, handle, **_kw: {"media_id": "74b9c3d7"})
    shot = tl._shot_ids()[0]
    before = dict(tl._registry(shot))
    with pytest.raises(TimelineEditError, match="only a canonical sha256"):
        tl._register_asset(shot, {"key": "BROOM", "media_id": "74b9c3d7"})
    assert tl._registry(shot) == before


def test_swap_identity_is_the_one_canonical_digest():
    assert media_swap._object_id({"media_id": HEX.upper(), "content_sha256": DIGEST}) == DIGEST
    for bad in ({"media_id": "74b9c3d7"}, {"media_id": DIGEST, "content_sha256": "74b9c3d7"},
                {"media_id": DIGEST, "digest": "sha256:" + "b" * 64}, {}):
        with pytest.raises(ValueError, match="one consistent immutable object identity"):
            media_swap._object_id(bad)


def test_native_binding_refuses_a_prefix():
    from astrid.sdk.timeline import native_occurrence_media_commands as native
    from astrid.sdk.timeline._command_state import CommandError

    pin = {"object_id": DIGEST, "generation_id": "g", "variant_id": "v"}
    assert native._binding(pin, "image")["media_id"] == DIGEST
    with pytest.raises(CommandError, match="only a canonical sha256"):
        native._binding({**pin, "object_id": "74b9c3d7"}, "image")


def test_new_keys_from_a_digest_named_file_use_the_short_form(tl, tmp_path, monkeypatch):
    source = tmp_path / f"initial-{HEX}.png"
    source.write_bytes(b"x")
    monkeypatch.setattr(edits._store, "import_media", lambda path, project: {
        "media_id": DIGEST, "content_sha256": HEX, "type": "image/png"})
    _, key = register(tl, str(source))
    assert key == "initial-74b9c3d7"
