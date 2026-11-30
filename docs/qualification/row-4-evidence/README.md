# Row 4 evidence

The claim is: **the listed operations' saved bytes open in the App's real parser and loader, each operation's plain no-op is rejected, and the #1849 (association without `assetId`) and #1776 (fractional occurrence time) classes are caught.** The [inventory](coverage.json) lists each operation, its exercise, state, reason, and pytest IDs. “Opens-in-App” applies to the listed offline fixture, with one writer no-op replay per operation. No-bundle operations have no immediate typed bundle to open or corresponding bundle no-op; the two red track operations cannot reach the save/open or no-op claim because detached save fails (#2284).

The save seam reads bytes from disk after each save or restore and sends each present envelope to the App's real `parseTimelineBundle` and `loadTimelineJsonFromProvider`. A missing `assetId` is tested against saved refresh data; fractional occurrence time is tested with the App's composition parser fixture. Both goldens and user-facing offline writer paths remain. Inputs are local and seeded; Runtime publication and installed-App journeys are outside this proof. Workflow `by-id.json` records pytest outcomes, not a separate record of writer execution or persistence. The workflow fails if any listed offline test has no completed outcome, or is skipped.

## claims left:

The full harness is preserved on `release/16/q-row4-matrix-and-walks` at `322437e4`. The following are follow-up work, not claims of this candidate:

- The 720-cell writer/provider mutation matrix beyond the plain writer no-op controls.
- The numeric/schema walks, including boolean, null and millisecond audits.
- Harness self-tests and their broader corruption controls.
- Per-operation field-level claims and their coverage claim checker.

Reviewers demonstrated accepted examples outside the retained claim:

- History snapshots can lack a shot schema version and be restored by an untested undo; removing `at` from only one parent clip list does not establish absence from both.
- History checks accepted null source bounds; occurrence millisecond checks permitted missing or null placement and duration fields.
- Add-media can lose or substitute audio registry data or leave a shot unplaced; parent edits and history can drop a shot.
- Sheet apply can omit `on`; trim and layer actions can have incorrect ends.
- Restructure can duplicate occurrence IDs, add an unplaced shot, or change source bounds.
- Checkout, refresh and snapshot checks can miss picture action rows.
- Init and default refresh can omit expected refresh work or perform an identical-byte save.
- Duplicate child track IDs can be accepted; App action row uniqueness is not checked.
- Shared placement's original child timing is not established.
