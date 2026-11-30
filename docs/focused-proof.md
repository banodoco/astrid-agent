# Focused proof on hosted Linux

Put exactly one trailer in the final trailer block of the head commit:

```text
Proof: <selector> [<selector> ...]
```

Use space-separated pytest node ids rooted at `tests/` (file, class, function, or simple parameter id). Selectors contain only letters, numbers, `_`, `-`, and `.` in path components; pytest node names use `::` and simple parameter IDs may use brackets. Commands, options, globbing, quoting and shell syntax are rejected. Each selector runs separately and must execute at least one test. Skipped-only results fail. Overlapping selectors may run a test more than once.

Push to `task/**`, or dispatch the workflow on a selected ref. The optional `ref` input accepts a full branch ref (`refs/heads/...`); the optional `selectors` input overrides the trailer. Without it the checked-out head must have the trailer. The run uploads JUnit XML per selector, including failures when a report is produced. This workflow uses the repository's normal unit-test setup and default lane exclusions.
