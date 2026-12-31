// @vitest-environment jsdom
/**
 * The copy of a finished take that goes to the person's Downloads folder, and the
 * browser's answer when it is asked to keep this site's storage.
 *
 * Run through the real extension and the editor's own panel host, against the
 * engine's fakes and a place that counts what it is handed. The take itself is not
 * the subject: what is proved is that one copy is sent per take and not more, that
 * it is the same file and the same name the Download button uses, that it is sent
 * only when the person has left the copy on, that a copy going wrong is not held
 * against the take, and that a browser refusing to keep this site's storage is
 * said in one line while a browser agreeing says nothing.
 *
 * Timers are fake for the clock (the 3, 2, 1 and the time on a card) and real for
 * the database, which answers on its own schedule: `waitFor` yields to it.
 */
import { act } from 'react';
import { setImmediate as yieldToDatabase } from 'node:timers/promises';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { listInputDevices, type ChosenInputs } from '../../../astrid/packs/recorder/ui/recorder/audioSettings';
import type { LocalTake, TakeScope } from '../../../astrid/packs/recorder/ui/recorder/localTakes';
import { playable } from '../../../astrid/packs/recorder/ui/recorder/playable';
import type { FileSink, InputPrefs } from '../../../astrid/packs/recorder/ui/recorder/services';
import {
  COPY_FAILED,
  COPY_LABEL,
  COPY_SENT,
  copyAfterEachTake,
  rememberCopyAfterEachTake,
} from '../../../astrid/packs/recorder/ui/recorder/views/record/downloadsCopy';
import { measureWebmLength } from '../../../astrid/packs/recorder/ui/recorder/webmLength';
import { fakeDocuments } from './documentsFake';
import { World, openTab, type Tab } from './engineFakes';
import {
  advance,
  byText,
  click,
  find,
  inside,
  mountPanel,
  sampleScript,
  seedScript,
  settle,
  words,
  type Mounted,
} from './panelHarness';
import { WEBM_FIXTURES } from './webmFixtures';

vi.mock('@/tools/video-editor/contexts/VideoEditorRuntimeContext.tsx', () => ({
  useOptionalVideoEditorRuntime: () => null,
}));

const RECORD = '[data-testid="astrid-recorder-record"]';
const SETUP = '[data-testid="astrid-recorder-setup"]';
const AFTER = '[data-testid="astrid-recorder-after"]';
const TAKES = '[data-testid="astrid-recorder-takes"]';
const COPY = '[data-testid="astrid-recorder-copy"]';
const STORAGE = '[data-testid="astrid-recorder-storage"]';
const RECOVERED = '[data-testid="astrid-recorder-recovered"]';

const TAKE_SCOPE: TakeScope = { personId: 'person-1', workspaceId: 'workspace-1', projectId: 'project-1' };
const SCRIPT_ID = 'document:script-1';
const COPY_KEY = 'astrid.recorder.copy-to-downloads.v1';

// ------------------------------------------------------------------- fixtures

const FIXTURE = Uint8Array.from(atob(WEBM_FIXTURES['live-clusters.webm']), (c) => c.charCodeAt(0));
let fileSeconds = 0;

/** The fixture as three pieces, which join back into exactly the file. */
function pieces(): Blob[] {
  const size = Math.ceil(FIXTURE.length / 3);
  return [0, 1, 2].map((i) => new Blob([FIXTURE.slice(i * size, (i + 1) * size)], { type: 'video/webm' }));
}

interface FakeFiles extends FileSink {
  readonly downloads: { readonly name: string; readonly blob: Blob }[];
  /** Set to make handing a file over throw, as a browser that will not start a download does. */
  refuses: string | null;
}

/** Where files are handed over, with everything it was handed kept for the test to read. */
function fakeFiles(): FakeFiles {
  const downloads: { name: string; blob: Blob }[] = [];
  const files: FakeFiles = {
    refuses: null,
    downloads,
    createUrl: () => 'blob:test/1',
    revokeUrl: () => undefined,
    download: (blob, name) => {
      if (files.refuses !== null) throw new Error(files.refuses);
      downloads.push({ blob, name });
    },
  };
  return files;
}

