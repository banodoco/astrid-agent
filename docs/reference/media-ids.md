# Media ids

The contract is the module docstring of `astrid/sdk/media_ids.py`. This page is the short version.

## Display

A media item is shown by its **short id**: the shortest prefix of its digest that is unique among the project's media digests, at least 8 hex characters, lowercase, with no `sha256:` label. If another digest shares the prefix, the display grows until it is unique, as git does. Full 64-hex digests are shown only in `--json` output and in receipts.

## Input

One resolver, `resolve_media_ref(client, project, ref)`, scoped to one project, accepts:

| Form | Meaning |
| --- | --- |
| `74b9c3d7` (or any unique prefix of 8+ hex) | a short id; the `sha256:` label is optional |
| `sha256:<64 hex>` or bare 64 hex | the full digest |
| `run:<run>[/<port>][#n]`, `task:<task>[/<port>][#n]` | the n-th output of a run or task |
| `ref:<name or id>[#n]` | a reference's primary image, or its n-th media |

Refusals are distinct:

- **ambiguous**: the prefix matches several media; the message lists each by short id and filename.
- **miss**: nothing in the project matches.
- **malformed**: the text is not a media id in any form.
- **too short**: a hex prefix under 8 characters.

## Storage

Never persist a prefix, a short id or a handle. Every write stores the canonical full digest, `sha256:<64 lowercase hex>`. The resolver returns only that form, and `require_canonical_digest` is the guard for any write.

## Classification

Real media (image, video, audio) is told apart from run files (logs, JSON receipts, zips, code) by `media_type`, through `is_placeable_media(row)`. A Runtime-side classification is planned as a follow-up project; use the helper, not the `media_type` test.
