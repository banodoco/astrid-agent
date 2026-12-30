// @vitest-environment jsdom
/**
 * Adding a take to Astrid and putting it on the timeline, as a person meets it: the real extension in
 * the editor's own panel host, the real local takes, and fakes of the editor's media import, its
 * placement and its documents. The walk itself is proved step by step in `test_add_to_astrid`; this is
 * what the screens show and do.
 */
import { act } from 'react';
import { setImmediate as yieldToDatabase } from 'node:timers/promises';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import type { PanelMediaPlacementRequest, PanelMediaPlacementResult } from '@astrid/editor-sdk';
import { listInputDevices } from '../../../astrid/packs/recorder/ui/recorder/audioSettings';
import {
  ADDING_STATUS,
  createAdder,
  documentIdFor,
  takeDocumentOf,
  type TakeAdder,
} from '../../../astrid/packs/recorder/ui/recorder/addToAstrid';
import type { LocalTakes } from '../../../astrid/packs/recorder/ui/recorder/localTakes';
import { TAKE_KIND } from '../../../astrid/packs/recorder/ui/recorder/takes';
import { measureWebmLength } from '../../../astrid/packs/recorder/ui/recorder/webmLength';
import { CHECK, SCOPE, SCRIPT_ID, newProject, seedTake, type Project } from './addFakes';
import { gate, openTab, type Tab } from './engineFakes';
import {
  PANEL,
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

const TAKES = '[data-testid="astrid-recorder-takes"]';
const AFTER = '[data-testid="astrid-recorder-after"]';
const RECORD = '[data-testid="astrid-recorder-record"]';
const PROBLEM = '[data-testid="astrid-recorder-add-problem"]';
const NOTE = '[data-testid="astrid-recorder-place-note"]';
const LOCAL = '[data-take="take-A-1"]';
const IN_ASTRID = `[data-take-document="${documentIdFor('take-A-1')}"]`;

const FIXTURE = Uint8Array.from(atob(WEBM_FIXTURES['live-clusters.webm']), (c) => c.charCodeAt(0));
let fileSeconds = 0;

interface Scene {
  readonly project: Project;
  readonly tab: Tab;
  readonly adder: TakeAdder;
  readonly mounted: Mounted;
}

interface SceneOptions {
  readonly project?: Project;
  readonly withImport?: boolean;
  readonly withPlace?: boolean;
  readonly place?: (request: PanelMediaPlacementRequest) => Promise<PanelMediaPlacementResult>;
  readonly importMedia?: Project['gallery']['importMedia'];
  readonly takes?: (inner: LocalTakes) => LocalTakes;
  readonly editorProject?: () => string | null;
  readonly seed?: boolean;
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

async function openScene(options: SceneOptions = {}): Promise<Scene> {
  const project = options.project ?? newProject();
  if (options.seed !== false) await seedTake(project);
  const tab = await openTab(project.world, { scope: false });
  tab.media.devices = [
    { kind: 'audioinput', deviceId: 'mic-1', label: 'Studio mic' },
    { kind: 'videoinput', deviceId: 'cam-1', label: 'Desk camera' },
  ];
  seedScript(project.documents, sampleScript(), SCRIPT_ID);
  const adder = createAdder({
    takes: options.takes?.(tab.takes) ?? tab.takes,
    locks: project.world.locks.forTab('A'),
    pendingWork: tab.pendingWork,
    check: CHECK,
  });
  const mounted = mountPanel({
    documents: project.documents,
    ...(options.editorProject === undefined ? {} : { project: options.editorProject }),
    video: {
      ...(options.withImport === false ? {} : { importMedia: options.importMedia ?? project.gallery.importMedia }),
      ...(options.withPlace === false
        ? {}
        : {
            placeMedia:
              options.place ??
              (async () => ({ placed: true as const, clipId: 'clip-1', trackId: 'track-1' })),
          }),
    },
    recorder: {
      engine: tab.engine,
      takes: tab.takes,
      adder,
      devices: { list: () => listInputDevices(tab.media), onChange: () => () => undefined },
      prefs: { load: () => ({}), save: () => undefined },
      files: { createUrl: () => 'blob:test/1', revokeUrl: () => undefined, download: () => undefined },
    },
  });
  scene = { project, tab, adder, mounted };
  await settle();
  openRecord();
  await settle();
  return scene;
}

const nav = (label: string) => inside(find('nav[aria-label="Views"]'), 'button', label);
const openRecord = () => click(nav('Record'));
const rowButton = (row: string, text: string) => inside(find(`${TAKES} ${row}`), 'button', text);
const has = (selector: string) => document.querySelector(selector) !== null;

/** A take already in Astrid, as another writer (or an earlier visit) left it. */
async function seedInAstrid(project: Project, over: { partial?: string } = {}): Promise<void> {
  const local = await seedTake(project, { id: 'take-old', ...(over.partial ? { partial: over.partial } : {}) });
  const doc = takeDocumentOf(local, { media_id: 'sha256:old', generation_id: 'gen-old', variant_id: 'var-old' });
  project.documents.seed(documentIdFor('take-old'), TAKE_KIND, doc);
  await project.world.openTakes().remove('take-old');
}

beforeAll(async () => {
  const measured = await measureWebmLength(new Blob([FIXTURE]));
  if (!measured.ok) throw new Error(measured.message);
  fileSeconds = measured.seconds;
  Object.defineProperty(HTMLMediaElement.prototype, 'play', { configurable: true, value: vi.fn(() => Promise.resolve()) });
});

afterEach(async () => {
  scene?.mounted.unmount();
  await scene?.tab.engine.dispose();
  scene = null;
  vi.useRealTimers();
});

describe('Add to Astrid, in the takes list', () => {
  it('offers it on a take on this device, labels the take, and sends nothing until it is pressed', async () => {
    const s = await openScene();
    await waitFor(() => has(LOCAL));

    const row = find(`${TAKES} ${LOCAL}`);
    expect(words(row)).toContain('On this device');
    expect(inside(row, 'button', 'Add to Astrid')).not.toBeNull();
    expect(words(find(TAKES))).toContain('No takes of this script in Astrid yet.');
    expect(s.project.gallery.calls).toEqual([]);
    expect((await s.project.documents.list(TAKE_KIND, { limit: 50 })).items).toEqual([]);
    expect((await s.project.world.openTakes().get('take-A-1'))!.add_request).toBeNull();
  });

  it('is not offered where the editor cannot import', async () => {
    await openScene({ withImport: false });
    await waitFor(() => has(LOCAL));

    expect([...find(TAKES).querySelectorAll('button')].map((button) => button.textContent)).not.toContain('Add to Astrid');
  });

  it('moves the take to Astrid: one row there, none on this device, and Add to timeline beside it', async () => {
    const s = await openScene();
    await waitFor(() => has(LOCAL));

    click(rowButton(LOCAL, 'Add to Astrid'));
    await waitFor(() => has(IN_ASTRID) && !has(LOCAL), 'the take to move');

    const row = find(`${TAKES} ${IN_ASTRID}`);
    expect(words(row)).toContain('In Astrid');
    expect(words(row)).toContain('Camera · 0:11');
    expect(words(row)).toContain('The whole script · Complete');
    expect(inside(row, 'button', 'Add to timeline')).not.toBeNull();
    expect(document.querySelectorAll(`${TAKES} [data-take-document]`)).toHaveLength(1);
    expect(s.project.gallery.items.size).toBe(1);
    expect(await s.project.world.openTakes().list(SCOPE)).toEqual([]);
    expect(words(PANEL)).not.toMatch(/sha256|gen-1|document:/i);
  });

  it('turns Delete off while a take is being added, and reports the work to the editor', async () => {
    const open = gate();
    const project = newProject();
    const s = await openScene({
      project,
      importMedia: async (request) => {
        await open.promise;
        return project.gallery.importMedia(request);
      },
    });
    await waitFor(() => has(LOCAL));

    click(rowButton(LOCAL, 'Add to Astrid'));
    await waitFor(() => s.tab.pendingWork.open.length === 1, 'the work to be reported');
    await settle();

    expect(s.tab.pendingWork.open[0]!.status).toBe(ADDING_STATUS);
    expect(rowButton(LOCAL, 'Delete')).toBeDisabled();
    expect(inside(find(`${TAKES} ${LOCAL}`), 'button', 'Sending the recording…')).toBeDisabled();

    open.open();
    await waitFor(() => has(IN_ASTRID) && !has(LOCAL), 'the take to move');
    expect(s.tab.pendingWork.open).toEqual([]);
  });

  it('keeps the take and says why when Astrid refuses the recording, and a second press carries on', async () => {
    const s = await openScene();
    await waitFor(() => has(LOCAL));
    s.project.gallery.refuseNext = new Error('There is no room left in this project.');

    click(rowButton(LOCAL, 'Add to Astrid'));
    await waitFor(() => has(PROBLEM), 'the sentence');

    expect(words(find(PROBLEM))).toContain('Astrid did not take the recording. There is no room left in this project.');
    expect(words(find(PROBLEM))).toContain('The take is still on this device.');
    expect(has(LOCAL)).toBe(true);
    expect(rowButton(LOCAL, 'Play')).not.toBeNull();

    click(rowButton(LOCAL, 'Try again'));
    await waitFor(() => has(IN_ASTRID) && !has(LOCAL), 'the take to move');
    expect(s.project.gallery.items.size).toBe(1);
  });

  it('says a take belongs to another project, and does nothing, when the editor is on another one', async () => {
    const s = await openScene({ editorProject: () => 'project-2' });
    await waitFor(() => has(LOCAL));

    click(rowButton(LOCAL, 'Add to Astrid'));
    await waitFor(() => has(PROBLEM), 'the sentence');

    expect(words(find(PROBLEM))).toBe('This take was recorded in another project. Open that project to add it.');
    expect(s.project.gallery.calls).toEqual([]);
    expect((await s.project.documents.list(TAKE_KIND, { limit: 50 })).items).toEqual([]);
    expect(has(LOCAL)).toBe(true);
  });

  it('shows a take that is in Astrid but whose copy here was not cleared once, and finishes clearing it', async () => {
    let failRemove = true;
    const s = await openScene({
      takes: (inner) => ({
        ...inner,
        remove: (id) => (failRemove ? Promise.reject(new Error('The disk would not let go of it.')) : inner.remove(id)),
      }),
    });
    await waitFor(() => has(LOCAL));

    click(rowButton(LOCAL, 'Add to Astrid'));
    await waitFor(() => has(IN_ASTRID), 'the take in Astrid');

    expect(has(LOCAL)).toBe(false);
    expect(document.querySelectorAll(`${TAKES} [data-take], ${TAKES} [data-take-document]`)).toHaveLength(1);
    const row = find(`${TAKES} ${IN_ASTRID}`);
    expect(words(row)).toContain('A copy of this take is still on this device.');
    expect(words(row)).toContain('The disk would not let go of it.');

    failRemove = false;
    click(inside(find(`${TAKES} ${IN_ASTRID}`), 'button', 'Clear the copy on this device'));
    await waitFor(() => !words(find(`${TAKES} ${IN_ASTRID}`)).includes('still on this device'), 'the copy to go');
    expect(await s.project.world.openTakes().list(SCOPE)).toEqual([]);
    expect(s.project.gallery.items.size).toBe(1);
  });
});

describe('Takes in this project', () => {
  it('lists the takes the project holds for this script, partial ones marked, and leaves out archived ones', async () => {
    const project = newProject();
    await seedInAstrid(project, { partial: 'Recording stopped before it finished.' });
    const other = await seedTake(project, { id: 'take-arch' });
    project.documents.seed('document:take-archived', TAKE_KIND, {
      ...takeDocumentOf(other, { media_id: 'sha256:a', generation_id: 'g', variant_id: 'v' }),
      archived_at: '2026-12-30T12:00:00Z',
    });
    await project.world.openTakes().remove('take-arch');
    await openScene({ project, seed: false });
    await waitFor(() => has('[data-take-document]'));

    expect(document.querySelectorAll(`${TAKES} [data-take-document]`)).toHaveLength(1);
    const row = find(`${TAKES} [data-take-document="${documentIdFor('take-old')}"]`);
    expect(words(row)).toContain('In Astrid');
    expect(words(row)).toContain('Partial');
    expect(words(row)).toContain('Recording stopped before it finished.');
    expect(words(find(TAKES))).toContain('No takes of this script on this device yet.');
  });
});

describe('Add to timeline', () => {
  it('places the take once however fast it is pressed, with its stored ids and its reference, and says how to undo it', async () => {
    const open = gate();
    const sent: PanelMediaPlacementRequest[] = [];
    const project = newProject();
    await seedInAstrid(project);
    await openScene({
      project,
      seed: false,
      place: async (request) => {
        sent.push(request);
        await open.promise;
        return { placed: true, clipId: 'clip-1', trackId: 'track-1' };
      },
    });
    await waitFor(() => has('[data-take-document]'));
    const button = () => rowButton('[data-take-document]', 'Add to timeline');

    click(button());
    click(button());
    await settle();
    open.open();
    await waitFor(() => has(NOTE), 'the sentence');

    expect(sent).toEqual([
      {
        media: { mediaId: 'sha256:old', generationId: 'gen-old', variantId: 'var-old' },
        app: { recorder: { take_id: documentIdFor('take-old') } },
      },
    ]);
    expect(words(find(NOTE))).toBe('Added at the playhead. Undo removes it.');
  });

  it('shows the editor’s own sentence for a refusal, and a plain one when it throws', async () => {
    const project = newProject();
    await seedInAstrid(project);
    const answers: Array<() => Promise<PanelMediaPlacementResult>> = [
      async () => ({ placed: false, reason: 'no-timeline', message: 'Open a timeline before placing recorded media.' }),
      async () => ({
        placed: false,
        reason: 'media-missing',
        message: "That recording is not in this project's media, so it was not placed.",
      }),
      async () => {
        throw new Error('The timeline went away');
      },
    ];
    let at = 0;
    await openScene({ project, seed: false, place: () => answers[at++]!() });
    await waitFor(() => has('[data-take-document]'));
    let last = '';
    const press = async (): Promise<string> => {
      click(rowButton('[data-take-document]', 'Add to timeline'));
      await waitFor(() => has(NOTE) && words(find(NOTE)) !== last, 'a new sentence');
      last = words(find(NOTE));
      return last;
    };

    expect(await press()).toBe('Open a timeline before placing recorded media.');
    expect(await press()).toBe("That recording is not in this project's media, so it was not placed.");
    expect(await press()).toBe(
      'That take could not be put on the timeline. The timeline went away. Nothing was added that you can see; try again.',
    );
  });

  it('is not offered where the editor cannot place media', async () => {
    const project = newProject();
    await seedInAstrid(project);
    await openScene({ project, seed: false, withPlace: false });
    await waitFor(() => has('[data-take-document]'));

    expect([...find(TAKES).querySelectorAll('button')].map((button) => button.textContent)).not.toContain('Add to timeline');
  });

  it('is not combined with Add to Astrid: a take on this device offers only the one', async () => {
    await openScene();
    await waitFor(() => has(LOCAL));

    const names = [...find(`${TAKES} ${LOCAL}`).querySelectorAll('button')].map((button) => button.textContent);
    expect(names).toContain('Add to Astrid');
    expect(names).not.toContain('Add to timeline');
  });
});

describe('Add to Astrid, on the screen after a take', () => {
  it('adds the take that was just recorded, and says where it is', async () => {
    vi.useFakeTimers({ toFake: ['Date', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
    const s = await openScene({ seed: false });
    click(byText('button', 'Turn on camera'));
    await waitFor(() => s.tab.engine.getSnapshot().phase === 'preview', 'the preview');
    await settle();
    click(inside(find('[data-testid="astrid-recorder-setup"]'), 'button', 'Record'));
    await waitFor(() => find(RECORD).dataset.stage === 'countdown', 'the count');
    advance(3000);
    await waitFor(() => s.tab.engine.getSnapshot().phase === 'recording', 'the take to start');
    await settle();
    const size = Math.ceil(FIXTURE.length / 3);
    const parts = [0, 1, 2].map((i) => new Blob([FIXTURE.slice(i * size, (i + 1) * size)], { type: 'video/webm' }));
    s.tab.recorder.emit(parts[0]!);
    s.tab.recorder.emit(parts[1]!);
    s.tab.advance((fileSeconds + 0.1) * 1000);
    s.tab.recorder.finalPiece = parts[2]!;
    click(byText('button', 'Stop'));
    await waitFor(() => find(RECORD).dataset.stage === 'after', 'the take to be saved');
    await settle();
    expect(s.project.gallery.calls).toEqual([]);

    click(inside(find(AFTER), 'button', 'Add to Astrid'));
    await waitFor(() => words(find(AFTER)).includes('Your take is in Astrid'), 'the take to be added');

    expect(words(find(AFTER))).toContain('You will find it under Takes.');
    expect(find(AFTER).querySelector('video')).toBeNull();
    expect(s.project.gallery.items.size).toBe(1);
    expect(await s.project.world.openTakes().list(SCOPE)).toEqual([]);
    await waitFor(() => has('[data-take-document]'), 'the take in the list');
    expect(document.querySelectorAll(`${TAKES} [data-take-document]`)).toHaveLength(1);
  });
});
