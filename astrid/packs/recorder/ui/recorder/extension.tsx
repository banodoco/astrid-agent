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
    description: 'Script, rehearsal, take and pickup panel for the Astrid editor.',
    contributions: [{
      id: RECORDER_PANEL_ID as ContributionId,
      kind: 'panel',
      label: 'Recorder',
      render: RECORDER_PANEL_RENDER_ID,
    }],
  },

  activate(ctx: ExtensionContext) {
    // Return a React element rather than invoking the component: hooks and
    // local drafts belong to the host-retained panel instance, not activation.
    // Registration disposal is host-owned and removes this renderer on unload.
    const panelRegistration = ctx.ui.registerRenderer<PanelRenderProps>(
      RECORDER_PANEL_RENDER_ID,
      (props) => createElement(RecorderPanel, props),
    );
    return {
      dispose() {
        panelRegistration.dispose();
      },
    };
  },
});

export default recorderExtension;
