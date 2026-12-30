/**
 * What a person has typed and not yet stored: the words in a field being edited
 * and the text in a paste box.
 *
 * It lives above the views, in the session, keyed by document and item, so a
 * refresh, a change of view, or the item itself moving to another card or
 * being taken out by an agent cannot take the words with it. A draft leaves
 * only when the person commits it, discards it, or chooses the stored words;
 * until then it is counted as unsaved work and, when its item has gone, shown
 * where it can be copied.
 */
import { locateItem, type Script } from './script';

export type FieldKind = 'script' | 'card' | 'line' | 'pickup';

/** The item and field a draft belongs to, and what to call it. */
export interface FieldItem {
  readonly kind: FieldKind;
  readonly id: string;
  /** Which of the item's fields: a line has `text`, a card `title`. */
  readonly field: string;
}

/** The words in one field, from the moment it was opened until they are stored or discarded. */
export interface FieldDraft {
  readonly key: string;
  readonly documentId: string;
  readonly item: FieldItem;
  /** What the item is called, e.g. `Line 4b`. */
  readonly label: string;
  /** The stored words the field was opened on: what the person was looking at. */
  readonly started: string;
  readonly text: string;
  /** The stored words the person has been asked about, or `null` while nothing is asked. */
  readonly asking: string | null;
  /** Why the pack refused the words, shown with them. */
  readonly problems: readonly string[];
}

export interface Typed {
  /** Called after every change; returns the way to stop. */
  subscribe(listener: () => void): () => void;
  /** Changes whenever anything here does, for `useSyncExternalStore`. */
  version(): number;
  field(documentId: string, item: FieldItem): FieldDraft | undefined;
  /** Start a draft on the words as stored now. An open draft is left as it is. */
  open(documentId: string, item: FieldItem, label: string, started: string): void;
  type(draft: FieldDraft, text: string): void;
  /** Ask about the stored words `stored`, or stop asking with `null`. */
  ask(draft: FieldDraft, stored: string | null): void;
  say(draft: FieldDraft, problems: readonly string[]): void;
  close(draft: FieldDraft): void;
  /** Drafts of this document whose item is no longer in `script`. */
  orphans(documentId: string, script: Script): readonly FieldDraft[];
  /** Drafts of this document that wait on the person: a question asked, a refusal shown, or an item gone. */
  waiting(documentId: string, script: Script): readonly FieldDraft[];
  /** Whether anything is typed that is not stored: words that differ from where they began, or a paste. */
  unsaved(): boolean;
  /** The text in a paste box: `null` is the start view's. */
  paste(documentId: string | null): string;
  setPaste(documentId: string | null, text: string): void;
  /** Empty the box, but only if it still holds `sent`: whatever was typed since stays. */
  clearPaste(documentId: string | null, sent: string): void;
}

function keyOf(documentId: string, item: FieldItem): string {
  return `${documentId}\u0000${item.kind}:${item.id}:${item.field}`;
}

function pasteKey(documentId: string | null): string {
  return documentId === null ? '' : documentId;
}

export function createTyped(): Typed {
  const drafts = new Map<string, FieldDraft>();
  const pastes = new Map<string, string>();
  const listeners = new Set<() => void>();
  let version = 0;

  function changed(): void {
    version += 1;
    for (const listener of listeners) listener();
  }

  function replace(draft: FieldDraft, next: Partial<FieldDraft>): void {
    if (!drafts.has(draft.key)) return;
    drafts.set(draft.key, { ...drafts.get(draft.key)!, ...next });
    changed();
  }

  return {
    subscribe(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    version: () => version,
    field: (documentId, item) => drafts.get(keyOf(documentId, item)),

    open(documentId, item, label, started) {
      const key = keyOf(documentId, item);
      if (drafts.has(key)) return;
      drafts.set(key, { key, documentId, item, label, started, text: started, asking: null, problems: [] });
      changed();
    },
    type: (draft, text) => replace(draft, { text }),
    ask: (draft, stored) => replace(draft, { asking: stored }),
    say: (draft, problems) => replace(draft, { problems }),
    close(draft) {
      if (drafts.delete(draft.key)) changed();
    },

    orphans(documentId, script) {
      return [...drafts.values()].filter(
        (draft) =>
          draft.documentId === documentId &&
          draft.item.kind !== 'script' &&
          locateItem(script, draft.item.id)?.kind !== draft.item.kind,
      );
    },

    waiting(documentId, script) {
      const gone = new Set(this.orphans(documentId, script).map((draft) => draft.key));
      return [...drafts.values()].filter(
        (draft) =>
          draft.documentId === documentId && (draft.asking !== null || draft.problems.length > 0 || gone.has(draft.key)),
      );
    },

    unsaved() {
      for (const draft of drafts.values()) {
        if (draft.text !== draft.started || draft.asking !== null) return true;
      }
      for (const text of pastes.values()) if (text !== '') return true;
      return false;
    },

    paste: (documentId) => pastes.get(pasteKey(documentId)) ?? '',
    setPaste(documentId, text) {
      pastes.set(pasteKey(documentId), text);
      changed();
    },
    clearPaste(documentId, sent) {
      const key = pasteKey(documentId);
      if (pastes.get(key) !== sent) return;
      pastes.delete(key);
      changed();
    },
  };
}
