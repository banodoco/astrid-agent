// @vitest-environment jsdom
// The real WorldExplorerPanel over the real SceneSurface and SceneFrameHost. Only the iframe's postMessage
// transport is faked: every `render` message gets at most one `frame` acknowledgement, sent by the test.
import { createElement } from 'react';
import { act, cleanup, fireEvent, render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { WorldExplorerPanel } from '../../../astrid/packs/rendering/ui/threejs-live-editor/explorer/WorldExplorerPanel';
import { fakeDocuments } from './world_explorer_documents';
import { ingestPreparedPackage, parsePreparedScenePackage } from '../../../astrid/packs/rendering/ui/threejs-live-editor/authoring';
import { SAMPLE_WORLD } from '../../../astrid/packs/rendering/ui/threejs-live-editor/explorer/worlds/sample';
import { LIVE_SCENE_CLIP_TYPE_ID } from '../../../astrid/packs/rendering/ui/threejs-live-editor/identity';

// The hidden still renderer draws through its own SceneSurface and iframes; keep it out of the viewer's transport.
vi.mock('../../../astrid/packs/rendering/ui/threejs-live-editor/shotStillRenderer', () => ({ ShotStillRenderer: () => null }));

// Deterministic animation frames: requestAnimationFrame queues, performance.now is a fake clock.
let pending = new Map<number, FrameRequestCallback>();
let nextFrame = 1;
let nowMs = 1000;

/** Runs `count` animation frames, each 16ms after the last, flushing React updates after each. */
function advance(count: number) {
  for (let i = 0; i < count; i += 1) {
    nowMs += 16;
    const due = [...pending.values()];
    pending.clear();
    act(() => {
      for (const callback of due) callback(nowMs);
    });
  }
}

beforeEach(() => {
  pending = new Map();
  nextFrame = 1;
  nowMs = 1000;
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
    const id = nextFrame++;
    pending.set(id, callback);
    return id;
  });
  vi.stubGlobal('cancelAnimationFrame', (id: number) => { pending.delete(id); });
  vi.spyOn(performance, 'now').mockImplementation(() => nowMs);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

async function sha256(bytes: Uint8Array): Promise<string> {
  const hash = await globalThis.crypto.subtle.digest('SHA-256', bytes as unknown as BufferSource);
  return `sha256:${Array.from(new Uint8Array(hash), (byte) => byte.toString(16).padStart(2, '0')).join('')}`;
}

function makeStorage() {
  const objects = new Map<string, Uint8Array>();
  return {
    async ingest(input: Uint8Array, mediaType: string, filename?: string) {
      const bytes = new Uint8Array(input);
      const digest = await sha256(bytes);
      objects.set(digest, bytes);
      return { object_id: digest, digest, media_type: mediaType, size: bytes.byteLength, filename };
    },
    async read(objectId: string) {
      const value = objects.get(objectId);
      if (!value) throw new Error(`unknown object ${objectId}`);
      return new Uint8Array(value);
    },
  };
}

function makeSettings() {
  const store = new Map<string, unknown>();
  return {
    get: (key: string) => store.get(key),
    set: (key: string, value: unknown) => { store.set(key, value); },
    delete: (key: string) => store.delete(key),
    keys: () => [...store.keys()],
    subscribe: () => ({ dispose() {} }),
  };
}

/** The sample package as a real live scene envelope: the same self-contained source a timeline clip carries. */
const parsed = await parsePreparedScenePackage(new TextEncoder().encode(SAMPLE_WORLD.packageJson));
const SAMPLE = await ingestPreparedPackage(makeStorage(), parsed);
const DURATION = parsed.manifest.duration;

function makeContext() {
  const snapshot = {
    projectId: 'p1',
    timelineId: 't1',
    baseVersion: 1,
    tracks: [{ id: 'V1', kind: 'visual', label: 'V1', muted: false }],
    clips: [{
      id: 'c1', track: 'V1', at: 2, duration: 3, clipType: LIVE_SCENE_CLIP_TYPE_ID,
      sourceOffset: 1, sourceEnd: 4, rate: 1, managed: false, app: { liveScene: SAMPLE.liveScene },
    }],
    outputMetadata: { resolution: '1280x720' },
  };
  const ctx = {
    creative: {
      documents: fakeDocuments({ projectId: 'p1' }),
      reader: { snapshot: () => snapshot, subscribe: () => () => {} },
      timeline: { validate: vi.fn(() => ({ valid: true, diagnostics: [] })), apply: vi.fn(), flush: vi.fn() },
      projectObjects: makeStorage(),
    },
    services: { settings: makeSettings(), diagnostics: { report: vi.fn() } },
    chrome: { toast: vi.fn() },
  };
  const video = {
    view: {
      getSnapshot: () => ({ playhead: { time: 4 }, selection: { selectedClipIds: new Set<string>() } }),
      subscribe: () => ({ dispose() {} }),
    },
    seek: vi.fn(),
  };
  return { ctx: ctx as never, video };
}

type Sent = Record<string, unknown> & { kind: string; requestId?: number; sourceTime?: number; worldTime?: number; view?: unknown };

/** The fake child window of each iframe, and the scene's side of the protocol. */
function transport() {
  const children = new Map<HTMLIFrameElement, { postMessage: ReturnType<typeof vi.fn> }>();
  vi.spyOn(HTMLIFrameElement.prototype, 'contentWindow', 'get').mockImplementation(function (this: HTMLIFrameElement) {
    if (!children.has(this)) children.set(this, { postMessage: vi.fn() });
    return children.get(this)! as unknown as Window;
  });
  const acked = new Set<number>();
  const messages = (iframe: HTMLIFrameElement): Sent[] => children.get(iframe)?.postMessage.mock.calls.map(([message]) => message as Sent) ?? [];
  const post = (iframe: HTMLIFrameElement, data: Record<string, unknown>) => act(() => {
    const identity = messages(iframe)[0];
    window.dispatchEvent(new MessageEvent('message', {
      source: children.get(iframe)! as unknown as Window,
      data: { protocol: identity.protocol, instance: identity.instance, revision: identity.revision, ...data },
    }));
  });
  return {
    messages,
    renders: (iframe: HTMLIFrameElement) => messages(iframe).filter((message) => message.kind === 'render'),
    /** The one iframe the scene runs in, once the host has sent its initialize hello. */
    async iframe(container: HTMLElement) {
      let found!: HTMLIFrameElement;
      await waitFor(() => {
        found = container.querySelector<HTMLIFrameElement>('iframe[data-scene-instance]')!;
        expect(found).not.toBeNull();
        expect(messages(found).some((message) => message.kind === 'initialize')).toBe(true);
      });
      return found;
    },
    initialize: (iframe: HTMLIFrameElement, explore?: unknown) => post(iframe, { kind: 'initialized', ...(explore ? { explore } : {}) }),
    /** Acknowledges the newest render the scene was sent, once. Returns false when none is unacknowledged. */
    ack(iframe: HTMLIFrameElement) {
      const last = messages(iframe).filter((message) => message.kind === 'render').at(-1);
      if (!last || acked.has(last.requestId!)) return false;
      acked.add(last.requestId!);
      post(iframe, { kind: 'frame', requestId: last.requestId, sourceTime: last.sourceTime });
      return true;
    },
  };
}

const EXPLORE = { start: { position: [1, 1.5, 2], target: [1, 1.5, -8] }, speed: 2 };

function mount(context: ReturnType<typeof makeContext>) {
  return render(createElement(WorldExplorerPanel, {
    context: context.ctx, instanceId: 'explorer:worlds', visible: true, video: context.video,
  } as never));
}

const viewerOf = (view: ReturnType<typeof mount>) => view.getByRole('application', { name: 'World viewer' });
const surfaceOf = (view: ReturnType<typeof mount>) => view.container.querySelector('[data-testid="astrid-live-scene-entry"]')!;

/** Seeks the Shots travel slider with keys: Shift+→ moves five seconds, → one. */
function travel(view: ReturnType<typeof mount>, presses: Array<'ArrowRight' | 'Shift+ArrowRight'>) {
  const slider = view.getByRole('slider', { name: 'Travel position' });
  for (const press of presses) {
    fireEvent.keyDown(slider, { key: 'ArrowRight', shiftKey: press.startsWith('Shift') });
  }
}

describe('World Explorer mode transitions over the real SceneSurface', () => {
  it('opens a journey-only world by default and keeps answering seeks after its single acknowledgement', async () => {
    const t = transport();
    const view = mount(makeContext());
    const iframe = await t.iframe(view.container);
    t.initialize(iframe);

    // The panel opens in Explore, but there is nothing to explore: exactly the first journey frame is sent.
    await waitFor(() => expect(t.renders(iframe)).toHaveLength(1));
    expect(t.renders(iframe)[0]).toMatchObject({ sourceTime: 0 });
    expect(t.renders(iframe)[0]).not.toHaveProperty('view');
    expect(t.renders(iframe)[0]).not.toHaveProperty('worldTime');

    // The scene acknowledges that frame once. It already holds the Shots frame at 0, so nothing is re-sent.
    expect(t.ack(iframe)).toBe(true);
    advance(6);
    expect(viewerOf(view)).toHaveAttribute('data-mode', 'shots');
    expect(surfaceOf(view)).toHaveAttribute('data-source-time', '0.000');
    expect(t.renders(iframe)).toHaveLength(1);

    // Seek to 25s: the first seek is sent at once, later ones wait for the acknowledgement, then the newest goes.
    travel(view, Array(5).fill('Shift+ArrowRight'));
    advance(2);
    expect(t.renders(iframe).map((message) => message.sourceTime)).toEqual([0, 5]);
    expect(t.ack(iframe)).toBe(true);
    advance(2);
    expect(t.renders(iframe).map((message) => message.sourceTime)).toEqual([0, 5, 25]);
    expect(t.ack(iframe)).toBe(true);
    advance(2);
    expect(surfaceOf(view)).toHaveAttribute('data-source-time', '25.000');

    // And on to 67s: 30s goes out first, the scene answers it, and the newest seek goes next.
    travel(view, [...Array(8).fill('Shift+ArrowRight'), 'ArrowRight', 'ArrowRight']);
    advance(2);
    expect(t.renders(iframe).at(-1)).toMatchObject({ sourceTime: 30 });
    expect(t.ack(iframe)).toBe(true);
    advance(2);
    expect(t.renders(iframe).at(-1)).toMatchObject({ sourceTime: 67 });
    expect(t.ack(iframe)).toBe(true);
    advance(2);
    expect(surfaceOf(view)).toHaveAttribute('data-source-time', '67.000');
    expect(t.ack(iframe)).toBe(false);
    expect(DURATION).toBeGreaterThan(67);
  });

  it('switches Explore, Shots and Explore again, with the switch landing on an unacknowledged frame, without wedging', async () => {
    const t = transport();
    const view = mount(makeContext());
    const iframe = await t.iframe(view.container);
    t.initialize(iframe, EXPLORE);
    await waitFor(() => expect(t.renders(iframe)).toHaveLength(1));
    expect(t.ack(iframe)).toBe(true);

    // Declared exploring: the next frame carries the free view and world time.
    advance(2);
    let last = t.renders(iframe).at(-1)!;
    expect(last.view).toBeDefined();
    expect(last.worldTime).toBe(last.sourceTime);
    const explored = t.renders(iframe).length;

    // Switch to Shots while that view frame is still unacknowledged: no extra frame is queued ahead of the scene.
    fireEvent.click(view.getByRole('button', { name: 'Shots' }));
    advance(4);
    expect(t.renders(iframe)).toHaveLength(explored);
    expect(t.ack(iframe)).toBe(true);
    advance(2);
    last = t.renders(iframe).at(-1)!;
    expect(t.renders(iframe)).toHaveLength(explored + 1);
    expect(last).toMatchObject({ sourceTime: 0 });
    expect(last).not.toHaveProperty('view');
    expect(last).not.toHaveProperty('worldTime');
    expect(t.ack(iframe)).toBe(true);
    advance(2);
    expect(surfaceOf(view)).toHaveAttribute('data-source-time', '0.000');

    // Seeking in Shots still gets through.
    travel(view, ['Shift+ArrowRight']);
    advance(2);
    expect(t.renders(iframe).at(-1)).toMatchObject({ sourceTime: 5 });
    expect(t.ack(iframe)).toBe(true);
    advance(2);

    // Back to Explore: the free view returns and is answered.
    fireEvent.click(view.getByRole('button', { name: 'Explore' }));
    advance(2);
    last = t.renders(iframe).at(-1)!;
    expect(last.view).toBeDefined();
    expect(last.worldTime).toBe(last.sourceTime);
    expect(t.ack(iframe)).toBe(true);
    advance(2);
    expect(surfaceOf(view)).toHaveAttribute('data-source-time', last.sourceTime!.toFixed(3));
    advance(4);
    expect(t.renders(iframe).length).toBeGreaterThan(explored + 2);
  });
});
