/**
 * Writing a recording's real length into a WebM file.
 *
 * The promises these tests hold the module to: the length it writes is the end
 * of the last frame, in the file's own time scale; every block's time, track and
 * bytes are identical before and after, as an independent reader sees them; the
 * stored positions in SeekHead and Cues still point at the elements they name
 * after anything moved; a file it cannot make right (cut off, encrypted, not
 * WebM, no frames) is refused with a reason and the original is never changed;
 * a take that was interrupted has its half-written tail dropped so a length can
 * be read from its last whole block, and only then — a take the person stopped
 * keeps the refusal; the pieces are never changed to do it; and a recording is
 * read a slice at a time, never whole.
 *
 * The recordings in `webmFixtures.ts` are real ffmpeg output (see
 * `webm-length/make_fixtures.py`); the odd layouts (no Void, positions that grow a
 * byte, checksums, block groups, MP4) are built here. The independent reader below
 * shares no code with the module.
 */
import { describe, expect, it } from 'vitest';
import {
  MAX_FINAL_FRAME_SECONDS,
  measureWebmLength,
  mp4Length,
  trimUnfinishedWebm,
  writeWebmLength,
  type LengthRepair,
  type LengthRefusal,
} from '../../../astrid/packs/recorder/ui/recorder/webmLength';
import { WEBM_FIXTURES } from './webmFixtures';

// ------------------------------------------------------------ building test files

type Bytes = Uint8Array;
const cat = (...parts: Bytes[]): Bytes => {
  const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
  let at = 0;
  for (const p of parts) {
    out.set(p, at);
    at += p.length;
  }
  return out;
};
const ascii = (s: string): Bytes => Uint8Array.from(s, (c) => c.charCodeAt(0));
const fromBase64 = (s: string): Bytes => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));
const idOf = (id: number): Bytes => {
  const out: number[] = [];
  for (let rest = id; rest > 0; rest = Math.floor(rest / 256)) out.unshift(rest % 256);
  return Uint8Array.from(out);
};
const uint = (v: number, width = 0): Bytes => {
  const out: number[] = [];
  for (let rest = v; rest > 0 || out.length < Math.max(width, 1); rest = Math.floor(rest / 256)) out.unshift(rest % 256);
  return Uint8Array.from(out);
};
const sizeOf = (n: number, width = 0): Bytes => {
  let w = Math.max(width, 1);
  while (n >= 2 ** (7 * w) - 1) w++;
  const out = uint(n, w);
  out[0] |= 0x80 >> (w - 1);
  return out;
};
const UNKNOWN = Uint8Array.from([0x01, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff]);
const el = (id: number, ...body: Bytes[]): Bytes => {
  const data = cat(...body);
  return cat(idOf(id), sizeOf(data.length), data);
};
const float = (v: number, width: 4 | 8): Bytes => {
  const out = new Uint8Array(width);
  if (width === 4) new DataView(out.buffer).setFloat32(0, v);
  else new DataView(out.buffer).setFloat64(0, v);
  return out;
};
const voidOf = (total: number): Bytes => cat(Uint8Array.from([0xec, 0x80 | (total - 2)]), new Uint8Array(total - 2));
const crcOf = (bytes: Bytes): Bytes => {
  let crc = 0xffffffff;
  for (const b of bytes) {
    crc ^= b;
    for (let k = 0; k < 8; k++) crc = crc & 1 ? 0xedb88320 ^ (crc >>> 1) : crc >>> 1;
  }
  const out = new Uint8Array(4);
  new DataView(out.buffer).setUint32(0, (crc ^ 0xffffffff) >>> 0, true);
  return out;
};

const ID = { segment: 0x18538067, seekHead: 0x114d9b74, info: 0x1549a966, tracks: 0x1654ae6b, cluster: 0x1f43b675, cues: 0x1c53bb6b, tags: 0x1254c367 };

interface BlockSpec {
  track: number;
  /** Ticks after the cluster's time. */
  at: number;
  size?: number;
  /** A block group with this BlockDuration, instead of a SimpleBlock. */
  duration?: number;
}
interface ClusterSpec {
  time: number;
  blocks: BlockSpec[];
}
interface Spec {
  scale?: number;
  duration?: { value: number; width: 4 | 8 };
  crc?: boolean;
  seekHead?: boolean;
  cues?: boolean;
  /** Bytes of a Void before Info (inside the header), and after Tracks. */
  voidBefore?: number;
  voidAfter?: number;
  /** Bytes of padding (a Tags element) to move the first cluster. */
  pad?: number;
  /** Video track's DefaultDuration in nanoseconds. */
  frameNs?: number;
  encrypted?: boolean;
  knownSegment?: boolean;
  unknownClusters?: boolean;
  clusters?: ClusterSpec[];
  /** A Position inside every cluster, the way a muxer that seeks records one. */
  clusterPosition?: boolean;
}

const payload = (n: number, seed: number): Bytes => Uint8Array.from({ length: n }, (_, i) => (i * 7 + seed) & 0xff);
const DEFAULT_CLUSTERS: ClusterSpec[] = [
  { time: 0, blocks: [{ track: 1, at: 0 }, { track: 2, at: 0 }, { track: 1, at: 40 }, { track: 1, at: 80 }] },
  { time: 1000, blocks: [{ track: 1, at: 0 }, { track: 2, at: 20 }, { track: 1, at: 40 }, { track: 1, at: 80 }] },
];

