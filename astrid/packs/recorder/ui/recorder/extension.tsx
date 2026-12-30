import { createElement } from 'react';
import {
  defineExtension,
  type ContributionId,
  type ExtensionContext,
  type ExtensionId,
  type ExtensionPendingWorkService,
  type PanelRenderProps,
} from '@astrid/editor-sdk';
import { RecorderPanel } from './RecorderPanel';
import type { ScriptDocuments } from './records';
import { createServices, type RecorderOverrides, type RecorderServices } from './services';

/** Stable release identity; the bundled pack owner is `recorder`. */
export const RECORDER_EXTENSION_ID = 'haus.astrid.recorder';
export const RECORDER_PANEL_ID = 'recorder-panel';
export const RECORDER_PANEL_RENDER_ID = `${RECORDER_EXTENSION_ID}.panel`;

/**
 * The Recorder, as the editor loads it. `overrides` is for tests, which hand in
 * stand-ins for the camera, the disk and the clock; the editor takes the default.
 */
export function createRecorderExtension(overrides: RecorderOverrides = {}) {
  return defineExtension({
    manifest: {
      id: RECORDER_EXTENSION_ID as ExtensionId,
      version: '1.0.0',
      apiVersion: 1,
      label: 'Recorder',
      description: 'Script, rehearsal, recording and pickup panel for the Astrid editor.',
      contributions: [{
        id: RECORDER_PANEL_ID as ContributionId,
        kind: 'panel',
        label: 'Recorder',
        render: RECORDER_PANEL_RENDER_ID,
      }],
    },

    activate(ctx: ExtensionContext) {
      // Panel render props carry no documents surface and no project, so the panel
      // is handed two accessors instead, and calls them when it needs them: the
      // project is what a new script is stamped with, so it has to be the project
      // the editor has open at that moment, not the one it had at activation.
      // `recorder.script` documents are project-scoped, and the reader's snapshot
      // is `null` until the editor has a project — the panel says so rather than
      // guessing.
      const documents = (): ScriptDocuments | undefined => ctx.creative?.documents;
      const projectId = (): string | null => ctx.creative?.reader?.snapshot().projectId ?? null;
      // What is unsaved or being written is reported here, so the editor guards leaving.
      const pendingWork = (): ExtensionPendingWorkService | undefined => ctx.creative?.pendingWork;

      // The recording engine belongs to the editor session, not to the panel: hiding
      // the panel, going full screen or drawing it again must not stop a take. It is
      // made when the panel is first drawn, once, and stopped when the extension is.
      let services: RecorderServices | null = null;
      const recorderServices = (): RecorderServices => (services ??= createServices(ctx, overrides));

      // Return a React element rather than invoking the component: hooks and
      // local drafts belong to the host-retained panel instance, not activation.
      // Registration disposal is host-owned and removes this renderer on unload.
      const panelRegistration = ctx.ui.registerRenderer<PanelRenderProps>(
        RECORDER_PANEL_RENDER_ID,
        (props) => createElement(RecorderPanel, { ...props, documents, projectId, pendingWork, services: recorderServices }),
      );
      return {
        dispose() {
          panelRegistration.dispose();
          // A take under way is kept as partial, never discarded.
          void services?.engine.dispose();
        },
      };
    },
  });
}

export const recorderExtension = createRecorderExtension();

export default recorderExtension;
