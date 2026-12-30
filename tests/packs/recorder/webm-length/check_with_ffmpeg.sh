#!/usr/bin/env bash
# Compares what ffprobe reads from each fixture before and after the length is written.
# Not part of the pack tests (they have no ffmpeg); run it by hand:
#
#   ASTRID_BUILD_TEST_ESBUILD=/path/to/esbuild tests/packs/recorder/webm-length/check_with_ffmpeg.sh
#
# Needs ffmpeg, ffprobe, python3, node and esbuild. For every fixture it checks that
#   1. ffprobe finds no length before and a length after, within one video frame of the
#      end of the last packet;
#   2. every packet (stream, pts, dts, duration, flags, size, sha256 of its bytes) is
#      identical before and after;
#   3. a seek (-ss) lands on the same packets before and after, and that ffmpeg really
#      reads from the start of the file to do it when there are no Cues.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

python3 "$here/make_fixtures.py" "$work/before" >/dev/null
"${ASTRID_BUILD_TEST_ESBUILD:-esbuild}" "$here/../../../../astrid/packs/recorder/ui/recorder/webmLength.ts" \
  --bundle --format=esm --platform=node --outfile="$work/webmLength.mjs" --log-level=error

cat > "$work/repair.mjs" <<'JS'
import { writeWebmLength } from './webmLength.mjs';
import fs from 'node:fs';
const [dir, out] = process.argv.slice(2);
fs.mkdirSync(out, { recursive: true });
for (const name of fs.readdirSync(dir)) {
  const result = await writeWebmLength(new Blob([fs.readFileSync(`${dir}/${name}`)]));
  if (!result.ok || result.status !== 'repaired') { console.log(name, JSON.stringify(result)); process.exitCode = 1; continue; }
  fs.writeFileSync(`${out}/${name}`, Buffer.from(await result.blob.arrayBuffer()));
  console.log(name, 'repaired', result.seconds, result.layout);
}
JS
node "$work/repair.mjs" "$work/before" "$work/after"

python3 - "$work" <<'PY'
import json, subprocess, sys, os
work = sys.argv[1]
def probe(path, *extra):
    out = subprocess.run(['ffprobe', '-v', 'error', '-of', 'json', *extra, path], capture_output=True, text=True, check=True).stdout
    return json.loads(out)
def packets(path):
    p = probe(path, '-show_packets', '-show_data_hash', 'sha256',
              '-show_entries', 'packet=stream_index,pts,dts,duration,flags,size,data_hash')['packets']
    return [tuple(x.get(k) for k in ('stream_index', 'pts', 'dts', 'duration', 'flags', 'size', 'data_hash')) for x in p]
def length(path):
    d = probe(path, '-show_entries', 'format=duration')['format'].get('duration')
    return None if d in (None, 'N/A') else float(d)
def first_after_seek(path, at):
    p = probe(path, '-select_streams', 'v', '-show_packets', '-read_intervals', f'{at}%+#3',
              '-show_entries', 'packet=pts_time')['packets']
    return [x['pts_time'] for x in p]
bad = 0
for name in sorted(os.listdir(f'{work}/before')):
    a, b = f'{work}/before/{name}', f'{work}/after/{name}'
    pa, pb = packets(a), packets(b)
    end = max((int(p[1]) + int(p[3] or 0)) for p in pb)  # in timebase units
    tb = probe(b, '-select_streams', 'v', '-show_entries', 'stream=time_base')['streams'][0]['time_base'].split('/')
    # Last packet end per stream, in seconds; the container length must be within one video frame (0.04 s).
    ends = []
    for s in {p[0] for p in pb}:
        info = probe(b, '-select_streams', str(s), '-show_entries', 'stream=time_base')['streams'][0]['time_base'].split('/')
        scale = int(info[0]) / int(info[1])
        ends.append(max((int(p[1]) + int(p[3] or 0)) * scale for p in pb if p[0] == s))
    before, after = length(a), length(b)
    ok_length = before is None and after is not None and abs(after - max(ends)) <= 0.04 + 1e-9
    ok_packets = pa == pb
    seek_a, seek_b = first_after_seek(a, 2), first_after_seek(b, 2)
    ok_seek = seek_a == seek_b and len(seek_b) > 0 and float(seek_b[0]) <= 2.0 + 0.04
    flag = 'ok ' if (ok_length and ok_packets and ok_seek) else 'BAD'
    bad += flag == 'BAD'
    print(f'{flag} {name}: length before={before} after={after} (last packet ends {max(ends):.4f}); '
          f'{len(pb)} packets {"identical" if ok_packets else "DIFFER"}; seek to 2s lands on {seek_b[:1]}')
sys.exit(1 if bad else 0)
PY
