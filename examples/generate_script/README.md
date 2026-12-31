# Isolated generation scripts

`generate script` runs one Python file you wrote inside an OS-confined child, and
sends its provider request through the host. It is the route for a provider call
no entry covers yet — a hosted model that is not in the catalog, or a request
shape no pack exposes — without adding a pack and without the script ever holding
a credential.

- Worked example: [`gemini_nano_banana_3.py`](gemini_nano_banana_3.py)
- Capability: `generation.generate_script`
- Only provider today: `vertex`

## The contract

A script defines exactly one top-level function:

```python
def generate(job, post, out):
    ...
```

- `job` is the frozen request: `prompt`, `model`, `provider`, `params` (the
  `--params` object) and `max_calls`. It is read-only, and it carries no token,
  no project credential and no endpoint.
- `post(payload)` sends one JSON object to the single admitted provider endpoint
  and returns the decoded JSON object the provider answered. `--max-calls` caps
  how many calls the script may make; the run is refused beyond it.
- `out.write(bytes)` is the whole result: the raw bytes of one image (PNG, JPEG
  or WebP). The runner parses the header, checks the dimensions and decodes the
  bytes before the image is published, so a truncated or mislabelled file fails
  the run instead of reaching the project.

The script is read once, by SHA-256. That digest drives the code consent token,
the paid request digest and the private copy the child executes, so editing the
file after admission cannot change what was approved or what runs.

## What the script cannot do

Isolation is an OS profile, not a promise: the child runs under macOS
`sandbox-exec` (`deny default`), reports the backend `macos-sandbox-exec`, and
is limited to a 120-second wall clock, 512 MiB of memory and a 64 MiB output.

- **No network.** The profile denies `network*`; the script's only route to a
  provider is `post`, which the host sends through its admitted loopback broker
  to the one destination the approval names.
- **No subprocesses.** `process-fork` is denied, so a script cannot shell out to
  a tool that has the privileges it does not.
- **No credentials.** The child's environment is fixed and contains no token.
  The host acquires the provider token at transport time, in its own process.
- **No reach.** Reads are limited to the interpreter and the run's private
  staging directory; writes are limited to that directory's `out/` and `tmp/`.
- **Fails closed.** If `sandbox-exec` is missing, or the host is not macOS, the
  run is refused — unconfined Python is never executed as a fallback.

Imports resolve against the interpreter's own installation, so the standard
library works normally — the `base64` in the example is an ordinary module-level
import. Any other path, and the environment the run was launched from, is not
readable.

## Vertex credentials

Set these in the environment that runs Astrid, or in Astrid's shared
`astrid.env` credential store. A script run acquires its token on the host in
this order:

| Setting | Meaning |
| --- | --- |
| `GOOGLE_CLOUD_PROJECT` | The Google Cloud project. `--vertex-project` overrides it; `VERTEX_PROJECT` and `GCLOUD_PROJECT` are the fallbacks. |
| `GOOGLE_VERTEX_LOCATION` | The Vertex location, default `global`. `--location` overrides it; `GOOGLE_CLOUD_LOCATION` is the fallback. The location selects the one admitted destination (`aiplatform.googleapis.com:443` for `global`, `<location>-aiplatform.googleapis.com:443` otherwise). |
| `GOOGLE_CLOUD_ACCESS_TOKEN` | A ready access token, used first when it is set. |
| `GOOGLE_APPLICATION_CREDENTIALS` | A credentials file the host uses to mint a token when no ready token is set. |
| `ASTRID_VERTEX_TOKEN_COMMAND` | A host helper command whose stdout is the token, used last. |

**Never put a token in a script, in `--prompt`, or in `--params`.** Nothing you
write in the script is secret-bearing: the request leaves the machine through the
host, and the credential is attached there.

## Models

`gemini-nano-banana-3` is the name this example is written for; it is not a
guarantee that such a model exists in your project. `--model` must name a model
your Vertex project actually serves for `generateContent`, which is why the
commands below pass `$VERTEX_MODEL`. The model, the provider destination and the
request digest are bound into the approval, so changing the model changes the
approval you need — preview again after any change.

## Run one

**1. Preview.** A dry run computes everything and calls nothing:

```sh
python3 -m astrid generate script examples/generate_script/gemini_nano_banana_3.py \
    --project "$ASTRID_PROJECT" --placement machine --provider vertex \
    --model "$VERTEX_MODEL" --prompt "A greenhouse floating above Lisbon" \
    --dry-run --json
```

The JSON names `script_sha256`, the `code_consent_token` (`code=<12-hex>`, the
first twelve hex characters of that digest), `request_sha256`, the
`provider_binding`, the `destination` and the settlement effect. Nothing is
executed, no approval is spent and no token is acquired.

**2. Consent to the code.** Read the script, then pass the preview's token. This
is consent to *exactly these bytes*, and it is independent of any paid approval:
a bare `code`, or a token for other bytes, grants nothing.

**3. Get the approval.** A paid provider call needs a host-issued
`PaidCallApproval`, identified by its 64-hex digest. Show the operator the
`project_id`, the `provider_binding` and the `request_sha256` from step 1, and
pass what they return as `--approval-ref`. The approval is bound to that exact
script, provider, model, destination, request and call count; a mismatch is
refused. How an operator issues one is described in
[`astrid/packs/cloud_tools/docs/SKILL.md`](../../astrid/packs/cloud_tools/docs/SKILL.md).

**4. Execute.**

```sh
python3 -m astrid generate script examples/generate_script/gemini_nano_banana_3.py \
    --project "$ASTRID_PROJECT" --placement machine --provider vertex \
    --model "$VERTEX_MODEL" --prompt "A greenhouse floating above Lisbon" \
    --consent "code=$SCRIPT_CONSENT" --approval-ref "$APPROVAL_REF"
```

One approval funds one provider submission. A second run with the same approval,
or a retry after an uncertain failure, is refused rather than spending twice.

## Read the result

Every run writes `manifest.json` next to the image in its run directory:

```json
{
  "schema_version": 1,
  "kind": "generation.generate_script",
  "provenance": {"source": "ad_hoc_script", "script_sha256": "…"},
  "model": "…", "provider": "vertex", "destination": "aiplatform.googleapis.com:443",
  "calls_made": 1, "sandbox_backend": "macos-sandbox-exec", "duration_ms": 4210,
  "outputs": [{"path": "output.png", "mime_type": "image/png", "width": 1024,
               "height": 1024, "bytes": 1483211, "sha256": "…"}]
}
```

`provenance.source` is `ad_hoc_script` — this result came from a script, not from
a catalog entry — and `provenance.script_sha256` is the digest of the bytes that
actually ran, so it must equal the `script_sha256` step 1 reported. `outputs[0]`
names the image, its dimensions and its own SHA-256, and `calls_made` says how
many provider calls the run spent.

The result is published into the project as a normal one-image generation, so the
usual destination flags (`--variant-of`, `--promote`, `--timeline`, `--track`,
`--at`, `--for`, `--destination-json`) apply to it.
