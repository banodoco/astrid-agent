"""A new track created inside a shot in the same commit as the shot's picture
must sit above that picture. This drives the real `Shot.add` path (not only
the placement helper on a fake object) through a real commit and proves the
commit is accepted and the shot's tracks read ['V2', 'V1'] afterwards.
"""

import subprocess

from astrid.sdk.timeline import Timeline
from tests.timeline.test_audio_import_runtime import realm, session_for  # noqa: F401


def test_new_shot_track_sits_above_picture_after_real_commit(tmp_path, realm):
    service, writer, candidate = realm
    session = session_for(service, writer, candidate, tmp_path / "outbox.json")
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    for path, color in ((a, "red"), (b, "blue")):
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
             f"color={color}:s=32x32:r=30:d=4", "-pix_fmt", "yuv420p", str(path)],
            check=True,
        )

    def build(timeline):
        shot = timeline.add_shot("S", at=0, duration=2, id="s1")
        shot.add(a, at=0, hold=2, id="base")
        shot.add(b, at=0, hold=2, track="V2", id="take")

    timeline = Timeline.open(
        candidate["project_id"], candidate["timeline_id"],
        client=session.client, outbox_path=tmp_path / "outbox.json",
    )
    result = timeline.commit(build, label="take")
    assert result["receipt"]["receipt_id"]

    fresh = Timeline.open(
        candidate["project_id"], candidate["timeline_id"],
        client=session.client, outbox_path=tmp_path / "outbox.json",
    ).bundle
    tracks = fresh["shots"]["s1"]["internal_timeline"]["tracks"]
    assert [track["id"] for track in tracks] == ["V2", "V1"]
    assert [track["kind"] for track in tracks] == ["visual", "visual"]
