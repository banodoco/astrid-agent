// @vitest-environment jsdom
/**
 * The notes panel `packs new --role ui` writes, run as generated.
 *
 * The pack is made by the real command into a fresh folder and its panel is imported
 * from there, so what is tested is what a newcomer copies. Every case is something a
 * person sees: which ticks and words are saved, what a failed or refused save leaves on
 * screen, and what the stored note holds afterwards. The App's vitest runs this file
 * (see src/tools/video-editor/runtime/recorderPack.test.ts); Astrid has no JavaScript runner.
 */
import { spawnSync } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import path from 'node:path';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import type { CreativeProjectDocument, ProjectDocumentSurface } from '@astrid/editor-sdk';
import type { Note } from '../../../astrid/core/pack/starter_ui/ui/editor/notes';
import type { NotesPanel as NotesPanelComponent } from '../../../astrid/core/pack/starter_ui/ui/editor/NotesPanel';
import { fakeDocuments, type FakeDocuments } from '../recorder/documentsFake';

// The App's checkout lane selects the Astrid source by ASTRID_CHECKOUT; this suite generates a pack from it.
const CHECKOUT = path.resolve(process.env.ASTRID_CHECKOUT ?? '');
const PACK_ID = 'notes_demo';
const KIND = `${PACK_ID}.note`;
const MARKER = `${KIND}/v1`;

let workspace = '';
let NotesPanel: typeof NotesPanelComponent;

beforeAll(async () => {
  if (!process.env.ASTRID_CHECKOUT) throw new Error('Run with ASTRID_CHECKOUT set to the Astrid source checkout.');
  // Inside the checkout, because the App's dev server only serves the App and the Astrid source.
  workspace = mkdtempSync(path.join(CHECKOUT, 'tests', 'packs', 'starter', '.generated-'));
  const python = process.env.ASTRID_PYTHON ?? path.join(CHECKOUT, '.venv', 'bin', 'python');
  const made = spawnSync(python, ['-m', 'astrid.core.pack.cli', 'new', PACK_ID, '--role', 'ui', '--destination', path.join(workspace, PACK_ID)], {
    cwd: CHECKOUT,
    encoding: 'utf8',
    env: { ...process.env, PYTHONPATH: [CHECKOUT, process.env.PYTHONPATH].filter(Boolean).join(path.delimiter) },
  });
  if (made.status !== 0) throw new Error(`packs new --role ui failed:\n${made.stdout}\n${made.stderr}`);
  const entry = path.join(workspace, PACK_ID, 'ui', 'editor', 'NotesPanel.tsx');
  // The module is the file `packs new` has just written, so its path is only known at run time.
  ({ NotesPanel } = await import(/* @vite-ignore */ entry));
});

afterAll(() => rmSync(workspace, { recursive: true, force: true }));

type Operation = 'list' | 'get' | 'update';

/** The fake store with requests the test can hold in flight, answer late, or refuse. */
interface HeldStore {
  readonly surface: ProjectDocumentSurface;
  readonly inner: FakeDocuments;
  readonly holding: Set<Operation>;
  /** Documents the list leaves out, as if they were deleted. */
  readonly hidden: Set<string>;
  pending(operation: Operation): number;
  setOffline(value: boolean): void;
  release(operation: Operation): void;
}

function held(inner: FakeDocuments): HeldStore {
  const holding = new Set<Operation>();
  const waiting: Record<Operation, Array<() => void>> = { list: [], get: [], update: [] };
  const hidden = new Set<string>();
  let offline = false;
  // (Node 20, which runs this suite, has no Promise.withResolvers.)
  const gate = (operation: Operation): Promise<void> | undefined =>
    holding.has(operation) ? new Promise<void>((resolve) => waiting[operation].push(resolve)) : undefined;
  const surface: ProjectDocumentSurface = {
    // The answer is read when the request is made and delivered when the gate opens.
    async list(kind, page) {
      const answer = await inner.list(kind, page);
      await gate('list');
      return { ...answer, items: answer.items.filter((document) => !hidden.has(document.document_id)) };
    },
    async get(id) {
      const answer = await inner.get(id);
      await gate('get');
      return answer;
    },
    create: (kind, content, id) => inner.create(kind, content, id),
    async update(id, content, version) {
      await gate('update');
      if (offline) throw new Error('The network is down.');
      return inner.update(id, content, version);
    },
    onChange: (listener) => inner.onChange(listener),
  };
  return {
    surface,
    inner,
    holding,
    hidden,
    pending: (operation) => waiting[operation].length,
    setOffline(value: boolean) {
      offline = value;
    },
    release(operation: Operation) {
      waiting[operation].shift()?.();
    },
  };
}

