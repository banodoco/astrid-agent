# R16-Q-10 follow-ups

## Track list

Both `track.create` and `track.set` reproduce the same `TimelineEditError: the parent holds two different track lists (tracks and config.tracks)` in detached `Checkout.save()` at Release 15 head `dc45d97c6bc2734cbfb9b2a25b43cb40ed5757e5`, R16 base `d3b94f28a0d0b2d7c8b87f17900b778e365b8dd9`, and R16 main `4e805b23c58adcbd5c619e9dac02a543e73afdfa`. This is an existing R15 defect, not an R16 regression in this witness. The exact same APIs work on R15; no adaptation was necessary. The minimal replay reads the previously saved, locally validated three-media fixture, executes each capture and command, then uses the same `Checkout(plan.bundle, path=...).save(quiet=True)` path as the failing cases. See `track-repro.py`, `run-track.sh`, and `track.log`. The fixture is `../run2-track-final-witness/test_native_three_media_saved_0/draft.json`; see `../run2-valid-fixture-assert.log` for local authoring validation. Create leaves top-level `[picture, sound]` while config adds `extra`; set adds `label: Qualified` only to config `picture`. No App loader is reached.

`blame.log` attributes the config collection selection to `cdf88d7ec8`, clip mirroring to `1755715fde` / `84db8bde88`, and the divergent-track rejection to `c1ad88316a`. The latter introduced the shown guard; these observations do not establish the first commit at which the complete end-to-end defect existed. `history.log` and `history-extra.log` preserve the history searches.

## Goldens

On unmodified product code at R16 main `4e805b23c58adcbd5c619e9dac02a543e73afdfa`, overlaying only the harness test file and helper, both selected comparisons fail (`golden.log`, `golden-diff.log`). The checked-in expectations are stale relative to that head. `tests/editing_conformance/fixtures/recipe_parent_media.json`: `after_bundle.parent.registry.assets` has two continuation assets each missing actual `duration: 2.5`. `tests/editing_conformance/fixtures/native_word_anchor.json`: `a.records[0].derived_writes` expects three entries; actual has four, with an additional first parent `config.clips` mirror. List index comparison in the detailed diff also reports displaced entries. These results do not establish whether each change is intended; review the engine and update goldens only after confirming the contract.

## Node

Official Node v20.19.4 linux-x64 archive SHA-256 `7a488a09e2fc02fbd1bc4ae084bea8a589314f741c182fc02c5f3f07c79a29d4` matched the downloaded official SHASUMS256.txt (`node-checksum.log`); extraction was in scratch. `tsx` reported Node v20.19.4 and that executable path. The harness uses an explicit absolute `ASTRID_APP_NODE`, checks `--version` before every test and rejects missing or mismatched versions; worker pytest passes the variable through its clean environment. Scoped preflight and network tests: five passed (`node-scoped-retry.log`); the first attempted selection named a nonexistent test and ran none (`node-scoped.log`). Full test-file run: 105 passed and 5 failed, exit 1 (`node20-full.log`), exactly the same five test IDs and counts as the earlier Node 22.23.5 run (`../run2-proof.log`). The full run was collected before the new standalone preflight test was appended; that new test passed separately in `node-scoped-retry.log` and through the clean wrapper in `wrapper.log`. `commands.sh` records the principal exact commands; individual shell scripts and full output files preserve replay and evidence. All tests were offline in `unshare -rn`.

## Ready-to-file issue

**Title:** Native parent track edits leave divergent track lists and prevent detached save

**Body:**

A detached timeline whose parent has equal, nonempty `tracks` and `config.tracks` can be edited by the native command engine, but the resulting bundle cannot be saved through `Checkout.save()`.

Reproduce with a valid detached three-media timeline containing parent tracks `picture` and `sound` in both places:

1. Load the saved checkout bundle. Capture and execute `capture_track_create(bundle, 'parent', {'id': 'extra', 'kind': 'visual'})`, or independently execute `capture_track_set(bundle, 'parent/track:picture', values={'label': 'Qualified'})`.
2. Construct `Checkout(plan.bundle, path=...)` and call `save(quiet=True)`.
3. Observe `TimelineEditError: the parent holds two different track lists (tracks and config.tracks)`.

For create, top-level tracks remain `[picture, sound]` while config includes `extra`. For set, only config's `picture` gains the label. Expected: the resulting bundle should retain consistent parent representations and save successfully, or the command should reject the input before returning a bundle. Reproduced for both commands at Release 15 `dc45d97c6bc2734cbfb9b2a25b43cb40ed5757e5`, R16 base `d3b94f28a0d0b2d7c8b87f17900b778e365b8dd9`, and R16 main `4e805b23c58adcbd5c619e9dac02a543e73afdfa`. The command state selects config tracks, recording mirrors clips, and detached lookup rejects differing nonempty track lists. This is an offline command-engine to detached-save witness; Runtime publication and installed App behavior were not tested.

The local harness branch now points to `0ff807afd5cc91d963682aad2ac2757825610368`; the commit was made in a detached scratch worktree, then the local branch ref was advanced without modifying the original checkout files. Consequently that original checkout appears out of sync with its new HEAD until deliberately refreshed. No push or GitHub write was made.

## Recommendation

File the track issue and fix the product's track representation and recording contract with regression coverage for both commands through detached save. Keep both harness cases red, without xfail; do not land this red harness branch. Review golden contract changes separately.

## Not verified

Runtime admission/publication, installed App behavior, a first introducing commit for the full defect, every writer and route, and whether the golden changes are semantically correct. No paid resources or pods were used.
