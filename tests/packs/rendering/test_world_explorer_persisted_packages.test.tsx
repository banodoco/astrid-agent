// @vitest-environment jsdom
// A package Runtime already admitted must open in World Explorer whatever shape Runtime allows: the persisted reader and the
// SceneSurface validator are Runtime's gate, not the stricter one new packages are authored through. The real panel, surface and
// frame host run on a timeline that holds no world; only the iframe's postMessage transport is faked.
import { createElement } from 'react';
import { act, cleanup, render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { WorldExplorerPanel } from '../../../astrid/packs/rendering/ui/threejs-live-editor/explorer/WorldExplorerPanel';
import { loadLiveSceneSource, parsePreparedScenePackage } from '../../../astrid/packs/rendering/ui/threejs-live-editor/authoring';
import { validateScenePackage } from '../../../astrid/packs/rendering/ui/threejs-live-editor/runtime';
import { fakeDocuments } from './world_explorer_documents';

vi.mock('../../../astrid/packs/rendering/ui/threejs-live-editor/shotStillRenderer', () => ({ ShotStillRenderer: () => null }));

let pending = new Map<number, FrameRequestCallback>();
let nextFrame = 1;
let nowMs = 1000;

function advance(count: number) {
  for (let i = 0; i < count; i += 1) {
    nowMs += 16;
    const due = [...pending.values()];
    pending.clear();
    act(() => { for (const callback of due) callback(nowMs); });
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

const encode = (text: string) => new TextEncoder().encode(text);
const BODY = '<!doctype html><html><body><script>window.astridScene={initialize(){},render(){}}</script></body></html>';
const BOM = [0xef, 0xbb, 0xbf];

type Variant = { entry: string; entryFields?: Record<string, unknown>; manifestExtra?: Record<string, unknown>; html?: Uint8Array };

/** The managed pair as Runtime holds it: package JSON and HTML entry, written the way Runtime accepts them. */
async function stored(variant: Variant) {
  const objects = new Map<string, Uint8Array>();
  const html = variant.html ?? encode(BODY);
  const htmlDigest = await sha256(html);
  objects.set(htmlDigest, html);
  const entry: Record<string, unknown> = {
    object_id: htmlDigest, digest: htmlDigest, media_type: 'text/html', size: html.byteLength, ...variant.entryFields,
  };
  for (const key of Object.keys(entry)) if (entry[key] === undefined) delete entry[key];
  const packageBody = JSON.stringify({
    manifest: { formatVersion: 1, entry: variant.entry, duration: 90, authoredFps: 30, ...variant.manifestExtra }, entry, assets: [],
  });
  const packageBytes = encode(packageBody);
  const packageDigest = await sha256(packageBytes);
  objects.set(packageDigest, packageBytes);
  const storage = {
    objects,
    async ingest() { throw new Error('a persisted world is never re-ingested'); },
    async read(objectId: string) {
      const value = objects.get(objectId);
      if (!value) throw new Error(`unknown object ${objectId}`);
      return new Uint8Array(value);
    },
  };
  return { storage, packageBody, packageDigest, html };
}

const VARIANTS: Array<[string, Variant]> = [
  ['a null filename', { entry: 'scene.html', entryFields: { filename: null } }],
  ['an absent filename', { entry: 'scene.html', entryFields: { filename: undefined } }],
  ['a filename that differs from the manifest entry path', { entry: 'src/index.html', entryFields: { filename: 'index.html' } }],
  ['extra manifest fields', { entry: 'scene.html', entryFields: { filename: 'scene.html' }, manifestExtra: { name: 'Extras', title: 'More' } }],
  ['a Unicode entry name', { entry: 'szene-é.html', entryFields: { filename: 'szene-é.html' } }],
  ['HTML that starts with a UTF-8 byte order mark', { entry: 'scene.html', entryFields: { filename: 'scene.html' }, html: new Uint8Array([...BOM, ...encode(BODY)]) }],
];

function makeContext(storage: unknown, libraryEntry: Record<string, unknown>) {
  // Another timeline: it holds no live-scene clip, so the world can only come from the project library and its managed objects.
  const snapshot = {
    projectId: 'p1', timelineId: 't2', baseVersion: 1,
    tracks: [{ id: 'V1', kind: 'visual', label: 'V1', muted: false }],
    clips: [],
    outputMetadata: { resolution: '1280x720' },
  };
  const settings = new Map<string, unknown>();
  const ctx = {
    creative: {
      documents: fakeDocuments({ projectId: 'p1', library: [libraryEntry] }),
      reader: { snapshot: () => snapshot, subscribe: () => () => {} },
      timeline: { validate: vi.fn(() => ({ valid: true, diagnostics: [] })), apply: vi.fn(), flush: vi.fn() },
      projectObjects: storage,
    },
    services: {
      settings: {
        get: (key: string) => settings.get(key), set: (key: string, value: unknown) => { settings.set(key, value); },
        delete: (key: string) => settings.delete(key), keys: () => [...settings.keys()], subscribe: () => ({ dispose() {} }),
      },
      diagnostics: { report: vi.fn() },
    },
    chrome: { toast: vi.fn() },
  };
  const video = {
    view: {
      getSnapshot: () => ({ playhead: { time: 0 }, selection: { selectedClipIds: new Set<string>() } }),
      subscribe: () => ({ dispose() {} }),
    },
    seek: vi.fn(),
  };
  return { ctx: ctx as never, video, report: ctx.services.diagnostics.report };
}

type Sent = Record<string, unknown> & { kind: string; requestId?: number; sourceTime?: number };

function transport() {
  const children = new Map<HTMLIFrameElement, { postMessage: ReturnType<typeof vi.fn> }>();
  vi.spyOn(HTMLIFrameElement.prototype, 'contentWindow', 'get').mockImplementation(function (this: HTMLIFrameElement) {
    if (!children.has(this)) children.set(this, { postMessage: vi.fn() });
    return children.get(this)! as unknown as Window;
  });
  const messages = (iframe: HTMLIFrameElement): Sent[] => children.get(iframe)?.postMessage.mock.calls.map(([message]) => message as Sent) ?? [];
  const post = (iframe: HTMLIFrameElement, data: Record<string, unknown>) => act(() => {
    const identity = messages(iframe)[0];
    window.dispatchEvent(new MessageEvent('message', {
      source: children.get(iframe)! as unknown as Window,
      data: { protocol: identity.protocol, instance: identity.instance, revision: identity.revision, ...data },
    }));
  });
  return { messages, post };
}

describe('World Explorer opens every package shape Runtime admits', () => {
  it.each(VARIANTS)('displays and acknowledges a frame of a managed pair with %s, on a timeline with no world', async (_label, variant) => {
    const { storage, packageDigest } = await stored(variant);
    const library = { objectId: packageDigest, revision: packageDigest, name: 'Persisted', duration: 90, authoredFps: 30, events: [], shots: [] };
    const context = makeContext(storage, library);
    const t = transport();
    const view = render(createElement(WorldExplorerPanel, {
      context: context.ctx, instanceId: 'explorer:worlds', visible: true, video: context.video,
    } as never));

    let iframe!: HTMLIFrameElement;
    await waitFor(() => {
      iframe = view.container.querySelector<HTMLIFrameElement>('iframe[data-scene-instance]')!;
      expect(iframe).not.toBeNull();
      expect(t.messages(iframe).some((message) => message.kind === 'initialize')).toBe(true);
    });
    expect(context.report).not.toHaveBeenCalled();

    const identity = t.messages(iframe)[0];
    t.post(iframe, { kind: 'initialized' });
    await waitFor(() => expect(t.messages(iframe).some((message) => message.kind === 'render')).toBe(true));
    const render0 = t.messages(iframe).find((message) => message.kind === 'render')!;
    t.post(iframe, { kind: 'frame', requestId: render0.requestId, sourceTime: render0.sourceTime });
    advance(6);

    const surface = view.container.querySelector('[data-testid="astrid-live-scene-entry"]')!;
    expect(surface).toHaveAttribute('data-source-time', '0.000');
    expect(identity.revision).toBe(packageDigest);
  });

  it('keeps the exact bytes of a leading UTF-8 byte order mark in the HTML the surface hashes and renders', async () => {
    const [, variant] = VARIANTS[VARIANTS.length - 1];
    const { storage, packageDigest, html } = await stored(variant);

    const { liveScene } = await loadLiveSceneSource(storage, packageDigest, packageDigest);

    expect((liveScene.html as string).charCodeAt(0)).toBe(0xfeff);
    expect(await sha256(encode(liveScene.html as string))).toBe(await sha256(html));
    expect(() => validateScenePackage(liveScene)).not.toThrow();
  });

  it.each(VARIANTS)('validates %s as the surface source', async (_label, variant) => {
    const { storage, packageDigest } = await stored(variant);
    const { liveScene } = await loadLiveSceneSource(storage, packageDigest, packageDigest);

    const validated = validateScenePackage(liveScene);

    expect(validated.manifest.entry).toBe(variant.entry);
    expect(validated.entry.digest).toMatch(/^sha256:[0-9a-f]{64}$/);
  });

  it('still refuses what Runtime refuses: a parent path, a non-html name and an empty filename', async () => {
    for (const bad of [
      { entry: '../scene.html' }, { entry: 'scene.txt' }, { entry: 'scene.html', entryFields: { filename: '' } },
    ] as Variant[]) {
      const { storage, packageDigest } = await stored(bad);
      await expect(loadLiveSceneSource(storage, packageDigest, packageDigest)).rejects.toThrow();
    }
  });

  it('keeps authoring strict: a newly prepared package still needs an ASCII entry name', async () => {
    const { packageBody } = await stored({ entry: 'szene-é.html', entryFields: { filename: 'szene-é.html' } });
    const prepared = JSON.parse(packageBody);
    prepared.entry = { ...prepared.entry, filename: 'szene-é.html' };
    await expect(parsePreparedScenePackage(encode(JSON.stringify({ ...prepared, html: BODY })))).rejects.toThrow();
  });
});
