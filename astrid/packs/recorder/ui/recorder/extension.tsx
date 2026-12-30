import { createElement } from 'react';
import {
  defineExtension,
  type ContributionId,
  type ExtensionContext,
  type ExtensionId,
  type PanelRenderProps,
} from '@astrid/editor-sdk';
import { RecorderPanel } from './RecorderPanel';

/** Stable release identity; the bundled pack owner is `recorder`. */
export const RECORDER_EXTENSION_ID = 'haus.astrid.recorder';
export const RECORDER_PANEL_ID = 'recorder-panel';
export const RECORDER_PANEL_RENDER_ID = `${RECORDER_EXTENSION_ID}.panel`;

export const recorderExtension = defineExtension({
  manifest: {
    id: RECORDER_EXTENSION_ID as ExtensionId,
    version: '1.0.0',
    apiVersion: 1,
    label: 'Recorder',
    description: 'Script, rehearsal and pickup panel for the Astrid editor.',
    contributions: [{
      id: RECORDER_PANEL_ID as ContributionId,
      kind: 'panel',
      label: 'Recorder',
      render: RECORDER_PANEL_RENDER_ID,
    }],
  },

  activate(ctx: ExtensionContext) {
    // Panel render props carry no documents surface and no project, so both are
    // read off this context once, at activation: the panel keeps being handed the
    // same store for as long as it lives, instead of reaching into the session
    // on every render. `recorder.script` documents are project-scoped, so the
    // project comes from the reader's snapshot, and is `null` until the editor
    // has one — the panel says so rather than guessing.
    const documents = ctx.creative?.documents;
    const projectId = (): string | null => ctx.creative?.reader?.snapshot().projectId ?? null;

    // Return a React element rather than invoking the component: hooks and
    // local drafts belong to the host-retained panel instance, not activation.
    // Registration disposal is host-owned and removes this renderer on unload.
    const panelRegistration = ctx.ui.registerRenderer<PanelRenderProps>(
      RECORDER_PANEL_RENDER_ID,
      (props) => createElement(RecorderPanel, { ...props, documents, projectId }),
    );
    return {
      dispose() {
        panelRegistration.dispose();
      },
    };
  },
});

export default recorderExtension;
