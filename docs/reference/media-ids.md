# Media ids

The contract is the module docstring of `astrid/sdk/media_ids.py`. This page is the short version.

## Display

A media item is shown by its **short id**: the shortest prefix of its digest that is unique among the project's media digests (run files included, other projects not), at least 8 hex characters, lowercase, with no `sha256:` label. If another digest shares the prefix, the display grows until it is unique, as git does. The minimum stays 8 even where fewer would be unique, so a displayed id is never refused as too short.

`short_media_ids(digests, universe=None)` computes it for a batch (`universe` widens the set it must be unique within); `short_media_id(digest, project_digests)` for one digest. The Runtime will later return `short_id` on every media row, and clients will prefer it.

The full 64-hex digest is hidden from people. It appears only in `--json` output and in receipts and logs, where it is printed followed by the short id.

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
