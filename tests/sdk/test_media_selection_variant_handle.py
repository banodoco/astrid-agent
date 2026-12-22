"""Plan 80 IP-1: ``media_add._selection`` accepts a ``variant:<id>`` handle or an import result.

The card asks ``media_add._selection`` to accept the result of
:meth:`RemoteMedia.import_media_file`, or a ``variant:<id>`` handle, and place
it. Both resolve to the same immutable catalog selection the local-file and
``sha256:`` handle paths already produce, verified by the Runtime.

Each test drives ``_selection`` with a fake transport, so it proves the pin
resolution and the Runtime verification without a real stack.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from astrid.sdk.timeline import media_add
from astrid.sdk.timeline._common import TimelineEditError

DIGEST = "sha256:" + "a" * 64
SELECTION = {
    "asset": "var-1",
    "generation_id": "gen-1",
    "variant_id": "var-1",
    "object_id": DIGEST,
    "catalog_digest": DIGEST,
}


class _Transport:
    def __init__(self) -> None:
        self.selection_reads: list[dict] = []
        self.verified: list[dict] = []

    def list_generations(self, project, **kwargs):
        return [{"generation_id": "gen-1"}], None

    def list_variants(self, generation, **kwargs):
        if generation != "gen-1":
            return [], None
        return [{"generation_id": "gen-1", "variant_id": "var-1", "object_id": DIGEST}], None

    def get_project_media_selection(self, project, selectors):
        self.selection_reads.append(dict(selectors))
        return dict(SELECTION)

    def get_project_verified_media(self, project, selection):
        self.verified.append(dict(selection))
        return {"selection": copy.deepcopy(selection), "media_type": "image/png"}


def _session(transport):
    return SimpleNamespace(
        client=SimpleNamespace(_remote=SimpleNamespace(_transport=transport)),
        project_id="p",
    )


def test_variant_handle_resolves_to_the_catalog_selection() -> None:
    transport = _Transport()
    pin, verified = media_add._selection(_session(transport), {}, "variant:var-1")
    assert pin == SELECTION
    assert transport.selection_reads == [
        {"asset": "var-1", "generation_id": "gen-1", "variant_id": "var-1"}
    ]
    assert verified["media_type"] == "image/png"


def test_import_media_file_result_places_by_its_variant() -> None:
    transport = _Transport()
    source = {
        "object_id": DIGEST,
        "digest": DIGEST,
        "filename": "clip.png",
        "generation_id": "gen-1",
        "variant_id": "var-1",
        "placeable": True,
    }
    pin, _ = media_add._selection(_session(transport), {}, source)
    assert pin == SELECTION


def test_unknown_variant_handle_is_refused() -> None:
    transport = _Transport()
    with pytest.raises(TimelineEditError, match="unknown variant handle"):
        media_add._selection(_session(transport), {}, "variant:nope")
    assert transport.selection_reads == []
