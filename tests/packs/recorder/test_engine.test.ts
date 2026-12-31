/**
 * The recording engine, against fakes of everything the browser owns.
 *
 * Every test ends the same way: the camera and microphone are let go, every audio
 * context is closed, no lock is held and the Stop bar has nothing open, the
 * number of takes on disk is exactly what the scenario says, and nothing was
 * uploaded. `settled` is that check, and a test that forgets to call it is wrong.
 *
 * The recordings are real: the camera takes are cut from an ffmpeg-made WebM, so
 * the length is measured and written by the same code the browser path uses, and
 * the voice takes go through the real worklet source (see `engineFakes.ts`).
 */
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import type { StartRequest } from '../../../astrid/packs/recorder/ui/recorder/engine';
import { FLUSH_TIMEOUT_MS, MAX_PENDING_PIECES } from '../../../astrid/packs/recorder/ui/recorder/engine';
import { captureLockName } from '../../../astrid/packs/recorder/ui/recorder/captureLocks';
import {
  INTERRUPTED_REASON,
  NO_SPACE_MESSAGE,
  type TakePrompt,
  type TakeScope,
} from '../../../astrid/packs/recorder/ui/recorder/localTakes';
import { VOICE_FORMAT, parsePcmMime } from '../../../astrid/packs/recorder/ui/recorder/voiceCapture';
import { measureWebmLength } from '../../../astrid/packs/recorder/ui/recorder/webmLength';
import { WEBM_FIXTURES } from './webmFixtures';
import { PANEL_SCOPE, World, flush, gate, openTab, until, type Tab } from './engineFakes';

const TAKE_SCOPE: TakeScope = { personId: 'person-1', workspaceId: 'workspace-1', projectId: 'project-1' };

const PROMPTS: readonly TakePrompt[] = [
  {
    id: 'p1',
    card_id: 'c1',
    pickup_id: null,
    lines: [{ id: 'l1', label: '1a', text: 'This is where every scene starts.' }],
    points: [],
  },
  {
    id: 'p2',
    card_id: 'c2',
    pickup_id: null,
    lines: [{ id: 'l2', label: '2a', text: 'One slider changes the whole room.' }],
    points: [{ id: 'pt1', text: 'One slider changes the room.', emphasis: 'One slider' }],
  },
];

const request = (over: Partial<StartRequest> = {}): StartRequest => ({
  capture: 'camera',
  script: { id: 'document:script-1', version: 7 },
  prompts: PROMPTS,
  promptId: 'p1',
  ...over,
});

const FIXTURE = Uint8Array.from(atob(WEBM_FIXTURES['live-clusters.webm']), (c) => c.charCodeAt(0));

/** The fixture as `count` pieces, which join back into exactly the file. */
function pieces(count: number): Blob[] {
  const size = Math.ceil(FIXTURE.length / count);
  return Array.from({ length: count }, (_, i) => new Blob([FIXTURE.slice(i * size, (i + 1) * size)], { type: 'video/webm' }));
}

let fileSeconds = 0;
beforeAll(async () => {
  const measured = await measureWebmLength(new Blob([FIXTURE]));
  if (!measured.ok) throw new Error(measured.message);
  fileSeconds = measured.seconds;
});

const fetchSpy = vi.fn();
beforeEach(() => {
  fetchSpy.mockClear();
  vi.stubGlobal('fetch', fetchSpy);
});
afterEach(() => {
  vi.unstubAllGlobals();
  // Nothing is uploaded, in any scenario.
  expect(fetchSpy).not.toHaveBeenCalled();
});

const phase = (tab: Tab) => tab.engine.getSnapshot().phase;
const takesOf = (tab: Tab) => tab.takes.list(TAKE_SCOPE);

/** The tab's devices, contexts, locks and Stop bar are all let go, and `count` takes exist. */
async function settled(tab: Tab, count: number): Promise<void> {
  expect(tab.media.released).toBe(true);
  expect(tab.contexts.every((context) => context.closed)).toBe(true);
  expect(tab.pendingWork.open).toHaveLength(0);
  // A released Web Lock is gone a turn later, when the holder's callback has returned.
  await until(() => ![...tab.world.locks.held.values()].some((lock) => lock.tab === tab.name), 'the locks to be released');
  expect(tab.awake.released).toBe(tab.awake.requested);
  await until(async () => (await takesOf(tab)).length === count, `${count} take(s)`);
  expect(await takesOf(tab)).toHaveLength(count);
}

/** A camera take of the whole fixture, a card change half way, and Stop. */
async function recordCamera(tab: Tab, windowS = fileSeconds + 0.1, over: Partial<StartRequest> = {}) {
  await tab.engine.start(request(over));
  expect(phase(tab)).toBe('recording');
  const parts = pieces(3);
  tab.recorder.emit(parts[0]);
  tab.recorder.emit(parts[1]);
  tab.advance(windowS * 500);
  expect(tab.engine.showCard('p2')).toBe(true);
  tab.advance(windowS * 500);
  tab.recorder.finalPiece = parts[2];
  return tab.engine.stop();
}

/** `seconds` of a 440 Hz tone through the real worklet, a block at a time. */
function feed(tab: Tab, seconds: number, amplitude = 0.5, from = 0): number {
  const blocks = Math.round((seconds * 48000) / 1024);
  for (let b = 0; b < blocks; b++) {
    tab.advance(1024 / 48);
    const block = Float32Array.from({ length: 1024 }, (_, k) => amplitude * Math.sin((2 * Math.PI * 440 * (from + b * 1024 + k)) / 48000));
    tab.node.feed(block);
  }
  return from + blocks * 1024;
}

const int24 = (bytes: Uint8Array, sample: number) =>
  (bytes[sample * 3] | (bytes[sample * 3 + 1] << 8) | (((bytes[sample * 3 + 2] << 24) >> 24) << 16));

