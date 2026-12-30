#!/usr/bin/env python3
"""Makes the small WebM recordings the length tests read, with ffmpeg.

    python3 make_fixtures.py OUTDIR            # the .webm files, for check_with_ffmpeg.sh
    python3 make_fixtures.py OUTDIR --module   # and rewrites ../webmFixtures.ts

ffmpeg is the only tool needed besides Python. The recordings are 3 seconds of a
64x48 test picture at 25 fps (VP8, one key frame a second) and a 440 Hz tone
(Opus), a cluster a second:

  live-clusters.webm       ffmpeg's live style, as a browser records it: `-live 1`,
                           the Segment's size unknown, no Duration and no Cues, a
                           Void in the header, three clusters of known size.
  live-unknown-sizes.webm  the same file with every Cluster's size set to unknown,
                           as a browser writing to a pipe leaves them.
  odd-timescale.webm       the same frames with a time scale of 40000 ns (25 ticks
                           to the millisecond) and unknown cluster sizes.
  cues-no-duration.webm    an ordinary ffmpeg file (known sizes, SeekHead, Cues at
                           the end) whose Duration was turned into a Void inside
                           Info, so the length is missing and the Cues' positions
                           must be kept right.
  cues-no-void.webm        the same with the header's Void taken out (every stored
                           position and the Segment size moved back to match), so
                           there is nothing to absorb the new bytes and every
                           cluster has to move.
"""
import base64, os, subprocess, sys

INPUTS = ['-f', 'lavfi', '-i', 'testsrc2=size=64x48:rate=25',
          '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000', '-t', '3']
CODECS = ['-c:v', 'libvpx', '-b:v', '20k', '-g', '25', '-c:a', 'libopus', '-b:a', '16k',
          '-cluster_time_limit', '1000']
LIVE = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y'] + INPUTS + CODECS + ['-f', 'webm', '-live', '1']
PLAIN = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y'] + INPUTS + CODECS + ['-f', 'webm']

SEGMENT, INFO, CLUSTER, TIMECODE_SCALE, DURATION = 0x18538067, 0x1549A966, 0x1F43B675, 0x2AD7B1, 0x4489
CLUSTER_TIME, SIMPLE_BLOCK = 0xE7, 0xA3


def header(d, p):
    """(id, data start, size or None for unknown) of the element at p."""
    n = 1
    while not d[p] >> (8 - n) & 1: n += 1
    ident = int.from_bytes(d[p:p + n], 'big')
    q = p + n
    m = 1
    while not d[q] >> (8 - m) & 1: m += 1
    value = int.from_bytes(d[q:q + m], 'big') & ((1 << (7 * m)) - 1)
    return ident, q + m, (None if value == (1 << (7 * m)) - 1 else value), n, m


def children(d, start, end):
    p = start
    while p < end:
        ident, data, size, n, m = header(d, p)
        stop = end if size is None else data + size
        yield ident, p, data, stop, m
        p = stop


def size_bytes(n, width=None):
    width = width or next(w for w in range(1, 9) if n < (1 << (7 * w)) - 1)
    return ((1 << (7 * width)) | n).to_bytes(width, 'big')


def uint_bytes(v, width):
    return v.to_bytes(width, 'big')