function memoryPrefs(): InputPrefs {
  const saved = new Map<string, ChosenInputs>();
  return { load: (person) => saved.get(person) ?? {}, save: (person, inputs) => void saved.set(person, inputs) };
}

interface Scene {
  readonly world: World;
  readonly tab: Tab;
  readonly mounted: Mounted;
  readonly files: FakeFiles;
}

interface SceneOptions {
  /** An existing world, for a test that has already written to the database. */
  readonly world?: World;
  /** `false` for a browser that will not promise to keep this site's storage. */
  readonly keeps?: boolean;
}

let scene: Scene | null = null;

async function waitFor(condition: () => boolean | Promise<boolean>, what = 'the condition'): Promise<void> {
  for (let turn = 0; turn < 3000; turn += 1) {
    if (await condition()) return;
    await act(async () => {
      await yieldToDatabase();
    });
  }
  throw new Error(`Timed out waiting for ${what}.`);
}

/** The Record view, open, with the camera turned on and nothing recording yet. */
async function openScene(options: SceneOptions = {}): Promise<Scene> {
  const world = options.world ?? new World();
  if (options.keeps === false) world.disk.persist = async () => false;
  const tab = await openTab(world, { scope: false });
  tab.media.devices = [
    { kind: 'audioinput', deviceId: 'mic-1', label: 'Studio mic' },
    { kind: 'videoinput', deviceId: 'cam-1', label: 'Desk camera' },
  ];
  const documents = fakeDocuments();
  seedScript(documents, sampleScript(), SCRIPT_ID);
  const files = fakeFiles();
  const mounted = mountPanel({
    documents,
    recorder: {
      engine: tab.engine,
      takes: tab.takes,
      devices: { list: () => listInputDevices(tab.media), onChange: () => () => undefined },
      prefs: memoryPrefs(),
      files,
    },
  });
  scene = { world, tab, mounted, files };
  await settle();
  click(inside(find('nav[aria-label="Views"]'), 'button', 'Record'));
  await settle();
  return scene;
}

const stage = () => find(RECORD).dataset.stage;
const phase = (s: Scene) => s.tab.engine.getSnapshot().phase;
const takesOf = (s: Scene): Promise<readonly LocalTake[]> => s.tab.takes.list(TAKE_SCOPE);
const copied = () => document.querySelector(COPY) as HTMLElement | null;
const storageLine = () => document.querySelector(STORAGE) as HTMLElement | null;

async function turnOn(s: Scene): Promise<void> {
  click(byText('button', 'Turn on camera'));
  await waitFor(() => phase(s) === 'preview', 'the preview');
  await settle();
}

/** Press Record and let the count run out: the take is recording when this returns. */
async function record(s: Scene): Promise<void> {
  click(inside(find(SETUP), 'button', 'Record'));
  await waitFor(() => stage() === 'countdown', 'the count');
  advance(3000);
  await waitFor(() => phase(s) === 'recording', 'the take to start');
  await settle();
}

/** Stop, and wait for the screen that says what was kept. */
async function stop(s: Scene): Promise<void> {
  click(byText('button', 'Stop'));
  await waitFor(() => stage() === 'after', 'the take to be saved');
  await settle();
}

/** A camera take read through: two pieces while it runs, the last handed over at Stop. */
async function readThrough(s: Scene, windowS = fileSeconds + 0.1): Promise<void> {
  const parts = pieces();
  s.tab.recorder.emit(parts[0]!);
  s.tab.recorder.emit(parts[1]!);
  s.tab.advance(windowS * 500);
  click(byText('button', 'Next'));
  s.tab.advance(windowS * 500);
  s.tab.recorder.finalPiece = parts[2]!;
  await stop(s);
}

const base64 = async (blob: Blob): Promise<string> => Buffer.from(await blob.arrayBuffer()).toString('base64');

/**
 * The pack's tests all run in one file and one document, so a hook declared at the top
 * level would reach every other suite's tests as well — and the engine's own tests wait on
 * the real clock, which fake timers would stop for good. Each suite of this file asks for
 * these itself, the way the Record view's suite does.
 */