describe('a camera take', () => {
  it('previews, records, matches the cards, repairs the length and leaves nothing behind', async () => {
    const world = new World();
    const tab = await openTab(world);
    await tab.engine.openPreview({ capture: 'camera', devices: { microphoneId: 'mic-1', cameraId: 'cam-1' } });
    expect(phase(tab)).toBe('preview');
    expect(tab.engine.liveStream()).not.toBeNull();
    expect(tab.engine.getSnapshot().meter).toBe(true);
    expect(await takesOf(tab)).toHaveLength(0);

    const result = await recordCamera(tab, fileSeconds + 0.1, { devices: { microphoneId: 'mic-1', cameraId: 'cam-1' } });

    // The preview's devices were used as they were: one permission, one request.
    expect(tab.media.calls).toHaveLength(1);
    expect(tab.media.calls[0].video).toMatchObject({ deviceId: { exact: 'cam-1' } });
    expect(tab.recorder.startCalls).toEqual([1000]);
    expect(tab.recorder.options).toMatchObject({ mimeType: 'video/webm;codecs=vp9,opus', audioBitsPerSecond: 256_000 });
    expect(result?.outcome).toBe('complete');
    expect(result?.reason).toBeNull();
    const take = result!.take!;
    expect(take).toMatchObject({
      state: 'complete',
      capture: 'camera',
      scriptId: 'document:script-1',
      scriptVersion: 7,
      mime: 'video/webm;codecs=vp9,opus',
      pieces: { count: 3 },
    });
    expect(take.prompts).toEqual(PROMPTS);
    expect(take.duration_seconds).toBeCloseTo(fileSeconds, 3);
    expect(take.audio).toMatchObject({ format: 'video/webm;codecs=vp9,opus', audio: { deviceLabel: 'Studio mic' } });
    expect(take.marks.map((m) => m.prompt_id)).toEqual(['p1', 'p2']);
    expect(take.marks[0].start).toBeCloseTo(0, 1);
    expect(take.marks[0].end).toBeCloseTo(fileSeconds / 2, 1);
    expect(take.marks[1].start).toBeCloseTo(fileSeconds / 2, 1);
    expect(take.marks[1].end).toBeCloseTo(fileSeconds, 1);

    // The pieces are the recording as it came; the repaired copy sits beside them and states the length.
    expect(new Uint8Array(await (await tab.takes.read(take.id)).arrayBuffer())).toEqual(FIXTURE);
    const repaired = await tab.takes.readRepaired(take.id);
    const measured = await measureWebmLength(repaired!);
    expect(measured.ok && measured.storedSeconds).toBeCloseTo(fileSeconds, 3);
    expect(take.repaired).toMatchObject({ bytes: repaired!.size });

    expect(phase(tab)).toBe('finished');
    expect(tab.engine.getSnapshot().result).toBe(result);
    await settled(tab, 1);
  });

  it('records without a preview, asking for permission itself', async () => {
    const tab = await openTab(new World());
    const snapshots: string[] = [];
    tab.engine.subscribe(() => snapshots.push(phase(tab)));
    const result = await recordCamera(tab);
    expect(result?.outcome).toBe('complete');
    expect(snapshots).toEqual(expect.arrayContaining(['asking', 'starting', 'recording', 'stopping', 'finished']));
    expect(snapshots.indexOf('asking')).toBeLessThan(snapshots.indexOf('recording'));
    await settled(tab, 1);
  });

  it('uses the first frame the tap saw to place the cards, once the tap was already running', async () => {
    const tab = await openTab(new World());
    await tab.engine.openPreview({ capture: 'camera' });
    // Frames were arriving while the person looked at the preview.
    tab.taps[0](990);
    const lengthMs = fileSeconds * 1000;
    await tab.engine.start(request());
    tab.advance(30);
    tab.taps[0](1010);
    tab.advance(lengthMs / 2);
    tab.engine.showCard('p2');
    // The last sample was captured half the end's allowed lag before Stop.
    tab.advance(lengthMs / 2 + 30);
    tab.recorder.emit(pieces(3)[0]);
    tab.recorder.emit(pieces(3)[1]);
    tab.recorder.finalPiece = pieces(3)[2];
    const result = await tab.engine.stop();
    expect(result?.cards).toBeNull();
    const [first, second] = result!.take!.marks;
    expect(first.start).toBeCloseTo(0, 1);
    expect(first.end).toBeCloseTo(fileSeconds / 2, 1);
    expect(second.end).toBeCloseTo(fileSeconds, 1);
    expect(tab.tapStops.length).toBeGreaterThan(0);
    await settled(tab, 1);
  });

  it('does not trust a tap that had no frames before the recorder started', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request());
    // The first frame the tap reports comes after start: it could be any frame, so it is not used.
    tab.advance(400);
    tab.taps[0](1380);
    tab.advance(fileSeconds * 1000 - 300);
    tab.recorder.emit(pieces(1)[0]);
    const result = await tab.engine.stop();
    expect(result?.outcome).toBe('complete');
    await settled(tab, 1);
  });

  it('keeps the take, and says why, when the card times cannot be placed precisely enough', async () => {
    const tab = await openTab(new World());
    const result = await recordCamera(tab, fileSeconds + 6);
    expect(result?.outcome).toBe('complete');
    expect(result?.take?.marks).toEqual([]);
    expect(result?.cards).toMatch(/card times could not be matched/);
    // The reason stays with the take, so it is still there after a reload.
    expect((await tab.takes.get(result!.take!.id))?.cards_note).toBe(result?.cards);
    await settled(tab, 1);
  });

  it('keeps a recording whose length cannot be read, as partial, with the reason, and the original', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request());
    const garbage = new Blob(['this is not a recording'], { type: 'video/webm' });
    tab.recorder.emit(garbage);
    const result = await tab.engine.stop();
    expect(result?.outcome).toBe('partial');
    expect(result?.reason?.code).toBe('length-unreadable');
    expect(result?.reason?.message).toMatch(/length could not be read/);
    expect(result?.take).toMatchObject({ state: 'partial', duration_seconds: null, marks: [] });
    expect(result?.take?.partial_reason).toBe(result?.reason?.message);
    expect(await (await tab.takes.read(result!.take!.id)).text()).toBe('this is not a recording');
    expect(await tab.takes.readRepaired(result!.take!.id)).toBeNull();
    await settled(tab, 1);
  });

  it('keeps nothing when nothing was recorded, and says so', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request());
    const result = await tab.engine.stop();
    expect(result).toMatchObject({ outcome: 'nothing', take: null, reason: { code: 'nothing-recorded' } });
    await settled(tab, 0);
  });

  it('says so when the browser has no format to record video in, and asks nothing of the devices', async () => {
    const tab = await openTab(new World(), { isTypeSupported: () => false });
    await tab.engine.start(request());
    expect(tab.engine.getSnapshot()).toMatchObject({ phase: 'idle', problem: { code: 'no-format' } });
    expect(tab.media.calls).toHaveLength(0);
    await settled(tab, 0);
  });

  it('lets everything go, and keeps no take, when the recorder cannot start', async () => {
    const tab = await openTab(new World());
    tab.recorderStartError = new Error('encoder unavailable');
    await tab.engine.start(request());
    expect(tab.engine.getSnapshot()).toMatchObject({ phase: 'idle', problem: { code: 'unexpected' } });
    expect(tab.engine.getSnapshot().problem?.message).toMatch(/encoder unavailable/);
    expect(tab.pendingWork.entries).toHaveLength(0);
    await settled(tab, 0);
  });

  it('keeps the take, as partial, when the database refuses to finish it', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request());
    for (const part of pieces(3)) tab.recorder.emit(part);
    await until(() => (tab.engine.getSnapshot().take?.piecesSaved ?? 0) === 3);
    tab.hooks.finishError = new Error('disk error');
    tab.advance(fileSeconds * 1000 + 100);
    const result = await tab.engine.stop();
    expect(result).toMatchObject({ outcome: 'partial', reason: { code: 'save-failed' } });
    expect(result?.reason?.message).toMatch(/disk error/);
    expect(result?.take).toMatchObject({ state: 'partial', pieces: { count: 3 } });
    await settled(tab, 1);
  });

  it('records on without a level meter when the audio graph cannot start', async () => {
    const world = new World();
    const tab = await openTab(world);
    tab.moduleError = new Error('blocked');
    const result = await recordCamera(tab);
    expect(result?.outcome).toBe('complete');
    expect(tab.contexts[0].closed).toBe(true);
    await settled(tab, 1);
  });
});

