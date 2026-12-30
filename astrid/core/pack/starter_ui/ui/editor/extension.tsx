/**
 * The pack's editor entry: it declares one panel and registers what renders it.
 *
 * The manifest is the file beside this one — the same file `astrid packs add` admits
 * — so this entry cannot export a manifest the editor did not admit.
 */
import { createElement } from 'react';
import { defineExtension, type ExtensionManifest, type PanelRenderProps } from '@astrid/editor-sdk';
import extensionManifest from './astrid-extension.json';
import { NotesPanel } from './NotesPanel';

/** Declared by this extension's `panel` contribution in astrid-extension.json. */
const NOTES_RENDER_ID = '__PACK_ID__.panel.notes';

export default defineExtension({
  // The object is JSON, so its id needs the brand the SDK type carries: the loader
  // compares this manifest with the admitted one field by field, not by type.
  manifest: extensionManifest as unknown as ExtensionManifest,

  activate(ctx) {
    // Return an element rather than calling the component: hooks and drafts belong to
    // the panel instance the host keeps, not to activation. Registration is disposed
    // with the extension.
    const registration = ctx.ui.registerRenderer<PanelRenderProps>(NOTES_RENDER_ID, (props) =>
      createElement(NotesPanel, {
        visible: props.visible,
        documents: ctx.creative.documents,
        pendingWork: ctx.creative.pendingWork,
      }),
    );
    return {
      dispose() {
        registration.dispose();
      },
    };
  },
});
