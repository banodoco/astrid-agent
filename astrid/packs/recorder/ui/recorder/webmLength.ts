/**
 * Writes a recording's real length into a WebM file, and reads the length of an
 * MP4 that already has one.
 *
 * A browser's recorder hands over WebM in the "live" style: nothing is known
 * when the file starts, so the Segment's Info carries no Duration and sizes are
 * often left unknown. Players then read the file as endless, and Astrid's
 * import has no length to take. {@link writeWebmLength} measures the length from
 * the last cluster, adds it to Info, and returns a new Blob made of slices of
 * the original with a small rewritten header. Nothing else is touched: every
 * block, its time and its bytes are identical, and the original Blob is never
 * changed.
 *
 * Memory stays small whatever the size of the recording. The file is read
 * through a one-megabyte window; known-size clusters are skipped by their size,
 * so only unknown-size ones (a browser's live output) are read through, and only
 * the headers of their blocks are looked at.
 *
 * What it will not touch, with a reason: an empty file, a file that is not WebM,
 * one cut off inside an element, one with encrypted tracks, one with no frames,
 * a layout it cannot place, an MP4 that has no length, and a repair that cannot
 * keep the file's own byte positions (SeekHead, Cues) right.
 *
 * ## Where the new bytes go
 *
 * - An Info that already has a 4- or 8-byte Duration is patched where it is:
 *   nothing moves.
 * - Otherwise Info grows by 11 bytes. If the header before the first cluster has
 *   a Void element, it shrinks by as much, so no later byte moves (only the
 *   header elements between the two shift, and the SeekHead entries pointing at
 *   them are fixed). With no Void the header grows and every cluster moves; the
 *   SeekHead and Cues entries that name a position are rewritten, with their
 *   sizes and any checksum recalculated, and a known Segment size is updated.
 *   A file whose Cluster elements carry their own Position is refused in that
 *   case, because their numbers would be wrong.
 *
 * ## Seeking
 *
 * No Cues are added, because they are not needed for a file that plays from a
 * Blob or from disk:
 *
 * - ffmpeg: a WebM with no Cues seeks by scanning forward from the start of the
 *   file (its Matroska reader falls back to its generic seek). Checked with
 *   ffmpeg 7.1: `-ss` lands on the right frame. It is linear in the file's size.
 * - Chromium: not tried here (no browser). Chromium plays through the same
 *   Matroska reader, so the same fallback should apply to a local Blob; its own
 *   notes call the live format "not seekable", and field reports say a file with
 *   a repaired length still cannot seek while it is streamed over HTTP, which
 *   Astrid does not do. [INFERENCE] until a real browser confirms it.
 *
 * Adding Cues would mean reading every block header of every cluster and placing
 * a new element in the header, which moves every position; that cost and risk is
 * not paid for a benefit nobody has shown is missing.
 */
import {
  Refusal,
  blobReader,
  children,
  concat,
  crc32,
  element,
  float64Bytes,
  idBytes,
  parseHeader,
  readFloat,
  readHeader,
  readUint,
  uintBytes,
  voidBytes,
  sizeBytes,
  type Bytes,
  type Header,
  type Reader,
  type RefusalReason,
} from './ebml';

export type { RefusalReason } from './ebml';

/** The repair did not happen, and why. `message` is plain words for the person. */
export interface LengthRefusal {
  readonly ok: false;
  readonly reason: RefusalReason;
  readonly message: string;
}

export interface WebmMeasure {
  readonly ok: true;
  /** The recording's length: the end of its last frame. */
  readonly seconds: number;
  /** When its last block starts. */
  readonly lastBlockSeconds: number;
  /**
   * `known` when the final frame's duration was in the file (a block duration or
   * the track's default); `unknown` when `seconds` stops at the last block's
   * start, which is short by one frame (video) or packet (audio).
   */
  readonly finalFrame: 'known' | 'unknown';
  /** The length the file already states, or `null` when it states none. */
  readonly storedSeconds: number | null;
  /** Nanoseconds per time tick in this file. */
  readonly timecodeScale: number;
}

export type LengthRepair =
  | {
      readonly ok: true;
      readonly status: 'repaired';
      readonly blob: Blob;
      readonly seconds: number;
      /** `given` when the caller's measured length was used, `recording` when the file's own was. */
      readonly source: 'recording' | 'given';
      /** How the length went in: see the notes above. */
      readonly layout: 'patched-in-place' | 'void-absorbed' | 'header-grew';
    }
  | {
      readonly ok: true;
      readonly status: 'unchanged';
      readonly container: 'webm' | 'mp4';
      /** The length the file already states. */
      readonly seconds: number;
    };

/**
 * A frame, or a packet, does not last this long in a recording made here. The
 * caller's measured length is only trusted this far past the last block, and a
 * stored length within this of the measured one is left alone.
 */
export const MAX_FINAL_FRAME_SECONDS = 1;

/** Header elements read into memory to be rewritten; a real one is a few kilobytes. */
const MAX_REWRITTEN_BYTES = 32 << 20;
const NANOSECONDS = 1e9;
/** How far back from the last block earlier clusters are still read, looking for a track's last block. */
const LOOKBACK_SECONDS = 10;
const DEFAULT_TIMECODE_SCALE = 1_000_000;

