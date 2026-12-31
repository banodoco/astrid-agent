/**
 * The voice-only take: the microphone's samples, written as a WAV the pack makes
 * itself, a piece at a time.
 *
 * A voice take is not a MediaRecorder recording. An audio worklet hands the page
 * the microphone's samples in blocks, this module turns them into 24-bit (or
 * 16-bit) little-endian PCM, mono, 48 kHz, and the engine saves that PCM to the
 * local takes as it arrives. The pieces are raw samples with no header: a header
 * states the length of the data after it, which nobody knows until the take is
 * over. So the header is made at the end, from the byte count that was actually
 * saved, and the finished WAV is the header joined to the saved pieces
 * ({@link wavHeader}); a take that stopped early, or whose tab closed, gets its
 * header the same way from whatever was saved.
 *
 * Because the pieces carry no header, what they are travels with the take as its
 * `mime` ({@link pcmMime}, read back by {@link parsePcmMime}): the rate and the
 * sample size are not guessed later.
 *
 * ## The worklet, and how the App treats it
 *
 * {@link WORKLET_SOURCE} is a small processor registered as
 * {@link WORKLET_NAME}. The engine turns it into a `Blob`, gives the audio
 * context a `blob:` URL to load it from (`audioWorklet.addModule`), and revokes
 * the URL as soon as the module has loaded. Nothing about it passes through the
 * App's extension loader: that loader only brings in the pack's own modules
 * (`importRuntimeModule`, which pins their digests), and a worklet module is
 * loaded by the browser's audio thread from a URL the page itself made. The
 * editor page in this App sets no Content-Security-Policy of its own (the only
 * policy in the source is the one on the sandboxed three.js scene frame), and
 * the loader already runs digest-checked modules from `blob:` URLs
 * (`admittedElementLoader`), so a blob worklet is not a new kind of thing for
 * the page. What the source cannot show is a policy added by whatever serves the
 * App: a `script-src` without `blob:` would refuse `addModule`. The engine then
 * reports that voice recording is not available here, in words, and does not
 * fall back to anything that would drift or block the page. Only a real browser
 * on the real host can prove the load.
 *
 * The processor does two jobs. Until the engine says `keep`, it only reports a
 * peak every few thousand samples, for the level meter. After `keep`, it also
 * hands over every sample in blocks of 1024, each with its own peak. On `stop`
 * it sends what it has left and then `done`; messages on one port arrive in
 * order, so everything before `done` has been seen.
 */

/** Voice takes are written at this rate: what Opus, the audio graph and Astrid's media keep. */
export const VOICE_SAMPLE_RATE = 48_000;

/** Samples per block a processor hands over once it is told to keep them. */
export const WORKLET_BLOCK_SAMPLES = 1024;

/** Samples between level readings while nothing is being kept. */
export const WORKLET_METER_SAMPLES = 4096;

export const WORKLET_NAME = 'astrid-recorder-capture';

/** The processor, as module source. It must not use anything but the worklet scope's own names. */
export const WORKLET_SOURCE = `
class AstridRecorderCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.keep = false;
    this.done = false;
    this.block = new Float32Array(${WORKLET_BLOCK_SAMPLES});
    this.used = 0;
    this.peak = 0;
    this.metered = 0;
    this.port.onmessage = (event) => {
      if (event.data === 'keep') {
        this.keep = true;
        this.used = 0;
        this.peak = 0;
      } else if (event.data === 'stop') {
        this.flush();
        this.done = true;
        this.port.postMessage('done');
      }
    };
  }

  flush() {
    if (!this.keep || this.used === 0) return;
    const block = this.block.slice(0, this.used);
    this.port.postMessage({ peak: this.peak, block }, [block.buffer]);
    this.used = 0;
    this.peak = 0;
  }

  process(inputs) {
    if (this.done) return false;
    const input = inputs[0] && inputs[0][0];
    if (!input) return true;
    for (let at = 0; at < input.length; ) {
      if (this.keep) {
        const count = Math.min(input.length - at, this.block.length - this.used);
        for (let i = 0; i < count; i++) {
          const value = input[at + i];
          this.block[this.used + i] = value;
          const size = value < 0 ? -value : value;
          if (size > this.peak) this.peak = size;
        }
        this.used += count;
        at += count;
        if (this.used === this.block.length) this.flush();
      } else {
        const count = input.length - at;
        for (let i = 0; i < count; i++) {
          const value = input[at + i];
          const size = value < 0 ? -value : value;
          if (size > this.peak) this.peak = size;
        }
        this.metered += count;
        at += count;
        if (this.metered >= ${WORKLET_METER_SAMPLES}) {
          this.port.postMessage({ peak: this.peak });
          this.peak = 0;
          this.metered = 0;
        }
      }
    }
    return true;
  }
}
registerProcessor('${WORKLET_NAME}', AstridRecorderCapture);
`;

