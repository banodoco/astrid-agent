# Runtime-backed leg — design draft, not run

Run on row 3's installed frozen candidate and same Runtime/project, after the offline bridge is complete. `P`, `T`, `S`, `M`, `I`, `H`, `E`, `R`, `K`, `F`, and `TOKEN` below are actual project, timeline, shot, media, item, current head, admitted element, realm, idempotency key, fixture file and retry-preview token from that stack. Use fresh projects/timelines or a documented sequence, capture each exact command, stdout, exit status and resulting immutable head. Use real media and admissions. Do not use dry-run for the claimed write. Capture the actual saved parent config, registry and `config.bundle`, plus affected child configs/registries/bundles, from the same revision, and feed them to the same App parser/loader bridge. This snapshot adapter and command inputs need implementation and validation; `checkout` alone must not be assumed to expose every component. Compare expected contents/order, not just parser success. Fail on missing bundle or unexpected no-write; explicitly classify routes that mutate only project resources.

| Route | Installed-candidate command template | Capture/requirements |
| --- | --- | --- |
| checkout | `astrid timelines checkout T --project P --fresh` | acquired head and actual local draft, including parent/children. |
| commit | `astrid timelines commit T --project P --file F -m qualifier --idempotency-key K` | published head after detached edit; document F and receipt. |
| edit (connected) | `astrid timelines edit T --project P --clip CLIP --at 1` | published head; repeat add-media, add-layer, move, trim and batch operations with valid fixture inputs. |
| apply (connected) | `astrid timelines apply T F --project P` | sheet, accepted head and receipt. Establish connected-mode flags from candidate help. |
| undo, redo publication | `astrid timelines undo T --project P --commit` / `astrid timelines redo T --project P --commit` | each accepted head and receipts, with appropriate prior publication and step IDs as needed. |
| retry | `astrid timelines retry T REF --project P` then `astrid timelines retry T REF --project P --commit TOKEN` | conflict packet and preview token, accepted head; needs real conflict. |
| appearance | `astrid timelines appearance T --project P --clip parent/clip:CLIP --set opacity=0.5` | accepted head and clip value. |
| create | `astrid timelines create --project P --name qualifier` | new timeline ID and its initial saved head. |
| import | `astrid timelines import F --project P --name imported` | imported timeline head; F is valid real `.astrid` archive exported from fixture. |
| duplicate | `astrid timelines duplicate T --project P --name duplicate` | new head and remapped shot identities. |
| restructure | `astrid timelines restructure T --project P` | head before/after; fixture requires valid chapters and renderer equivalence. |
| replace-parent-media | `astrid timelines replace-parent-media T --project P --occurrence-id OCC --clip-id CLIP --source-object-id M --expected-head H` | head and source pin; admitted same-project media. |
| update-element | `astrid timelines update-element T --project P --realm R --clip-id CLIP --pack PACK --element E --revision REV --expected-head H --duration 2` | updated head; installed admitted project pack and effect required. |
| place-element | `astrid timelines place-element T --project P --realm R --target parent/clip:CLIP --pack PACK --element E --revision REV --expected-head H` | updated head; admitted effect and suitable existing clip. |
| shots create | `astrid timelines shots create --project P --name qualifier` | shot response; project resource, no timeline bundle expected until placed. |
| shots add | `astrid timelines shots add S --project P --media M` | shot response and any timeline heads referencing S; establish whether a head is emitted. |
| shots remove | `astrid timelines shots remove S I --project P` | shot response and affected heads, establish bundle emission. |
| shots reorder | `astrid timelines shots reorder S --project P --items I1,I2` | shot response and affected heads, establish bundle emission. |
| shots text set | `astrid timelines shots text set S --project P --kind voiceover_script --text qualifier --expected-head 0` | binding response; assess referencing heads and document artifact. |
| shots plan set | `astrid timelines shots plan set S --project P --timeline T --set status=planned` | accepted timeline head and metadata. |
| rename | `astrid timelines rename T renamed --project P` | identity response and current head; establish whether a new bundle is emitted. |
| archive | `astrid timelines archive T --project P` | lifecycle response; capture head before archive and determine bundle emission. |
| recover | `astrid timelines recover T --project P` | lifecycle response and recovered head. |
| transcripts import | `astrid timelines transcripts import M F --project P` | stored transcript document, then separately refresh and capture saved draft; import itself may emit no bundle. |
| transcripts sync | `astrid timelines transcripts sync T --project P` | saved transcript documents; capture any changed timeline bundle if emitted. |
| transcripts run | `astrid timelines transcripts run M --project P --placement PLACEMENT` | actual transcript artifacts and any saved bundle; requires real transcription execution and separate owner authority if GPU/paid. |
| transcripts refresh | `astrid timelines transcripts refresh T --project P --use-source SOURCE` | actual saved draft with nonempty association; load its bundle. `--run-missing` requires separate GPU authority. |

All rows remain unverified. This draft is not an executable driver: exact input creation, head snapshot adapter, capture of child revisions, nontrivial retry and edit variants and expected assertions remain to be implemented. Installed Runtime and project are required for all rows; row 3's installed frozen stack is the intended host. No Runtime run is authorized in this packet.

## 29 November run 2 evidence and limits

No Runtime leg was run. Offline tests now cover local seeded checkout, detached edit/apply/undo/redo, add-media, add-layer, trim and refresh with `--use-source`, plus the pure command outputs listed by test ID in `coverage.json`. Those results do not authenticate a Runtime head, publish a commit, or prove any template above. `transcripts import` requires media resolution plus document writes; `run` reads managed media, invokes transcription generation and imports its run; `sync` opens a head and writes transcript documents (Agent `astrid/packs/timeline/cli_working.py:416-486,626-637`). Any paid or GPU transcription requires separate authority. Default refresh without a source choice is status-only and does not record an association; the local test now seeds an association with the explicit writer and verifies default refresh preserves the saved bytes; a separate test confirms no association is created when none exists. The earlier fixture lacked source mapping; the pinned-document recipe passes the local authoring check (run2-valid-fixture.log). Runtime admission and publication are unverified.

App R15 cc1d48f0 and current c8ad1d7a have identical `src/tools/video-editor/data/typed`, `src/tools/video-editor/types` and `src/tools/video-editor/lib/timeline-data.ts` trees; this source comparison does not verify an installed R15 journey. Actual installed snapshots, adapter, media admissions, conflict setup, exact CLI options and every head/receipt remain to be established by the authorized journey. The `project-snapshot.mts` input is a same-revision saved config/registry/bundle seed; it rejects missing media types or a missing edited clip and requires full Agent/App SHAs. Tool commands are in `out/README.md` and the Agent helper README. Do not use synthetic snapshots as journey evidence.

Additional inventoried variants: native batch `timelines edit --operations JSON_FILE`, refresh `--run-missing --placement P`, and transcript import `--from-run RUN_ID` need real service inputs and have not run. The exact fully instantiated commands depend on the installed candidate and authorized resources; do not treat these fragments as observed successful CLI invocations.