const ID = {
  ebml: 0x1a45dfa3,
  docType: 0x4282,
  segment: 0x18538067,
  seekHead: 0x114d9b74,
  seek: 0x4dbb,
  seekPosition: 0x53ac,
  info: 0x1549a966,
  timecodeScale: 0x2ad7b1,
  duration: 0x4489,
  tracks: 0x1654ae6b,
  trackEntry: 0xae,
  trackNumber: 0xd7,
  defaultDuration: 0x23e383,
  contentEncodings: 0x6d80,
  contentEncoding: 0x6240,
  contentEncodingType: 0x5033,
  contentEncryption: 0x5035,
  cluster: 0x1f43b675,
  clusterTimecode: 0xe7,
  clusterPosition: 0xa7,
  simpleBlock: 0xa3,
  blockGroup: 0xa0,
  block: 0xa1,
  blockDuration: 0x9b,
  encryptedBlock: 0xaf,
  cues: 0x1c53bb6b,
  cuePoint: 0xbb,
  cueTrackPositions: 0xb7,
  cueClusterPosition: 0xf1,
  cueCodecState: 0xea,
  cueReference: 0xdb,
  cueRefCluster: 0x96,
  tags: 0x1254c367,
  chapters: 0x1043a770,
  attachments: 0x1941a469,
  void: 0xec,
  crc32: 0xbf,
};

/** Elements that sit directly in a Segment: one of these after a block ends an unknown-size cluster. */
const SEGMENT_CHILDREN = new Set([
  ID.seekHead,
  ID.info,
  ID.tracks,
  ID.cluster,
  ID.cues,
  ID.tags,
  ID.chapters,
  ID.attachments,
]);

/** An element with a known size, placed in the file. */
interface Span {
  readonly id: number;
  readonly start: number;
  readonly dataStart: number;
  readonly end: number;
}

interface Parsed {
  readonly reader: Reader;
  readonly segment: {
    /** Where the Segment's size field starts, and where its data starts. */
    readonly sizeStart: number;
    readonly dataStart: number;
    readonly end: number;
    readonly sizeKnown: boolean;
  };
  /** Every Segment child except clusters, in file order, and the clusters. */
  readonly elements: readonly Span[];
  readonly clusters: readonly Span[];
  readonly info: Span;
  /** The Info element's own bytes, and its children, offsets within those bytes. */
  readonly infoBytes: Uint8Array;
  readonly infoHeader: Header;
  /** Nanoseconds per tick, and each track's frame length in ticks where it states one. */
  readonly timecodeScale: number;
  readonly trackNumbers: ReadonlySet<number>;
  readonly frameTicks: ReadonlyMap<number, number>;
}

interface LastFrames {
  readonly lastStartTicks: number;
  readonly endTicks: number;
  readonly known: boolean;
}

// ---------------------------------------------------------------- reading the file

function refuse(error: unknown): LengthRefusal {
  if (error instanceof Refusal) return { ok: false, reason: error.reason, message: error.message };
  throw error;
}

/** An element, wholly in memory, with its header at offset 0. */
async function load(reader: Reader, span: Span): Promise<{ bytes: Bytes; header: Header }> {
  if (span.end - span.start > MAX_REWRITTEN_BYTES) {
    throw new Refusal('unsupported', 'A header element in the recording is too large to rewrite.');
  }
  const bytes = new Uint8Array(await reader.read(span.start, span.end - span.start));
  return { bytes, header: parseHeader(bytes, 0)! };
}

function child(bytes: Uint8Array, parent: Header, id: number): Uint8Array | null {
  const found = children(bytes, parent).find((c) => c.id === id);
  return found ? bytes.subarray(found.dataStart, found.end!) : null;
}

/** Where the end of an unknown-size cluster is: the next Segment-level element, or the file's end. */
async function unknownClusterEnd(reader: Reader, header: Header): Promise<number> {
  let at = header.dataStart;
  while (at < reader.size) {
    const next = await readHeader(reader, at);
    if (SEGMENT_CHILDREN.has(next.id)) return at;
    if (next.end === null) throw new Refusal('unsupported', 'An element with no stated size sits inside a cluster.');
    if (next.end > reader.size) throw new Refusal('cut-off', 'The recording ends in the middle of a frame.');
    at = next.end;
  }
  return reader.size;
}

