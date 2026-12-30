"""Basic pack CLI handlers: validate, new, list, status.

Extracted from ``astrid/core/pack/cli.py``.
Contains ``cmd_validate``, ``cmd_new``, ``cmd_list`` and their supporting
helpers plus the ``_handle_*`` wrappers used by ``build_parser``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import yaml

from astrid.core.contracts.errors import AstridError
from astrid.core.pack import (
    PackDefinition,
    PackValidationError,
    discover_packs,
    packs_root,
)
from astrid.core.pack.install import _with_violations
from astrid.core.pack.loader import scan_packs
from astrid.core.pack.personal import resolve_personal_packs_root
from astrid.core.pack.validate import (
    is_first_party_packs_root_candidate,
    validate_first_party_packs_root,
    validate_first_party_packs_root_report,
    validate_pack,
    validate_pack_roots,
)
from astrid.pack_extensions import (
    extension_problem_lines,
    resolve_point,
    scaffold_contribution,
    validate_root_extensions,
)

from ._cli_shared import _TAXONOMY_FIELDS, _pack_payload

# Must match the pack_id pattern in _defs.json: lowercase, digits, underscore
_PACK_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")

_SKILL_MD_STUB = """---
name: {pack_id}
description: Use this pack for {pack_name} tasks.
---

# {pack_name}

Use the declared pack surface for this task. Add supporting guidance beside
this file and link to it with a normal relative Markdown link.

## Start here

See [the authoring reference](references/guide.md) and the [input template](templates/input.json).
"""

_STARTER_PROFILES = {
    "standalone": "standalone",
    "wrapper": "wrapper",
    "nested": "nested",
}
_STARTER_ROLES = ("action", "ui", "rendering", "shared")
_DEFAULT_STARTER_ROLES = ("action",)


# Shared stderr sink for non-fatal warnings and diagnostics.
def _eprint(*args: object) -> None:
    print(*args, file=sys.stderr)


def _pack_id_is_valid(pack_id: str) -> bool:
    """Check that a pack id matches the v1 schema pattern."""
    return bool(_PACK_ID_RE.fullmatch(pack_id))


def _normalise_starter(starter: str) -> str:
    try:
        return _STARTER_PROFILES[starter.strip().lower()]
    except KeyError as exc:
        options = ", ".join(sorted({"standalone", "wrapper", "nested"}))
        raise AstridError(
            f"packs new: unknown starter {starter!r}; choose one of: {options}",
            valid_options=["standalone", "wrapper", "nested"],
            recovery_command="Choose --starter standalone, --starter wrapper, or --starter nested",
        ) from exc


def _normalise_starter_roles(roles: tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    selected = tuple(roles or _DEFAULT_STARTER_ROLES)
    normalized: list[str] = []
    for role in selected:
        value = role.strip().lower()
        if value not in _STARTER_ROLES:
            raise AstridError(
                f"packs new: unknown role {role!r}; choose from: {', '.join(_STARTER_ROLES)}",
                valid_options=list(_STARTER_ROLES),
                recovery_command="Choose one or more --role action|ui|rendering|shared values",
            )
        if value not in normalized:
            normalized.append(value)
    return tuple(normalized)


# The manifest fields a person edits by hand. PyYAML writes a plain scalar that
# folds at eighty columns and stops being YAML the moment an edit introduces
# ": " — a colon is the whole reason these are written single-quoted instead.
_EDITABLE_SCALAR_KEYS = frozenset({"name", "description", "purpose", "summary"})


class _QuotedScalar(str):
    """A manifest scalar written single-quoted, so an edit cannot break the file."""


class _ManifestDumper(yaml.SafeDumper):
    """The dumper behind ``pack.yaml``, which quotes the fields people edit."""


_ManifestDumper.add_representer(
    _QuotedScalar, lambda dumper, data: dumper.represent_scalar("tag:yaml.org,2002:str", str(data), style="'")
)


def _quote_editable_scalars(value: Any) -> Any:
    """Wrap each editable manifest scalar, leaving every other value as written."""
    if isinstance(value, dict):
        return {
            key: _QuotedScalar(item)
            if isinstance(item, str) and key in _EDITABLE_SCALAR_KEYS
            else _quote_editable_scalars(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_quote_editable_scalars(item) for item in value]
    return value


def _manifest_yaml(manifest: dict[str, Any]) -> str:
    """Render one scaffolded ``pack.yaml``."""
    return yaml.dump(_quote_editable_scalars(manifest), Dumper=_ManifestDumper, sort_keys=False)


def _starter_target(
    pack_id: str,
    *,
    starter: str,
    destination: str | Path | None,
) -> Path:
    if destination is not None:
        return Path(destination).expanduser().resolve()
    if starter == "nested":
        return (Path.cwd() / "integrations" / ("astrid" if pack_id == "astrid" else pack_id)).resolve()
    return (Path.cwd() / pack_id).resolve()


def _starter_manifest(
    pack_id: str,
    pack_name: str,
    *,
    starter: str,
    roles: tuple[str, ...],
    dependency: str,
) -> dict[str, Any]:
    role_names = ", ".join(roles) if roles else "support-only"
    from astrid.pack_api import VERSION as PACK_API_VERSION

    manifest: dict[str, Any] = {
        "schema_version": 3,
        "id": pack_id,
        "name": pack_name,
        "version": "0.1.0",
        # External v3 packs must declare the pack API they target, or discovery
        # quarantines them ("Pack does not declare pack_api compatibility").
        "pack_api": "%d.%d" % PACK_API_VERSION,
        "description": (
            f"Starter pack for {pack_name} demonstrating {role_names} declarations; "
            "replace this with a summary of the pack's actual contribution."
        ),
        "domain": "integration" if starter in {"wrapper", "nested"} else "general",
        "stability": "experimental",
        "support": "project",
        "documentation": {"kind": "skill", "path": "docs/SKILL.md"},
        "agent": {
            "purpose": (
                f"This starter demonstrates {role_names} contributions. Replace this "
                "with when the completed pack is useful."
            ),
        },
    }

    if "action" in roles:
        if starter == "wrapper":
            action_name = "adapt"
            manifest["actions"] = {
                action_name: {
                    "description": "Call the external package's public adapter API.",
                    "invocation": {
                        "kind": "python",
                        "path": "actions/adapter.py",
                        "function": "run",
                    },
                    "inputs": [{
                        "name": "value",
                        "type": "string",
                        "required": True,
                        "description": "Value passed to the external package's public API.",
                    }],
                    "outputs": {"type": "string"},
                }
            }
            manifest["dependencies"] = {"python": [dependency]}
        else:
            action_name = "run" if starter == "nested" else "echo"
            manifest["actions"] = {
                action_name: {
                    "description": "Return the supplied value.",
                    "invocation": {
                        "kind": "python",
                        "path": f"actions/{action_name}.py",
                        "function": "run",
                    },
                    "inputs": [{
                        "name": "value",
                        "type": "string",
                        "required": True,
                        "description": "Value returned unchanged by this starter action.",
                    }],
                    "outputs": {"type": "string"},
                }
            }

        manifest["agent"]["normal_entrypoints"] = [f"{pack_id}.{action_name}"]

    if "ui" in roles:
        # One panel and the project data it edits. The sidecar manifest beside the
        # entry is the one `packs add` admits and the one the entry imports, so a
        # pack like this is installable as generated.
        manifest["ui"] = {
            "editor": {
                "type": "editor",
                "entry": "ui/editor/extension.tsx",
                "target": "video-editor",
                "compatibility": {"sdk": "1"},
                "resources": [
                    {"kind": "support", "path": "ui/editor/astrid-extension.json"},
                    {"kind": "support", "path": "ui/editor/NotesPanel.tsx"},
                    {"kind": "support", "path": "ui/editor/notes.ts"},
                ],
            }
        }
        # The format key is `note`, so the kind is `<pack_id>.note` and the content
        # marker is `<pack_id>.note/v1`.
        manifest["documents"] = {
            "note": {"format_version": 1, "schema": "schemas/note.schema.json"}
        }

    if "rendering" in roles:
        manifest["rendering"] = {
            "demo": {
                "type": "renderer",
                "path": "rendering/demo/renderer.yaml",
            }
        }

    resources = [
        {"kind": "reference", "path": "docs/references/guide.md"},
        {"kind": "template", "path": "docs/templates/input.json"},
    ]
    if "ui" in roles:
        resources.append({"kind": "example", "path": "examples/note.json"})
    if "shared" in roles:
        resources.append({"kind": "shared", "path": "shared/README.md"})
    if starter == "nested":
        resources.append({"kind": "setup-example", "path": "docs/references/source-declaration.example.json"})
    manifest["resources"] = resources
    return manifest


def _starter_skill(pack_id: str, pack_name: str) -> str:
    return _SKILL_MD_STUB.format(pack_id=pack_id, pack_name=pack_name)


# The published documentation root: a pack generated outside this checkout links to the
# public guide rather than to a path that only exists on the machine that wrote it.
_PUBLIC_DOCS = "https://github.com/banodoco/astrid-agent/blob/main"


def _guide_link_for(target: Path) -> str:
    """The link to the workflow guide: relative inside this checkout, else the published one.

    A pack generated anywhere else — a user's own folder, a wheel install — cannot link
    to a path inside this checkout, so it points at the public documentation instead.
    """
    from astrid.core.foundation.paths import REPO_ROOT
    from astrid.pack_extensions import GUIDE_ANCHOR, GUIDE_PATH

    guide = REPO_ROOT / GUIDE_PATH
    if not target.resolve().is_relative_to(REPO_ROOT.resolve()):
        return f"{_PUBLIC_DOCS}/{GUIDE_PATH}#{GUIDE_ANCHOR}"
    return f"{Path(os.path.relpath(guide, target)).as_posix()}#{GUIDE_ANCHOR}"


def _starter_readme(
    pack_id: str,
    pack_name: str,
    *,
    starter: str,
    roles: tuple[str, ...],
    nested_subpath: str,
    guide_link: str,
) -> str:
    role_text = ", ".join(roles)
    if starter == "wrapper":
        route = (
            "This is a thin wrapper around an unchanged external package. Install the dependency "
            "with the repository's normal package manager, then update `actions/adapter.py` to call "
            "its documented public API. The external source is not vendored here."
        )
    elif starter == "nested":
        route = (
            f"This pack lives at `{nested_subpath}/` inside an existing repository. Keep the "
            "repository's normal build and install path; the pack only declares the public adapter. "
            "The source setup example records this `pack_subpath` for a pinned checkout."
        )
    else:
        route = (
            "This standalone pack owns its small public implementation. Add only the role folders "
            "you use; supporting references, templates, and assets stay beside their owner."
        )
    panel = ""
    if "ui" in roles:
        panel = "\n" + _PANEL_README_ROW.replace("__PACK_ID__", pack_id).replace(
            "__PACK_NAME__", pack_name
        )
    return f"""# {pack_name}

