// @vitest-environment jsdom
/**
 * The Recorder's Record view, through the real extension and the editor's own
 * panel host, against the engine's fakes: a camera that is granted when a test
 * says so, a recorder that hands over a real WebM, a worklet that runs the real
 * source, one database, one set of Web Locks and one disk shared by tabs.
 *
 * What is proved is what a person sees and can do on each screen, and the rules
 * that keep a take safe: nothing is asked of the devices before a click, the
 * script is saved and frozen before anything is recorded, a take outlives the
 * panel being hidden or going full screen, the other views are closed until it
 * stops, and nothing is uploaded.
 *
 * Timers are fake for the clock (the 3, 2, 1 and the time on a card) and real for
 * the database, which answers on its own schedule: `waitFor` yields to it.
 */
import { act } from 'react';
import { setImmediate as yieldToDatabase } from 'node:timers/promises';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { listInputDevices } from '../../../astrid/packs/recorder/ui/recorder/audioSettings';
import { INTERRUPTED_REASON, type LocalTake, type TakeScope } from '../../../astrid/packs/recorder/ui/recorder/localTakes';
import type { FileSink, InputPrefs } from '../../../astrid/packs/recorder/ui/recorder/services';
import { length } from '../../../astrid/packs/recorder/ui/recorder/views/record/run';
import { measureWebmLength } from '../../../astrid/packs/recorder/ui/recorder/webmLength';
import type { ChosenInputs } from '../../../astrid/packs/recorder/ui/recorder/audioSettings';
import { isActivatableTarget } from '@/tools/video-editor/hooks/useKeyboardShortcuts.ts';
import { isEditableTarget } from '@/tools/video-editor/lib/coordinate-utils.ts';
import { PANEL_SCOPE, World, openTab, type Tab } from './engineFakes';
import { WEBM_FIXTURES } from './webmFixtures';
import { fakeDocuments, type FakeDocuments } from './documentsFake';
import {
  PANEL,
  FULLSCREEN_BUTTON,
  advance,
  all,
  blur,
  byText,
  choose,
  click,
  edited,
  field,
  find,
  inside,
  mountPanel,
  press,
  sampleScript,
  seedScript,
  settle,
  storedScript,
  typeInto,
  words,
  type Mounted,
} from './panelHarness';
import type { Script } from '../../../astrid/packs/recorder/ui/recorder/script';

vi.mock('@/tools/video-editor/contexts/VideoEditorRuntimeContext.tsx', () => ({
  useOptionalVideoEditorRuntime: () => null,
}));

const RECORD = '[data-testid="astrid-recorder-record"]';
const SETUP = '[data-testid="astrid-recorder-setup"]';
const LIVE = '[data-testid="astrid-recorder-live"]';
const AFTER = '[data-testid="astrid-recorder-after"]';
const TAKES = '[data-testid="astrid-recorder-takes"]';
const WORDS = '[data-testid="astrid-recorder-words"]';
const ANNOUNCE = '[data-testid="astrid-recorder-announce"]';
const COUNTDOWN = '[data-testid="astrid-recorder-countdown"]';
const LEVEL = '[data-testid="astrid-recorder-level"]';
const HEARD = '[data-testid="astrid-recorder-heard"]';
const PREVIEW = '[data-testid="astrid-recorder-preview"]';
const REFUSED = '[data-testid="astrid-recorder-refused"]';
const TROUBLE = '[data-testid="astrid-recorder-trouble"]';
const BLOCKED = '[data-testid="astrid-recorder-blocked"]';
const RECOVERED = '[data-testid="astrid-recorder-recovered"]';
const MARK = '[data-testid="astrid-recorder-mark"]';
const PLAYER = '[data-testid="astrid-recorder-player"]';
const SPACE = '[data-testid="astrid-recorder-space"]';
const NOTHING = '[data-testid="astrid-recorder-nothing"]';
const RECORDING = '[data-testid="astrid-recorder-recording"]';
const CARD_TIME = '[data-testid="astrid-recorder-card-time"]';
const TAKE_TIME = '[data-testid="astrid-recorder-take-time"]';
const POSITION = '[data-testid="astrid-recorder-position"]';

const TAKE_SCOPE: TakeScope = { personId: 'person-1', workspaceId: 'workspace-1', projectId: 'project-1' };
const SCRIPT_ID = 'document:script-1';

// ------------------------------------------------------------------- fixtures

const FIXTURE = Uint8Array.from(atob(WEBM_FIXTURES['live-clusters.webm']), (c) => c.charCodeAt(0));
let fileSeconds = 0;

/** The fixture as three pieces, which join back into exactly the file. */
function pieces(): Blob[] {
  const size = Math.ceil(FIXTURE.length / 3);
  return [0, 1, 2].map((i) => new Blob([FIXTURE.slice(i * size, (i + 1) * size)], { type: 'video/webm' }));
}

/** What the panel does with this device's files: counted, never fetched. */
interface FakeFiles extends FileSink {
  readonly created: string[];
  readonly revoked: string[];
  readonly downloads: { readonly name: string; readonly blob: Blob }[];
}

function fakeFiles(): FakeFiles {
  const created: string[] = [];
  const revoked: string[] = [];
  const downloads: { name: string; blob: Blob }[] = [];
  return {
    created,
    revoked,
    downloads,
    createUrl: () => {
      created.push(`blob:test/${created.length + 1}`);
      return created[created.length - 1]!;
    },
    revokeUrl: (url) => {
      revoked.push(url);
    },
    download: (blob, name) => {
      downloads.push({ blob, name });
    },
  };
}

function memoryPrefs(initial: Record<string, ChosenInputs> = {}): InputPrefs & { readonly saved: Map<string, ChosenInputs> } {
  const saved = new Map(Object.entries(initial));
  return { saved, load: (person) => saved.get(person) ?? {}, save: (person, inputs) => void saved.set(person, inputs) };
}

const fetchSpy = vi.fn();
let scene: Scene | null = null;

// ---------------------------------------------------------------------- scene

interface Scene {
  readonly world: World;
  readonly tab: Tab;
  readonly mounted: Mounted;
  readonly documents: FakeDocuments;
  readonly files: FakeFiles;
  readonly prefs: ReturnType<typeof memoryPrefs>;
}

interface SceneOptions {
  readonly script?: Script;
  readonly world?: World;
  readonly tab?: Tab;
  readonly documents?: FakeDocuments;
  readonly prefs?: ReturnType<typeof memoryPrefs>;
  readonly scope?: null;
  readonly visible?: boolean;
  /** Stay on the Script view instead of opening Record. */
  readonly stay?: boolean;
}

/** Yield to the database, which answers on its own schedule, until `condition` holds. */
async function waitFor(condition: () => boolean | Promise<boolean>, what = 'the condition'): Promise<void> {
  for (let turn = 0; turn < 3000; turn += 1) {
    if (await condition()) return;
    await act(async () => {
      await yieldToDatabase();
    });
  }
  throw new Error(`Timed out waiting for ${what}.`);
}

async function openScene(options: SceneOptions = {}): Promise<Scene> {
  const world = options.world ?? new World();
  const tab = options.tab ?? (await openTab(world, { scope: false }));
  tab.media.devices = [
    { kind: 'audioinput', deviceId: 'mic-1', label: 'Studio mic' },
    { kind: 'audioinput', deviceId: 'mic-2', label: 'Headset mic' },
    { kind: 'videoinput', deviceId: 'cam-1', label: 'Desk camera' },
    { kind: 'videoinput', deviceId: 'cam-2', label: 'Laptop camera' },
  ];
  const documents = options.documents ?? fakeDocuments();
  if (options.documents === undefined) seedScript(documents, options.script ?? sampleScript(), SCRIPT_ID);
  const files = fakeFiles();
  const prefs = options.prefs ?? memoryPrefs();
  const mounted = mountPanel({
    documents,
    ...(options.scope === null ? { scope: null } : {}),
    ...(options.visible === undefined ? {} : { visible: options.visible }),
    recorder: {
      engine: tab.engine,
      takes: tab.takes,
      devices: { list: () => listInputDevices(tab.media), onChange: () => () => undefined },
      prefs,
      files,
    },
  });
  scene = { world, tab, mounted, documents, files, prefs };
  await settle();
  if (!options.stay) openRecord();
  await settle();
  return scene;
}

