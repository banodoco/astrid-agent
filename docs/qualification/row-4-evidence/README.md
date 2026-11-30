# Row 4 evidence

## Previous hosted run

Attempt 1 of hosted run `46438620813` on 30 November 2026 tested Agent `e25d57536847dac7d051ce2ea2270d04f1251c99` with App `50c65a173f190c1133d71f4aacb86d0a2b0f99ca`. Its log, JUnit report and `by-id.json` record 109 passed and 2 failed. All 36 mapped operation tests ran. Only `track.create` and `track.set` failed, when detached save rejected divergent track lists (astrid-dev#2284). [GitHub Actions run and artifact](https://github.com/banodoco/astrid-agent/actions/runs/46438620813)

The artifact's `coverage.json` is a byte-for-byte copy of the historical offline inventory for Agent `f2d7797cae2ac850224f03948e82b62c8d93b27b`. That offline run also recorded 109 passed and 2 failed. The additional restructure parent-envelope assertion at `41584528` passed a focused rerun. The hosted results predate the review fixes for missed edits, child-envelope coverage and media identity assertions.

The workflow's `by-id.json` maps pytest node IDs to pytest outcomes. A passing outcome alone does not establish that a writer entrypoint ran or that a write persisted; the artifact is not a writer-entry record.

## Previous hosted run after round 1

[Hosted run 46443819944](https://github.com/banodoco/astrid-agent/actions/runs/46443819944) tested Agent `1e6e86c3bdea2a5fbabeb498af82c1b531fd956d` with App `50c65a173f190c1133d71f4aacb86d0a2b0f99ca`: 109 passed and the same two track failures. It predates the round 2 changes.

## What this harness is for and what it does not prove

The harness opens the active draft after each tested save or restore through the App's real parser and loader; history snapshots in draft.history are not opened. Its checks and selected mutation matrix reject the failure classes exercised for #1849 and #1776 and gross writer no-ops. They do not prove every field of every edit: the inventory states the selected fields and explicit non-claims per operation, route and SDK entry. An absent immediate envelope and the two detached-save failures are separately classified; the harness cannot open a bundle that was not written. These are offline seeded fixtures, not Runtime publication or installed-App journeys.

## How this review ended

Eleven independent review rounds were completed; hosted runs are listed in the PR.

INFORMATIONAL: The history consistency control removes `at` from `parent.clips` only; absence from both parent clip lists is not established. History snapshots in `draft.history` are not opened, and a snapshot missing shot A `schema_version` can be restored by a later untested undo. The saved-edit millisecond check permits missing or null occurrence fields, including `occ-A.placement.start_ms` and `occ-A.duration_ms`; it checks integer types only for non-null occurrence geometry it finds. Round 4 replays showed accepted corruptions outside the inventory: add-media can lose or substitute the audio registry entry or leave A unplaced; parent edits and history can drop A; sheet can omit `on`, and trim and layer actions can have incorrect ends; restructure can duplicate occurrence IDs, add an unplaced shot, or change source bounds; checkout, refresh, and snapshot checks can miss picture action rows; init and default refresh can omit expected refresh work or perform an identical-byte save. The anchor document-kind control rejected the tested wrong kind, and the retained-B discrepancy identified in round 7 is addressed by raw saved comparisons.

## Current inventory

[`coverage.json`](coverage.json) is the authoritative field-level claim table. Each entry has `established` and `not_established` lists; the reason and counts are checked against those lists by `python3 tests/editing_conformance/app_open/check_coverage_claims.py`. All local App-open operation, route and SDK entries are partial: passing one fixture does not establish every field or variant. Native operations comprise 30 partial, 4 no-bundle, and 2 failed. The separately scoped selected-target matrix has 438 rejected and 282 not applicable cells, with no accepted or error cells; it tests one selected target per category and boundary. One former rejection is now N/A: the occurrence.place-shared provider no-op differed only in a serializer-derived clip annotation excluded from the comparison. All 30 writer no-ops were rejected. The round 11 local matrix reproduced all 720 round 10 statuses. The full offline harness on test code `cec4c4a1d8d0de550098cbcea41a458002a8242a` passed 123 tests and retained the same two track failures.

The typed-bundle numeric audit checks the schema version and item extent bounds; item payload and loose bundle extensions are arbitrary data. Saved items with textual payload start, end and start_ms are accepted by the App loader; saved-edit and native move checks require integer types for non-null occurrence geometry millisecond values for integer type, without requiring those values to exist. Arbitrary clip parameters, including textual `params.start`, are excluded from the numeric audit. Native clip.add-media also checks the App action duration from its requested timing, including a speed mutation control.

The parent-edit CLI tests retain shot B and its placements, not the complete shot and placement sets; history reads the restored video through `Checkout.clip()` and checks the App video action start and the type of present restored video.at; round 9 replay found that setting both source bounds to null passed. Add-media checks a directly opened child’s alias, start and action, not the registry media identity or placement. Sheet apply checks action start, not its saved declaration; trim checks source bounds and action presence, not effective duration; add-layer checks selected config and clipOrder, not action or effective duration. Seeded checkout and explicit refresh check clipOrder and selected fields, not App action rows. Restructure checks three distinct chapter shot IDs, chapter clip membership, relative starts, source-speed-adjusted App action durations and asset identities, plus App actions for the opened chapters and retained source; it does not check occurrence-ID uniqueness, the complete shot set, or independent chapter source bounds. The row-3 snapshot guard checks the edited clip ID and start in config; clipOrder is recorded but not required to contain it, and an action is not required.

N7 mutates `at` only on a clip with nonempty pinned `app.astrid.word_anchors`; authored word expressions such as `on`, `until`, and `for` are excluded. For `occurrence.place-shared`, opening the raw saved child gave `a-rocket` a start of 1.30 seconds both before and after shared placement; opening the child obtained through `Checkout.load()` gave −6.70 seconds afterward. The mapped test does not assert child timing, and its preservation is not proven. N2 applies to copied children, not derived restructure chapters. Provider envelope loss (N9), bogus generation references in a generated chapter, and App row-ID uniqueness are not established. Runtime publication, authenticated acquisition, installed App opening, and update or rollback journeys remain unverified.

Earlier local test code `370303b5` against App `50c65a17` returned 118 passed and the two known track failures. The following earlier run descriptions are historical.

The matrix driver is [`mutation_matrix.py`](../../../tests/editing_conformance/app_open/mutation_matrix.py). All 720 cells were rerun locally on test commit `420ecef7` against App `50c65a17`; the results and N/A reasons are in the worker handoff. The complete offline App harness at that test commit returned 109 passed, two failed and zero skipped; only `track.create` and `track.set` failed at detached save (astrid-dev#2284). The previous full local offline harness at `d408db2b` recorded 109 passed and only `track.create` and `track.set` failed at detached save (astrid-dev#2284). The prior hosted runs are durable historical receipts, not evidence of the current local candidate. Offline fixtures use local media and seeded verified inputs. Runtime publication, authenticated acquisition, Agent-authored Runtime composition, installed App opening, and update or rollback journeys remain unverified.

---

<!-- Row 4 (Agent timeline writes open in the App) evidence, kept on the paused, unlanded branch release/16/q-agent-writes-open. Produced by Codex workers R16-Q-05 and R16-Q-10 for the Release 16 Qualifier, 29-30 Nov 2026. Paused by the owner until qualification restarts; red on purpose (astrid-dev#2284: track.create and track.set cannot be saved; also in Release 15). Local file paths below refer to the worker container and no longer exist. -->
# R16-Q-05 worker evidence — qualification failed

The historical run ended on Agent branch `release/16/q-agent-writes-open` at `4bdb900692f2da1cf0aa7027f3245386900081dd` (clean local checkout). Starting head `03481d42849fa2b586dd1aaf9d1267f740914383`; product source before the preliminary probe `d3b94f28a0d0b2d7c8b87f17900b778e365b8dd9`. App `c8ad1d7af2d84d6c8b914317260f45638690fec1`, clean tracked checkout at inspection. Local commits only; no push, GitHub write, CI dispatch, paid infrastructure or Runtime publication.

This is a completed local test attempt, not a qualification pass. The test-only helper is under Agent `tests/editing_conformance/app_open/`; exact interfaces and source comparison are documented there. The recipe rebuilds image, video and audio files and stores manifest hashes and commands in `run2-fixtures/manifest.json`: 101-byte image `1b2bbf246184130848230202b2aad630691442c709f7ff015eb25b8639a5e5e1`, 1330-byte video `3db536722b36211abade92e89b79312f55b34a9ce882095711d2e546642b9367`, 16078-byte audio `da78479fdef07adb2834ceb8e90f22b6ca71988b030790d8671d70982a228b09`. The saved fixture has a move and nonempty transcript association in the refresh test, and a real App loader projection with image/video/audio. Detached checkout, edit, apply, undo/redo, media add, layer add and trim have local saved-loader witnesses. Checkout head acquisition was seeded, not Runtime-backed. The initial fixture lacked `source_mapping`; the pinned-document recipe now passes the local authoring check (`run2-valid-fixture.log`, `run2-valid-fixture-assert.log`). Runtime admission and publication remain unverified.

Environment: Python 3.13.18, pytest 9.0.2, Node v22.23.5 (App `.nvmrc` requests 20.19.4), App tsx 4.21.0, ffmpeg 6.1.1-3ubuntu5; App dependencies installed with `npm ci --legacy-peer-deps` (earlier `npm-ci.log`). The Agent pytest wrapper clears `ASTRID_APP_ROOT`, so tests default to the sibling checkout and explicitly fail on missing App/dependencies. Python and Node denial guards plus negative preflights are tested inside `unshare -rn`, which is required and available here.

From `/home/user/codex/q5/astrid-agent`, exact selections and full per-test IDs/output:

```sh
unshare -rn -- bash scripts/worker-env/agent-pytest.sh -q -rA tests/sdk/test_timeline_sync.py tests/packs/timeline/test_cli_commit_move.py tests/editing_conformance/test_recipe_occurrence_create.py tests/packs/timeline/test_cli_media.py
unshare -rn -- bash scripts/worker-env/agent-pytest.sh -q -rA -o tmp_path_retention_policy=all --basetemp=/home/user/codex/q5/out/run2-proof-artifacts tests/editing_conformance/test_agent_writes_open_in_app.py
```

The focused suites passed 179 tests at `acf76a12fc5f27c517d246dcba998cc3125d3158`, log `run2-focused.log`, exit 0. Later changes affect only test helpers, not their product inputs. The artifact-retaining new-file run at `820ba3704b650f75a988faad478c69115476ccd2` had 100 passed and 6 failed, log `run2-candidate.log`, exit 1; retained artifacts are in `run2-candidate-artifacts/`. The later default-refresh input correction passed both preservation and no-choice checks (`run2-refresh-default-preserve.log`, `run2-refresh-default-status.log`); it retained the existing assertions and added byte-preservation assertions. That historical full run returned exit 1: 105 passed and 5 failed (`run2-proof.log`, `run2-proof-artifacts/`). Earlier runs, including `run2-current.log`, `run2-final.log` and `run2-artifacts.log`, remain available. Exact test IDs and full failure traces are in those logs. No pod was created.

Failures, not suppressed:

- `test_native_multi_command_golden[recipe_parent_media.json]`: actual parent registry assets include `duration` while the checked-in golden's `after_bundle` omits it. `run2-native-multi.log` contains the original failure.
- `test_native_word_anchor_pure`: actual `derived_writes` has four entries including a parent `config.clips` mirror; the checked-in golden has three. `run2-native-patch-anchor.log` contains the original failure.
- `test_native_three_media_saved_loader[track.create]` and `[track.set]`: valid pinned fixture native outputs have differing parent and config track lists; detached Checkout save fails `the parent holds two different track lists (tracks and config.tracks)`. Agent `_command_state.py:185-191` selects config tracks, `_recording.py:238-247` mirrors clips only, and `lookup.py:461-465` refuses divergent tracks. `run2-track-final.log` and `run2-track-final-witness/` preserve the failure and native outputs. This is an offline command-engine to detached-save finding, not a proved Runtime publication defect.
- `test_native_restructure_saved_app_loader`: native execution produces three placements, but its seeded child bundle is absent after the detached checkout is saved (`KeyError: 'bundle'`). The correct child-snapshot adapter and expected bundle preservation remain unresolved; see `run2-native-restructure-app-child.log`.
- Earlier `test_refresh_default_saved_three_media_app_loader` failed with `KeyError: 'transcriptReferences'` because default refresh is status-only. The corrected setup first records an association through the explicit writer, preserves the existing assertions, and additionally requires that default refresh leave the saved bytes unchanged. A separate no-association test confirms unchanged bytes and no association; it does not detect an identical-byte write. Both pass; original `run2-refresh-default.log` is retained.

The earlier inventory recorded 36 operations, 9 covered, 20 pure-only, 2 no-bundle, and 5 failed cases (two track mirrors, two golden comparisons and a restructure snapshot adapter). Routes: 10 covered local variants, 30 Runtime-required, and 3 no-bundle. Pure output does not prove saving or App opening, and local route variants do not prove all flag combinations. `runtime-leg.md` is a design, not a run or executable proof.

One-frame occurrence placement checks pass at 30 and 30000/1001 fps (33 integer milliseconds, within 0.5 ms of the ideal grid), `run2-one-frame.log`. Direct `parseShotComposition` rejects a 33.5 ms App-fixture occurrence, `run2-composition.log`; that fixture is not an Agent-produced composition. The saved refresh parser mutations reject missing `assetId` and missing `schema_version`; exact diagnostics are in `run2-artifacts.log`. Internal network denial and scratch missing-checkout, missing-node_modules and missing-parser preflights passed (`run2-isolation-hardened.log`).

## Row 3 projection interface

The following runs in the App checkout for a seed containing saved `config`, `registry`, and `bundle` from one actual revision; SHAs identify the actual sources and the edited clip/start are required assertions:

```sh
TSX_TSCONFIG_PATH="$PWD/tsconfig.json" ./node_modules/.bin/tsx ../astrid-agent/tests/editing_conformance/app_open/project-snapshot.mts SEED.json before-update AGENT_SHA APP_SHA EDITED_CLIP_ID EDITED_START_SECONDS > before-update.json
# Repeat with after-rollback and after-re-update and their own actual seeds and SHAs.
python3 ../astrid-agent/tests/editing_conformance/app_open/diff-projections.py before-update.json after-rollback.json after-re-update.json > diff.json
```

The helper README specifies selected fields, canonical source bundle hash, exclusions and exit status. Synthetic interface equality and injected path-change checks passed (`run2-projection-guard.log`); no real journey snapshot has been generated. App source comparison `git diff cc1d48f016fde55ad6b0609c619d8a4bcec56823 c8ad1d7af2d84d6c8b914317260f45638690fec1 -- src/tools/video-editor/data/typed src/tools/video-editor/types src/tools/video-editor/lib/timeline-data.ts` is empty. No R15 incompatibility is inferred; `excluded_fields` lists volatile provider fields and reasons.

## Not verified

All operations passing App parser and loader on saved outputs; remaining offline route variants and accurate full SDK writer sweep; Runtime acquisition/publication and transcript service operations; Runtime admission of the fixture; composition derived from a real Agent-authored saved composition; real installed App opening; installed update, rollback and re-update; row 3's snapshot adapter; frozen candidate tuple and Release 15 installed behavior. The new-file suite is red; the product track-mirror finding prevents its required detached-save witness, and the restructure adapter and SDK gaps remain open.

Native saved App-loader evidence beyond the three-media fixture: `run2-native-app-golden-final.log`, `run2-native-app-delete.log`, `run2-native-app-bundles.log`, and `run2-native-move-track-app-media.log`; these do not cover every affected child or satisfy the three-media-per-operation requirement. The known-good and mutated refresh witnesses are preserved under `run2-mutation-witnesses/`; detailed actual and expected golden JSON is in `run2-golden-failures/`.

The loader dependency `clipDisplayNames.ts` differs between the inspected App heads only by an export/name change for its existing registry-name helper; derived `meta.displayName` is not selected. The source comparison above is scoped to named files and does not establish equivalence of every transitive loader dependency.

As of this candidate, the three-media parameterized case enumerates 35 of 36 native operation names; `timeline.restructure` has its separate failing saved-child attempt. Numerous verified catalog/producer/history inputs in these cases are synthetic and cannot prove Runtime authorization. The artifact-retaining run at this head returned 105 passed and 5 failed (`run2-proof.log`, `run2-proof-artifacts/`).

The transcript refresh cases now exercise the actual CLI parser and handler for `--use-source`, `--use-document`, and default status (`run2-cli-refresh.log`); the transcript store remains a local seeded input.

The historical SDK sweep recorded 47 entrypoints: 7 then called covered, 4 pure-only, 22 Runtime-required, 2 no-bundle, and 12 open because no independent execution/App-open evidence was collected; see the current inventory for revised classifications. The 12 are missing evidence, not additional failing test results. This is an inventory of discovered entrypoints, not proof that every SDK alias or flag has been exercised.
