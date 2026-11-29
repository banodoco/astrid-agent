# Preliminary App parser/loader probe

This is **incomplete**, not the Release 16 qualification harness or row 3 projection. It tests only a saved transcript refresh association and two parser mutations. The loader is seeded with its default empty config and registry, so this does not demonstrate that any clip opens. Other routes, native operations, deterministic media fixture, projection, timing and composition checks, network guard, and dependency negative preflights are not implemented.

From sibling checkouts, install App dependencies using `npm ci --legacy-peer-deps`, set up Agent with `bash scripts/worker-env/agent-setup.sh`, then run:

```sh
cd /home/user/codex/q5/astrid-agent
unshare -rn -- bash scripts/worker-env/agent-pytest.sh -q -rA tests/editing_conformance/test_agent_writes_open_in_app.py
```

The `.mts` bridge takes a path to a JSON object containing a `bundle` property and optionally App provider `config` and `registry` seeds. It calls the App's actual `parseTimelineBundle`, `InMemoryDataProvider`, and `loadTimelineJsonFromProvider`, printing loader JSON. The test uses the sibling `astrid-app` path: the worker pytest wrapper clears `ASTRID_APP_ROOT`. The bridge uses the App's `tsx` and `TSX_TSCONFIG_PATH` for aliases. The process must be isolated externally; this probe has no internal network guard. The output is not the versioned row 3 projection and must not be used for journey comparison.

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
