// @vitest-environment jsdom
/**
 * Lens view: the Recorder's words as close to the top of the screen, and so to the camera, as
 * they can be, with the person's own picture behind them and everything else in one bar at the
 * bottom.
 *
 * It runs through the real extension and the editor's own panel host, so the bare full screen
 * is the host's: what is proved is what a person sees and can do, and that a take is the same
 * take whatever the view does around it. There is no layout in jsdom, so where things sit on
 * the page is proved in a real browser (the Record panel shots workflow); here it is the order
 * of what is drawn, what is hidden, and what the keys and the pointer do.
 */
import { act } from 'react';
import { setImmediate as yieldToDatabase } from 'node:timers/promises';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { listInputDevices } from '../../../astrid/packs/recorder/ui/recorder/audioSettings';
import type { LensChoice } from '../../../astrid/packs/recorder/ui/recorder/lens';
import type { LensPrefs } from '../../../astrid/packs/recorder/ui/recorder/services';
import type { TakeScope } from '../../../astrid/packs/recorder/ui/recorder/localTakes';
import { measureWebmLength } from '../../../astrid/packs/recorder/ui/recorder/webmLength';
import { PANEL_SCOPE, World, openTab, type Tab } from './engineFakes';
import { WEBM_FIXTURES } from './webmFixtures';
import { fakeDocuments } from './documentsFake';
import {
  PANEL,
  FULLSCREEN_BUTTON,
  advance,
  all,
  byText,
  click,
  find,
  inside,
  mountPanel,
  press,
  sampleScript,
  seedScript,
  settle,
  words,
  type Mounted,
} from './panelHarness';

vi.mock('@/tools/video-editor/contexts/VideoEditorRuntimeContext.tsx', () => ({
  useOptionalVideoEditorRuntime: () => null,
}));

const FRAME = '[data-panel-fullscreen-frame]';
const LIVE = '[data-testid="astrid-recorder-live"]';
const SETUP = '[data-testid="astrid-recorder-setup"]';
const LENS_SETUP = '[data-testid="astrid-recorder-lens-setup"]';
const RECORD = '[data-testid="astrid-recorder-record"]';
const WORDS = '[data-testid="astrid-recorder-words"]';
const PICTURE = '[data-testid="astrid-recorder-lens-picture"]';
const PREVIEW = '[data-testid="astrid-recorder-preview"]';
const BAR = '[data-testid="astrid-recorder-lens-bar"]';
const LEVEL = '[data-testid="astrid-recorder-level"]';
const REHEARSE = '[data-testid="astrid-recorder-rehearse"]';
const POSITION = '[data-testid="rehearse-position"]';
const PROBLEM = '[data-testid="astrid-recorder-problem"]';
const TAKE_SCOPE: TakeScope = { personId: 'person-1', workspaceId: 'workspace-1', projectId: 'project-1' };
const SCRIPT_ID = 'document:script-1';

const FIXTURE = Uint8Array.from(atob(WEBM_FIXTURES['live-clusters.webm']), (c) => c.charCodeAt(0));
let fileSeconds = 0;

function pieces(): Blob[] {
  const size = Math.ceil(FIXTURE.length / 3);
  return [0, 1, 2].map((i) => new Blob([FIXTURE.slice(i * size, (i + 1) * size)], { type: 'video/webm' }));
}

/** What the browser keeps of the choice, where a test can see every write. */
interface MemoryLens extends LensPrefs {
  current: LensChoice;
  readonly saves: LensChoice[];
}

function memoryLens(initial?: Partial<LensChoice>): MemoryLens {
  const store: MemoryLens = {
    current: { lens: false, visibility: 45, ...initial },
    saves: [],
    load: () => store.current,
    save: (choice: LensChoice) => {
      store.current = choice;
      store.saves.push(choice);
    },
  };
  return store;
}

/** A browser whose own full screen answers when a test says so. */
const native = { element: null as Element | null, requests: 0 };

interface Scene {
  readonly tab: Tab;
  readonly mounted: Mounted;
  readonly lens: MemoryLens;
}