describe('a voice take', () => {
  it('writes a 24-bit mono 48 kHz WAV a piece at a time and never asks for the camera', async () => {
    const world = new World();
    const tab = await openTab(world);
    await tab.engine.openPreview({ capture: 'voice' });
    expect(tab.engine.getSnapshot().meter).toBe(true);
    await tab.engine.start(request({ capture: 'voice' }));
    expect(phase(tab)).toBe('recording');
    // Played in through the real worklet, with a card change a second in.
    let at = feed(tab, 1);
    expect(tab.engine.showCard('p2')).toBe(true);
    at = feed(tab, 1.5, 0.5, at);
    await until(() => (tab.engine.getSnapshot().take?.piecesSaved ?? 0) >= 2, 'two saved pieces');
    const result = await tab.engine.stop();

    expect(tab.media.calls.every((call) => call.video === false)).toBe(true);
    expect(tab.recorders).toHaveLength(0);
    expect(tab.taps).toHaveLength(0);
    // The module came from a blob, and the URL was let go.
    expect(tab.contexts[0].urls).toHaveLength(1);
    expect(tab.revoked).toEqual(tab.contexts[0].urls);

    const take = result!.take!;
    expect(result?.outcome).toBe('complete');
    expect(parsePcmMime(take.mime)).toEqual(VOICE_FORMAT);
    expect(take.capture).toBe('voice');
    expect(take.duration_seconds).toBeCloseTo(at / 48000, 5);
    expect(take.marks.map((m) => m.prompt_id)).toEqual(['p1', 'p2']);
    expect(take.marks[0].start).toBeCloseTo(0, 1);
    expect(take.marks[0].end).toBeCloseTo(1, 1);
    expect(take.marks[1].end).toBeCloseTo(at / 48000, 1);

    // The pieces are bare samples; the WAV is the same samples under a header made at the end.
    const raw = new Uint8Array(await (await tab.takes.read(take.id)).arrayBuffer());
    expect(raw.length).toBe(at * 3);
    const wav = new Uint8Array(await (await tab.takes.readRepaired(take.id))!.arrayBuffer());
    expect(String.fromCharCode(...wav.subarray(0, 4))).toBe('RIFF');
    expect(new DataView(wav.buffer).getUint32(40, true)).toBe(at * 3);
    expect(wav.subarray(44)).toEqual(raw);
    expect(int24(raw, 1)).toBe(Math.round(0.5 * Math.sin((2 * Math.PI * 440) / 48000) * 8388607));
    await settled(tab, 1);
  });

  it('shows the microphone level, from a preview and while recording', async () => {
    const tab = await openTab(new World());
    const levels: number[] = [];
    tab.engine.onLevel((level) => levels.push(level));
    await tab.engine.openPreview({ capture: 'voice' });
    feed(tab, 0.2, 0.5);
    expect(Math.max(...levels)).toBeCloseTo((20 * Math.log10(0.5) + 60) / 60, 1);
    expect(tab.engine.level()).toBeGreaterThan(0.8);
    levels.length = 0;
    feed(tab, 0.2, 0);
    expect(levels.length).toBeGreaterThan(0);
    expect(tab.engine.level()).toBe(0);
    await tab.engine.stop();
    await settled(tab, 0);
  });

  it('says so, and lets everything go, when the browser cannot load the capture module', async () => {
    const tab = await openTab(new World());
    tab.moduleError = new Error('script-src does not allow blob:');
    await tab.engine.start(request({ capture: 'voice' }));
    expect(tab.engine.getSnapshot()).toMatchObject({ phase: 'idle', problem: { code: 'no-voice-capture' } });
    expect(tab.engine.getSnapshot().problem?.message).toMatch(/script-src does not allow blob/);
    expect(tab.media.calls.every((call) => call.video === false)).toBe(true);
    await settled(tab, 0);
  });

  it('says so when the browser holds audio back until a click', async () => {
    const tab = await openTab(new World());
    tab.blockResume = true;
    const started = tab.engine.start(request({ capture: 'voice' }));
    await until(() => tab.timers.pending > 0, 'the wait for audio to start');
    tab.timers.fireAll();
    await started;
    expect(tab.engine.getSnapshot().problem?.code).toBe('audio-blocked');
    await settled(tab, 0);
  });
});

