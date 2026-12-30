/**
 * Stand-ins for adding a take to Astrid: the editor's media import, its document surface, and the
 * way a tab stops at one exact step.
 *
 * The gallery follows the host's own rule: the same operation id with the same bytes replays the
 * import it already made, and the same id with other bytes is refused. The documents are
 * `documentsFake`, which answers a taken id with 409 like the Runtime does for a different document.
 *
 * A `Tripwire` stops one call of one step, just before it or just after it, and either hangs there
 * (the tab is gone: its locks are dropped by the test and the promise is never answered) or throws
 * (a lost reply or a refusal). That is how every boundary of the walk is exercised.
 */
import {
  createDocumentSchemaChecker,
  type PanelMediaImportRequest,
  type PanelMediaImportResult,
  type PanelMediaPlacementRequest,
  type PanelMediaPlacementResult,
} from '@astrid/editor-sdk';
import { addLockName } from '../../../astrid/packs/recorder/ui/recorder/captureLocks';
import { createAdder, type AstridHost, type TakeAdder } from '../../../astrid/packs/recorder/ui/recorder/addToAstrid';
import type { LocalTake, LocalTakes, TakeMark, TakePrompt } from '../../../astrid/packs/recorder/ui/recorder/localTakes';
import { TAKE_KIND, type TakeDocuments, type TakeSchemaCheck } from '../../../astrid/packs/recorder/ui/recorder/takes';
import takeSchema from '../../../astrid/packs/recorder/schemas/take.v1.json';
import { fakeDocuments, type FakeDocuments } from './documentsFake';
import { FakePendingWork, World, gate } from './engineFakes';

export const CHECK: TakeSchemaCheck = createDocumentSchemaChecker(takeSchema).check;
export const SCOPE = { personId: 'person-1', workspaceId: 'workspace-1', projectId: 'project-1' } as const;
export const SCRIPT_ID = 'document:script-1';

// -------------------------------------------------------------------- gallery

export interface GalleryCall {
  readonly id: string;
  readonly name: string;
  readonly bytes: Uint8Array;
  readonly type: string;
  readonly durationSeconds: number;
  readonly width: number | undefined;
  readonly height: number | undefined;
}

/** The project's gallery as `importMedia` sees it: one item per operation id, bytes compared on a repeat. */
export class FakeGallery {
  readonly calls: GalleryCall[] = [];
  readonly items = new Map<string, { readonly bytes: Uint8Array; readonly result: PanelMediaImportResult }>();
  /** The next import is refused with this, before anything is stored. */
  refuseNext: Error | null = null;

  importMedia = async (request: PanelMediaImportRequest): Promise<PanelMediaImportResult> => {
    const bytes = new Uint8Array(await request.blob.arrayBuffer());
    this.calls.push({
      id: request.id,
      name: request.name,
      bytes,
      type: request.blob.type,
      durationSeconds: request.durationSeconds,
      width: request.width,
      height: request.height,
    });
    if (this.refuseNext) {
      const error = this.refuseNext;
      this.refuseNext = null;
      throw error;
    }
    const held = this.items.get(request.id);
    if (held) {
      if (held.bytes.length !== bytes.length || held.bytes.some((byte, at) => byte !== bytes[at])) {
        throw new Error(`The import ${request.id} already holds different media, so this one was refused.`);
      }
      return held.result;
    }
    const n = this.items.size + 1;
    const result = { mediaId: `sha256:${String(n).padStart(64, '0')}`, generationId: `gen-${n}`, variantId: `var-${n}` };
    this.items.set(request.id, { bytes, result });
    return result;
  };
}

// ------------------------------------------------------------------ tripwires

export type Step = 'store' | 'import' | 'create' | 'read' | 'remove';

/** Which call of which step to stop at, and whether before it runs or after it has. */
export interface TripSpec {
  readonly step: Step;
  /** 1 is the first call of that step in this tab. */
  readonly nth: number;
  readonly when: 'before' | 'after';
  /** `hang`: the tab is gone. `throw`: the call fails with this error. */
  readonly mode: 'hang' | 'throw';
}

