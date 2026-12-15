# Plan 90 WS-16 — shared plan and apply for the align and fetch-models commands

Dispatch: [7319199967](https://github.com/banodoco/astrid-dev/issues/2449#issuecomment-7319199967); F4 seam: [7319064814](https://github.com/banodoco/astrid-dev/issues/2449#issuecomment-7319064814). The CLI commands are wired through `requirements_alignment`; no command-line flag changes.

## Callers

- CLI `asset_alignment.align` validates consent, resolves target, takes its install lock and calls `_align_selected`; that function independently inspects, fetches and installs. Its approval persistence before the target lock is not an atomic WS-3 publication.
- Engine `comfyui_engine.align` uses `align/check/trust`; align independently calls nodes_restore, fetch, prepare_deps_sync and doctor. Check is read only, trust is explicitly unverified.
- `asset_gaps.apply_attached_model_download` uses the confirmed digest, capacity, compute and second-plan checks before _fetch_into_folder. Those checks and the existing typed refusals are kept.

## Shared boundary

F4 supplies an immutable canonical target descriptor (selected placement, root, interpreter, environment, applicable endpoint), and normalized desired rows/actions (exact source including revision/recipe/hash as applicable, destination, policy and observed verification status). The seam types carry opaque normalized identity; they do not normalize paths, infer a target, invent a source, decide a policy, or define the persisted JSON. The final interface must bind the full F4 data, including all additional action semantics and selected environment identity, without lossy projections.

The two CLI commands call the same `requirements_alignment` plan and apply: `fetch-models` through `fetch_models`, `align` through `cli_align`. Each command binds its existing read-only plan and write path with `CommandPlanApply`, so the seam owns the one read-then-apply order and the binding and digest checks while the command keeps its own report, flags, consent rule and typed refusals. `fetch-models` passes its confirmed `--apply DIGEST`; that is the producer's exact attached download plan digest, not a rehash of a projection. `align` has no digest flag: `--apply --consent user_env` remains the explicit consent and the approval, and the digest passed to the seam is `binding_digest` of the plan just read, so the shared apply re-reads and refuses a changed binding before any write. That bool-to-digest compatibility projection is the R17 mapping; it needs Lead confirmation with WS-9/WS-3. The engine entrypoint keeps its own F4 selected-action path.

Check does not call apply, even if an approval token is available. Trust remains unverified, does not call apply and grants nothing. Missing approval never becomes approval through a legacy bool, engine mode, or newly calculated digest; the align route keeps its explicit consent gate ahead of every target read. The provisional CLI/engine wrapper arguments are internal seam inputs, **not new command-line flags**. Existing CLI align bool and consent, engine modes and fetch digest flags, structured errors, exit codes, readiness projections, next steps and all P56 consent distinctions stay unchanged in the live code. Live error envelopes are retained by the existing callers; the draft refusal is private, not a new public error code.

## Evidence boundary

The dedicated tests exercise the three draft ingress adapters with one shared fake plan/apply authority, plus the two wired CLI commands with their existing plan and apply replaced by fakes. Fixture tokens are not real producer hashes. The fake journal demonstrates delegation and no independent writes, not actual idempotent staged publication. Existing test_generate_align, test_attached_model_download, test_native_alignment_projection, test_managed_preparation and test_download_compute_gate are untouched.

Claims left: exact F4 action descriptor and T8 producer interface agreement; final WS-9/WS-3 snapshot/digest/approval and error mapping; integration of the real engine entrypoint, same selected target/rows to identical canonical digest, actual per-model writer uniqueness by source inspection and spies, no duplicate install/download, check/trust and stale/conflict/failure parity; exact joined proof and orchestrator merge. No F4, WS-3, P56 consent, or installed-target proof claimed.
