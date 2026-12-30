/**
 * A small in-memory stand-in for the Recorder's document surface, with the
 * Runtime's own semantics:
 *
 * - `get` throws `{status: 404}` for a document that is not there;
 * - `create` starts at version 1 and refuses a taken id with `{status: 409}`;
 * - `update` refuses a caller that sends anything but the stored version with
 *   `{status: 409}` — the check a concurrent editor runs into;
 * - `list` never returns more than 50 documents in a page, however many are
 *   asked for, so a caller that forgets to follow `next_cursor` loses scripts.
 *
 * It also records what it was asked to do, so a test can prove which version a
 * save sent and that a refused write left the document alone.
 */
import type { CreativeProjectDocument, ProjectDocumentSurface } from '@astrid/editor-sdk';

export interface FakeUpdate {
  readonly documentId: string;
  readonly expectedVersion: number;
  readonly content: unknown;
  readonly accepted: boolean;
}

export interface FakeDocuments extends ProjectDocumentSurface {
  /** Every update the surface saw, accepted or refused, in order. */
  readonly updates: readonly FakeUpdate[];
  /** Every list call, as `<kind>@<offset>`, so a test can see the paging. */
  readonly listCalls: readonly string[];
  /** Put a document there without going through the surface, as another client would. */
  seed(documentId: string, kind: string, content: unknown): CreativeProjectDocument;
  /** Another writer changes a document and moves its version on. */
  write(documentId: string, content: unknown): CreativeProjectDocument;
  /** What is stored now, or `undefined`. */
  stored(documentId: string): CreativeProjectDocument | undefined;
}

export function fakeDocuments(options: { page?: number; projectId?: string } = {}): FakeDocuments {
  const pageSize = options.page ?? 50;
  const projectId = options.projectId ?? 'project-1';
  const documents = new Map<string, CreativeProjectDocument>();
  const listeners = new Set<() => void>();
  const updates: FakeUpdate[] = [];
  const listCalls: string[] = [];
  let serial = 0;

  const httpError = (status: number, message: string): Error =>
    Object.assign(new Error(message), { status });
  const notify = (): void => {
    for (const listener of listeners) listener();
  };
  const put = (
    documentId: string,
    kind: string,
    content: unknown,
    version: number,
  ): CreativeProjectDocument => {
    serial += 1;
    const at = new Date(Date.UTC(2026, 11, 30, 12, 0, serial)).toISOString();
    const document: CreativeProjectDocument = {
      document_id: documentId,
      project_id: projectId,
      kind,
      content,
      version,
      created_at: at,
      updated_at: at,
    };
    documents.set(documentId, document);
    return document;
  };

  return {
    updates,
    listCalls,

    async list(kind, page) {
      const offset = page?.cursor ? Number(page.cursor) : 0;
      const size = Math.min(page?.limit ?? pageSize, pageSize);
      const items = [...documents.values()].filter((document) => document.kind === kind);
      listCalls.push(`${kind}@${offset}`);
      const next = offset + size < items.length ? String(offset + size) : null;
      return { items: items.slice(offset, offset + size), next_cursor: next };
    },

    async get(documentId) {
      const document = documents.get(documentId);
      if (!document) throw httpError(404, `document ${documentId} is not here`);
      return document;
    },

    async create(kind, content, documentId) {
      const id = documentId ?? `document:${++serial}`;
      if (documents.has(id)) throw httpError(409, `document ${id} is already here`);
      const document = put(id, kind, content, 1);
      notify();
      return document;
    },

    async update(documentId, content, expectedVersion) {
      const document = documents.get(documentId);
      if (!document) throw httpError(404, `document ${documentId} is not here`);
      const accepted = document.version === expectedVersion;
      updates.push({ documentId, expectedVersion, content, accepted });
      if (!accepted) {
        throw httpError(409, `version ${expectedVersion} is stale (now ${document.version})`);
      }
      const next = put(documentId, document.kind, content, document.version + 1);
      notify();
      return next;
    },

    onChange(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },

    seed(documentId, kind, content) {
      return put(documentId, kind, content, 1);
    },

    write(documentId, content) {
      const document = documents.get(documentId);
      if (!document) throw new Error(`document ${documentId} is not here`);
      return put(documentId, document.kind, content, document.version + 1);
    },

    stored(documentId) {
      return documents.get(documentId);
    },
  };
}