export class Tripwire {
  private readonly counts = new Map<Step, number>();
  /** Every call of every step, in the order they were made. */
  readonly log: Step[] = [];
  reached = false;
  constructor(readonly spec: TripSpec | null) {}

  /** Wrap one call of `step`. */
  async run<T>(step: Step, call: () => Promise<T>): Promise<T> {
    const n = (this.counts.get(step) ?? 0) + 1;
    this.counts.set(step, n);
    this.log.push(step);
    const hit = this.spec !== null && this.spec.step === step && this.spec.nth === n;
    if (hit && this.spec!.when === 'before') await this.trip(step);
    const value = await call();
    if (hit && this.spec!.when === 'after') await this.trip(step);
    return value;
  }

  private async trip(step: Step): Promise<never> {
    this.reached = true;
    if (this.spec!.mode === 'throw') throw new Error(`The ${step} step failed (${this.spec!.when}).`);
    return gate().promise as Promise<never>;
  }
}

// ----------------------------------------------------------------------- tabs

export interface Project {
  readonly world: World;
  readonly gallery: FakeGallery;
  readonly documents: FakeDocuments;
  /** The project the editor reports; a test changes it to move the editor. */
  open: string;
}

export function newProject(): Project {
  return { world: new World(), gallery: new FakeGallery(), documents: fakeDocuments(), open: 'project-1' };
}

export interface AddTab {
  readonly name: string;
  readonly takes: LocalTakes;
  readonly adder: TakeAdder;
  readonly host: AstridHost;
  readonly pendingWork: FakePendingWork;
  readonly trip: Tripwire;
}

export interface TabOptions {
  readonly name: string;
  readonly trip?: TripSpec;
  readonly withoutPlace?: boolean;
  readonly withoutImport?: boolean;
  /** Replaces the host's import, e.g. with one that waits. */
  readonly importMedia?: (request: PanelMediaImportRequest) => Promise<PanelMediaImportResult>;
  /** Replaces the host's placement. */
  readonly placeMedia?: (request: PanelMediaPlacementRequest) => Promise<PanelMediaPlacementResult>;
  /** Wraps the project's documents as this tab sees them, e.g. to lose a reply or change a take. */
  readonly wrapDocuments?: (documents: FakeDocuments) => TakeDocuments;
}

/** One browser tab on the shared project: its own database connection, adder, locks and Stop bar. */
export function openAddTab(project: Project, options: TabOptions): AddTab {
  const trip = new Tripwire(options.trip ?? null);
  const inner = project.world.openTakes();
  const takes: LocalTakes = {
    ...inner,
    setAddRequest: (id, request) => trip.run('store', () => inner.setAddRequest(id, request)),
    remove: (id) => trip.run('remove', () => inner.remove(id)),
  };
  const seen: TakeDocuments = options.wrapDocuments?.(project.documents) ?? project.documents;
  const documents: TakeDocuments = {
    list: seen.list.bind(seen),
    update: seen.update.bind(seen),
    get: (id) => trip.run('read', () => seen.get(id)),
    create: (kind, content, id) => trip.run('create', () => seen.create(kind, content, id)),
  };
  const importMedia = options.importMedia ?? project.gallery.importMedia;
  const pendingWork = new FakePendingWork();
  const adder = createAdder({
    takes,
    locks: project.world.locks.forTab(options.name),
    pendingWork,
    check: CHECK,
    now: () => '2026-12-31T09:00:00.000Z',
  });
  const host: AstridHost = {
    documents: () => documents,
    projectId: () => project.open,
    video: {
      ...(options.withoutImport ? {} : { importMedia: (request: PanelMediaImportRequest) => trip.run('import', () => importMedia(request)) }),
      ...(options.withoutPlace
        ? {}
        : {
            placeMedia:
              options.placeMedia ?? (async () => ({ placed: true as const, clipId: 'clip-1', trackId: 'track-1' })),
          }),
    },
  };
  return { name: options.name, takes, adder, host, pendingWork, trip };
}