/** A whole WebM file, with every stored position worked out so it is valid. */
function makeWebm(spec: Spec = {}): Bytes {
  const scale = spec.scale ?? 1_000_000;
  const clusters = spec.clusters ?? DEFAULT_CLUSTERS;
  const body = [el(0x2ad7b1, uint(scale, 3)), el(0x4d80, ascii('t')), el(0x5741, ascii('t'))];
  if (spec.duration) body.push(el(0x4489, float(spec.duration.value, spec.duration.width)));
  const infoBody = cat(...body);
  const info = el(ID.info, ...(spec.crc ? [el(0xbf, crcOf(infoBody))] : []), infoBody);
  const encodings = spec.encrypted ? [el(0x6d80, el(0x6240, el(0x5033, uint(1)), el(0x5035, el(0x47e1, uint(5)))))] : [];
  const tracks = el(
    ID.tracks,
    el(0xae, el(0xd7, uint(1)), el(0x83, uint(1)), ...(spec.frameNs ? [el(0x23e383, uint(spec.frameNs))] : []), ...encodings),
    el(0xae, el(0xd7, uint(2)), el(0x83, uint(2))),
  );
  const tags = el(ID.tags, el(0x7373, el(0x67c8, el(0x45a3, ascii('K')), el(0x4487, new Uint8Array(spec.pad ?? 0)))));
  const clusterBytes = clusters.map((c, i) => {
    const blocks = c.blocks.map((b, j) => {
      const head = cat(Uint8Array.from([0x80 | b.track]), Uint8Array.from([(b.at >> 8) & 0xff, b.at & 0xff, b.track === 1 && j === 0 ? 0x80 : 0]));
      const data = cat(head, payload(b.size ?? 20, i * 31 + j));
      return b.duration === undefined ? el(0xa3, data) : el(0xa0, el(0xa1, data), el(0x9b, uint(b.duration)));
    });
    const inner = cat(el(0xe7, uint(c.time)), ...(spec.clusterPosition ? [el(0xa7, uint(1))] : []), ...blocks);
    return spec.unknownClusters ? cat(idOf(ID.cluster), UNKNOWN, inner) : el(ID.cluster, inner);
  });
  const clusterTotal = clusterBytes.reduce((n, c) => n + c.length, 0);

  // Positions depend on the sizes of the elements before them, which depend on how wide
  // the positions are: work them out again until they agree.
  let seekPositions = [0, 0, 0, 0];
  let cuePositions = clusters.map(() => 0);
  let segmentData = new Uint8Array(0);
  let starts = { info: 0, tracks: 0, cluster: 0, cues: 0 };
  for (let pass = 0; pass < 6; pass++) {
    const seek = (id: number, position: number) => el(0x4dbb, el(0x53ab, idOf(id)), el(0x53ac, uint(position)));
    const seekHead = spec.seekHead ? el(ID.seekHead, seek(ID.info, seekPositions[0]), seek(ID.tracks, seekPositions[1]), seek(ID.cluster, seekPositions[2]), ...(spec.cues ? [seek(ID.cues, seekPositions[3])] : [])) : new Uint8Array(0);
    const cues = spec.cues ? el(ID.cues, ...clusters.map((c, i) => el(0xbb, el(0xb3, uint(c.time)), el(0xb7, el(0xf7, uint(1)), el(0xf1, uint(cuePositions[i])))))) : new Uint8Array(0);
    const before = spec.voidBefore ? voidOf(spec.voidBefore) : new Uint8Array(0);
    const after = spec.voidAfter ? voidOf(spec.voidAfter) : new Uint8Array(0);
    const head = [seekHead, before];
    const at = (n: number) => head.reduce((sum, p) => sum + p.length, 0) + n;
    starts = { info: at(0), tracks: at(info.length), cluster: at(info.length + tracks.length + tags.length + after.length), cues: at(info.length + tracks.length + tags.length + after.length + clusterTotal) };
    segmentData = cat(seekHead, before, info, tracks, tags, after, ...clusterBytes, cues);
    const next = [starts.info, starts.tracks, starts.cluster, starts.cues];
    let position = starts.cluster;
    const nextCues = clusterBytes.map((c) => {
      const p = position;
      position += c.length;
      return p;
    });
    if (next.every((v, i) => v === seekPositions[i]) && nextCues.every((v, i) => v === cuePositions[i])) break;
    seekPositions = next;
    cuePositions = nextCues;
  }
  const ebml = el(0x1a45dfa3, el(0x4282, ascii('webm')), el(0x4287, uint(4)));
  const segment = spec.knownSegment ? cat(idOf(ID.segment), sizeOf(segmentData.length, 4), segmentData) : cat(idOf(ID.segment), UNKNOWN, segmentData);
  return cat(ebml, segment);
}

// ------------------------------------------------------------ an independent reader

interface Node {
  id: number;
  start: number;
  dataStart: number;
  end: number;
  unknownSize: boolean;
}
const LEVEL1 = new Set([ID.seekHead, ID.info, ID.tracks, ID.cluster, ID.cues, ID.tags]);

function nodes(b: Bytes, start: number, end: number, stopAtLevel1 = false): Node[] {
  const out: Node[] = [];
  let p = start;
  while (p < end) {
    let il = 1;
    if (!b[p]) throw new Error(`no element at byte ${p} of ${b.length}`);
    while (!(b[p] & (0x80 >> (il - 1)))) il++;
    const id = [...b.subarray(p, p + il)].reduce((v, x) => v * 256 + x, 0);
    if (stopAtLevel1 && LEVEL1.has(id)) break;
    let sl = 1;
    if (!b[p + il]) throw new Error(`no element size at byte ${p + il} of ${b.length}`);
    while (!(b[p + il] & (0x80 >> (sl - 1)))) sl++;
    let value = b[p + il] & (0xff >> sl);
    let ones = value === 0xff >> sl;
    for (let i = 1; i < sl; i++) {
      value = value * 256 + b[p + il + i];
      ones = ones && b[p + il + i] === 0xff;
    }
    const dataStart = p + il + sl;
    let stop = dataStart + value;
    if (ones) {
      // An unknown-size Segment runs to the end; an unknown-size Cluster to the next top-level element.
      stop = id === ID.cluster ? dataStart : end;
      if (id === ID.cluster) for (const kid of nodes(b, dataStart, end, true)) stop = kid.end;
    }
    out.push({ id, start: p, dataStart, end: stop, unknownSize: ones });
    p = stop;
  }
  return out;
}

