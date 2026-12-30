/**
 * The byte-level parts of EBML (the container under WebM) that `webmLength.ts`
 * needs: reading a file through a small moving window, reading and writing
 * element headers and numbers, and the checksum some writers put in an element.
 *
 * Nothing here knows what any element means.
 */

/** How the length work can end without a repaired file. */
export type RefusalReason =
  | 'empty'
  | 'not-webm'
  | 'cut-off'
  | 'encrypted'
  | 'unsupported'
  | 'no-frames'
  | 'would-shift'
  | 'mp4-no-length';

/** Thrown inside the module and turned into a `{ ok: false }` result at its edge. */
export class Refusal extends Error {
  constructor(
    readonly reason: RefusalReason,
    message: string,
  ) {
    super(message);
  }
}

/**
 * One slice of a recording is read at a time, whatever the recording's size. A
 * slice starts small and doubles while the reading keeps going forward, up to this;
 * a jump elsewhere (over a block, over a cluster) starts small again.
 */
export const WINDOW_BYTES = 1 << 20;
const FIRST_WINDOW_BYTES = 4096;

/** The longest element header: a 4-byte id and an 8-byte size. */
const MAX_HEADER_BYTES = 12;

export interface Reader {
  readonly size: number;
  /**
   * The bytes at `[offset, offset + length)`, cut short at the end of the file.
   * The view is only good until the next call that moves the window; callers
   * parse it at once or copy what they keep.
   */
  read(offset: number, length: number): Promise<Uint8Array>;
}

/** Reads a Blob through a window of up to a megabyte; a request outside the window moves it. */
export function blobReader(blob: Blob): Reader {
  let base = 0;
  let window = new Uint8Array(0);
  let next = FIRST_WINDOW_BYTES;
  return {
    size: blob.size,
    async read(offset, length) {
      const end = Math.min(offset + length, blob.size);
      if (offset < base || end > base + window.length) {
        const forward = offset >= base && offset - (base + window.length) < window.length;
        next = forward ? Math.min(next * 2, WINDOW_BYTES) : FIRST_WINDOW_BYTES;
        const wanted = Math.min(Math.max(end - offset, next), blob.size - offset);
        window = new Uint8Array(await blob.slice(offset, offset + wanted).arrayBuffer());
        base = offset;
      }
      return window.subarray(offset - base, end - base);
    },
  };
}

/** An element's header: where it starts, where its data starts, and how long the data is. */
export interface Header {
  readonly id: number;
  readonly start: number;
  readonly dataStart: number;
  /** `null` when the writer left the size unknown (live recordings do this). */
  readonly size: number | null;
  /** `dataStart + size`, or `null` with the size. */
  readonly end: number | null;
}

/** The header at `at` in `bytes`, or `null` when the bytes end inside it. */
export function parseHeader(bytes: Uint8Array, at: number): Header | null {
  const first = bytes[at];
  if (first === undefined) return null;
  const idLength = Math.clz32(first) - 23;
  if (idLength > 4) throw new Refusal('unsupported', 'The recording has an element the reader cannot place.');
  if (at + idLength >= bytes.length) return null;
  let id = 0;
  for (let i = 0; i < idLength; i++) id = id * 256 + bytes[at + i];
  const sizeFirst = bytes[at + idLength];
  const sizeLength = Math.clz32(sizeFirst) - 23;
  if (sizeLength > 8) throw new Refusal('unsupported', 'The recording has a size the reader cannot place.');
  if (at + idLength + sizeLength > bytes.length) return null;
  let size = sizeFirst & (0xff >> sizeLength);
  let unknown = size === 0xff >> sizeLength;
  for (let i = 1; i < sizeLength; i++) {
    const byte = bytes[at + idLength + i];
    size = size * 256 + byte;
    unknown = unknown && byte === 0xff;
  }
  const dataStart = at + idLength + sizeLength;
  return unknown
    ? { id, start: at, dataStart, size: null, end: null }
    : { id, start: at, dataStart, size, end: dataStart + size };
}

/**
 * The header at `offset` in the file. A header that stops at the end of the file
 * means the recording was cut off there.
 */
export async function readHeader(reader: Reader, offset: number): Promise<Header> {
  const bytes = await reader.read(offset, MAX_HEADER_BYTES);
  const header = parseHeader(bytes, 0);
  if (!header) throw new Refusal('cut-off', 'The recording ends in the middle of an element.');
  return { ...header, start: offset, dataStart: offset + header.dataStart, end: header.end === null ? null : offset + header.end };
}

