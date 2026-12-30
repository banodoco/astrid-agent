/**
 * The voice-only take's own pieces: the samples it writes, the header it makes at
 * the end, and the worklet that hands the samples over.
 *
 * The worklet's source is run here for real, against a stand-in
 * `AudioWorkletProcessor`, because it only ever runs in a browser's audio thread
 * and a mistake in it would otherwise show up as a silent recording.
 */
import { describe, expect, it } from 'vitest';
import {
  VOICE_FORMAT,
  WORKLET_BLOCK_SAMPLES,
  WORKLET_METER_SAMPLES,
  WORKLET_NAME,
  WORKLET_SOURCE,
  createPcmPieces,
  encodePcm,
  parsePcmMime,
  pcmMime,
  pcmSeconds,
  wavFile,
  wavHeader,
} from '../../../astrid/packs/recorder/ui/recorder/voiceCapture';

const bytesOf = async (blob: Blob) => new Uint8Array(await blob.arrayBuffer());

describe('PCM samples', () => {
  it('writes 24-bit little-endian samples, clipped to full scale, with NaN as silence', () => {
    const bytes = encodePcm(Float32Array.of(0, 1, -1, 0.5, 2, -2, NaN), 24);
    const view = new DataView(bytes.buffer);
    const sample = (i: number) => (view.getUint8(i * 3) | (view.getUint8(i * 3 + 1) << 8) | (view.getInt8(i * 3 + 2) << 16));
    expect([0, 1, 2, 3, 4, 5, 6].map(sample)).toEqual([0, 8388607, -8388607, 4194304, 8388607, -8388607, 0]);
    expect(bytes.length).toBe(21);
  });

  it('writes 16-bit samples when asked', () => {
    const bytes = encodePcm(Float32Array.of(0.5, -1), 16);
    const view = new DataView(bytes.buffer);
    expect([view.getInt16(0, true), view.getInt16(2, true)]).toEqual([16384, -32767]);
  });
});

describe('the WAV header, made at the end', () => {
  it('states the format and the length of the samples that were saved', () => {
    const header = wavHeader(VOICE_FORMAT, 144_000);
    const view = new DataView(header.buffer);
    const text = (at: number) => String.fromCharCode(...header.subarray(at, at + 4));
    expect([text(0), text(8), text(12), text(36)]).toEqual(['RIFF', 'WAVE', 'fmt ', 'data']);
    expect(view.getUint32(4, true)).toBe(36 + 144_000);
    expect(view.getUint16(20, true)).toBe(1);
    expect(view.getUint16(22, true)).toBe(1);
    expect(view.getUint32(24, true)).toBe(48_000);
    expect(view.getUint32(28, true)).toBe(144_000);
    expect(view.getUint16(32, true)).toBe(3);
    expect(view.getUint16(34, true)).toBe(24);
    expect(view.getUint32(40, true)).toBe(144_000);
  });

  it('refuses a recording a WAV file cannot hold', () => {
    expect(() => wavHeader(VOICE_FORMAT, 2 ** 32)).toThrow(RangeError);
  });

  it('joins the header to the saved samples without changing them', async () => {
    const samples = new Blob([Uint8Array.of(1, 2, 3, 4, 5, 6)], { type: pcmMime(VOICE_FORMAT) });
    const file = wavFile(VOICE_FORMAT, samples);
    expect(file.type).toBe('audio/wav');
    const bytes = await bytesOf(file);
    expect(bytes.length).toBe(50);
    expect([...bytes.subarray(44)]).toEqual([1, 2, 3, 4, 5, 6]);
    expect(new DataView(bytes.buffer).getUint32(40, true)).toBe(6);
  });

  it('is told what the pieces are by their type, and says so again later', () => {
    const mime = pcmMime({ rate: 44_100, bits: 16 });
    expect(parsePcmMime(mime)).toEqual({ rate: 44_100, bits: 16 });
    expect(parsePcmMime('video/webm;codecs=vp9,opus')).toBeNull();
    expect(pcmSeconds(288_000, VOICE_FORMAT)).toBe(2);
  });
});

describe('pieces of a voice take', () => {
  it('hands over a piece once it holds enough, keeps nothing back, and flushes the rest', async () => {
    const pieces: Blob[] = [];
    const writer = createPcmPieces({ format: VOICE_FORMAT, pieceSamples: 2048, onPiece: (piece) => pieces.push(piece) });
    for (let i = 0; i < 5; i++) writer.write(new Float32Array(1024).fill(0.25));
    expect(pieces.map((piece) => piece.size)).toEqual([2048 * 3, 2048 * 3]);
    expect(writer.samples).toBe(5120);
    writer.flush();
    writer.flush();
    expect(pieces.map((piece) => piece.size)).toEqual([2048 * 3, 2048 * 3, 1024 * 3]);
    expect(pieces[0].type).toBe(pcmMime(VOICE_FORMAT));
  });
});

