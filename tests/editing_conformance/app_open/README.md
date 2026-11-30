# Agent writes and App-open bridge

The offline harness reads saved draft bytes at the save seam and opens present envelopes through the real App parser and loader. See [the evidence inventory](../../../docs/qualification/row-4-evidence/README.md) for the claim, operation states and limits. App checkout, dependencies and Node 20.19.4 are required; set `ASTRID_APP_ROOT` and absolute `ASTRID_APP_NODE`. Python and Node network guards supplement the required network namespace. The media recipe generates local image, video and audio fixtures.

## Row 3 snapshot projection (v1)

Input `SEED.json` must be captured from one real revision and contain its saved App-provider `config`, `registry` (`{ "assets": ... }`) and `bundle` (the `parent.config.bundle` envelope). The adapter that exports these from an installed project is owned by row 3 and has not been verified here. This tool does not create journey snapshots. It fails on missing input, invalid bundle, missing image/video/audio config clips or an absent/mispositioned edited clip in config. It records clipOrder but does not require the edited clip there or as an App action. The supplied SHAs must identify the actual installed snapshot sources, not the worker's arbitrary checkout. Run offline with `ASTRID_APP_ROOT` naming the App checkout supplying the parser, provider and loader:

```sh
cd /home/user/codex/q5/astrid-app
TSX_TSCONFIG_PATH="$PWD/tsconfig.json" ./node_modules/.bin/tsx ../astrid-agent/tests/editing_conformance/app_open/project-snapshot.mts SEED.json before-update AGENT_SHA APP_SHA EDITED_CLIP_ID EDITED_START_SECONDS > before-update.json
# Repeat with after-rollback and after-re-update and the corresponding actual seed and SHAs.
python3 ../astrid-agent/tests/editing_conformance/app_open/diff-projections.py before-update.json after-rollback.json after-re-update.json > diff.json
```

The diff exits 0 when equal, 1 on a difference (or an error), and emits paths rooted at `$` into `projection` for each snapshot relative to before-update. Compare exit and JSON; do not interpret an error as a successful comparison. Paths use `.key` and `[index]`, preserving array order. The versioned snapshot contains SHA-256 of the recursively key-sorted compact JSON encoding of the source `bundle` value (not the seed file's raw bytes). Objects are key-sorted, arrays are retained in order. The projection selects loader `output` fps/resolution/width/height; `tracks` id/kind/label; `clipOrder`; canonical `config.clips` id, clipType, track, asset, at, from, to, hold, speed, volume, muted, opacity, plus matching registry media_id/object_id/type/duration; and `rows` action id/start/end. Other config properties are outside this projection. Provider paths and resolved URLs, `configVersion`, head/revision IDs, signatures, diagnostics and effects are not selected because they are transport/derived state rather than this comparison's clip identity and placement. No claimed Release 15 incompatibility has been established: `excluded_fields` lists only documented volatile provider fields, not inferred Release 15 incompatibilities. This means the projection is not evidence that unselected properties survive. Extend it only with evidenced mappings and exclusions.