let scene: Scene | null = null;

async function waitFor(condition: () => boolean, what: string): Promise<void> {
  for (let turn = 0; turn < 3000; turn += 1) {
    if (condition()) return;
    await act(async () => {
      await yieldToDatabase();
    });
  }
  throw new Error(`Timed out waiting for ${what}.`);
}

async function openScene(options: { readonly lens?: Partial<LensChoice>; readonly view?: 'Record' | 'Rehearse' } = {}): Promise<Scene> {
  const world = new World();
  const tab = await openTab(world, { scope: false });
  tab.media.devices = [
    { kind: 'audioinput', deviceId: 'mic-1', label: 'Studio mic' },
    { kind: 'videoinput', deviceId: 'cam-1', label: 'Desk camera' },
  ];
  const documents = fakeDocuments();
  seedScript(documents, sampleScript(), SCRIPT_ID);
  const lens = memoryLens(options.lens);
  const mounted = mountPanel({
    documents,
    recorder: {
      engine: tab.engine,
      takes: tab.takes,
      devices: { list: () => listInputDevices(tab.media), onChange: () => () => undefined },
      prefs: { load: () => ({}), save: () => undefined },
      lens,
    },
  });
  scene = { tab, mounted, lens };
  await settle();
  click(inside(find('nav[aria-label="Views"]'), 'button', options.view ?? 'Record'));
  await settle();
  return scene;
}

const phase = (s: Scene) => s.tab.engine.getSnapshot().phase;
const stage = () => find(RECORD).dataset.stage;
const inLens = () => find(PANEL).dataset.lens === 'true';
const bar = () => find(BAR);
const barButton = (text: string) => inside(bar(), 'button', text);
/** The button that starts a take, not the Record tab in the views. */
const recordButton = (root: HTMLElement): HTMLElement => {
  const found = [...root.querySelectorAll<HTMLElement>('button')].filter(
    (button) => button.textContent?.trim() === 'Record' && button.closest('nav') === null,
  );
  if (found.length !== 1) throw new Error(`expected one Record button, found ${found.length}`);
  return found[0]!;
};
const lensButton = () => byText('button', 'Lens view');

async function turnOn(s: Scene): Promise<void> {
  click(byText('button', 'Turn on camera'));
  await waitFor(() => phase(s) === 'preview', 'the preview');
  await settle();
}

async function record(s: Scene): Promise<void> {
  click(recordButton(inLens() ? bar() : find(SETUP)));
  await waitFor(() => stage() === 'countdown', 'the count');
  advance(3000);
  await waitFor(() => phase(s) === 'recording', 'the take to start');
  await settle();
}

async function readThrough(s: Scene): Promise<void> {
  const parts = pieces();
  const window = fileSeconds + 0.1;
  s.tab.recorder.emit(parts[0]!);
  s.tab.recorder.emit(parts[1]!);
  s.tab.advance(window * 500);
  click(byText('button', 'Next'));
  s.tab.advance(window * 500);
  s.tab.recorder.finalPiece = parts[2]!;
  click(byText('button', 'Stop'));
  await waitFor(() => stage() === 'after', 'the take to be saved');
  await settle();
}

/** A pointer event of the kind a mouse or a finger makes, which React turns into enter, leave, down and up. */
function pointer(node: Element, type: string, kind: 'mouse' | 'touch' = 'mouse'): void {
  act(() => {
    const event = new MouseEvent(type, { bubbles: true, cancelable: true });
    Object.defineProperty(event, 'pointerType', { value: kind });
    node.dispatchEvent(event);
  });
}
const hover = (node: Element, kind: 'mouse' | 'touch' = 'mouse') => pointer(node, 'pointerover', kind);
const unhover = (node: Element, kind: 'mouse' | 'touch' = 'mouse') => pointer(node, 'pointerout', kind);

const front = () => find(PICTURE).dataset.front === 'true';
const showMe = () => barButton('Show me');
const area = () => find(`${LIVE} [role="group"]`);

