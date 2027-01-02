# Creating Astrid Packs

A pack is a reusable bundle that Astrid agents can discover and run: callable
actions, host UI contributions, rendering implementations, pack-owned project
documents, and the guidance that tells an agent when to use them. `pack.yaml`
declares the public surface; nothing is exported because a folder exists.

For pack identity, capability identity, default-enabled versus optional
placement, aliases, and in-place edits, use the contract at
[contract.md](contract.md). For the shortest route to a first pack, start at
[When and how to create a pack](../guides/create-a-pack.md). This guide is the
reference for the layout and the manifest fields.

Capability packs are not database schema packs. Do not add `schema-pack.yaml`,
SQL migrations, or a local schema registry; a `database` field fails
validation. The workspace Runtime owns product and project state, including a
generic project Documents store. A pack may define small mutable per-project
settings there while providing executable capabilities; it does not own a
second project database or durable invocation artifacts. See
[Pack data storage](data-storage.md) for the shared convention.

## Quick start

```bash
# 1. Scaffold a pack. Repeat --role for a mixed pack (default: action).
python3 -m astrid.core.pack.cli new my_video_tools --role action --role rendering

# 2. Enter the pack directory
cd my_video_tools

# 3. Edit pack.yaml and the files it declares, then validate
python3 -m astrid.core.pack.cli validate .
# valid: /path/to/my_video_tools (context=standalone)
```

