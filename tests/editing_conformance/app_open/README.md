# Agent writes and App-open conformance (interim)

The tests in `../test_agent_writes_open_in_app.py` use a versioned fixture recipe, real Agent writers, local checkout save/reload, and the real App `parseTimelineBundle`, `InMemoryDataProvider` and `loadTimelineJsonFromProvider`. Selected detached checkout, edit, apply, undo, redo and transcript refresh paths load three media clips. Native command outputs marked pure-only are serialized test artifacts, not persisted drafts or Runtime publications. Current coverage and failures are recorded outside the checkout in `/home/user/codex/q5/out/coverage.json` and logs; this is not a qualification pass.

`fixture_recipe.py` builds one 16x16 red PNG, one 16x16 blue FFV1 30-fps one-second MKV and one mono 8-kHz one-second silent PCM WAV with local ffmpeg; recipe v1 writes exact invocation, hashes and byte counts to `manifest.json`. The test builds twice and compares hashes. This host uses ffmpeg 6.1.1-3ubuntu5, Node 22.23.5 (App `.nvmrc` says 20.19.4), Python 3.13.18. The fixture is assembled as a pinned source document through the Agent adapter; its local authoring check is valid. Actual Runtime admission and publication remain unverified.

Prerequisites are explicit failures: App checkout, node_modules, Node, tsx, tsconfig, parser, composition parser, provider and loader. Default App path is the sibling `astrid-app`; `ASTRID_APP_ROOT` can override in direct runs, but `scripts/worker-env/agent-pytest.sh` uses `env -i` and does not forward it. Do not edit that wrapper. App imports use `.mts`, App `tsx`, and `TSX_TSCONFIG_PATH` set to the App tsconfig. Tests deny Python IP socket and DNS calls, set `sitecustomize` for Python children, and preload the Node socket/DNS guard for children; entrypoints also import the Node guard. Unix-domain IPC remains available. This defense is in addition to the required network namespace, not a substitute for it. Negative preflights construct scratch checkouts and assert failures; no real App files are modified.

```sh
cd /home/user/codex/q5/astrid-agent
unshare -rn -- bash scripts/worker-env/agent-pytest.sh -q -rA tests/editing_conformance/test_agent_writes_open_in_app.py
unshare -rn -- bash scripts/worker-env/agent-pytest.sh -q -rA tests/sdk/test_timeline_sync.py tests/packs/timeline/test_cli_commit_move.py tests/editing_conformance/test_recipe_occurrence_create.py tests/packs/timeline/test_cli_media.py
```

The bridge accepts a JSON object with a saved `bundle` and optional `config`, `registry`, and `composition`. It calls the direct bundle parser and, when present, `parseShotComposition`, then calls the provider and loader. The two mutation tests remove `assetId` and `schema_version` from an actual saved refresh bundle. The one-frame tests independently check integer ms for 30 and 30000/1001 fps. The composition parser test uses the App's own fixture, not an Agent-produced composition.

## Row 3 snapshot projection (v1)

Input `SEED.json` must be captured from one real revision and contain its saved App-provider `config`, `registry` (`{ "assets": ... }`) and `bundle` (the `parent.config.bundle` envelope). The adapter that exports these from an installed project is owned by row 3 and has not been verified here. This tool does not create journey snapshots. It fails on missing input, invalid bundle, missing image/video/audio clips or an absent/mispositioned edited clip. The supplied SHAs must identify the actual installed snapshot sources, not the worker's arbitrary checkout. Run offline with `ASTRID_APP_ROOT` naming the App checkout supplying the parser, provider and loader:

```sh
cd /home/user/codex/q5/astrid-app
TSX_TSCONFIG_PATH="$PWD/tsconfig.json" ./node_modules/.bin/tsx ../astrid-agent/tests/editing_conformance/app_open/project-snapshot.mts SEED.json before-update AGENT_SHA APP_SHA EDITED_CLIP_ID EDITED_START_SECONDS > before-update.json
# Repeat with after-rollback and after-re-update and the corresponding actual seed and SHAs.
python3 ../astrid-agent/tests/editing_conformance/app_open/diff-projections.py before-update.json after-rollback.json after-re-update.json > diff.json
```

