The pack also declares one panel and one data format, both of them examples:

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

Check it, then install it. Start the editor from source in its own terminal and
leave it running: `npm run dev:local`, from the App checkout. It prints the
`--toolchain` path to use below. In this terminal, name the pack by its full path:

```bash
astrid packs validate __PACK_PATH__
astrid packs add __PACK_PATH__ --pack-id __PACK_ID__ --packs-root ~/Astrid/packs --toolchain <the printed path>
```

`add` shows the pack's source, its permission declarations and any default
companions it would install together with it, and installs only after you answer
`y`. Add `--yes` only in automation the owner has already approved for exactly
that pack and group; never to get past the review.