interface Reading {
  scale: number;
  durationTicks: number | null;
  /** One line per block: track, time in nanoseconds, key flag, and a hash of its bytes. */
  packets: string[];
  segmentSizeStated: number | null;
  segmentDataLength: number;
  /** Every SeekHead entry: whether the element it names is where it says. */
  seeksRight: boolean[];
  /** Every cue: whether a cluster is where it says. */
  cuesRight: boolean[];
  infoChecksumRight: boolean | null;
  firstCluster: number;
}

function read(b: Bytes): Reading {
  const top = nodes(b, 0, b.length);
  const seg = top.find((n) => n.id === ID.segment)!;
  const kids = nodes(b, seg.dataStart, seg.end);
  const num = (n: Node) => [...b.subarray(n.dataStart, n.end)].reduce((v, x) => v * 256 + x, 0);
  const info = kids.find((k) => k.id === ID.info)!;
  const infoKids = nodes(b, info.dataStart, info.end);
  const scale = num(infoKids.find((k) => k.id === 0x2ad7b1)!);
  const dur = infoKids.find((k) => k.id === 0x4489);
  const view = (n: Node) => new DataView(b.buffer, b.byteOffset + n.dataStart, n.end - n.dataStart);
  const crcKid = infoKids.find((k) => k.id === 0xbf);
  const packets: string[] = [];
  for (const c of kids.filter((k) => k.id === ID.cluster)) {
    const ck = nodes(b, c.dataStart, c.end);
    const time = num(ck.find((k) => k.id === 0xe7)!);
    for (const k of ck) {
      const blockNode = k.id === 0xa3 ? k : k.id === 0xa0 ? nodes(b, k.dataStart, k.end).find((x) => x.id === 0xa1)! : null;
      if (!blockNode) continue;
      const raw = (b[blockNode.dataStart + 1] << 8) | b[blockNode.dataStart + 2];
      const rel = raw >= 0x8000 ? raw - 0x10000 : raw;
      const groupDuration = k.id === 0xa0 ? nodes(b, k.dataStart, k.end).find((x) => x.id === 0x9b) : undefined;
      let hash = 2166136261;
      for (const x of b.subarray(blockNode.dataStart + 4, blockNode.end)) hash = Math.imul(hash ^ x, 16777619) >>> 0;
      packets.push(`${b[blockNode.dataStart] & 0x7f}@${(time + rel) * scale} k${b[blockNode.dataStart + 3] & 0x80} #${hash} ${k.id === 0xa0 ? 'g' + (groupDuration ? num(groupDuration) : '') : ''}`);
    }
  }
  const seeksRight: boolean[] = [];
  for (const sh of kids.filter((k) => k.id === ID.seekHead)) {
    for (const seek of nodes(b, sh.dataStart, sh.end).filter((n) => n.id !== 0xec)) { // a Void names nothing
      const parts = nodes(b, seek.dataStart, seek.end);
      const id = b.subarray(parts[0].dataStart, parts[0].end);
      const at = seg.dataStart + num(parts[1]);
      seeksRight.push(id.every((x, i) => b[at + i] === x));
    }
  }
  const cuesRight: boolean[] = [];
  for (const cues of kids.filter((k) => k.id === ID.cues)) {
    for (const point of nodes(b, cues.dataStart, cues.end)) {
      const positions = nodes(b, point.dataStart, point.end).find((x) => x.id === 0xb7)!;
      const pos = nodes(b, positions.dataStart, positions.end).find((x) => x.id === 0xf1)!;
      const at = seg.dataStart + num(pos);
      cuesRight.push([...b.subarray(at, at + 4)].join() === [0x1f, 0x43, 0xb6, 0x75].join());
    }
  }
  const crcKidsRest = crcKid ? b.subarray(crcKid.end, info.end) : null;
  return {
    scale,
    durationTicks: dur ? (dur.end - dur.dataStart === 4 ? view(dur).getFloat32(0) : view(dur).getFloat64(0)) : null,
    packets,
    segmentSizeStated: seg.unknownSize ? null : seg.end - seg.dataStart,
    segmentDataLength: b.length - seg.dataStart,
    seeksRight,
    cuesRight,
    infoChecksumRight: crcKid && crcKidsRest ? [...crcOf(crcKidsRest)].join() === [...b.subarray(crcKid.dataStart, crcKid.end)].join() : null,
    firstCluster: kids.find((k) => k.id === ID.cluster)!.start - seg.dataStart,
  };
}

const bytesOf = async (blob: Blob): Promise<Bytes> => new Uint8Array(await blob.arrayBuffer());
const toBlob = (b: Bytes) => new Blob([b], { type: 'video/webm' });

async function repaired(file: Bytes, measured?: number): Promise<{ result: Extract<LengthRepair, { status: 'repaired' }>; out: Bytes }> {
  const before = file.slice();
  const result = await writeWebmLength(toBlob(file), measured);
  expect(file).toEqual(before);
  if (!result.ok || result.status !== 'repaired') throw new Error(`not repaired: ${JSON.stringify(result)}`);
  return { result, out: await bytesOf(result.blob) };
}

