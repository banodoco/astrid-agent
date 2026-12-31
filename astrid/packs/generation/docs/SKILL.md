---
name: generation
description: >
  Generate images, video and audio with `generate(entry, inputs, placement)`: pick
  where it runs (this computer, the user's own ComfyUI, or RunPod), run a ComfyUI
  workflow file, and set up or change the user's generation defaults.
---

# Generation

One front door: `generate(entry, inputs, placement)`. The entry says what it makes
(image, video or audio); `placement` says where it runs. `image`, `video` and
`audio` are the same call with the kind pinned.

## Set up my generation

Run this section at first use, and whenever the user says "set up my
generation" or "connect my ComfyUI". Skip it when the user asked for one specific
generation and the defaults already work.

It only reads until a step asks the user. Never launch, restart or touch the
user's ComfyUI or its queue. The one download is a default's missing models, and
only on the user's yes in the astrid-setup skill's first-image step. Never read or
print an API key; never write a change without that change's own yes.

Astrid commands here use the launcher; its path on each OS is in the
[astrid-setup skill's Launcher paths](../../setup/docs/SKILL.md#launcher-paths).
The blocks show the Linux path. Make a work folder first: `WORK=$(mktemp -d)`
(PowerShell: `$WORK = New-Item -ItemType Directory -Path (Join-Path $env:TEMP ([guid]::NewGuid()))`).
On Windows, replace the Linux prefix with `& "$env:LOCALAPPDATA\Astrid\run-astrid.cmd"`,
for example `& "$env:LOCALAPPDATA\Astrid\run-astrid.cmd" generate defaults --json`.
PowerShell continues lines with a backtick, not `\`.

1. **Read what is set.** `"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate defaults --json` (each slot and
   where its value came from) and `"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate targets --json` (the placement).
   To check a specific ComfyUI address without saving placement, run
   `"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate targets --placement URL`.
2. **Discover, read-only.** Scan for the user's ComfyUI, with its saved workflows:
   `"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate scan --json`
   (its details are in the [VibeComfy skill](../../vibecomfy/docs/SKILL.md#find-their-comfyui)). Check provider keys by presence
   only (for example `test -n "$FAL_KEY" && echo set`). For Wan2GP, ask for the
   folder if the user knows it, then check it:
   `python3 -m astrid.packs.vibecomfy.local wan2gp /abs/Wan2GP` (no launcher route for this one). Show one list of
   what was found, and what was not.
3. **Ask once which tool is primary**: their ComfyUI, Wan2GP, RunPod, or this
   computer's built-in engine. Save the placement only on a yes:
   `"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate settings set placement URL`
   (for a ComfyUI, `URL` is its address, such as `http://127.0.0.1:PORT`; see Placement).
4. **One question per default slot, four answers.** Read readiness from
   `"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate list --json`, then ask with the evidence: "you have X's
   models; set it as your image default?" No answer runs anything. Each has one undo:
   - **Keep Astrid's**, with its readiness shown. Nothing is written. Undo: none needed.
   - **Use one of yours**. Show their saved workflows from the scan, most recently
     edited first (`workflows_detail`, by `modified`). On a yes, fetch the chosen one
     read-only to `$WORK/workflow.json`, then save and pin it below as `FILE`:
     `curl -fsS "http://127.0.0.1:PORT/userdata/workflows%2FWORKFLOW" -o "$WORK/workflow.json"`
     (on Windows PowerShell, `curl.exe -fsS "http://127.0.0.1:PORT/userdata/workflows%2FWORKFLOW" -o "$WORK\workflow.json"`,
     since PowerShell 5.1 aliases `curl`). `WORKFLOW` is its scan name,
     percent-encoded: a space is `%20`, and a nested name keeps its `/` as `%2F`. Undo:
     the `restore:` command that the pin's `defaults set` prints (below).
   - **Another shipped entry**, or leave the slot to the pack default. Pin one from
     `generate list --json` with `"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate defaults set KIND MODE ENTRY`,
     or drop the user's pin with `"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate defaults unset KIND MODE`.
     Undo: the `restore:` command that `defaults set` prints after `Previous pin: X`.
     After a drop, pin the entry step 1 showed with `defaults set KIND MODE ENTRY` again.
   - **Create a new default when none of those fits**: a workflow of theirs that is a
     file on disk, not among the scan's. Save and pin it below as `FILE`. Undo:
     the `restore:` command that the pin's `defaults set` prints (below).
   - **Save and pin** (answers 2 and 4; `FILE` is the workflow, `NAME` the entry name).
     Preview first, which writes nothing:
     `"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate workflow FILE --as-entry NAME --dry-run --json`.
     On a yes, save, which queues nothing on any target:
     `"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate workflow FILE --as-entry NAME --no-run`.
     Then pin it: `"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate defaults set KIND MODE NAME`.
     It prints `Previous pin: X; restore: CMD` (`previous` and `restore` with `--json`);
     keep `CMD`, run through the launcher, as that pin's undo.
     The saved entry stays; delete `${VIBECOMFY_ENTRIES_DIR:-$HOME/.vibecomfy/entries}/NAME`
     only on a second yes.
5. **Show how to run each one** (the commands in the sections below), then offer one
   test generation. Run it only on a yes.
6. **List every change and its undo.** Undo a placement with
   `"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate settings unset placement`; a pinned default with
   the `restore:` command its `defaults set` printed. Say which changes were
   made and which were not.

If their ComfyUI is not running, say so, and ask the user to start it.

## Generate

```python
from astrid.sdk import generate

img = generate.generate("image/flux2_klein_4b_t2i", {"node:20.text": "a lighthouse keeper"}, placement="local")
img.outputs["artifacts"]   # runtime artifact references
```

The CLI has the same shape:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate list --json                  # entries and readiness
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate describe --entry ENTRY --json  # declared inputs, without checking readiness
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate image --entry image/flux2_klein_4b_t2i --inputs-json FILE --placement local --out outputs/
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate image --entry ENTRY --inputs-json FILE --json
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate image --entry ENTRY --inputs-json FILE --placement URL --json
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate video --entry h3 --inputs-json FILE --dry-run
```

`--dry-run` prints the plan without running it. `--out` puts the result in a
folder you name; without it, files land in `./outputs/<task-id>/`.

Until first-frame conditioning lands, image-to-video uses the image as a style and subject reference, not as the exact first frame; the first frame is not guaranteed to match the picture.

To cancel a stuck or unwanted generation, run
`"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" tasks cancel TASK_ID --project PROJECT`;
over MCP, use the `tasks_cancel` tool. It removes only Astrid's own job from the user's ComfyUI queue;
other jobs there are untouched.

## Say where the result goes

One optional `destination` says where a generation goes, in the request itself:
as a **variant** of an existing generation, **promoted** to that generation's
main result, and **placed** on a timeline at a time and track. Every part is
checked before any work starts, so a typo costs nothing, and it is applied once
the outputs land. No follow-up call is needed.

```python
from astrid.sdk import generate

out = generate.generate(
    "z-image", {"prompt": "warmer light"},
    placement="local",
    destination={
        "variant_of": "GEN",           # or {"generation_id": "…", "variant_id": "…"}
        "primary": "promote",          # default "preserve" keeps the current main result
        "timeline": {"timeline": "TL", "track": "V1", "at": 12.5, "for": 5.0},
    },
)
out.destination   # {"variant": {…}, "timeline": {"status": "placed", "clip_id": …}}
```

The CLI spells the same request as flags:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate image "warmer light" --entry z-image --variant-of GEN --promote --timeline TL --track V1 --at 12.5 --for 5.0
```

- `--variant-of GEN` appends the new result as a variant of that generation's
  main variant; `--variant-of GEN:VARIANT` names one variant exactly.
- `--promote` makes the new variant the generation's main result; without it the
  current main result is kept.
- `--at` is a time in timeline seconds, or `end` for the end of that track.
  `--for` sets the clip's length; the default is the output's own duration, or 5
  seconds for a still image.
- `--destination-json FILE` reads the whole object from a file instead; it cannot
  be combined with the flags above.

The generation is kept even if its placement cannot be made — the timeline moved,
or the track was removed while it ran. The result then says
`timeline.status: failed`, the command exits with status `4`, and it prints the
saved ids and the exact retry, which runs only the timeline step:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate land TASK_ID --timeline TL --track V1 --at 12.5
```

`generate land` is idempotent by task: running it again adds no second clip.

## Placement

A placement is where a generation runs. Three kinds:

- **`local`**: this computer, through Astrid's managed ComfyUI. Optional `device` picks a GPU index.
  If that engine is not installed, the run reports the install and its download size.
  The engine download runs only after the user's own yes.
- **`attached`**: the user's own ComfyUI at a loopback address, given as the endpoint.
  Astrid never starts or stops it. Pass the address as `--placement http://127.0.0.1:8188`.
- **`runpod`**: a rented RunPod GPU. Pass `--placement runpod`; it uses an already claimed
  machine. Claims and paid limits are in the [RunPod machine skill](../../runpod/docs/SKILL.md#runpod-generation-machines).

Resolution, the same for every call: the request, then the user's default
placement, then the built-in default (`local`). `--placement auto` means "use the
default". Set the default in the generation settings, not per call, unless the user
asks for one place just this time. Set a ComfyUI as the default, and undo it:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate settings set placement http://127.0.0.1:PORT
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate settings unset placement
```

Checking models: `--align check` (default) compares the workflow's models against
the target's inventory and refuses if one is missing. `--align trust` accepts the
workflow's declared models as present, unverified, and should be used only when the
user asks. `"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate align --entry ENTRY` inspects locked managed
assets; `--apply --consent user_env` installs them and only with that explicit consent.

A default's missing models on the user's own ComfyUI: the first command shows the
plan and writes nothing; the second downloads with that plan's digest, only on the
user's yes:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate fetch-models ENTRY t2i --comfy-url URL
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate fetch-models ENTRY t2i --comfy-url URL --apply PLAN_SHA256
```

**No local GPU or ComfyUI?** On Linux or Windows, run this once. On macOS, run
`uname -m` instead:

```sh
nvidia-smi --query-gpu=name,memory.total --format=csv,noheader
```

A capable Linux or Windows computer has one NVIDIA GPU with at least 12 GB of
VRAM, or meets the declared requirement of the default generation, if there is
one. Do not add memory across GPUs. Report what you found, and say if capability
is unconfirmed. Then offer one of these, each on its own yes:

**Astrid's managed engine** (`local`), on a capable computer where it is
available. On Windows the managed engine is not available yet; use your own running ComfyUI or RunPod.
Check the plan first. This installs nothing:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" engines install comfyui --dry-run
```

Run this only after its own yes. It installs a new ComfyUI on this computer and
leaves the user's own one alone:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" engines install comfyui
```

**RunPod** rents a GPU and costs money: hand over to the
[RunPod machine skill](../../runpod/docs/SKILL.md#runpod-generation-machines)
(installed name: `runpod`), and never ask for a key in chat.

The user can say no to both and set up generation later.

**Warm models.** A model that has loaded stays in memory between jobs, so the
next job that needs it starts without reloading. ComfyUI frees a loaded model
when a different model needs the room, so warmth is a convenience, never a
guarantee. Where it ends depends on where the job runs: on RunPod, when the
claim's idle time ends and the pod is released; on local-managed, after the idle
time, when the engine frees its memory. Astrid never restarts an attached ComfyUI
or unloads its models, so what stays warm there is up to that server.

### Mixing routes in one project

Where a generation runs is chosen per call, so one project can hold assets from
more than one route: a clip generated by the managed engine (`local`) beside an
image and music fetched from a hosted provider API. The placement model covers
`local`, `attached` and `runpod`; provider APIs are a separate route (see
[Provider APIs](#provider-apis)). Every produced file is stored content-addressed
and recorded on the timeline's asset registry, so an edit refers to media by
identity, not by path.

Reopening the project after a restart keeps its revision and its media identity:
each generated asset keeps its media id and digest, and the asset count is
stable. A `local` generation runs on this machine and contacts no provider; a
`runpod` or provider-API generation is the only one that may, and each outbound
call is recorded against the generation.

## Run a ComfyUI workflow file

A workflow file runs without any pack or entry:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate workflow FILE --placement local --inputs-json INPUTS.json
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate workflow FILE --placement http://127.0.0.1:8188 --inputs-json INPUTS.json
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate describe FILE --placement http://127.0.0.1:8188
```

For a rented GPU, claim a machine first in the [RunPod machine skill](../../runpod/docs/SKILL.md#runpod-generation-machines), then run the workflow with `--placement runpod`.

`INPUTS.json` is a JSON object of the workflow's declared inputs. List them with
`"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate describe FILE --json`; a prompt is usually a node input such as
`node:20.text`. A reference image is passed with `--edit FILE`; it is shipped with the
run, so the workflow does not need a path on the target. Add `--dry-run` first on any placement.

To turn a workflow into a named entry the user can run again, use
`--as-entry NAME` (it validates the inputs as it saves). `--no-run` with it saves
without queueing a run, which is how setup saves. `--replace` overwrites an
entry with the same name.

Adding your own entry or shortcut is a pack contribution through the
`vibecomfy.workflows` point, not a file the user edits by hand. Declare the entry
there with its kind, modes and default slots; `astrid generate describe` then shows
it. Keep one contribution minimal: one workflow file, one entry, and a dry run that
passes.

## Workflow setup: missing packs or models

Read the readiness result before running a workflow. Keep its issues and target
together when asking for help. The existing placement and missing-assets
instructions above apply until a subsection supplies a supported next step.

<!-- Plan 56 WS-6a: one editing slot per source card. Populate each slot
with its implementation; an empty slot promises no command or behavior. -->

### WS-9 — Exact requirements preview

With the paired public requirements producer installed, use
`astrid generate requirements FILE --placement TARGET --json` to preview a
JSON workflow file. This is read-only even without `--dry-run`: it does not
execute or save the workflow, install a node, download a model, or rent a
machine. ENTRY and Python or in-memory workflows are not supported here.
Use repeated `--add URL[@REF]` and `--add-model DEST=URL#sha256` for explicit
source declarations. Show the exact returned public plan and digest, selected
target, requirements, package/recipe evidence, and unknown or blocked gaps;
the public workflow view binds omitted semantics by hashes. A preview is not
an approval or a grant. Do not copy recognized inline credentials into a file
or command. A missing public producer is a block, not a reason to fall back to
a different plan. Show P56 warnings and obtain the person's exact code before
rechecking; the matching record is transient, not saved authorization. The
preview itself never applies (see WS-3 below). Do not substitute an installer
or fetch-models apply for this plan; if capacity, model placement or
dependencies are unknown, keep them unknown.

### WS-3 — Apply an approved plan

Apply needs a one-time custody home that only the person creates, with
`astrid generate requirements-enroll`; apply never creates it and refuses
`custody_unavailable` (exit 2, nothing written) until it exists. Then
`astrid generate requirements FILE --placement TARGET --entry NAME --apply DIGEST`
applies exactly the previewed plan with that digest and imports FILE into the
saved entry NAME, with its action record and lock. Code outside the catalog or
baked pins also needs the person's `--consent code=CODE`. A stale digest
refuses `plan_changed`; recheck and show the new plan. After a failure,
restart or interruption, run the same command with `--resume` (only remaining
actions run; a retry is never a new start) or `--inspect` (read-only). Astrid
never restarts ComfyUI and cannot yet verify a restart, so a plan that installs
a node pack does not finish through apply yet: today its install size is not
measured, so it refuses up front, and it would otherwise stop at
`restart_required`. A plan the writers cannot apply (for example an unknown
disk need or a model inside a node pack) refuses `not_applicable` and lists
its `blockers`.
After an Astrid or VibeComfy upgrade apply refuses `untrusted_issuer`;
`astrid generate requirements-enroll --reenroll` starts a new custody home and
does not carry old operations forward. On macOS and Windows apply is a beta
with a notice linking the tracking issue. The custody files are owner-only:
they keep other users out, not other programs running as the same user. Do not
claim more.

### WS-0a — Audio workflow readiness

A raw audio graph need not choose a catalog audio mode. Use
`generate workflow FILE --placement TARGET --dry-run --json` to check the
actual graph; an inferred `workflow` mode is valid for explicit raw audio.
The advisory need `audio_mode_unknown` alone does not block an explicit
workflow. Other binding ambiguities and missing assets still need resolution.

### WS-0b — Unresolved model references

A node with an unrecognised `model_name` loader role may report an unresolved
model reference. This is not a choice of workflow inputs or a guessed model
folder. Keep the node class, field and exact model label; use the actual
target's inventory to establish what is present. Do not treat it as a
downloadable file in `diffusion_models` without a declared destination.

### WS-0c — Node pack catalog

Resolve known node packs from VibeComfy's shipped catalog, not a working-directory
`custom_nodes.lock`. Use its exact repository and commit when giving manual
attached-target clone/checkout guidance. An explicitly supplied lock is scoped to
that caller. Writable target locks describe the installed environment; never
treat them as the implicit shipped catalog or write into the packaged resource.

### WS-0d — Save and replace an entry

Save without queueing with `generate workflow FILE --as-entry NAME --no-run`.
An existing name is refused unless you explicitly add `--replace`. Preview with
`--replace --dry-run --json` before asking for approval; the preview writes nothing.
On approval use `generate workflow FILE --as-entry NAME --replace --no-run`.
Save-only and save-preview commands do not require a particular run's media or
prompt; any supplied inputs are still validated. Generation requires its declared
run inputs. The new bundle is prepared before the entry manifest is switched; a failed import
does not erase the previous entry. Never delete an entry as a replacement fallback.

### WS-0e — Align a saved entry

Inspect a saved entry with `astrid generate align --entry ID --json`. Its
bundle's node-lock identities and model declarations are authoritative; a
different or missing bundle pin is not silently replaced by the shipped
catalog. Incomplete model declarations appear in `unlocked` as typed
`model_lock_incomplete` issues with the missing facts and a named repair step.
They are not downloadable models, and apply stops without asset writes until
the selected entry's declaration is complete. Supply verified source, SHA-256
and byte size through workflow authoring.
`--all` still inspects the catalog, not every saved workflow.

For a managed target, `--apply --consent user_env` cannot approve new code.
A non-shipped repository/commit/recipe requires a matching saved local code
approval; show the consent instruction if approval is absent. The controlled
restore path checks that approval again against the target's actual lock and
installs only its declared recipe. Do not infer approval from an existing checkout.

### WS-0g — Missing classes on every placement

A dry run checks missing node classes on every placement. A live target's
`object_info` determines what is actually loaded there; a managed or rented
target with deferred host readiness refuses unresolved providers before any
machine is claimed. A `missing_node_pack` issue names the missing class;
identify its providing pack before declaring a pinned source. When a local
engine is not installed, the same readiness result also retains
`engine_not_found`; missing packs are not hidden by that engine failure.
A cached schema does not establish installation. Only ComfyUI core evidence,
an exact catalog/bundle pin, or the shipped VibeComfy node registry on a placement
that links those nodes resolves the provider requirement. RunPod defaults to
alignment, which links the shipped nodes; explicit check/trust cannot assume
that link exists without evidence. Attached targets must report loaded nodes
in their own inventory. Actual host restoration, consent and loaded classes
still need verification.

### WS-7a — Node recipe declarations

Read each `extra.nodes` item as `{repo, commit, requirements_txt?, pip_no_deps?}`.
The optional requirements file is relative to the pinned repository; the optional
`pip_no_deps` list keeps its declared order. These are declarations, not permission
to install. A recipe hash covers both fields, including their defaults. Changing
the requirements path, a package requirement or its order changes that hash.
Never execute a pack's `install.py` or turn a recipe declaration into a shell command.

### WS-7b — Controlled recipe installation

<!-- WS-7b: fill this subsection in the same change as the card. -->

### LE-1a — Read issues and next steps

Keep the existing `ready`, `ready_with_warnings` and `blocked` statuses. For setup
issues carrying `fix_ids`, resolve those IDs in `fixes` and follow the array order.
Each fix names `who` (`agent` or `human`) and either an argument array `argv`, or
an `instruction` with `step` and `then_argv`. Show a human step to the person;
never treat it as an automatic command or skip it to run a later fix.

Replace every `<NAME>` in a command using that fix's `placeholders` explanation
before running it. Keep `attempt_count` with the result; it counts actual setup
attempts, not reads or displays. A warning does not authorize a repair. Legacy
issues without these fields retain their existing guidance; do not invent a fix.

### LE-2a — Approval identity and consent tokens

Treat workflow source refs and saved code approvals separately. An approval
records `{identity: {repo, commit}, recipe_sha256, approval_sha256, placement_class}`.
The commit is a full 40-character hash. Resolve placement before asking:

- `local`: Astrid's managed ComfyUI on the local machine. The `managed` selector
  resolves to this placement class.
- `attached`: the person's own ComfyUI, including one at a loopback address.
  Sharing the local host does not make it Astrid's managed target.
- `runpod`: a rented RunPod machine.

Use the resolved placement, never `auto` or the `managed` selector as the class.
A token is the first 12 hex characters of the approval hash. Changing the source,
recipe or placement invalidates it.

The entry's `code-approvals.json` keeps these records beside `entry.json`; a
source declaration alone grants no approval. The token is a confirmation of
what was shown, not proof of who typed it. Do not write approval records by hand
or assume that their presence makes a pack safe to run.

### LE-2b — Consent to unreviewed code

An unfamiliar node source stops with `status: blocked` and `needs_consent`.
Read its `instruction.step` to the person: it names each repository, full
40-character commit, dependency recipe, recipe hash and resolved placement.
The warning explains that the code can use the target's files, credentials and
network. Dependencies are resolved at install time; Astrid never runs a pack's
`install.py`.

Only after the person agrees, run the instruction's exact `then_argv`, including
each `--consent code=TOKEN`. `user_env` is separate permission and never approves
new node code. Bare `--consent code`, a stale token, a changed commit or recipe,
or a different placement returns the warning again.

`workflow --as-entry NAME --no-run` can save the approved declaration without
executing it. The approval is stored beside the saved entry and reused only
when source, recipe and placement still match. A dry run writes no approval.
On managed and rented targets, the host carries records separately from the
workflow declarations. The target checks the whole restore lock before git or
pip: an additional, changed or unapproved ref refuses the batch. No code
approval grants permission to rent a machine or install into an attached
ComfyUI.

### LE-4 — Lookup availability

VibeComfy's missing-node resolver returns evidence, not install permission. Its
`source_tier_status` distinguishes `matched`, `no_match`, `degraded` (some
evidence survives an incomplete lookup), and `unavailable`. Do not describe an
unavailable source as searched with no match. A registry schema permission
failure can leave a repository candidate with a warning and no usable schema.
Candidates are not runnable; lookup does not install code.

### LE-6 — Check the target after setup

On Astrid-managed local or RunPod alignment, doctor checks the same target
node-pack lock supplied to restore, not the shipped catalog. Drift and pin
checks use that lock; an explicitly missing or unreadable lock is a failure,
not an empty catalog. Doctor still checks the owned target schema. A removed
input can produce `workflow_validation_failed` with the node ID, class and
input name verified against the workflow. Use those labels to correct the
workflow or review a compatible pin; never bypass diagnosis. An attached
target is not granted managed installation permission by this check.

### LE-15 — Workflow inputs

Re-run a saved raw audio entry with
`generate audio --entry NAME --mode workflow --placement TARGET --dry-run --json`.
Use `--audio-ref FILE` when the graph declares exactly one audio input, or
`--input NAME=VALUE` for its declared ports. Remove `--dry-run` only after
readiness is satisfied and the user approves a run. This explicit mode does
not add a default music, TTS or sound-effects slot.

### WS-5 — Manager lookup

The ComfyUI-Manager extension map gives repository-keyed class evidence;
the custom-node list supplies additional metadata. A concrete class can resolve
to a repository even when registry lookup is unavailable. Treat the repository
as a candidate to review and pin, not evidence that the pack is installed,
approved, or runnable.

### WS-6a — Workflow setup guidance

Use the populated subsections for the behavior they describe. An empty subsection
does not introduce a command, install path or permission. Keep the user's requested
placement and the reported next step together throughout setup.

## Run an isolated generation script

A script file runs one `generate(job, post, out)` through a brokered provider,
with no pack, entry or target:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate script FILE \
    --project PROJECT --placement machine --provider vertex --model MODEL \
    --prompt "A greenhouse floating above Lisbon" --dry-run --json
```

The dry run executes nothing: it prints the script's SHA-256, its `code=<12-hex>`
consent token and the request digest that an approval binds. Read the file, then
re-run with `--consent code=TOKEN`; that consent names exactly those bytes and is
separate from the paid approval the run also needs, passed as
`--approval-ref DIGEST` from the operator who approved it. `--params` takes a
JSON object, `--max-calls` bounds the provider calls, and `--location` selects
the one Vertex destination.

The script never receives a credential: its child is confined by the OS, its
reads, writes and network are limited to the run, and the host posts every
provider request. Vertex tokens come from the environment or Astrid's shared
credential store, never from the script or an input. The worked example is
[`examples/generate_script/gemini_nano_banana_3.py`](../../../../examples/generate_script/gemini_nano_banana_3.py),
with its [guide](../../../../examples/generate_script/README.md).

## Defaults

Each `(kind, mode)` slot has one entry. Packs offer defaults as data
(`default_for`); the user's pin wins. Resolution: request, then user pin, then the
highest-priority pack default, then refused.

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate defaults --json            # every slot, its entry, and where it came from
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate defaults set image t2i flux-schnell
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate defaults unset image t2i
```

A pin naming an entry that does not exist, or lacks that kind and mode, is refused
and names the key.

## Settings document

Placement and defaults live in one document in the Runtime's user settings,
`generation`. It is editable as a file:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate settings checkout --file "$WORK/generation.json"
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate settings checkin "$WORK/generation.json"
```

The default shape is `{"placement": {...}, "defaults": {"<kind>.<mode>": {"pack": "...", "entry": "..."}}, "machines": {"runpod": {...}}, "models": {"trust_unchanged": true}}`.
Opt in to full per-job re-verification by checking out the document, setting `"models": {"trust_unchanged": false}`, and checking it back in with the commands above.
The default skips re-checking model files that haven't changed since they were verified: faster warm jobs; trusts file metadata, not a fresh checksum.
With it on, a file counts as unchanged when its size, timestamps and inode match the verified record; another process running as you could make a record match, and a network volume remounted on another pod may match by metadata alone. Set it to false to re-check every file on the next preparation.
A stale checkin is refused with both versions shown; check out again and merge.
Secrets are never stored there: the RunPod credential is a name, and the key lives
in the environment.

## RunPod

For RunPod setup, GPU and datacenter choices, claims, keeping a machine, release
and cost, use the [RunPod machine skill](../../runpod/docs/SKILL.md#runpod-generation-machines)
(installed name: `runpod`). Generation uses only a machine already claimed there.

## Provider APIs

Hosted provider APIs (fal, OpenAI, Wavespeed) are a separate route. They are not part of
this placement model until the providers follow-up lands, so do not present them as a
placement.

## Limits

- A workflow runs only where its models and nodes are present. Missing ones fail
  before queueing, with the list. Install them with the steps in the VibeComfy skill
  ([Missing nodes and models](../../vibecomfy/docs/SKILL.md#missing-nodes-and-models)).
- Never put a key, token or password in an input or a settings file.
