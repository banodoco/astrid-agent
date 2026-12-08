# Media ids

The contract is the module docstring of `astrid/sdk/media_ids.py`. This page is the short version.

## Display

A media item is shown by its **short id**: the shortest prefix of its digest that is unique among the project's media digests (run files included, other projects not), at least 8 hex characters, lowercase, with no `sha256:` label. If another digest shares the prefix, the display grows until it is unique, as git does. The minimum stays 8 even where fewer would be unique, so a displayed id is never refused as too short.

`short_media_ids(digests, universe=None)` computes it for a batch (`universe` widens the set it must be unique within); `short_media_id(digest, project_digests)` for one digest. The Runtime will later return `short_id` on every media row, and clients will prefer it.

The full 64-hex digest is hidden from people. It appears only in `--json` output and in receipts and logs, where it is printed followed by the short id.

### Where a finished task's output id appears

| Command | Shows |
| --- | --- |
| `tasks follow` | `completed task=… run=… output=cut-r8.mp4 media=7f8ca79f` (first non-log output) |
| `tasks show` | an `outputs:` section: role, file name, short id, media type, and a count of logs (`tasks logs` shows them) |
| `tasks list`, `runs list` | the OUTPUT column: `cut-r8.mp4 7f8ca79f` |
| `runs show` | the same `outputs:` section, read from the run's tasks |
| `generate` (waiting) | `media: 7f8ca79f  cut-r8.mp4` per delivered output; the JSON payload lists them in `delivered` with the full digest |
| `timelines render --wait` | `media: 7f8ca79f  cut-r8.mp4` per non-log output |
| `media show`, `media import` | `media: 7f8ca79f  cut-r8.mp4  video/mp4` |
| `timelines show` | each clip line: `<asset key>  media 7f8ca79f` |

Growth past 8 characters uses the project's digests wherever the command can read them cheaply: `tasks follow`, `tasks show`, `tasks list`, `runs show`, `generate` and `timelines render --wait` read the project's media listing once, and only when a finished output has a digest; `media import` reads it once; `media show` takes the id the resolver grew from the same listing it already reads. If the listing cannot be read, 8 characters are printed and the resolver refuses an ambiguous id. `runs list` prints 8 (no extra read). The `timelines show` views have no project listing, so ids grow within the timeline's own media.

Clip lines in `timelines show` (the cut table, `--clips`, `--at`) print the clip's media as `media <id>`. An asset key that embeds a whole 64-hex digest (`initial-40da36c6…`, 72 characters) is left off those lines: the Runtime makes that digest from the asset variant, not the file, so it is usually not a media id, and shortened beside the real one it reads like a second id that resolves to nothing. A readable key (`s02-take`) still shows before the media id. In the asset views (`timelines show TL KEY`, `find --asset`) the key is the address, so there it is shown with the digest cut to 8 characters (`initial-40da36c6`). This is display only: stored keys are never renamed, the shortened form is accepted wherever the address view resolves a key (`timelines show TL KEY`, `find --asset`), and `--json` keeps the key and the full digest. New keys made from a file or handle name get the short form.

`MediaRef.short_id` is grown against the project's digests: `media show` returns `short_id` on its row and the resolver uses it.

## Input

One resolver, `resolve_media_ref(client, project, ref) -> MediaRef`, scoped to one project, accepts:

| Form | Meaning |
| --- | --- |
| `74b9c3d7` (or any unique prefix of 8+ hex) | a short id; the `sha256:` label is optional |
| `sha256:<64 hex>` or bare 64 hex | the full digest |
| `run:<run>[/<port>][#n]`, `task:<task>[/<port>][#n]` | the n-th output of a run or task |
| `ref:<name or id>[#n]` | a reference's primary image, or its n-th media |

A bare 64-hex string is always a digest; a bare 8-63 hex string is a prefix. Input is normalised first: whitespace and trailing punctuation are stripped, a trailing `...` or the ellipsis copied from a truncated display is dropped, hex is lowercased. `run:`, `task:` and `ref:` resolve inside the given project, and the media they name must belong to it.

`MediaRef` carries `digest`, `short_id`, `filename`, `media_type`, `size` and `source_handle`. `resolve_media_digest(client, project, ref)` returns just the digest (and needs no lookup for a full digest). `resolve_media_id` is a deprecated alias of it.

Registry entries written by the timeline SDK (a dict-form asset with `media_id`/`content_sha256`, a swap) resolve any of these forms first and store only the canonical digest; `require_canonical_digest` guards the write, and `content_sha256` keeps the registry's bare-hex spelling.

Options that take a path or a media id (`generate --ref`, `--image-ref`, `--video-ref`) try the file first. A bare 8-63 hex argument that is also a file in the working directory is refused: write `./name` or the `sha256:` form.

### Refusals

`MediaIdError.kind`:

- `empty`
- `malformed`: not a media id in any form, including non-hex text
- `too_short`: hex under 8 characters
- `miss`: nothing in the project matches
- `ambiguous`: several match; the message and `matches` list up to 10 as `{short_id, digest, filename, media_type}`, and `total` counts them all

`code` keeps its DomainResult value for compatibility.

## Storage

Never persist a prefix, a short id or a handle. Every write stores the canonical full digest, `sha256:<64 lowercase hex>`. The guard is `require_canonical_digest`, applied at the write boundary (shot plans, `references create`/`associate`, `shots add`); those paths resolve their input first.

## Classification

`listed_by_default(row)` says what a media listing shows without `--all`: image, video or audio, excluding thumbnails and derived artefacts where the row's `role` or `relation` says so. Masks stay listed. It only controls default listing: `--all` shows everything and every id resolves regardless, so never use it to reject input. A Runtime-side classification is a follow-up project.

## Later (follow-up plan)

A Runtime resolve route, with `kind` on the wire: malformed and too_short 400, miss 404, ambiguous 409 with the matches.

Skills teach ids as `<media-id>` with one real-looking example, `74b9c3d7`, and the note: ids are project-specific; run `media list`.