async function inspect(blob: Blob): Promise<Parsed> {
  if (blob.size === 0) throw new Refusal('empty', 'The recording is empty.');
  const reader = blobReader(blob);
  const magic = await reader.read(0, 4);
  if (magic.length < 4 || readUint(magic) !== ID.ebml) {
    throw new Refusal('not-webm', 'The file does not start like a WebM recording.');
  }
  const lead = await readHeader(reader, 0);
  if (lead.end === null || lead.end > Math.min(reader.size, 4096)) {
    throw new Refusal(lead.end !== null && lead.end > reader.size ? 'cut-off' : 'not-webm', 'The WebM header is not usable.');
  }
  const leadBytes = new Uint8Array(await reader.read(0, lead.end));
  const docType = child(leadBytes, parseHeader(leadBytes, 0)!, ID.docType);
  if (!docType || new TextDecoder().decode(docType) !== 'webm') {
    throw new Refusal('not-webm', 'The file is a Matroska file, not a WebM one.');
  }
  if (lead.end >= reader.size) throw new Refusal('cut-off', 'The recording stops after its header.');

  const top = await readHeader(reader, lead.end);
  if (top.id !== ID.segment) throw new Refusal('not-webm', 'The WebM file has no segment.');
  const segmentEnd = top.end ?? reader.size;
  if (segmentEnd > reader.size) throw new Refusal('cut-off', 'The recording is shorter than its own header says.');
  if (segmentEnd < reader.size) throw new Refusal('unsupported', 'Something follows the recording\'s segment.');

  const elements: Span[] = [];
  const clusters: Span[] = [];
  for (let at = top.dataStart; at < segmentEnd; ) {
    const header = await readHeader(reader, at);
    if (header.id === ID.crc32) throw new Refusal('unsupported', 'The segment carries a checksum over everything in it.');
    let end = header.end;
    if (end === null) {
      if (header.id !== ID.cluster) throw new Refusal('unsupported', 'An element with no stated size is not a cluster.');
      end = await unknownClusterEnd(reader, header);
    } else if (end > segmentEnd) {
      throw new Refusal('cut-off', 'The recording ends in the middle of an element.');
    }
    const span = { id: header.id, start: header.start, dataStart: header.dataStart, end };
    (header.id === ID.cluster ? clusters : elements).push(span);
    at = end;
  }

  if (clusters.length === 0) throw new Refusal('no-frames', 'The recording has no frames.');
  const info = elements.find((e) => e.id === ID.info);
  const tracks = elements.find((e) => e.id === ID.tracks);
  if (!info || !tracks || info.start > clusters[0].start || tracks.start > clusters[0].start) {
    throw new Refusal('unsupported', 'The recording does not describe its tracks before its frames.');
  }

  const infoLoaded = await load(reader, info);
  const scaleBytes = child(infoLoaded.bytes, infoLoaded.header, ID.timecodeScale);
  const timecodeScale = scaleBytes ? readUint(scaleBytes) : DEFAULT_TIMECODE_SCALE;
  if (timecodeScale === 0) throw new Refusal('unsupported', 'The recording\'s time scale is zero.');

  const tracksLoaded = await load(reader, tracks);
  const frameTicks = new Map<number, number>();
  const trackNumbers = new Set<number>();
  const trackBytes = tracksLoaded.bytes;
  for (const entry of children(trackBytes, tracksLoaded.header)) {
    if (entry.id !== ID.trackEntry) continue;
    const number = child(trackBytes, entry, ID.trackNumber);
    const frame = child(trackBytes, entry, ID.defaultDuration);
    if (number) trackNumbers.add(readUint(number));
    if (number && frame) frameTicks.set(readUint(number), readUint(frame) / timecodeScale);
    // A ContentEncoding of type 1, or one with encryption settings, hides the blocks.
    const encrypted = children(trackBytes, entry)
      .filter((c) => c.id === ID.contentEncodings)
      .flatMap((encodings) => children(trackBytes, encodings))
      .some((encoding) => {
        const type = child(trackBytes, encoding, ID.contentEncodingType);
        return (type !== null && readUint(type) === 1) || child(trackBytes, encoding, ID.contentEncryption) !== null;
      });
    if (encrypted) throw new Refusal('encrypted', 'The recording is encrypted, so its length cannot be read.');
  }

  return {
    reader,
    segment: { sizeStart: top.start + idBytes(ID.segment).length, dataStart: top.dataStart, end: segmentEnd, sizeKnown: top.end !== null },
    elements,
    clusters,
    info,
    infoBytes: infoLoaded.bytes,
    infoHeader: infoLoaded.header,
    timecodeScale,
    trackNumbers,
    frameTicks,
  };
}

// ------------------------------------------------------------- measuring the length

interface BlockTime {
  readonly track: number;
  readonly relative: number;
  readonly frames: number;
  readonly duration: number | null;
}

/** A block's track, its time inside the cluster, and how many frames it holds. */
async function readBlock(reader: Reader, dataStart: number, size: number, duration: number | null): Promise<BlockTime> {
  const bytes = await reader.read(dataStart, Math.min(size, 16));
  const trackLength = Math.clz32(bytes[0] ?? 0) - 23;
  if (trackLength > 8 || bytes.length < trackLength + 3) {
    throw new Refusal('unsupported', 'A block in the recording is damaged.');
  }
  const track = readUint(bytes.subarray(0, trackLength)) & (2 ** (7 * trackLength) - 1);
  const raw = (bytes[trackLength] << 8) | bytes[trackLength + 1];
  const flags = bytes[trackLength + 2];
  const laced = (flags & 0x06) !== 0;
  if (laced && bytes.length < trackLength + 4) throw new Refusal('unsupported', 'A block in the recording is damaged.');
  return { track, relative: raw >= 0x8000 ? raw - 0x10000 : raw, frames: laced ? bytes[trackLength + 3] + 1 : 1, duration };
}