describe('permission and Cancel, in both orders', () => {
  it('Cancel then permission: a stream that arrives late is let go, the lock is free at once, nothing is kept', async () => {
    const world = new World();
    const tab = await openTab(world);
    tab.media.mode = 'manual';
    const started = tab.engine.start(request());
    await until(() => tab.media.pending.length === 1, 'the permission prompt');
    expect(phase(tab)).toBe('asking');
    expect(world.locks.held.has(captureLockName(TAKE_SCOPE))).toBe(true);

    await tab.engine.stop();
    expect(phase(tab)).toBe('idle');
    expect(world.locks.held.size).toBe(0);

    const late = tab.media.pending[0].grant();
    await started;
    expect(late.live).toBe(false);
    expect(phase(tab)).toBe('idle');
    expect(tab.engine.liveStream()).toBeNull();
    await settled(tab, 0);

    // The tab can record straight after: nothing is left held by the call-off.
    tab.media.mode = 'auto';
    expect((await recordCamera(tab))?.outcome).toBe('complete');
    await settled(tab, 1);
  });

  it('permission then Cancel while the take is being made: the take that began is removed', async () => {
    const world = new World();
    const tab = await openTab(world);
    const begin = gate();
    tab.hooks.beforeBegin = () => begin.promise;
    tab.media.mode = 'manual';
    const started = tab.engine.start(request());
    await until(() => tab.media.pending.length === 1);
    tab.media.pending[0].grant();
    await until(() => world.locks.requests.some((r) => r.includes('astrid.recorder.take/')), 'the take lock');
    expect(phase(tab)).toBe('starting');

    await tab.engine.stop();
    expect(phase(tab)).toBe('idle');
    begin.open();
    await started;

    expect(tab.recorders).toHaveLength(0);
    await settled(tab, 0);
  });

  it('a preview: Cancel then permission, and permission then Cancel', async () => {
    const tab = await openTab(new World());
    tab.media.mode = 'manual';
    const first = tab.engine.openPreview({ capture: 'camera' });
    await until(() => tab.media.pending.length === 1);
    await tab.engine.stop();
    const late = tab.media.pending[0].grant();
    await first;
    expect(late.live).toBe(false);
    expect(phase(tab)).toBe('idle');

    const second = tab.engine.openPreview({ capture: 'camera' });
    await until(() => tab.media.pending.length === 2);
    const granted = tab.media.pending[1].grant();
    await second;
    expect(phase(tab)).toBe('preview');
    expect(granted.live).toBe(true);
    await tab.engine.stop();
    expect(granted.live).toBe(false);
    expect(phase(tab)).toBe('idle');
    await settled(tab, 0);
  });

  it.each([
    ['NotAllowedError', 'permission-denied', /blocked/],
    ['NotFoundError', 'device-missing', /No camera and microphone was found/],
    ['OverconstrainedError', 'device-unavailable', /not available any more/],
    ['NotReadableError', 'device-busy', /Another app or tab/],
  ])('says in words what %s means, and keeps nothing', async (name, code, words) => {
    const tab = await openTab(new World());
    tab.media.failWith = name;
    await tab.engine.start(request());
    const { problem } = tab.engine.getSnapshot();
    expect(problem?.code).toBe(code);
    expect(problem?.message).toMatch(words);
    expect(phase(tab)).toBe('idle');
    await settled(tab, 0);
  });
});