/** Headers of the elements inside `parent`, which must be wholly in `bytes`. */
export function children(bytes: Uint8Array, parent: Header): Header[] {
  const found: Header[] = [];
  let at = parent.dataStart;
  while (at < parent.end!) {
    const child = parseHeader(bytes, at);
    if (!child || child.end === null || child.end > parent.end!) {
      throw new Refusal('unsupported', 'An element in the recording is damaged.');
    }
    found.push(child);
    at = child.end;
  }
  return found;
}

export function readUint(bytes: Uint8Array): number {
  let value = 0;
  for (const byte of bytes) value = value * 256 + byte;
  return value;
}

/** A 4- or 8-byte float; any other size is not a usable number. */
export function readFloat(bytes: Uint8Array): number | null {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  if (bytes.length === 4) return view.getFloat32(0);
  if (bytes.length === 8) return view.getFloat64(0);
  return null;
}

/** Bytes this module made itself, which a Blob accepts as a part. */
export type Bytes = Uint8Array<ArrayBuffer>;

export function concat(parts: readonly Uint8Array[]): Bytes {
  const out = new Uint8Array(parts.reduce((sum, part) => sum + part.length, 0));
  let at = 0;
  for (const part of parts) {
    out.set(part, at);
    at += part.length;
  }
  return out;
}

export function idBytes(id: number): Bytes {
  const length = id > 0xffffff ? 4 : id > 0xffff ? 3 : id > 0xff ? 2 : 1;
  const out = new Uint8Array(length);
  for (let i = length - 1, rest = id; i >= 0; i--, rest = Math.floor(rest / 256)) out[i] = rest % 256;
  return out;
}

/** A size of at least `minLength` bytes; the all-ones pattern is reserved for "unknown". */
export function sizeBytes(size: number, minLength = 1): Bytes {
  let length = Math.max(minLength, 1);
  while (length < 8 && size >= 2 ** (7 * length) - 1) length++;
  const out = new Uint8Array(length);
  for (let i = length - 1, rest = size; i >= 0; i--, rest = Math.floor(rest / 256)) out[i] = rest % 256;
  out[0] |= 0x80 >> (length - 1);
  return out;
}

/** An unsigned number in at least `minLength` bytes. */
export function uintBytes(value: number, minLength = 1): Bytes {
  let length = Math.max(minLength, 1);
  while (length < 8 && value >= 2 ** (8 * length)) length++;
  const out = new Uint8Array(length);
  for (let i = length - 1, rest = value; i >= 0; i--, rest = Math.floor(rest / 256)) out[i] = rest % 256;
  return out;
}

export function float64Bytes(value: number): Bytes {
  const out = new Uint8Array(8);
  new DataView(out.buffer).setFloat64(0, value);
  return out;
}

/** The whole element; the size field is at least `minSizeLength` bytes. */
export function element(id: number, data: Uint8Array, minSizeLength = 1): Bytes {
  return concat([idBytes(id), sizeBytes(data.length, minSizeLength), data]);
}

/** A Void element exactly `total` bytes long (the smallest possible is 2). */
export function voidBytes(total: number): Bytes {
  for (let sizeLength = 1; sizeLength <= 8; sizeLength++) {
    const data = total - 1 - sizeLength;
    if (data >= 0 && data < 2 ** (7 * sizeLength) - 1) {
      const out = new Uint8Array(total);
      out[0] = 0xec;
      out.set(sizeBytes(data, sizeLength), 1);
      return out;
    }
  }
  throw new RangeError('A Void element cannot be that long.');
}

const CRC_TABLE = Array.from({ length: 256 }, (_, n) => {
  let c = n;
  for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
  return c >>> 0;
});

/** The checksum EBML stores (little-endian) in a CRC-32 element: zlib's CRC-32. */
export function crc32(bytes: Uint8Array): Bytes {
  let crc = 0xffffffff;
  for (const byte of bytes) crc = CRC_TABLE[(crc ^ byte) & 0xff] ^ (crc >>> 8);
  const out = new Uint8Array(4);
  new DataView(out.buffer).setUint32(0, (crc ^ 0xffffffff) >>> 0, true);
  return out;
}
