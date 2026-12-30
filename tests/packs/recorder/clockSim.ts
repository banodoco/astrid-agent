/**
 * A recording that never happened, with its true clocks known: what the engine
 * would have observed of a camera take, and the same for a voice take. The file
 * starts `startOffsetMs` after `start()`, its seconds run `driftPpm` fast against
 * the wall clock, and events arrive late the way a busy page delivers them: a
 * fixed latency, a little jitter, and now and then a stall.
 */
import type { Reading, WallMark, WavObservations, WebmObservations } from '../../../astrid/packs/recorder/ui/recorder/clock';

export interface Scenario {
  readonly startedMs: number;
  readonly startOffsetMs: number;
  readonly driftPpm: number;
  /** The measured length of the finished file. */
  readonly lengthS: number;
  readonly seed: number;
  readonly fps?: number;
  /** How often a delivery is delayed by a stalled page, out of 1. */
  readonly stallRate?: number;
}

export interface Simulation {
  readonly obs: WebmObservations;
  /** Wall time of media second 0, and media seconds per wall second. */
  readonly fileStartMs: number;
  readonly rate: number;
  /** The truth the clock module is held to. */
  readonly mediaAt: (wallMs: number) => number;
  readonly wallAt: (mediaS: number) => number;
}

/** Seeded and repeatable. */
export function random(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const gauss = (next: () => number) => Math.sqrt(-2 * Math.log(1 - next())) * Math.cos(2 * Math.PI * next());

export function simulateCamera(s: Scenario): Simulation {
  const next = random(s.seed);
  const fps = s.fps ?? 30;
  const rate = 1 + s.driftPpm * 1e-6;
  const fileStartMs = s.startedMs + s.startOffsetMs;
  const wallAt = (mediaS: number) => fileStartMs + (mediaS * 1000) / rate;
  const mediaAt = (wallMs: number) => (rate * (wallMs - fileStartMs)) / 1000;
  const late = () => 30 + -12 * Math.log(1 - next()) + (next() < (s.stallRate ?? 0.01) ? 200 + next() * 200 : 0);

  const slices = Math.floor(s.lengthS);
  const starts = Array.from({ length: slices + 1 }, (_, k) => Math.round(k * fps) / fps);
  // A stalled page delivers late, and what follows queues behind it.
  let previous = -Infinity;
  const chunks = starts.map((start, k) => {
    previous = k < slices ? Math.max(previous + 0.5, wallAt(starts[k + 1]) + late()) : previous;
    return { arrivedMs: previous, timecodeMs: start * 1000 };
  });
  const endMs = wallAt(s.lengthS) + 10 + next() * 80;
  chunks[slices] = { arrivedMs: Math.max(endMs + 25, previous + 1), timecodeMs: starts[slices] * 1000 };

  return {
    fileStartMs,
    rate,
    mediaAt,
    wallAt,
    obs: {
      startedMs: s.startedMs,
      firstSampleMs: Math.round((fileStartMs + 3 * gauss(next)) * 10) / 10,
      chunks,
      endMs,
      lengthS: s.lengthS,
      frameS: 1 / fps,
    },
  };
}

/** Consecutive card visits from the moment recording began to the moment it stopped. */
export function visits(sim: Simulation, count: number, seed: number): WallMark[] {
  const next = random(seed);
  const { startedMs, endMs } = sim.obs;
  const edges = [startedMs + 10, ...Array.from({ length: count - 1 }, () => startedMs + next() * (endMs - startedMs)).sort((a, b) => a - b), endMs];
  return edges.slice(0, -1).map((startMs, i) => ({ id: `v${i}`, startMs, endMs: edges[i + 1] }));
}

export interface VoiceScenario {
  readonly driftPpm: number;
  readonly lengthS: number;
  readonly latencyS: number;
  readonly seed: number;
  readonly sampleRate?: number;
  /** Wall time at which sample 0 was captured. */
  readonly firstCapturedMs: number;
}

/** A WAV whose counter was read each 100 ms block, `latencyS` after the samples were captured. */
export function simulateVoice(s: VoiceScenario): {
  obs: WavObservations;
  mediaAt: (wallMs: number) => number;
  wallAt: (mediaS: number) => number;
} {
  const next = random(s.seed);
  const sampleRate = s.sampleRate ?? 48000;
  const rate = 1 + s.driftPpm * 1e-6;
  const wallAt = (mediaS: number) => s.firstCapturedMs + (mediaS * 1000) / rate;
  const blocks = Math.round(s.lengthS * 10);
  const readings: Reading[] = [];
  for (let i = 0; i < blocks; i++) {
    const samples = ((i + 1) * sampleRate) / 10;
    const stall = next() < 0.01 ? 300 : 0;
    // A stalled page delivers late, and what follows queues behind it.
    const at = wallAt(samples / sampleRate) + s.latencyS * 1000 + 2 + 4 * next() + stall;
    readings.push({ atMs: Math.max(at, (readings[i - 1]?.atMs ?? -Infinity) + 0.5), samples });
  }
  return {
    obs: { readings, sampleRate, totalSamples: blocks * (sampleRate / 10), latencyS: s.latencyS },
    mediaAt: (wallMs) => (rate * (wallMs - s.firstCapturedMs)) / 1000,
    wallAt,
  };
}