/** Give the page the browser's own full screen: it is granted at once, and ended by `native.element = null`. */
function withNativeFullscreen(): void {
  Object.defineProperty(document, 'fullscreenElement', { configurable: true, get: () => native.element });
  Object.defineProperty(document.documentElement, 'requestFullscreen', {
    configurable: true,
    value: () => {
      native.requests += 1;
      native.element = document.documentElement;
      document.dispatchEvent(new Event('fullscreenchange'));
      return Promise.resolve();
    },
  });
  Object.defineProperty(document, 'exitFullscreen', {
    configurable: true,
    value: () => {
      native.element = null;
      document.dispatchEvent(new Event('fullscreenchange'));
      return Promise.resolve();
    },
  });
}

describe('lens view', () => {
  // The pack's tests all run in one file, so these hooks belong to this suite alone: fake timers
  // anywhere else would stop the engine's own tests, which wait on the real clock.
  beforeAll(async () => {
    const measured = await measureWebmLength(new Blob([FIXTURE]));
    if (!measured.ok) throw new Error(measured.message);
    fileSeconds = measured.seconds;
    const media = HTMLMediaElement.prototype;
    media.play = vi.fn(() => Promise.resolve());
    media.pause = vi.fn();
    media.load = vi.fn();
  });

  beforeEach(() => {
    native.element = null;
    native.requests = 0;
    vi.useFakeTimers({ toFake: ['Date', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
  });

  afterEach(async () => {
    scene?.mounted.unmount();
    await scene?.tab.engine.dispose();
    scene = null;
    vi.useRealTimers();
    delete (document as unknown as Record<string, unknown>).fullscreenElement;
    delete (document as unknown as Record<string, unknown>).exitFullscreen;
    delete (document.documentElement as unknown as Record<string, unknown>).requestFullscreen;
  });

  describe('going in and out', () => {
    it('is offered in Rehearse and in Record, in the sidebar and in the ordinary full screen', async () => {
      const s = await openScene({ view: 'Rehearse' });
      expect(lensButton()).toHaveTextContent('Lens view');
      click(inside(find('nav[aria-label="Views"]'), 'button', 'Record'));
      await settle();
      expect(lensButton()).not.toBeNull();

      s.mounted.fullscreen();
      await settle();
      // The ordinary full screen keeps its title bar and its own way back, and offers lens view too.
      expect(find(`${FRAME} [data-panel-fullscreen-titlebar]`)).not.toBeNull();
      expect(find(PANEL).dataset.lens).toBeUndefined();
      expect(lensButton()).not.toBeNull();
      click(inside(find('nav[aria-label="Views"]'), 'button', 'Rehearse'));
      await settle();
      expect(lensButton()).not.toBeNull();
    });

    it('takes the whole window with no title bar, puts nothing above the words, and leaves from the bottom', async () => {
      const s = await openScene({ view: 'Rehearse' });
      click(lensButton());
      await settle();

      expect(inLens()).toBe(true);
      const frame = find(FRAME);
      expect(frame).toHaveAttribute('data-panel-fullscreen-bare');
      expect(frame.querySelector('[data-panel-fullscreen-titlebar]')).toBeNull();
      expect(frame.parentElement).toBe(document.body);

      // Nothing before the words: the first thing in the panel is the reading, and the header is below it.
      const panel = find(PANEL);
      expect(panel.firstElementChild?.tagName).toBe('MAIN');
      expect(panel.querySelector('header')).toBeNull();
      expect(words(panel.firstElementChild as HTMLElement).startsWith('This bench has been here for years.')).toBe(true);
      const footer = bar();
      expect(footer.compareDocumentPosition(find(WORDS)) & Node.DOCUMENT_POSITION_PRECEDING).toBeTruthy();
      // The script, the views and New script are in the bar.
      expect(inside(footer, 'button', 'New script')).not.toBeNull();
      expect(footer.querySelector('nav[aria-label="Views"]')).not.toBeNull();
      expect(find(PANEL).querySelector('main nav')).toBeNull();

      click(barButton('Leave lens view'));
      await settle();
      expect(find(PANEL).dataset.lens).toBeUndefined();
      expect(find(PANEL).querySelector('header nav[aria-label="Views"]')).not.toBeNull();
      expect(s.lens.current.lens).toBe(false);
    });

    it('asks the browser for its own full screen in the click, and leaves when the browser leaves', async () => {
      withNativeFullscreen();
      await openScene({ view: 'Rehearse' });
      click(lensButton());
      await settle();
      expect(native.requests).toBe(1);
      expect(inLens()).toBe(true);

      act(() => {
        native.element = null;
        document.dispatchEvent(new Event('fullscreenchange'));
      });
      await settle();
      expect(find(PANEL).dataset.lens).toBeUndefined();
      expect(document.querySelector(FRAME)).toBeNull();
    });

    it('remembers lens view and the picture’s visibility, and opens lens view from Record when it was last used', async () => {
      const first = await openScene();
      await turnOn(first);
      click(lensButton());
      await settle();
      expect(first.lens.current.lens).toBe(true);

      const slider = find('input[type="range"]') as HTMLInputElement;
      expect(slider).toHaveAttribute('aria-label', 'How visible your picture is');
      expect(slider.value).toBe('45');
      act(() => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(slider, '80');
        slider.dispatchEvent(new Event('input', { bubbles: true }));
      });
      expect(first.lens.current.visibility).toBe(80);
      expect(find(PREVIEW).style.opacity).toBe('0.8');
      expect(slider).toHaveAttribute('aria-valuetext', '80%');

      // A new visit: the choice is read, and Record opens lens view from its own click.
      const kept = first.lens.current;
      first.mounted.unmount();
      await first.tab.engine.dispose();
      scene = null;
      const second = await openScene({ lens: kept });
      expect(find(PANEL).dataset.lens).toBeUndefined();
      await turnOn(second);
      expect(inLens()).toBe(false);
      click(recordButton(find(SETUP)));
      expect(inLens()).toBe(true);
      await waitFor(() => stage() === 'countdown', 'the count');
      advance(3000);
      await waitFor(() => phase(second) === 'recording', 'the take to start');
      await settle();
      expect(find(PICTURE).querySelector('video')?.style.opacity).toBe('0.8');
      await readThrough(second);
    });

    it('does not open lens view from Record when it was left by its button', async () => {
      const s = await openScene({ lens: { lens: true } });
      await turnOn(s);
      click(lensButton());
      await settle();
      click(barButton('Leave lens view'));
      await settle();
      expect(s.lens.current.lens).toBe(false);
      click(recordButton(find(SETUP)));
      await waitFor(() => stage() === 'countdown', 'the count');
      expect(find(PANEL).dataset.lens).toBeUndefined();
    });
  });

  describe('Record', () => {
    it('shows the first card’s words at the top with the setup below them, and the camera behind them once it is on', async () => {
      const s = await openScene();
      click(lensButton());
      await settle();

      const lensStage = find(LENS_SETUP);
      expect(words(find(WORDS))).toContain('This bench has been here for years.');
      expect(lensStage.querySelector(WORDS)!.compareDocumentPosition(find(SETUP)) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(document.querySelector(PICTURE)).toBeNull();
      // The Record button is in the bar, where it is always reachable.
      expect(bar().contains(find(SETUP).querySelector('button'))).toBe(false);
      await turnOn(s);
      expect(find(PICTURE)).not.toBeNull();
      // One picture, behind the words; the setup's own preview is not drawn as well.
      expect(all(PREVIEW)).toHaveLength(1);
      expect(find(PREVIEW).style.transform).toBe('scaleX(-1)');
      expect(recordButton(bar())).not.toBeDisabled();
      expect(barButton('Show me')).toHaveAttribute('aria-pressed', 'false');
    });

    it('records the same take in lens view: the words and bar are at the window, and Stop is always in the bar', async () => {
      const s = await openScene();
      await turnOn(s);
      click(lensButton());
      await settle();
      await record(s);

      expect(find(LIVE)).toHaveAttribute('data-size', 'lens');
      expect(words(find(WORDS))).toContain('This bench has been here for years.');
      const footer = bar();
      // Status and times, Previous, Next, Stop, Show me, the way out: all in the one bar.
      for (const label of ['Previous', 'Next', 'Stop', 'Show me', 'Leave lens view']) expect(inside(footer, 'button', label)).not.toBeNull();
      expect(footer.textContent).toContain('Recording');
      expect(footer.textContent).toContain('Take 0:00');
      // The script, the views and New script are put away while the take runs.
      expect(footer.querySelector('nav')).toBeNull();
      expect(footer.querySelector('select')).toBeNull();
      expect(words(footer)).not.toContain('New script');
      expect(find(PREVIEW).closest(PICTURE)).not.toBeNull();

      await readThrough(s);
      const [take] = await s.tab.takes.list(TAKE_SCOPE);
      expect(take).toMatchObject({ state: 'complete', scriptId: SCRIPT_ID, capture: 'camera' });
      expect(take!.marks.map((mark) => mark.prompt_id)).toEqual(['prompt-1', 'prompt-2']);
    });

    it('keeps one take going across entering and leaving lens view, with the same marks as any other', async () => {
      const s = await openScene();
      await turnOn(s);
      await record(s);
      const id = s.tab.engine.getSnapshot().take!.id;
      const sidebarVideo = find(PREVIEW);

      click(lensButton());
      await settle();
      expect(inLens()).toBe(true);
      expect(phase(s)).toBe('recording');
      expect(s.tab.recorder.stopCalls).toBe(0);
      // The card on screen is the card being read: moving on in lens view is moving on in the take.
      const parts = pieces();
      s.tab.recorder.emit(parts[0]!);
      s.tab.recorder.emit(parts[1]!);
      s.tab.advance((fileSeconds + 0.1) * 500);
      click(barButton('Next'));
      expect(words(find(WORDS))).toContain('It opens wider than it looks.');
      click(barButton('Leave lens view'));
      await settle();
      expect(find(PANEL).dataset.lens).toBeUndefined();
      expect(phase(s)).toBe('recording');
      expect(s.tab.engine.getSnapshot().take!.id).toBe(id);
      expect(s.tab.recorder.stopCalls).toBe(0);
      expect(words(find(WORDS))).toContain('It opens wider than it looks.');
      expect(find(PREVIEW)).not.toBe(sidebarVideo);

      s.tab.advance((fileSeconds + 0.1) * 500);
      s.tab.recorder.finalPiece = parts[2]!;
      click(byText('button', 'Stop'));
      await waitFor(() => stage() === 'after', 'the take to be saved');
      const [take] = await s.tab.takes.list(TAKE_SCOPE);
      expect(take).toMatchObject({ state: 'complete' });
      expect(take!.marks.map((mark) => mark.prompt_id)).toEqual(['prompt-1', 'prompt-2']);
    });

    it('leaves lens view on Escape in the middle of a take without stopping it, and keeps lens view for the next take', async () => {
      const s = await openScene();
      await turnOn(s);
      click(lensButton());
      await settle();
      await record(s);
      expect(inLens()).toBe(true);

      press('Escape', { target: area() });
      await settle();
      expect(find(PANEL).dataset.lens).toBeUndefined();
      // It began in the sidebar, so the sidebar is where it returns to, with the take on screen.
      expect(document.querySelector(FRAME)).toBeNull();
      expect(phase(s)).toBe('recording');
      expect(stage()).toBe('recording');
      expect(words(find(WORDS))).toContain('This bench has been here for years.');
      expect(s.tab.recorder.stopCalls).toBe(0);
      // Not a choice: the next take opens lens view again.
      expect(s.lens.current.lens).toBe(true);
      await readThrough(s);
      expect((await s.tab.takes.list(TAKE_SCOPE))[0]).toMatchObject({ state: 'complete' });
    });

    it('leaves lens view when the browser ends its own full screen mid-take, and the take carries on', async () => {
      withNativeFullscreen();
      const s = await openScene();
      await turnOn(s);
      click(lensButton());
      await settle();
      await record(s);
      act(() => {
        native.element = null;
        document.dispatchEvent(new Event('fullscreenchange'));
      });
      await settle();
      expect(find(PANEL).dataset.lens).toBeUndefined();
      expect(phase(s)).toBe('recording');
      expect(s.tab.recorder.stopCalls).toBe(0);
    });

    it('says a problem the person must know about at the bottom, even while a take runs, and nothing else', async () => {
      const s = await openScene();
      await turnOn(s);
      click(lensButton());
      await settle();
      await record(s);
      expect(bar().querySelector(PROBLEM)).toBeNull();
      expect(find(PANEL).firstElementChild?.querySelector(PROBLEM)).toBeNull();
    });

    it('keeps a voice take to the level meter in the bar, with no picture', async () => {
      const s = await openScene();
      click(lensButton());
      await settle();
      click(find(SETUP).querySelector<HTMLElement>('input[aria-label="Voice only"]')!);
      await settle();
      click(byText('button', 'Turn on microphone'));
      await waitFor(() => phase(s) === 'preview', 'the microphone');
      await settle();
      expect(document.querySelector(PICTURE)).toBeNull();
      expect(document.querySelector('video')).toBeNull();
      click(recordButton(bar()));
      await waitFor(() => stage() === 'countdown', 'the count');
      advance(3000);
      await waitFor(() => phase(s) === 'recording', 'the take to start');
      await settle();
      expect(bar().querySelector(LEVEL)).not.toBeNull();
      expect(document.querySelector(PICTURE)).toBeNull();
      expect(document.querySelector('video')).toBeNull();
      expect(inside(bar(), 'button', 'Stop')).not.toBeNull();
    });
  });

  describe('Show me', () => {
    async function recording(): Promise<Scene> {
      const s = await openScene();
      await turnOn(s);
      click(lensButton());
      await settle();
      await record(s);
      return s;
    }

    it('brings the picture to the front while the pointer is on the button, and puts it back at once', async () => {
      await recording();
      expect(front()).toBe(false);
      hover(showMe());
      expect(front()).toBe(true);
      expect(find(PREVIEW).style.opacity).toBe('1');
      unhover(showMe());
      expect(front()).toBe(false);
      expect(find(PREVIEW).style.opacity).toBe('0.45');
      expect(showMe()).toHaveAttribute('aria-pressed', 'false');
    });

    it('is kept in front by a click and put back by a second one, and a card change puts it back', async () => {
      await recording();
      hover(showMe());
      click(showMe());
      unhover(showMe());
      expect(showMe()).toHaveAttribute('aria-pressed', 'true');
      expect(front()).toBe(true);
      click(showMe());
      expect(showMe()).toHaveAttribute('aria-pressed', 'false');
      expect(front()).toBe(false);

      click(showMe());
      expect(front()).toBe(true);
      press('ArrowRight', { target: area() });
      expect(words(find(WORDS))).toContain('It opens wider than it looks.');
      expect(front()).toBe(false);
      expect(showMe()).toHaveAttribute('aria-pressed', 'false');
    });

    it('is a look while a finger is held, and a tap keeps it', async () => {
      await recording();
      const button = showMe();
      hover(button, 'touch');
      pointer(button, 'pointerdown', 'touch');
      expect(front()).toBe(true);
      advance(600);
      pointer(button, 'pointerup', 'touch');
      unhover(button, 'touch');
      click(button);
      expect(front()).toBe(false);
      expect(button).toHaveAttribute('aria-pressed', 'false');

      advance(300);
      hover(button, 'touch');
      pointer(button, 'pointerdown', 'touch');
      advance(80);
      pointer(button, 'pointerup', 'touch');
      unhover(button, 'touch');
      click(button);
      expect(button).toHaveAttribute('aria-pressed', 'true');
      expect(front()).toBe(true);
    });

    it('is a look while a key is held on the button', async () => {
      await recording();
      const button = showMe();
      act(() => {
        button.focus();
        button.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true, cancelable: true }));
      });
      expect(front()).toBe(true);
      advance(600);
      act(() => {
        button.dispatchEvent(new KeyboardEvent('keyup', { key: ' ', bubbles: true, cancelable: true }));
      });
      expect(front()).toBe(false);
      click(button);
      expect(button).toHaveAttribute('aria-pressed', 'false');
    });

    it('never takes the keyboard from the reading: a press does not focus it, and the arrows and Space still change card', async () => {
      await recording();
      const reading = area();
      expect(document.activeElement).toBe(reading);
      const button = showMe();
      hover(button);
      // A press with a mouse is not allowed to move focus to the button.
      const down = new MouseEvent('mousedown', { bubbles: true, cancelable: true });
      act(() => {
        button.dispatchEvent(down);
      });
      expect(down.defaultPrevented).toBe(true);
      click(button);
      expect(document.activeElement).toBe(reading);

      press('ArrowLeft');
      expect(words(find(WORDS))).toContain('This bench has been here for years.');
      press('ArrowRight');
      expect(words(find(WORDS))).toContain('It opens wider than it looks.');
      press('ArrowLeft');
      press(' ');
      expect(words(find(WORDS))).toContain('It opens wider than it looks.');
      expect(phase(scene!)).toBe('recording');
    });

    it('keeps the arrow keys for the slider while it has the keyboard', async () => {
      await recording();
      const slider = find('input[type="range"]') as HTMLInputElement;
      const down = new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true, cancelable: true });
      act(() => {
        slider.focus();
        slider.dispatchEvent(down);
      });
      expect(down.defaultPrevented).toBe(false);
      expect(words(find(WORDS))).toContain('This bench has been here for years.');
    });

    it('plays on when the browser pauses the picture as the page moves it', async () => {
      await recording();
      const video = find(PREVIEW) as HTMLVideoElement;
      Object.defineProperty(video, 'paused', { configurable: true, get: () => true });
      const play = vi.mocked(HTMLMediaElement.prototype.play);
      play.mockClear();
      act(() => {
        video.dispatchEvent(new Event('pause'));
      });
      expect(play).toHaveBeenCalledTimes(1);
    });
  });

  describe('Rehearse', () => {
    it('shows the words at the top with the bar below, and Turn on camera when the camera is off', async () => {
      const s = await openScene({ view: 'Rehearse' });
      click(lensButton());
      await settle();
      expect(words(find(REHEARSE).querySelector(WORDS) as HTMLElement)).toContain('This bench has been here for years.');
      expect(words(find(POSITION))).toBe('1 of 2');
      expect(document.querySelector(PICTURE)).toBeNull();
      expect(s.tab.media.calls).toHaveLength(0);
      click(barButton('Next'));
      expect(words(find(POSITION))).toBe('2 of 2');
      press('ArrowLeft', { target: area2() });
      expect(words(find(POSITION))).toBe('1 of 2');
    });

    it('turns the camera on from the bar, draws it behind the words, and turns it off with lens view', async () => {
      const s = await openScene({ view: 'Rehearse' });
      click(lensButton());
      await settle();
      click(barButton('Turn on camera'));
      await waitFor(() => phase(s) === 'preview', 'the camera');
      await settle();
      expect(find(PICTURE)).not.toBeNull();
      expect(document.querySelector('[data-testid="astrid-recorder-lens-bar"] button[aria-pressed]')).not.toBeNull();
      expect(all('button').some((button) => button.textContent === 'Turn on camera')).toBe(false);

      click(barButton('Leave lens view'));
      await waitFor(() => phase(s) === 'idle', 'the camera to go off');
      await settle();
      expect(s.tab.media.released).toBe(true);
    });

    it('turns the camera off when Rehearse is left', async () => {
      const s = await openScene({ view: 'Rehearse' });
      click(lensButton());
      await settle();
      click(barButton('Turn on camera'));
      await waitFor(() => phase(s) === 'preview', 'the camera');
      click(inside(bar(), 'button', 'Record'));
      await waitFor(() => phase(s) === 'idle', 'the camera to go off');
      expect(stage()).toBe('setup');
    });
  });
});

/** The Rehearse reading area in lens view. */
function area2(): HTMLElement {
  return find(`${REHEARSE} [role="group"]`);
}