def element(ident, data):
    return ident.to_bytes((ident.bit_length() + 7) // 8, 'big') + size_bytes(len(data)) + data


def segment_of(d):
    for ident, p, data, stop, m in children(d, 0, len(d)):
        if ident == SEGMENT: return p, data, len(d) if stop > len(d) else stop
    raise SystemExit('no segment')


def unknown_cluster_sizes(d):
    out = bytearray(d)
    _, data, end = segment_of(d)
    for ident, p, dstart, stop, m in children(d, data, end):
        if ident == CLUSTER:
            at = dstart - m
            out[at:dstart] = bytes([0xFF >> (m - 1)]) + b'\xff' * (m - 1)
    return bytes(out)


def rescale(d, factor, scale_ns):
    """Same frames, a time scale of scale_ns: every tick count times `factor`."""
    _, data, end = segment_of(d)
    head = bytearray(d[:data])
    body = bytearray()
    for ident, p, dstart, stop, m in children(d, data, end):
        piece = d[p:stop]
        if ident == INFO:
            for cid, cp, cd, cs, cm in children(d, dstart, stop):
                if cid == TIMECODE_SCALE:  # keep the field 3 bytes wide, so nothing moves
                    d_ = bytearray(d)
                    d_[cd:cs] = uint_bytes(scale_ns, cs - cd)
                    piece = bytes(d_[p:stop])
        elif ident == CLUSTER:
            inner = b''
            for cid, cp, cd, cs, cm in children(d, dstart, stop):
                if cid == CLUSTER_TIME:
                    inner += element(cid, uint_bytes(int.from_bytes(d[cd:cs], 'big') * factor, 4))
                elif cid == SIMPLE_BLOCK:
                    track_len = 1
                    rel = int.from_bytes(d[cd + track_len:cd + track_len + 2], 'big', signed=True) * factor
                    assert -32768 <= rel < 32768, rel
                    blk = d[cd:cd + track_len] + rel.to_bytes(2, 'big', signed=True) + d[cd + track_len + 2:cs]
                    inner += element(cid, blk)
                else:
                    inner += d[cp:cs]
            piece = (CLUSTER.to_bytes(4, 'big') + b'\x01\xff\xff\xff\xff\xff\xff\xff' + inner)
        body += piece
    return bytes(head) + bytes(body)


def drop_duration(d):
    """Duration -> a Void of the same size, inside Info."""
    out = bytearray(d)
    _, data, end = segment_of(d)
    for ident, p, dstart, stop, m in children(d, data, end):
        if ident == INFO:
            for cid, cp, cd, cs, cm in children(d, dstart, stop):
                if cid == DURATION:
                    total = cs - cp
                    out[cp:cs] = b'\xec' + size_bytes(total - 2, 1) + bytes(total - 2)
                    return bytes(out)
    raise SystemExit('no Duration to drop')


SEEK_HEAD, SEEK, SEEK_POSITION, CUES, CUE_POINT, CUE_POSITIONS, CUE_CLUSTER_POSITION, VOID = (
    0x114D9B74, 0x4DBB, 0x53AC, 0x1C53BB6B, 0xBB, 0xB7, 0xF1, 0xEC)


def drop_head_void(d):
    """Removes the first Void in the header; positions and the Segment size follow, at their own widths."""
    seg_at, data, end = segment_of(d)
    out = bytearray(d)
    removed = None
    for ident, p, dstart, stop, m in children(d, data, end):
        if ident == VOID:
            removed = (p, stop)
            break
        if ident == CLUSTER:
            raise SystemExit('no Void before the first cluster')
    gone = removed[1] - removed[0]

    def lower(at, stop):  # a big-endian number, same width, smaller by `gone`
        out[at:stop] = (int.from_bytes(d[at:stop], 'big') - gone).to_bytes(stop - at, 'big')

    def positions(parent_start, parent_stop, holders, leaf):
        for ident, p, dstart, stop, m in children(d, parent_start, parent_stop):
            if ident == leaf and int.from_bytes(d[dstart:stop], 'big') + data >= removed[1]:
                lower(dstart, stop)
            elif ident in holders:
                positions(dstart, stop, holders, leaf)

    for ident, p, dstart, stop, m in children(d, data, end):
        if ident == SEEK_HEAD:
            positions(dstart, stop, {SEEK}, SEEK_POSITION)
        elif ident == CUES:
            positions(dstart, stop, {CUE_POINT, CUE_POSITIONS}, CUE_CLUSTER_POSITION)
    # The Segment's size field: same width, `gone` smaller.
    _, _, size, n, m = header(d, seg_at)
    field = seg_at + n
    out[field:data] = size_bytes(size - gone, m)
    return bytes(out[:removed[0]] + out[removed[1]:])


def run(command, path):
    subprocess.run(command + [path], check=True)
    return open(path, 'rb').read()


def main():
    out = sys.argv[1]
    os.makedirs(out, exist_ok=True)
    live = run(LIVE, os.path.join(out, 'live-clusters.webm'))
    plain = drop_duration(run(PLAIN, os.path.join(out, 'plain.webm')))
    files = {
        'live-clusters.webm': live,
        'live-unknown-sizes.webm': unknown_cluster_sizes(live),
        'odd-timescale.webm': rescale(live, 25, 40000),
        'cues-no-duration.webm': plain,
        'cues-no-void.webm': drop_head_void(plain),
    }
    os.remove(os.path.join(out, 'plain.webm'))
    for name, data in files.items():
        open(os.path.join(out, name), 'wb').write(data)
    if '--module' in sys.argv:
        here = os.path.dirname(os.path.abspath(__file__))
        lines = ['// Generated by webm-length/make_fixtures.py (ffmpeg); do not edit. See that file for the commands.',
                 '/** Small WebM recordings, base64. */', 'export const WEBM_FIXTURES = {']
        lines += [f"  '{name}': '{base64.b64encode(data).decode()}'," for name, data in files.items()]
        lines += ['} as const;', '']
        open(os.path.join(here, '..', 'webmFixtures.ts'), 'w').write('\n'.join(lines))
    for name, data in files.items():
        print(name, len(data))


main()
