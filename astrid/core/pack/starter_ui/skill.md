---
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
adds one, edits a title in place, and ticks items. Each note has one write in flight
at a time, then the newest text; a tick or a word is called saved only once the store
has it, and a failed save stays on screen with a Save button. When the note changed
underneath the person, the panel keeps their text and asks: "Keep mine" replaces only
the stored version they were shown, and "Use the stored note" drops their text. So
ask before replacing a note an agent has changed since you read it. The panel also
tells the editor when it has unsaved or in-flight work.

## Limits

- A note belongs to one project. The same pack in two projects has two documents,
  and a document cannot be shared or moved between projects.
- Keep one note under 256 KiB and this format to hundreds of notes.
- There is no history: a version is the compare-and-swap stamp for a whole-document
  write, not a revision to go back to.