/** After a repair: same blocks, the length written, every stored position still right. */
function expectSameMediaAndRightLength(before: Bytes, out: Bytes, seconds: number) {
  const a = read(before);
  const b = read(out);
  expect(b.packets).toEqual(a.packets);
  expect(b.scale).toBe(a.scale);
  expect((b.durationTicks! * b.scale) / 1e9).toBeCloseTo(seconds, 5);
  expect(b.seeksRight.every(Boolean)).toBe(true);
  expect(b.seeksRight).toHaveLength(a.seeksRight.length);
  expect(b.cuesRight.every(Boolean)).toBe(true);
  expect(b.cuesRight).toHaveLength(a.cuesRight.length);
  if (b.segmentSizeStated !== null) expect(b.segmentSizeStated).toBe(b.segmentDataLength);
  if (b.infoChecksumRight !== null) expect(b.infoChecksumRight).toBe(true);
}

const refusal = async (blob: Blob | Bytes) => (await writeWebmLength(blob instanceof Blob ? blob : toBlob(blob))) as LengthRefusal;

// ----------------------------------------------------------------- the recordings

describe('browser-style recordings made with ffmpeg', () => {
  const FILES = ['live-clusters.webm', 'live-unknown-sizes.webm', 'odd-timescale.webm'] as const;

  it.each(FILES)('%s: measured from its last cluster, to the end of the last video frame', async (name) => {
    const file = fromBase64(WEBM_FIXTURES[name]);
    const m = await measureWebmLength(toBlob(file));
    expect(m).toMatchObject({ ok: true, storedSeconds: null });
    if (!m.ok) return;
    // 3 seconds at 25 fps: the last video frame starts at 2.96 and lasts 0.04. The last audio
    // packet starts a little later (the Opus delay), and the file does not say how long it lasts.
    expect(Math.abs(m.seconds - 3)).toBeLessThan(0.03);
    expect(m.lastBlockSeconds).toBeLessThanOrEqual(m.seconds);
    expect(m.timecodeScale).toBe(name === 'odd-timescale.webm' ? 40000 : 1_000_000);
  });

  it.each(FILES)('%s: length written, every block unchanged, nothing else moved', async (name) => {
    const file = fromBase64(WEBM_FIXTURES[name]);
    const { result, out } = await repaired(file);
    // The header's Void takes the 11 bytes, so the file is the same size.
    expect(result.layout).toBe('void-absorbed');
    expect(out.length).toBe(file.length);
    expect(result.source).toBe('recording');
    expectSameMediaAndRightLength(file, out, result.seconds);
    expect(Math.abs(result.seconds - 3)).toBeLessThan(0.03);
    // Everything after the header is the original's bytes, byte for byte.
    const firstCluster = read(file).firstCluster;
    expect(out.subarray(firstCluster + 0x30)).toEqual(file.subarray(firstCluster + 0x30));
  });

  it('keeps an unknown Segment size unknown and unknown cluster sizes unknown', async () => {
    const file = fromBase64(WEBM_FIXTURES['live-unknown-sizes.webm']);
    const { out } = await repaired(file);
    expect(read(out).segmentSizeStated).toBeNull();
    expect(nodes(out, 0, out.length).find((n) => n.id === ID.segment)!.unknownSize).toBe(true);
  });

  it('writes a file already measured once as unchanged', async () => {
    const { result } = await repaired(fromBase64(WEBM_FIXTURES['live-clusters.webm']));
    const again = await writeWebmLength(result.blob);
    expect(again).toMatchObject({ ok: true, status: 'unchanged', container: 'webm', seconds: expect.closeTo(result.seconds, 6) });
  });

  it('cues-no-duration: the missing length goes in, and every SeekHead and Cues position is still right', async () => {
    const file = fromBase64(WEBM_FIXTURES['cues-no-duration.webm']);
    const before = read(file);
    expect(before.durationTicks).toBeNull();
    expect(before.seeksRight.length).toBeGreaterThan(0);
    expect(before.cuesRight.length).toBeGreaterThan(0);
    const { result, out } = await repaired(file);
    // The header's Void absorbs the growth, and Info moves earlier: its SeekHead entry changes.
    expect(result.layout).toBe('void-absorbed');
    expect(out.length).toBe(file.length);
    expect(out).not.toEqual(file);
    expectSameMediaAndRightLength(file, out, result.seconds);
    expect(Math.abs(result.seconds - 3)).toBeLessThan(0.03);
  });
});

describe('an ffmpeg file with Cues and no Void to use', () => {
  it('moves every cluster by the new bytes, and every SeekHead and Cues position and the Segment size follow', async () => {
    const file = fromBase64(WEBM_FIXTURES['cues-no-void.webm']);
    const before = read(file);
    expect(before.cuesRight.length).toBeGreaterThan(0);
    expect(before.seeksRight.every(Boolean)).toBe(true);
    const { result, out } = await repaired(file);
    expect(result.layout).toBe('header-grew');
    expect(out.length).toBe(file.length + 11);
    expect(read(out).firstCluster).toBe(before.firstCluster + 11);
    expect(read(out).segmentSizeStated).toBe(before.segmentSizeStated! + 11);
    expectSameMediaAndRightLength(file, out, result.seconds);
    // Every byte after the header is the original's.
    expect(out.subarray(read(out).firstCluster + 0x30, out.length - 400)).toEqual(file.subarray(before.firstCluster + 0x30, file.length - 400));
  });
});

// ------------------------------------------------------- a take that was interrupted