/** The blocks of one cluster, read header by header. */
async function clusterBlocks(parsed: Parsed, cluster: Span): Promise<{ time: number; blocks: BlockTime[] }> {
  const { reader } = parsed;
  let time = 0;
  const blocks: BlockTime[] = [];
  for (let at = cluster.dataStart; at < cluster.end; ) {
    const header = await readHeader(reader, at);
    if (header.end === null || header.end > cluster.end) {
      throw new Refusal('unsupported', 'An element inside a cluster has no usable size.');
    }
    if (header.id === ID.clusterTimecode) {
      time = readUint(await reader.read(header.dataStart, header.size!));
    } else if (header.id === ID.encryptedBlock) {
      throw new Refusal('encrypted', 'The recording is encrypted, so its length cannot be read.');
    } else if (header.id === ID.simpleBlock) {
      blocks.push(await readBlock(reader, header.dataStart, header.size!, null));
    } else if (header.id === ID.blockGroup) {
      let block: Header | null = null;
      let duration: number | null = null;
      for (let inner = header.dataStart; inner < header.end; ) {
        const part = await readHeader(reader, inner);
        if (part.end === null || part.end > header.end) {
          throw new Refusal('unsupported', 'An element inside a block group has no usable size.');
        }
        if (part.id === ID.block) block = part;
        else if (part.id === ID.blockDuration) duration = readUint(await reader.read(part.dataStart, part.size!));
        inner = part.end;
      }
      if (block) blocks.push(await readBlock(reader, block.dataStart, block.size!, duration));
    }
    at = header.end;
  }
  return { time, blocks };
}

/**
 * The last frames of the recording: the latest block start and the latest block
 * end. The last cluster usually holds them all, but a track's last block can be
 * in the cluster before (an audio packet that starts a new cluster), so earlier
 * clusters are read until every track has been seen, or until they are too far
 * back to matter.
 */
async function lastFrames(parsed: Parsed): Promise<LastFrames> {
  const unseen = new Set(parsed.trackNumbers);
  let best: LastFrames | null = null;
  for (let i = parsed.clusters.length - 1; i >= 0; i--) {
    const { time, blocks } = await clusterBlocks(parsed, parsed.clusters[i]);
    if (best && toSeconds(best.lastStartTicks - time, parsed.timecodeScale) > LOOKBACK_SECONDS) break;
    for (const block of blocks) {
      unseen.delete(block.track);
      const start = time + block.relative;
      const frameTicks = parsed.frameTicks.get(block.track);
      const duration = block.duration ?? (frameTicks === undefined ? null : frameTicks * block.frames);
      const end = start + (duration ?? 0);
      if (!best) best = { lastStartTicks: start, endTicks: end, known: duration !== null };
      else {
        const better: boolean = end > best.endTicks || (end === best.endTicks && duration !== null && !best.known);
        best = {
          lastStartTicks: Math.max(best.lastStartTicks, start),
          endTicks: better ? end : best.endTicks,
          known: better ? duration !== null : best.known,
        };
      }
    }
    if (best && unseen.size === 0) break;
  }
  if (!best) throw new Refusal('no-frames', 'The recording has no frames.');
  return best;
}

function storedTicks(parsed: Parsed): number | null {
  const bytes = child(parsed.infoBytes, parsed.infoHeader, ID.duration);
  const value = bytes ? readFloat(bytes) : null;
  return value !== null && Number.isFinite(value) && value > 0 ? value : null;
}

const toSeconds = (ticks: number, scale: number) => (ticks * scale) / NANOSECONDS;

async function measureParsed(parsed: Parsed): Promise<WebmMeasure> {
  const last = await lastFrames(parsed);
  const stored = storedTicks(parsed);
  return {
    ok: true,
    seconds: toSeconds(last.endTicks, parsed.timecodeScale),
    lastBlockSeconds: toSeconds(last.lastStartTicks, parsed.timecodeScale),
    finalFrame: last.known ? 'known' : 'unknown',
    storedSeconds: stored === null ? null : toSeconds(stored, parsed.timecodeScale),
    timecodeScale: parsed.timecodeScale,
  };
}

/**
 * The length of a WebM recording, from its last cluster and that cluster's
 * blocks, with the final frame's duration where the file states it.
 */
export async function measureWebmLength(blob: Blob): Promise<WebmMeasure | LengthRefusal> {
  try {
    return await measureParsed(await inspect(blob));
  } catch (error) {
    return refuse(error);
  }
}

// ---------------------------------------------------------------- rewriting bytes

/** What to do with one child while a master element is rebuilt. */
type Fix = (id: number, data: Uint8Array) => Uint8Array | 'descend' | null | undefined;

/**
 * An element rebuilt from its children: `fix` returns new data for a child, `'descend'`
 * to rebuild a child that is itself rebuilt the same way, `null` to drop it, or
 * `undefined` to copy it. A size field never gets shorter, and a CRC-32 child
 * is calculated again over what follows it.
 */
function rebuild(bytes: Uint8Array, header: Header, fix: Fix, extra: readonly Uint8Array[] = []): Bytes {
  const parts: Uint8Array[] = [];
  let checksummed = false;
  for (const c of children(bytes, header)) {
    if (c.id === ID.crc32) {
      checksummed = true;
      continue;
    }
    const fixed = fix(c.id, bytes.subarray(c.dataStart, c.end!));
    if (fixed === undefined) parts.push(bytes.subarray(c.start, c.end!));
    else if (fixed === 'descend') parts.push(rebuild(bytes, c, fix));
    else if (fixed !== null) parts.push(element(c.id, fixed, sizeLengthOf(c)));
  }
  parts.push(...extra);
  const body = concat(parts);
  return element(header.id, checksummed ? concat([element(ID.crc32, crc32(body)), body]) : body, sizeLengthOf(header));
}

const sizeLengthOf = (header: Header) => header.dataStart - header.start - idBytes(header.id).length;