/** What a message from the processor can carry. `done` answers `stop`. */
export type WorkletMessage = 'done' | { readonly peak: number; readonly block?: Float32Array };

export type PcmBits = 16 | 24;

/** The PCM a voice take is saved as: always mono. */
export interface PcmFormat {
  readonly rate: number;
  readonly bits: PcmBits;
}

export const VOICE_FORMAT: PcmFormat = { rate: VOICE_SAMPLE_RATE, bits: 24 };

/** The type the saved pieces carry, which says what their bytes are. */
export function pcmMime(format: PcmFormat): string {
  return `audio/x-pcm;format=s${format.bits}le;rate=${format.rate};channels=1`;
}

/** The format a {@link pcmMime} names, or `null` when the type is something else. */
export function parsePcmMime(mime: string): PcmFormat | null {
  const found = /^audio\/x-pcm;format=s(16|24)le;rate=(\d+);channels=1$/.exec(mime);
  return found ? { bits: Number(found[1]) as PcmBits, rate: Number(found[2]) } : null;
}

/** Whole seconds of audio in `bytes` of PCM. */
export function pcmSeconds(bytes: number, format: PcmFormat): number {
  return bytes / (format.bits / 8) / format.rate;
}

/** Float samples as little-endian signed PCM. A sample outside -1..1 is clipped; NaN is silence. */
export function encodePcm(samples: Float32Array, bits: PcmBits): Uint8Array<ArrayBuffer> {
  const width = bits / 8;
  const scale = bits === 24 ? 0x7fffff : 0x7fff;
  const out = new Uint8Array(samples.length * width);
  for (let i = 0, o = 0; i < samples.length; i++, o += width) {
    const value = samples[i];
    const level = Math.round((value > 1 ? 1 : value < -1 ? -1 : value || 0) * scale);
    out[o] = level & 0xff;
    out[o + 1] = (level >> 8) & 0xff;
    if (bits === 24) out[o + 2] = (level >> 16) & 0xff;
  }
  return out;
}

/** The 44-byte header of a PCM WAV with `dataBytes` of samples after it. */
export function wavHeader(format: PcmFormat, dataBytes: number): Uint8Array<ArrayBuffer> {
  if (dataBytes + 36 > 0xffffffff) {
    throw new RangeError('A WAV file cannot hold more than 4 GiB, and this recording is longer than that.');
  }
  const header = new Uint8Array(44);
  const view = new DataView(header.buffer);
  const text = (at: number, value: string) => {
    for (let i = 0; i < value.length; i++) header[at + i] = value.charCodeAt(i);
  };
  const width = format.bits / 8;
  text(0, 'RIFF');
  view.setUint32(4, 36 + dataBytes, true);
  text(8, 'WAVEfmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, format.rate, true);
  view.setUint32(28, format.rate * width, true);
  view.setUint16(32, width, true);
  view.setUint16(34, format.bits, true);
  text(36, 'data');
  view.setUint32(40, dataBytes, true);
  return header;
}

/** The finished WAV: a header made from the byte count, joined to the saved samples without copying them. */
export function wavFile(format: PcmFormat, samples: Blob): Blob {
  return new Blob([wavHeader(format, samples.size), samples], { type: 'audio/wav' });
}

/** Turns blocks of samples into pieces of about {@link PcmPiecesOptions.pieceSamples} samples. */
export interface PcmPieces {
  /** Samples written, whether or not a piece has been handed over for them yet. */
  readonly samples: number;
  write(block: Float32Array): void;
  /** Hand over what is left, if anything. */
  flush(): void;
}

export interface PcmPiecesOptions {
  readonly format: PcmFormat;
  /** A piece is handed over once it holds at least this many samples. */
  readonly pieceSamples: number;
  readonly onPiece: (piece: Blob) => void;
}

/**
 * Collects encoded blocks, never more than one piece's worth at a time, and hands
 * each piece over as one Blob typed with the PCM format.
 */
export function createPcmPieces(options: PcmPiecesOptions): PcmPieces {
  const type = pcmMime(options.format);
  let parts: Uint8Array<ArrayBuffer>[] = [];
  let held = 0;
  let total = 0;
  const hand = () => {
    if (held === 0) return;
    const piece = new Blob(parts, { type });
    parts = [];
    held = 0;
    options.onPiece(piece);
  };
  return {
    get samples() {
      return total;
    },
    write(block) {
      parts.push(encodePcm(block, options.format.bits));
      held += block.length;
      total += block.length;
      if (held >= options.pieceSamples) hand();
    },
    flush: hand,
  };
}
