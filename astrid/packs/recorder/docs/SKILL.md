---
name: recorder
description: Write and edit the Recorder's scripts, cards and pickups as project data, so the panel in the video editor reads what you wrote. The person records takes in the panel and adds them to Astrid; a take in Astrid is a `recorder.take` document you can read, and a take still on their device is invisible to you.
---

# Recorder

The Recorder is a panel in the video editor with four views of one document: **Script** (the whole script as cards), **Rehearse** (one card at a time, large, with a timer), **Record** (read the script to camera, or to the microphone alone, and keep the takes) and **Pickups** (the single lines said differently). A person reads and fixes words in the panel; you own the same document, so what you write turns up there and what they write is what you read next.

**Recording exists, and it is the person's.** In Record they turn on the camera or microphone, press Record, read the cards, and Stop. A card's `target_seconds` is how long the card should take to say; it is not a take. Never start a recording for them or offer to.

**Where takes live.** A take is recorded into the person's browser and stays on their device until they press **Add to Astrid** in Record. Nothing is sent before that, and you cannot add one, start one or press it for them. A take that is only on their device is invisible to you: you cannot list, play, count or place it, so never say a take exists, was kept or is on the timeline unless you have read its document. If they say they recorded one, ask them to add it to Astrid.

The browser's copy is the only copy the Recorder keeps, and the browser may clear it when the computer runs low on space. So a take that finishes is also saved as a file in the person's **Downloads** folder, unless they have turned that off in Record's setup (it is on to begin with). That file is the same one the **Download** button beside a take saves. You cannot read or list that folder, and you cannot tell whether a copy was written: never say a file is there, and never tell the person their take is safe in Downloads.

Adding stores the recording in the project's gallery and writes one `recorder.take` document for it, then clears the copy on the device. Once it is in Astrid you can read it, and the person sees it under Takes as **In Astrid**:

```bash
astrid documents list --project <project> --kind recorder.take --json
astrid documents show --project <project> --json <document-id>
```

A take document belongs to the script in its `subject.id` and is never a copy of it: `prompts` holds the exact words that were on screen, `marks` the seconds of the take's own media each card covers (empty when the card times could not be matched, with `cards_note` saying why), `completion` is `partial` when recording stopped early (`partial_reason` says why), `audio` is what the browser reported about the sound, and `media` and `generation` name the stored recording. Read a take; do not write one or change one. Archiving is the only edit, and it is `archived_at`.

**What `app.recorder` means.** A timeline clip made from a take carries `app.recorder.take_id`, the document id of that take, and sometimes `mark_id`, one mark of it. It is how you get from a clip back to the words that were read for it: read the take document by that id. Nothing else is stored under `app.recorder`; the words and the media stay in the take. The person puts a take on the timeline with **Add to timeline** (at the playhead, undone with one undo); you do not place takes.

**Words to leave alone while they record.** You cannot tell when a recording is under way, so when the person says they are about to record or are recording, make no changes to the words of the cards being read until they say they have stopped: a card's `title`, `lines` `text`, `points`, `direction` and `target_seconds`, and a pickup's `text_override`, `points` and `direction`. The panel freezes the words when they press Record, so a change made during the take is not what they read, and the take keeps the words it showed. For the same reason, keep every existing card, line, point and pickup `id` as it is: a take names the cards it read by their ids. Other changes, such as adding a card at the end, can be made as normal; say in one line what you changed.

## The document

One script is one `recorder.script` document, format version 1, scoped to the project:

```json
{
  "schema": "recorder.script/v1",
  "subject": { "kind": "project", "id": "project-1" },
  "title": "Bench build",
  "cards": [
    {
      "id": "c1", "label": "1", "title": "The bench",
      "lines": [ { "id": "l1", "label": "1a", "text": "This bench has been here for years." } ],
      "points": [], "direction": null, "target_seconds": 5, "visual": null
    }
  ],
  "pickups": [],
  "archived_at": null
}
```

Cards are read in the order they appear, and a card's lines in theirs. `label` is the short name shown beside the card (`"1"`, `"4b"`), `title` is what the card is called, `points` are what to land, `direction` is how to say it, and `visual` is what is on screen (a note, and optionally media with a `from`/`to` range).

## Reading and writing it

```bash
astrid documents list --project <project> --kind recorder.script --json
astrid documents show --project <project> --json <document-id>
astrid documents create --project <project> --kind recorder.script --format json --file script.json
astrid documents update --project <project> --format json --expected-version <version> --file script.json <document-id>
```

The same four come over MCP as `documents_list`, `documents_show`, `documents_create` and `documents_update`. Every write sends the whole document back; read it first and change what you mean to change.

Rules that keep your edits and the panel's from fighting:

- Keep every existing `id` exactly as it is. A new card, line, point or pickup gets a new id of its own; two items sharing one id make the script unreadable and the panel will refuse to open it.
- Send the whole document, never a fragment, and pass back the `--expected-version` you read.
- A write refused for a stale version means someone else wrote first. Read the document again and compare each item you changed, by its `id`, with what you read before: if every one of them is still where it was and says what it said, reapply your change to what is there now and write again. If one of them was changed, moved or removed, stop: tell the person what is different now, and ask which to keep. Check the pickups again before any removal, because the other write may have added one.
- Leave `schema` and `subject` alone, and `archived_at` as `null` unless the script is being put away.

## Cards and pickups

To add a card, append one to `cards`; to move it, reorder `cards`; the same for `lines` inside a card, and for `points`.

**Check the pickups before you remove a line, or a card that holds lines.** A pickup's `line_id` must name a line that is still in the script, whatever its `status` — `open`, `recorded` or `dismissed` — and the panel refuses to open a script where one does not. List the pickups that point at what you are about to remove:

```bash
jq '[.pickups[] | select(.line_id == "l2") | {id, status, title}]' script.json   # once per line id you would remove
```

- None point at it: leave the line (or the card) out and keep the rest in order.
- Some do: do not remove it yet, and do not touch the pickups. Tell the person which pickups are on it and what each one is (its `title` and `status`), and ask: keep the line, retarget the pickups to a line that stays (say which), or delete the pickups. A `recorded` or `dismissed` pickup is the record of what they did, so deleting it loses that record — say so. Making a pickup `dismissed` does not free its line; it stays in the document and still points at the line.
- Only after they answer, make exactly that change in the same write as the removal, and say what you did.

A pickup is one line said differently: `line_id` names the line it replaces, `text_override` is the replacement wording (`null` reads the card's line as it stands, which is what the panel shows), and `points`, `direction` and `target_seconds` override the card's when they are set. Make a new one `open`, and reword it by writing its `text_override`.

`status` belongs to the person. `recorded` and `dismissed` say what they did with the words, and only they know that, so **change `status` only when they ask you to** — recording a pickup never marks it recorded, and after a take the panel offers them "Mark recorded" to press — never to tidy up, and never to close a pickup you think has been dealt with. Two things follow. When you are asked to set it, set exactly the one asked for and say what you set. And when a pickup is not needed any more, ask: a pickup that is wrong as words is reworded, or deleted once they agree, while one that was read or set aside is left as it is, because that is the record of what happened.

The panel reads again when it is shown and when the window comes back, so after a write, say in one line what changed.
