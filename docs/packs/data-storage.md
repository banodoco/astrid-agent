# Pack data storage

Use the workspace Runtime's project Documents API for mutable settings and
state that belong to one pack in one project. Keep pack source as ordinary
files, and keep Runtime as the authority for project, timeline, media, task,
run, and published artifact state. A pack is not a database schema or a
second project store.

## Put each kind of data in its owner

| Data | Owner and location |
| --- | --- |
| Pack code, manifests, schemas, assets, and static defaults | Ordinary files in the pack source tree. Declare files used by the pack in `pack.yaml` resources. |
| Mutable settings or small state for a pack in a project | A project-scoped Runtime document, addressed by project ID, pack-owned kind, and stable document ID. |
| Typed settings that belong to a user across projects | The Runtime user app-state API, using the owning feature's key. For example, RunPod policy lives in `generation` → `machines.runpod`. |
| User or project instructions in prose | Runtime preferences, as Markdown. Preferences are guidance, not a typed settings database or authorization grant. |
| Timelines, project media, tasks, runs, and invocation outputs | Runtime-owned project surfaces and published output references. Do not save these as a pack's config document. |
| Compiled modules, admitted source snapshots, and build receipts | Rebuildable derived artifacts, keyed by exact source and build identity. They may accelerate loading but never replace the selected Runtime document. |
| Local source roots, allowed filesystem roots, compiler commands, cache paths, and credential setup | Native host configuration and its path/credential authority. A Runtime document cannot grant access to an arbitrary local path. |

