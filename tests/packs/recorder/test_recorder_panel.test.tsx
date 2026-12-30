// @vitest-environment jsdom
/**
 * The Recorder pack's panel contribution, as the editor mounts it.
 *
 * Astrid has no JavaScript runner, so this pack's tests run through astrid-app's
 * checkout lane wrapper (`src/tools/video-editor/runtime/recorderPack.test.ts`)
 * with `ASTRID_CHECKOUT` set to this checkout. The pack is driven the way the
 * host drives it: activation against an extension context, the renderer its
 * manifest declares, and the editor's panel host for the docked slot, full
 * screen and hiding the panel.
 *
 * What is proved here is the shell: one declared panel, a start view that offers
 * what the pack can actually do, the host's full-screen frame, and an editor that
 * gives the panel no documents surface being told so in one sentence. There is no
 * recording in this version, and nothing on screen offers or promises any.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import recorderExtension, {
  RECORDER_EXTENSION_ID,
  RECORDER_PANEL_ID,
  RECORDER_PANEL_RENDER_ID,
} from '../../../astrid/packs/recorder/ui/recorder/extension';
import {
  FULLSCREEN_BUTTON,
  EXIT_BUTTON,
  PANEL,
  PANEL_KEY,
  START,
  activateRecorder,
  find,
  mountPanel,
  settle,
  words,
  type Mounted,
} from './panelHarness';

vi.mock('@/tools/video-editor/contexts/VideoEditorRuntimeContext.tsx', () => ({
  useOptionalVideoEditorRuntime: () => null,
}));

let mounted: Mounted | null = null;

afterEach(() => {
  mounted?.unmount();
  mounted = null;
});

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

  it('starts a project with no script on the two ways to write one', async () => {
    mounted = mountPanel();
    await settle();

    const panel = find(PANEL);
    expect(panel).not.toHaveAttribute('data-fullscreen');
    expect(find('[data-panel-key]')).toHaveAttribute('data-panel-key', PANEL_KEY);
    expect(document.querySelector('[role="dialog"]')).toBeNull();

    const start = words(START);
    expect(start).toContain('Paste a script');
    expect(start).toContain('Make script');
    expect(start).toContain('Import cue files');
    expect(start).toMatch(/pickups/i);
    expect(start).toMatch(/your agent can write this script too/i);
    expect(words(PANEL)).toContain('New script');
  });

  it('enters full screen from the panel and exits back to its own slot', async () => {
    mounted = mountPanel();
    await settle();
    const node = find('[data-panel-node]');
    expect(document.querySelector('[role="dialog"]')).toBeNull();

    mounted.fullscreen();

    // Full screen is the host's state: the panel's node moves into the frame and
    // the panel is told, so it does not offer its own control twice.
    const dialog = find('[role="dialog"]');
    expect(dialog).toHaveAttribute('aria-label', 'Recorder');
    expect(dialog.contains(node)).toBe(true);
    expect(find(PANEL)).not.toBeNull();
    expect(document.querySelector(FULLSCREEN_BUTTON)).toBeNull();
    expect(find('[data-panel-key]')).toHaveAttribute('data-fullscreen', 'true');
    expect(words(START)).toContain('Paste a script');

    mounted.exitFullscreen();

    expect(document.querySelector('[role="dialog"]')).toBeNull();
    expect(find('[data-panel-node]')).toBe(node);
    expect(find('[data-panel-key]')).toHaveAttribute('data-panel-key', PANEL_KEY);
    expect(document.querySelector(FULLSCREEN_BUTTON)).not.toBeNull();
  });

  it('says in one sentence when the editor hands it nowhere to keep scripts', async () => {
    mounted = mountPanel({ withDocuments: false });
    await settle();

    expect(words(PANEL)).toContain('has not given the Recorder anywhere to keep scripts');
    expect(document.querySelector(START)).toBeNull();
    expect(words(PANEL)).not.toContain('New script');
  });

  it('offers no camera, microphone or take, and no button that does nothing', async () => {
    mounted = mountPanel();
    await settle();

    // The words a recording promise would use. "Recorded" and "Reopen" belong to
    // pickups — a decision about one line — and are not that promise.
    const promise = /\b(camera|webcam|microphone|mic|takes?|timeline|recording|start recording)\b/i;
    expect(words(PANEL)).not.toMatch(promise);
    for (const button of document.querySelectorAll<HTMLButtonElement>('button')) {
      expect(button.disabled).toBe(false);
    }
  });
});