// ------------------------------------------------------------------- the worklet

interface Posted {
  readonly data: unknown;
  readonly transfer: unknown;
}

interface Block {
  readonly peak: number;
  readonly block: Float32Array;
}

/** What the processor posted, read as a block message. Only used where a block is expected. */
const asBlock = (posted: Posted): Block => posted.data as Block;

function makeProcessor() {
  const posted: Posted[] = [];
  class Processor {
    port = {
      onmessage: null as ((event: { data: unknown }) => void) | null,
      postMessage: (data: unknown, transfer?: unknown) => posted.push({ data, transfer }),
    };
  }
  let registered: { name: string; cls: new () => Processor & { process(inputs: Float32Array[][]): boolean } } | null = null;
  new Function('AudioWorkletProcessor', 'registerProcessor', WORKLET_SOURCE)(Processor, (name: string, cls: never) => {
    registered = { name, cls };
  });
  const found = registered as unknown as NonNullable<typeof registered>;
  const processor = new found.cls();
  const send = (message: string) => processor.port.onmessage?.({ data: message });
  const quantum = (value: number, length = 128) => [[new Float32Array(length).fill(value)]];
  return { name: found.name, processor, posted, send, quantum };
}

describe('the capture worklet', () => {
  it('registers under its own name', () => {
    expect(makeProcessor().name).toBe(WORKLET_NAME);
  });

  it('only reports a level until it is told to keep samples', () => {
    const { processor, posted, quantum } = makeProcessor();
    const quanta = WORKLET_METER_SAMPLES / 128;
    for (let i = 0; i < quanta * 2; i++) expect(processor.process(quantum(i === 3 ? -0.8 : 0.1))).toBe(true);
    expect(posted).toHaveLength(2);
    expect(asBlock(posted[0]).peak).toBeCloseTo(0.8);
    expect(asBlock(posted[1]).peak).toBeCloseTo(0.1);
    expect(posted.every((message) => !('block' in asBlock(message)))).toBe(true);
  });

  it('hands over every sample, in order, in blocks, once told to keep them', () => {
    const { processor, posted, send } = makeProcessor();
    processor.process([[new Float32Array(128).fill(0.9)]]);
    send('keep');
    const input = Float32Array.from({ length: WORKLET_BLOCK_SAMPLES * 2 + 256 }, (_, i) => i / 10_000);
    for (let at = 0; at < input.length; at += 128) processor.process([[input.subarray(at, at + 128)]]);
    const blocks = posted.map(asBlock);
    expect(blocks.map((message) => message.block.length)).toEqual([1024, 1024]);
    expect(Array.from(blocks[0].block.subarray(0, 3))).toEqual(Array.from(input.subarray(0, 3)));
    expect(blocks[1].block[0]).toBeCloseTo(input[1024]);
    expect(blocks[0].peak).toBeCloseTo(input[1023]);
    // Blocks travel by transfer: nothing is copied on the way to the page.
    expect(posted[0].transfer).toEqual([blocks[0].block.buffer]);
  });

  it('answers stop with what it has left, then done, then stops processing', () => {
    const { processor, posted, send, quantum } = makeProcessor();
    send('keep');
    for (let i = 0; i < 10; i++) processor.process(quantum(0.3));
    expect(posted).toHaveLength(1);
    send('stop');
    expect(posted.map((message) => (message.data === 'done' ? 'done' : asBlock(message).block.length))).toEqual([1024, 256, 'done']);
    expect(processor.process(quantum(0.3))).toBe(false);
  });

  it('answers stop with just done when there is nothing left, and when it never kept anything', () => {
    const first = makeProcessor();
    first.send('keep');
    for (let i = 0; i < 8; i++) first.processor.process(first.quantum(0.3));
    first.send('stop');
    expect(first.posted.map((message) => message.data)).toEqual([expect.objectContaining({ peak: expect.any(Number) }), 'done']);
    const second = makeProcessor();
    second.processor.process(second.quantum(0.3));
    second.send('stop');
    expect(second.posted.map((message) => message.data)).toEqual(['done']);
  });

  it('carries on when no input is connected', () => {
    const { processor } = makeProcessor();
    expect(processor.process([[]])).toBe(true);
    expect(processor.process([])).toBe(true);
  });
});