The diff exits 0 when equal, 1 on a difference (or an error), and emits paths rooted at `$` into `projection` for each snapshot relative to before-update. Compare exit and JSON; do not interpret an error as a successful comparison. Paths use `.key` and `[index]`, preserving array order. The versioned snapshot contains SHA-256 of the recursively key-sorted compact JSON encoding of the source `bundle` value (not the seed file's raw bytes). Objects are key-sorted, arrays are retained in order. The projection selects loader `output` fps/resolution/width/height; `tracks` id/kind/label; `clipOrder`; canonical `config.clips` id, clipType, track, asset, at, from, to, hold, speed, volume, muted, opacity, plus matching registry media_id/object_id/type/duration; and `rows` action id/start/end. Other config properties are outside this projection. Provider paths and resolved URLs, `configVersion`, head/revision IDs, signatures, diagnostics and effects are not selected because they are transport/derived state rather than this comparison's clip identity and placement. No claimed Release 15 incompatibility has been established: `excluded_fields` lists only documented volatile provider fields, not inferred Release 15 incompatibilities. This means the projection is not evidence that unselected properties survive. Extend it only with evidenced mappings and exclusions.

The unit check `test_row3_projection_and_path_diff` uses three copies of a local fixture to exercise the interface, equality and a changed clip path. Those are synthetic snapshots, not update or rollback evidence. Node here is 22.23.5; App `.nvmrc` specifies 20.19.4.

For the R15 comparison, `git diff cc1d48f016fde55ad6b0609c619d8a4bcec56823 c8ad1d7af2d84d6c8b914317260f45638690fec1 -- src/tools/video-editor/data/typed src/tools/video-editor/types src/tools/video-editor/lib/timeline-data.ts` is empty. In both, `timelineBundle.ts:24-28` declares the same envelope and `timeline-data.ts:100-117` the same loader fields. No R16-only field among those compared is therefore excluded on R15 compatibility grounds. This is source comparison, not proof that an installed R15 project can open the candidate's data.

The loader's `clipDisplayNames.ts` dependency differs between those heads only by exporting/renaming the existing registry-name helper; its call in display-name derivation is otherwise unchanged. Display names are derived `meta` and outside the selected projection; this comparison does not establish equivalence of every transitive loader dependency.

The native `clip.delete` case deliberately uses `build(..., no_child_intent=True)`: the command's existing guard refuses a closure containing any declared cut/word/sequence relations, even on other clips. This variant removes those declared child relations before the pinned source document is built while retaining the three parent media and parent transcript association. The original refusal is retained in `run2-native-three-media-retry.log`; this variant exercises the supported offline deletion rather than asserting the original guard should allow it.

The placement create/unplace variants use `placement_ready=True`, which adds a visual child track and saved child bundle before the source document is pinned. They use a synthetic verified catalog selection pointing to the actual generated PNG; this is offline engine/provider evidence, not authentication or publication by Runtime. The unplace case deliberately creates the clip first and uses the relation-free child variant required by the unplace guard.

Parent media swap/duplicate uses `no_video_file=True`: the same generated video remains on disk and is identified by its digest, while the registry omits the local file codec because the native duplicate contract rejects that codec. Old and replacement catalog selections are synthetic; the results do not prove Runtime admission.

`timeline.init` starts with a pristine empty document, then deliberately creates the two tracks, adds all three generated media via native media-add commands using synthetic catalog selections, and copies the actual locally refreshed transcript envelope before saving and opening. The initialization is not itself a publication, and the following media selections are not Runtime-authenticated.

The producer-guard three-media witness deliberately reuses a portable synthetic guard pin and follows it with a real move. It checks the guard record has a dependency and no writes and then opens the saved resulting draft. Its pin is not verified against the fixture by Runtime; it does not prove an accepted producer publication.

The clip-element case seeds a draft effect on the video and uses the existing `project-1` admitted-schema conformance fixture, including its realm and pinned schema bytes. This is local schema input evidence, not proof that the fixture's admission is present in an installed Runtime.

At ffmpeg 6.1.1-3ubuntu5 the v1 generated media were: PNG 101 bytes, SHA-256 `1b2bbf246184130848230202b2aad630691442c709f7ff015eb25b8639a5e5e1`; FFV1 MKV 1330 bytes, `3db536722b36211abade92e89b79312f55b34a9ce882095711d2e546642b9367`; mono 8 kHz PCM WAV 16078 bytes, `da78479fdef07adb2834ceb8e90f22b6ca71988b030790d8671d70982a228b09`. The recipe records exact per-run ffmpeg command arrays and recomputed byte counts/hashes in `manifest.json`; these host-specific values are evidence, not a cross-version ffmpeg pin.