describe('stopping', () => {
  it('is safe twice, from the panel and from the Stop bar, and makes one take', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request());
    expect(tab.pendingWork.open.map((work) => work.status)).toEqual(['Recording']);
    const parts = pieces(3);
    tab.recorder.emit(parts[0]);
    tab.recorder.emit(parts[1]);
    tab.recorder.finalPiece = parts[2];
    tab.advance(fileSeconds * 1000);

    const first = tab.engine.stop();
    const second = tab.engine.stop();
    const bar = tab.pendingWork.pressStop();
    expect(second).toBe(first);
    await bar;
    const result = await first;
    expect(await tab.engine.stop()).toBe(result);
    expect(await tab.engine.stop()).toBe(result);

    expect(tab.recorder.stopCalls).toBe(1);
    expect(tab.hooks.finishCalls).toBe(1);
    expect(tab.pendingWork.entries).toHaveLength(1);
    expect(tab.pendingWork.entries[0].ended).toBe(1);
    await settled(tab, 1);
  });

  it('lets the devices go as soon as the last piece arrives, and holds the Stop bar and locks until the last write', async () => {
    const world = new World();
    const tab = await openTab(world);
    await tab.engine.start(request());
    const parts = pieces(3);
    tab.recorder.emit(parts[0]);
    tab.recorder.emit(parts[1]);
    await until(() => (tab.engine.getSnapshot().take?.piecesSaved ?? 0) === 2);
    const slow = gate();
    tab.hooks.beforeAppend = () => slow.promise;
    tab.recorder.finalPiece = parts[2];
    tab.advance(fileSeconds * 1000);

    let done = false;
    const stopping = tab.engine.stop().then((result) => {
      done = true;
      return result;
    });
    await until(() => tab.media.released, 'the devices to be let go');
    // The final write is held shut, so nothing can finish the stop: reading the take is a real round trip to the database.
    expect((await takesOf(tab))[0].pieces.count).toBe(2);
    expect(done).toBe(false);
    expect(phase(tab)).toBe('stopping');
    expect(tab.pendingWork.open).toHaveLength(1);
    expect(world.locks.held.size).toBe(2);
    expect((await takesOf(tab))[0].state).toBe('recording');
    slow.open();
    const result = await stopping;
    expect(result?.outcome).toBe('complete');
    expect(result?.take?.pieces.count).toBe(3);
    await settled(tab, 1);
  });

  it('stops during start: nothing is kept, and the devices and locks are let go', async () => {
    const world = new World();
    const tab = await openTab(world);
    const begin = gate();
    tab.hooks.beforeBegin = () => begin.promise;
    const started = tab.engine.start(request());
    await until(() => world.locks.requests.some((r) => r.includes('astrid.recorder.take/')));
    expect(phase(tab)).toBe('starting');
    const result = await tab.engine.stop();
    expect(result).toBeNull();
    begin.open();
    await started;
    expect(phase(tab)).toBe('idle');
    expect(tab.pendingWork.entries).toHaveLength(0);
    await settled(tab, 0);
  });

  it('a device lost while stopping: the take is still finished once, complete if its last piece arrived', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request());
    const parts = pieces(3);
    tab.recorder.emit(parts[0]);
    tab.recorder.emit(parts[1]);
    tab.recorder.finalPiece = parts[2];
    tab.recorder.holdStop = true;
    tab.advance(fileSeconds * 1000);
    const stopping = tab.engine.stop();
    for (const track of tab.media.streams[0].tracks) track.end();
    tab.recorder.finishStop();
    const result = await stopping;
    expect(result?.outcome).toBe('complete');
    expect(tab.hooks.finishCalls).toBe(1);
    await settled(tab, 1);
  });

  it('a device lost while stopping, and the recorder never finishes: partial, with the missing end said', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request());
    const parts = pieces(3);
    for (const part of parts) tab.recorder.emit(part);
    tab.recorder.holdStop = true;
    tab.advance(fileSeconds * 1000);
    const stopping = tab.engine.stop();
    for (const track of tab.media.streams[0].tracks) track.end();
    await until(() => tab.timers.pending > 0);
    tab.timers.fireAll();
    const result = await stopping;
    expect(FLUSH_TIMEOUT_MS).toBeGreaterThan(0);
    expect(result).toMatchObject({ outcome: 'partial', reason: { code: 'flush-timeout' } });
    expect(result?.take).toMatchObject({ state: 'partial', pieces: { count: 3 } });
    expect(result?.take?.duration_seconds).toBeCloseTo(fileSeconds, 3);
    await settled(tab, 1);
  });
});

describe('failures stop the take once and keep what was written', () => {
  it('a full disk', async () => {
    const world = new World();
    const tab = await openTab(world);
    await tab.engine.start(request());
    tab.recorder.emit(new Blob([FIXTURE], { type: 'video/webm' }));
    await until(() => (tab.engine.getSnapshot().take?.piecesSaved ?? 0) === 1);
    world.disk.room = { quota: 10_000_000, usage: 9_900_000 };
    tab.recorder.emit(new Blob(['more'], { type: 'video/webm' }));
    await until(() => phase(tab) === 'finished', 'the take to finish');
    tab.recorder.emit(new Blob(['later'], { type: 'video/webm' }));

    const { result } = tab.engine.getSnapshot();
    expect(tab.recorder.stopCalls).toBe(1);
    expect(result).toMatchObject({ outcome: 'partial', reason: { code: 'full-disk', message: NO_SPACE_MESSAGE } });
    expect(result?.take).toMatchObject({ state: 'partial', partial_reason: NO_SPACE_MESSAGE, pieces: { count: 1 } });
    expect(result?.take?.duration_seconds).toBeCloseTo(fileSeconds, 3);
    expect(await tab.takes.readRepaired(result!.take!.id)).not.toBeNull();
    await settled(tab, 1);
  });

  it('a write that falls behind: no more than a few pieces are held, and the queued ones are still written', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request());
    const slow = gate();
    tab.hooks.beforeAppend = () => slow.promise;
    const parts = pieces(MAX_PENDING_PIECES);
    for (const part of parts) tab.recorder.emit(part);
    expect(phase(tab)).toBe('recording');
    tab.recorder.emit(new Blob(['one too many'], { type: 'video/webm' }));
    expect(phase(tab)).toBe('stopping');
    await until(() => tab.media.released);
    tab.recorder.emit(new Blob(['and another'], { type: 'video/webm' }));
    slow.open();
    await until(() => phase(tab) === 'finished');

    const { result } = tab.engine.getSnapshot();
    expect(result).toMatchObject({ outcome: 'partial', reason: { code: 'writes-behind' } });
    expect(result?.take?.pieces.count).toBe(MAX_PENDING_PIECES);
    expect(result?.take?.duration_seconds).toBeCloseTo(fileSeconds, 3);
    await settled(tab, 1);
  });

  it('a device lost while recording', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request());
    for (const part of pieces(2)) tab.recorder.emit(part);
    // The browser ends the track and stops its recorder, in either order.
    tab.media.streams[0].getAudioTracks()[0].end();
    tab.recorder.stopByItself();
    await until(() => phase(tab) === 'finished');
    expect(tab.engine.getSnapshot().result).toMatchObject({ outcome: 'partial', reason: { code: 'device-lost' } });
    expect(tab.recorder.stopCalls).toBeLessThanOrEqual(1);
    await settled(tab, 1);
  });

  it('a device lost while recording, when the recorder says so first', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request());
    for (const part of pieces(2)) tab.recorder.emit(part);
    tab.recorder.stopByItself();
    tab.media.streams[0].getAudioTracks()[0].end();
    await until(() => phase(tab) === 'finished');
    expect(tab.engine.getSnapshot().result).toMatchObject({ outcome: 'partial', reason: { code: 'recorder-stopped' } });
    expect(tab.recorder.stopCalls).toBe(0);
    await settled(tab, 1);
  });

  it('a recorder that stops by itself, and one that reports an error', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request());
    for (const part of pieces(2)) tab.recorder.emit(part);
    tab.recorder.stopByItself();
    await until(() => phase(tab) === 'finished');
    expect(tab.engine.getSnapshot().result?.reason?.code).toBe('recorder-stopped');
    await settled(tab, 1);

    tab.engine.dismiss();
    await tab.engine.start(request());
    for (const part of pieces(2)) tab.recorder.emit(part);
    tab.recorder.onerror?.({});
    tab.recorder.onerror?.({});
    await until(() => phase(tab) === 'finished');
    expect(tab.engine.getSnapshot().result?.reason?.code).toBe('recorder-error');
    expect(tab.recorder.stopCalls).toBe(1);
    await settled(tab, 2);
  });

  it('a voice take whose device goes away keeps what it heard', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request({ capture: 'voice' }));
    const at = feed(tab, 1.2);
    tab.media.streams[0].getAudioTracks()[0].end();
    await until(() => phase(tab) === 'finished');
    const { result } = tab.engine.getSnapshot();
    expect(result).toMatchObject({ outcome: 'partial', reason: { code: 'device-lost' } });
    expect(result?.take?.duration_seconds).toBeCloseTo(at / 48000, 5);
    await settled(tab, 1);
  });

  it('a page closing keeps the partial take, and lets the camera go', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request());
    for (const part of pieces(3)) tab.recorder.emit(part);
    tab.pageHide!();
    tab.pageHide!();
    await until(() => phase(tab) === 'finished');
    expect(tab.engine.getSnapshot().result).toMatchObject({ outcome: 'partial', reason: { code: 'closed' } });
    expect(tab.recorder.stopCalls).toBe(1);
    await settled(tab, 1);
  });

  it('a page closing while only previewing lets the camera go', async () => {
    const tab = await openTab(new World());
    await tab.engine.openPreview({ capture: 'camera' });
    tab.pageHide!();
    expect(phase(tab)).toBe('idle');
    await settled(tab, 0);
  });

  it('a device that goes away during a preview ends the preview and says so', async () => {
    const tab = await openTab(new World());
    await tab.engine.openPreview({ capture: 'camera' });
    tab.media.streams[0].getVideoTracks()[0].end();
    expect(tab.engine.getSnapshot()).toMatchObject({ phase: 'idle', problem: { code: 'device-lost' } });
    await settled(tab, 0);
  });

  it('the extension being turned off while recording keeps the partial take', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request());
    for (const part of pieces(3)) tab.recorder.emit(part);
    tab.advance(fileSeconds * 1000);
    const disposing = tab.engine.dispose();
    await tab.engine.dispose();
    await disposing;
    await tab.engine.start(request());
    expect(tab.media.calls).toHaveLength(1);
    const [take] = await takesOf(tab);
    expect(take).toMatchObject({ state: 'partial', partial_reason: expect.stringMatching(/turned off/) });
    expect(take.duration_seconds).toBeCloseTo(fileSeconds, 3);
    await settled(tab, 1);
  });

  it('the extension being turned off during a permission prompt lets the late stream go', async () => {
    const tab = await openTab(new World());
    tab.media.mode = 'manual';
    const started = tab.engine.start(request());
    await until(() => tab.media.pending.length === 1);
    await tab.engine.dispose();
    const late = tab.media.pending[0].grant();
    await started;
    expect(late.live).toBe(false);
    await settled(tab, 0);
  });
});

