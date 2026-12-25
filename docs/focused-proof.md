# Focused proof on hosted Linux

Put exactly one trailer in the final trailer block of the head commit:

```text
Proof: <selector> [<selector> ...]
```

Use pytest node ids rooted at `tests/` (file, class, function, or parameter id). Simple selectors contain only letters, numbers, `_`, `-`, and `.` in path components; pytest node names use `::` and simple parameter IDs may use brackets. Commands, options and globbing are rejected; quotes are not interpreted and nothing passes through a shell. Each selector runs separately and must execute at least one test. Skipped-only results fail. Overlapping selectors may run a test more than once.

A selector line whose space-separated words are all simple selectors holds several of them. Any other line is one node id, whose final parameter id may hold any characters, including spaces, colons, parentheses and brackets; a trailer is one line, so it holds either simple selectors or one such node id. Give several such node ids in the dispatch `selectors` input, one per line. A selector may not start with `-` and its path must stay under `tests/`.

Push to `task/**`, or dispatch the workflow on a selected ref. The optional `ref` input accepts a full branch ref (`refs/heads/...`); the optional `selectors` input overrides the trailer, and without it the checked-out head must have the trailer. The optional `deselect` input takes node ids, one per line, that every selector's run passes to pytest as `--deselect`. The inputs reach pytest as separate arguments, never through a shell. The Actions web form takes one line per input, so dispatch multi-line values from the command line:

```bash
gh workflow run focused-proof.yml --ref task/example \
  -f selectors='tests/packs/h3_av/test_generation.py::test_unsupported_generation_requests_fail_at_admission[updates0-H3RequestError-request contains unsupported field(s): source]
tests/packs/h3_av/test_generation.py tests/packs/h3_av/test_native_v2_contract.py' \
  -f deselect='tests/packs/h3_av/test_generation.py::test_generation_assets_use_recipe_lock_revisions'
```

The run uploads JUnit XML per selector, including failures when a report is produced. Ordinary file selectors keep the default marker exclusions. An explicit ordinary node (`::`) clears those exclusions for that selector only. Explicit deselections still apply.

To run a pack's tests in the pinned CPU engine lane, add `focused-proof.json` in `tests/packs/<pack>/` with `{"engine_deps": ["test_example.py"]}`. List existing test files relative to that pack's test directory. Commands and paths outside the pack are invalid. Selecting a declared file or any node in it sets up the lane once and runs that selector with the lane's `engine_deps` marker. Other selectors in the same request keep their own routing.