/** The tab is gone: the browser drops its locks, and whatever it was waiting for is never answered. */
export function closeTab(project: Project, tab: AddTab): void {
  project.world.locks.closeTab(tab.name);
}

/** Whether another tab holds this take's add lock. */
export function addLockHeld(project: Project, takeId: string): boolean {
  return project.world.locks.held.has(addLockName(takeId));
}

// ---------------------------------------------------------------------- takes

export const WEBM_BYTES = Uint8Array.from({ length: 4096 }, (_, at) => (at * 31 + 7) % 251);
export const REPAIRED_BYTES = Uint8Array.from({ length: 4100 }, (_, at) => (at * 17 + 3) % 253);

export const PROMPTS: readonly TakePrompt[] = [
  {
    id: 'prompt-1',
    card_id: 'c1',
    pickup_id: null,
    lines: [
      { id: 'l1', label: '1a', text: 'This bench has been here for years.' },
      { id: 'l2', label: '1b', text: 'The vice came with it.' },
    ],
    points: [{ id: 'p1', text: 'Land the word years.', emphasis: 'years' }],
  },
  {
    id: 'prompt-2',
    card_id: 'c2',
    pickup_id: null,
    lines: [{ id: 'l3', label: '2a', text: 'It opens wider than it looks.' }],
    points: [],
  },
];

export const MARKS: readonly TakeMark[] = [
  { id: 'mark-1', prompt_id: 'prompt-1', start: 0, end: 6.2 },
  { id: 'mark-2', prompt_id: 'prompt-2', start: 6.2, end: 11.4 },
];

export interface SeedOptions {
  readonly id?: string;
  readonly capture?: 'camera' | 'voice';
  /** The repaired copy; a take whose file already states its length has none. */
  readonly repaired?: boolean;
  readonly partial?: string;
  readonly marks?: readonly TakeMark[];
  readonly cardsNote?: string;
  readonly prompts?: readonly TakePrompt[];
  readonly duration?: number;
  readonly projectId?: string;
}

/** A finished take on this device, as the engine leaves one: `add_request` is `null`, as in every take saved so far. */
export async function seedTake(project: Project, options: SeedOptions = {}): Promise<LocalTake> {
  const store = project.world.openTakes();
  const id = options.id ?? 'take-A-1';
  const voice = options.capture === 'voice';
  await store.begin({
    id,
    scope: { ...SCOPE, projectId: options.projectId ?? SCOPE.projectId },
    scriptId: SCRIPT_ID,
    scriptVersion: 7,
    prompts: options.prompts ?? PROMPTS,
    capture: voice ? 'voice' : 'camera',
    mime: voice ? 'audio/x-pcm;format=s24le;rate=48000;channels=1' : 'video/webm;codecs=vp9,opus',
  });
  await store.append(id, 0, new Blob([WEBM_BYTES], { type: voice ? 'audio/x-pcm' : 'video/webm' }));
  const finished = await store.finish(id, {
    duration_seconds: options.duration ?? 11.4,
    marks: options.marks ?? MARKS,
    audio: {
      format: voice ? 'audio/wav' : 'video/webm;codecs=vp9,opus',
      audio: { bitsPerSecond: voice ? 'unavailable' : 128000, sampleRate: 48000, channels: 1, deviceLabel: 'Studio mic' },
      video: voice ? null : { bitsPerSecond: 8000000, width: 1280, height: 720, frameRate: 30, deviceLabel: 'Desk camera' },
    },
    partial_reason: options.partial ?? null,
    cards_note: options.cardsNote ?? null,
  });
  if (options.repaired !== false) {
    await store.saveRepaired(id, new Blob([REPAIRED_BYTES], { type: voice ? 'audio/wav' : 'video/webm' }));
    return (await store.get(id)) as LocalTake;
  }
  return finished;
}

/** Everything the project holds after an add, and everything this device still holds. */
export async function counts(project: Project): Promise<{ gallery: number; takes: number; local: number }> {
  const page = await project.documents.list(TAKE_KIND, { limit: 50 });
  const local = await project.world.openTakes().list(SCOPE);
  return { gallery: project.gallery.items.size, takes: page.items.length, local: local.length };
}
