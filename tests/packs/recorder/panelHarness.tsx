/**
 * Mounting the Recorder pack's own panel the way the editor does, and driving it
 * through the DOM.
 *
 * The pack is exercised as a person or an agent would meet it: the extension is
 * activated against an extension context, its declared renderer is mounted
 * through the editor's real panel host (so the docked slot, the full-screen
 * frame, and hiding the panel are the host's own behaviour), and every
 * interaction is a real DOM event on what was rendered. `ctx.creative` is stood
 * in for by `documentsFake`, which enforces versions the way the Runtime does.
 *
 * Test files must declare their own `vi.mock` for the video-editor runtime
 * context, because `vi.mock` is hoisted per file:
 *
 *   vi.mock('@/tools/video-editor/contexts/VideoEditorRuntimeContext.tsx', () => ({
 *     useOptionalVideoEditorRuntime: () => null,
 *   }));
 */
import { act, type ReactElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { vi } from 'vitest';
import type { ExtensionContext, PanelRenderProps, PanelScope, PanelVideoAdapter } from '@astrid/editor-sdk';
import { ExtensionPanelHost } from '@/tools/video-editor/runtime/ExtensionPanelHost';
import type { VideoEditorPanelDescriptor } from '@/tools/video-editor/runtime/extensionSurface';
import recorderExtension, {
  createRecorderExtension,
  RECORDER_EXTENSION_ID,
  RECORDER_PANEL_ID,
  RECORDER_PANEL_RENDER_ID,
} from '../../../astrid/packs/recorder/ui/recorder/extension';
import {
  SCRIPT_KIND,
  applyEdit,
  type Script,
  type ScriptCard,
  type ScriptEdit,
} from '../../../astrid/packs/recorder/ui/recorder/script';
import type { RecorderOverrides } from '../../../astrid/packs/recorder/ui/recorder/services';
import { fakeDocuments, type FakeDocuments } from './documentsFake';

export const PANEL_KEY = `${RECORDER_EXTENSION_ID}:${RECORDER_PANEL_ID}`;
export const PANEL = '[data-testid="astrid-recorder-panel"]';
export const START = '[data-testid="astrid-recorder-start"]';
export const SCRIPT_VIEW = '[data-testid="astrid-recorder-script"]';
export const REHEARSE = '[data-testid="astrid-recorder-rehearse"]';
export const PICKUPS_VIEW = '[data-testid="astrid-recorder-pickups"]';
export const CONFLICT = '[data-testid="astrid-recorder-conflict"]';
export const PROBLEM = '[data-testid="astrid-recorder-problem"]';
export const BROKEN = '[data-testid="astrid-recorder-broken"]';
export const IMPORT_PREVIEW = '[data-testid="astrid-recorder-import-preview"]';
export const IMPORT_LEFT_OUT = '[data-testid="astrid-recorder-import-left-out"]';
export const REHEARSE_AREA = '[data-testid="astrid-recorder-rehearse"]';
export const FULLSCREEN_BUTTON = '[aria-label="Full screen Recorder"]';
export const EXIT_BUTTON = '[aria-label="Back to sidebar"]';
export const SAVE_WORD = '[data-testid="astrid-recorder-save"]';
export const NOTICE = '[data-testid="astrid-recorder-notice"]';
export const TEXT_CONFLICT = '[data-testid="astrid-recorder-text-conflict"]';
export const POSITION = '[data-testid="rehearse-position"]';
export const ELAPSED = '[data-testid="rehearse-elapsed"]';

/** Who and where the editor reports when a test says nothing else. */
const SCOPE: PanelScope = { person: 'person-1', workspace: 'workspace-1', project: 'project-1' };

export type Renderer = (props: PanelRenderProps) => unknown;

/** Activate the pack against a context that only offers `ui`, to see what it registers. */
export function activateRecorder(): { readonly renderers: Map<string, Renderer>; dispose(): void } {
  const renderers = new Map<string, Renderer>();
  const ctx = {
    ui: {
      registerRenderer: (renderId: string, renderer: Renderer) => {
        renderers.set(renderId, renderer);
        return { dispose: () => renderers.delete(renderId) };
      },
    },
  } as unknown as ExtensionContext;
  const activation = recorderExtension.activate?.(ctx);
  return { renderers, dispose: () => activation?.dispose() };
}

export interface MountOptions {
  /** The documents surface the panel is handed; a fresh stand-in by default. */
  readonly documents?: FakeDocuments;
  /** What the reader reports as the project, or `null` for an editor that has not got one. */
  readonly projectId?: string | null;
  /** False for an editor that gives the panel no documents surface at all. */
  readonly withDocuments?: boolean;
  /** False to mount the panel hidden, as a closed sidebar is. */
  readonly visible?: boolean;
  /** Stand-ins for the camera, the disk and the devices list; the pack's own engine is used without them. */
  readonly recorder?: RecorderOverrides;
  /** Who the editor says is signed in and which project is open; `null` for an editor that has verified none. */
  readonly scope?: PanelScope | null;
  /** The project the editor has open now, read at each call, for a test that changes it. */
  readonly project?: () => string | null;
  /** What the editor's video adapter offers the panel: `importMedia` and `placeMedia`, each optional. */
  readonly video?: Pick<PanelVideoAdapter, 'importMedia' | 'placeMedia'>;
}

export interface Mounted {
  readonly documents: FakeDocuments;
  /** Every pending-work state the panel reported to the editor, in order. */
  readonly reports: readonly { readonly writing: boolean; readonly unsaved: boolean }[];
  /** Show or hide the panel without unmounting it, as the dock does. */
  show(visible: boolean): void;
  /** Enter the host's full-screen frame. */
  fullscreen(): void;
  /** Leave it again. */
  exitFullscreen(): void;
  /** Draw the panel again from nothing, as the editor does when it rebuilds the dock; the extension stays. */
  remount(): void;
  unmount(): void;
}

/**
 * Mount the pack's panel. The context is the host's contract: `ui` is where the
 * pack registers its renderer, and `creative.documents` is the surface
 * `records.ts` reads and writes.
 */
export function mountPanel(options: MountOptions = {}): Mounted {
  const documents = options.documents ?? fakeDocuments();
  const projectId = options.projectId === undefined ? 'project-1' : options.projectId;
  const renderers = new Map<string, Renderer>();
  const reports: { writing: boolean; unsaved: boolean }[] = [];
  const ctx = {
    ui: {
      registerRenderer: (renderId: string, renderer: Renderer) => {
        renderers.set(renderId, renderer);
        return { dispose: () => renderers.delete(renderId) };
      },
    },
    ...(options.withDocuments === false
      ? {}
      : {
          creative: {
            documents,
            reader: { snapshot: () => ({ projectId: options.project?.() ?? projectId }) },
            pendingWork: { report: (state: { writing: boolean; unsaved: boolean }) => reports.push({ ...state }) },
          },
        }),
  } as unknown as ExtensionContext;

  const extension = options.recorder === undefined ? recorderExtension : createRecorderExtension(options.recorder);
  const activation = extension.activate?.(ctx);
  const render = (props: PanelRenderProps): ReactElement => {
    const renderer = renderers.get(RECORDER_PANEL_RENDER_ID);
    if (!renderer) throw new Error('the recorder pack registered no panel renderer');
    return renderer(props) as ReactElement;
  };
  const panel: VideoEditorPanelDescriptor = {
    id: RECORDER_PANEL_ID,
    extensionId: RECORDER_EXTENSION_ID,
    renderId: RECORDER_PANEL_RENDER_ID,
    label: 'Recorder',
    placement: 'asset-panel',
    render,
  };

  const container = document.createElement('div');
  document.body.append(container);
  const root: Root = createRoot(container);
  const state = { visible: options.visible !== false, fullscreen: null as string | null, drawn: 0 };
  const scope =
    options.scope === null ? undefined : (options.scope ?? (options.recorder === undefined ? undefined : SCOPE));

  function draw(): void {
    act(() => {
      root.render(
        <ExtensionPanelHost
          key={state.drawn}
          panels={[panel]}
          visiblePanelKeys={state.visible ? new Set([PANEL_KEY]) : new Set()}
          scope={scope}
          {...(options.video === undefined ? {} : { video: options.video as PanelVideoAdapter })}
          fullscreenPanelKey={state.fullscreen}
          onFullscreenPanelKeyChange={(key) => {
            state.fullscreen = key;
            draw();
          }}
        />,
      );
    });
  }

  draw();

  return {
    documents,
    reports,
    show(visible) {
      state.visible = visible;
      draw();
    },
    fullscreen() {
      click(FULLSCREEN_BUTTON);
    },
    exitFullscreen() {
      click(EXIT_BUTTON);
    },
    remount() {
      state.drawn += 1;
      draw();
    },
    unmount() {
      act(() => root.unmount());
      container.remove();
      activation?.dispose();
    },
  };
}

/** Every element matching a selector, in document order. */
export function all(selector: string): HTMLElement[] {
  return [...document.querySelectorAll<HTMLElement>(selector)];
}

/** The one element matching a selector, or a failure naming what was looked for. */
export function find(selector: string): HTMLElement {
  const found = document.querySelector<HTMLElement>(selector);
  if (found === null) throw new Error(`no ${selector} in what was rendered`);
  return found;
}

/** The one element matching a selector whose text reads exactly this. */
export function byText(selector: string, text: string): HTMLElement {
  const found = all(selector).filter((candidate) => (candidate.textContent ?? '').trim() === text);
  if (found.length !== 1) {
    throw new Error(`expected one ${selector} reading "${text}", found ${found.length}`);
  }
  return found[0]!;
}

/** The one element inside a piece of the panel whose text reads exactly this. */
export function inside(root: HTMLElement, selector: string, text: string): HTMLElement {
  const found = [...root.querySelectorAll<HTMLElement>(selector)].filter(
    (candidate) => (candidate.textContent ?? '').trim() === text,
  );
  if (found.length !== 1) {
    throw new Error(`expected one ${selector} reading "${text}" inside it, found ${found.length}`);
  }
  return found[0]!;
}

/** A field, named the way a person finds it: by its own name, or by its label. */
export function field(label: string): HTMLInputElement | HTMLTextAreaElement {
  const named = document.querySelector<HTMLElement>(`[aria-label="${label}"]`);
  if (named !== null) return named as HTMLInputElement;
  const caption = all('label').find((candidate) => (candidate.textContent ?? '').trim() === label);
  const id = caption?.getAttribute('for') ?? null;
  const byCaption = id === null ? null : document.getElementById(id);
  if (byCaption === null || byCaption === undefined) {
    throw new Error(`no field called "${label}" in what was rendered`);
  }
  return byCaption as HTMLInputElement;
}

function target(node: HTMLElement | string): HTMLElement {
  return typeof node === 'string' ? find(node) : node;
}

export function click(node: HTMLElement | string): void {
  const button = target(node);
  act(() => {
    button.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
  });
}

/** Put words in a field the way typing does, so React's own value tracking follows. */
export function typeInto(node: HTMLElement | string, text: string): void {
  const input = target(node) as HTMLInputElement | HTMLTextAreaElement;
  const prototype = input.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(prototype, 'value')?.set;
  act(() => {
    setter?.call(input, text);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

/** Commit an in-place edit by leaving the field, as clicking away does. */
export function blur(node: HTMLElement | string): void {
  const input = target(node);
  act(() => {
    input.dispatchEvent(new FocusEvent('focusout', { bubbles: true }));
  });
}

export function focus(node: HTMLElement | string): void {
  const element = target(node);
  act(() => {
    element.focus();
  });
}

/** Press a key where the focus is, or on a given element. */
export function press(
  key: string,
  options: { readonly target?: HTMLElement | string; readonly meta?: boolean; readonly shift?: boolean } = {},
): void {
  const node =
    options.target === undefined
      ? (document.activeElement as HTMLElement | null) ?? document.body
      : target(options.target);
  act(() => {
    node.dispatchEvent(
      new KeyboardEvent('keydown', {
        key,
        bubbles: true,
        cancelable: true,
        metaKey: options.meta === true,
        shiftKey: options.shift === true,
      }),
    );
  });
}

/** Pick an option in a select by the words on it, as a person does. */
export function choose(node: HTMLElement | string, option: string): void {
  const select = target(node) as HTMLSelectElement;
  const found = [...select.options].find((candidate) => (candidate.textContent ?? '').trim() === option);
  if (found === undefined) throw new Error(`no option reading "${option}"`);
  act(() => {
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')?.set?.call(select, found.value);
    select.dispatchEvent(new Event('change', { bubbles: true }));
  });
}

/** The window coming back to the front, which is when the panel re-reads. */
export function windowFocus(): void {
  act(() => {
    window.dispatchEvent(new Event('focus'));
  });
}

/** Hand a file to a file input, as the picker does. */
export function chooseFile(node: HTMLElement | string, name: string, contents: string): void {
  const input = target(node) as HTMLInputElement;
  const file = new File([contents], name, { type: 'application/json' });
  Object.defineProperty(input, 'files', { configurable: true, value: [file] });
  act(() => {
    input.dispatchEvent(new Event('change', { bubbles: true }));
  });
}

/** Move a faked clock on, with everything the panel does about it flushed. */
export function advance(milliseconds: number): void {
  act(() => {
    vi.advanceTimersByTime(milliseconds);
  });
}

/** Let everything the panel has queued up — reads, saves, re-renders — finish. */
export async function settle(times = 16): Promise<void> {
  await act(async () => {
    for (let turn = 0; turn < times; turn += 1) await Promise.resolve();
  });
}

/** The words on screen, with runs of whitespace flattened. */
export function words(node: HTMLElement | string): string {
  return (target(node).textContent ?? '').replace(/\s+/g, ' ').trim();
}

/** The script the project holds: the one named, or the only one there is. */
export async function storedScript(documents: FakeDocuments, documentId?: string): Promise<Script> {
  if (documentId !== undefined) {
    const document = documents.stored(documentId);
    if (document === undefined) throw new Error(`nothing is stored at ${documentId}`);
    return document.content as Script;
  }
  const page = await documents.list(SCRIPT_KIND, { limit: 10 });
  if (page.items.length !== 1) throw new Error(`expected one stored script, found ${page.items.length}`);
  return page.items[0]!.content as Script;
}

/** Put a script in the project the way another writer would, before the panel reads. */
export function seedScript(documents: FakeDocuments, script: Script, documentId = 'document:script-1'): Script {
  documents.seed(documentId, SCRIPT_KIND, script);
  return script;
}

/** The script with one edit applied, for building the state a test needs. */
export function edited(script: Script, ...edits: readonly ScriptEdit[]): Script {
  return edits.reduce<Script>((current, edit) => applyEdit(current, edit), script);
}

/** A small script to aim the panel at: two cards, three lines, no pickups. */
export function sampleScript(): Script {
  const cards: ScriptCard[] = [
    {
      id: 'c1',
      label: '1',
      title: 'The bench',
      lines: [
        { id: 'l1', label: '1a', text: 'This bench has been here for years.' },
        { id: 'l2', label: '1b', text: 'The vice came with it.' },
      ],
      points: [{ id: 'p1', text: 'Land the word years.', emphasis: 'years' }],
      direction: 'Steady, no hurry.',
      target_seconds: 8,
      visual: { note: 'Wide view of the bench', media: null, from: null, to: null },
    },
    {
      id: 'c2',
      label: '2',
      title: 'The vice',
      lines: [{ id: 'l3', label: '2a', text: 'It opens wider than it looks.' }],
      points: [],
      direction: null,
      target_seconds: 5,
      visual: null,
    },
  ];
  return {
    schema: 'recorder.script/v1',
    subject: { kind: 'project', id: 'project-1' },
    title: 'Bench build',
    cards,
    pickups: [],
    archived_at: null,
  };
}