/** A radio button, by the words next to it. */
const radio = (text: string): HTMLInputElement => byText('label', text).querySelector('input') as HTMLInputElement;

/** The main button, which is also called Record: the one in the setup, not the view's tab. */
const recordButton = () => inside(find(SETUP), 'button', 'Record');

const nav = (label: string) => inside(find('nav[aria-label="Views"]'), 'button', label);
const openRecord = () => click(nav('Record'));
const stage = () => find(RECORD).dataset.stage;
const phase = (s: Scene) => s.tab.engine.getSnapshot().phase;
const takesOf = (s: Scene) => s.tab.takes.list(TAKE_SCOPE);

async function turnOn(s: Scene, label = 'Turn on camera'): Promise<void> {
  click(byText('button', label));
  await waitFor(() => phase(s) === 'preview', 'the preview');
  await settle();
}

/** Press Record and let the count run out: the take is recording when this returns. */
async function record(s: Scene): Promise<void> {
  click(recordButton());
  await waitFor(() => stage() === 'countdown', 'the count');
  advance(3000);
  await waitFor(() => phase(s) === 'recording', 'the take to start');
  await settle();
}

/** Voice: `seconds` of a tone through the real worklet, a block at a time, on the engine's own clock. */
function speak(tab: Tab, seconds: number, amplitude = 0.5, from = 0): number {
  const blocks = Math.round((seconds * 48000) / 1024);
  act(() => {
    for (let b = 0; b < blocks; b++) {
      tab.advance(1024 / 48);
      tab.node.feed(
        Float32Array.from({ length: 1024 }, (_, k) => amplitude * Math.sin((2 * Math.PI * 440 * (from + b * 1024 + k)) / 48000)),
      );
    }
  });
  return from + blocks * 1024;
}

/** A camera take read through, a card change half way, handed to Stop with its last piece. */
async function readThrough(s: Scene, windowS = fileSeconds + 0.1): Promise<void> {
  const parts = pieces();
  s.tab.recorder.emit(parts[0]!);
  s.tab.recorder.emit(parts[1]!);
  s.tab.advance(windowS * 500);
  click(byText('button', 'Next'));
  s.tab.advance(windowS * 500);
  s.tab.recorder.finalPiece = parts[2]!;
  click(byText('button', 'Stop'));
  await waitFor(() => stage() === 'after', 'the take to be saved');
  await settle();
}

const storedTakes = async (s: Scene): Promise<readonly LocalTake[]> => s.tab.takes.list(TAKE_SCOPE);

/** The sample script with an open pickup on its second line, in its own words. */
function withPickup(): Script {
  return edited(sampleScript(), {
    op: 'insert-pickup',
    at: 0,
    pickup: {
      id: 'pu1',
      line_id: 'l2',
      title: 'Softer read',
      text_override: 'The vice came with the bench, years ago.',
      points: null,
      direction: null,
      target_seconds: null,
      status: 'open',
    },
  });
}

