"""``timelines show`` prints each clip's short media id and a shortened key for a key that embeds a digest.

Display only: the stored key and the full digest stay as written (``--json`` keeps the digest)."""
from __future__ import annotations

import copy
import re

from astrid.packs.timeline.cli_show import at_detail
from astrid.sdk.media_display import bundle_media_shorts, short_key
from astrid.sdk.timeline_address import describe_found, describe_target, find, resolve
from astrid.sdk.timeline_checkout import Checkout
from astrid.sdk.timeline_cuts import build_cut_table, cut_table_payload, render_cut_table
from astrid.sdk.timeline_views import render_at, render_clips

from tests.sdk.test_timeline_show_views import bundle

HEX = "40da36c6" + "5" * 56
SIBLING = "40da36c6" + "5" * 8 + "6" * 48
KEY = f"initial-{HEX}"
SHORT_KEY = "initial-40da36c6"
FULL = re.compile(r"[0-9a-f]{64}")


VARIANT = "9e1b07aa" + "7" * 56  # a Runtime-made key digest that is not the media's


def document(*, sibling=False, key=KEY):
    doc = copy.deepcopy(bundle())
    for shot in doc["shots"].values():
        internal = shot["internal_timeline"]
        for clip in internal["clips"]:
            if clip.get("asset") == "P":
                clip["asset"] = key
        assets = internal["registry"]["assets"]
        assets[key] = {"media_id": f"sha256:{HEX}", "content_sha256": HEX, "type": "image/png"}
        del assets["P"]
        if sibling:
            assets["other"] = {"media_id": f"sha256:{SIBLING}", "content_sha256": SIBLING, "type": "image/png"}
    return doc


def test_short_key_shortens_only_a_whole_embedded_digest():
    assert short_key(KEY) == SHORT_KEY
    assert short_key(f"media-sha256-{HEX}-2") == "media-40da36c6-2"
    assert short_key("BROOM") == "BROOM"
    assert short_key("x" + "a" * 70) == "x" + "a" * 70  # a longer hex run is not a digest
    assert len(KEY) == 72 and len(short_key(KEY)) == 16


def test_bundle_media_shorts_grow_within_the_timeline():
    assert list(bundle_media_shorts(document()).values()) == ["40da36c6"]
    grown = bundle_media_shorts(document(sibling=True))
    assert grown[f"sha256:{HEX}"] == HEX[:17]


def test_clips_view_shows_short_key_and_short_media_id():
    out = render_clips(document(), {"A", "B"})
    assert "media 40da36c6" in out and SHORT_KEY not in out
    assert FULL.search(out) is None and KEY not in out


def test_cut_table_shows_short_media_id_and_json_keeps_the_digest():
    doc = document()
    table = build_cut_table(doc)
    text = render_cut_table(table)
    assert "media 40da36c6" in text and SHORT_KEY not in text
    assert FULL.search(text) is None and KEY not in text
    rows = cut_table_payload(doc, table)["rows"]
    assert {row["media_id"] for row in rows if row["asset"] == KEY} == {f"sha256:{HEX}"}
    assert {row["asset"] for row in rows if row["media_id"]} == {KEY}  # stored key untouched


def test_at_detail_shows_short_media_id():
    out = at_detail(document(), 1.0)
    assert "media 40da36c6" in out and SHORT_KEY not in out
    assert FULL.search(out) is None


def test_clip_address_view_shows_short_media_id():
    tl = Checkout(document())
    tl.resolve()
    clip = next(c for c in tl.clips() if c.asset == KEY)
    out = describe_target(tl, resolve(tl, clip.address))
    assert f"asset   {SHORT_KEY}" in out and "media 40da36c6" in out
    assert FULL.search(out) is None


def test_asset_address_view_and_display_key_resolve_to_the_stored_key():
    tl = Checkout(document())
    tl.resolve()
    target = resolve(tl, SHORT_KEY, prefer="thing")  # the displayed key names the stored one
    assert target.kind == "asset" and target.address == KEY
    out = describe_target(tl, target)
    assert out.splitlines()[0].startswith(f"{SHORT_KEY} · image/png") and "media 40da36c6" in out
    assert FULL.search(out.splitlines()[0]) is None


def test_find_asset_lists_short_key_and_media_id():
    tl = Checkout(document())
    tl.resolve()
    out = "\n".join(describe_found(tl, find(tl, asset=SHORT_KEY)))
    assert f"asset  {SHORT_KEY}" in out and "media 40da36c6" in out
    assert FULL.search(out) is None


def test_clip_lines_never_show_a_key_digest_that_is_not_the_media_id():
    """A Runtime key like initial-<variant digest> shortened beside the media id reads as a second
    media id that resolves to nothing; clip lines show the media id only."""
    doc = document(key=f"initial-{VARIANT}")
    table = build_cut_table(doc)
    for out in (render_clips(doc, {"A", "B"}), render_cut_table(table), at_detail(doc, 1.0)):
        assert "media 40da36c6" in out
        assert "9e1b07aa" not in out and FULL.search(out) is None
    rows = cut_table_payload(doc, table)["rows"]
    assert {row["asset"] for row in rows if row["media_id"]} == {f"initial-{VARIANT}"}  # stored key untouched


def test_clip_lines_keep_a_readable_key():
    doc = document(key="s02-take")
    assert "s02-take  media 40da36c6" in render_clips(doc, {"A", "B"})
    assert "s02-take media 40da36c6" in render_cut_table(build_cut_table(doc))


def test_at_view_shows_the_media_id_not_the_stored_key():
    doc = document(key=f"initial-{VARIANT}")
    out = render_at(doc, build_cut_table(doc), 1.0)
    assert "media 40da36c6" in out
    assert "9e1b07aa" not in out and FULL.search(out) is None