describe('a recording that was cut off mid-write', () => {
  /** The Segment and its clusters, as an independent reader sees them. */
  function structure(b: Bytes) {
    const seg = nodes(b, 0, b.length).find((n) => n.id === ID.segment)!;
    const kids = nodes(b, seg.dataStart, seg.end);
    const clusters = kids.filter((k) => k.id === ID.cluster);
    const blocksOf = (cluster: Node) => nodes(b, cluster.dataStart, cluster.end).filter((k) => k.id === 0xa3 || k.id === 0xa0);
    return { seg, clusters, blocksOf };
  }

  const trimOf = async (bytes: Bytes) => {
    const before = bytes.slice();
    const result = await trimUnfinishedWebm(toBlob(bytes));
    expect(bytes).toEqual(before); // the pieces are never changed
    return result;
  };

  it('drops a half-written block and takes the length from the last whole one', async () => {
    const whole = makeWebm({ seekHead: true, cues: true, knownSegment: true, frameNs: 40_000_000, unknownClusters: true });
    const { clusters, blocksOf } = structure(whole);
    const blocks = blocksOf(clusters[1]);
    const cut = whole.subarray(0, blocks[2].dataStart + 4); // inside a block's own bytes

    const trimmed = await trimOf(cut);
    expect(trimmed).toMatchObject({ ok: true, status: 'trimmed' });
    if (!trimmed.ok || trimmed.status !== 'trimmed') return;
    const out = await bytesOf(trimmed.blob);
    expect(out.length).toBe(blocks[1].end);
    expect(trimmed.droppedBytes).toBe(cut.length - blocks[1].end);
    // Nothing that was kept moved: the trimmed file is the pieces' own bytes, with
    // only the Segment size and the SeekHead entries the drop made wrong rewritten.
    const rewritten = (b: Bytes) => {
      const copy = b.slice();
      const seg = nodes(copy, 0, copy.length).find((n) => n.id === ID.segment)!;
      copy.fill(0, seg.start + 4, seg.dataStart);
      // A cut-off file still states its full Segment size, so stop where its bytes do.
      const end = Math.min(seg.end, copy.length);
      for (const sh of nodes(copy, seg.dataStart, end).filter((n) => n.id === ID.seekHead)) copy.fill(0, sh.start, sh.end);
      return [...copy];
    };
    expect(rewritten(out)).toEqual(rewritten(cut.subarray(0, blocks[1].end)));

    // The file can state its length now, and it is the end of its last whole frame.
    const { result, out: fixed } = await repaired(out);
    expectSameMediaAndRightLength(out, fixed, result.seconds);
    // The last whole picture starts at 1.00 and lasts 0.04; the sound block at 1.02 states no length.
    expect(result.seconds).toBeCloseTo(1.04, 5);
  });

  it('drops a half-written block header, and a half-written cluster header with it', async () => {
    const whole = makeWebm({ unknownClusters: true });
    const { clusters, blocksOf } = structure(whole);

    // A block whose own header is half-written is dropped; the block before it stays.
    const inBlockHeader = await trimOf(whole.subarray(0, blocksOf(clusters[1])[3].start + 1));
    if (!inBlockHeader.ok || inBlockHeader.status !== 'trimmed') throw new Error(`not trimmed: ${JSON.stringify(inBlockHeader)}`);
    expect((await bytesOf(inBlockHeader.blob)).length).toBe(blocksOf(clusters[1])[2].end);

    // A cluster whose own header is half-written is dropped whole, with the
    // blocks it holds: the file still has to end at a block.
    const inClusterHeader = await trimOf(whole.subarray(0, clusters[1].start + 2));
    if (!inClusterHeader.ok || inClusterHeader.status !== 'trimmed') throw new Error(`not trimmed: ${JSON.stringify(inClusterHeader)}`);
    expect((await bytesOf(inClusterHeader.blob)).length).toBe(blocksOf(clusters[0]).at(-1)!.end);
  });

  it('drops nothing when the pieces already end on a block boundary', async () => {
    const whole = makeWebm({ knownSegment: true });
    const { clusters, blocksOf } = structure(whole);
    const trimmed = await trimOf(whole.subarray(0, blocksOf(clusters[0]).at(-1)!.end));
    expect(trimmed).toEqual({ ok: true, status: 'whole' });
  });

  it('corrects the sizes it states, and states none for an unknown-size cluster', async () => {
    for (const unknownClusters of [false, true]) {
      const whole = makeWebm({ knownSegment: true, unknownClusters });
      const { clusters, blocksOf } = structure(whole);
      const trimmed = await trimOf(whole.subarray(0, blocksOf(clusters[1])[2].dataStart + 4));
      expect(trimmed).toMatchObject({ ok: true, status: 'trimmed' });
      if (!trimmed.ok || trimmed.status !== 'trimmed') continue;
      const out = await bytesOf(trimmed.blob);
      const { seg, clusters: kept } = structure(out);
      // The Segment size says what is left of the file, and so does the last
      // cluster's own size where it states one.
      expect(seg.unknownSize).toBe(false);
      expect(seg.end).toBe(out.length);
      const last = kept[kept.length - 1];
      expect(last.end).toBe(out.length);
      expect(last.unknownSize).toBe(unknownClusters);
      const { result } = await repaired(out);
      expect(result.seconds).toBeGreaterThan(0);
    }
  });

  it('refuses when there is no whole block left to keep', async () => {
    const one = makeWebm({ clusters: [{ time: 0, blocks: [{ track: 1, at: 0 }, { track: 1, at: 40 }] }] });
    const { clusters, blocksOf } = structure(one);
    // The first block of the only cluster is half-written, so nothing is whole.
    expect(await trimOf(one.subarray(0, blocksOf(clusters[0])[0].dataStart + 2))).toMatchObject({ ok: false, reason: 'cut-off' });
    // And a file cut inside its own header has nothing either.
    expect(await trimOf(one.subarray(0, 20))).toMatchObject({ ok: false, reason: 'cut-off' });
  });

  it('keeps the strict refusal for a take the person stopped', async () => {
    const whole = makeWebm({ knownSegment: true });
    const { clusters, blocksOf } = structure(whole);
    const cut = whole.subarray(0, blocksOf(clusters[1])[1].dataStart + 3);
    // Writing the length still refuses a file that stops mid-element: only
    // recovery trims, and only for a take that was interrupted.
    expect(await refusal(cut)).toMatchObject({ ok: false, reason: 'cut-off' });
    expect(await trimOf(cut)).toMatchObject({ ok: true, status: 'trimmed' });
  });
});

