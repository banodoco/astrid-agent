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
 * gives the panel no documents surface being told so in one sentence. Recording is
 * its own view and is proved in `test_panel_record.test.tsx`.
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
  REHEARSE_AREA,
  NOTICE,
  PANEL,
  PANEL_KEY,
  PROBLEM,
  SCRIPT_VIEW,
  START,
  activateRecorder,
  blur,
  byText,
  choose,
  click,
  edited,
  field,
  find,
  mountPanel,
  sampleScript,
  seedScript,
  settle,
  storedScript,
  typeInto,
  words,
  type Mounted,
} from './panelHarness';
import { fakeDocuments } from './documentsFake';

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
    // The frame already names the panel, so the panel's own title is not repeated,
    // and the page itself is in the interface font rather than the host's serif.
    expect(words(PANEL)).not.toContain('Recorder');
    expect(find(PANEL).className).toContain('font-sans');
    // The host fills the page with this panel and looks for its first control. Left
    // to itself that is "New script", with the ring around it; the panel says which
    // element should answer instead, and it is the page, not a button.
    expect(document.activeElement?.tagName).toBe('MAIN');
    expect(document.activeElement?.getAttribute('data-autofocus')).toBe('true');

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

  it('opens on the script, with Record one tab along and nothing of it showing, and no button that does nothing', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript());
    mounted = mountPanel({ documents });
    await settle();

    // Recording is a view of its own: opening the panel shows the script, and neither the camera,
    // the microphone nor the takes are on the page until the person goes to Record.
    expect(find(SCRIPT_VIEW)).not.toBeNull();
    expect(document.querySelector('[data-testid="astrid-recorder-record"]')).toBeNull();
    expect(document.querySelector('video, audio')).toBeNull();
    expect(words(PANEL)).not.toMatch(/\b(takes?|turn on|microphone)\b/i);
    expect(byText('button', 'Record')).toHaveAttribute('type', 'button');
    for (const button of document.querySelectorAll<HTMLButtonElement>('button')) {
      expect(button.disabled).toBe(false);
    }
  });
});

describe('starting another script', () => {
  it('opens the start view on New script, creates nothing until asked, and goes back', async () => {
    const documents = fakeDocuments();
    seedScript(documents, { ...sampleScript(), title: 'Bench build' });
    mounted = mountPanel({ documents });
    await settle();
    expect(find(SCRIPT_VIEW)).not.toBeNull();

    click(byText('button', 'New script'));
    await settle();

    expect(find(START)).not.toBeNull();
    // Asking for a new script is not making one.
    expect((await documents.list('recorder.script', {})).items).toHaveLength(1);

    click(byText('button', 'Back to “Bench build”'));
    await settle();

    expect(find(SCRIPT_VIEW)).not.toBeNull();
    expect(words(SCRIPT_VIEW)).toContain('The bench');
    expect((await documents.list('recorder.script', {})).items).toHaveLength(1);
  });

  it('shows why a script could not be made, and keeps the pasted text', async () => {
    const documents = fakeDocuments();
    vi.spyOn(documents, 'create').mockRejectedValue(new Error('the server is not answering'));
    mounted = mountPanel({ documents });
    await settle();

    typeInto(field('Paste a script'), '# Bench\n\nOne line.');
    click(byText('button', 'Make script'));
    await settle();

    expect(words(PROBLEM)).toContain('the server is not answering');
    expect(field('Paste a script').value).toBe('# Bench\n\nOne line.');
    expect(byText('button', 'Try again')).not.toBeNull();
  });

  it('says the editor is not answering when nothing could be read, and keeps the detail quiet', async () => {
    const documents = fakeDocuments();
    vi.spyOn(documents, 'list').mockRejectedValue(new Error('the server is not answering'));
    mounted = mountPanel({ documents });
    await settle();

    expect(words(PROBLEM)).toContain('Astrid is not answering.');
    expect(words(PROBLEM)).toContain('the server is not answering');
    // Nothing is still pretending to load: the failure is the only thing said.
    expect(words(PANEL)).not.toMatch(/reading your scripts/i);
  });

  it('reads the rehearsal at full size when it fills the editor, and from the page rather than a button', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript(), 'document:one');
    mounted = mountPanel({ documents });
    await settle();

    click(byText('button', 'Rehearse'));
    expect(find(REHEARSE_AREA)).toHaveAttribute('data-size', 'sidebar');

    mounted.fullscreen();

    // The words are read from across a room, so everything in the view is a size
    // larger, and the keyboard starts on the rehearsal itself.
    expect(find(REHEARSE_AREA)).toHaveAttribute('data-size', 'full');
    expect(document.activeElement).toBe(find(REHEARSE_AREA));
  });
});

describe('choosing which script is open', () => {
  it('opens the most recently written script, and hides the ones put away', async () => {
    const documents = fakeDocuments();
    seedScript(documents, { ...sampleScript(), title: 'The older one' }, 'document:older');
    seedScript(documents, { ...sampleScript(), title: 'The newer one' }, 'document:newer');
    seedScript(
      documents,
      { ...sampleScript(), title: 'Put away', archived_at: '2026-12-30T00:00:00.000Z' },
      'document:archived',
    );
    mounted = mountPanel({ documents });
    await settle();

    expect(words(SCRIPT_VIEW)).toContain('The newer one');
    const picker = field('Script') as unknown as HTMLSelectElement;
    const offered = [...picker.options].map((option) => option.textContent);
    expect(offered).toEqual(['The newer one', 'The older one']);
  });

  it('keeps the person on a script with words that are not saved yet, and says why', async () => {
    const documents = fakeDocuments();
    seedScript(documents, { ...sampleScript(), title: 'The older one' }, 'document:older');
    seedScript(documents, { ...sampleScript(), title: 'The newer one' }, 'document:newer');
    mounted = mountPanel({ documents });
    await settle();

    vi.spyOn(documents, 'update').mockRejectedValue(new Error('the connection went away'));
    click(field('Line 1a'));
    typeInto(field('Line 1a'), 'The person wrote this.');
    blur(field('Line 1a'));
    await settle();

    choose(field('Script'), 'The older one');
    await settle();

    expect(words(NOTICE)).toMatch(/not been saved yet/i);
    expect(words(SCRIPT_VIEW)).toContain('The person wrote this.');
  });
});

describe('reading again', () => {
  it('reads the stored script when the panel is shown again', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript());
    mounted = mountPanel({ documents });
    await settle();

    mounted.show(false);
    const read = await storedScript(documents);
    documents.write(
      'document:script-1',
      edited(read, { op: 'edit-line', lineId: 'l1', patch: { text: 'The agent wrote this while it was closed.' } }),
    );
    mounted.show(true);
    await settle();

    expect(words(SCRIPT_VIEW)).toContain('The agent wrote this while it was closed.');
  });
});