describe('the cards', () => {
  it('a card change at the same instant as Start: the take opens on the card showing then', async () => {
    const tab = await openTab(new World());
    const begin = gate();
    tab.hooks.beforeBegin = () => begin.promise;
    const started = tab.engine.start(request({ promptId: 'p1' }));
    await until(() => phase(tab) === 'starting');
    expect(tab.engine.showCard('p2')).toBe(true);
    begin.open();
    await started;
    expect(tab.engine.getSnapshot().promptId).toBe('p2');
    for (const part of pieces(2)) tab.recorder.emit(part);
    tab.advance(fileSeconds * 1000 + 100);
    const result = await tab.engine.stop();
    expect(result?.take?.marks.map((m) => m.prompt_id)).toEqual(['p2']);
    await settled(tab, 1);
  });

  it('a card that is shown for no time at all is not a visit', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request());
    expect(tab.engine.showCard('p2')).toBe(true);
    expect(tab.engine.showCard('p2')).toBe(true);
    for (const part of pieces(2)) tab.recorder.emit(part);
    tab.advance(fileSeconds * 1000 + 100);
    const result = await tab.engine.stop();
    expect(result?.take?.marks.map((m) => m.prompt_id)).toEqual(['p2']);
    await settled(tab, 1);
  });

  it('a card change at the same instant as Stop, and after it, does not move the last mark', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request());
    for (const part of pieces(2)) tab.recorder.emit(part);
    tab.advance(fileSeconds * 1000 + 100);
    const stopping = tab.engine.stop();
    // The change arrives after Stop was called, in the same instant: the take is already stopping.
    expect(tab.engine.showCard('p2')).toBe(false);
    const result = await stopping;
    expect(result?.take?.marks.map((m) => m.prompt_id)).toEqual(['p1']);
    expect(tab.engine.showCard('p2')).toBe(false);
    await settled(tab, 1);
  });

  it('refuses a card that is not one of the prompts, and shows none when nothing is recording', async () => {
    const tab = await openTab(new World());
    expect(tab.engine.showCard('p1')).toBe(false);
    await tab.engine.start(request());
    expect(tab.engine.showCard('nope')).toBe(false);
    await tab.engine.stop();
    await settled(tab, 0);
  });

  it('freezes the words: a prompt edited after Start does not change what the take says it read', async () => {
    const tab = await openTab(new World());
    const prompts = JSON.parse(JSON.stringify(PROMPTS)) as TakePrompt[];
    await tab.engine.start(request({ prompts }));
    (prompts[0].lines as { text: string }[])[0].text = 'Edited afterwards.';
    for (const part of pieces(2)) tab.recorder.emit(part);
    tab.advance(fileSeconds * 1000 + 100);
    const result = await tab.engine.stop();
    expect(result?.take?.prompts[0].lines[0].text).toBe('This is where every scene starts.');
    await settled(tab, 1);
  });

  it('refuses a first card that is not one of the prompts', async () => {
    const tab = await openTab(new World());
    await expect(tab.engine.start(request({ promptId: 'nope' }))).rejects.toThrow(RangeError);
    expect(tab.media.calls).toHaveLength(0);
    await settled(tab, 0);
  });
});

