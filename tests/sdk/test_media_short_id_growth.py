"""The short id on a resolved ``MediaRef`` grows when the resolver has the project's digests."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from astrid.sdk.media_ids import resolve_media_ref
from astrid.sdk.media_handles import resolve_media_handle

from tests.sdk.test_media_ids import D1, D2, D3, _Transport, _media


@pytest.fixture
def client():
    return SimpleNamespace(media=_media(_Transport()))


def test_media_show_carries_the_short_id_grown_against_the_project(client):
    shown = client.media.show("demo", D1[7:])
    assert shown.data["short_id"] == D1[7:7 + 9]  # D1/D2 share 8 hex, then differ
    assert client.media.show("demo", "1234abcd").data["short_id"] == "1234abcd"
    assert shown.data["digest"] == D1  # the full digest stays on the row


def test_resolved_ref_short_id_grows_for_a_sibling_prefix(client):
    ref = resolve_media_ref(client, "demo", D1)
    assert ref.digest == D1 and ref.short_id == D1[7:16]
    assert resolve_media_ref(client, "demo", D2[7:16]).short_id == D2[7:16]
    assert resolve_media_ref(client, "demo", "1234abcd").short_id == "1234abcd"


def test_resolved_ref_short_id_is_8_when_the_row_has_no_project_view():
    row = {"digest": D1, "filename": "a.png", "media_type": "image/png"}
    plain = SimpleNamespace(media=SimpleNamespace(show=lambda project, ref: SimpleNamespace(ok=True, data=row)))
    assert resolve_media_ref(plain, "demo", D1[7:16]).short_id == D1[7:15]


def test_handle_resolution_grows_the_short_id_but_does_not_store_it(client):
    out: dict[str, str] = {}
    descriptor, lineage = resolve_media_handle(client, "demo", D1, short_id_out=out)
    assert out == {"short_id": D1[7:16]}
    assert "short_id" not in descriptor and "short_id" not in lineage  # display only, never stored
    descriptor, _ = resolve_media_handle(client, "demo", D3)
    assert "short_id" not in descriptor
