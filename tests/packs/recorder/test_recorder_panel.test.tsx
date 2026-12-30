// @vitest-environment jsdom
/**
 * Recorder pack panel tests.
 *
 * Astrid has no JavaScript runner, so this pack's tests run through astrid-app's
 * checkout lane wrapper (`src/tools/video-editor/runtime/recorderPack.test.ts`)
 * with `ASTRID_CHECKOUT` set to this checkout. The pack is driven the way the
 * host drives it: activation against an extension context, the renderer its
 * manifest declares, and the editor's panel host for full screen.
 *
 * Imports are the app's aliases and the runner only: this file lives outside the
 * app tree, where bare packages other than those two do not resolve. Tests may
 * deep-import host internals (extension-author-contract §12.9); the pack's own
 * code may not, and does not.
 */
import { act, useState, type ReactElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ExtensionContext, PanelRenderProps } from '@astrid/editor-sdk';
import { ExtensionPanelHost } from '@/tools/video-editor/runtime/ExtensionPanelHost';
import type { VideoEditorPanelDescriptor } from '@/tools/video-editor/runtime/extensionSurface';
import recorderExtension, {
  RECORDER_EXTENSION_ID,
  RECORDER_PANEL_ID,
  RECORDER_PANEL_RENDER_ID,
} from '../../../astrid/packs/recorder/ui/recorder/extension';

vi.mock('@/tools/video-editor/contexts/VideoEditorRuntimeContext.tsx', () => ({
  useOptionalVideoEditorRuntime: () => null,
}));

type Renderer = (props: PanelRenderProps) => unknown;

const PANEL_KEY = `${RECORDER_EXTENSION_ID}:${RECORDER_PANEL_ID}`;
const FULLSCREEN_BUTTON = '[aria-label="Full screen Recorder"]';
const EXIT_BUTTON = '[aria-label="Back to sidebar"]';

/** Latest props the panel rendered with, for the host-owned parts of the contract. */
let seen: PanelRenderProps | undefined;
let mounted: { container: HTMLElement; root: Root } | null = null;

/** Mount into the document, as the dock does: panel content is portalled, not local. */
function mount(element: ReactElement): void {
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  mounted = { container, root };
  act(() => { root.render(element); });
}

function find(selector: string): HTMLElement {
  const element = document.querySelector<HTMLElement>(selector);
  if (!element) throw new Error(`no ${selector} in the rendered panel`);
  return element;
}

function click(selector: string): void {
  const element = find(selector);
  act(() => { element.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true })); });
}

afterEach(() => {
  if (mounted) act(() => mounted!.root.unmount());
  mounted?.container.remove();
  mounted = null;
  seen = undefined;
});

/** The host context the pack may use, recording what it registers. */
function activateRecorder() {
  const renderers = new Map<string, Renderer>();
  const ctx = {
    ui: {
      registerRenderer: (renderId: string, renderer: Renderer) => {
        renderers.set(renderId, renderer);
        return { dispose: () => renderers.delete(renderId) };
      },
    },
  } as unknown as ExtensionContext;
  const handle = recorderExtension.activate?.(ctx);
  const panelRenderer = () => {
    const renderer = renderers.get(RECORDER_PANEL_RENDER_ID);
    if (!renderer) throw new Error('the recorder pack registered no panel renderer');
    return renderer;
  };
  return { renderers, panelRenderer, dispose: () => handle?.dispose() };
}

function panelDescriptor(renderer: Renderer): VideoEditorPanelDescriptor {
  return {
    id: RECORDER_PANEL_ID,
    extensionId: RECORDER_EXTENSION_ID,
    renderId: RECORDER_PANEL_RENDER_ID,
    label: 'Recorder',
    placement: 'asset-panel',
    render: (props) => {
      seen = props;
      return renderer(props) as ReactElement;
    },
  };
}

/** Owns the full-screen key the way the dock does, so enter and exit are real state. */
function Host({ panel }: { panel: VideoEditorPanelDescriptor }) {
  const [active, setActive] = useState<string | null>(null);
  return (
    <ExtensionPanelHost
      panels={[panel]}
      visiblePanelKeys={new Set([PANEL_KEY])}
      fullscreenPanelKey={active}
      onFullscreenPanelKeyChange={setActive}
    />
  );
}

describe('recorder pack panel', () => {
  it('declares one Recorder panel and registers its renderer while active', () => {
    expect(recorderExtension.manifest.id).toBe(RECORDER_EXTENSION_ID);
    expect(recorderExtension.manifest.contributions).toEqual([
      expect.objectContaining({
        id: RECORDER_PANEL_ID,
        kind: 'panel',
        label: 'Recorder',
        render: RECORDER_PANEL_RENDER_ID,
      }),
    ]);

    const activation = activateRecorder();
    expect([...activation.renderers.keys()]).toEqual([RECORDER_PANEL_RENDER_ID]);

    activation.dispose();
    expect(activation.renderers.size).toBe(0);
  });

  it('renders its quiet empty state in the docked slot', () => {
    const activation = activateRecorder();
    mount(<Host panel={panelDescriptor(activation.panelRenderer())} />);

    const panel = find('[data-testid="astrid-recorder-panel"]');
    expect(panel).not.toHaveAttribute('data-fullscreen');
    expect(find('[data-testid="astrid-recorder-empty-state"]').textContent)
      .toContain('Nothing recorded yet');
    expect(find('[data-testid="astrid-recorder-panel"]').textContent).toMatch(/script tool/i);
    expect(seen?.visible).toBe(true);
    expect(seen?.fullscreen?.active).toBe(false);
    expect(find('[data-panel-key]')).toHaveAttribute('data-panel-key', PANEL_KEY);
    expect(document.querySelector('[role="dialog"]')).toBeNull();
  });

  it('enters full screen from the panel and exits back to its own slot', () => {
    const activation = activateRecorder();
    mount(<Host panel={panelDescriptor(activation.panelRenderer())} />);
    const node = find('[data-panel-node]');
    expect(document.querySelector('[role="dialog"]')).toBeNull();

    click(FULLSCREEN_BUTTON);

    // Full screen is the host's state: the panel's node moves into the frame and
    // the panel is told, so it does not offer its own control twice.
    const dialog = find('[role="dialog"]');
    expect(dialog).toHaveAttribute('aria-label', 'Recorder');
    expect(dialog.contains(node)).toBe(true);
    expect(seen?.fullscreen?.active).toBe(true);
    expect(find('[data-testid="astrid-recorder-panel"]')).not.toBeNull();
    expect(document.querySelector(FULLSCREEN_BUTTON)).toBeNull();
    expect(find('[data-testid="astrid-recorder-empty-state"]').textContent)
      .toContain('Nothing recorded yet');
    expect(find('[data-panel-key]')).toHaveAttribute('data-fullscreen', 'true');

    click(EXIT_BUTTON);

    expect(document.querySelector('[role="dialog"]')).toBeNull();
    expect(seen?.fullscreen?.active).toBe(false);
    expect(find('[data-panel-node]')).toBe(node);
    expect(find('[data-panel-key]')).toHaveAttribute('data-panel-key', PANEL_KEY);
    expect(document.querySelector(FULLSCREEN_BUTTON)).not.toBeNull();
  });
});