function float32Bytes(value: number): Bytes {
  const out = new Uint8Array(4);
  new DataView(out.buffer).setFloat32(0, value);
  return out;
}

/** Info with `ticks` as its Duration; a 4- or 8-byte Duration is overwritten at its own width. */
function infoWithDuration(parsed: Parsed, ticks: number): { bytes: Bytes; inPlace: boolean } {
  const existing = child(parsed.infoBytes, parsed.infoHeader, ID.duration);
  const inPlace = existing !== null && (existing.length === 4 || existing.length === 8);
  const bytes = rebuild(
    parsed.infoBytes,
    parsed.infoHeader,
    (id, data) => (id === ID.duration ? (data.length === 4 ? float32Bytes(ticks) : data.length === 8 ? float64Bytes(ticks) : null) : undefined),
    inPlace ? [] : [element(ID.duration, float64Bytes(ticks))],
  );
  return { bytes, inPlace };
}

interface Edit {
  readonly start: number;
  readonly end: number;
  readonly bytes: Bytes;
}

/** How far a position of the original file moves once `edits` (sorted, disjoint) are applied. */
function shiftFor(edits: readonly Edit[]): (position: number) => number {
  return (position) => {
    let shift = 0;
    for (const edit of edits) {
      if (edit.end <= position) shift += edit.bytes.length - (edit.end - edit.start);
      else if (edit.start < position) {
        throw new Refusal('would-shift', 'A stored position points into the middle of a header element that has to change.');
      }
    }
    return shift;
  };
}

/** SeekHead or Cues: header elements whose numbers are positions within the Segment. */
function positionsRewriter(parsed: Parsed, bytes: Uint8Array, header: Header): (shift: (position: number) => number) => Bytes {
  const positionIds = header.id === ID.seekHead ? [ID.seekPosition] : [ID.cueClusterPosition, ID.cueCodecState, ID.cueRefCluster];
  const masters = header.id === ID.seekHead ? [ID.seek] : [ID.cuePoint, ID.cueTrackPositions, ID.cueReference];
  return (shift) =>
    rebuild(bytes, header, function fix(id, data) {
      if (masters.includes(id)) return 'descend';
      if (!positionIds.includes(id)) return undefined;
      const position = readUint(data);
      return uintBytes(position + shift(parsed.segment.dataStart + position), data.length);
    });
}

interface Plan {
  readonly edits: readonly Edit[];
  readonly shift: (position: number) => number;
  readonly layout: 'patched-in-place' | 'void-absorbed' | 'header-grew';
}

/**
 * The edits that put the new Info in, with any Void shrunk to make room and every
 * stored position moved to match. Sizes only ever grow, and the rewritten
 * positions are recalculated until they and the shift agree.
 */
async function plan(parsed: Parsed, ticks: number): Promise<Plan> {
  const firstCluster = parsed.clusters[0].start;
  const { bytes: infoBytes, inPlace } = infoWithDuration(parsed, ticks);
  const infoEdit: Edit = { start: parsed.info.start, end: parsed.info.end, bytes: infoBytes };
  const growth = infoBytes.length - (parsed.info.end - parsed.info.start);
  if (growth === 0 && inPlace) return { edits: [infoEdit], shift: () => 0, layout: 'patched-in-place' };

  const positional = await Promise.all(
    parsed.elements
      .filter((e) => e.id === ID.seekHead || e.id === ID.cues)
      .map(async (span) => {
        const { bytes, header } = await load(parsed.reader, span);
        return { span, bytes, rewrite: positionsRewriter(parsed, bytes, header) };
      }),
  );
  const voids = growth === 0 ? [] : parsed.elements.filter((e) => e.id === ID.void && e.start < firstCluster);

  for (const room of [...voids, null]) {
    const solved = solve(room);
    if (solved) {
      const moved = solved.shift(firstCluster);
      if (moved !== 0 && (await firstClusterHasPosition(parsed))) {
        throw new Refusal('would-shift', 'The recording\'s clusters carry their own positions, which would be wrong after the move.');
      }
      return { ...solved, layout: room ? 'void-absorbed' : 'header-grew' };
    }
  }
  throw new Refusal('would-shift', 'The recording\'s stored positions could not be kept right.');

  function solve(room: Span | null): Omit<Plan, 'layout'> | null {
    let current = positional.map((p) => p.bytes);
    for (let pass = 0; pass < 8; pass++) {
      const edits: Edit[] = [infoEdit, ...positional.map((p, i) => ({ start: p.span.start, end: p.span.end, bytes: current[i] }))];
      if (room) {
        const absorbed = edits.reduce((sum, e) => sum + (e.start < firstCluster ? e.bytes.length - (e.end - e.start) : 0), 0);
        const left = room.end - room.start - absorbed;
        if (left !== 0 && left < 2) return null;
        edits.push({ start: room.start, end: room.end, bytes: left === 0 ? new Uint8Array(0) : voidBytes(left) });
      }
      edits.sort((a, b) => a.start - b.start);
      const shift = shiftFor(edits);
      const next = positional.map((p) => p.rewrite(shift));
      if (next.every((bytes, i) => bytes.length === current[i].length)) {
        // Settled: the sizes the shift was worked out from are the sizes written.
        const settled = edits.map((e) => {
          const i = positional.findIndex((p) => p.span.start === e.start);
          return i >= 0 ? { ...e, bytes: next[i] } : e;
        });
        return { edits: settled.filter((e) => !unchanged(e)), shift };
      }
      current = next;
    }
    return null;
  }

  /** A SeekHead or Cues whose numbers did not move needs no edit. */
  function unchanged(edit: Edit): boolean {
    const original = positional.find((p) => p.span.start === edit.start)?.bytes;
    return !!original && original.length === edit.bytes.length && original.every((byte, i) => byte === edit.bytes[i]);
  }
}