// ---------------------------------------------------------------- where the bytes go

describe('putting the length in without breaking positions', () => {
  const noDuration = { seekHead: true, cues: true, knownSegment: true, frameNs: 40_000_000 };

  it('an existing Duration of 0 is overwritten where it is, at its own width', async () => {
    for (const width of [4, 8] as const) {
      const file = makeWebm({ ...noDuration, duration: { value: 0, width } });
      const { result, out } = await repaired(file);
      expect(result.layout).toBe('patched-in-place');
      expect(out.length).toBe(file.length);
      expectSameMediaAndRightLength(file, out, 1.12);
    }
  });

  it('a Duration that is wrong is replaced, one that is right is left alone', async () => {
    const wrong = makeWebm({ ...noDuration, duration: { value: 5000, width: 8 } });
    const { out } = await repaired(wrong);
    expectSameMediaAndRightLength(wrong, out, 1.12);
    const right = makeWebm({ ...noDuration, duration: { value: 1120, width: 8 } });
    expect(await writeWebmLength(toBlob(right))).toMatchObject({ ok: true, status: 'unchanged', seconds: 1.12 });
  });

  it('with no Void to use, the header grows, every cluster moves and the positions follow', async () => {
    const file = makeWebm(noDuration);
    const { result, out } = await repaired(file);
    expect(result.layout).toBe('header-grew');
    expect(out.length).toBe(file.length + 11);
    expect(read(out).firstCluster).toBe(read(file).firstCluster + 11);
    expectSameMediaAndRightLength(file, out, 1.12);
  });

  it('a position that needs one more byte after the move makes the header bigger again, and is still right', async () => {
    // Slide the first cluster across the point where its position stops fitting in one byte.
    for (let pad = 150; pad <= 260; pad += 3) {
      const file = makeWebm({ ...noDuration, pad });
      const { out } = await repaired(file);
      expectSameMediaAndRightLength(file, out, 1.12);
    }
  });

  it('known cluster positions crossing 64 KiB are widened in the Cues', async () => {
    const big = DEFAULT_CLUSTERS.map((c, i) => (i === 0 ? { ...c, blocks: [{ track: 1, at: 0, size: 65_500 }, ...c.blocks] } : c));
    const file = makeWebm({ ...noDuration, clusters: big, pad: 0 });
    const { out } = await repaired(file);
    expectSameMediaAndRightLength(file, out, 1.12);
  });

  it.each([
    ['a Void before Info, bigger than needed', { voidBefore: 40 }, 'void-absorbed'],
    ['a Void after Tracks, bigger than needed', { voidAfter: 40 }, 'void-absorbed'],
    ['a Void that is exactly the 11 bytes', { voidBefore: 11 }, 'void-absorbed'],
    ['a Void that would leave 1 byte', { voidBefore: 12 }, 'header-grew'],
    ['a Void too small', { voidAfter: 6 }, 'header-grew'],
  ] as const)('%s', async (_name, spec, layout) => {
    const file = makeWebm({ ...noDuration, ...spec });
    const { result, out } = await repaired(file);
    expect(result.layout).toBe(layout);
    expectSameMediaAndRightLength(file, out, 1.12);
    if (layout === 'void-absorbed') expect(out.length).toBe(file.length);
  });

  it('a checksum in Info is calculated again', async () => {
    const file = makeWebm({ ...noDuration, crc: true, voidBefore: 30 });
    expect(read(file).infoChecksumRight).toBe(true);
    const { out } = await repaired(file);
    expect(read(out).infoChecksumRight).toBe(true);
    expectSameMediaAndRightLength(file, out, 1.12);
    const patched = await repaired(makeWebm({ ...noDuration, crc: true, duration: { value: 0, width: 8 } }));
    expect(read(patched.out).infoChecksumRight).toBe(true);
  });

  it('clusters that state their own Position are refused when they would have to move, and not when they stay', async () => {
    const moving = await refusal(makeWebm({ ...noDuration, clusterPosition: true }));
    expect(moving).toMatchObject({ ok: false, reason: 'would-shift' });
    const staying = makeWebm({ ...noDuration, clusterPosition: true, voidBefore: 30 });
    const { out } = await repaired(staying);
    expectSameMediaAndRightLength(staying, out, 1.12);
  });

  it('works with no SeekHead and no Cues, and unknown cluster sizes', async () => {
    const file = makeWebm({ unknownClusters: true, frameNs: 40_000_000 });
    const { result, out } = await repaired(file);
    expect(result.layout).toBe('header-grew');
    expectSameMediaAndRightLength(file, out, 1.12);
  });
});

// ------------------------------------------------------------- what the length is