Static pack defaults belong with the pack as declared resources. When a
project needs an editable copy, initialize a Runtime document explicitly from
those defaults and validate the document on every read and write. Do not
rewrite pack source or preference prose to persist typed project settings.
A format declared under `documents` in `pack.yaml` **is** enforced for agent
writes: `astrid documents create` and `astrid documents update` find the pack
that declares the kind and check the content against its schema before
anything is written. Runtime still stores arbitrary JSON, so this is Astrid's
own check in front of the generic route, not a Runtime validator or a second
storage backend; see [Declared formats are checked](#declared-formats-are-checked).

Pack code must explicitly read the settings it needs; the host does not
automatically inject project documents into every invocation. Keep secret
values out of project documents and source resources. Declare required
environment variable names in the relevant capability manifest and use the
existing host-configured credential/secret mechanism for their values.

## RunPod machine storage

RunPod machine preferences are user settings across projects. The authoritative
copy is `machines.runpod` in `/v1/app-state/user/generation`, read and updated
through the versioned Runtime app-state API. It stores GPU order, optional
network volume/datacenter, pinned image, idle timeout, budget ceiling and
credential references. It never stores key bytes or permission to spend.
Use `astrid machines setup` to change it and `astrid machines setup --show` to
inspect sanitized settings plus the selected Runtime data root and realm.
Do not hand-edit Runtime's backing store.

| Data | Location and lifetime |
| --- | --- |
| User machine preferences | Runtime user app-state `generation` → `machines.runpod`; persist across jobs and pod release until explicitly changed. |
| Exact pod custody, paid limits and live lease | Local `<data-root>/runpod/<sha256(account-ref)>/claim.json`; survives host restarts for reconciliation. Keep it until the owner has confirmed cleanup; never delete it to force a new claim. Ended lease history is the sibling `claim.json.ended.json`. |
| Bootstrap source cache | Local `<data-root>/runpod/sources`; clean checkouts pinned by the installed release manifest. Rebuildable source cache, not preferences or custody. |
| Saved network-volume models | `<mount>/astrid/engines/comfyui/models` on the exact selected volume (`/workspace` is the default mount). Persist after pod release; deleting the volume is an explicit owner decision. |
| Pod engine and models without a volume | `/root/astrid/engines/comfyui` and its `models` directory on the pod's container disk. Warm reuse keeps them; pod termination removes them. |
| Pod Runtime and job scratch | `/root/astrid/runtime-data` and `/root/astrid/runs/<run-id>` on container disk. Reset removes prior job folders/attempt scratch and replaces the temporary realm before reuse; pod termination removes the disk. These are not durable outputs. |
| Published outputs and local copies | Runtime owns published output references and durable readback. Generation copies default to caller-local `./outputs/<task-id>/` or `--out`; pod release does not delete those copies. Preserve an unsettled local spool and the original receipt until publication can be recovered. |

Machine listing reads local custody, not the provider account. The owning
host's timers enforce idle and paid expiry only while it runs. A stopped host
or sleeping computer can leave a pod billing past the scheduled release;
the journal records custody but is not a provider-side spending cap. See the
[RunPod machine skill](../../astrid/packs/runpod/docs/SKILL.md#runpod-generation-machines)
for consent, keep and release commands.

## Identity, content schema, and concurrency

For a pack's ordinary per-project configuration, use the exact namespaced
kind `<pack_id>.config`, such as the editorial pack's `config` kind. For independent named
collections, pass a stable collection name as the helper's third argument;
do not append every pack's state to one growing realm-wide document.

Use Astrid's existing [stable document ID helper](../../astrid/sdk/documents.py#L23)
with the canonical Runtime project ID. Keep Runtime's document version
separate from the version of the content your pack understands:

- Kind and document ID are stable identity. Do not change them to rename a
  payload schema.
- Put a schema marker such as `editorial.config/v1` in the JSON content.
- Runtime `version` is the compare-and-swap (CAS) version for writes. It is
  not the payload schema version.
- Astrid checks a declared schema on every `documents create` and `documents
  update` ([below](#declared-formats-are-checked)). The owning pack still
  performs any explicit schema migration, and must reject an unknown newer
  schema without overwriting it.
- Create defaults only during an explicit initialization action. Inspecting or
  running a pack must not create a document or seed over an existing one.
- Update with the version you just read and an idempotency key. If Runtime
  reports a conflict, read the current document, validate it, and reconcile
  deliberately; never retry a stale replacement or merge silently.

For known settings, compute the stable ID and fetch that document directly.
Do not list every document or every pack config to find one record. With
1,000 packs, each pack still has its own project-scoped record in the same
generic Runtime store; there is no global mutable pack index, one database per
pack, or all-packs JSON file. Listing is for explicit inspection and should
remain paginated; it is not the lookup path for a known record.

Here is a create-or-read and CAS update using the existing SDK. Replace the
project placeholder with the canonical Runtime project ID resolved by the
host. This example is for an ordinary pack configuration; the owning pack's
real validator should check all required fields and value constraints.

```python
import uuid

from astrid.sdk import AstridClient
from astrid.sdk.documents import stable_document_id

project_id = "<canonical-runtime-project-id>"
pack_id = "my_pack"
kind = f"{pack_id}.config"
document_id = stable_document_id(project_id, kind, "default")
schema = f"{kind}/v1"
defaults = {"schema": schema, "quality": "balanced"}
init_key = uuid.uuid4().hex  # Keep this key if the same create must be retried.

with AstridClient.open_from_launcher(start_pack_host=False) as client:
    current = client.documents.show(document_id, project=project_id)

    if current.ok:
        record = current.data
    elif current.error.code == "not_found":
        created = client.documents.create(
            project=project_id,
            kind=kind,
            document_id=document_id,
            content=defaults,
            idempotency_key=init_key,
        )
        if created.ok:
            record = created.data
        elif created.error.code == "conflict":
            # Another initializer may have won. Read it; do not replace it.
            winner = client.documents.show(document_id, project=project_id)
            if not winner.ok:
                raise RuntimeError(winner.error.message)
            record = winner.data
        else:
            raise RuntimeError(created.error.message)
    else:
        raise RuntimeError(current.error.message)

    if record["kind"] != kind:
        raise RuntimeError("Configuration document kind does not match this pack")
    config = record["content"]
    if not isinstance(config, dict) or config.get("schema") != schema:
        raise RuntimeError("Unsupported pack configuration schema; preserve and migrate it explicitly")

    # Only run this update in response to an explicit request to change quality.
    next_config = {**config, "quality": "high"}
    update_key = uuid.uuid4().hex  # Reuse for retries of this exact update.
    saved = client.documents.update(
        document_id,
        project=project_id,
        content=next_config,
        expected_version=record["version"],
        idempotency_key=update_key,
    )
    if not saved.ok:
        if saved.error.code == "conflict":
            raise RuntimeError("Settings changed concurrently; fetch, validate, and reconcile before retrying")
        raise RuntimeError(saved.error.message)
    print("Saved Runtime document version", saved.data["version"])
```

`client.documents.create` and `client.documents.update` run the same check the
CLI does when `pack.yaml` declares the kind; `client.documents.checkin` does
not.

For a retry of the same logical write after an uncertain network result, reuse
that operation's idempotency key. Use a new key for a new write. A concurrent
create conflict is safe to accept only after the winning record's project,
kind, stable identity, and content schema are checked. Do not treat the
Runtime's generic JSON acceptance as validation of your pack schema: for a
declared kind the check is Astrid's, in front of the write, and the Runtime
itself stores whatever it is given.

The `documents` CLI family can create, inspect, and edit the same records.
Compute the ID from the SDK helper, write the whole document back at the
version you read, or use checkout/check-in for a conflict-safe manual edit:

```bash
PROJECT_ID="<canonical-runtime-project-id>"
INIT_KEY="<unique-key-for-this-create-operation>"
DOCUMENT_ID="$(python3 -c 'import sys; from astrid.sdk.documents import stable_document_id; print(stable_document_id(sys.argv[1], "my_pack.config", "default"))' "$PROJECT_ID")"
astrid documents create --project "$PROJECT_ID" --kind my_pack.config --format json \
  --file ./my_pack.config.json --document-id "$DOCUMENT_ID" --idempotency-key "$INIT_KEY"
astrid documents show "$DOCUMENT_ID" --project "$PROJECT_ID" --json
# Edit ./my_pack.config.json, then send the whole document back at that version.
astrid documents update "$DOCUMENT_ID" --project "$PROJECT_ID" --expected-version 1 \
  --format json --file ./my_pack.config.json
# Or edit it by hand through the older route, which does not check the schema.
astrid documents checkout "$DOCUMENT_ID" --project "$PROJECT_ID" --file ./my_pack.config.json
# Edit and validate the JSON with the owning pack.
astrid documents checkin ./my_pack.config.json
```

`create` and `update` check the content when `pack.yaml` declares the kind,
and store a kind no pack declares exactly as given. `checkout` and `checkin`
are unchanged: they write the whole file through the same generic route and do
not check a declared schema. Check-in preserves the local file on a version
conflict. Fetch the latest version to a different path, inspect and reconcile
both versions, then submit a new update against the observed Runtime version.

## Declared formats are checked

A pack that declares a `documents` entry gets its data checked on every write
an agent makes, with no extra code in the pack:

```yaml
# pack.yaml
documents:
  note:
    format_version: 1
    schema: schemas/note.schema.json
```

This is kind `my_pack.note` at format version 1 with the content marker
`my_pack.note/v1`. Both write routes find the declaring pack, refuse a schema
it cannot check, and then check the content:

```bash
astrid documents create --kind my_pack.note --format json --file ./note.json
astrid documents update <document-id> --expected-version <version you read> \
  --format json --file ./note.json
```

The same two commands are the MCP tools `documents_create` and
`documents_update`, generated from the CLI, so a panel and an agent refuse bad
data the same way.

- **The subset is published.** A schema outside the
  [supported subset](../../examples/packs/field_notes/schemas/draft7-subset.json)
  is refused, never skipped, so a keyword Astrid cannot check is never
  mistaken for one that passed. The subset is draft-07 with `$schema`,
  `title`, `description`, `type`, `enum`, `const`, `properties`, `required`,
  `additionalProperties`, `items`, `minItems`, `maxItems`, `minLength`,
  `maxLength` and `pattern`. `$ref`, the composition and conditional
  keywords, and every keyword this list omits are refused; a refused schema
  names the keyword.
- **A bad value names its field.** The refusal reports the failing value by
  the shared field-path convention (`items[0].id`, or the property itself for
  a missing or unexpected one, and `<root>` for the document itself) and says
  what was expected there.
- **The stored kind decides the schema.** The kind is read from the document
  being replaced, never from a marker inside the submitted content, so a
  caller cannot choose which pack's schema its write is checked against.
- **A stale write names the current version.** The write is refused, the
  version to read is in the message, and the caller's file is untouched.
  Reading the document again and resending it at that version is the retry.
- **A declaration Astrid cannot trust refuses the write.** A schema that is
  missing, unreadable, broken, or declared by two packs refuses with the pack
  named; a kind whose pack was set aside during discovery refuses the same
  way. It never reads as an undeclared kind, because a silent pass would write
  unchecked data.
- **One broken pack does not refuse another pack's data.** When the pack
  collection itself cannot be read — a duplicated pack id, say — Astrid reads
  the manifests one at a time instead, so only a kind whose own pack is the
  broken one is refused. Every other kind is still checked against its own
  pack's schema, and a kind no pack declares is still written as before.
- **Astrid's own kinds are never checked.** `media.transcript`,
  `h3_av.recast-checklist`, `astrid.project-pack` and `astrid.preferences` are
  Astrid's, so no pack schema applies to them: a pack may be called `media`,
  `h3_av` or `astrid` without being able to refuse Astrid's own writes.

The worked example is the field-notes pack in
[`examples/packs/field_notes`](../../examples/packs/field_notes): its manifest,
its schema, the subset, and `vectors.json` with the good and bad data and
schemas shared with the App, each refusal naming its field path.

## Limits

- A document belongs to one project. The same pack in two projects has two
  documents, and a document cannot be shared or moved between projects.
- Keep one document under 256 KiB and one format to hundreds of documents. The
  Runtime refuses a JSON request body over 1 MiB, so a document that grows
  without a bound stops saving long before it stops being wrong.
- A panel refreshing its view does it on open, on focus, and before saving:
  the version it read is the version it must send back.
- There is no history. A version is the compare-and-swap stamp for a
  whole-document write, not a revision to return to, and a write that is
  replaced is gone.

The raw document routes stay generic, so the check above catches mistakes, not
misuse: it knows nothing about your pack beyond the schema it declares.

## Astrid project-pack binding record

Astrid's project-draft-pack coordinator is the first core adopter of this
contract. It uses kind `astrid.project-pack`, with default ID
`stable_document_id(canonical_project_id, "astrid.project-pack", "default")`
and content schema `astrid.project-pack/v1`. This core-owned binding record
contains the stable pack ID, a portable source-binding key and relative
manifest path, plus admitted element references and their source snapshot
digests. The shape is small and project-scoped:

```json
{
  "schema": "astrid.project-pack/v1",
  "pack_id": "project_<stable-id>",
  "source_binding_key": "project-packs",
  "relative_manifest": "<realm>/<project>/packs/project_<stable-id>/pack.yaml",
  "admissions": [
    {
      "id": "thirty-block-reveal",
      "kind": "effect",
      "revision": "sha256:<64-hex-source-revision>",
      "snapshot_digest": "<64-hex-snapshot-digest>"
    }
  ]
}
```

Separate named collections use separate IDs. Compiler receipts and compiled
modules remain derived artifacts. The binding record does not store source
code, absolute machine paths, compiler commands, preferences, or credentials.

The native host resolves a portable source-binding key to a permitted local
source root and supplies compiler/cache configuration. A stored key is
identity, not a filesystem grant. Draft code remains editable files outside
generated caches; successful admission refers to verified immutable derived
inputs. Missing local source after a Runtime restore is an explicit
source-unavailable condition: Runtime backup covers the binding/config
document, not an external source tree. Do not recreate missing code from an
admission record or choose a different source root silently.

Persist the selected `pack_id`; do not silently derive a replacement when a
project or realm is restored or moved.