/** Whether the first cluster stores its own Position, which no producer here writes. */
async function firstClusterHasPosition(parsed: Parsed): Promise<boolean> {
  const cluster = parsed.clusters[0];
  for (let at = cluster.dataStart; at < cluster.end; ) {
    const header = await readHeader(parsed.reader, at);
    if (header.id === ID.clusterPosition) return true;
    if (header.id === ID.simpleBlock || header.id === ID.blockGroup || header.end === null) return false;
    at = header.end;
  }
  return false;
}

// -------------------------------------------------------------------- the repair

/**
 * Returns `blob` with its real length written in, as a new Blob built from
 * slices of the original and a small rewritten header, or says why it will not.
 * The original is never changed.
 *
 * `measuredSeconds` is the length the caller measured while recording. It is
 * used only when the file cannot state its own final frame and the number is
 * between the last block's start and one second after it; otherwise the file's
 * own measure is written, and `source` says which.
 *
 * A file that already states its length (within a second of the measure) comes
 * back `unchanged`, and so does an MP4 that has one.
 */
export async function writeWebmLength(blob: Blob, measuredSeconds?: number): Promise<LengthRepair | LengthRefusal> {
  try {
    if (await looksLikeMp4(blob)) return await mp4Length(blob);
    const parsed = await inspect(blob);
    const measure = await measureParsed(parsed);
    if (measure.storedSeconds !== null && Math.abs(measure.storedSeconds - measure.seconds) <= MAX_FINAL_FRAME_SECONDS) {
      return { ok: true, status: 'unchanged', container: 'webm', seconds: measure.storedSeconds };
    }
    const useGiven =
      measuredSeconds !== undefined &&
      measure.finalFrame === 'unknown' &&
      measuredSeconds >= measure.lastBlockSeconds &&
      measuredSeconds - measure.lastBlockSeconds <= MAX_FINAL_FRAME_SECONDS;
    const seconds = useGiven ? measuredSeconds : measure.seconds;
    const ticks = (seconds * NANOSECONDS) / parsed.timecodeScale;

    const { edits, shift, layout } = await plan(parsed, ticks);
    const headerEdits: Edit[] = [];
    let growth = edits.reduce((sum, e) => sum + e.bytes.length - (e.end - e.start), 0);
    let sizeFieldGrowth = 0;
    if (parsed.segment.sizeKnown) {
      const oldField = parsed.segment.dataStart - parsed.segment.sizeStart;
      const field = sizeBytes(parsed.segment.end - parsed.segment.dataStart + growth, oldField);
      sizeFieldGrowth = field.length - oldField;
      headerEdits.push({ start: parsed.segment.sizeStart, end: parsed.segment.dataStart, bytes: field });
    }
    growth += sizeFieldGrowth;

    const parts: BlobPart[] = [];
    let at = 0;
    for (const edit of [...headerEdits, ...edits]) {
      parts.push(blob.slice(at, edit.start), edit.bytes);
      at = edit.end;
    }
    parts.push(blob.slice(at));
    const repaired = new Blob(parts, { type: blob.type });

    await verify(repaired, parsed, ticks, (position) => position + shift(position) + sizeFieldGrowth);
    if (repaired.size !== blob.size + growth) throw new Refusal('unsupported', 'The repaired recording came out the wrong size, so it was not used.');
    return { ok: true, status: 'repaired', blob: repaired, seconds, source: useGiven ? 'given' : 'recording', layout };
  } catch (error) {
    return refuse(error);
  }
}

// ------------------------------------------------- cutting off an unfinished file

/** A size field that has to say what is left of the file once it is cut short. */
interface SizeField {
  readonly start: number;
  readonly width: number;
  readonly dataStart: number;
}

/** Where an unfinished recording ends cleanly, and the two sizes that have to agree with it. */
interface TrimPoint {
  /** The end of the last whole block: one byte past it is the new end of the file. */
  readonly end: number;
  readonly segment: SizeField | null;
  readonly cluster: SizeField | null;
  /** Where the Segment's data starts: positions in a SeekHead are counted from here. */
  readonly segmentDataStart: number;
  /** The SeekHead, whose entries can name elements the trim drops. */
  readonly seekHead: Span | null;
}

/** The header at `offset`, or `null` when the file ends inside it rather than throwing. */
async function headerOrNull(reader: Reader, offset: number): Promise<Header | null> {
  const bytes = await reader.read(offset, 12);
  const header = parseHeader(bytes, 0);
  return header === null ? null : { ...header, start: offset, dataStart: offset + header.dataStart, end: header.end === null ? null : offset + header.end };
}

const sizeFieldOf = (id: number, header: Header): SizeField => ({
  start: header.start + idBytes(id).length,
  width: header.dataStart - header.start - idBytes(id).length,
  dataStart: header.dataStart,
});

