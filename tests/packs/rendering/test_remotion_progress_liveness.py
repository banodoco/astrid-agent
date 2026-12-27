from __future__ import annotations

import json
import os
import time

from astrid.packs.rendering.rendering.renderers.remotion.progress import (
    RemotionProgressRelay,
)


def test_relay_publishes_frames_and_touches_liveness(tmp_path) -> None:
    log, progress, live = tmp_path / "log", tmp_path / ".astrid-progress.json", tmp_path / "live"
    log.write_text("Rendered 5/100, time remaining: 1m 2s\n")
    relay = RemotionProgressRelay(log, progress_path=progress, liveness_path=live)
    relay.poll()
    assert json.loads(progress.read_text())["current"] == 5
    first = live.stat().st_mtime_ns
    time.sleep(0.02)
    with log.open("a") as handle:
        handle.write("Rendered 6/100")  # no frame advance parse needed; growth is liveness
    relay.poll()
    assert live.stat().st_mtime_ns > first


def test_relay_liveness_without_host_progress_path(tmp_path) -> None:
    log, live = tmp_path / "log", tmp_path / "live"
    log.write_text("Bundling 40%\n")
    with RemotionProgressRelay(log, liveness_path=live) as relay:
        relay.poll()
    assert live.exists()


def test_relay_parses_carriage_return_redraws(tmp_path) -> None:
    log, progress = tmp_path / "log", tmp_path / ".astrid-progress.json"
    log.write_text("Rendered 1/10\rRendered 4/10\r")
    RemotionProgressRelay(log, progress_path=progress).poll()
    assert json.loads(progress.read_text())["current"] == 4