This starter uses the `{starter}` authoring route and declares the `{role_text}` role(s).

{route}

Start with the [workflow authoring guide]({guide_link}); it shows when a ready
template alone is enough and when a build hook is needed. Inspect an extension
point's contract with `python3 -m astrid.core.pack.cli inspect <pack> --point <point>`.

Run the static author check from this directory:

```bash
python3 -m astrid.core.pack.cli validate .
```

The authored guide is [docs/SKILL.md](docs/SKILL.md). It links to the supporting
[reference](docs/references/guide.md) and [input template](docs/templates/input.json).
{panel}"""


def _starter_reference(*, starter: str) -> str:
    if starter == "wrapper":
        return """# External adapter reference

Keep the upstream repository's package layout intact. Install its published package or use its
documented command, then keep the adapter in `actions/adapter.py` small and public-API based.
"""
    if starter == "nested":
        return """# Nested repository reference

The pack root is the selected `integrations/<pack-id>/` subpath. The parent repository remains responsible for normal
build and dependency installation. Update the import in `actions/run.py` to the parent project's
public package after the repository is installed.
"""
    return """# Pack reference

Keep action-specific helpers next to their action. Add `ui/`, `rendering/`, or `shared/` only when
the pack declares that role; there are no required empty category folders.
"""


# The `--role ui` starter: one panel, its manifest, and the storage module both the
# panel and an agent's `documents` commands check their data with. The files are
# written as the author reads them; `__PACK_ID__` and `__PACK_NAME__` are the only
# two tokens filled in, so nothing has to be edited twice to make them agree.
_PANEL_EXTENSION_TSX = '''/**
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
      createElement(NotesPanel, { visible: props.visible, documents: ctx.creative.documents }),
    );
    return {
      dispose() {
        registration.dispose();
      },
    };
  },
});
'''

_PANEL_NOTES_TS = '''/**
 * The pack's only storage module: every note the panel or an agent reads and writes
 * goes through here.
 *
 * The panel and an agent edit the same project documents, so this module checks a note
 * against the pack's own schema — the same `schemas/note.schema.json` that
 * `astrid documents create` and `astrid documents update` check — before it is stored
 * or shown, and every update sends the version it read. A refused write stores nothing:
 * the caller keeps its value and reads again before retrying.
 */
import {
  createDocumentSchemaChecker,
  type DocumentSchemaChecker,
  type ProjectDocumentSurface,
} from '@astrid/editor-sdk';
import noteSchema from '../../schemas/note.schema.json';

/** The declared format: `documents.note` in pack.yaml, so the kind is `<pack_id>.note`. */
export const NOTE_KIND = '__PACK_ID__.note';
/** The content marker every stored note carries. */
export const NOTE_MARKER = '__PACK_ID__.note/v1';

export interface NoteItem {
  readonly id: string;
  readonly text: string;
  readonly done: boolean;
}

export interface Note {
  readonly schema: string;
  readonly title: string;
  readonly items: readonly NoteItem[];
}

/** One note as the store holds it: the content, and the version it was read at. */
export interface LoadedNote {
  readonly id: string;
  readonly version: number;
  readonly content: Note;
}

/** One stored document this pack cannot show, and why. */
export interface RefusedNote {
  readonly id: string;
  readonly problem: string;
}

export interface NotesView {
  readonly notes: readonly LoadedNote[];
  readonly refused: readonly RefusedNote[];
}

const checker: DocumentSchemaChecker = createDocumentSchemaChecker(noteSchema);

/** The first field the schema refuses, or null when the note is one this pack accepts. */
export function noteProblem(note: unknown): string | null {
  const [issue] = checker.check(note);
  if (!issue) return null;
  // A note that is not an object at all has no field to name.
  return issue.path ? `${issue.path}: ${issue.message}` : `note: ${issue.message}`;
}

/** A new, empty note. Item ids are the pack's own job; keep them stable. */
export function newNote(title: string): Note {
  return { schema: NOTE_MARKER, title, items: [] };
}

/**
 * One note on screen: what the store holds, the version the person's draft was started
 * from, and the draft itself.
 *
 * A draft keeps the version and content it was started from until the person resolves
 * it, so reading the store again can never turn someone's unsaved text into a write
 * over the edit that arrived in between.
 */
export interface NoteRow {
  readonly stored: LoadedNote;
  readonly base: LoadedNote;
  readonly draft: Note | null;
}

/** A row showing the store's note, with no draft open. */
export function noteRow(stored: LoadedNote): NoteRow {
  return { stored, base: stored, draft: null };
}

/** The note a row shows: the person's draft where there is one. */
export function shownNote(row: NoteRow): Note {
  return row.draft ?? row.stored.content;
}

/** Whether the store moved on since this row's draft was started. */
export function movedOn(row: NoteRow): boolean {
  return row.draft !== null && row.stored.version !== row.base.version;
}

/** Read the note again: an open draft keeps the version and content it was started from. */
export function refreshedRow(row: NoteRow | undefined, stored: LoadedNote): NoteRow {
  if (!row || row.draft === null) return noteRow(stored);
  return { stored, base: row.base, draft: row.draft };
}

/** Take the person's text on that version. */
export function editedRow(row: NoteRow, draft: Note): NoteRow {
  return { ...row, draft };
}

/** Drop the draft and show what the store has. */
export function adoptStoredRow(row: NoteRow): NoteRow {
  return noteRow(row.stored);
}

/** After a save: the draft leaves, and text typed since *pending* stays as the next draft. */
export function savedRow(row: NoteRow | undefined, saved: LoadedNote, pending: Note): NoteRow {
  const typedSince = row && row.draft !== null && row.draft !== pending ? row.draft : null;
  return { stored: saved, base: saved, draft: typedSince };
}

/** Read one note again as a row's newest stored value. */
export async function reloadNote(documents: ProjectDocumentSurface, id: string): Promise<LoadedNote> {
  const stored = await documents.get(id);
  return { id, version: stored.version, content: stored.content as Note };
}

/** Every note in this project, with the stored documents this pack has to skip. */
export async function loadNotes(documents: ProjectDocumentSurface): Promise<NotesView> {
  const notes: LoadedNote[] = [];
  const refused: RefusedNote[] = [];
  let cursor: string | undefined;
  do {
    const page = await documents.list(NOTE_KIND, cursor ? { cursor } : {});
    for (const document of page.items) {
      const problem = noteProblem(document.content);
      if (problem) refused.push({ id: document.document_id, problem });
      else notes.push({ id: document.document_id, version: document.version, content: document.content as Note });
    }
    cursor = page.next_cursor ?? undefined;
  } while (cursor);
  return { notes, refused };
}

/** Create one note, checked before it is stored. */
export async function createNote(documents: ProjectDocumentSurface, content: Note): Promise<LoadedNote> {
  refuse(content);
  const created = await documents.create(NOTE_KIND, content);
  return { id: created.document_id, version: created.version, content };
}

/**
 * Write one note back at *version* — the version that was read.
 *
 * A refusal (a newer version is stored, or the schema refuses the content) throws and
 * stores nothing, so the caller keeps its value and reads again before retrying.
 */
export async function updateNote(
  documents: ProjectDocumentSurface,
  id: string,
  version: number,
  content: Note,
): Promise<LoadedNote> {
  refuse(content);
  const saved = await documents.update(id, content, version);
  return { id, version: saved.version, content };
}

/** Whether a failed write was refused because the note moved on (HTTP 409 `conflict`). */
export function isConflict(error: unknown): boolean {
  const failure = error as { status?: unknown; code?: unknown } | null;
  return failure?.status === 409 || failure?.code === 'conflict';
}

/** One line for the person: the store's own message, where there is one. */
export function describe(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

function refuse(content: Note): void {
  const problem = noteProblem(content);
  if (problem) throw new Error(`This is not a ${NOTE_KIND} note: ${problem}`);
}
'''

_PANEL_TSX = '''/**
 * The pack's one surface: the project's notes, their titles and their items.
 *
 * Styles are inline and use Astrid's own colour variables (`src/index.css`), so the
 * panel follows the App's light and dark themes and brings no stylesheet, no Tailwind
 * and no icon library. Everything it reads or writes goes through `notes.ts`, so the
 * panel and an agent check the same data the same way.
 */
import { useCallback, useEffect, useRef, useState, type CSSProperties } from 'react';
import type { ProjectDocumentSurface } from '@astrid/editor-sdk';
import {
  adoptStoredRow,
  createNote,
  describe,
  editedRow,
  isConflict,
  loadNotes,
  movedOn,
  newNote,
  noteRow,
  refreshedRow,
  reloadNote,
  savedRow,
  shownNote,
  updateNote,
  NOTE_KIND,
  type LoadedNote,
  type Note,
  type NoteRow,
} from './notes';

export interface NotesPanelProps {
  /** A hidden panel stays mounted, so refresh when this becomes true, not on mount. */
  readonly visible: boolean;
  readonly documents: ProjectDocumentSurface;
}

const MOVED_ON = 'This note changed elsewhere while you were editing. Your text is kept: use "Keep mine" to save it over that version, or "Use the stored note" to drop it.';

const colour = {
  surface: 'hsl(var(--background))',
  text: 'hsl(var(--foreground))',
  muted: 'hsl(var(--muted-foreground))',
  border: 'hsl(var(--border))',
  card: 'hsl(var(--card))',
  ring: 'hsl(var(--ring))',
};

const panel: CSSProperties = {
  display: 'flex', flexDirection: 'column', gap: '0.5rem', height: '100%', minHeight: 0,
  overflowY: 'auto', padding: '0.75rem', boxSizing: 'border-box',
  background: colour.surface, color: colour.text, fontSize: '0.8125rem', lineHeight: 1.4,
  outlineColor: colour.ring, outlineOffset: '-2px',
};
const header: CSSProperties = { display: 'flex', alignItems: 'center', gap: '0.5rem' };
const heading: CSSProperties = { margin: 0, fontSize: '0.8125rem', fontWeight: 600 };
const button: CSSProperties = {
  font: 'inherit', padding: '0.2rem 0.5rem', borderRadius: '0.375rem', cursor: 'pointer',
  border: `1px solid ${colour.border}`, background: colour.card, color: colour.text,
  outlineColor: colour.ring, outlineOffset: '2px',
};
const list: CSSProperties = { listStyle: 'none', margin: 0, padding: 0, display: 'flex', flexDirection: 'column', gap: '0.5rem' };
const card: CSSProperties = { border: `1px solid ${colour.border}`, borderRadius: '0.5rem', padding: '0.5rem 0.625rem', background: colour.card };
const title: CSSProperties = {
  font: 'inherit', fontWeight: 600, width: '100%', boxSizing: 'border-box', padding: '0.15rem 0.25rem',
  border: `1px solid ${colour.border}`, borderRadius: '0.375rem', background: colour.surface, color: colour.text,
  outlineColor: colour.ring, outlineOffset: '2px',
};
const items: CSSProperties = { listStyle: 'none', margin: '0.5rem 0 0', padding: 0, display: 'flex', flexDirection: 'column', gap: '0.15rem' };
const item: CSSProperties = { display: 'flex', alignItems: 'baseline', gap: '0.4rem', cursor: 'pointer' };
const done: CSSProperties = { color: colour.muted, textDecoration: 'line-through' };
const note: CSSProperties = { margin: 0, color: colour.muted };
const status: CSSProperties = { margin: 0, padding: '0.3rem 0.4rem', border: `1px solid ${colour.border}`, borderRadius: '0.375rem', color: colour.muted };
const choices: CSSProperties = { display: 'flex', gap: '0.4rem', marginTop: '0.4rem' };

export function NotesPanel({ visible, documents }: NotesPanelProps) {
  const [rows, setRows] = useState<readonly NoteRow[]>([]);
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  // Refresh reads the rows through a ref: depending on `rows` would rebuild the
  // callback on every keystroke and re-run the effects below.
  const open = useRef<readonly NoteRow[]>(rows);
  open.current = rows;
  // The draft each row is saving right now, so Enter followed by blur writes once.
  const saving = useRef(new Map<string, Note>());

  const put = useCallback((id: string, change: (row: NoteRow) => NoteRow) => {
    setRows((current) => current.map((row) => (row.stored.id === id ? change(row) : row)));
  }, []);

  /** Read the project's notes again, keeping every open draft on the version it was started from. */
  const refresh = useCallback(async () => {
    try {
      const view = await loadNotes(documents);
      const next = view.notes.map((stored) => refreshedRow(open.current.find((row) => row.stored.id === stored.id), stored));
      setRows(next);
      const moved = next.filter(movedOn).length;
      setMessage(moved
        ? MOVED_ON
        : view.refused.length
          ? `${view.refused.length} note${view.refused.length === 1 ? '' : 's'} could not be read: ${view.refused[0].id} ${view.refused[0].problem}`
          : '');
    } catch (error) {
      setMessage(describe(error, 'Could not read this project\u2019s notes.'));
    }
  }, [documents]);

  // On open, and whenever the window comes back with the panel showing.
  useEffect(() => {
    if (visible) void refresh();
  }, [visible, refresh]);
  useEffect(() => {
    const onFocus = () => {
      if (visible) void refresh();
    };
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, [visible, refresh]);

  /**
   * Store the row's draft. The note is read again first — on open, on focus and here,
   * before saving — so the version sent back is the one that is stored now, and a note
   * that moved on since this draft was started is left for the person to resolve.
   */
  const write = useCallback(async (row: NoteRow, replace: boolean) => {
    const pending = row.draft;
    const id = row.stored.id;
    if (!pending || saving.current.get(id) === pending) return;
    saving.current.set(id, pending);
    setBusy(true);
    try {
      const latest = await reloadNote(documents, id);
      if (!replace && latest.version !== row.base.version) {
        put(id, (current) => refreshedRow(current, latest));
        setMessage(MOVED_ON);
        return;
      }
      const saved = await updateNote(documents, id, latest.version, pending);
      setRows((current) => current.map((row) => (row.stored.id === id ? savedRow(row, saved, pending) : row)));
      setMessage('');
    } catch (error) {
      // The text stays on screen: it is the only copy of what the person typed.
      setMessage(isConflict(error) ? MOVED_ON : describe(error, 'Could not save the note.'));
      if (isConflict(error)) {
        try {
          const latest = await reloadNote(documents, id);
          put(id, (current) => refreshedRow(current, latest));
        } catch {
          // The note could not be read back; the message above still says the text is kept.
        }
      }
    } finally {
      saving.current.delete(id);
      setBusy(false);
    }
  }, [documents, put]);

  /** Keep the person's text on this row, on the version it was started from. */
  const edit = useCallback((row: NoteRow, draft: Note) => {
    put(row.stored.id, () => editedRow(row, draft));
  }, [put]);

  /** Tick one item: the tick is shown and saved, and stays on screen if the save is refused. */
  const tick = useCallback((row: NoteRow, at: number) => {
    const draft = shownNote(row);
    const next = { ...draft, items: draft.items.map((entry, index) => (index === at ? { ...entry, done: !entry.done } : entry)) };
    edit(row, next);
    void write({ ...row, draft: next }, false);
  }, [edit, write]);

  /** Drop this row's draft and show what the store has. */
  const useStored = useCallback((row: NoteRow) => {
    put(row.stored.id, adoptStoredRow);
    setMessage('');
  }, [put]);

  const add = useCallback(async () => {
    setBusy(true);
    try {
      const created = await createNote(documents, newNote('New note'));
      setRows((current) => [noteRow(created), ...current]);
      setMessage('');
    } catch (error) {
      setMessage(describe(error, 'Could not add a note.'));
    } finally {
      setBusy(false);
    }
  }, [documents]);

  return (
    <div style={panel} data-testid="__PACK_ID__-notes-panel">
      <div style={header}>
        <h2 style={heading}>Notes</h2>
        <span style={{ ...note, marginLeft: 'auto' }}>{rows.length === 1 ? '1 note' : `${rows.length} notes`}</span>
        <button type="button" style={button} onClick={() => void add()} disabled={busy}>New note</button>
      </div>
      {message ? <p role="status" aria-live="polite" style={status}>{message}</p> : null}
      {rows.length === 0 ? (
        <p style={note}>No notes in this project yet: add one here, or ask your agent to write a {NOTE_KIND} document.</p>
      ) : null}
      <ul style={list}>
        {rows.map((row) => {
          const draft = shownNote(row);
          const moved = movedOn(row);
          return (
            <li key={row.stored.id} style={card}>
              <input
                style={title}
                aria-label="Note title"
                value={draft.title}
                onChange={(event) => edit(row, { ...draft, title: event.target.value })}
                onBlur={() => void write(row, false)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') void write(row, false);
                }}
              />
              {draft.items.length === 0 ? (
                <p style={{ ...note, marginTop: '0.4rem' }}>
                  No items yet. Ask your agent to add them to <code>{NOTE_KIND}</code> — it is the same note.
                </p>
              ) : (
                <ul style={items}>
                  {draft.items.map((entry, index) => (
                    <li key={entry.id}>
                      <label style={item}>
                        <input type="checkbox" checked={entry.done} onChange={() => tick(row, index)} />
                        <span style={entry.done ? done : undefined}>{entry.text}</span>
                      </label>
                    </li>
                  ))}
                </ul>
              )}
              {moved ? (
                <div style={choices}>
                  <button type="button" style={button} onClick={() => void write(row, true)}>Keep mine</button>
                  <button type="button" style={button} onClick={() => useStored(row)}>Use the stored note</button>
                </div>
              ) : null}
            </li>
          );
        })}
      </ul>
    </div>
  );
}
'''


_PANEL_SKILL_MD = '''---
name: __PACK_ID__
description: "Use the __PACK_NAME__ pack to keep notes beside a project: the one format it declares, the panel, and the exact commands that create, read and change a note."
---

# __PACK_NAME__

A note is project data, not panel state: the panel in the video editor and an agent
edit the same records, in either order, and neither has to be open for the other.

## The format

`pack.yaml` declares one format, `documents.note`: the kind is `__PACK_ID__.note`,
its format version is 1, and every stored note carries the content marker
`__PACK_ID__.note/v1`. The schema is `schemas/note.schema.json`, and
`examples/note.json` is a whole note that passes it.

```json
{
  "schema": "__PACK_ID__.note/v1",
  "title": "First note",
  "items": [{ "id": "item-1", "text": "Replace this line", "done": false }]
}
```

`title` is what the person reads and edits in the panel. Every item has a fixed
`id` and a `done` flag, and the array order is the order shown — ids are the pack's
own job, not the schema's. Stored notes are checked against the schema on every
write, so a wrong field is refused by name rather than saved.

## Commands

```bash
PROJECT="<the project id>"
KIND="__PACK_ID__.note"

# Create one note: --format json reads the whole document from the file, and the
# write is checked against schemas/note.schema.json before it is stored.
astrid documents create --project "$PROJECT" --kind "$KIND" --format json --file examples/note.json

# List them, then read one: `--json` prints the document and the version to send back.
astrid documents list --project "$PROJECT" --kind "$KIND"
astrid documents show <document-id> --project "$PROJECT" --json

# Change the note and send the WHOLE document back at the version you read.
astrid documents update <document-id> --project "$PROJECT" --expected-version <version> --format json --file ./note.json
```

`documents create` and `documents update` are also the MCP tools `documents_create`
and `documents_update`, generated from the same commands, so a panel and an agent
refuse bad data the same way.

## When a write is refused

- **A stale version.** The message names the version that is stored now and your
  file is untouched. Read the note again at that version, apply your change to what
  you read, and send it back with the new `--expected-version`. Never resend the old
  copy: that is how a tick made in the panel and an edit made by an agent overwrite
  each other.
- **A field the schema refuses.** The message names the field path (for example
  `items[0].id`). Fix that field and resend; nothing was stored.
- **An unknown format version.** A different `format_version` for this key is a
  different format: change the pack's schema and its version together, or leave the
  stored documents alone.

## The panel

The pack declares one panel, `Notes` (`ui/editor/extension.tsx`), which renders
`ui/editor/NotesPanel.tsx` over `ui/editor/notes.ts`. It lists the project's notes,
adds one, edits a title in place, and ticks items. When it cannot save — the note
changed underneath it — it keeps the person's text and says so, so ask before
replacing it.

## Limits

- A note belongs to one project. The same pack in two projects has two documents,
  and a document cannot be shared or moved between projects.
- Keep one note under 256 KiB and this format to hundreds of notes.
- There is no history: a version is the compare-and-swap stamp for a whole-document
  write, not a revision to go back to.
'''

_PANEL_README_ROW = '''The pack also declares one panel and one data format, both of them examples:

- `ui/editor/` holds the panel, and `ui/editor/astrid-extension.json` beside it is
  the manifest Astrid admits when the pack is installed — the entry imports that
  file rather than repeating it, so the two cannot differ.
- `pack.yaml`'s `documents.note` is the pack's one data format: kind
  `__PACK_ID__.note`, schema `schemas/note.schema.json`, and `examples/note.json`
  a whole note that passes it.
- `ui/editor/notes.ts` is the pack's only storage module, and it checks every
  value against `schemas/note.schema.json` — the same schema an agent's
  `astrid documents create` and `astrid documents update` check — so a person
  and an agent refuse the same values.

Two values are yours, not Astrid's, and are worth changing before you publish:
the manifest's `publisher` (the pack id here) and its `license` (an SPDX
identifier; `MIT` here). Rename the manifest `id` and change the contribution
`render` id in the same file together with the constant the entry repeats in
`ui/editor/extension.tsx`.

Install it and start the editor with the workspace launcher (`npm run dev:local`),
then copy the `--toolchain` path it prints:

```bash
astrid packs validate .
astrid packs add . --pack-id __PACK_ID__ --packs-root ~/Astrid/packs --toolchain <the printed path> --yes
```
'''


def _panel_starter_files(pack_id: str, pack_name: str) -> dict[str, str]:
    """The `--role ui` files: a working panel, its manifest and its note format."""
    files = {
        "ui/editor/extension.tsx": _PANEL_EXTENSION_TSX,
        "ui/editor/NotesPanel.tsx": _PANEL_TSX,
        "ui/editor/notes.ts": _PANEL_NOTES_TS,
        "ui/editor/astrid-extension.json": json.dumps(_panel_extension_manifest(pack_id, pack_name), indent=2) + "\n",
        "schemas/note.schema.json": json.dumps(_panel_note_schema(pack_id, pack_name), indent=2) + "\n",
        "examples/note.json": json.dumps(_panel_note_example(pack_id), indent=2) + "\n",
        "docs/SKILL.md": _PANEL_SKILL_MD,
    }
    return {
        path: text.replace("__PACK_ID__", pack_id).replace("__PACK_NAME__", pack_name)
        for path, text in files.items()
    }


def _panel_extension_manifest(pack_id: str, pack_name: str) -> dict[str, Any]:
    """The one extension manifest: the file the build admits and the entry imports."""
    return {
        "id": f"{pack_id}.panel",
        "version": "0.1.0",
        "label": pack_name,
        "description": f"The {pack_name} panel: keep notes beside the project.",
        "apiVersion": 1,
        # Yours to change: an installed extension must name its publisher and its license.
        "publisher": pack_id,
        "license": "MIT",
        "contributions": [
            {
                "id": "notes",
                "kind": "panel",
                "label": "Notes",
                "render": f"{pack_id}.panel.notes",
            }
        ],
    }


def _panel_note_schema(pack_id: str, pack_name: str) -> dict[str, Any]:
    """One note, inside the JSON Schema subset both sides can check."""
    return {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "title": f"{pack_name} note",
        "description": "One note: a title and its items, in the author's order.",
        "type": "object",
        "additionalProperties": False,
        "required": ["schema", "title", "items"],
        "properties": {
            "schema": {
                "description": "Content marker: <pack_id>.<format>/v<format_version>, exactly as pack.yaml declares it.",
                "const": f"{pack_id}.note/v1",
            },
            "title": {"type": "string", "minLength": 1, "maxLength": 200},
            "items": {
                "description": "The note's items, in the author's order. Ids are the pack's own job, not JSON Schema's.",
                "type": "array",
                "maxItems": 500,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["id", "text", "done"],
                    "properties": {
                        "id": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"},
                        "text": {"type": "string", "minLength": 1, "maxLength": 2000},
                        "done": {"type": "boolean"},
                    },
                },
            },
        },
    }


def _panel_note_example(pack_id: str) -> dict[str, Any]:
    """A whole note the declared schema accepts, for the agent and the panel to start from."""
    return {
        "schema": f"{pack_id}.note/v1",
        "title": "First note",
        "items": [{"id": "item-1", "text": "Replace this line", "done": False}],
    }


def _starter_files(
    pack_id: str,
    pack_name: str,
    *,
    starter: str,
    roles: tuple[str, ...],
    external_module: str,
    nested_subpath: str,
    guide_link: str,
) -> dict[str, str]:
    files: dict[str, str] = {
        "README.md": _starter_readme(
            pack_id,
            pack_name,
            starter=starter,
            roles=roles,
            nested_subpath=nested_subpath,
            guide_link=guide_link,
        ),
        "docs/SKILL.md": _starter_skill(pack_id, pack_name),
        "docs/references/guide.md": _starter_reference(starter=starter),
        "docs/templates/input.json": '{"value": "example"}\n',
    }
    if starter == "nested":
        files["docs/references/source-declaration.example.json"] = (
            '{\n'
            f'  "sources": [{{"pack_id": "{pack_id}", "repository": ".",\n'
            f'    "revision": "<full-commit-sha>", "pack_subpath": "{nested_subpath}"}}]\n'
            '}\n'
        )
    if "action" in roles:
        if starter == "wrapper":
            files["actions/adapter.py"] = f'''"""Thin adapter around the unchanged external dependency."""\n\nfrom importlib import import_module\n\n\ndef run(value: str):\n    module = import_module("{external_module}")\n    return module.public_api(value)\n'''
        else:
            action_name = "run" if starter == "nested" else "echo"
            files[f"actions/{action_name}.py"] = '''"""Small runnable action starter."""\n\n\ndef run(value: str) -> str:\n    return value\n'''
    if "ui" in roles:
        files.update(_panel_starter_files(pack_id, pack_name))
    if "rendering" in roles:
        files["rendering/demo/renderer.yaml"] = f'''id: {pack_id}.demo\nschema_version: 1\nprotocol_version: 1\ncommand:\n  - python3\n  - run.py\n'''
        files["rendering/demo/run.py"] = '''"""Minimal renderer process placeholder for the existing renderer host."""\n\n\ndef render(value):\n    return value\n\n\nif __name__ == "__main__":\n    raise SystemExit(0)\n'''
    if "shared" in roles:
        files["shared/README.md"] = "# Shared support\n\nPut genuinely shared pack support here.\n"
    return files


def _validate_pack_path(path: Path, must_exist: bool = True) -> Path:
    """Resolve and validate a pack root directory path.

    Args:
        path: The path to resolve.
        must_exist: If True, require the directory to exist.

    Returns:
        The resolved Path.

    Raises:
        SystemExit(2) on invalid paths.
    """
    resolved = path.resolve()
    if must_exist and not resolved.is_dir():
        raise AstridError(
            f"packs validate: {path} is not a directory or does not exist",
            recovery_command=f"ls -d {path}  # verify the path exists and is a directory",
        )
    return resolved


def _validate_target(path: Path) -> tuple[list[str], list[str]]:
    if is_first_party_packs_root_candidate(path):
        return validate_first_party_packs_root(path)
    return validate_pack(path)


def _validation_report(path: Path):
    """Build the shared diagnostic report for one CLI validation target."""
    if is_first_party_packs_root_candidate(path):
        return validate_first_party_packs_root_report(path)
    return validate_pack_roots((path,), context="standalone", root=path)


def _print_skipped_entries(report: Any) -> None:
    for entry in getattr(report, "skipped", ()):
        print(f"  skipped: {entry.path} (authoring_only)")


def _print_validation_dispositions(report: Any) -> None:
    counts = report.counts
    support_counts: dict[str, int] = {}
    for result in report.results:
        support_counts[result.support] = support_counts.get(result.support, 0) + 1
    print(
        "  roots: "
        f"{counts['roots']} (active={counts['active']}, valid={counts['valid']}, "
        f"invalid={counts['invalid']})"
    )
    print(
        "  support: "
        + (
            ", ".join(f"{key}={support_counts[key]}" for key in sorted(support_counts))
            if support_counts
            else "none"
        )
    )
    print(
        "  documentation: "
        f"skill={counts['skill']}, agents={counts['agents']}, none={counts['none']}, "
        f"undocumented={counts['undocumented']}"
    )
    for result in report.results:
        label = result.pack_id or str(result.path)
        document = result.documentation
        if result.documentation_path:
            document += f":{result.documentation_path}"
        identity = f"skill={result.skill_name!r}" if result.skill_name else "skill=unavailable"
        if result.skill_description:
            identity += f" description={result.skill_description!r}"
        print(
            f"  pack {label}: status={result.status} visibility={result.visibility} "
            f"support={result.support} documentation={document} {identity}"
        )
    print(
        "  runtime mounts: "
        f"{', '.join(report.runtime_mounts) if report.runtime_mounts else 'none'}"
    )
    print(
        "  excluded: "
        f"{', '.join(report.excluded) if report.excluded else 'none'}"
    )
    _print_skipped_entries(report)


def cmd_validate(argv: list[str]) -> int:
    """Run static validation on a pack root directory.

    Usage: python3 -m astrid.core.pack.cli validate <path>
    """
    parser = argparse.ArgumentParser(
        prog="python3 -m astrid.core.pack.cli validate",
        description="Statically validate a pack directory.",
    )
    parser.add_argument(
        "path",
        nargs="?",
        default=".",
        help="Path to the pack root directory (default: current directory).",
    )
    parser.add_argument(
        "--warnings",
        action="store_true",
        help="Also print non-fatal warnings.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable validation diagnostics.",
    )
    parser.add_argument(
        "--point",
        dest="point",
        help="Validate only the contributions to one extension point.",
    )
    args = parser.parse_args(argv)

    pack_root = _validate_pack_path(Path(args.path))

    report = _validation_report(pack_root)
    extensions = validate_root_extensions(pack_root, point=getattr(args, "point", None))
    errors = [*_validation_errors(pack_root, report.errors), *extension_problem_lines(extensions)]
    warnings = report.warnings

    if args.json:
        payload = report.to_dict()
        payload["extensions"] = extensions
        payload["errors"] = errors
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0 if not errors else 1

    if errors:
        _print_validation_dispositions(report)
        raise AstridError(
            "\n".join(errors),
            recovery_command="Fix the validation errors listed above and re-run: python3 -m astrid.core.pack.cli validate",
        )

    if args.warnings and warnings:
        for w in warnings:
            _eprint(f"warning: {w}")

    resolved = pack_root.resolve()
    if is_first_party_packs_root_candidate(resolved):
        print(f"valid: {resolved} (context={report.context})")
        _print_validation_dispositions(report)
    else:
        print(f"valid: {resolved} (context={report.context})")
        _print_skipped_entries(report)
    return 0


def _declared_pack_id(pack_root: Path) -> str | None:
    manifest = pack_root / "pack.yaml"
    try:
        data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    pack_id = data.get("id") if isinstance(data, dict) else None
    return pack_id if isinstance(pack_id, str) and pack_id else None


def _validation_errors(pack_root: Path, schema_errors: list[str]) -> list[str]:
    """Combine structural validation with the shared pack compatibility result."""
    errors = list(schema_errors)
    if is_first_party_packs_root_candidate(pack_root.resolve()):
        return errors
    from astrid.core.pack.loader import scan_configured_packs
    from astrid.core.pack.source_setup import active_source_inventory

    inventory = active_source_inventory()
    managed_roots = {source.pack_root.resolve() for source in inventory.sources}
    # A managed checkout may contain other, unselected packs. An ordinary
    # authoring directory keeps the existing sibling dependency context.
    # (g2 c3c6680cd; scan_configured_packs also covers g4's default roots.)
    candidate = pack_root if pack_root.resolve() in managed_roots else pack_root.parent
    named_roots: dict[Path, str] = {}
    declared_id = _declared_pack_id(pack_root)
    if candidate != pack_root and declared_id is not None and pack_root.resolve().name != declared_id:
        # A pack kept in a folder not named after it (resources/video holding
        # astrid_video) is checked as itself, not as one of its siblings.
        candidate = pack_root
        named_roots = {pack_root.resolve(): declared_id}
    try:
        compatibility_scan = scan_configured_packs((candidate,), include_hidden=True, named_roots=named_roots)
    except PackValidationError:
        # A folder whose id is already installed collides with that copy and
        # refuses the whole scan. The pack being checked is this folder, so read
        # it on its own: an author must be able to validate their own edit.
        compatibility_scan = scan_configured_packs(
            (pack_root,), include_hidden=True,
            named_roots={pack_root.resolve(): declared_id} if declared_id else None,
        )
    incompatible = next(
        (record for record in compatibility_scan.quarantined if record.pack_dir.resolve() == pack_root.resolve()),
        None,
    )
    if incompatible is not None and incompatible.error not in errors:
        errors.append(_with_violations(incompatible.error, incompatible.import_violations))
    return errors


def _pack_category(pack: PackDefinition) -> str:
    category = pack.metadata.get("category")
    if isinstance(category, str):
        return category
    return ""


def _effective_status(pack: PackDefinition) -> str:
    if pack.agent.get("purpose") == "TODO: describe what this pack is for":
        return "stub"
    return pack.status


def _taxonomy_filters(args: argparse.Namespace) -> dict[str, str]:
    return {
        field: value
        for field in _TAXONOMY_FIELDS
        if isinstance((value := getattr(args, field, None)), str) and value
    }


def _matches_taxonomy_filters(pack: PackDefinition, args: argparse.Namespace) -> bool:
    for field, value in _taxonomy_filters(args).items():
        if getattr(pack, field) != value:
            return False
    return True


def _filtered_packs(
    args: argparse.Namespace, *, include_hidden: bool | None = None
) -> list[PackDefinition]:
    show_hidden = bool(getattr(args, "show_hidden", False))
    personal_root = resolve_personal_packs_root()
    raw_roots = list(getattr(args, "pack_roots", None) or ())
    if personal_root is not None:
        raw_roots.append(str(personal_root))
    from astrid.core.pack.discovery import discover_pack_metadata

    inventory = discover_pack_metadata(
        extra_pack_roots=tuple(raw_roots),
        include_hidden=show_hidden if include_hidden is None else include_hidden,
        personal_packs_root=personal_root,
    )
    packs = [record.pack for record in inventory]
    category = getattr(args, "category", None)
    status = getattr(args, "status", None)
    visibility = getattr(args, "visibility", None)
    if category:
        packs = [pack for pack in packs if _pack_category(pack) == category]
    packs = [pack for pack in packs if _matches_taxonomy_filters(pack, args)]
    if status:
        packs = [pack for pack in packs if _effective_status(pack) == status]
    if visibility:
        packs = [pack for pack in packs if pack.visibility == visibility]
    return packs


def _create_pack_skeleton(
    pack_id: str,
    *,
    starter: str = "standalone",
    roles: tuple[str, ...] | list[str] | None = None,
    destination: str | Path | None = None,
    dependency: str = "external-package",
    external_module: str = "external_package",
    point: str | None = None,
    key: str | None = None,
) -> int:
    """Create and validate a v3 role-based pack starter.

    The constructor remains the existing ``packs new`` route.  Starter
    profiles only choose the authoring journey; role directories are emitted
    when selected and are never created as empty placeholders.
    """
    if not _pack_id_is_valid(pack_id):
        raise AstridError(
            f"packs new: invalid pack id {pack_id!r}. "
            "Must match pattern: ^[a-z][a-z0-9_]*$",
            valid_options=[],
            recovery_command="Pick a pack id using only lowercase letters, digits, and underscores (e.g., my_pack)",
        )

    starter = _normalise_starter(starter)
    selected_roles = _normalise_starter_roles(roles)
    if not dependency.strip():
        raise AstridError(
            "packs new: --dependency must be non-empty",
            recovery_command="Provide the package name installed by the external repository",
        )
    if not external_module.strip():
        raise AstridError(
            "packs new: --external-module must be non-empty",
            recovery_command="Provide the importable module used by the external adapter",
        )

    target = _starter_target(pack_id, starter=starter, destination=destination)
    if target.exists():
        raise AstridError(
            f"packs new: directory {target} already exists; "
            f"refusing to overwrite",
            recovery_command=f"Choose another --destination or remove the empty target directory: {target}",
        )

    if not target.parent.is_dir() and starter != "nested":
        raise AstridError(
            f"packs new: parent directory {target.parent} does not exist",
            recovery_command="Create the parent directory or run packs new from an existing directory",
        )

    pack_name = pack_id.replace("_", " ").title()

    target.mkdir(parents=True)
    manifest = _starter_manifest(
        pack_id,
        pack_name,
        starter=starter,
        roles=selected_roles,
        dependency=dependency.strip(),
    )
    (target / "pack.yaml").write_text(_manifest_yaml(manifest), encoding="utf-8")
    files = _starter_files(
        pack_id,
        pack_name,
        starter=starter,
        roles=selected_roles,
        external_module=external_module.strip(),
        nested_subpath=target.relative_to(Path.cwd().resolve()).as_posix()
        if target.is_relative_to(Path.cwd().resolve())
        else target.name,
        guide_link=_guide_link_for(target),
    )
    if point is not None:
        resolved = resolve_point(point, Path.cwd())
        if resolved is None:
            raise AstridError(
                f"packs new: unknown extension point {point!r}",
                recovery_command=(
                    "Run packs new from a checkout that declares the point, or pass a point "
                    "such as generation.engine"
                ),
            )
        contribution_key = (key or resolved.name).strip()
        if not _PACK_ID_RE.fullmatch(contribution_key):
            raise AstridError(
                f"packs new: invalid contribution key {contribution_key!r}",
                recovery_command="Use lowercase letters, digits and underscores, starting with a letter",
            )
        files.update(scaffold_contribution(
            resolved, pack_id=pack_id, key=contribution_key,
        ))
        if resolved.owner != pack_id:
            dependencies = manifest.setdefault("dependencies", {})
            packs = list(dependencies.get("packs", ()) or ())
            if resolved.owner not in packs:
                packs.append(resolved.owner)
            dependencies["packs"] = packs
        (target / "pack.yaml").write_text(_manifest_yaml(manifest), encoding="utf-8")
    for relative, content in files.items():
        path = target / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    created = ["pack.yaml", *sorted(files)]
    for rel in created:
        print(f"created {target.name}/{rel}")

    errors, warnings = validate_pack(target)
    extensions = validate_root_extensions(target)
    errors = [*errors, *extension_problem_lines(extensions)]
    if errors:
        error_details = "\n".join(f"  {err}" for err in errors)
        raise AstridError(
            f"packs new: scaffolded pack fails validation ({len(errors)} error(s))\n{error_details}",
            recovery_command="Fix the validation errors in the scaffolded pack files, then re-run: python3 -m astrid.core.pack.cli validate",
        )

    if warnings:
        for w in warnings:
            _eprint(f"warning: {w}")

    print(
        f"pack {pack_id!r} created and validated: {target} "
        f"(starter={starter}, roles={','.join(selected_roles)})"
    )
    return 0


def cmd_new(argv: list[str]) -> int:
    """Scaffold a minimal pack directory in the CWD.

    Usage: python3 -m astrid packs new <id>
    """
    parser = argparse.ArgumentParser(
        prog="python3 -m astrid packs new",
        description="Create a v3 role-based pack starter.",
    )
    parser.add_argument(
        "pack_id",
        help="Pack identifier (lowercase, digits, underscore; e.g., my_project).",
    )
    parser.add_argument(
        "--starter",
        default="standalone",
        help="Authoring journey: standalone, wrapper, or nested.",
    )
    parser.add_argument(
        "--role",
        action="append",
        choices=_STARTER_ROLES,
        dest="roles",
        help="Role to emit; repeat for a mixed starter (default: action).",
    )
    parser.add_argument(
        "--destination",
        dest="destination",
        help="Pack root to create (nested defaults to integrations/astrid).",
    )
    parser.add_argument(
        "--dependency",
        default="external-package",
        help="External package name for the wrapper journey.",
    )
    parser.add_argument(
        "--external-module",
        default="external_package",
        dest="external_module",
        help="Importable module used by the wrapper action.",
    )
    parser.add_argument(
        "--point",
        dest="point",
        help="Scaffold a starter contribution to this extension point.",
    )
    parser.add_argument(
        "--key",
        dest="key",
        help="Contribution key for --point (default: the point name).",
    )
    args = parser.parse_args(argv)
    return _create_pack_skeleton(
        args.pack_id,
        starter=args.starter,
        roles=tuple(args.roles or ()),
        destination=args.destination,
        dependency=args.dependency,
        external_module=args.external_module,
        point=args.point,
        key=args.key,
    )


# pack list
# ---------------------------------------------------------------------------


def _list_discovered_packs() -> int:
    """Render the source/manifest pack list."""
    for pack in discover_packs(packs_root()):
        if pack.visibility != "hidden":
            print(f"{pack.id}\t{pack.name}\t{pack.version}")
    return 0


def cmd_list(argv: list[str]) -> int:
    """List source and explicitly configured external packs.

    Usage: python3 -m astrid packs list
    """
    parser = argparse.ArgumentParser(
        prog="python3 -m astrid packs list",
        description="List source and explicitly configured external packs.",
    )
    parser.parse_args(argv)  # no arguments, just parses --help
    return _list_discovered_packs()


# ── Grouped-output helpers (used by _handle_list / _handle_status) ──────────


def _group_packs_by_domain(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        taxonomy = row.get("taxonomy")
        if isinstance(taxonomy, dict):
            domain = taxonomy.get("domain")
        else:
            domain = row.get("domain")
        label = str(domain or "general")
        groups.setdefault(label, []).append(row)
    return [
        {
            "group_by": "domain",
            "value": domain,
            "taxonomy": {"domain": domain},
            "packs": sorted(group_rows, key=lambda pack_row: str(pack_row["id"])),
        }
        for domain, group_rows in sorted(groups.items())
    ]


def _with_grouped_payload(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"packs": rows, "groups": _group_packs_by_domain(rows)}


def _format_list_row(row: dict[str, Any]) -> None:
    taxonomy = row.get("taxonomy", {})
    print(
        f"{row['id']}\t{row['name']}\t{row['version']}\t"
        f"origin={row.get('origin', taxonomy.get('origin', ''))}\t"
        f"modified={'unknown' if row.get('modified') is None else str(row['modified']).lower()}\t"
        f"tier={taxonomy.get('install_tier', '')}\t"
        f"type={taxonomy.get('pack_type', '')}\t"
        f"stability={taxonomy.get('stability', '')}\t"
        f"support={taxonomy.get('support', '')}\t"
        f"{row['description']}"
    )


def _format_status_row(row: dict[str, Any]) -> None:
    validation = row["validation"]
    taxonomy = row.get("taxonomy", {})
    print(
        f"{row['id']}\t{row['effective_status']}\t{row['visibility']}\t"
        f"errors={validation['errors']}\twarnings={validation['warnings']}\t"
        f"origin={taxonomy.get('origin', '')}\t"
        f"tier={taxonomy.get('install_tier', '')}\t"
        f"type={taxonomy.get('pack_type', '')}\t"
        f"stability={taxonomy.get('stability', '')}\t"
        f"support={taxonomy.get('support', '')}\t"
        f"{row['description']}"
    )


def _print_grouped_rows(rows: list[dict[str, Any]], *, row_formatter: Any) -> None:
    for index, group in enumerate(_group_packs_by_domain(rows)):
        if index:
            print()
        print(f"taxonomy: domain={group['value']}")
        for row in group["packs"]:
            row_formatter(row)


# ── Handler wrappers used by build_parser ───────────────────────────────────


def _handle_validate(args: argparse.Namespace) -> int:
    """Handler for ``packs validate``."""
    pack_root = _validate_pack_path(Path(args.path))
    report = _validation_report(pack_root)
    extensions = validate_root_extensions(pack_root, point=getattr(args, "point", None))
    errors = [*_validation_errors(pack_root, report.errors), *extension_problem_lines(extensions)]
    warnings = report.warnings

    if getattr(args, "json", False):
        payload = report.to_dict()
        payload["extensions"] = extensions
        payload["errors"] = errors
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0 if not errors else 1

    if errors:
        _print_validation_dispositions(report)
        raise AstridError(
            "\n".join(errors),
            recovery_command="Fix the validation errors listed above and re-run: python3 -m astrid.core.pack.cli validate",
        )

    if args.warnings and warnings:
        for warning in warnings:
            _eprint(f"warning: {warning}")

    resolved = pack_root.resolve()
    if is_first_party_packs_root_candidate(resolved):
        print(f"valid: {resolved} (context={report.context})")
        _print_validation_dispositions(report)
    else:
        print(f"valid: {resolved} (context={report.context})")
        _print_skipped_entries(report)
    return 0


def _handle_new(args: argparse.Namespace) -> int:
    """Handler for ``packs new``."""
    return _create_pack_skeleton(
        args.pack_id,
        starter=getattr(args, "starter", "standalone"),
        roles=tuple(getattr(args, "roles", None) or ()),
        destination=getattr(args, "destination", None),
        dependency=getattr(args, "dependency", "external-package"),
        external_module=getattr(args, "external_module", "external_package"),
        point=getattr(args, "point", None),
        key=getattr(args, "key", None),
    )


def _handle_list(args: argparse.Namespace) -> int:
    """Handler for ``packs list``."""
    try:
        packs = _filtered_packs(args)
    except PackValidationError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    from .cli_manage import origin_and_modified

    rows = []
    for pack in packs:
        row = _pack_payload(pack)
        row["origin"], row["modified"] = origin_and_modified(pack)
        rows.append(row)
    if args.json:
        print(json.dumps(_with_grouped_payload(rows), indent=2, sort_keys=True))
        return 0
    _print_grouped_rows(rows, row_formatter=_format_list_row)
    return 0


def _handle_status(args: argparse.Namespace) -> int:
    """Handler for ``packs status``."""
    packs = _filtered_packs(args)
    rows: list[dict[str, Any]] = []
    for pack in packs:
        errors, warnings = validate_pack(pack.root)
        payload = _pack_payload(pack)
        payload["effective_status"] = _effective_status(pack)
        payload["validation"] = {
            "errors": len(errors),
            "warnings": len(warnings),
            "error_messages": errors,
            "warning_messages": warnings,
        }
        rows.append(payload)
    if args.json:
        print(json.dumps(_with_grouped_payload(rows), indent=2, sort_keys=True))
        return 0
    _print_grouped_rows(rows, row_formatter=_format_status_row)
    return 0