function hooksForThisFile(): void {
  beforeAll(async () => {
    const measured = await measureWebmLength(new Blob([FIXTURE]));
    if (!measured.ok) throw new Error(measured.message);
    fileSeconds = measured.seconds;
    // jsdom has no media playback: the elements are real, what they would play is not.
    const media = HTMLMediaElement.prototype;
    media.play = vi.fn(() => Promise.resolve());
    media.pause = vi.fn();
    media.load = vi.fn();
    Object.defineProperty(media, 'currentTime', {
      configurable: true,
      get(this: { _t?: number }) {
        return this._t ?? 0;
      },
      set(this: { _t?: number }, value: number) {
        this._t = value;
      },
    });
  });

  beforeEach(() => {
    window.localStorage.clear();
    vi.useFakeTimers({ toFake: ['Date', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
  });

  afterEach(async () => {
    scene?.mounted.unmount();
    await scene?.tab.engine.dispose();
    scene = null;
    window.localStorage.clear();
    vi.useRealTimers();
  });
}

describe('the copy of a take to Downloads', () => {
  hooksForThisFile();

  it('sends one copy as soon as the take is saved, and says the browser was given it', async () => {
    const s = await openScene();
    await turnOn(s);

    // Nothing is copied during the count or while the take is being read.
    await record(s);
    expect(s.files.downloads).toHaveLength(0);
    await readThrough(s);

    await waitFor(() => copied()?.textContent === COPY_SENT, 'the copy to be sent');
    expect(s.files.downloads).toHaveLength(1);
    expect(words(copied()!)).toBe('A copy was sent to your Downloads folder.');
  });

  it('copies the take that was kept, under the same name and in the same bytes as Download', async () => {
    const s = await openScene();
    await turnOn(s);
    await record(s);
    await readThrough(s);
    await waitFor(() => s.files.downloads.length === 1, 'the copy');

    const [copy] = s.files.downloads;
    const [take] = await takesOf(s);
    expect(take).toBeDefined();
    // The file the copy holds is the one this take is saved and played as.
    expect(await base64(copy!.blob)).toBe(await base64(await playable(s.tab.takes, take!)));
    expect(copy!.name.endsWith('.webm')).toBe(true);

    // The button beside a take in the list saves exactly the same file under the same name.
    click(inside(find(TAKES), 'button', 'Download'));
    await waitFor(() => s.files.downloads.length === 2, 'the hand-made download');
    expect(s.files.downloads[1]!.name).toBe(copy!.name);
    expect(await base64(s.files.downloads[1]!.blob)).toBe(await base64(copy!.blob));
  });

  it('copies a take that stopped early, with the reason beside it and the length it kept', async () => {
    const s = await openScene();
    await turnOn(s);
    await record(s);
    for (const part of pieces()) s.tab.recorder.emit(part);
    // The camera is unplugged while the person is reading.
    s.tab.media.streams[0]!.getVideoTracks()[0]!.end();
    await waitFor(() => stage() === 'after', 'the take to be saved');
    await settle();

    expect(words(find(AFTER))).toContain('This take stopped early.');
    await waitFor(() => copied()?.textContent === COPY_SENT, 'the copy to be sent');
    const [copy] = s.files.downloads;
    const [take] = await takesOf(s);
    expect(take).toMatchObject({ state: 'partial' });
    expect(await base64(copy!.blob)).toBe(await base64(await playable(s.tab.takes, take!)));
  });

  it('sends one copy only, however often the panel is drawn again or hidden', async () => {
    const s = await openScene();
    await turnOn(s);
    await record(s);
    await readThrough(s);
    await waitFor(() => s.files.downloads.length === 1, 'the copy');

    // Hidden and shown again with the take still on screen, then drawn again from nothing,
    // which is the same as leaving the take: none of it may send a second file.
    s.mounted.show(false);
    await settle();
    s.mounted.show(true);
    await settle();
    s.mounted.remount();
    await settle();
    s.mounted.remount();
    await settle();

    expect(s.files.downloads).toHaveLength(1);
  });

  it('sends nothing during the count, and nothing for a take with nothing in it', async () => {
    const s = await openScene();
    await turnOn(s);

    click(inside(find(SETUP), 'button', 'Record'));
    await waitFor(() => stage() === 'countdown', 'the count');
    advance(1000);
    expect(s.files.downloads).toHaveLength(0);
    advance(2000);
    await waitFor(() => phase(s) === 'recording', 'the take to start');
    await stop(s);

    expect(words(find(AFTER))).toContain('Nothing was recorded, so no take was kept.');
    expect(copied()).toBeNull();
    expect(s.files.downloads).toHaveLength(0);
  });

  it('sends nothing for a take recovered after the tab that was recording it went away', async () => {
    const world = new World();
    const gone = await openTab(world, { scope: false, tab: 'A' });
    await gone.takes.begin({
      id: 'take-crashed',
      scope: TAKE_SCOPE,
      scriptId: SCRIPT_ID,
      scriptVersion: 1,
      prompts: [],
      capture: 'camera',
      mime: 'video/webm',
    });
    await gone.takes.append('take-crashed', 0, new Blob([FIXTURE], { type: 'video/webm' }));

    const s = await openScene({ world });
    await waitFor(() => document.querySelector(RECOVERED) !== null, 'the recovered take to be announced');
    expect(words(find(RECOVERED))).toContain('A recording that was interrupted has been kept');
    expect(copied()).toBeNull();
    expect(s.files.downloads).toHaveLength(0);
    // It keeps its own Download button, which saves the same file by hand.
    click(inside(find(TAKES), 'button', 'Download'));
    await waitFor(() => s.files.downloads.length === 1, 'the hand-made download');
  });

  it('sends nothing when the person has turned the copy off, and remembers that in this browser', async () => {
    const s = await openScene();
    click(byText('label', COPY_LABEL).querySelector('input')!);
    expect(copyAfterEachTake()).toBe(false);
    expect(window.localStorage.getItem(COPY_KEY)).toBe('off');
    await turnOn(s);
    await record(s);
    await readThrough(s);

    expect(words(find(AFTER))).toContain('Your take is saved on this device');
    expect(copied()).toBeNull();
    expect(s.files.downloads).toHaveLength(0);

    // Back in the setup, the same box leaves the copy on again, and that is remembered too.
    click(byText('button', 'Done'));
    await settle();
    click(byText('label', COPY_LABEL).querySelector('input')!);
    expect(copyAfterEachTake()).toBe(true);
    expect(window.localStorage.getItem(COPY_KEY)).toBe('on');
    rememberCopyAfterEachTake(false);
    expect(copyAfterEachTake()).toBe(false);
  });

  it('leaves the take saved here and points at Download when the copy cannot be started', async () => {
    const s = await openScene();
    s.files.refuses = 'the browser would not start it';
    await turnOn(s);
    await record(s);
    await readThrough(s);

    await waitFor(() => copied()?.textContent === COPY_FAILED, 'the copy to be refused');
    expect(s.files.downloads).toHaveLength(0);
    // The take itself is untouched: saved, playable, and with its own Download button.
    expect(words(find(AFTER))).toContain('Your take is saved on this device');
    s.files.refuses = null;
    click(inside(find(TAKES), 'button', 'Download'));
    await waitFor(() => s.files.downloads.length === 1, 'the hand-made download');
  });
});

describe('asking the browser to keep this site’s storage', () => {
  hooksForThisFile();

  it('says one quiet line when the browser will not promise, and nothing when it will', async () => {
    const refused = await openScene({ keeps: false });
    expect(storageLine()).toBeNull();
    await turnOn(refused);
    await waitFor(() => storageLine() !== null, 'the line about storage');
    expect(words(storageLine()!)).toBe(
      'Chrome may clear takes if this computer runs low on space. Keep the Downloads copy on.',
    );
    // A refusal is said, not acted on: the take still records, and is still copied.
    await record(refused);
    expect(phase(refused)).toBe('recording');
    await readThrough(refused);
    await waitFor(() => refused.files.downloads.length === 1, 'the copy');
    refused.mounted.unmount();
    await refused.tab.engine.dispose();
    scene = null;

    const kept = await openScene();
    await turnOn(kept);
    await settle();
    expect(storageLine()).toBeNull();
  });
});