/**
 * The end of the last whole block in a recording that was cut off mid-write, with
 * the Segment size and the size of the cluster that block sits in. A recorder
 * hands its file over in pieces, and a piece boundary is not an element boundary:
 * an interrupted recording usually ends inside a block, which is why its length
 * cannot be read at all. Everything from the first half-written element on is
 * what the trim drops; the blocks before it are untouched.
 *
 * `null` when nothing whole is left to keep.
 */
async function lastWholeBlock(reader: Reader): Promise<TrimPoint | null> {
  const lead = await headerOrNull(reader, 0);
  if (!lead || lead.id !== ID.ebml) throw new Refusal('not-webm', 'The file does not start like a WebM recording.');
  if (lead.end === null || lead.end > reader.size) throw new Refusal('cut-off', 'The recording stops inside its own header.');
  const top = await headerOrNull(reader, lead.end);
  if (!top) throw new Refusal('cut-off', 'The recording stops after its header.');
  if (top.id !== ID.segment) throw new Refusal('not-webm', 'The WebM file has no segment.');
  const segment = top.end === null ? null : sizeFieldOf(ID.segment, top);

  let seekHead: Span | null = null;
  let found: TrimPoint | null = null;
  for (let at = top.dataStart; at < reader.size; ) {
    const header = await headerOrNull(reader, at);
    if (!header) break;
    if (header.id !== ID.cluster) {
      // Nothing in the recording is worth keeping past a header element that does
      // not fit: what follows it would be read at the wrong offsets.
      if (header.end === null || header.end > reader.size) break;
      if (header.id === ID.seekHead) seekHead = { id: header.id, start: header.start, dataStart: header.dataStart, end: header.end };
      at = header.end;
      continue;
    }
    // Inside a cluster: its own children, until the next element that belongs to
    // the Segment (which is where a cluster with no stated size ends), the end of
    // the file, or the first element the file cannot hold whole.
    const cluster = header.end === null ? null : sizeFieldOf(ID.cluster, header);
    let whole: number | null = null;
    let next: number | null = null;
    for (let inner = header.dataStart; inner < reader.size; ) {
      const part = await headerOrNull(reader, inner);
      if (!part) break;
      if (SEGMENT_CHILDREN.has(part.id)) {
        next = part.start;
        break;
      }
      if (part.end === null || part.end > reader.size) break;
      if (part.id === ID.simpleBlock || part.id === ID.blockGroup) whole = part.end;
      inner = part.end;
    }
    // A cluster with no whole block in it is dropped with the rest: the run of
    // blocks the file keeps has to end at a block.
    if (whole !== null) found = { end: whole, segment, cluster, segmentDataStart: top.dataStart, seekHead };
    if (next === null) break;
    at = next;
  }
  return found;
}

export type LengthTrim =
  | { readonly ok: true; readonly status: 'whole' }
  | { readonly ok: true; readonly status: 'trimmed'; readonly blob: Blob; readonly droppedBytes: number };

/**
 * The recording without its unfinished tail, for a take that was interrupted:
 * everything from the last whole block on is dropped, and the Segment size and
 * the size of the cluster that block sits in are written to match. An
 * unknown-size cluster states nothing, so nothing is written for it.
 *
 * `whole` when the file already ends on a block boundary — a recording stopped by
 * the person ends on one, so nothing is dropped. A file with no whole block to
 * keep is refused with the reason its length cannot be read either; the caller
 * keeps the pieces as they are.
 */
export async function trimUnfinishedWebm(blob: Blob): Promise<LengthTrim | LengthRefusal> {
  try {
    const reader = blobReader(blob);
    const point = await lastWholeBlock(reader);
    if (point === null) throw new Refusal('cut-off', 'The recording has no whole frame in it.');
    if (point.end >= blob.size) return { ok: true, status: 'whole' };
    const edits: Edit[] = [];
    for (const field of [point.segment, point.cluster]) {
      // Only ever shorter: a size that shrank never needs a wider field.
      if (field) edits.push({ start: field.start, end: field.start + field.width, bytes: sizeBytes(point.end - field.dataStart, field.width) });
    }
    if (point.seekHead) {
      const seekBytes = await seekHeadWithoutTheDroppedTail(reader, point);
      if (seekBytes) edits.push({ start: point.seekHead.dataStart, end: point.seekHead.end, bytes: seekBytes });
    }
    edits.sort((a, b) => a.start - b.start);
    const parts: BlobPart[] = [];
    let at = 0;
    for (const edit of edits) {
      parts.push(blob.slice(at, edit.start), edit.bytes);
      at = edit.end;
    }
    parts.push(blob.slice(at, point.end));
    return { ok: true, status: 'trimmed', blob: new Blob(parts, { type: blob.type }), droppedBytes: blob.size - point.end };
  } catch (error) {
    return refuse(error);
  }
}

/**
 * The SeekHead's own bytes with every entry that names something the trim dropped
 * replaced by a Void of the same length, so nothing is left pointing past the end
 * of the file and nothing after it moves. `null` when every entry still resolves.
 */
async function seekHeadWithoutTheDroppedTail(reader: Reader, point: TrimPoint): Promise<Uint8Array | null> {
  const span = point.seekHead!;
  const loaded = await load(reader, span);
  let changed = false;
  const parts: Uint8Array[] = [];
  for (const entry of children(loaded.bytes, loaded.header)) {
    const position = child(loaded.bytes, entry, ID.seekPosition);
    // Positions in a SeekHead are counted from the start of the Segment's data.
    if (position !== null && point.segmentDataStart + readUint(position) >= point.end) {
      parts.push(voidBytes(entry.end! - entry.start));
      changed = true;
    } else {
      parts.push(loaded.bytes.subarray(entry.start, entry.end!));
    }
  }
  return changed ? concat(parts) : null;
}