describe('without a scope or without Web Locks', () => {
  it('says why and asks nothing of the devices when there is no scope', async () => {
    const tab = await openTab(new World(), { scope: false });
    expect(tab.engine.getSnapshot().blocked?.code).toBe('no-scope');
    await tab.engine.start(request());
    expect(tab.engine.getSnapshot()).toMatchObject({ phase: 'idle', problem: { code: 'no-scope' } });
    expect(tab.engine.getSnapshot().problem?.message).toMatch(/signed-in person and an open project/);
    expect(tab.media.calls).toHaveLength(0);

    await tab.engine.setScope(PANEL_SCOPE);
    expect(tab.engine.getSnapshot().blocked).toBeNull();
    expect((await recordCamera(tab))?.outcome).toBe('complete');
    await settled(tab, 1);
  });

  it('loses its scope without losing a recording that is under way', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request());
    await tab.engine.setScope(undefined);
    for (const part of pieces(3)) tab.recorder.emit(part);
    tab.advance(fileSeconds * 1000 + 100);
    expect((await tab.engine.stop())?.outcome).toBe('complete');
    await settled(tab, 1);
  });

  it('refuses to record, and says so, when the browser has no Web Locks', async () => {
    const world = new World();
    const tab = await openTab(world, { locks: false });
    expect(tab.engine.getSnapshot().blocked?.code).toBe('no-locks');
    await tab.engine.start(request({ capture: 'voice' }));
    expect(tab.engine.getSnapshot().problem).toMatchObject({ code: 'no-locks', message: expect.stringMatching(/Web Locks/) });
    expect(tab.media.calls).toHaveLength(0);
    await settled(tab, 0);
  });
});

