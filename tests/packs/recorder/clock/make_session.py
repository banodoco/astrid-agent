"""Make `session.webm` and `session.json`, the real recording the clock tests read.

A twenty-minute, 30 fps WebM of black frames made by ffmpeg, with a white frame
at each card change, as a recording of a screen that flashes when the card changes
would have. The file's own clock runs 200 ppm fast against the wall clock and its
first frame was captured 640 ms after `start()`; the card times in wall
milliseconds follow from that. An independent read of the finished file (ffprobe
timestamps, decoded brightness) gives the media second of every white frame and
the measured length, and those are what `session.json` keeps and the tests hold
the clock module to. The module never sees the file.

Run from this folder with ffmpeg and ffprobe on the PATH:  python3 make_session.py
"""
import hashlib
import json
import subprocess

STARTED_MS = 12000.0
START_OFFSET_MS = 640.0
DRIFT_PPM = 200
DURATION_S = 1200
FPS = 30
RATE = 1 + DRIFT_PPM * 1e-6
PLANNED_S = [round(5 + i * 29.3 + ((i * 7) % 5) * 0.31, 3) for i in range(39)]

flash_frames = [round(s * FPS) for s in PLANNED_S]
enable = "+".join(f"between(t,{(f - 0.5) / FPS:.5f},{(f + 0.5) / FPS:.5f})" for f in flash_frames)
source = f"color=c=black:s=64x36:r={FPS}:d={DURATION_S},drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:enable='{enable}',mpdecimate=max=29"
subprocess.run(
    ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", source, "-an", "-fps_mode", "vfr", "-c:v", "libvpx",
     "-b:v", "20k", "-g", "900", "-deadline", "realtime", "-cpu-used", "8", "-threads", "2", "session.webm"],
    check=True,
)


def run(*args):
    return subprocess.run(args, check=True, capture_output=True).stdout


length = float(run("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", "session.webm"))
times = [float(t) for t in run("ffprobe", "-v", "error", "-select_streams", "v", "-show_entries",
                               "frame=pts_time", "-of", "csv=p=0", "session.webm").split()]
levels = run("ffmpeg", "-v", "error", "-i", "session.webm", "-fps_mode", "passthrough", "-vf", "scale=1:1,format=gray", "-f", "rawvideo", "-")
assert len(levels) == len(times), (len(levels), len(times))
flashes = [t for t, level in zip(times, levels) if level > 128]
assert len(flashes) == len(PLANNED_S), len(flashes)

start_wall = STARTED_MS + START_OFFSET_MS
digest = hashlib.sha256(open("session.webm", "rb").read()).hexdigest()
json.dump(
    {
        "sha256": digest,
        "startedMs": STARTED_MS,
        "startOffsetMs": START_OFFSET_MS,
        "driftPpm": DRIFT_PPM,
        "fps": FPS,
        "lengthS": length,
        "cards": [
            {"id": f"card-{i}", "wallMs": round(start_wall + s * 1000 / RATE, 3), "flashS": flash}
            for i, (s, flash) in enumerate(zip(PLANNED_S, flashes))
        ],
    },
    open("session.json", "w"),
    indent=1,
)
print(len(times), "frames,", length, "s,", len(flashes), "flashes")
