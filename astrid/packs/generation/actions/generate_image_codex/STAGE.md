# Managed Codex Image Generation

The public `generation.generate_image` SDK entrypoint selects this runtime
profile when `execution="codex"`. Cloud generation retains its own profile.
No catalog model is needed: invoke with only `mode`, `execution="codex"`
and `prompt` (plus any references). A catalog `model` given for
compatibility is ignored with a warning and never appears in receipts.
Use `--input model=MODEL` to
select the Codex model and `--input reasoning=high` to set its reasoning
effort (low, medium, high, or xhigh; default high). The receipt records the
requested Codex model, or the model reported by Codex when available. This
identifies the Codex model, not necessarily the underlying image tool model.
Set `ASTRID_CODEX_BIN` to an absolute executable path when Codex is outside
the Runtime worker's PATH.

Managed attempts also publish `codex-session.json` as a temporary managed log.
It includes bounded stdout/stderr, available rollout JSONL events, and
`image_tool_calls` with each image tool's exact prompt and supplied size or
quality arguments. In verbatim mode result metadata also records
`prompt_rewritten` by comparing the actual tool prompt with the expected prompt.
Credential fields and URL query strings in rollout events are redacted. The diagnostics retention
request defaults to 900 seconds and can be set with the optional
`diagnostics_retention_seconds` input or `ASTRID_CODEX_DIAGNOSTICS_RETENTION_SECONDS`.
The artifact remains optional when no managed attempt home is present, and a
missing rollout does not fail generation.

`image_ref`, `style_ref`, and `brand_ref` are optional, ordered managed CAS
image descriptors, each with digest, safe filename, media_type and size_bytes.
Each reference is limited to 16 MiB. `edit` requires `image_ref`. Attach the
source frame first, the character style guide second, and the brand guide
third. `extra_refs` accepts an ordered list of managed image descriptors or
digests with optional role text. There may be at most four references total;
missing named references are omitted, never replaced with paths.

`prompt_mode` defaults to `agent`, which keeps the current prompt-writing
instructions. Set `--input prompt_mode=verbatim` to instruct Codex to call the
image tool exactly once, use the caller's prompt unchanged, and make no other
tool calls. Reference role lines precede the caller's prompt as a short
preamble in the tool prompt.

Count is 1–4; default timeout is 600 seconds per image. `size`, `quality` and
`background` are prompt hints. Explicit `WxH` sizes are also center-cropped
and resized to the requested dimensions; alpha remains a hint.
The task uses the host broker with declared OpenAI/ChatGPT routes and an
enforced 512 MiB scratch / 257 MiB output envelope. Codex auth is copied with
private permissions into attempt scratch and removed at completion; generated
images and session files stay in scratch until the runtime publishes outputs.
Missing authentication fails without selecting a different provider.
