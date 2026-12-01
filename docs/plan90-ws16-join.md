# Plan 90 WS-16 — provisional compatibility adapter

Draft only. Dispatch: [7319199967](https://github.com/banodoco/astrid-dev/issues/2449#issuecomment-7319199967); F4 seam: [7319064814](https://github.com/banodoco/astrid-dev/issues/2449#issuecomment-7319064814). No production imports or flag changes.

## Existing callers at cf0708b1

- CLI `asset_alignment.align` validates consent, resolves target, takes its install lock and calls `_align_selected`; that function independently inspects, fetches and installs. Its current approval persistence before the target lock is not an atomic WS-3 publication.
- Engine `comfyui_engine.align` uses `align/check/trust`; align independently calls nodes_restore, fetch, prepare_deps_sync and doctor. Check is read only, trust is explicitly unverified.
- `asset_gaps.apply_attached_model_download` uses the confirmed digest, capacity, compute and second-plan checks before _fetch_into_folder. Do not lose those checks or existing typed refusals.

## Proposed boundary (not an agreed F4 schema)

F4 supplies an immutable canonical target descriptor (selected placement, root, interpreter, environment, applicable endpoint), and normalized desired rows/actions (exact source including revision/recipe/hash as applicable, destination, policy and observed verification status). The draft types carry opaque normalized identity; they do not normalize paths, infer a target, invent a source, decide a policy, or define the persisted JSON. The final interface must bind the full F4 data, including all additional action semantics and selected environment identity, without lossy projections.

The three caller adapters delegate read-only planning to the same WS-9/P90 producer and apply to the same WS-3 coordinator. The digest is the producer's exact digest, not a WS-16 digest or a rehash of a projection. Replan against the current selection and desired rows, refuse changed binding or stale digest, then pass the exact observed plan and unchanged consent to WS-3; WS-3 rechecks under the actual target lock, including current authorization, applicable compute/capacity, verified journal, restart and staged publication. F4 supplies the sole per-model verify/staged publication primitive; no second fetch loop, write cache, action journal or consent store here. Duplicate rows, completed actions and restart/resume belong to the shared plan/apply and verified journal, never to a compatibility-side deduplication cache.

Check does not call apply, even if an approval token is available. Trust remains unverified, does not call apply and grants nothing. Missing approval never becomes approval through a legacy bool, engine mode, or newly calculated digest. The provisional CLI/engine wrapper arguments are internal seam inputs, **not new command-line flags**. Existing CLI align bool and consent, engine modes and fetch digest flags, structured errors, exit codes, readiness projections, next steps and all P56 consent distinctions stay unchanged in the live code. Exact compatibility mapping from existing user interaction to a reviewed/approved snapshot, including legacy fetch digest and align bool, needs agreement with WS-9/WS-3; never silently equate digests, invent consent, or change user-facing behavior to make this fixture pass. Live error envelopes are retained by the existing callers; the draft refusal is private, not a new public error code.

## Evidence boundary

The dedicated tests exercise three draft ingress adapters with one shared fake plan/apply authority, not the live CLI entrypoint or engine. Fixture tokens are not real producer hashes. The fake journal demonstrates delegation and no independent writes, not actual idempotent staged publication. Existing test_generate_align, test_attached_model_download, test_native_alignment_projection, test_managed_preparation and test_download_compute_gate are untouched.

Claims left: exact F4 action descriptor and T8 producer interface agreement; final WS-9/WS-3 snapshot/digest/approval and error mapping; integration of real CLI, engine and fetch entrypoints, including legacy flags, same selected target/rows to identical canonical digest, actual per-model writer uniqueness by source inspection and spies, no duplicate install/download, check/trust and stale/conflict/failure parity; exact joined proof and orchestrator merge. No F4, WS-3, P56 consent, or installed-target proof claimed.
