---
name: astrid-setup
description: Install or repair Astrid, check that it is connected, and make a first image with the user's own ComfyUI.
---
<!-- Generated from astrid/packs/setup/docs/SKILL.md; regenerate with python scripts/generate_setup_skill_mirror.py. -->


# Set up Astrid

Connect Astrid to the ComfyUI the user already runs, and make a first image in a
few minutes. Their ComfyUI stays as it is. The editor is
[astrid.haus](https://astrid.haus); to run everything on this computer instead,
use the last section. Report only the checks you ran. Never say a check passed
if it could not run.

Every way in ends with this sentence, word for word:
*Next: set up generation with the astrid-setup skill.*

## Launcher paths

Run every Astrid command, here and in the generation skill, through the
launcher. It needs no PATH entry. Code blocks use the Linux path; swap in the
one for the user's OS:

- Linux: `"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid"`
- macOS: `"$HOME/.local/share/astrid/run-astrid"`
- Windows PowerShell: `& "$env:LOCALAPPDATA\Astrid\run-astrid.cmd"`

On Windows, replace the Linux prefix with `& "$env:LOCALAPPDATA\Astrid\run-astrid.cmd"`,
for example `& "$env:LOCALAPPDATA\Astrid\run-astrid.cmd" generate defaults --json`.
PowerShell continues lines with a backtick, not `\`.

A Pinokio-managed install keeps its launcher in its Pinokio app folder. Pinokio's
home is `$HOME/pinokio` (Windows: `$env:USERPROFILE\pinokio`) unless the scan's
`pinokio.home` names another. Set `PINOKIO_HOME` to that home, then find the
launcher with the command below. Pinokio chooses the app folder's name, so it can
hold spaces or quotes. Never assume a name, and quote every path:

- Pinokio, macOS and Linux: `"$PINOKIO_HOME"/api/*/app/astrid/run`
- Pinokio, Windows PowerShell: `"$env:PINOKIO_HOME\api\*\app\astrid\run.cmd"`

A launcher counts as Pinokio's only when the `install.json` beside it (in the
same `app/astrid` folder) has `"owner": "haus.astrid.runtime"` and
`"managed_by": "pinokio"`. Pinokio writes that record at install. The command
prints the launcher of each match, so use the one it prints.

```sh
for dir in "$PINOKIO_HOME"/api/*/app/astrid; do
  if [ -f "$dir/run" ] \
    && grep -Eq '"owner"[[:space:]]*:[[:space:]]*"haus.astrid.runtime"' "$dir/install.json" \
    && grep -Eq '"managed_by"[[:space:]]*:[[:space:]]*"pinokio"' "$dir/install.json"; then
    printf '%s\n' "$dir/run"
  fi
done
```

## 0. Work out the entry route

Take the first route that fits, and only that one:

1. **App brief**: the brief lists the setup choices and a command. Show those
   values back as "your choices from the App". Recommend keeping them.
   Ask: "Install with these choices, or change one?"
   If they keep them, run the brief's command exactly as given. If they change
   one, go to step 1. Then check the result as in step 2.
2. **Pinokio install**: there is a launcher at the Pinokio path (Launcher paths), and its
   `install.json` marks it as managed by Pinokio.
   Pinokio manages this install and its data. Never run the installer for it,
   and do not offer a second install. It is updated and repaired from the
   Pinokio app. Use that launcher for every command, and go to step 3.
3. **Fresh install**: there is no launcher at either path. Ask for consent
   once, unless the user already gave it. Recommend Astrid defaults.
   Then go to step 1.
4. **Existing install**: the launcher exists. Ask for consent, unless the user
   already approved this run. Recommend "keep your current settings".
   Keep the saved choices and say so: "Your saved setup choices stay as they
   are. Tell me if you want to change one." Run the plain line for their OS, with
   no `--yes`: `curl -fsSL https://astrid.haus/install | sh` on macOS or Linux,
   or `& ([scriptblock]::Create((irm https://astrid.haus/install.ps1)))` in
   Windows PowerShell. Add a flag only for a choice the user names, spelled as
   in step 2. It repairs or restarts Astrid and keeps existing work. Then check
   the result as in step 2.

## 1. The choices

Show the user the setup choices before you run anything.
Astrid defaults are:

- Start at sign-in: on (`--autostart on|off`)
- the `astrid` terminal command: on (`--command on|off`)
- Astrid skills: on (`--skills on|off`)
- skill copies: off (`--skill-copies on|off`)

Ask whether they want to change any choice. A change replaces that one value.
With an approved App brief, keep the brief's other values. Settle the choices
before you install. Then go to step 2.

## 2. Install

Read the installer first. The commands below are
for a fresh install, after step 1; an existing install uses route 4 in step 0.
They show Astrid defaults.
After consent, run the line for the user's OS with the values from step 1.
`--yes` records that consent. Never use it to skip the consent question.
Git must be installed first. On Windows, install Git for Windows
(https://git-scm.com/download/win).

**macOS or Linux:**

```sh
curl -fsSL https://astrid.haus/install | sh -s -- --yes --autostart on --command on --skills on --skill-copies off
```

**Windows PowerShell:**

```powershell
& ([scriptblock]::Create((irm https://astrid.haus/install.ps1))) --yes --autostart on --command on --skills on --skill-copies off
```

From another Windows shell, such as Git Bash, run:
`powershell -NoProfile -ExecutionPolicy Bypass -Command "& ([scriptblock]::Create((irm https://astrid.haus/install.ps1))) --yes --autostart on --command on --skills on --skill-copies off"`

Inside an MSIX-packaged Windows desktop app, install from a PowerShell window
opened from the Start menu. A shell the app starts can redirect `%LOCALAPPDATA%`,
and then Astrid's scheduled task cannot find the install.

Succeeds when the first line of output starts with `Astrid installed:`,
`Astrid updated:`, `Astrid is installed and running`, or `Astrid is already up to date`. Any other
first line, including `Astrid was NOT installed`, means it failed. On
success, go to step 3.

If the installer stops to ask for consent (exit code 2), show the user the plan
it prints. Run the rerun command it prints only after they agree.

If the install does not finish, read the log at the `Details:` path it prints,
and attach that install log to the support request. `--doctor` only works after
a successful install. For a support bundle, follow
[Make a support bundle](https://github.com/banodoco/astrid-agent/blob/main/docs/setup/troubleshooting.md#make-a-support-bundle).
If a proxy blocks GitHub downloads, see
[Troubleshooting](https://github.com/banodoco/astrid-agent/blob/main/docs/setup/troubleshooting.md).

## 3. Connected

The installer checks Astrid and opens astrid.haus. If no browser opens, ask the
user to open https://astrid.haus. If Chrome or Edge asks to reach this computer,
they choose Allow. Confirm that astrid.haus shows Connected. If it does not, see
[Asking for help](https://github.com/banodoco/astrid-agent/blob/main/docs/setup/troubleshooting.md#asking-for-help).
To update later, see [Update Astrid](https://github.com/banodoco/astrid-agent/blob/main/docs/setup/troubleshooting.md#update-astrid).

## 4. Set up generation

Read first, and ask before each change. Never launch, restart or install
anything in the user's ComfyUI. The one thing setup adds to it is a default's
missing models, after the user says yes. If a read fails, make a support bundle
with `--doctor`, as in step 2.

**See what you have.** Run these read-only commands and report what they show:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate defaults --json
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate targets --json
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate scan --json
```

`defaults` lists each slot with `ready` and `reason`. The scan lists running
ComfyUI servers and their saved workflows, newest first; it is evidence, not a
separate placement decision.

**Read the target.** Use `generate targets` as the decision about the selected
endpoint. Read `status`, `ladder.through`, `ladder.stopped_at`, the stopped rung's
`reason` and `message`, and the single `next_action`. With `through=compatible`,
`ready` means the endpoint prefix passed; compute, workflow and delivery are not
yet checked. A bound running Desktop has no next action; report its summary and
keep that endpoint. When a checked existing endpoint is ready, take `URL` from
that response's `target.endpoint`. Carry this exact URL through model planning,
model downloads and the first image. In particular, after manual open or a
choice, use the ready recheck's endpoint, not the earlier discovery result,
settings or an automatic placement.

If blocked, report the stopped message and follow only the emitted action. For
`who=person`, say its `step`, wait for the person, then use `then_argv` if present,
except for the consent-bound no-target offer below.
For `choices`, show their labels and endpoints and ask which to use; check only
the chosen endpoint. For `who=agent`, use the emitted `argv` through the installed
launcher, replacing only the leading `astrid` token. If access was denied, retry
through the normal permission request; if that is denied, report the access
block. Do not change permission defaults.

**No target: show the install offer.** Only when `ladder.stopped_at` is
`installed`, its reason is `no_install_found`, and `next_action.who=person`,
first ask whether the person knows an existing ComfyUI address; if so, check
it explicitly as below before suggesting an install. Otherwise, read the emitted
`next_action.alternative`. For an available separate-copy offer (`kind=separate_copy`,
`available=true`, `requires_consent=install_comfyui`), show its `step` and offer:
the real destination, download size, peak additional free disk including
temporary files, estimated minutes, no cost, and that the previous target and
placement are kept for restoration. Ask for explicit consent to this exact
install and attachment. On yes, run the exact emitted `apply_argv` through the
installed launcher, replacing only the leading `astrid` token. Keep the
original destination and offer digest; fetch no installer or script yourself.
Do not use `then_argv` as the install command. On no, missing offer/consent/argv,
or a refusal, do not install; report the emitted reason and what works. Never
bypass disk or hardware refusals, invent another install, or reuse stale consent.
On successful installation, report the actual result and undo instructions,
ask the person to follow the returned start instructions, and wait before
running the read-only recheck. Do not claim the listener or compute is ready
from installation alone.

**No target and no managed installer (Linux/CPU).** This manual fallback is
still emitted on unsupported routes. Only when `ladder.stopped_at` is
`installed`, its reason is `no_install_found`, `next_action.who=person`, and
the separate-copy `alternative` has `available=false`, report the emitted step
and refusal, if any (for example, "Astrid has no managed ComfyUI install for
this route.").
First ask whether the person knows an existing ComfyUI address; if so, check
it explicitly as below before suggesting an install. Otherwise, tell the person
to manually install and start their own ComfyUI, in CPU mode on Linux without
a GPU. The person does this, not the agent; do not run an installer or preview,
fetch an install script, or promise disk, time or cost.
Wait until the person has started ComfyUI, then run the emitted read-only
`then_argv` (`generate targets --placement auto`) through the launcher. If the
person supplies a URL not found by discovery, check it explicitly instead:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate targets --placement URL
```

Follow the recheck's single action; do not proceed to generation until it is
ready. Attachment still needs its own consent as described below. A compute
check (`computes`) is for a selected environment, never an install signal. A failed or unchecked
compute rung is not permission to install another environment or bypass a
model-download refusal.

For a closed Desktop, the person opens it and you recheck its same address. For
stale registration, ask the person to reinstall without deleting their existing
files. An `alternative` with `available=false` is not executable; a separate copy
is optional and needs its own fresh consent once available. Do not infer absence
from timeout or incomplete discovery. Never launch, restart, patch, or update
their Desktop or Pinokio yourself.

**Use it.** If the emitted action has `requires_consent=attach_existing`, ask:
"Use the ComfyUI at this address to generate?" On that yes, save the connection
with the exact emitted command (the form below is an example, not an additional
step). On no, do not change placement or automatically offer another route.
Stop this route on refusal. An explicit URL recheck with no attach action is
transient: do not save it. A yes to the first image is not consent to save
placement; any persistent placement change needs its own fresh consent.
Saving creates no project; the first generation creates one if there is none.
Undo on request with `settings unset placement`.

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate settings set placement http://127.0.0.1:PORT
```

**First image.** For a ready existing endpoint, use the checked `URL` throughout
this step, even when no attach action was emitted. Find the entry for slot
`image.t2i` in the `defaults` output.
If its models are missing from their ComfyUI, show the download plan. The plan
writes nothing. It lists the files, their sizes, the folder and the total:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate fetch-models ENTRY t2i --comfy-url URL
```

Ask for one yes. On that yes, rerun with the plan's digest.
This is the only write setup makes to their ComfyUI:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate fetch-models ENTRY t2i --comfy-url URL --apply PLAN_SHA256
```

Then ask for a yes to the first image at that exact checked URL, and run it.
Use `--placement URL` as a per-image request, not a settings change:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate image --entry ENTRY --inputs-json /absolute/path/inputs.json --placement URL --json
```

If they say no to the downloads, use one of their saved workflows instead
(fetched read-only; its saved seed is kept), keeping the same `--placement URL`
for the first image, as in the generation skill's
[Set up my generation](https://github.com/banodoco/astrid-agent/blob/main/astrid/packs/generation/docs/SKILL.md#set-up-my-generation).

A finished generation's JSON result has an `open_url`. Give that link once,
and say: the new image is in the gallery: the image tab at the bottom of the
editor. If a node is missing, pass on what the error names: a core
node to update on an attached ComfyUI, or a custom node pack for the user to
install. Setup never installs nodes.

**Make it yours.** Follow the generation skill's
[Set up my generation](https://github.com/banodoco/astrid-agent/blob/main/astrid/packs/generation/docs/SKILL.md#set-up-my-generation)
step.

**No local GPU or ComfyUI?** Keep a ready existing CPU endpoint. Lack of a GPU
alone is not absence. For an available install offer, follow the consent-bound
route above. If the emitted offer is unavailable, for confirmed absence use the manual Linux/CPU route where applicable,
not the managed engine instructions in the generation skill's
[Placement](https://github.com/banodoco/astrid-agent/blob/main/astrid/packs/generation/docs/SKILL.md#placement).
The [RunPod machine skill](https://github.com/banodoco/astrid-agent/blob/main/astrid/packs/runpod/docs/SKILL.md#runpod-generation-machines)
describes a separate paid route, not a setup fallback and not an automatic
fallback to an earlier release. Never rent a RunPod GPU automatically. Do not
infer managed installation availability or physical hardware qualification
from this guide.

## Run everything on this computer

After the official install, run the editor from source with `npm run dev:local`.
The [App README](https://github.com/banodoco/astrid-app#run-astrid-fully-on-your-computer)
has the complete commands, including updating a clone without discarding the user's work.

When setup is done, give other agents the launcher path for their OS, and follow
[Astrid's core skill](https://github.com/banodoco/astrid-agent/blob/main/astrid/packs/_core/docs/SKILL.md).
Help the user enter credentials on their own computer; never ask for a secret
in chat.

## If something goes wrong

- If you hit a bug, a confusing step or a failure in Astrid, tell the user plainly what happened.
- Offer to fix it. With the user's OK, try to fix it and keep their work and data safe.
- With the user's OK, file an issue at https://github.com/banodoco/astrid-dev/issues/new
  with what happened, the exact steps, the release and the version
  (run the launcher with `--version`), the OS, and the error output.
- Remove credentials, tokens and personal data (names, home paths) from everything
  you share, logs included. Show the user the text before you post it.
- If you fixed it, offer to open a PR against the Astrid repo that owns the code
  (under github.com/banodoco), from a fork or branch the user can push to, and link it
  from the issue. Never push to a repo without the user's OK.
- If you can't fix it, the issue alone is still valuable. Don't give up silently.