describe('the length', () => {
  const clusters: ClusterSpec[] = [{ time: 5000, blocks: [{ track: 1, at: 0 }, { track: 2, at: 17 }, { track: 1, at: 33 }] }];

  it('a block group states the final frame; a simple block does not, so the file stops at its start', async () => {
    const grouped = await measureWebmLength(toBlob(makeWebm({ clusters: [{ time: 5000, blocks: [{ track: 1, at: 0 }, { track: 1, at: 33, duration: 40 }] }] })));
    expect(grouped).toMatchObject({ ok: true, seconds: 5.073, finalFrame: 'known', lastBlockSeconds: 5.033 });
    const simple = await measureWebmLength(toBlob(makeWebm({ clusters })));
    expect(simple).toMatchObject({ ok: true, seconds: 5.033, finalFrame: 'unknown' });
    const withDefault = await measureWebmLength(toBlob(makeWebm({ clusters, frameNs: 40_000_000 })));
    expect(withDefault).toMatchObject({ ok: true, seconds: 5.073, finalFrame: 'known' });
  });

  it('is counted in the file\'s own time scale', async () => {
    for (const scale of [1000, 40_000, 3_333_333, 1_000_000_000]) {
      const ticks = Math.round(5.0 / (scale / 1e9));
      if (ticks > 2 ** 24) continue;
      const m = await measureWebmLength(toBlob(makeWebm({ scale, clusters: [{ time: ticks, blocks: [{ track: 1, at: 0 }] }] })));
      expect(m).toMatchObject({ ok: true, seconds: expect.closeTo((ticks * scale) / 1e9, 6) });
      const { out, result } = await repaired(makeWebm({ scale, clusters: [{ time: ticks, blocks: [{ track: 1, at: 0 }] }] }));
      expect((read(out).durationTicks! * scale) / 1e9).toBeCloseTo(result.seconds, 6);
    }
  });

  it('uses the last cluster that has a block when the final one is empty', async () => {
    const m = await measureWebmLength(toBlob(makeWebm({ clusters: [...clusters, { time: 9000, blocks: [] }] })));
    expect(m).toMatchObject({ ok: true, lastBlockSeconds: 5.033 });
  });

  it('takes the caller\'s measured length only where the file cannot state the final frame, and only close by', async () => {
    const file = makeWebm({ clusters });
    expect((await repaired(file, 5.07)).result).toMatchObject({ seconds: 5.07, source: 'given' });
    expect((await repaired(file, 5.033)).result).toMatchObject({ seconds: 5.033, source: 'given' });
    expect((await repaired(file, 5.033 + MAX_FINAL_FRAME_SECONDS + 0.01)).result).toMatchObject({ seconds: 5.033, source: 'recording' });
    expect((await repaired(file, 4.5)).result).toMatchObject({ seconds: 5.033, source: 'recording' });
    expect((await repaired(file, Number.NaN)).result).toMatchObject({ source: 'recording' });
    const known = makeWebm({ clusters, frameNs: 40_000_000 });
    expect((await repaired(known, 5.1)).result).toMatchObject({ seconds: 5.073, source: 'recording' });
  });

  it('written length is what the repaired file reads back as', async () => {
    const { result, out } = await repaired(makeWebm({ clusters }), 5.06);
    const reading = read(out);
    expect((reading.durationTicks! * reading.scale) / 1e9).toBeCloseTo(5.06, 6);
    expect(await measureWebmLength(result.blob)).toMatchObject({ ok: true, storedSeconds: expect.closeTo(5.06, 5) });
  });
});

// ----------------------------------------------------------- what it leaves alone

describe('files it leaves alone', () => {
  const live = fromBase64(WEBM_FIXTURES['live-unknown-sizes.webm']);
  const known = fromBase64(WEBM_FIXTURES['live-clusters.webm']);

  it('is empty, or not WebM, or a Matroska file', async () => {
    expect(await refusal(new Blob([]))).toMatchObject({ ok: false, reason: 'empty' });
    expect(await refusal(ascii('definitely not a recording at all'))).toMatchObject({ ok: false, reason: 'not-webm' });
    const mkv = live.slice();
    const at = mkv.findIndex((_, i) => String.fromCharCode(...mkv.subarray(i, i + 4)) === 'webm');
    mkv.set(ascii('matr'), at);
    expect(await refusal(mkv)).toMatchObject({ ok: false, reason: 'not-webm' });
  });

  it('is cut off inside a header, inside a block, or short of its stated end', async () => {
    for (const cut of [10, 40, 0x100, 0x245, live.length - 1, live.length - 5, Math.floor(live.length / 2)]) {
      const r = await refusal(live.subarray(0, cut));
      expect(r.ok).toBe(false);
      expect(['cut-off', 'unsupported', 'no-frames']).toContain(r.reason);
    }
    expect(await refusal(live.subarray(0, live.length - 1))).toMatchObject({ reason: 'cut-off' });
    expect(await refusal(known.subarray(0, known.length - 7))).toMatchObject({ reason: 'cut-off' });
    expect(await refusal(makeWebm({ knownSegment: true }).subarray(0, 300))).toMatchObject({ reason: 'cut-off' });
    expect(await measureWebmLength(toBlob(live.subarray(0, live.length - 1)))).toMatchObject({ ok: false, reason: 'cut-off' });
  });

  it('is cut cleanly between blocks of an unknown-size cluster: that is how a live recording ends', async () => {
    const file = makeWebm({ unknownClusters: true, frameNs: 40_000_000 });
    const { out } = await repaired(file);
    expectSameMediaAndRightLength(file, out, 1.12);
  });

  it('has no frames', async () => {
    expect(await refusal(makeWebm({ clusters: [] }))).toMatchObject({ reason: 'no-frames' });
    expect(await refusal(makeWebm({ clusters: [{ time: 0, blocks: [] }] }))).toMatchObject({ reason: 'no-frames' });
  });

  it('is encrypted', async () => {
    expect(await refusal(makeWebm({ encrypted: true }))).toMatchObject({ reason: 'encrypted' });
  });

  it('has more after its segment', async () => {
    expect(await refusal(cat(makeWebm({ knownSegment: true }), ascii('junk after')))).toMatchObject({ reason: 'unsupported' });
  });

  it('is never changed, and a refusal gives back no file', async () => {
    const copy = live.slice();
    const r = await writeWebmLength(toBlob(live.subarray(0, 500)));
    expect(r).not.toHaveProperty('blob');
    expect(live).toEqual(copy);
  });
});