// The pack's tests all run in one file, so these hooks belong to this suite alone: fake timers
// anywhere else would stop the engine's own tests, which wait on the real clock.
describe('the Record view', () => {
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
    fetchSpy.mockClear();
    vi.stubGlobal('fetch', fetchSpy);
    vi.useFakeTimers({ toFake: ['Date', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
  });

  afterEach(async () => {
    scene?.mounted.unmount();
    await scene?.tab.engine.dispose();
    scene = null;
    vi.useRealTimers();
    vi.unstubAllGlobals();
    // Nothing is uploaded, in any scenario.
    expect(fetchSpy).not.toHaveBeenCalled();
  });


  describe('opening the Record view', () => {
    it('is the fourth view, between Rehearse and Pickups, and asks nothing of the camera or microphone', async () => {
      const s = await openScene();

      const names = all('nav[aria-label="Views"] button').map((button) => button.textContent);
      expect(names).toEqual(['Script', 'Rehearse', 'Record', 'Pickups']);
      expect(nav('Record')).toHaveAttribute('aria-current', 'true');
      expect(stage()).toBe('setup');
      // Opening the view is not a click on the camera: nothing was requested, nothing is on.
      expect(s.tab.media.calls).toHaveLength(0);
      expect(phase(s)).toBe('idle');
      expect(find(PANEL).querySelector('video')).toBeNull();
      // The main button is the only way on.
      expect(byText('button', 'Turn on camera')).not.toBeDisabled();
    });

    it('offers camera or voice only, what to record, and the inputs by name', async () => {
      await openScene();

      expect(radio('Camera')).toBeChecked();
      expect(radio('Voice only')).not.toBeChecked();
      const setup = words(SETUP);
      expect(setup).toContain('The whole script (2 cards)');
      expect(setup).toContain('From this card on');
      expect(setup).toContain('Only this card');
      expect(setup).toContain('Open pickups (0)');
      expect(radio('Open pickups (0)')).toBeDisabled();
      const mics = [...(field('Microphone to use') as unknown as HTMLSelectElement).options].map((o) => o.textContent);
      expect(mics).toEqual(['Studio mic', 'Headset mic']);
      const cameras = [...(field('Camera to use') as unknown as HTMLSelectElement).options].map((o) => o.textContent);
      expect(cameras).toEqual(['Desk camera', 'Laptop camera']);
      // Voice only has no camera to choose.
      click(radio('Voice only'));
      expect(document.querySelector('[aria-label="Camera to use"]')).toBeNull();
      expect(byText('button', 'Turn on microphone')).not.toBeNull();
    });

    it('says how much room is left before starting, and warns when it is low', async () => {
      const s = await openScene();
      await waitFor(() => document.querySelector(SPACE) !== null, 'the room left');
      expect(words(SPACE)).toMatch(/^Room for about \d+ minutes of camera recording/);
      expect(find(SPACE).className).not.toContain('destructive');

      // 400 MB is a little over six minutes of camera at this bit rate.
      s.tab.world.disk.room = { quota: 1_000_000_000, usage: 600_000_000 };
      click(radio('Voice only'));
      click(radio('Camera'));
      await waitFor(() => /Space on this computer is low: room for about \d+ minutes/.test(words(SPACE)), 'the warning');
      expect(words(SPACE)).toMatch(/of camera recording\. Free some space/);
      expect(find(SPACE).className).toContain('destructive');
    });

    it('remembers the inputs by device id only, per person, and uses them exactly', async () => {
      const prefs = memoryPrefs();
      const s = await openScene({ prefs });
      choose(field('Microphone to use'), 'Headset mic');
      choose(field('Camera to use'), 'Laptop camera');
      expect(prefs.saved.get('person-1')).toEqual({ microphoneId: 'mic-2', cameraId: 'cam-2' });

      await turnOn(s);
      expect(s.tab.media.calls[0]!.audio).toMatchObject({ deviceId: { exact: 'mic-2' } });
      expect(s.tab.media.calls[0]!.video).toMatchObject({ deviceId: { exact: 'cam-2' } });
      // Nothing else about the person is kept: ids, and nothing else.
      expect(JSON.stringify([...prefs.saved.values()])).not.toMatch(/Headset|Laptop/);

      // Another visit, on a new page of the same browser: the choice is already there.
      s.mounted.unmount();
      const later = await openTab(s.world, { tab: 'B', scope: false });
      await openScene({ prefs, world: s.world, tab: later, documents: s.documents });
      expect((field('Microphone to use') as unknown as HTMLSelectElement).value).toBe('mic-2');
      expect((field('Camera to use') as unknown as HTMLSelectElement).value).toBe('cam-2');
      expect(later.media.calls).toHaveLength(0);
    });

    it('says so, and uses the default, when the remembered camera is not plugged in', async () => {
      await openScene({ prefs: memoryPrefs({ 'person-1': { microphoneId: 'mic-1', cameraId: 'cam-gone' } }) });
      expect(words(SETUP)).toContain('Your usual camera is not connected, so the default one is chosen.');
    });
  });

  describe('turning on the camera', () => {
    it('shows a mirrored preview and a level that moves, and says when it hears you', async () => {
      const s = await openScene();
      await turnOn(s);

      expect(stage()).toBe('setup');
      const preview = find(PREVIEW);
      expect(preview.style.transform).toBe('scaleX(-1)');
      expect(preview).toHaveAttribute('aria-label', 'Your camera, mirrored');
      // The mirror is said once, here, and the recording is not mirrored.
      expect(words(SETUP).match(/not mirrored/g)).toHaveLength(1);
      expect(words(SETUP)).toContain('Your recording is not mirrored.');

      expect(find(LEVEL)).toHaveAttribute('aria-valuenow', '0');
      expect(words(HEARD)).toContain('Say something');
      speak(s.tab, 0.3, 0.5);
      expect(Number(find(LEVEL).getAttribute('aria-valuenow'))).toBeGreaterThan(40);
      expect(words(HEARD)).toBe('We can hear you.');
      // The main button is now Record, and the camera can be turned off.
      expect(recordButton()).not.toBeDisabled();
      expect(byText('button', 'Turn off camera')).not.toBeNull();
    });

    it('turns the camera off again when asked, and when the view is left without recording', async () => {
      const s = await openScene();
      await turnOn(s);
      click(byText('button', 'Turn off camera'));
      await waitFor(() => phase(s) === 'idle');
      expect(s.tab.media.released).toBe(true);

      await turnOn(s);
      expect(s.tab.media.released).toBe(false);
      click(nav('Script'));
      await waitFor(() => phase(s) === 'idle', 'the camera to go off');
      expect(s.tab.media.released).toBe(true);
    });

    it('turns the camera off when the panel is hidden before recording', async () => {
      const s = await openScene();
      await turnOn(s);
      s.mounted.show(false);
      await waitFor(() => phase(s) === 'idle', 'the camera to go off');
      expect(s.tab.media.released).toBe(true);
    });

    it('shows the microphone level without a picture when the browser cannot show it', async () => {
      const s = await openScene();
      s.tab.moduleError = new Error('no worklets here');
      await turnOn(s);
      expect(words(HEARD)).toContain('cannot show the microphone level');
      expect(recordButton()).not.toBeDisabled();
    });
  });

  describe('recording a camera take', () => {
    it('saves the script, counts in, records the words it froze, and plays back with its cards as jump points', async () => {
      const s = await openScene();
      await turnOn(s);

      click(recordButton());
      await waitFor(() => stage() === 'countdown', 'the count');
      // The count is on screen, can be cancelled, and is not in the take: nothing records yet.
      expect(words(COUNTDOWN)).toContain('Starting in 3');
      expect(words(ANNOUNCE)).toContain('Recording starts after a count of three');
      expect(phase(s)).toBe('preview');
      expect(s.tab.recorders).toHaveLength(0);
      advance(1000);
      expect(words(COUNTDOWN)).toContain('2');
      advance(1000);
      expect(words(COUNTDOWN)).toContain('1');
      expect(s.tab.recorders).toHaveLength(0);
      advance(1000);
      await waitFor(() => phase(s) === 'recording');
      await settle();

      // Recording: a red dot and the word, the clocks, the position, the words biggest.
      expect(stage()).toBe('recording');
      expect(words(RECORDING)).toBe('Recording');
      expect(words(ANNOUNCE)).toBe('Recording.');
      expect(words(WORDS)).toContain('This bench has been here for years.');
      expect(words(WORDS)).toContain('The vice came with it.');
      expect(words(WORDS)).toContain('1 · The bench');
      expect(words(WORDS)).toContain('Land the word years.');
      expect(words(WORDS)).toContain('Steady, no hurry.');
      expect(words(CARD_TIME)).toBe('Card 0:00 of 0:08');
      expect(words(TAKE_TIME)).toBe('Take 0:00');
      expect(words(POSITION)).toBe('1 of 2');
      advance(5000);
      expect(words(CARD_TIME)).toBe('Card 0:05 of 0:08');
      expect(words(TAKE_TIME)).toBe('Take 0:05');

      // The other views are closed, the script picker and New script are held, and nothing can be edited.
      for (const label of ['Script', 'Rehearse', 'Pickups']) expect(nav(label)).toBeDisabled();
      expect(nav('Record')).not.toBeDisabled();
      expect(document.querySelector('[data-testid="astrid-recorder-script"]')).toBeNull();
      expect(words(PANEL)).not.toContain('New script');

      await readThrough(s);

      // After: what was kept, the take playing right there, its cards as jump points, and the two ways on.
      expect(words(ANNOUNCE)).toBe('Recording stopped.');
      expect(words(AFTER)).toContain('Your take is saved on this device');
      const [take] = await storedTakes(s);
      expect(take).toMatchObject({ state: 'complete', scriptId: SCRIPT_ID, capture: 'camera' });
      expect(take!.marks.map((mark) => mark.prompt_id)).toEqual(['prompt-1', 'prompt-2']);
      const jumps = all(`${PLAYER} ul[aria-label="Jump to a card"] button`).map((button) => button.textContent);
      expect(jumps).toEqual([`Card 1 · ${length(take!.marks[0]!.start)}`, `Card 2 · ${length(take!.marks[1]!.start)}`]);
      const video = find(`${PLAYER} video`) as HTMLVideoElement;
      expect(video).toHaveAttribute('src', s.files.created[0]);
      click(byText('button', jumps[1]!));
      expect(video.currentTime).toBeCloseTo(take!.marks[1]!.start, 3);
      expect(byText('button', 'Record again')).not.toBeNull();
      expect(byText('button', 'Done')).not.toBeNull();
      // The camera is off while the take is played.
      expect(s.tab.media.released).toBe(true);

      click(byText('button', 'Done'));
      await settle();
      expect(stage()).toBe('setup');
      // The video address made for playing is let go with the player.
      expect(s.files.revoked).toEqual(s.files.created);
    });

    it('freezes the words: an edit to the stored script during the take changes neither the screen nor the take', async () => {
      const s = await openScene();
      await turnOn(s);
      await record(s);
      const stored = (await storedScript(s.documents, SCRIPT_ID)) as Script;

      // The agent rewrites the line while the person is reading.
      s.documents.write(SCRIPT_ID, edited(stored, { op: 'edit-line', lineId: 'l1', patch: { text: 'Something else entirely.' } }));
      act(() => {
        window.dispatchEvent(new Event('focus'));
      });
      await settle();
      expect(words(WORDS)).toContain('This bench has been here for years.');
      expect(words(WORDS)).not.toContain('Something else entirely.');

      await readThrough(s);
      const [take] = await storedTakes(s);
      expect(take!.prompts[0]!.lines[0]!.text).toBe('This bench has been here for years.');
      expect(take!.scriptVersion).toBe(1);
    });

    it('saves a draft first and records the version it saved', async () => {
      const s = await openScene({ stay: true });
      // An edit in Script that is not stored yet when Record is pressed.
      click(field('Line 1a'));
      typeInto(field('Line 1a'), 'This bench has been here for thirty years.');
      blur(field('Line 1a'));
      // Straight on to Record, without waiting for the save the edit started.
      openRecord();
      await settle();
      await turnOn(s);
      await record(s);

      expect((await storedScript(s.documents, SCRIPT_ID)).cards[0]!.lines[0]!.text).toBe('This bench has been here for thirty years.');
      expect(words(WORDS)).toContain('thirty years');
      await readThrough(s);
      const [take] = await storedTakes(s);
      expect(take!.scriptVersion).toBe(s.documents.stored(SCRIPT_ID)!.version);
    });

    it('records whichever scope was chosen: from a card, only a card, or the whole script', async () => {
      const s = await openScene();
      click(radio('Only this card'));
      choose(field('Card'), 'Card 2 — The vice');
      await turnOn(s);
      await record(s);
      expect(words(WORDS)).toContain('It opens wider than it looks.');
      expect(words(POSITION)).toBe('1 of 1');
      expect(byText('button', 'Next')).toBeDisabled();
      for (const part of pieces()) s.tab.recorder.emit(part);
      click(byText('button', 'Stop'));
      await waitFor(() => stage() === 'after');
      const [take] = await storedTakes(s);
      expect(take!.prompts.map((prompt) => prompt.card_id)).toEqual(['c2']);
    });
  });

  describe('a voice-only take', () => {
    it('never asks for the camera, shows no picture, records through the microphone and plays it back', async () => {
      const s = await openScene();
      click(radio('Voice only'));
      click(byText('button', 'Turn on microphone'));
      await waitFor(() => phase(s) === 'preview');
      await settle();

      expect(find(PANEL).querySelector('video')).toBeNull();
      expect(s.tab.media.calls.every((call) => call.video === false)).toBe(true);
      speak(s.tab, 0.3);
      expect(words(HEARD)).toBe('We can hear you.');

      await record(s);
      expect(find(PANEL).querySelector('video')).toBeNull();
      // The level is on screen while recording, so the person knows the microphone is still hearing.
      expect(find(LIVE).querySelector('[role="meter"]')).not.toBeNull();
      const at = speak(s.tab, 1);
      click(byText('button', 'Next'));
      speak(s.tab, 1, 0.5, at);
      click(byText('button', 'Stop'));
      await waitFor(() => stage() === 'after');
      await settle();

      expect(s.tab.media.calls.every((call) => call.video === false)).toBe(true);
      expect(s.tab.recorders).toHaveLength(0);
      expect(find(`${PLAYER} audio`)).toHaveAttribute('src', s.files.created[0]);
      expect(find(PLAYER).querySelector('video')).toBeNull();
      const [take] = await storedTakes(s);
      expect(take).toMatchObject({ capture: 'voice', state: 'complete' });
      expect(take!.marks).toHaveLength(2);
    });
  });

  describe('the count', () => {
    it('can be cancelled, by the button or by Escape, and nothing is recorded or saved as a take', async () => {
      const s = await openScene();
      await turnOn(s);

      click(recordButton());
      await waitFor(() => stage() === 'countdown');
      advance(1500);
      click(byText('button', 'Cancel'));
      await settle();
      expect(stage()).toBe('setup');
      // The camera is still on for the next try; nothing was started or kept.
      expect(phase(s)).toBe('preview');
      expect(s.tab.recorders).toHaveLength(0);
      advance(5000);
      expect(phase(s)).toBe('preview');

      click(recordButton());
      await waitFor(() => stage() === 'countdown');
      press('Escape', { target: find(`${LIVE} [role="group"]`) });
      await settle();
      expect(stage()).toBe('setup');
      advance(5000);
      expect(s.tab.recorders).toHaveLength(0);
      expect(await storedTakes(s)).toHaveLength(0);
    });

    it('is called off when the panel is hidden, so a take never starts out of sight', async () => {
      const s = await openScene();
      await turnOn(s);
      click(recordButton());
      await waitFor(() => stage() === 'countdown');
      s.mounted.show(false);
      advance(5000);
      await settle();
      expect(s.tab.recorders).toHaveLength(0);
      expect(phase(s)).not.toBe('recording');
    });
  });

  describe('reading while recording', () => {
    it('moves between cards with the arrows and Space, as in Rehearse, and Escape does not stop the take', async () => {
      const s = await openScene();
      await turnOn(s);
      await record(s);
      expect(document.activeElement).toBe(find(`${LIVE} [role="group"]`));

      press('ArrowRight');
      expect(words(POSITION)).toBe('2 of 2');
      expect(words(WORDS)).toContain('It opens wider than it looks.');
      expect(words(CARD_TIME)).toBe('Card 0:00 of 0:05');
      press('ArrowRight');
      expect(words(POSITION)).toBe('2 of 2');
      press('ArrowLeft');
      expect(words(POSITION)).toBe('1 of 2');
      press(' ');
      expect(words(POSITION)).toBe('2 of 2');

      press('Escape');
      await settle();
      expect(stage()).toBe('recording');
      expect(phase(s)).toBe('recording');

      // Space on a button presses the button and does not also move on.
      const previous = byText('button', 'Previous');
      press(' ', { target: previous });
      expect(words(POSITION)).toBe('2 of 2');
      click(previous);
      expect(words(POSITION)).toBe('1 of 2');
      expect(byText('button', 'Previous')).toBeDisabled();
      expect(s.tab.engine.getSnapshot().promptId).toBe('prompt-1');
    });

    it('keeps recording when the panel is hidden and shown, and when full screen is entered and left', async () => {
      const s = await openScene();
      await turnOn(s);
      await record(s);
      advance(2000);
      const take = s.tab.engine.getSnapshot().take!.id;

      s.mounted.show(false);
      await settle();
      advance(3000);
      expect(phase(s)).toBe('recording');
      s.mounted.show(true);
      await settle();
      expect(stage()).toBe('recording');
      expect(words(TAKE_TIME)).toBe('Take 0:05');
      expect(s.tab.recorder.stopCalls).toBe(0);

      s.mounted.fullscreen();
      await settle();
      expect(find(LIVE)).toHaveAttribute('data-size', 'full');
      expect(phase(s)).toBe('recording');
      expect(words(WORDS)).toContain('This bench has been here for years.');
      s.mounted.exitFullscreen();
      await settle();
      expect(find(LIVE)).toHaveAttribute('data-size', 'sidebar');
      expect(phase(s)).toBe('recording');
      expect(s.tab.engine.getSnapshot().take!.id).toBe(take);
      expect(s.tab.recorder.stopCalls).toBe(0);

      await readThrough(s);
      expect(await storedTakes(s)).toHaveLength(1);
    });

    it('puts the words at the top of the full screen with a small preview in the corner, and the preview above them in the sidebar', async () => {
      const s = await openScene();
      await turnOn(s);
      await record(s);

      // Sidebar: the picture comes first, then the words.
      let preview = find(PREVIEW);
      let area = find(WORDS);
      expect(find(LIVE)).toHaveAttribute('data-size', 'sidebar');
      expect(preview.compareDocumentPosition(area) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

      s.mounted.fullscreen();
      await settle();
      // Full screen: the words fill the top, and the preview is a small thing in the bar below.
      preview = find(PREVIEW);
      area = find(WORDS);
      expect(find(LIVE)).toHaveAttribute('data-size', 'full');
      expect(area.compareDocumentPosition(preview) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(find(`${LIVE} [role="group"]`).contains(preview)).toBe(false);
      expect(preview.style.transform).toBe('scaleX(-1)');
      // The stream the preview shows is the recording's own: one camera, one permission.
      expect(s.tab.media.calls).toHaveLength(1);
      // The reading area takes the keyboard, so the host does not land it on a button.
      expect(find(`${LIVE} [role="group"]`)).toHaveAttribute('data-autofocus', 'true');
    });

    it('can be stopped from the editor’s own bar, with the panel hidden', async () => {
      const s = await openScene();
      await turnOn(s);
      await record(s);
      s.tab.recorder.emit(pieces()[0]!);
      s.mounted.show(false);
      await settle();
      expect(s.tab.pendingWork.open.map((work) => work.status)).toEqual(['Recording']);

      s.tab.recorder.finalPiece = pieces()[2]!;
      await act(async () => {
        await s.tab.pendingWork.pressStop();
      });
      await waitFor(() => phase(s) === 'finished');
      s.mounted.show(true);
      await settle();

      expect(stage()).toBe('after');
      expect(await storedTakes(s)).toHaveLength(1);
      expect(s.tab.pendingWork.open).toHaveLength(0);
    });
  });

  describe('when the panel is drawn again during a take', () => {
    it('shows the Record view and ends on the finished take, not the script', async () => {
      const s = await openScene();
      await turnOn(s);
      await record(s);
      advance(4000);

      // The editor rebuilds the dock: a new panel, back on the Script view, with no memory of the take.
      s.mounted.remount();
      await settle();
      expect(stage()).toBe('recording');
      expect(nav('Record')).toHaveAttribute('aria-current', 'true');
      expect(words(WORDS)).toContain('This bench has been here for years.');
      expect(words(TAKE_TIME)).toBe('Take 0:04');
      expect(phase(s)).toBe('recording');
      expect(s.tab.recorder.stopCalls).toBe(0);
      // Still held: the other views are closed.
      expect(nav('Script')).toBeDisabled();

      await readThrough(s);
      expect(stage()).toBe('after');
      expect(words(AFTER)).toContain('Your take is saved on this device');
      expect(find(`${PLAYER} video`)).toBeTruthy();
      expect(await storedTakes(s)).toHaveLength(1);

      // And Done is the person's to press.
      click(byText('button', 'Done'));
      await settle();
      expect(stage()).toBe('setup');
    });

    it('does the same when the script had not loaded again by the time the take stopped', async () => {
      const s = await openScene();
      await turnOn(s);
      await record(s);
      s.mounted.remount();
      // Stopped from the editor's bar before the new panel has finished reading its script.
      s.tab.recorder.emit(pieces()[0]!);
      s.tab.recorder.emit(pieces()[1]!);
      s.tab.recorder.finalPiece = pieces()[2]!;
      await act(async () => {
        await s.tab.pendingWork.pressStop();
      });
      await waitFor(() => stage() === 'after', 'the finished take');
      expect(words(AFTER)).toContain('saved on this device');
    });
  });

  describe('the editor’s own keys while a take is recorded', () => {
    /**
     * The editor's keyboard handler as the App attaches it (`useKeyboardShortcuts.ts`): one window
     * listener in the bubble phase, which leaves a key alone when something already prevented it,
     * when it lands on a field, when Space or Enter lands on a button, and while a panel is full
     * screen. It records what it would do instead of doing it.
     */
    function editor(): { acted: string[]; stop: () => void } {
      const acted: string[] = [];
      const listener = (event: KeyboardEvent) => {
        if (isEditableTarget(event.target) || event.defaultPrevented) return;
        if ((event.key === ' ' || event.key === 'Enter') && isActivatableTarget(event.target)) return;
        if (document.querySelector('[data-panel-fullscreen-frame]')) return;
        const command = event.metaKey || event.ctrlKey;
        const plain = !event.metaKey && !event.ctrlKey && !event.altKey;
        const key = event.key.toLowerCase();
        if (command && key === 'z') acted.push('undo');
        else if (command && key === 'y') acted.push('redo');
        else if (command && key === 'a') acted.push('select all');
        else if (event.altKey && event.key.startsWith('Arrow')) acted.push('nudge or seek');
        else if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') acted.push('seek');
        else if (event.key === 'ArrowUp' || event.key === 'ArrowDown') acted.push('move clip');
        else if (event.code === 'Space' && plain) acted.push('play');
        else if (['m', 'f', 's'].includes(key) && plain) acted.push(`shortcut ${key}`);
        else if (event.key === 'Backspace' || event.key === 'Delete') acted.push('delete');
        else if (event.key === 'Escape') acted.push('clear selection');
      };
      window.addEventListener('keydown', listener);
      return { acted, stop: () => window.removeEventListener('keydown', listener) };
    }

    const KEYS: readonly KeyboardEventInit[] = [
      { key: ' ', code: 'Space' },
      { key: ' ', code: 'Space', shiftKey: true },
      { key: 'ArrowLeft', code: 'ArrowLeft' },
      { key: 'ArrowRight', code: 'ArrowRight' },
      { key: 'ArrowRight', code: 'ArrowRight', altKey: true },
      { key: 'ArrowRight', code: 'ArrowRight', shiftKey: true },
      { key: 'ArrowUp', code: 'ArrowUp' },
      { key: 'ArrowDown', code: 'ArrowDown' },
      { key: 'm', code: 'KeyM' },
      { key: 'f', code: 'KeyF' },
      { key: 's', code: 'KeyS' },
      { key: 'Delete', code: 'Delete' },
      { key: 'Backspace', code: 'Backspace' },
      { key: 'Escape', code: 'Escape' },
      { key: 'z', code: 'KeyZ', ctrlKey: true },
      { key: 'z', code: 'KeyZ', metaKey: true, shiftKey: true },
      { key: 'a', code: 'KeyA', metaKey: true },
    ];

    /** Press a key on `target` the way the browser delivers it, and say whether anything prevented it. */
    function key(target: Element, init: KeyboardEventInit): boolean {
      const event = new KeyboardEvent('keydown', { bubbles: true, cancelable: true, ...init });
      act(() => {
        target.dispatchEvent(event);
      });
      return event.defaultPrevented;
    }

    it('reach nothing in the editor from the words or from Previous, Next and Stop', async () => {
      const s = await openScene();
      await turnOn(s);
      await record(s);
      const probe = editor();
      try {
        const area = find(`${LIVE} [role="group"]`);
        for (const target of [area, byText('button', 'Next'), byText('button', 'Previous'), byText('button', 'Stop')]) {
          (target as HTMLElement).focus();
          for (const init of KEYS) {
            // Space on a button is the button's own, which the editor also leaves alone.
            key(target, init);
          }
        }
        expect(probe.acted).toEqual([]);
        expect(phase(s)).toBe('recording');
      } finally {
        probe.stop();
      }
    });

    it('would play, seek and split if nothing stopped them, which is what the probe is for', async () => {
      const s = await openScene();
      await turnOn(s);
      await record(s);
      const probe = editor();
      try {
        // The same keys with the focus outside the panel's reading: the editor takes them.
        for (const init of KEYS) key(document.body, init);
        expect(probe.acted).toEqual(
          expect.arrayContaining(['play', 'seek', 'nudge or seek', 'move clip', 'delete', 'undo', 'select all', 'clear selection']),
        );
      } finally {
        probe.stop();
      }
      expect(s.tab.recorder.stopCalls).toBe(0);
    });

    it('still lets Tab, the function keys, the browser’s own chords and Space on a button through', async () => {
      const s = await openScene();
      await turnOn(s);
      await record(s);
      const next = byText('button', 'Next');
      next.focus();
      expect(key(next, { key: 'Tab', code: 'Tab' })).toBe(false);
      expect(key(next, { key: 'F5', code: 'F5' })).toBe(false);
      expect(key(next, { key: 'r', code: 'KeyR', metaKey: true })).toBe(false);
      expect(key(next, { key: 'r', code: 'KeyR', ctrlKey: true })).toBe(false);
      expect(key(next, { key: ' ', code: 'Space' })).toBe(false);
      expect(key(next, { key: 'Enter', code: 'Enter' })).toBe(false);
      // …and the reading keys still read.
      expect(key(find(`${LIVE} [role="group"]`), { key: 'ArrowRight', code: 'ArrowRight' })).toBe(true);
      expect(words(POSITION)).toBe('2 of 2');
      // Arrows from Previous read too, where they used to fall through to the editor.
      byText('button', 'Previous').focus();
      expect(key(byText('button', 'Previous'), { key: 'ArrowLeft', code: 'ArrowLeft' })).toBe(true);
      expect(words(POSITION)).toBe('1 of 2');
    });
  });

  describe('when the script cannot be saved', () => {
    it('does not start recording, and says why', async () => {
      const s = await openScene({ stay: true });
      vi.spyOn(s.documents, 'update').mockRejectedValue(new Error('the server is not answering'));
      click(field('Line 1a'));
      typeInto(field('Line 1a'), 'Different words.');
      blur(field('Line 1a'));
      await settle();
      openRecord();
      await settle();
      await turnOn(s);

      click(recordButton());
      await settle();
      await settle();

      expect(stage()).toBe('setup');
      expect(words(REFUSED)).toContain('Recording did not start.');
      expect(words(REFUSED)).toContain('The script could not be saved, so nothing was recorded.');
      expect(words(REFUSED)).toContain('the server is not answering');
      // No count, no take, nothing in the camera's recorder.
      advance(5000);
      expect(s.tab.recorders).toHaveLength(0);
      expect(await storedTakes(s)).toHaveLength(0);
      expect(phase(s)).toBe('preview');
    });

    it('does not start recording when the stored script changed under the draft, and says which way out', async () => {
      const s = await openScene({ stay: true });
      click(field('Line 1a'));
      typeInto(field('Line 1a'), 'My words.');
      // Another writer changes the same line first, so the save that follows is a clash.
      const documents = s.documents;
      const original = documents.update.bind(documents);
      vi.spyOn(documents, 'update').mockImplementationOnce(async (id, content, version) => {
        documents.write(id, edited(await storedScript(documents, id), { op: 'edit-line', lineId: 'l1', patch: { text: 'Their words.' } }));
        return original(id, content, version);
      });
      blur(field('Line 1a'));
      await settle();
      openRecord();
      await settle();
      await turnOn(s);
      click(recordButton());
      await settle();
      await settle();

      expect(stage()).toBe('setup');
      expect(words(REFUSED)).toMatch(/Choose Keep mine or Use theirs first/);
      expect(s.tab.recorders).toHaveLength(0);
    });
  });

  describe('a partial take', () => {
    it('says what was kept and why it stopped, and lists it as partial', async () => {
      const s = await openScene();
      await turnOn(s);
      await record(s);
      for (const part of pieces()) s.tab.recorder.emit(part);
      // The camera is unplugged while the person is reading.
      s.tab.media.streams[0]!.getVideoTracks()[0]!.end();
      await waitFor(() => stage() === 'after');
      await settle();

      expect(words(AFTER)).toMatch(/This take stopped early\. 0:\d\d of it was kept\./);
      expect(words(AFTER)).toContain('The camera or microphone stopped working or was unplugged, so recording stopped.');
      expect(words(AFTER)).toContain('What was recorded so far is kept.');
      const [take] = await storedTakes(s);
      expect(take).toMatchObject({ state: 'partial' });
      expect(take!.partial_reason).toMatch(/unplugged/);
      // The list says the same, below.
      const row = find(`${TAKES} [data-take="${take!.id}"]`);
      expect(words(row)).toMatch(/Camera · 0:\d\d/);
      expect(words(row)).toContain('Partial');
      expect(words(row)).toContain('so recording stopped');
    });

    it('says nothing was recorded when nothing was', async () => {
      const s = await openScene();
      await turnOn(s);
      await record(s);
      click(byText('button', 'Stop'));
      await waitFor(() => stage() === 'after');
      expect(words(AFTER)).toContain('Nothing was recorded, so no take was kept.');
      expect(document.querySelector(PLAYER)).toBeNull();
      expect(await storedTakes(s)).toHaveLength(0);
    });

    it('keeps a take whose cards could not be matched, and says why with the take', async () => {
      const s = await openScene();
      await turnOn(s);
      await record(s);
      // A window far longer than the file: the card times cannot be placed.
      await readThrough(s, fileSeconds + 6);
      expect(words(AFTER)).toContain('The card times could not be matched to the recording');
      const [take] = await storedTakes(s);
      expect(take).toMatchObject({ state: 'complete', marks: [] });
      expect(take!.cards_note).toMatch(/card times could not be matched/);
      // It is still there after the screen is left, in the list and in its player.
      click(byText('button', 'Done'));
      await settle();
      expect(words(find(TAKES))).toContain('The card times could not be matched');
      click(byText('button', 'Play'));
      await settle();
      expect(words(find(PLAYER))).toContain('The card times could not be matched');
    });
  });

  describe('takes recovered after a tab closed', () => {
    it('announces a recovered take once, keeps it as partial, and does not announce it again', async () => {
      const world = new World();
      const closed = await openTab(world, { tab: 'A' });
      await closed.engine.start({
        capture: 'camera',
        script: { id: SCRIPT_ID, version: 1 },
        prompts: [{ id: 'prompt-1', card_id: 'c1', pickup_id: null, lines: [{ id: 'l1', label: '1a', text: 'Words.' }], points: [] }],
        promptId: 'prompt-1',
      });
      for (const part of pieces()) closed.recorder.emit(part);
      await waitFor(() => (closed.engine.getSnapshot().take?.piecesSaved ?? 0) >= 3);
      world.locks.closeTab('A');

      const tab = await openTab(world, { tab: 'B', scope: false });
      const s = await openScene({ world, tab });
      await waitFor(() => document.querySelector(RECOVERED) !== null, 'the notice');

      expect(words(RECOVERED)).toMatch(/A recording that was interrupted has been kept \(0:\d\d, started /);
      expect(words(RECOVERED)).toContain('It is marked partial');
      const [take] = await storedTakes(s);
      expect(take).toMatchObject({ state: 'partial', partial_reason: INTERRUPTED_REASON });
      // And it is in the list, as partial, with the reason.
      await waitFor(() => document.querySelector(`${TAKES} [data-take="${take!.id}"]`) !== null, 'the take in the list');
      expect(words(find(`${TAKES} [data-take="${take!.id}"]`))).toContain(INTERRUPTED_REASON);

      click(byText('button', 'Got it'));
      await settle();
      expect(document.querySelector(RECOVERED)).toBeNull();
      // Finishing something else does not bring it back.
      await turnOn(s);
      await record(s);
      s.tab.recorder.emit(pieces()[0]!);
      click(byText('button', 'Stop'));
      await waitFor(() => stage() === 'after');
      expect(document.querySelector(RECOVERED)).toBeNull();
      s.mounted.unmount();
      scene = null;

      // A new panel on the same device finds nothing more to say.
      const again = await openScene({ world, tab: await openTab(world, { tab: 'C', scope: false }) });
      await settle();
      expect(document.querySelector(RECOVERED)).toBeNull();
      await again.tab.engine.dispose();
    });

    it('gives a take whose last piece stopped mid-element a length, from its last whole frame', async () => {
      const world = new World();
      const closed = await openTab(world, { tab: 'A' });
      await closed.engine.start({
        capture: 'camera',
        script: { id: SCRIPT_ID, version: 1 },
        prompts: [{ id: 'prompt-1', card_id: 'c1', pickup_id: null, lines: [{ id: 'l1', label: '1a', text: 'Words.' }], points: [] }],
        promptId: 'prompt-1',
      });
      // The recorder hands its file over in pieces, and its last piece stops
      // wherever the tab did: here, a few bytes into the third one, which is in
      // the middle of a block rather than on its edge.
      const parts = pieces();
      closed.recorder.emit(parts[0]!);
      closed.recorder.emit(parts[1]!);
      closed.recorder.emit(parts[2]!.slice(0, 16));
      await waitFor(() => (closed.engine.getSnapshot().take?.piecesSaved ?? 0) >= 3);
      const cut = new Uint8Array(
        await new Blob([parts[0]!, parts[1]!, parts[2]!.slice(0, 16)]).arrayBuffer(),
      );
      expect(await measureWebmLength(new Blob([cut]))).toMatchObject({ ok: false, reason: 'cut-off' });
      world.locks.closeTab('A');

      const tab = await openTab(world, { tab: 'B', scope: false });
      const s = await openScene({ world, tab });
      await waitFor(() => document.querySelector(RECOVERED) !== null, 'the notice');
      const [take] = await storedTakes(s);
      expect(take).toMatchObject({ state: 'partial', partial_reason: INTERRUPTED_REASON });
      // The length is read from the last whole frame, so the take has one, and
      // the repaired copy beside it can be played.
      expect(take!.duration_seconds).toBeGreaterThan(0);
      const repaired = await s.tab.takes.readRepaired(take!.id);
      expect(repaired).not.toBeNull();
      expect((await measureWebmLength(repaired!)).ok).toBe(true);
      s.mounted.unmount();
      scene = null;
      await tab.engine.dispose();
    });

    it('says so, in any view, and leads to the takes', async () => {
      const world = new World();
      const closed = await openTab(world, { tab: 'A' });
      await closed.engine.start({
        capture: 'voice',
        script: { id: SCRIPT_ID, version: 1 },
        prompts: [{ id: 'prompt-1', card_id: 'c1', pickup_id: null, lines: [{ id: 'l1', label: '1a', text: 'Words.' }], points: [] }],
        promptId: 'prompt-1',
      });
      speak(closed, 2.2);
      await waitFor(() => (closed.engine.getSnapshot().take?.piecesSaved ?? 0) >= 2);
      world.locks.closeTab('A');

      const tab = await openTab(world, { tab: 'B', scope: false });
      await openScene({ world, tab, stay: true });
      await waitFor(() => document.querySelector(RECOVERED) !== null, 'the notice');
      expect(document.querySelector(RECORD)).toBeNull();

      click(byText('button', 'See it under Takes'));
      await settle();
      expect(find(TAKES)).not.toBeNull();
      expect(words(find(TAKES))).toContain('Voice only');
    });
  });

  describe('the takes on this device', () => {
    /** Two finished takes: a camera take of this script and a voice take of a script that has gone. */
    async function twoTakes(): Promise<Scene> {
      const world = new World();
      const tab = await openTab(world, { tab: 'A' });
      const store = tab.takes;
      const prompts = [
        { id: 'prompt-1', card_id: 'c1', pickup_id: null, lines: [{ id: 'l1', label: '1a', text: 'Words.' }], points: [] },
        { id: 'prompt-2', card_id: 'c2', pickup_id: null, lines: [{ id: 'l3', label: '2a', text: 'More.' }], points: [] },
      ];
      await store.begin({ id: 't-old', scope: TAKE_SCOPE, scriptId: SCRIPT_ID, scriptVersion: 1, prompts, capture: 'camera', mime: 'video/webm' });
      await store.append('t-old', 0, new Blob([FIXTURE], { type: 'video/webm' }));
      await store.finish('t-old', { duration_seconds: 65, marks: [], audio: null });
      await store.begin({
        id: 't-gone',
        scope: TAKE_SCOPE,
        scriptId: 'document:deleted',
        scriptVersion: 3,
        prompts: [prompts[0]!],
        capture: 'voice',
        mime: 'audio/x-pcm;format=s24le;rate=48000;channels=1',
      });
      await store.append('t-gone', 0, new Blob([new Uint8Array(48000 * 3)]));
      await store.finish('t-gone', { duration_seconds: 1, marks: [], audio: null });
      return openScene({ world, tab });
    }

    it('lists them newest first with when, camera or voice, length, cards and whether they are complete, and promises only that they stay here', async () => {
      const s = await twoTakes();
      await waitFor(() => document.querySelector(`${TAKES} [data-take="t-old"]`) !== null);

      const takes = find(TAKES);
      expect(words(takes)).toContain('Takes stay on this device until you add them to Astrid.');
      const row = find(`${TAKES} [data-take="t-old"]`);
      expect(words(row)).toMatch(/Camera · 1:05/);
      expect(words(row)).toContain('The whole script · Complete');
      expect(inside(row, 'button', 'Play')).not.toBeNull();
      expect(inside(row, 'button', 'Download')).not.toBeNull();
      expect(inside(row, 'button', 'Delete')).not.toBeNull();
      // Nothing offers or promises adding to Astrid beyond that one line.
      expect(words(PANEL)).not.toMatch(/add to astrid|add to timeline|upload/i);
      expect([...takes.querySelectorAll('button')].map((b) => b.textContent)).not.toContain('Add to Astrid');
      expect(s.tab.media.calls).toHaveLength(0);
    });

    it('keeps the takes of a script that was deleted reachable, under their own heading', async () => {
      await twoTakes();
      await waitFor(() => document.querySelector(`${TAKES} [data-take="t-gone"]`) !== null);

      const gone = find(`${TAKES} [data-take="t-gone"]`);
      expect(find(TAKES)).toContainElement(gone);
      expect(words(find(TAKES))).toContain('Takes of other scripts (1)');
      expect(words(find(TAKES))).toContain('A script that is no longer in this project');
      expect(words(gone)).toContain('Voice only · 0:01');
      expect(inside(gone, 'button', 'Play')).not.toBeNull();
    });

    it('plays a take where it is, and lets the address go when it is closed', async () => {
      const s = await twoTakes();
      await waitFor(() => document.querySelector(`${TAKES} [data-take="t-old"]`) !== null);

      click(inside(find(`${TAKES} [data-take="t-old"]`), 'button', 'Play'));
      await waitFor(() => s.files.created.length === 1);
      await settle();
      expect(find(`${PLAYER} video`)).toHaveAttribute('src', s.files.created[0]);
      expect(s.files.revoked).toEqual([]);

      click(inside(find(`${TAKES} [data-take="t-old"]`), 'button', 'Close player'));
      await settle();
      expect(s.files.revoked).toEqual(s.files.created);
      expect(document.querySelector(PLAYER)).toBeNull();
    });

    it('downloads the take as a file on this device, named for the script', async () => {
      const s = await twoTakes();
      await waitFor(() => document.querySelector(`${TAKES} [data-take="t-gone"]`) !== null);

      click(inside(find(`${TAKES} [data-take="t-old"]`), 'button', 'Download'));
      await waitFor(() => s.files.downloads.length === 1);
      expect(s.files.downloads[0]!.name).toMatch(/^bench-build-\d{8}-\d{4}\.webm$/);
      expect(new Uint8Array(await s.files.downloads[0]!.blob.arrayBuffer())).toEqual(FIXTURE);

      click(inside(find(`${TAKES} [data-take="t-gone"]`), 'button', 'Download'));
      await waitFor(() => s.files.downloads.length === 2);
      // A voice take is given its header, so it opens in anything that plays sound.
      expect(s.files.downloads[1]!.name).toMatch(/^take-\d{8}-\d{4}\.wav$/);
      const wav = new Uint8Array(await s.files.downloads[1]!.blob.arrayBuffer());
      expect(String.fromCharCode(...wav.subarray(0, 4))).toBe('RIFF');
    });

    it('asks before deleting, says it cannot be undone, and deletes only when told to', async () => {
      const s = await twoTakes();
      await waitFor(() => document.querySelector(`${TAKES} [data-take="t-old"]`) !== null);
      const row = () => find(`${TAKES} [data-take="t-old"]`);

      click(inside(row(), 'button', 'Delete'));
      expect(words(row())).toContain('Delete this take? It is only on this device, so it cannot be undone.');
      expect(await storedTakes(s)).toHaveLength(2);

      click(inside(row(), 'button', 'Keep it'));
      expect(words(row())).not.toContain('cannot be undone');
      expect(await storedTakes(s)).toHaveLength(2);

      click(inside(row(), 'button', 'Delete'));
      click(inside(row(), 'button', 'Delete take'));
      await waitFor(() => document.querySelector(`${TAKES} [data-take="t-old"]`) === null, 'the take to go');
      const left = await storedTakes(s);
      expect(left.map((take) => take.id)).toEqual(['t-gone']);
      expect(await s.tab.takes.readRepaired('t-old')).toBeNull();
    });
  });

  describe('pickups', () => {
    it('records the open pickups, never marks one recorded itself, and offers Mark recorded after the take', async () => {
      const s = await openScene({ script: withPickup() });
      expect(words(SETUP)).toContain('Open pickups (1)');
      click(radio('Open pickups (1)'));
      await turnOn(s);
      await record(s);

      // The pickup's own words, alone: this is the line to say again.
      expect(words(WORDS)).toContain('The vice came with the bench, years ago.');
      expect(words(WORDS)).not.toContain('This bench has been here for years.');
      expect(words(WORDS)).toContain('Card 1 — The bench');
      expect(words(POSITION)).toBe('1 of 1');
      s.tab.recorder.emit(pieces()[0]!);
      s.tab.recorder.emit(pieces()[1]!);
      s.tab.advance((fileSeconds + 0.1) * 1000);
      s.tab.recorder.finalPiece = pieces()[2]!;
      click(byText('button', 'Stop'));
      await waitFor(() => stage() === 'after');
      await settle();

      const [take] = await storedTakes(s);
      expect(take!.prompts).toEqual([
        expect.objectContaining({ card_id: 'c1', pickup_id: 'pu1', lines: [expect.objectContaining({ id: 'l2', text: 'The vice came with the bench, years ago.' })] }),
      ]);
      // Recording it did not close it.
      expect(words(MARK)).toContain('Recording a pickup does not mark it recorded.');
      expect(((await storedScript(s.documents, SCRIPT_ID)) as Script).pickups[0]!.status).toBe('open');

      click(byText('button', 'Mark recorded'));
      await settle();
      await waitFor(async () => ((await storedScript(s.documents, SCRIPT_ID)) as Script).pickups[0]!.status === 'recorded');
      expect(words(MARK)).toContain('Marked recorded');
      expect(document.querySelector(`${MARK} button`)).toBeNull();
    });

    it('offers nothing to mark after a take of cards, and nothing when the pickup was not reached', async () => {
      const s = await openScene({ script: withPickup() });
      await turnOn(s);
      await record(s);
      await readThrough(s);
      expect(document.querySelector(MARK)).toBeNull();
    });
  });

  describe('what stops recording from starting', () => {
    it('says why when the editor has not verified who and where, and asks nothing of the camera', async () => {
      const s = await openScene({ scope: null });
      expect(words(BLOCKED)).toContain('Recording needs a signed-in person and an open project');
      expect(byText('button', 'Turn on camera')).toBeDisabled();
      click(byText('button', 'Turn on camera'));
      await settle();
      expect(s.tab.media.calls).toHaveLength(0);
      // Without a scope there is nowhere to keep takes, so none are listed.
      expect(document.querySelector(TAKES)).toBeNull();
    });

    it('says when the script has nothing to read, and does not offer to record it', async () => {
      const empty = edited(sampleScript(), { op: 'delete-card', cardId: 'c1' }, { op: 'delete-card', cardId: 'c2' });
      const s = await openScene({ script: empty });
      expect(words(NOTHING)).toContain('There is nothing to record yet: the script has no cards.');
      await turnOn(s);
      expect(recordButton()).toBeDisabled();
    });

    it('says which cards are left out because they have no lines', async () => {
      const withEmptyCard = edited(sampleScript(), {
        op: 'insert-card',
        at: 1,
        card: { id: 'c-empty', label: '1b', title: 'Empty', lines: [], points: [], direction: null, target_seconds: null, visual: null },
      });
      await openScene({ script: withEmptyCard });
      expect(words(SETUP)).toContain('1 card has no lines, so it is left out.');
    });

    it('says in plain words how to allow the camera when permission is refused, and keeps nothing on', async () => {
      const s = await openScene();
      s.tab.media.failWith = 'NotAllowedError';
      click(byText('button', 'Turn on camera'));
      await waitFor(() => document.querySelector(TROUBLE) !== null, 'the explanation');

      expect(words(TROUBLE)).toBe('The browser blocked the camera and microphone. Allow it for this site (the icon in the address bar), then try again.');
      expect(phase(s)).toBe('idle');
      expect(find(PANEL).querySelector('video')).toBeNull();
      expect(byText('button', 'Turn on camera')).not.toBeDisabled();

      // Allowed after all: the same button works, and the explanation goes.
      s.tab.media.failWith = null;
      await turnOn(s);
      expect(document.querySelector(TROUBLE)).toBeNull();
    });

    it('names a missing, busy and refused microphone in voice only without asking for a camera', async () => {
      const s = await openScene();
      click(radio('Voice only'));
      s.tab.media.failWith = 'NotFoundError';
      click(byText('button', 'Turn on microphone'));
      await waitFor(() => document.querySelector(TROUBLE) !== null);
      expect(words(TROUBLE)).toContain('No microphone was found. Plug one in');
      s.tab.media.failWith = 'NotReadableError';
      click(byText('button', 'Turn on microphone'));
      await waitFor(() => document.querySelector(TROUBLE)?.textContent?.includes('Another app or tab is using the microphone') === true);
      expect(s.tab.media.calls.every((call) => call.video === false)).toBe(true);
    });

    it('says another tab is recording, and starts nothing here', async () => {
      const world = new World();
      const other = await openTab(world, { tab: 'A' });
      await other.engine.start({
        capture: 'camera',
        script: { id: SCRIPT_ID, version: 1 },
        prompts: [{ id: 'prompt-1', card_id: 'c1', pickup_id: null, lines: [{ id: 'l1', label: '1a', text: 'Words.' }], points: [] }],
        promptId: 'prompt-1',
      });
      other.recorder.emit(pieces()[0]!);
      const tab = await openTab(world, { tab: 'B', scope: false });
      const s = await openScene({ world, tab });
      await turnOn(s);
      click(recordButton());
      await waitFor(() => stage() === 'countdown');
      advance(3000);
      await waitFor(() => document.querySelector(TROUBLE) !== null, 'the explanation');
      expect(words(TROUBLE)).toContain('Recording is already running in another browser tab');
      expect(stage()).toBe('setup');
      expect(s.tab.recorders).toHaveLength(0);
      await other.engine.stop();
    });
  });

  describe('record again', () => {
    it('turns the same inputs back on for another take, and keeps both takes', async () => {
      const s = await openScene();
      await turnOn(s);
      await record(s);
      await readThrough(s);

      click(byText('button', 'Record again'));
      await waitFor(() => phase(s) === 'preview', 'the camera to come back');
      await settle();
      expect(stage()).toBe('setup');
      expect(recordButton()).not.toBeDisabled();
      await record(s);
      await readThrough(s);

      await waitFor(async () => (await storedTakes(s)).length === 2);
      click(byText('button', 'Done'));
      await settle();
      expect(all(`${TAKES} [data-take]`)).toHaveLength(2);
    });
  });

  describe('leaving the panel', () => {
    it('keeps a take as partial when the extension is turned off during it', async () => {
      const s = await openScene();
      await turnOn(s);
      await record(s);
      for (const part of pieces()) s.tab.recorder.emit(part);
      s.mounted.unmount();
      scene = { ...s };
      await waitFor(() => phase(s) === 'finished');
      const [take] = await storedTakes(s);
      expect(take).toMatchObject({ state: 'partial' });
      expect(take!.partial_reason).toMatch(/turned off while recording/);
      expect(s.tab.media.released).toBe(true);
    });
  });

  describe('how it reads', () => {
    it('names every control, uses only the editor’s own colours, and never sets type under 12 px, on every screen', async () => {
      const s = await openScene({ script: withPickup() });
      const check = (where: string) => {
        const root = find(PANEL);
        for (const control of root.querySelectorAll<HTMLElement>('button, select, input, video, audio, [role="meter"]')) {
          const named =
            (control.getAttribute('aria-label') ?? '') !== '' ||
            (control.closest('label')?.textContent ?? '').trim() !== '' ||
            (control.textContent ?? '').trim() !== '';
          expect(named, `${where}: a ${control.tagName.toLowerCase()} with no name`).toBe(true);
        }
        for (const element of root.querySelectorAll<HTMLElement>('[class]')) {
          const classes = element.getAttribute('class') ?? '';
          expect(classes, where).not.toMatch(/\b(?:bg|text|border|ring)-(?:red|green|blue|gray|slate|zinc|neutral|stone|amber|yellow|white|black)(?:-|\b)/);
          for (const match of classes.matchAll(/text-\[(\d+(?:\.\d+)?)(px|rem)\]/g)) {
            const px = Number(match[1]) * (match[2] === 'rem' ? 16 : 1);
            expect(px, `${where}: ${match[0]}`).toBeGreaterThanOrEqual(12);
          }
        }
      };

      check('setup');
      await turnOn(s);
      check('preview');
      click(recordButton());
      await waitFor(() => stage() === 'countdown');
      check('count');
      advance(3000);
      await waitFor(() => stage() === 'recording');
      await settle();
      check('recording');
      s.mounted.fullscreen();
      await settle();
      check('recording, full screen');
      s.tab.recorder.emit(pieces()[0]!);
      s.tab.recorder.emit(pieces()[1]!);
      s.tab.advance((fileSeconds + 0.1) * 1000);
      s.tab.recorder.finalPiece = pieces()[2]!;
      click(byText('button', 'Stop'));
      await waitFor(() => stage() === 'after');
      await settle();
      check('after');
      click(byText('button', 'Done'));
      await settle();
      check('takes');
    });

    it('tells a screen reader each state once: the count, recording, and stopped, and never the clocks', async () => {
      const s = await openScene();
      const said: string[] = [];
      await turnOn(s);
      const watch = new MutationObserver(() => said.push(words(ANNOUNCE)));
      watch.observe(find(ANNOUNCE), { childList: true, characterData: true, subtree: true });
      await record(s);
      advance(20_000);
      await readThrough(s);
      await Promise.resolve();
      watch.disconnect();
      expect(said.filter((text) => text !== '')).toEqual([
        'Recording starts after a count of three. Press Cancel to stop it.',
        'Recording.',
        'Recording stopped.',
      ]);
    });
  });

  describe('nothing is uploaded', () => {
    it('records, plays and downloads without a single request', async () => {
      const s = await openScene();
      await turnOn(s);
      await record(s);
      await readThrough(s);
      click(byText('button', 'Done'));
      await settle();
      expect(fetchSpy).not.toHaveBeenCalled();
      expect(find(FULLSCREEN_BUTTON)).not.toBeNull();
    });
  });
});
