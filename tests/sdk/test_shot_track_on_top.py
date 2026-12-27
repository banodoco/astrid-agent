"""A visual track created inside a shot for an added take must draw above the shot's picture.

Visual tracks render in reversed array order (earlier rows paint on top), and ``track.create``
appends, so before this fix a take added on a new shot track (``_AddedShot.add(..., track="V2")``)
rendered underneath the shot's own V1 footage and never showed in renders.
"""

from astrid.sdk.timeline.lookup import _LookupMixin


class _Shots(_LookupMixin):
    def __init__(self, tracks):
        self.bundle = {"shots": {"cut-s05": {"internal_timeline": {"tracks": tracks, "clips": []}}}}

    def tracks(self):
        return [row["id"] for row in self.bundle["shots"]["cut-s05"]["internal_timeline"]["tracks"]]


def _row(track_id, kind="visual"):
    return {"id": track_id, "kind": kind, "label": track_id}


def test_new_shot_visual_track_moves_above_the_shots_picture():
    shots = _Shots([_row("V1"), _row("A1", "audio"), _row("V2")])
    shots._place_new_shot_track_on_top("cut-s05", "V2")
    assert shots.tracks() == ["V2", "V1", "A1"]


def test_track_already_on_top_keeps_its_place():
    shots = _Shots([_row("V2"), _row("V1")])
    shots._place_new_shot_track_on_top("cut-s05", "V2")
    assert shots.tracks() == ["V2", "V1"]


def test_only_visual_track_and_unknown_track_change_nothing():
    shots = _Shots([_row("A1", "audio"), _row("V1")])
    shots._place_new_shot_track_on_top("cut-s05", "V1")
    assert shots.tracks() == ["A1", "V1"]
    shots._place_new_shot_track_on_top("cut-s05", "V9")
    assert shots.tracks() == ["A1", "V1"]