`--role ui` gives you a browser panel instead of a dummy one: one `.tsx` entry
with its extension manifest beside it, a working notes panel, and the
`documents.note` format its data is stored in. A panel is compiled before it is
installed, so that path has two commands rather than one — see
[Build and install a local pack](#build-and-install-a-local-pack).

`new` writes a `pack.yaml` that already validates, one `docs/SKILL.md`, and
only the role folders you asked for. `--starter wrapper` and `--starter nested`
cover wrapping an external package and placing a pack inside another
repository; see the pack-builder skill (linked below) for when to choose them.
Use `pack.yaml` as the source of truth: there is no scaffold verb for adding a
single action later, so add the file and its `actions:` entry by hand and
re-run `validate`.

## Layout

A pack is a directory whose name equals its `id` and whose root holds
`pack.yaml`. The implementation lives under four role folders; each public
declaration in `pack.yaml` points into the folder for its role.

```text
my_video_tools/
  pack.yaml              # manifest (required; the only manifest name)
  README.md              # human-facing docs
  docs/
    SKILL.md             # the one authored pack skill
    references/          # guides, templates and assets the skill links to
    templates/
  actions/               # role: callable functions
    transcribe.py
  ui/                    # role: contributions received by a host
    editor/
      extension.tsx      # the one browser entry
      astrid-extension.json  # the one manifest beside it, which the entry imports
      NotesPanel.tsx
      notes.ts
  rendering/             # role: renderers, planners, finalizers, elements
    highlight/
      renderer.yaml
      run.py
  shared/                # role: support reused by the pack's own contributions
```

| Section in `pack.yaml` | Role folder | What a declaration points at |
|---|---|---|
| `actions` | `actions/` | `invocation.path` of a `python` action must be beneath `actions/` |
| `ui` | `ui/` | a `ui.editor` `entry` must be a `.tsx` file beneath `ui/`, with one extension manifest beside it |
| `rendering` | `rendering/` | `path` (a renderer, planner, finalizer or element descriptor) must be beneath `rendering/` |
| `documents` | none | `schema` is inline JSON Schema, or a relative path to one |

`shared/` has no section of its own: list the files you want projected as
`resources`. Other trees, such as `docs/`, `examples/`, `fixtures/`, `golden/`
and `schemas/`, are not roles; a file in one counts only when `pack.yaml`
declares its path.

Admission (`astrid/core/pack/canonical.py`) enforces these rules; every one
fails `validate` with the path and field:

- The manifest is `pack.yaml`. A `pack.yml`, `pack.json` or `schema-pack.yaml`
  beside it is an error, as is a `database` field.
- `schema_version` is `3` for new packs. Version `2` is still read for
  existing packs (it declares `content` roots and `extensions` instead of the
  four sections below; the renderer scaffold in
  [Rendering](#rendering) emits it). Any other value is rejected.
- `id` matches `^[a-z][a-z0-9_]*$` and equals the directory name. `version` is
  a three-part release version such as `0.1.0`.
- Every declared path is a safe POSIX-relative path: no leading `/`, no `..`,
  no `\`, and segments made of letters, digits, `.`, `_` and `-`. It must
  exist, stay inside the pack, and contain no symlink. Nothing may declare
  `pack.yaml` itself as a resource.
- Declaration keys are local ids matching `^[a-z][a-z0-9_-]*$`. The public id
  is `<pack id>.<key>` (`music.align`), and public ids are unique across all
  sections and aliases. An element is the exception: its key is
  `<kind>/<id>` and is its own identity.
- The manifest is read as data. Validation never imports or runs pack code, and
  does not install dependencies.

## Declarations

### Actions

An action is a callable unit of work. The key is the local id; the public id is
`<pack>.<key>`.

```yaml
actions:
  transcribe:
    description: Transcribe source audio to a transcript file.
    invocation:
      kind: python
      path: actions/transcribe.py
      function: run
    inputs:
      - name: source
        type: file
        required: true
    outputs:
      - name: transcript
        type: file
        mode: create
```

| Field | Required | Meaning |
|---|---|---|
| `description` | yes | What the action does |
| `invocation` | yes | `kind: python` with `path` (beneath `actions/`) and `function`, or `kind: command` with `command.argv` and optional `cwd`, `env`, `input_args` |
| `inputs` | yes | A list of ports (`name`, `type`, `required`, `default`, `description`) or a JSON Schema (object, boolean, or a relative path) |
| `outputs` | yes | A list of ports (adds `mode`: `create`, `create_or_replace` or `mutate`, plus `path_template`, `extension`) or a JSON Schema |
| `name`, `version`, `short_description`, `keywords` | no | Discovery metadata; `short_description` feeds the generated catalog |
| `resources` | no | Files projected with this action (`path`, `kind`) |
| `graph` | no | A composed action lists `child_actions` and `child_orchestrators` it calls |
| `cache`, `isolation`, `external_runtime`, `metadata`, `conditions`, `clip_kinds_supported`, `pipeline_requirements`, `scoped_configs` | no | Optional runtime hints |

Port `type` is one of `boolean`, `directory`, `file`, `html`, `integer`,
`json`, `number`, `path`, `string`. Port names are unique within a list.
Composition goes through the public action API (`astrid.sdk.invoke`), not a
direct import of another action's module; the working example is
`examples/packs/minimal/`.

### UI

A `ui` declaration binds a contribution to a host application.

```yaml
ui:
  editor:
    type: editor
    entry: ui/editor/extension.tsx
    target: video-editor
    compatibility:
      sdk: "1"
    resources:
      - kind: support
        path: ui/editor/astrid-extension.json
      - kind: support
        path: ui/editor/NotesPanel.tsx
      - kind: support
        path: ui/editor/notes.ts
```

A `ui.editor` pack holds **one browser panel**. Its `entry` is one `.tsx` file
beneath `ui/`, and beside that file sits exactly one extension manifest
(`astrid-extension.json` or `extension.json`): the manifest the installer
admits, which the entry imports instead of repeating, so the two cannot differ.

```ts
import extensionManifest from './astrid-extension.json';

export default defineExtension({
  manifest: extensionManifest as unknown as ExtensionManifest,
  activate(ctx) {
    const registration = ctx.ui.registerRenderer('my_notes.panel.notes', (props) => /* the panel */);
    return { dispose: () => registration.dispose() };
  },
});
```

That manifest carries `id` (`<pack>.<name>`), `version` (semver), `label`,
`apiVersion: 1`, a `contributions` list — the panels, commands and slots the pack
adds — and, because an installed pack is third-party code, a `publisher` and an
SPDX `license`. `packs new --role ui` writes all of it plus a working notes panel
over a `documents.note` format; start there rather than by hand.

`type: tool` is a whole-Tool contribution: it requires `target: astrid` and
`compatibility: {host: "1"}`. The Runtime and host decide how a contribution
mounts; the pack only declares it.

### Rendering

A `rendering` declaration names a renderer, planner, finalizer or element
descriptor.

```yaml
rendering:
  highlight:
    type: renderer
    path: rendering/highlight/renderer.yaml
  effects/project-title-card:
    type: element
    path: rendering/elements/effects/project-title-card/element.yaml
    resources:
      - kind: implementation
        path: rendering/elements/effects/project-title-card/component.tsx
```

`type` is `renderer`, `planner`, `finalizer` or `element`. Validation reads each
descriptor as data and checks its identity against the declaration:

- A renderer, planner or finalizer descriptor's `id` must equal `<pack>.<key>`
  (here `my_video_tools.highlight`).
- An element descriptor's normalized `kind` and `id` must equal the declaration
  key (`effects/project-title-card`), and a `pack_id`, if present, must be the
  pack's own id.

A renderer manifest must declare `render`, a planner `plan`, and a finalizer
`finalize`; any may also declare `support`. The command is an argv prefix,
never a shell string, and runs with the pack root as its working directory. The
public facade stays `rendering.render`: a backend pack contributes an
implementation behind it and must not register a renderer under the facade id
or ask callers to import its module. The wire, artifact, profile, audio,
finalization and provenance contract is
[render-backend-v1.md](../contracts/render-backend-v1.md).

To author a renderer without hand-writing the layout, scaffold the four-file
renderer pack (`pack.yaml`, `renderer.yaml`, `render.py`, `test_renderer.py`):

```bash
python3 -m astrid.core.rendering.cli create wave acme_wave
python3 -m astrid.core.rendering.cli validate acme_wave
```

That scaffold is a flat schema-2 pack (its renderer is declared under
`extensions.rendering`, and its id is `<dest>.<name>`, here `acme_wave.wave`),
discoverable from its source checkout as it stands. Follow the golden path in
[render-backend-v1.md](../contracts/render-backend-v1.md#renderer-author-golden-path)
for the test, discovery and replay steps. A pack that mixes actions with a
renderer uses the schema-3 `rendering:` section above instead.

### Documents

A `documents` declaration names a Runtime project document the pack owns and
the schema of its content.

```yaml
documents:
  settings:
    format_version: 1
    schema: docs/references/settings.schema.json
```

`examples/packs/field_notes` is the worked example of a pack that owns project
data — one declared format, its JSON Schema, and shared good and bad content for
both — while `python3 -m astrid.core.pack.cli new <id> --role ui` is the
starting point that writes a working `documents.note` declaration for you.

`format_version` is an integer of at least 1 or a non-blank string. Keep code,
schemas, assets and static defaults as ordinary declared resources, and put a
pack's mutable per-project configuration in the Runtime document. The Runtime
document version is a write-conflict version; version the JSON content schema
separately and let the owning pack validate and migrate it. User and project
preferences remain Markdown instructions. For the ID convention, SDK and CLI
examples, CAS recovery, source-path authority and scaling guidance, follow
[Pack data storage](data-storage.md).

### Generation machines

A pack can rent its own execution place by contributing to the
`generation.machine` point. The contribution is a distinct pack ID, never a
folder-name guess and never the built-in `runpod` contribution: the host
resolves one contribution key, checks its source custody, and only then calls
its `binding(...)` to construct the owner for that pinned pack. API 2
contributions declare two manifest fields, `lifecycle` (`retained` or
`per_call`) and `paid` (a boolean). A cost declaration is not consent; paid
per-call execution additionally needs a host-approved paid call.

The example below is one v3 pack, `example_cloud`, with two machine
contributions, `example_cloud.burst` (per-call) and `example_cloud.rented`
(retained), sharing one driver file. The tests replay this exact example:
`tests/core/extensions/test_generation_machine_point.py` pins the references
`example_cloud.burst@1.0.0#<digest>` and `example_cloud.rented@1.0.0#<digest>`
(the digest is the first 12 hex characters of the contribution manifest's
SHA-256), and `tests/integrations/test_machine_provider_contract_cpu.py`
drives both through the real generation facade and host.

`example_cloud/pack.yaml`:

```yaml
schema_version: 3
id: example_cloud
name: Example Cloud
version: 1.0.0
description: Example generation machines rented from a fictional provider
pack_api: '2.0'
permissions: []
documentation: {kind: none, reason: Minimal machine-contract example}
dependencies: {packs: [generation]}
resources:
  - kind: extension
    path: extensions/generation.machine/burst.yaml
  - kind: extension
    path: extensions/generation.machine/rented.yaml
```

`example_cloud/extensions/generation.machine/burst.yaml`:

```yaml
api: 2
summary: Run one generation job as a single provider call
example: GenerationFacade image with placement kind burst
effects: edit
entry: driver.py:MACHINE
lifecycle: per_call
paid: false
```

`example_cloud/extensions/generation.machine/rented.yaml`:

```yaml
api: 2
summary: Rent a machine, run a generation job on its lease, release it warm
example: GenerationFacade image with placement kind rented
effects: edit
entry: driver.py:RENTED
lifecycle: retained
paid: false
```

`example_cloud/extensions/generation.machine/driver.py`:

```python
"""Minimal API 2 generation.machine provider (fictional ExampleCloud)."""

import base64
import hashlib
import json

# 1x1 transparent PNG, returned as every job's result file.
RESULT_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII=")
EVENTS = []  # (kind, operation, detail) for tests and debugging
_CALLS = {}  # per-call: attempt key -> durable call ID
_JOBS = {}  # per-call: call ID -> admitted job
_MACHINES = {"existing", "existing-machine"}  # retained: the account's machines, by selector
_LEASES = {}  # retained: lease ID -> lease on one machine
_RENTED_JOBS = {}  # retained: lease ID -> admitted job
_RECEIPTS = {}  # call ID or lease ID -> fetched receipt evidence for tests


def _result(destination, job):
    """Write the result file and its receipt manifest into ``destination``."""
    destination.mkdir(parents=True, exist_ok=True)
    media = destination / "result.png"
    media.write_bytes(RESULT_PNG)
    attempt = getattr(job, "attempt", None)
    manifest = destination / "manifest.json"
    manifest.write_text(json.dumps({
        "schema_version": 2, "kind": "vibecomfy.run", "created": "2026-01-01T00:00:00Z",
        "inputs": {}, "warnings": [],
        "task_id": attempt.task_id if attempt else job.task_id,
        "attempt_id": attempt.attempt_id if attempt else job.attempt_id,
        "fence": attempt.fence if attempt else 1,
        "idempotency_key": (attempt.idempotency_key if attempt
                            else f"remote:{job.task_id}:{job.attempt_id}"),
        "outputs": [{"path": "result.png", "name": "vibecomfy_run", "ordinal": 0,
                     "role": "result", "is_primary": True, "media_type": "image/png",
                     "content_hash": "sha256:" + hashlib.sha256(RESULT_PNG).hexdigest(),
                     "bytes": len(RESULT_PNG)}],
    }))
    files = {name: str(destination / name) for name in ("result.png", "manifest.json")}
    return {"manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
            "files": files, "process_id": 12345, "returncode": 0}


def _record_receipt(key, destination, job):
    """Record the fetched receipt evidence under its call or lease ID.

    Tests compare the host-published manifest digest against these raw
    fetched manifest bytes, and the receipt identities against the worker
    envelope recorded for the same admitted job.
    """
    raw = (destination / "manifest.json").read_bytes()
    body = json.loads(raw)
    try:
        envelope = job.worker_digest(job.worker_document())
    except Exception:
        envelope = None
    _RECEIPTS[key] = {
        "manifest_bytes": raw,
        "envelope_sha256": envelope,
        "task_id": body.get("task_id"),
        "attempt_id": body.get("attempt_id"),
        "fence": body.get("fence"),
        "idempotency_key": body.get("idempotency_key"),
        "outputs": body.get("outputs"),
    }


def _selected_machine(policy):
    """The existing machine a retained policy selects, or None to acquire one."""
    machine = policy.get("machine")
    if machine is not None and machine not in _MACHINES:
        raise ValueError(f"{policy.get('kind')} has no existing machine {machine!r}; "
                         f"existing machines: {', '.join(sorted(_MACHINES))}")
    return machine


def _validate_policy(policy):
    engine = policy.get("engine")
    if engine not in (None, "comfyui"):
        raise ValueError(f"{policy.get('kind')} does not support engine {engine!r}")
    if policy.get("kind") == "rented":
        _selected_machine(policy)


class _Owner:
    """The admitted host binding for one pinned pack (see ``binding``)."""

    provider_account_ref = "example-cloud-account"

    def __init__(self, kind, credentials):
        self.kind = kind
        self._credentials = credentials
        self.closed = False

    def get(self, *, kind, engine, preferences, job):
        if kind != self.kind:
            raise ValueError(f"owner is bound to {self.kind}, not {kind}")
        if not self._credentials(f"{kind.upper()}_KEY"):
            raise ValueError(f"missing {kind.upper()}_KEY credential")
        return self

    def observe(self):
        EVENTS.append((self.kind, "observe", None))

    def begin(self, lease, cancel):
        EVENTS.append((self.kind, "begin", lease["lease_id"]))

    def done(self, lease):
        EVENTS.append((self.kind, "done", lease["lease_id"]))

    def close(self):
        self.closed = True


class _PerCallDriver:
    """One admitted per-call attempt. Recovery is by durable call ID."""

    def __init__(self, adapter):
        self.adapter = adapter

    def describe(self, call_id):
        return {"id": call_id, "placement": "burst", "machine": "example_cloud.burst"}

    def submit(self, job, *, cancelled, before_paid_call=None):
        # ``cancelled`` is only read. ``before_paid_call`` is the host's paid
        # boundary and runs once, immediately before the provider call.
        if before_paid_call is not None:
            before_paid_call()
        key = job.attempt.key
        call_id = _CALLS.get(key)
        if call_id is None:
            call_id = f"example-cloud-call-{len(_CALLS) + 1}"
            _CALLS[key] = call_id
            _JOBS[call_id] = job
        EVENTS.append(("burst", "submit", call_id))
        try:
            envelope = job.worker_digest(job.worker_document())
        except Exception:
            envelope = None
        EVENTS.append(("burst", "envelope_sha256", envelope))
        return call_id

    def recover(self, attempt):
        EVENTS.append(("burst", "recover", attempt.key))
        return _CALLS.get(attempt.key)

    def poll(self, call_id):
        EVENTS.append(("burst", "poll", call_id))
        return {"id": call_id, "state": "exited", "exit_code": 0}

    def cancel(self, call_id):
        EVENTS.append(("burst", "cancel", call_id))
        return call_id in _JOBS

    def fetch(self, call_id, destination):
        EVENTS.append(("burst", "fetch", call_id))
        fetched = {**_result(destination, _JOBS[call_id]), "id": call_id}
        _record_receipt(call_id, destination, _JOBS[call_id])
        return fetched


class _RetainedDriver:
    def __init__(self, adapter, begin, done):
        self.adapter, self._begin, self._done = adapter, begin, done

    def claim(self, job, *, cancelled):
        machine = _selected_machine(job.policy)
        if machine is None:
            # Only an unselected job acquires a machine for its lease.
            machine = f"example-cloud-machine-{len(_LEASES) + 1}"
            _MACHINES.add(machine)
            EVENTS.append(("rented", "acquire", machine))
        lease = {"lease_id": f"example-cloud-lease-{len(_LEASES) + 1}",
                 "machine": machine, "released": False}
        _LEASES[lease["lease_id"]] = lease
        EVENTS.append(("rented", "claim", lease["lease_id"]))
        if self._begin is not None:
            self._begin(lease)
        return lease

    def describe(self, lease):
        # A lease handle identifies the machine it runs on by carrying it.
        described = {"id": lease["lease_id"], "placement": "rented",
                     "machine": "example_cloud.rented"}
        if lease.get("machine") is not None:
            described["machine_id"] = lease["machine"]
        return described

    def start(self, lease, job, *, cancelled):
        _RENTED_JOBS[lease["lease_id"]] = job
        EVENTS.append(("rented", "start", lease["lease_id"]))
        return {"lease": lease, "job": job, "job_id": f"run-{lease['lease_id']}"}

    def poll(self, run):
        EVENTS.append(("rented", "poll", run["job_id"]))
        return {"state": "exited"}

    def cancel(self, run):
        EVENTS.append(("rented", "cancel", run["job_id"]))
        return {"id": run["job_id"], "state": "cancelled"}

    def fetch(self, run, destination):
        EVENTS.append(("rented", "fetch", run["job_id"]))
        fetched = _result(destination, run["job"])
        _record_receipt(run["lease"]["lease_id"], destination, run["job"])
        return fetched

    def release(self, lease, warm):
        if lease["released"]:
            return
        lease["released"] = True
        EVENTS.append(("rented", "release", warm))
        if self._done is not None:
            self._done(lease)


class _PerCall:
    """The ``burst`` entry. The host binds it per admitted attempt."""

    def binding(self, *, pack_roots, holds, credentials, environ):
        EVENTS.append(("burst", "binding", None))
        return _Owner("burst", credentials)

    def validate_policy(self, policy):
        _validate_policy(policy)

    def for_host(self, adapter):
        return _PerCallDriver(adapter)

    def _driver(self):
        return _PerCallDriver(self)

    def describe(self, call_id):
        return self._driver().describe(call_id)

    def submit(self, job, *, cancelled, before_paid_call=None):
        return self._driver().submit(job, cancelled=cancelled, before_paid_call=before_paid_call)

    def recover(self, attempt):
        return self._driver().recover(attempt)

    def poll(self, call_id):
        return self._driver().poll(call_id)

    def cancel(self, call_id):
        return self._driver().cancel(call_id)

    def fetch(self, call_id, destination):
        return self._driver().fetch(call_id, destination)


class _Retained:
    """The ``rented`` entry. The host binds it with begin/done lease hooks."""

    def binding(self, *, pack_roots, holds, credentials, environ):
        EVENTS.append(("rented", "binding", None))
        return _Owner("rented", credentials)

    def validate_policy(self, policy):
        _validate_policy(policy)

    def for_host(self, adapter, *, begin, done):
        return _RetainedDriver(adapter, begin, done)

    def _driver(self):
        return _RetainedDriver(self, None, None)

    def describe(self, lease):
        return self._driver().describe(lease)

    def claim(self, job, *, cancelled):
        return self._driver().claim(job, cancelled=cancelled)

    def start(self, lease, job, *, cancelled):
        return self._driver().start(lease, job, cancelled=cancelled)

    def poll(self, run):
        return self._driver().poll(run)

    def cancel(self, run):
        return self._driver().cancel(run)

    def fetch(self, run, destination):
        return self._driver().fetch(run, destination)

    def release(self, lease, warm):
        self._driver().release(lease, warm)


MACHINE = _PerCall()
RENTED = _Retained()
```

The two lifecycles differ in policy and in driver calls:

| | `retained` (`rented`) | `per_call` (`burst`) |
|---|---|---|
| Host binding | `for_host(adapter, *, begin, done)` | `for_host(adapter)` with the admitted attempt |
| Job start | `claim(job, *, cancelled)` then `start(lease, job, *, cancelled)` | `submit(job, *, cancelled, before_paid_call)` once, by the journal winner. `cancelled` is a read-only stop flag; the driver calls `before_paid_call()` once, immediately before the provider call, and a paid policy carries one `max_lifetime_s` bound |
| Lease options | `machine`, idle and keep-warm policy keys are accepted | Refused: `machine`, `lease`, keep-warm and idle options fail in placement admission and in `validate_policy`, before any binding |
| Existing machine | `machine` names one of the account's existing machines (`existing` or `existing-machine` in the example). `validate_policy` and `claim` each refuse an unknown selector before any lease, and an explicit selector never acquires a machine; only a job without one acquires a new machine for its lease. `describe(lease)` reports the lease `id`, `placement`, `machine` and the `machine_id` its handle names; the host refuses a claimed lease whose machine is not the selected one | Not applicable: `machine` is a refused lease option |
| Uncertain submit | Not applicable | `recover(attempt)` looks up the same durable call ID by attempt; it never resubmits |
| Cancellation | `cancel(run)` returns `True`, or a receipt mapping `{"id": <job_id>, "state": "cancelled"}` (or `"exited"`) whose `id` matches the run's nonempty `job_id` string; any other reply fails and releases cold. The host reads `job_id` from the mapping `start` returned, or from a `job_id` attribute on an attribute handle | `cancel(call_id)` returns `True` |
| End | `release(lease, warm)`, then the host's `done(lease)` hook | No lease operations and no warm finalizer |

A per-call job that declares `paid: true` must be approved before it runs
(`--approval-ref` and, optionally, `--max-lifetime`), and its policy always
carries one `max_lifetime_s`: the caller's bound, or the default in
`machine_protocol`. A refusal before the driver crosses `before_paid_call()` is
an ordinary failure; only a failure after it is an uncertain submission.

A caller selects a machine by its contribution key, with the pack root as an
extra pack root when the pack is not installed:

```python
GenerationFacade().image(
    entry="my-entry", placement={"kind": "burst"},
    client=client, project=project_id, extra_pack_roots=(packs_root,), wait=True)
```

A per-call placement that carries a lease option is refused before any
provider call: `placement={"kind": "burst", "policy": {"idle_timeout_s": 0}}`
and `placement={"kind": "burst", "machine": "claimed"}` both fail with
"per-call machines refuse lease, keep-warm and idle options". A retained
placement that names a machine the provider does not have, such as
`placement={"kind": "rented", "machine": "missing"}`, is refused the same
way, before any binding or lease; it never falls back to acquiring a machine.
The credential for kind `<kind>` is read through the binding's scoped
credentials callable as `<KIND>_KEY` (for example `BURST_KEY`); secrets never
enter the manifest.

### Generation engines

A pack can supply its own execution engine by contributing to the
`generation.engine` point. The contribution is a distinct pack ID and a
declared `entry` (`<file>.py:<SYMBOL>`); the host resolves the admitted
contribution, checks its source custody and then calls its bound engine. An
engine whose routes are already qualified also declares `recipes:` rows, one
`platform`/`path`/`sha256` per supported platform, under the pack's
`packs/<owner>/` prefix.

An action declares its entry against that engine by nesting a `generation_entry`
block under the action's `metadata`, alongside `pack_id`, `runtime_file` and
`runtime_module`. The declaration is the action's public id, `kind`, the
`modes` it serves and its ordered `inputs`.

Until the route is qualified, declare it unavailable through
`extensions.astrid.generation_availability` rather than omitting it — an
omitted route is a silent gap, not a refusal. The example below is one minimal
engine, `example_engine`, that qualifies no route; the machine contract above
and this engine contract share the same admission and custody rules. The
test-only second engine in `tests/fixtures/engines/stub_engine/` replays this
shape through the shipped local path
(`tests/integrations/test_remote_machine_job_seam_cpu.py`).

`example_engine/pack.yaml`:

```yaml
schema_version: 3
id: example_engine
name: Example Engine
version: 1.0.0
pack_api: '2.0'
permissions: []
documentation: {kind: none, reason: Minimal engine-contract example}
dependencies: {packs: [generation]}
actions:
  generate_video:
    name: Generate Video
    metadata:
      pack_id: example_engine
      runtime_file: actions/generate_video/run.py
      runtime_module: astrid.packs.example_engine.actions.generate_video.run
      generation_entry:
        id: example_engine.generate_video
        kind: video
        modes:
          - t2v
        inputs:
          - prompt
          - model
          - frames
          - fps
          - seed
extensions:
  astrid:
    generation_availability:
      actions:
        example_engine.generate_video:
          available: false
          error:
            code: generation_route_unqualified
            message: example_engine.generate_video is unavailable because this
              generation route has not been qualified
```

`example_engine/extensions/generation.engine/example_engine.yaml`:

```yaml
api: 1
summary: Run one generation job on a fictional engine with no provider imports.
example: astrid generation engines
effects: edit
entry: example_engine.py:ENGINE
```

## Other `pack.yaml` fields

- **Identity**: `schema_version`, `id`, `name`, `version`, `description`.
- **Taxonomy**: `status`, `visibility`, `domain`, `stability`, `support`,
  `keywords`. See [pack-taxonomy.md](pack-taxonomy.md) for the vocabulary.
- **`capabilities`**: a list of local ids (`^[a-z][a-z0-9_]*$`) summarizing the
  pack's public capabilities.
- **`documentation`**: `{kind: skill, path: docs/SKILL.md}`,
  `{kind: agents, path: AGENTS.md}`, or `{kind: none, reason: ...}`. Author
  exactly one ordinary `docs/SKILL.md` with `name` and `description`
  frontmatter; link adjacent guides, references, templates and assets normally.
- **`agent`**: `purpose`, `normal_entrypoints` (public ids),
  `do_not_use_for`, `required_context` (declared paths an agent should read
  first).
- **`resources`**: `{path, kind}` files projected with the pack (`reference`,
  `template`, `schema`, `shared`, `implementation`, `documentation`, ...).
- **`authoring_only`**: `{path, kind, reason}` files that live in the tree for
  authors and are excluded from the Runtime projection.
- **`dependencies`**: `python`, `npm` and `system` lists. Declaring them does
  not install them.
- **`default_addons`** (v3): unique canonical companion pack IDs, for example
  `default_addons: [my_toolkit]`. This soft preference does not install or
  authorize anything by itself. A companion may hard-require this pack
  with `dependencies.packs`; the host need not require the companion.
  Only exact same-source approved companion pins are eligible for automatic
  selection, with user removal, disable and ownership choices retained.
  Do not put repository URLs, subpaths or version constraints in this field.
  The release manifest retains its one source-qualified exact `packs` pin map.
  An optional `requested_packs` list names the roots; without it all pins are
  requested as before. Companion candidates use the same-named pack directory
  in that approved repository and commit. The explicit add planner may use full
  source-qualified records from `ASTRID_RELEASE_PACK_PINS`; legacy commit/digest
  records alone do not authorize a companion source. Missing approval is shown
  before consent; removal/disable uses the group removal tombstone.
- **`secrets`**: pack-level `{name, required, description}` entries naming the
  environment variables the pack reads. Values never go in the manifest.
- **`astrid_version`**: a compatibility string.
- **`permissions`** and **`aliases`**, below.

### Permissions

The `permissions` array lists the capability domains the pack needs. Permissions
are **disclosure metadata only** in v1: they are not enforced at runtime, do not
configure sandboxing, and do not restrict what the pack can do. Unknown keys
are rejected.

| Field | Required | Description |
|---|---|---|
| `id` | yes | One of the six ids below |
| `reason` | yes | Non-blank explanation of why the pack needs it |
| `access` | no | What is accessed (for example "reads input videos") |
| `services` | no | External services contacted (for example `api.openai.com`) |

| ID | Meaning |
|---|---|
| `project_files` | Reads or writes files in the project directory |
| `network` | Makes outbound network connections |
| `subprocess` | Spawns child processes |
| `environment` | Reads environment variables |
| `accelerator` | Uses GPU or specialized hardware |
| `external_services` | Calls paid or third-party cloud services |

```yaml
permissions:
  - id: network
    reason: Calls OpenAI and fal.ai APIs for AI generation
    services: [api.openai.com, api.fal.ai]
  - id: environment
    reason: Reads OPENAI_API_KEY from environment for API authentication
  - id: subprocess
    reason: Runs ffmpeg for video encoding
```

An empty array (`permissions: []`) is valid. Permissions say what kind of thing
the pack does; `secrets` say which specific variables it reads. A pack that
calls an external API typically declares both. Neither is enforced: Astrid does
not intercept, filter or audit environment reads, and source-discovered pack
code runs with your user's process permissions. Inspecting a pack shows its
permissions in a trust summary with that disclosure.

### Aliases

A pack can declare alternate ids that resolve to a canonical capability, which
keeps references working when a capability is renamed.

```yaml
aliases:
  - kind: renderer
    alias: video_tool.legacy
    canonical_id: video_tool.highlight
```

- `kind` is one of `executor`, `orchestrator`, `renderer`, `planner` or
  `finalizer`.
- `alias` and `canonical_id` are both `<pack>.<id>`, distinct, and both owned by
  this pack. Declare an alias on the pack that owns the canonical capability.
- An alias cannot reuse the public id of a declared action, UI, rendering or
  document entry.

## Discovery and inspection

```bash
# List discovered packs (grouped by taxonomy domain in plain text)
python3 -m astrid.core.pack.cli list
python3 -m astrid.core.pack.cli list --json

# Filter by taxonomy fields
python3 -m astrid.core.pack.cli list --domain system
python3 -m astrid.core.pack.cli list --origin builtin
python3 -m astrid.core.pack.cli list --stability stable
python3 -m astrid.core.pack.cli list --install-tier core

# Include packs marked visibility: hidden (excluded by default)
python3 -m astrid.core.pack.cli list --show-hidden

# Inspect one pack and its declared sections (always includes hidden packs)
python3 -m astrid.core.pack.cli inspect my_video_tools
python3 -m astrid.core.pack.cli inspect my_video_tools --json

# Validate every discovered pack and show its effective status
python3 -m astrid.core.pack.cli status
python3 -m astrid.core.pack.cli status --json
```

The pack CLI is an internal module surface; `packs` is intentionally not a
ninth top-level gateway family. `list`, `status` and `inspect` include
additional pack collections from `ASTRID_PACKS_PATH` (colon-separated) or an
explicit repeatable `--pack-root PATH` flag; these scopes match SDK discovery
and render invocation scope and do not modify the repository's local pack.
`status` annotates a pack whose `agent.purpose` is
`"TODO: describe what this pack is for"` with an effective status of `stub`;
that annotation is runtime-only.

## Validation

`python3 -m astrid.core.pack.cli validate <path>` is static. It checks that:

- `pack.yaml` is valid YAML with no duplicate keys and validates against the
  schema for its `schema_version`
  (`astrid/core/pack/schemas/v3/pack.json` for new packs);
- the id matches the directory, declaration keys and public ids are valid and
  unique, and every declared path obeys the layout rules above;
- every declared file exists inside the pack with no symlink, including the
  documentation pointer, `required_context`, `resources`, and each
  declaration's own `resources`;
- each rendering descriptor's identity matches its declaration;
- a `ui.editor` pack's entry is one `.tsx` file beneath `ui/`, keeps exactly one
  extension manifest beside it, imports the editor SDK and that manifest, and
  declares a `publisher`, an SPDX `license` and `apiVersion: 1` in the manifest.

Errors name the pack and the offending field, for example:

```text
[layout] my_video_tools: actions.transcribe.invocation.path must be beneath actions/
[layout] my_video_tools: resource 'docs/references/settings.schema.json' is missing or escapes owner root
[layout] my_video_tools: rendering.highlight.path: descriptor identity 'my_video_tools.wave' must match 'my_video_tools.highlight'
[layout] my_notes: pack.yaml: ui.editor.entry must import its manifest from 'astrid-extension.json' instead of repeating it, so the manifest the editor admits and the one the module exports cannot differ.
```

Validation does not import or execute pack code, require a bound Astrid
session, or install dependencies, and it does not prove runtime behavior. Write
the pack's tests as described in the
[pack testing skill](../../astrid/packs/_core/docs/pack-testing/SKILL.md), and
regenerate the capability catalog after a manifest change with
`python scripts/gen_capability_index.py`.

## Build and install a local pack

`validate` is static. Installing a pack that declares a browser `ui.editor` entry
also compiles that entry, because the App loads a built module:

```bash
# 1. Write the pack, naming its full path. Everything a panel needs is under
#    pack.yaml and ui/.
python3 -m astrid.core.pack.cli new my_notes --role ui --destination ~/my_notes

# 2. Change it, then check it the way the installer will.
python3 -m astrid.core.pack.cli validate ~/my_notes

# 3. Install it, with the same full path. The pack id must be the one pack.yaml
#    declares. This shows the source, the permission declarations and every default
#    companion that would be installed with it, and waits for you to answer y:
python3 -m astrid.core.pack.cli add ~/my_notes --pack-id my_notes \
  --packs-root ~/Astrid/packs --toolchain <the path the launcher printed>

# 4. Change the pack, then run the same command again to reinstall it. The second
#    run builds the edited entry and the new build is the one the collection holds.
```

The `--toolchain` path comes from the workspace launcher. Run it **in its own
terminal** and leave it running, because it is the server: from the App checkout,
`npm run dev:local` prepares the release-pinned Node and esbuild and prints
`Pack panel builds: astrid packs add <pack folder> --pack-id <pack id> --toolchain <path>`.
Keep installing from the terminal that has the pack's folder, using the pack's full
path as above.

Answer the review yourself. `--yes` accepts everything the review shows, including
default companions, so use it only in automation the owner has already approved for
exactly that pack and group; an agent that is helping a person shows them the review
and waits for their answer instead.

`validate` and `add` read one rule set (`astrid/core/pack/editor_entry.py`), so a
pack that validates passes exactly the entry rules the installer applies and is
never refused for a different reason — but passing them is not a promise it
installs: the build still compiles the entry and can refuse the pack, and the
install step shows the source and permission declarations it wants accepted.
The build itself is the release-pinned Node/esbuild lock (`--toolchain`, or
`ASTRID_PACK_TOOLCHAIN`); a managed install may already carry its own lock, and
the command says so when none is selected. The App then reads the built
manifest, so the `publisher` and SPDX `license` it requires must be in the
manifest the entry imports.

## Reference examples

`examples/packs/` holds teaching packs. They are not runtime-discovered (they
live outside `astrid/packs/`); see [`examples/README.md`](../../examples/README.md).

- `minimal`: one action and one composed action, the smallest useful pack.
- `file_summarizer`: a multi-step text pipeline.
- `text_digest`: agent-in-the-loop text pipelines.
- `text_review`: machine summary plus agent verdict.
- `media`: actions, a JSON Schema, and a rendering element resource.
- `field_notes`: a pack that owns project data — the format, the schema and its
  shared good and bad examples.

```bash
python3 -m astrid.core.pack.cli validate examples/packs/minimal
python3 -m astrid.core.pack.cli validate examples/packs/media
python3 -m astrid.core.pack.cli validate examples/packs/field_notes
```

Running these commands from a source checkout needs both checkouts on
`PYTHONPATH` (`export PYTHONPATH=/path/to/astrid-agent:/path/to/astrid-runtime`)
until the packages are installed; see
[Run Astrid from source](../setup/run-from-source.md).

## Related guides

- [pack-builder skill](../../astrid/packs/_core/docs/pack-builder/SKILL.md):
  deciding what to build and the authoring steps an agent follows.
- [pack-testing skill](../../astrid/packs/_core/docs/pack-testing/SKILL.md):
  where a pack's tests go, which lane they run in, and how to test an action.
- [pack-taxonomy.md](pack-taxonomy.md): the taxonomy fields and how to filter
  by them.
- [contract.md](contract.md): pack identity, capability identity, aliases and
  placement.
- [data-storage.md](data-storage.md): mutable per-project pack settings.
- [discovery-for-agents.md](../guides/discovery-for-agents.md): how a cold agent
  discovers capabilities with `astrid.sdk.discover()` and
  `astrid.sdk.get_capability()`.

Remote registries and per-pack dependency isolation are not supported.
Pack-hosted app tools and interface extensions beyond the `ui` section are a
separate architecture proposal; see
[Pack-Hosted Tools and Interface Contributions](../architecture/pack-hosted-interfaces.md).