describe('across tabs', () => {
  it('a second tab that tries to record is told where recording is running, and asks nothing of its devices', async () => {
    const world = new World();
    const first = await openTab(world, { tab: 'A' });
    const second = await openTab(world, { tab: 'B' });
    await first.engine.start(request());
    const running = first.engine.getSnapshot().take!;

    await second.engine.start(request());
    const snapshot = second.engine.getSnapshot();
    expect(snapshot.phase).toBe('idle');
    expect(snapshot.problem).toMatchObject({ code: 'other-tab', message: expect.stringMatching(/another browser tab/) });
    expect(snapshot.elsewhere).toEqual({ takeId: running.id, scriptId: 'document:script-1', startedAt: running.startedAt });
    expect(second.media.calls).toHaveLength(0);
    // Opening the second tab did not recover the first tab's live take.
    expect(second.engine.getSnapshot().recovered).toEqual([]);
    expect((await first.takes.get(running.id))?.state).toBe('recording');

    first.advance(fileSeconds * 1000 + 100);
    for (const part of pieces(3)) first.recorder.emit(part);
    expect((await first.engine.stop())?.outcome).toBe('complete');
    await settled(first, 1);

    // Once the first is over, the second may record.
    expect((await recordCamera(second))?.outcome).toBe('complete');
    await settled(second, 2);
  });

  it('a second tab on another workspace is not held back', async () => {
    const world = new World();
    const first = await openTab(world, { tab: 'A' });
    const second = await openTab(world, { tab: 'B', scope: false });
    await second.engine.setScope({ ...PANEL_SCOPE, workspace: 'workspace-2' });
    await first.engine.start(request());
    await second.engine.start(request());
    expect(phase(second)).toBe('recording');
    await first.engine.stop();
    await second.engine.stop();
  });

  it('a take whose tab closed is recovered by the next tab to open: partial, with its length repaired', async () => {
    const world = new World();
    const first = await openTab(world, { tab: 'A' });
    await first.engine.start(request());
    for (const part of pieces(3)) first.recorder.emit(part);
    await until(() => (first.engine.getSnapshot().take?.piecesSaved ?? 0) === 3);
    const id = first.engine.getSnapshot().take!.id;
    world.locks.closeTab('A');

    const second = await openTab(world, { tab: 'B' });
    const [recovered] = second.engine.getSnapshot().recovered;
    expect(recovered.id).toBe(id);
    expect(recovered.take).toMatchObject({ state: 'partial', partial_reason: INTERRUPTED_REASON, pieces: { count: 3 } });
    expect(recovered.take?.duration_seconds).toBeCloseTo(fileSeconds, 3);
    const repaired = await second.takes.readRepaired(id);
    const measured = await measureWebmLength(repaired!);
    expect(measured.ok && measured.storedSeconds).toBeCloseTo(fileSeconds, 3);
    expect(await second.takes.list(TAKE_SCOPE)).toHaveLength(1);

    // Recovering twice changes nothing, and the lock the recovery held is let go.
    await second.engine.setScope(PANEL_SCOPE);
    expect(second.engine.getSnapshot().recovered).toHaveLength(1);
    expect(world.locks.held.size).toBe(0);
    expect((await recordCamera(second))?.outcome).toBe('complete');
    await settled(second, 2);
  });

  it('a recovered take that stopped mid-element gets its length from its last whole frame', async () => {
    const world = new World();
    const first = await openTab(world, { tab: 'A' });
    await first.engine.start(request());
    // A piece boundary is not an element boundary: a recorder that was killed
    // stops wherever it was, which is usually inside a block.
    first.recorder.emit(pieces(3)[0]);
    await until(() => (first.engine.getSnapshot().take?.piecesSaved ?? 0) === 1);
    const id = first.engine.getSnapshot().take!.id;
    const saved = await first.takes.read(id);
    expect((await measureWebmLength(saved)) as { reason?: string }).toMatchObject({ ok: false, reason: 'cut-off' });
    world.locks.closeTab('A');

    const second = await openTab(world, { tab: 'B' });
    const [recovered] = second.engine.getSnapshot().recovered;
    expect(recovered.take).toMatchObject({ state: 'partial', partial_reason: INTERRUPTED_REASON });
    expect(recovered.take!.duration_seconds).toBeGreaterThan(0);
    expect(recovered.note).toBeNull();
    // The pieces are untouched, and the repaired copy beside them reads back.
    expect((await second.takes.read(id)).size).toBe(saved.size);
    const repaired = await second.takes.readRepaired(id);
    expect((await measureWebmLength(repaired!)).ok).toBe(true);
    expect(await second.takes.list(TAKE_SCOPE)).toHaveLength(1);
    await settled(second, 1);
  });

  it('a recovered take whose length still cannot be read is kept, partial, with the reason', async () => {
    const world = new World();
    const first = await openTab(world, { tab: 'A' });
    await first.engine.start(request());
    // Nothing but the start of a header: there is no whole frame in this at all,
    // so nothing can be trimmed and the take keeps the pieces it has.
    first.recorder.emit(new Blob([Uint8Array.from([0x1a, 0x45, 0xdf, 0xa3, 0x01, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff])]));
    await until(() => (first.engine.getSnapshot().take?.piecesSaved ?? 0) === 1);
    world.locks.closeTab('A');

    const second = await openTab(world, { tab: 'B' });
    const [recovered] = second.engine.getSnapshot().recovered;
    expect(recovered.take).toMatchObject({ state: 'partial', partial_reason: INTERRUPTED_REASON, duration_seconds: null });
    expect(recovered.note).not.toBeNull();
    expect(await second.takes.readRepaired(recovered.take!.id)).toBeNull();
    expect(await second.takes.list(TAKE_SCOPE)).toHaveLength(1);
    await settled(second, 1);
  });

  it('a recovered voice take gets its WAV header from what was saved', async () => {
    const world = new World();
    const first = await openTab(world, { tab: 'A' });
    await first.engine.start(request({ capture: 'voice' }));
    feed(first, 2.2);
    await until(() => (first.engine.getSnapshot().take?.piecesSaved ?? 0) >= 2);
    const id = first.engine.getSnapshot().take!.id;
    const saved = (await first.takes.get(id))!.pieces.bytes;
    world.locks.closeTab('A');

    const second = await openTab(world, { tab: 'B' });
    const [recovered] = second.engine.getSnapshot().recovered;
    expect(recovered.take?.duration_seconds).toBeCloseTo(saved / 3 / 48000, 6);
    const wav = new Uint8Array(await (await second.takes.readRepaired(id))!.arrayBuffer());
    expect(new DataView(wav.buffer).getUint32(40, true)).toBe(saved);
    await settled(second, 1);
  });

  it('a take that recorded nothing before its tab closed is removed on recovery', async () => {
    const world = new World();
    const first = await openTab(world, { tab: 'A' });
    await first.engine.start(request());
    world.locks.closeTab('A');
    const second = await openTab(world, { tab: 'B' });
    expect(second.engine.getSnapshot().recovered).toEqual([
      { id: first.engine.getSnapshot().take!.id, take: null, note: expect.stringMatching(/recorded nothing/) },
    ]);
    await settled(second, 0);
  });

  it('only recovers takes of its own person, workspace and project', async () => {
    const world = new World();
    const first = await openTab(world, { tab: 'A' });
    await first.engine.start(request());
    world.locks.closeTab('A');
    const other = await openTab(world, { tab: 'B', scope: false });
    await other.engine.setScope({ ...PANEL_SCOPE, project: 'project-2' });
    expect(other.engine.getSnapshot().recovered).toEqual([]);
    expect((await first.takes.get(first.engine.getSnapshot().take!.id))?.state).toBe('recording');
  });

  it('a take lock is taken before the take exists', async () => {
    const world = new World();
    const tab = await openTab(world);
    const begin = gate();
    let lockedWhenBegun = false;
    tab.hooks.beforeBegin = async () => {
      lockedWhenBegun = [...world.locks.held.keys()].some((name) => name.startsWith('astrid.recorder.take/'));
      await begin.promise;
    };
    const started = tab.engine.start(request());
    await until(() => lockedWhenBegun, 'the take to begin');
    begin.open();
    await started;
    await tab.engine.stop();
    expect(lockedWhenBegun).toBe(true);
    await settled(tab, 0);
  });
});

describe('the panel is never in the way', () => {
  it('a throwing listener cannot stop a recording', async () => {
    const tab = await openTab(new World());
    tab.engine.subscribe(() => {
      throw new Error('panel bug');
    });
    // The engine reports a panel's error by rethrowing it on its own turn; here that turn is caught and kept.
    const reported: unknown[] = [];
    const real = queueMicrotask;
    const uncaught = vi.spyOn(globalThis, 'queueMicrotask').mockImplementation((callback) =>
      real(() => {
        try {
          callback();
        } catch (error) {
          reported.push(error);
        }
      }),
    );
    await tab.engine.start(request());
    for (const part of pieces(3)) tab.recorder.emit(part);
    tab.advance(fileSeconds * 1000 + 100);
    expect((await tab.engine.stop())?.outcome).toBe('complete');
    uncaught.mockRestore();
    expect(reported.length).toBeGreaterThan(0);
    expect(reported[0]).toEqual(new Error('panel bug'));
    await settled(tab, 1);
  });

  it('ignores a second Start, or a preview, while recording', async () => {
    const tab = await openTab(new World());
    await tab.engine.start(request());
    await tab.engine.start(request());
    await tab.engine.openPreview({ capture: 'voice' });
    expect(tab.media.calls).toHaveLength(1);
    expect(phase(tab)).toBe('recording');
    for (const part of pieces(3)) tab.recorder.emit(part);
    tab.advance(fileSeconds * 1000 + 100);
    await tab.engine.stop();
    await flush();
    await settled(tab, 1);
  });
});