const settle = () => act(async () => {
  for (let turn = 0; turn < 4; turn += 1) await new Promise((resolve) => setTimeout(resolve, 0));
});

function note(title: string, done: boolean[] = [false, false]): Note {
  return { schema: MARKER, title, items: done.map((value, index) => ({ id: `item-${index + 1}`, text: `Line ${index + 1}`, done: value })) };
}

const mounted: Array<{ root: Root; container: HTMLElement }> = [];
afterEach(() => {
  for (const { root, container } of mounted.splice(0)) {
    act(() => root.unmount());
    container.remove();
  }
});

async function mount(store: HeldStore) {
  Reflect.set(globalThis, 'IS_REACT_ACT_ENVIRONMENT', true);
  const report = vi.fn();
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  mounted.push({ root, container });
  act(() => root.render(createElement(NotesPanel, { visible: true, documents: store.surface, pendingWork: { report } })));
  await settle();
  return {
    report,
    lastReport: () => report.mock.calls.at(-1)?.[0],
    text: () => container.textContent ?? '',
    boxes: () => [...container.querySelectorAll<HTMLInputElement>('input[type=checkbox]')],
    title: () => container.querySelector<HTMLInputElement>('[aria-label="Note title"]')!,
    button: (label: string) => [...container.querySelectorAll('button')].find((candidate) => candidate.textContent === label),
    async click(target: HTMLElement | undefined) {
      if (!target) throw new Error('nothing to click');
      act(() => target.click());
      await settle();
    },
    async type(value: string) {
      const field = container.querySelector<HTMLInputElement>('[aria-label="Note title"]')!;
      act(() => {
        field.focus();
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(field, value);
        field.dispatchEvent(new Event('input', { bubbles: true }));
      });
    },
    async blur() {
      act(() => container.querySelector<HTMLInputElement>('[aria-label="Note title"]')!.blur());
      await settle();
    },
    async refocus() {
      act(() => void window.dispatchEvent(new Event('focus')));
      await settle();
    },
  };
}

const stored = (store: HeldStore, id = 'n1'): CreativeProjectDocument => store.inner.stored(id)!;
const noteOf = (document: CreativeProjectDocument): Note => document.content as Note; // what the test itself stored
const ticks = (document: CreativeProjectDocument) => noteOf(document).items.map((item) => item.done);

function world(...notes: Note[]) {
  const store = held(fakeDocuments());
  notes.forEach((content, index) => store.inner.seed(`n${index + 1}`, KIND, content));
  return store;
}