/**
 * Reads the repaired file back where the plan put things: Info with the length,
 * and a cluster at the new place of the first and of the last one.
 */
async function verify(repaired: Blob, parsed: Parsed, ticks: number, moved: (position: number) => number): Promise<void> {
  const reader = blobReader(repaired);
  const info = await readHeader(reader, moved(parsed.info.start));
  const infoBytes = new Uint8Array(await reader.read(info.start, info.end! - info.start));
  const duration = child(infoBytes, parseHeader(infoBytes, 0)!, ID.duration);
  const stored = duration ? readFloat(duration) : null;
  if (stored === null || Math.abs(stored - ticks) > Math.max(1, Math.abs(ticks)) * 1e-6) {
    throw new Refusal('unsupported', 'The repaired recording does not state the length it was given, so it was not used.');
  }
  for (const cluster of [parsed.clusters[0], parsed.clusters[parsed.clusters.length - 1]]) {
    if ((await readHeader(reader, moved(cluster.start))).id !== ID.cluster) {
      throw new Refusal('unsupported', 'A cluster is not where the repair put it, so the repair was not used.');
    }
  }
}

// ------------------------------------------------------------------------- MP4

async function looksLikeMp4(blob: Blob): Promise<boolean> {
  const head = new Uint8Array(await blob.slice(4, 8).arrayBuffer());
  return head.length === 4 && String.fromCharCode(...head) === 'ftyp';
}

interface Box {
  readonly type: string;
  readonly dataStart: number;
  readonly end: number;
}

async function readBox(reader: Reader, at: number, limit: number): Promise<Box> {
  const bytes = await reader.read(at, 16);
  if (bytes.length < 8) throw new Refusal('cut-off', 'The MP4 ends in the middle of a box.');
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const type = String.fromCharCode(...bytes.subarray(4, 8));
  let size = view.getUint32(0);
  let header = 8;
  if (size === 1) {
    if (bytes.length < 16) throw new Refusal('cut-off', 'The MP4 ends in the middle of a box.');
    size = view.getUint32(8) * 2 ** 32 + view.getUint32(12);
    header = 16;
  } else if (size === 0) {
    size = limit - at;
  }
  if (size < header || at + size > limit) throw new Refusal('cut-off', `The MP4 ends in the middle of its ${type} box.`);
  return { type, dataStart: at + header, end: at + size };
}

async function findBox(reader: Reader, from: number, to: number, type: string): Promise<Box | null> {
  for (let at = from; at < to; ) {
    const box = await readBox(reader, at, to);
    if (box.type === type) return box;
    at = box.end;
  }
  return null;
}

/** A movie header's or fragment header's length in its own time units; all ones means "not known". */
function boxDuration(bytes: Uint8Array, offsets: { v0: number; v1: number }): number | null {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const wide = bytes[0] === 1;
  const at = wide ? offsets.v1 : offsets.v0;
  if (bytes.length < at + (wide ? 8 : 4)) return null;
  const value = wide ? view.getUint32(at) * 2 ** 32 + view.getUint32(at + 4) : view.getUint32(at);
  const unknown = wide ? value >= 2 ** 53 : value === 0xffffffff;
  return value === 0 || unknown ? null : value;
}

/**
 * The length an MP4 already states (its movie header, or its fragment header),
 * or what is missing. MP4 is never rewritten.
 */
export async function mp4Length(blob: Blob): Promise<LengthRepair | LengthRefusal> {
  try {
    const reader = blobReader(blob);
    const movie = await findBox(reader, 0, reader.size, 'moov');
    if (!movie) {
      return { ok: false, reason: 'mp4-no-length', message: 'The MP4 has no movie box, so it states no length; the recording was not finished.' };
    }
    const header = await findBox(reader, movie.dataStart, movie.end, 'mvhd');
    if (!header) throw new Refusal('unsupported', 'The MP4\'s movie box has no header.');
    const bytes = new Uint8Array(await reader.read(header.dataStart, Math.min(header.end - header.dataStart, 36)));
    // Version 0 and 1 put the time scale after two stamps of 4 or 8 bytes, then the length.
    const scale = new DataView(bytes.buffer).getUint32(bytes[0] === 1 ? 20 : 12);
    let length = boxDuration(bytes, { v0: 16, v1: 24 });
    if (length === null) {
      const extension = await findBox(reader, movie.dataStart, movie.end, 'mvex');
      const fragment = extension && (await findBox(reader, extension.dataStart, extension.end, 'mehd'));
      if (fragment) {
        length = boxDuration(new Uint8Array(await reader.read(fragment.dataStart, Math.min(fragment.end - fragment.dataStart, 12))), { v0: 4, v1: 4 });
      }
    }
    if (length === null || scale === 0) {
      return {
        ok: false,
        reason: 'mp4-no-length',
        message: 'The MP4 is made of fragments and states no total length, in neither its movie header nor a fragment header.',
      };
    }
    return { ok: true, status: 'unchanged', container: 'mp4', seconds: length / scale };
  } catch (error) {
    return refuse(error);
  }
}