// ---------------------------------------------------------------- reading by slices

describe('a recording is read a slice at a time', () => {
  /** A Blob that counts what is read from it. */
  function counting(file: Bytes) {
    const real = toBlob(file);
    const log = { largest: 0, total: 0 };
    // Only reading a slice counts: handing a slice to a new Blob copies nothing.
    const spy = {
      size: real.size,
      type: real.type,
      slice(a?: number, b?: number) {
        const part = real.slice(a, b);
        const read = part.arrayBuffer.bind(part);
        part.arrayBuffer = async () => {
          log.largest = Math.max(log.largest, part.size);
          log.total += part.size;
          return read();
        };
        return part;
      },
    };
    return { blob: spy as unknown as Blob, log };
  }

  it('reads only headers when clusters state their size, and megabyte windows when they do not', async () => {
    const big = makeWebm({
      knownSegment: true,
      frameNs: 40_000_000,
      clusters: Array.from({ length: 6 }, (_, i) => ({ time: i * 1000, blocks: [{ track: 1, at: 0, size: 900_000 }, { track: 1, at: 40, size: 900_000 }] })),
    });
    const ks = counting(big);
    expect(await measureWebmLength(ks.blob)).toMatchObject({ ok: true });
    // The last cluster's two blocks are walked; the other five clusters are only hopped over.
    expect(ks.log.total).toBeLessThan(big.length / 2);
    expect(ks.log.largest).toBeLessThanOrEqual(1 << 20);

    const unknown = makeWebm({
      unknownClusters: true,
      frameNs: 40_000_000,
      clusters: Array.from({ length: 6 }, (_, i) => ({ time: i * 1000, blocks: [{ track: 1, at: 0, size: 900_000 }, { track: 1, at: 40, size: 900_000 }] })),
    });
    const us = counting(unknown);
    const result = await writeWebmLength(us.blob);
    expect(result).toMatchObject({ ok: true, status: 'repaired' });
    expect(us.log.largest).toBeLessThanOrEqual(1 << 20);
    // The block payloads are hopped over: far less than the 10 MB file is read.
    expect(us.log.total).toBeLessThan(unknown.length / 2);
    if (!result.ok || result.status !== 'repaired') throw new Error('not repaired');
    expect(read(await bytesOf(result.blob)).packets).toEqual(read(unknown).packets);
  });
});

// -------------------------------------------------------------------------- MP4

describe('MP4', () => {
  const u32 = (n: number) => Uint8Array.from([(n >>> 24) & 255, (n >>> 16) & 255, (n >>> 8) & 255, n & 255]);
  const box = (type: string, ...body: Bytes[]) => {
    const data = cat(...body);
    return cat(u32(8 + data.length), ascii(type), data);
  };
  const ftyp = box('ftyp', ascii('isom'), u32(0));
  const mvhd = (timescale: number, duration: number) => box('mvhd', u32(0), u32(0), u32(0), u32(timescale), u32(duration), new Uint8Array(80));
  const mdat = box('mdat', new Uint8Array(100));

  it('reports the length an MP4 states, and does not rewrite it, wherever the movie box is', async () => {
    for (const file of [cat(ftyp, box('moov', mvhd(1000, 4500)), mdat), cat(ftyp, mdat, box('moov', box('trak', new Uint8Array(30)), mvhd(1000, 4500)))]) {
      expect(await writeWebmLength(new Blob([file]))).toEqual({ ok: true, status: 'unchanged', container: 'mp4', seconds: 4.5 });
    }
    expect(await mp4Length(new Blob([cat(ftyp, box('moov', mvhd(600, 3000)))]))).toMatchObject({ seconds: 5 });
  });

  it('reads a version 1 movie header', async () => {
    const v1 = box('mvhd', Uint8Array.from([1, 0, 0, 0]), new Uint8Array(16), u32(1000), new Uint8Array(4), u32(2500), new Uint8Array(80));
    expect(await writeWebmLength(new Blob([cat(ftyp, box('moov', v1))]))).toMatchObject({ ok: true, seconds: 2.5 });
  });

  it('says what is missing: no movie box, or fragments that state no length', async () => {
    expect(await writeWebmLength(new Blob([cat(ftyp, mdat)]))).toMatchObject({ ok: false, reason: 'mp4-no-length' });
    const fragmented = box('moov', mvhd(1000, 0), box('mvex', box('trex', new Uint8Array(24))));
    expect(await writeWebmLength(new Blob([cat(ftyp, fragmented)]))).toMatchObject({ ok: false, reason: 'mp4-no-length' });
    const withTotal = box('moov', mvhd(1000, 0), box('mvex', box('mehd', u32(0), u32(7000)), box('trex', new Uint8Array(24))));
    expect(await writeWebmLength(new Blob([cat(ftyp, withTotal)]))).toMatchObject({ ok: true, seconds: 7 });
  });

  it('is cut off inside a box', async () => {
    const file = cat(ftyp, mdat, box('moov', mvhd(1000, 4500)));
    expect(await writeWebmLength(new Blob([file.subarray(0, file.length - 10)]))).toMatchObject({ ok: false, reason: 'cut-off' });
  });
});