describe('the generated notes panel', () => {
  it('writes one save of a note at a time, and the second tick lands after the first', async () => {
    const store = world(note('Plan'));
    const panel = await mount(store);
    store.holding.add('update');

    await panel.click(panel.boxes()[0]);
    await panel.click(panel.boxes()[1]);
    // Both ticks are on screen, but only the first write is out.
    expect(panel.boxes().map((box) => box.checked)).toEqual([true, true]);
    expect(store.pending('update')).toBe(1);
    expect(panel.text()).toContain('Saving');
    expect(panel.lastReport()).toEqual({ writing: true, unsaved: true });

    store.release('update');
    await settle();
    expect(store.pending('update')).toBe(1);
    store.release('update');
    await settle();

    expect(ticks(stored(store))).toEqual([true, true]);
    expect(store.inner.updates.map((update) => update.accepted)).toEqual([true, true]);
    expect(panel.text()).not.toMatch(/Saving|Not saved/);
    expect(panel.lastReport()).toEqual({ writing: false, unsaved: false });
  });

  it('keeps a tick whose save failed on screen with a Save button, and saves it on retry', async () => {
    const store = world(note('Plan'));
    const panel = await mount(store);
    store.setOffline(true);

    await panel.click(panel.boxes()[0]);
    expect(panel.boxes()[0].checked).toBe(true);
    expect(panel.text()).toContain('Not saved yet. The network is down.');
    expect(ticks(stored(store))).toEqual([false, false]);
    expect(panel.lastReport()).toEqual({ writing: false, unsaved: true });

    store.setOffline(false);
    await panel.click(panel.button('Save'));
    expect(ticks(stored(store))).toEqual([true, false]);
    expect(panel.text()).not.toContain('Not saved');
    expect(panel.lastReport()).toEqual({ writing: false, unsaved: false });
  });

  it('applies Keep mine only to the stored note that was shown, then asks again about a newer one', async () => {
    const store = world(note('Plan'));
    const panel = await mount(store);
    await panel.type('My title');
    store.inner.write('n1', note('Agent title'));
    await panel.refocus();
    expect(panel.text()).toContain('changed elsewhere');
    expect(panel.title().value).toBe('My title');

    // A third edit arrives after the person was shown version 2.
    store.inner.write('n1', note('Agent title', [true, false]));
    await panel.click(panel.button('Keep mine'));

    expect(stored(store).version).toBe(3);
    expect(noteOf(stored(store)).title).toBe('Agent title');
    expect(store.inner.updates.filter((update) => update.accepted)).toHaveLength(0);
    // The person is shown the newer note and chooses again.
    expect(panel.text()).toContain('changed elsewhere');
    expect(panel.title().value).toBe('My title');
    await panel.click(panel.button('Keep mine'));
    expect(stored(store).version).toBe(4);
    expect(noteOf(stored(store)).title).toBe('My title');
  });

  it('does not offer to replace a stored note that is no longer a note, and keeps the text', async () => {
    const store = world(note('Plan'));
    const panel = await mount(store);
    await panel.type('My title');
    store.inner.write('n1', { schema: 'other.note/v1', title: 'Upgraded' });
    await panel.refocus();

    // The refreshed list cannot read it; the draft is the only copy of the person's text.
    expect(panel.title().value).toBe('My title');
    expect(panel.text()).toContain('The stored note cannot be read');
    await panel.click(panel.button('Save'));
    expect(panel.text()).toContain(`This is not a ${KIND} note`);
    expect(panel.title().value).toBe('My title');
    expect(stored(store).content).toEqual({ schema: 'other.note/v1', title: 'Upgraded' });
    expect(store.inner.updates.filter((update) => update.accepted)).toHaveLength(0);
  });

  it('keeps the draft of a note that vanished, and drops a note that had no draft', async () => {
    const store = world(note('First'), note('Second'));
    const panel = await mount(store);
    await panel.type('My title');
    store.hidden.add('n1').add('n2');
    await panel.refocus();

    expect(panel.title().value).toBe('My title');
    expect(panel.text()).toContain('no longer stored');
    expect(panel.text()).toContain('1 note');
    expect(panel.lastReport()).toEqual({ writing: false, unsaved: true });
  });

  it('ignores a list answer that predates a note the person just added', async () => {
    const store = world(note('First'));
    const panel = await mount(store);
    store.holding.add('list');

    await panel.refocus(); // a list is requested and held
    await panel.click(panel.button('New note'));
    expect(panel.text()).toContain('2 notes');
    store.release('list');
    await settle();
    store.release('list'); // the answer is read again because a note was added meanwhile
    await settle();

    expect(panel.text()).toContain('2 notes');
    expect(store.inner.listCalls.length).toBeGreaterThanOrEqual(3);
  });

  it('tells the editor about unsaved text from the first keystroke until it is stored', async () => {
    const store = world(note('Plan'));
    const panel = await mount(store);
    expect(panel.lastReport()).toEqual({ writing: false, unsaved: false });

    await panel.type('Plan B');
    expect(panel.lastReport()).toEqual({ writing: false, unsaved: true });
    expect(panel.text()).toContain('Not saved yet');

    await panel.blur();
    expect(panel.lastReport()).toEqual({ writing: false, unsaved: false });
    expect(noteOf(stored(store)).title).toBe('Plan B');
  });
});
