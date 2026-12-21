# Plan 90 RS1.5r: RS1.5 contract drift at the Release 18 base

**Task:** RS1.5r in Plan 90 `tasks.md`, dependable lane. **Author:** dependable-90-RS1.5r-1; every row rechecked and corrected by the retry holder dependable-90-RS1.5r-2. **Date:** 13 December 2026.
**Disposition:** paper evidence only. No issuer or receiver implementation, no test or fixture edit, no forward merge. RS1.5 keeps its own criteria, and the accepted contract text is not amended here.

## 1. What was compared

| Role | Repository and exact commit |
| --- | --- |
| Accepted RS1.5 paper contract | astrid-dev [`65b5deba5c62012b39370016ffe5ac12f507757e`][k-commit]: [contract][k], [original fixture][f1], [custody fixture][f2] |
| Current Agent | astrid-agent `release/18/main` [`104514d22d08c4533f7c78c0736168b990ec87d8`][a-commit] |
| Current Runtime | astrid-runtime `release/18/main` [`889a4159bb84699a6be51a7e886291446d3bb938`][r-commit] |
| Producer, installer and entry publisher that Agent runs | VibeComfy [`9d176376d809e08d4208d1521c205dc69696c92f`][v-commit], the revision [`scripts/vibecomfy_pin.py`][a-pin] prints at the Agent commit. It is not one of the two named commits, so every VibeComfy row says "at the pin". |
| Task base | astrid-agent `release/17/plan-90` `34bd6b46b28d7da109c34136bbf8c2cc7bea9db2` (pins the same VibeComfy revision) |

The contract cited source at: astrid-dev `43db640e` (§1, the task base), Agent `cf0708b1` (§1, §8.1), Agent `14e6eee0` (§11.2), Agent `6ee4b916` (§9, the RS1.4 consumer draft), Agent `2218b3da` (§11.1, the stopped WS-3 draft), VibeComfy `5e9a9177` (§1, §3.1, §7, §8.1), VibeComfy `55c39482` (§1, the then Agent pin), VibeComfy `eb08a3fa` (§11.1), VibeComfy `1ccf4258` (§9) and Runtime `b1ba26e8` (§11.6, §11.9). The custody fixture names astrid-dev `13a107b9` as its predecessor.

### 1.1 Refresh facts

- **No forward merge is needed.** Agent `task/90/RS1.5` `e3fa5ed7` and `release/17/plan-90` `34bd6b46` are both ancestors of Agent `104514d2` (`git merge-base --is-ancestor`). `origin` has no `release/18/plan-90` yet.
- **The cited Agent seam modules are byte-identical.** At `104514d2` they have the same git blob as at the contract's cited commit: `asset_gaps.py`, `asset_alignment.py`, `managed_preparation.py` and `node_approvals.py` (as at `cf0708b1`), and `astrid/sdk/client.py` and `astrid/core/user_state.py` (as at `14e6eee0`). They are also identical at the task base. `cli.py` and `targets.py` differ, and `requirements.py` did not exist at `cf0708b1`.
- **What changed from the task base to `104514d2`.** Under `astrid/core/generation/`, only `cli.py`, `comfy_portable.py`, `engine_contracts.py`, `engine_runner.py`, `preflight.py`, `settings.py` and `targets.py` changed (Plan 94 portable install and restore, and engine custody). The seven focused test files, their helper modules (including the ones those import, §8) and data fixtures, and the VibeComfy pin did not change.
- **Lineage of the cited commits.**
  - Agent `cf0708b1`, `14e6eee0`, `6ee4b916` (the RS1.4 consumer draft) and `ed3f5a5c` (the Plan 32 F4 merge) are ancestors of `104514d2`. Agent `2218b3da` is not; it is only on `origin/task/90/ws3-apply`.
  - Runtime `b1ba26e8` (S35-4b) is not an ancestor of `889a4159`. It is on `release/17/plan-35` and `task/35/*`.
  - VibeComfy `5e9a9177`, `1ccf4258` and `55c39482` are ancestors of the pin, and so is `9f47b7e1` (the RS1.4 producer join; the contract does not cite it).
  - VibeComfy `eb08a3fa` is not an ancestor of the pin. It is only on `release/16/plan-90` and `proof/90-ws4-producer-20261202`, and neither VibeComfy `release/18/main` (`e096789c`) nor `main` (`62e8b4aa`) contains `_entry_selection_lock`.
- **Plan 32 F4 is not on the base.** Merge `e3fa5ed7` kept the release tree and deferred F4's seven paths. At `104514d2`, `astrid/core/generation/selected_model_actions.py`, `astrid/packs/vibecomfy/native_model_fetch.py`, `docs/plan32-f4-selected-action.md` and `tests/core/generation/test_selected_alignment.py` are absent. `asset_alignment.py` and `managed_preparation.py` are byte-identical to the F4 merge's first parent, and the packaged `comfyui_engine.py` has none of F4's `selected_fetch` changes (it differs only by an unrelated `execution_context` hook option).
- **The accepted files on astrid-dev main** ([`f49d0cf7`][dev-main]; the blobs are the same at the current main `c8229dd9`):
  - Both fixtures are byte-identical (blobs `542788e6` and `77aa587c`), but they moved from `evidence/fixtures/` to `evidence/` (added by `b986f7f6`).
  - The contract on main differs from `65b5deba` only by three rewritten fixture paths (the links at lines 22 and 300 and the `json.tool` command at line 292) and an appended §12 (`f6e324d1`). §12 points to the [current-head delta report][dev-delta], which mapped the contract against older heads (Agent `ed3f5a5c`, VibeComfy `ab250dfa`, Runtime `1c90c743`). Neither `ed3f5a5c`'s F4 paths nor `ab250dfa` is on this base, so this file does not reuse its line citations.
  - `65b5deba` itself is not an ancestor of astrid-dev main.
- **The plan's [RS1.5 contract evidence][dev-evidence] section** still holds against the files:
  - `65b5deba` only appends to `13a107b9`: no contract line is removed, and the original fixture keeps blob `542788e6`.
  - The custody fixture has 6 positive traces and 73 refusal cases, as the section says.
  - The [managed-only receiving report][dev-design] is unchanged paper on main.
  - The section says Plan 35 receives Runtime and restore alongside S35-4b. S35-4b (`b1ba26e8`) is still not in Runtime `889a4159` (drift item 3).
  - The open custody decisions in Plan 90 `inputs.md` (issuer enrollment, typed storage and restore hooks, security review) are still open. That status is text, not source, and this file only reports it.

### 1.2 Method and status words

For each clause, the current source is the code that the clause describes or depends on, read at the commits above. Functions and test bodies were compared by git blob identity and by Python AST source segment, between the cited commit and the current one. Line links point at the current commits, except where a link names an older commit. The source was inspected, not executed, apart from the focused proof in §9.

- **unchanged:** what the clause says about the source still holds, at the same path. For a proposed object that no code implements, "unchanged (absent)" means it is still absent and the clause still describes future work.
- **moved:** the same content or meaning, but at another path, symbol, lineage or document location.
- **drifted:** the clause's description no longer matches the Release 18 source. The note says whether the receiving author must account for it.
- **not verified:** cannot be decided from source at these commits (GitHub comments, owner rulings). This is stated, not guessed.

## 2. Drift found

1. **The entry-selection compare-and-swap is not on the Release 18 base.**
   - §11.1 records VibeComfy `eb08a3fa`'s compare-and-swap under a persistent per-entry lock.
   - At the pin, `import_as_entry` is byte-identical to `5e9a9177`: one `before_publish` hook, then an unconditional `os.replace` or `os.rename`. It has no expected selection and no entry lock ([entries.py:163–252][v-entries]; compare [eb08a3fa entries.py:176–232][old-cas]).
   - §7's original statement, "does not expose a compare-and-swap expected revision", is true again.
   - These parts rest on a seam the base does not have: §11.1, §11.7 (the entry-selection lock), §11.8 (the R-other row and "participating publishers"), §11.10, the custody fixture's `entry_guarantee`, Q02 and future witness 5.
   - The R-other preservation oracle has no current seam, and the §9 selection-serialization decision is open again.
2. **The Plan 32 F4 selected-write capability is not on the base.**
   - §11.1 and §11.10 cite "F4's landed selected-write capability".
   - F4 reached the Plan 90 branch at `ed3f5a5c`, but `e3fa5ed7` deferred its paths (§1.1).
   - No clause depended on F4 granting authority; they forbid treating it as authority, so the refusals hold. The statements that F4 "landed" no longer describe the base.
3. **The Runtime S35-4b revocation journal is not on the base.**
   - §11.6 cites `runtime_protocol/revocation_journal.py` at `b1ba26e8` ([candidate][old-rj]).
   - That file is absent at `889a4159`, and so is the "private revocation lock" that §11.7 warns about.
   - `grant_status` exists ([service.py:5173–5180][r-status]) without the candidate's `_require_current_grant_journal` call ([b1ba26e8 service.py:5308–5316][old-status]).
   - §11.9's conclusion still holds: the read takes the store mutex, returns a state and generation, and supplies no lease, reservation or write fence.
4. **The VibeComfy pin moved** from `55c39482` (§1) to `9d176376`. `55c39482` is an ancestor of the new pin.
5. **The WS-9 consumer and the RS1.4 producer landed (moved).** The consumer is Agent [requirements.py][a-req-all], and the producer is VibeComfy [`public_plan`][v-public] at the pin. Both use the names that §8.1 lists.
6. **The fixtures' location moved; their bytes did not.**
   - The custody fixture's `predecessor.contract` value is `../rs1-5-action-record-contract.md`. From the main location it resolves to `plans/90-workflow-setup-exact-plan/rs1-5-action-record-contract.md`, which does not exist on main.
   - The contract's §10 `json.tool` command was rewritten on main to point to the new location.
7. **The installer sentinel wording is a known issue, already clarified.**
   - §8.1's installer row says "incomplete sentinel refuses unverified retry".
   - At the pin `_install_sentinel` is body-identical to `5e9a9177`, and it recovers dead, stale, corrupt and legacy sentinels ([_install.py:1747–1809][v-sentinel]). `restore_pack` calls it before it tests for an incomplete install ([779–847][v-restore]).
   - astrid-dev main's appended §12 already says the row must not be read as an installer guarantee. This is not new drift; it is listed so that the receiving author uses §12.
8. **Adjacent Release 18 source that the contract does not cite:**
   - `install-comfyui --apply/--restore` ([cli.py:400–408][a-cli-portable], [comfy_portable.py:834–861][a-portable])
   - a target-selection snapshot compare-and-swap ([targets.py:391–445][a-targets])
   - a placement expectation guard ([settings.py:395–436][a-settings])
   - the Windows portable install offer ([preflight.py:677–752][a-preflight])
   - `InstallReceipt.managed_offer_sha256` ([engine_contracts.py:898–923][a-receipt])

   Together they add another person-consented writer of the selected target and placement, and an optional install-receipt field. No clause changes, because §3.2 and §4.2 already refuse when the selected target, placement or receipt identity changes.

   The preview's fail-closed text still says "Release 17" ([requirements.py:686][a-req-r17]).

Every other row below is unchanged, moved without drift, or not verified, as its status says.

## 3. Contract clauses (§1–§7, §9–§11)

| Clause | Current source | Status | Note |
| --- | --- | --- | --- |
| [Header and disposition][k0] | `requirements` is still a read-only preview ([cli.py:382–390][a-cli-req]) | unchanged | It is still a contract draft, not an implemented apply API. |
| [§1 authority paragraph][k1a] | GitHub comments; Plan 90 `tasks.md` and the reconciliation's sections 3 and 6 (blob `939a3b4b`, the same on main) | not verified (comments) | — |
| [§1 source table][k1t] | §1 above | moved | The Agent seams are identical. The VibeComfy pin moved. The WS-9 and RS1.4 drafts landed. The WS-3 reservation `2218b3da` is still off the base. |
| [§1 pin sentence][k1p] | [vibecomfy_pin.py][a-pin] prints `9d176376` | drifted | It was `55c39482`. |
| [§1 normative and symbolic fixture][k1n] | no code | unchanged | The fixture link on main points to the moved path. |
| [§2 lead-in: P56 decisions and P90 D-SYN-3][k2] | D-SYN-3 is unchanged in Plan 90 `inputs.md`. The preview binds source and target ([_public_plan:195–243][a-req-public], [selected_target:165–192][a-req-target]). Runtime's grant ledger exists ([grant_status:5173–5180][r-status]). | unchanged | Apply, and with it binding of writes and current grant, is absent. |
| [§2 D1][k2d1] | Producer gap `human_environment_change` ([_plan.py:418][v-d1]). Agent protected-change wording ([requirements.py:647–686][a-req-protected]). | unchanged | The Agent wording is new since `cf0708b1` (P90 R1.1) and is consistent with D1. Resume revalidation is absent, along with apply. |
| [§2 D6][k2d6] | `restore_pack` never discovers or runs install.py ([_install.py:779–847][v-restore]). Recipe handling is in `_node_requirement` ([_plan.py:325–432][v-node-req]). | unchanged | After `1ccf4258`, the producer blocks inspection evidence that disagrees with the effective recipe (gap `source_tree_unavailable`, [lines 346–352][v-node-mismatch]) and refuses requirements-file options inside a `pip_no_deps` entry ([_validate_recipe_packages:261–265][v-recipe-args], [_packages.py:129–130][v-arg-options]). This tightens D6. |
| [§2 D7][k2d7] | [authorize_nodes:210–258][a-appr-auth]; [code pattern:27][a-req-code]; [preview consent:256–285][a-req-consent] | unchanged | — |
| [§2 D8][k2d8] | [read and write sidecar:69–98][a-appr-rw]; [revision-local directory:101–169][a-appr-dir] | unchanged | — |
| [§2 D12][k2d12] | The protected-package anchors at the pin (§6) | unchanged | — |
| [§2 RS1.4 producer and transport][k2p] | [schemas and refusals:24–34][a-req-schemas]; [select_public_producer:59–67][a-req-producer]; [_public_plan:195–243][a-req-public]; [preview_envelope:246–253][a-req-envelope]; [build_preview:695–729][a-req-build]; producer [public_semantic and public_plan:150–202][v-public]; [plan_digest:30–39][v-digest] | moved (landed) | The same callable and options are used on the preview and the consent retry ([lines 704–712][a-req-options]). The counts order and the 0..2**53-1 range are checked at [lines 223–229][a-req-counts], and redactor changes are refused at [line 197][a-req-redact-plan] and [line 249][a-req-redact-envelope]. An apply refresh and a resume refresh are absent. The producer's `public_semantic` now lists `door_nodes(semantic)`, but its semantic hash is still over the original semantics. |
| [§2 public modes][k2m] | [resolve_source:41–56][a-req-source]; producer [refusals:39–48][v-refusals] | unchanged | ENTRY, Python and in-memory workflows are still refused. The producer text still names Release 17. |
| [§3 P0][k3p0] | [_public_plan:195–243][a-req-public] validates and transports without rewriting | unchanged (absent as a stored copy) | — |
| [§3 A0][k3a0] | none in Agent or Runtime | unchanged (absent) | — |
| [§3 J][k3j] | none in Agent or Runtime | unchanged (absent) | — |
| [§3 L and Pt][k3l] | [build_preview:695–729][a-req-build] recomputes on each call | unchanged | — |
| [§3 R][k3r] | [cli.py:688–698][a-cli-hook] writes only the P56 sidecar into the staged revision ([write:80–98][a-appr-write]) | unchanged | The lock, snapshot-reference and action-receipt members are absent. |
| [§3.1 v1 hash][k31] | [plan_digest:30–39][v-digest] (body identical to `5e9a9177`); Agent check [requirements.py:200–201][a-req-digest-check]; anchor [test_exact_node_tree…:205–224][vt-plan-1] | unchanged | — |
| [§3.2 admission bindings][k32] | The producer binds the interpreter's resolved executable bytes and keeps the venv path ([_observe_target:451–479][v-observe-target], body identical to `5e9a9177`). Agent [selected_target:165–192][a-req-target]; attached `models_root` stays unknown ([159–161][a-req-attached]). | unchanged | The rule to refuse pending the producer–consumer join still applies to every fact that is left unknown. Agent has no grant consumer, so grant capture is absent. |
| [§3.3 journal and reconciliation shape][k33] | none on the base. WS-3 draft [load_progress:473–480][old-ws3] is still only on `task/90/ws3-apply`. Producer README fresh-digest rule: [README:296–300][v-readme]. | unchanged (absent) | The README rule is the same text as at `5e9a9177`. |
| [§4.1 steps 1–6][k41] | `requirements` is preview-only ([cli.py:382–390][a-cli-req], dispatch [833–835][a-cli-dispatch]); consent [authorize_nodes][a-appr-auth]; target [install_lock:120–124][a-align-lock]; staged entry [cli.py:688–698][a-cli-hook] | unchanged (no apply) | — |
| [§4.1 step 4 lock order][k41s4] | Target lock present; operation lock absent; entry-selection lock absent at the pin ([entries.py:163–252][v-entries]) | unchanged (absent) | See §11.7 for the drift. |
| [§4.1 race boundary][k41r] | Route-local recheck after compute ([apply_attached_model_download:789–851][a-gaps-apply]) | unchanged | — |
| [§4.2 resume][k42] | none. The nearest analogs are attached-model [verification:676–708][a-gaps-verify] and [apply:789–851][a-gaps-apply]. | unchanged (absent) | — |
| [§4.2 transition table][k42t] | none | unchanged (absent) | — |
| [§5 event content and persistence][k5e] | none | unchanged (absent) | — |
| [§5 action states][k5s] | Readiness envelope only ([preview_envelope:246–253][a-req-envelope]) | unchanged | — |
| [§5 failure windows][k5f] | Durable intent: absent. Private `.astrid-resume` partial and truthful stop: [598–673][a-gaps-fetch]. Failed pip: [sentinel helper:1747–1809][v-sentinel] (drift item 7). Corrupt completed file: [_verify_confirmed_present:676–708][a-gaps-verify] and align mismatch ([asset_alignment.py:763][a-align-mismatch]). | unchanged | — |
| [§5 restart gate][k5r] | `restarted: False` ([asset_gaps.py:789–851][a-gaps-apply], at [line 803][a-gaps-r803] and [line 848][a-gaps-r848]); align restart next action ([asset_alignment.py:804–805][a-align-restart]); [verify_readiness:126–132][a-align-ready] | unchanged | No barrier exists. |
| [§6 five-action witness][k6] | No implementation. No Agent writer can place A5 under a node pack: the align writer writes only below the selected `models_root` ([_fetch_model:288–306][a-align-fetch]), and the preview leaves a producer `target_path` model out of lock enrichment ([requirements.py:527–528][a-req-model]). F4's `target_path` refusal is not on the base. | unchanged (absent) | — |
| [§7 hook seam][k7h] | [import_as_entry:163–252][v-entries] (body identical to `5e9a9177`) | unchanged | — |
| [§7 staged members 1–4][k7m] | [cli.py:688–698][a-cli-hook] checks the actual staged nodes and writes the P56 sidecar. Workflow import calls [authorize_nodes][a-cli-auth] with the default `persist=False` ([210–211][a-appr-persist]). | unchanged | The lock, snapshot-reference and action-receipt members are absent. |
| [§7 no CAS; name a serialization seam][k7s] | [entries.py:163–252][v-entries] | unchanged | True again at the pin (drift item 1). |
| [§7 receipt cycle, failure and crash][k7c] | none | unchanged (absent) | — |
| [§7 atomicity limit][k7a] | — | unchanged | — |
| [§9 final RS1.4 pair][k9r] | Consumer [requirements.py][a-req-all]; producer [public_plan][v-public-plan]; `1ccf4258` and `6ee4b916` are in the current lineage; `test_requirements_preview.py` passes here (§9 below) | moved (landed) | The RS1 acceptance record is a GitHub comment: not verified. |
| [§9 pre-handoff RS1.4 recheck][k9pre] | The rechecked producer `1ccf4258` and consumer draft `6ee4b916` are ancestors of the pin and of `104514d2`. The consumer selects only the public callable ([select_public_producer:59–67][a-req-producer]) and uses it on both reads ([704–712][a-req-options]). | moved (landed) | The gate it sets (repeat the compatibility check before landing RS1.5 or WS-3) still applies to the receiving author. |
| [§9 custody, effect projection and grant rows][k9] | none; Runtime [grant_status][r-status]; `task/90/tr1-grants` is not in `104514d2` | unchanged (open) | — |
| [§9 selection serialization][k9sel] | No seam at the pin ([entries.py:163–252][v-entries]) | unchanged (open) | The `eb08a3fa` proposal recorded in §11.1 is not on the base. |
| [§9 F4 and restart witness][k9f4] | F4 is deferred (§1.1) | unchanged | — |
| [§9 closing limits][k9c] | no code | unchanged | This states limits on the contract's own decisions, and this refresh changes none of them. |
| [§10 validation commands][k10] | The command path is rewritten on main ([main contract:292][dev-k292]) | moved | — |
| [§11 preamble][k11p] | The custody fixture is symbolic | moved | Its link now points to the moved path on main. |
| [§11.1 public recheck 7324492747][k111] | A GitHub comment | not verified | The public binding code is covered by the §2 rows. |
| [§11.1 eb08a3fa CAS][k111] | [entries.py:163–252][v-entries] at the pin; [eb08a3fa:176–232][old-cas] | drifted | Drift item 1 |
| [§11.1 F4][k111] | absent at `104514d2` | drifted | Drift item 2 |
| [§11.1 stopped WS-3 draft][k111] | [load_progress:473–480][old-ws3], still only on `task/90/ws3-apply` | unchanged | — |
| [§11.1 grant path fail-closed][k111] | The preview is read-only and has no `--apply` ([cli.py:382–390][a-cli-req]); [requirements.py:686][a-req-r17] | unchanged | — |
| [§11.2 issuer][k112] | none | unchanged (absent) | — |
| [§11.2 operation home][k112] | none; Runtime generic app-state ([service.py:5034–5095][r-appstate]) | unchanged (absent) | — |
| [§11.2 client handshake][k112] | [_validate_handshake:204–246][a-client] (blob identical to `14e6eee0`) | unchanged | It checks session, realm, actor, exact scopes and capabilities. |
| [§11.2 user_state.Document][k112] | [user_state.py:109–188][a-state] (identical) | unchanged | Content and version only |
| [§11.2 Runtime app-state CAS and 16 KiB][k112] | [service.py:5034–5095][r-appstate]: `APP_STATE_MAX_BYTES` at [line 5035][r-max], enforced at [lines 5079–5080][r-size], version check at [lines 5086–5088][r-version] | unchanged | — |
| [§11.3 records and bindings][k113] | No `astrid.requirements-admission`, `-custody` or `-event` schema in Agent or Runtime | unchanged (absent) | — |
| [§11.4 limits][k114] | none | unchanged (absent) | — |
| [§11.5 lookup][k115] | none; `requirements` has no `--apply` | unchanged (absent) | — |
| [§11.6 events, transitions and rollback][k116] | none | unchanged (absent) | — |
| [§11.6 revocation-journal analogy][k116rj] | absent at `889a4159` ([candidate][old-rj]) | drifted | Drift item 3. The negative conclusion is unaffected. |
| [§11.7 lock order; align persists approval before its lock][k117] | `persist=True` at [line 712][a-align-persist], before `install_lock` at [line 729][a-align-locked] ([align:690–732][a-align-align]) | unchanged | The "already-locked selected writer" it names is not on the base (F4 deferred), so that seam is still future work. |
| [§11.7 hook outside the final selection lock][k117] | The pin has no selection lock: hook at [line 230][v-hook], `os.replace` at [line 241][v-swap] ([entries.py:163–252][v-entries]) | drifted | Drift item 1 |
| [§11.7 Runtime private revocation lock][k117] | absent | drifted (moot) | Drift item 3 |
| [§11.8 loss and crash table][k118] | none | unchanged (absent) | — |
| [§11.8 R-other row and participating publishers][k118r] | No CAS at the pin | drifted | Drift item 1 |
| [§11.9 grant linearization][k119] | [grant_status:5173–5180][r-status]; revocations [export and apply:5248–5308][r-revocations] | unchanged | Drift item 3 applies only to the cited candidate. |
| [§11.10 fixture preservation and validation][k1110p] | Both fixtures are byte-identical to `65b5deba` on main | moved | Drift item 6 |
| [§11.10 FixturePack and A5][k1110] | No source or ignore rule exists | unchanged | — |
| [§11.10 "newly landed entry-selection and F4 seams"][k1110r] | Both are absent from the base | drifted | Drift items 1 and 2 |

## 4. §8.1 seam rows

| Row ([§8.1][k81]) | Current source | Status |
| --- | --- | --- |
| VibeComfy requirements: `plan_digest`, `plan`, drafted `public_plan` | [plan_digest:30–39][v-digest] (identical); [plan:62–81][v-plan] now wraps [_produce_plan:84–258][v-produce]; [public_plan:163–202][v-public-plan] | moved (`plan` refactored; `public_plan` landed) |
| Agent WS-9 draft: `select_public_producer`, `resolve_source`, `selected_target`, `build_preview`, `main` | [59–67][a-req-producer], [41–56][a-req-source], [165–192][a-req-target], [695–729][a-req-build], [732–735][a-req-main] | moved (landed under the same names) |
| `asset_gaps.py`: `plan_attached_model_download`, `apply_attached_model_download`, `_verify_confirmed_present`, `_fetch_into_folder`, `_stopped` | [388–462][a-gaps-plan], [789–851][a-gaps-apply], [676–708][a-gaps-verify], [598–640][a-gaps-fetch-into], [643–673][a-gaps-stopped] | unchanged (blob identical) |
| `asset_alignment.py`: `selected_target`, `ManagedAssetTarget` methods, `_install_pack`, `align`, `_align_selected` | [309–348][a-align-selected], [45–132][a-align-target], [589–628][a-align-install], [690–732][a-align-align], [749–813][a-align-run] | unchanged (blob identical) |
| `managed_preparation.py`: `ManagedEnginePreparation._prepare` | [480–620][a-prep] | unchanged (blob identical) |
| `node_approvals.py`: `authorize_nodes`, `entry_approval_directory`, `read_entry_approvals`, `write_entry_approvals`, `_consent_retry` | [210–258][a-appr-auth], [101–169][a-appr-dir], [69–98][a-appr-rw], [172–207][a-appr-retry] | unchanged (blob identical) |
| VibeComfy installer: `validate_restore_approvals`, `restore_pack`, `install_required_packs`, `_install_pack_via_clone`, `_run_pip_step`, `_finalize_install` | at the pin: [730–753][v-validate], [779–847][v-restore], [961–998][v-required], [611–706][v-clone], [1572–1599][v-pip], [1680–1744][v-final] | unchanged (bodies identical; lines shifted by 2). The sentinel wording is drift item 7. |
| VibeComfy `entries.py` and Agent `cli.py` nested `approve_staged_entry` | [import_as_entry:163–252][v-entries]; [cli.py:688–698][a-cli-hook] | unchanged (body identical; Agent lines moved from 601–608) |
| [F4 paragraph][k81f4] | F4 is deferred off the base. Grant authority stays with P35/TR-1 (Runtime [grant_status][r-status]). `requirements` has no apply route, local or remote ([cli.py:382–390][a-cli-req]), and a search of Agent `astrid/` found no unknown-hash first-use receipt (WS-12). | unchanged: the "before F4" path applies |

## 5. §8.2 proposed tests

All ten proposed names in [§8.2][k82] and fixture `proposed_tests` are absent, and `tests/core/generation/test_requirements_apply.py` does not exist at `104514d2`. Status: **unchanged (proposed)**.

## 6. §8.3 preservation anchors

All 51 anchors in [§8.3][k83] exist. Every Agent anchor file is byte-identical to `cf0708b1`. Every VibeComfy anchor body at the pin is identical to `5e9a9177`, although `tests/test_requirements_plan.py` changed elsewhere. Line ranges include each test's `parametrize` decorator. Status: **unchanged** for all 51.

| File | Anchors (current lines) |
| --- | --- |
| Agent `test_attached_model_download.py` | [failed_file:553–564][at-d1], [same_digest:567–591][at-d2], [truncated:594–628][at-d3], [changed_url:631–662][at-d4], [listed_mismatch:704–730][at-d5], [missing_confirmed:733–747][at-d6], [reapplied:750–770][at-d7], [never_restarted:250–256][at-d8], [symlinked:773–793][at-d9] |
| Agent `test_code_consent.py` | [bare_or_stale:45–60][at-c1], [retry_pins:63–69][at-c2], [dry_run:110–121][at-c3], [source_authored:124–137][at-c4], [target_lock:140–154][at-c5] |
| Agent `test_node_approval_contract.py` | [record_shape:14–30][at-n1], [changed_identity:33–53][at-n2], [bare_or_malformed:56–60][at-n3], [sidecar_round_trip:75–96][at-n4] |
| Agent `test_generate_align.py` | [consent_first:185–190][at-g1], [reprobes:198–206][at-g2], [corrupt:229–236][at-g3], [integrity_gate:554–560][at-g4], [engine_lock:563–580][at-g5], [managed_admission:583–592][at-g6] |
| Agent `test_download_compute_gate.py` | [compute_first:93–97][at-k1], [failed_or_unknown:100–113][at-k2], [wrong_evidence:116–124][at-k3], [legacy_bypass:127–146][at-k4] |
| Agent `test_entry_publication_transaction.py` | [retained_ref:51–72][at-e1], [approval_write_failure:75–97][at-e2], [exact_revision:100–134][at-e3], [v2_damage:168–218][at-e4], [stale_selected:221–232][at-e5] |
| VibeComfy `tests/test_requirements_plan.py` | [p56_shape:205–224][vt-plan-1], [roundtrip:663–678][vt-plan-2], [target_binding:90–105][vt-plan-3], [node_binding:227–257][vt-plan-4], [recipe_order:681–693][vt-plan-5] |
| VibeComfy `tests/test_entry_publication_transaction.py` | [refused_stage:15–40][vt-e1], [attachments:43–73][vt-e2], [versioned_anchor:76–106][vt-e3] |
| VibeComfy `tests/test_node_restore_approval.py` | [unapproved_code:27–55][vt-r1], [checkout_substitute:71–89][vt-r2], [batch_stops:124–131][vt-r3], [force_dirty:196–221][vt-r4] |
| VibeComfy `tests/test_node_recipe_install.py` | [recipe_order:61–83][vt-i1], [protected_change:124–138][vt-i2], [pip_failure:141–152][vt-i3], [head_recheck:193–199][vt-i4], [protected_version:202–209][vt-i5], [install_script:212–219][vt-i6] |

The route-specific symlink note at the end of §8.3 is unchanged ([symlinked:773–793][at-d9]).

## 7. Fixture families

Both fixtures are byte-identical on astrid-dev main, at their moved paths (drift item 6). Each row below names the current source that the family pins to.

### 7.1 Original fixture `rs1-5-contract-cases.json`

| Family | Current source | Status |
| --- | --- | --- |
| [symbols and invariants][f1-inv] | [plan_digest:30–39][v-digest]; [_public_plan:195–243][a-req-public]; [resolve_source:41–56][a-req-source] (JSON FILE only); no journal exists | unchanged |
| [actions A1–A5 and execution_order][f1-actions] | A1–A3 writers: [apply_attached_model_download:789–851][a-gaps-apply] and [_align_selected:749–813][a-align-run]. A4: [_install_pack:589–628][a-align-install] then [restore_pack][v-restore]. A5 (`custom_nodes/FixturePack/models/adapter.bin`): no writer ([_fetch_model:288–306][a-align-fetch] writes only below `models_root`; [requirements.py:527–528][a-req-model]). | unchanged (A5 symbolic) |
| [partial][f1-partial] | Analog [_stopped:643–673][a-gaps-stopped]; anchor [failed_file][at-d1] | unchanged (no five-action partial) |
| [resume][f1-resume] | Analogs [same_digest][at-d2] and [_verify_confirmed_present][a-gaps-verify]. Of the six publication members, only the P56 sidecar exists ([cli.py:688–698][a-cli-hook]). | unchanged (absent) |
| [restart][f1-restart] | [restarted False][a-gaps-apply]; [align restart next action:804–805][a-align-restart]; [verify_readiness][a-align-ready] | unchanged (no barrier) |
| [binding_refusals (26)][f1-bind] | Source members ([requirements.py:203–210][a-req-members], [_bound_source:346–352][a-req-bound]); target and recipe ([selected_target][a-req-target], [_observe_target][v-observe-target]); target recheck on retry ([708–712][a-req-retry]). Grant rows have no Agent consumer. | unchanged |
| [journal_refusals (12)][f1-journal] | no journal store | unchanged (absent) |
| [failed_pip_control][f1-pip] | [sentinel helper:1747–1809][v-sentinel], plus the clarification in astrid-dev main §12 | unchanged (drift item 7 applies) |
| [receipt_failures (6)][f1-receipts] | Staged validation and P56 write failure ([cli.py:688–698][a-cli-hook]; anchors [retained_ref][at-e1], [approval_write_failure][at-e2]); final swap [entries.py:163–252][v-entries]. The lock and action-receipt points are absent. | unchanged |
| [selection_race][f1-race] | No expected-selection comparison at the pin ([entries.py:163–252][v-entries]) | drifted (no seam enforces "preserve R-other"; drift item 1) |
| [crash_windows (4)][f1-crash] | none | unchanged (absent) |
| [proposed_test_module and proposed_tests][f1-tests] | absent | unchanged (proposed) |
| [journal_prefix (7 events)][f1-prefix] | none | unchanged (absent) |

### 7.2 Custody fixture `rs1-5-custody-loss-cases.json`

| Family | Current source | Status |
| --- | --- | --- |
| [predecessor][f2-pred] | The relative contract path dangles at the main location | moved (drift item 6) |
| [authority_sources][f2-auth] | GitHub comments | not verified |
| [evidence_limits][f2-limits] | No issuer, home, anti-rollback proof or grant linearization in Agent or Runtime; the FixturePack fields are still null | unchanged, except `entry_guarantee`, which is drifted (no participating-publisher compare-and-swap at the pin) |
| [symbols][f2-symbols] | symbolic | unchanged |
| [profile: schemas, fields, limits, framing][f2-profile] | No such schema or store in Agent or Runtime. Runtime app-state is capped at 16 KiB ([service.py:5034–5095][r-appstate]). | unchanged (absent) |
| [preservation][f2-pres] | Original counts 26/12/6/4/7 match the original fixture | unchanged |
| [common_refusal_oracle][f2-oracle], [base_state][f2-base] | paper | unchanged |
| [positive_paper_traces P01–P06][f2-traces] | none; each trace requires custody that does not exist | unchanged (absent) |
| [refusal_cases I01–I08][f2-i] | [handshake][a-client]; [app-state][r-appstate] (I08) | unchanged |
| [H01–H10][f2-h] | [plan_digest][v-digest] | unchanged |
| [L01–L09][f2-l], [J01–J08][f2-j], [F01–F12][f2-f] | none | unchanged (absent) |
| [R01–R08][f2-r] | none; the revocation-journal analogy is absent | unchanged (absent) |
| [C01–C10][f2-c] | none. C10's "stage or CAS token" names a seam that is not at the pin. | unchanged (the refusal holds) |
| [G01–G08][f2-g] | [grant_status:5173–5180][r-status]. G08 names F4 and entry compare-and-swap, which are not on the base. | unchanged (the refusal holds) |
| [boundary_cases B01–B22][f2-b] | none | unchanged (absent) |
| [required_future_product_witnesses][f2-w] | Witness 2: the target lock exists ([install_lock][a-align-lock]). Witness 5 assumes participating-publisher compare-and-swap. Witness 6 (A5): no pin. | unchanged, except witness 5, which is drifted |
| [qualification_limits Q01–Q03][f2-q] | Q02 assumes participating-publisher compare-and-swap visibility | Q01 and Q03 unchanged; Q02 drifted |

## 8. Fixtures the focused tests pin to

These are unchanged from the task base to `104514d2`.

- **VibeComfy.** All seven test files use VibeComfy `9d176376`, selected by [`scripts/vibecomfy_pin.py`][a-pin].
- **Agent data fixture.** `test_requirements_preview.py` pins Agent `tests/core/generation/fixtures/sam.requirements-dry-run.expected.json` (blob `c25b064e`) and its digest constant ([test_requirements_preview.py:31–32][at-sam]).
- **VibeComfy data fixtures.** The same test reads VibeComfy `tests/fixtures/requirements/` from the pinned checkout: `public-fields.workflow.api.json`, `sam.workflow.api.json`, `sam.source-inspection.json`, `sam.ref.txt`, `local.workflow.api.json`, `local.model.json` and `local-model-only-payload.bin`.
  - All seven are byte-identical to `1ccf4258`.
- **Helper modules** are unchanged: `tests/core/generation/environment_states.py`, `test_gpu_compute_probe.py`, `test_computes_rung.py`, `test_generate_targets_desktop.py`, `backends/test_comfy_model_resolution.py` and `tests/conftest.py`, and the modules they import (`test_desktop_rungs.py`, `test_desktop_install.py`, `backends/test_comfy_target.py`, `test_engine_endpoint_transport.py`, `tests/test_ladder_skill_wiring.py`, `tests/packs/test_vibecomfy_local.py` and the `tests/fixtures/comfyui_desktop/` package).
- **Packaged data.** Packaged catalog, recipe and model-lock data under `astrid/core/model_catalog`, `astrid/packs/vibecomfy` and `engine_recipe.py` is unchanged, except `astrid/packs/vibecomfy/portable.pin.json` (Plan 94), which none of the seven test files or their helper modules reference.

## 9. Focused proof in this workspace

The retry holder ran the card's command on all seven files in full, at the task head. The head is the unchanged `34bd6b46` tree plus this untracked document, so new failures equal zero by construction against `release/17/plan-90`. The run is on `34bd6b46`, not on `104514d2`. Nothing was edited.

- **As given, and with only the worktree on `PYTHONPATH`:** collection stops with 2 errors. `test_code_consent.py` and `test_entry_publication_transaction.py` raise `ModuleNotFoundError: vibecomfy`, because the provided venv does not install VibeComfy.
- **With the worktree and the pinned VibeComfy checkout (`9d176376`) on `PYTHONPATH`:** 214 collected, 211 passed and 3 failed (390 s).
  - Collected per file: `test_attached_model_download.py` 39, `test_code_consent.py` 21, `test_download_compute_gate.py` 18, `test_entry_publication_transaction.py` 25, `test_generate_align.py` 53, `test_node_approval_contract.py` 27 and `test_requirements_preview.py` 31.
  - The three failing ids, run again once on the same head, failed again:
    - `tests/core/generation/test_attached_model_download.py::test_a_certificate_failure_names_https_inspection_not_a_bug`
    - `tests/core/generation/test_download_compute_gate.py::test_r112_live_external_imports_refuse_before_link_or_fetch[False]`
    - `tests/core/generation/test_download_compute_gate.py::test_r112_live_external_imports_refuse_before_link_or_fetch[True]`
- **The causes are environmental.**
  - The certificate test fails because the sandbox sets proxy CA variables (`SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `PIP_CERT`, `NODE_EXTRA_CA_CERTS`). The error text then names the configured store instead of HTTPS inspection. With those variables unset, the test passes.
  - The two `r112` cases fail because the fixture builds a `system_site_packages` venv from the base interpreter and starts it with `-I` and no `PYTHON*` variables. `astrid` is installed only in the outer venv here, so the child raises `ModuleNotFoundError: No module named 'astrid'`. This was not rerun in an environment where the base interpreter has `astrid`.
- **Passed in full:** `test_code_consent.py`, `test_entry_publication_transaction.py`, `test_generate_align.py`, `test_node_approval_contract.py` and `test_requirements_preview.py`. In the other two files, every test except the three ids above passed.

## 10. Not verified here

The following were not verified:
- GitHub comments the contract cites as authority: the dispatch, the recheck 7324492747, the Lead's rulings and the seam posts.
- Hosted CI.
- Behavior beyond source inspection for the rows above.
- VibeComfy at any revision other than the Agent pin.

The contract's §12 on astrid-dev main is outside `65b5deba`. It is referenced only for drift item 7 and for its pointer to the delta report (§1.1).

Signed: **dependable-90-RS1.5r-1**; rechecked and corrected by **dependable-90-RS1.5r-2**

[k-commit]: https://github.com/banodoco/astrid-dev/commit/65b5deba5c62012b39370016ffe5ac12f507757e
[k]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md
[f1]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-contract-cases.json
[f2]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json
[a-commit]: https://github.com/banodoco/astrid-agent/commit/104514d22d08c4533f7c78c0736168b990ec87d8
[r-commit]: https://github.com/banodoco/astrid-runtime/commit/889a4159bb84699a6be51a7e886291446d3bb938
[v-commit]: https://github.com/banodoco/VibeComfy/commit/9d176376d809e08d4208d1521c205dc69696c92f
[dev-main]: https://github.com/banodoco/astrid-dev/tree/f49d0cf77a7968df6ba9ac620732cb7472643aa9/plans/90-workflow-setup-exact-plan/evidence
[dev-k292]: https://github.com/banodoco/astrid-dev/blob/f49d0cf77a7968df6ba9ac620732cb7472643aa9/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L292
[dev-delta]: https://github.com/banodoco/astrid-dev/blob/f49d0cf77a7968df6ba9ac620732cb7472643aa9/plans/90-workflow-setup-exact-plan/evidence/rs1-5-current-head-delta.md
[dev-design]: https://github.com/banodoco/astrid-dev/blob/f49d0cf77a7968df6ba9ac620732cb7472643aa9/plans/90-workflow-setup-exact-plan/evidence/rs1-5-custody-receiving-design.md
[dev-evidence]: https://github.com/banodoco/astrid-dev/blob/c8229dd9a5eb862e627f7ab192ab7c1225f9d3d8/plans/90-workflow-setup-exact-plan/tasks.md#rs15-contract-evidence
[k0]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L1-L5
[k1a]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L9
[k2]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L26
[k1t]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L11-L18
[k1p]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L20
[k1n]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L22
[k2d1]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L28
[k2d6]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L29
[k2d7]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L30
[k2d8]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L31
[k2d12]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L32
[k2p]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L34
[k2m]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L36
[k3p0]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L42
[k3a0]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L43
[k3j]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L44
[k3l]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L45
[k3r]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L46
[k31]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L48-L61
[k32]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L63-L75
[k33]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L77-L108
[k41]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L112-L119
[k41s4]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L117
[k41r]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L121
[k42]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L123-L133
[k42t]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L135-L146
[k5e]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L150-L152
[k5s]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L154-L163
[k5f]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L165-L171
[k5r]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L173-L177
[k6]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L179-L195
[k7h]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L199
[k7m]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L201-L206
[k7s]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L208
[k7c]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L210-L214
[k7a]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L216
[k81]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L220-L233
[k81f4]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L235
[k82]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L237-L252
[k83]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L254-L271
[k9]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L278-L281
[k9sel]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L280
[k9f4]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L282
[k9r]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L277
[k9pre]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L286
[k9c]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L284
[k10]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L288-L296
[k11p]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L300
[k1110p]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L459-L465
[k111]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L302-L308
[k112]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L310-L318
[k113]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L320-L362
[k114]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L364-L384
[k115]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L386-L403
[k116]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L405-L420
[k116rj]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L422
[k117]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L424-L428
[k118]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L430-L444
[k118r]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L445-L447
[k119]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L449-L455
[k1110]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L461
[k1110r]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/rs1-5-action-record-contract.md#L463
[f1-inv]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-contract-cases.json#L5-L22
[f1-actions]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-contract-cases.json#L23-L106
[f1-partial]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-contract-cases.json#L107-L135
[f1-resume]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-contract-cases.json#L136-L184
[f1-restart]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-contract-cases.json#L185-L228
[f1-bind]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-contract-cases.json#L229-L256
[f1-journal]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-contract-cases.json#L257-L270
[f1-pip]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-contract-cases.json#L271-L282
[f1-receipts]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-contract-cases.json#L283-L290
[f1-race]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-contract-cases.json#L291-L298
[f1-crash]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-contract-cases.json#L299-L324
[f1-tests]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-contract-cases.json#L325-L337
[f1-prefix]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-contract-cases.json#L338-L465
[f2-pred]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L5-L11
[f2-auth]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L12-L17
[f2-limits]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L18-L29
[f2-symbols]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L30-L46
[f2-profile]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L47-L175
[f2-pres]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L176-L221
[f2-oracle]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L222-L236
[f2-base]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L237-L256
[f2-traces]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L257-L387
[f2-i]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L389-L436
[f2-h]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L437-L496
[f2-l]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L497-L550
[f2-j]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L551-L598
[f2-r]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L599-L647
[f2-c]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L648-L707
[f2-g]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L708-L755
[f2-f]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L756-L828
[f2-b]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L829-L984
[f2-w]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L985-L992
[f2-q]: https://github.com/banodoco/astrid-dev/blob/65b5deba5c62012b39370016ffe5ac12f507757e/plans/90-workflow-setup-exact-plan/evidence/fixtures/rs1-5-custody-loss-cases.json#L993-L1013
[a-pin]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/scripts/vibecomfy_pin.py
[a-req-all]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L1-L735
[a-req-schemas]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L24-L34
[a-req-code]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L27
[a-req-source]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L41-L56
[a-req-producer]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L59-L67
[a-req-attached]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L159-L161
[a-req-target]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L165-L192
[a-req-public]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L195-L243
[a-req-redact-plan]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L197
[a-req-digest-check]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L200-L201
[a-req-members]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L203-L210
[a-req-counts]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L223-L229
[a-req-redact-envelope]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L249
[a-req-envelope]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L246-L253
[a-req-consent]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L256-L285
[a-req-bound]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L346-L352
[a-req-model]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L527-L528
[a-req-protected]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L647-L686
[a-req-r17]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L686
[a-req-build]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L695-L729
[a-req-options]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L704-L712
[a-req-retry]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L708-L712
[a-req-main]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/requirements.py#L732-L735
[a-cli-req]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/cli.py#L382-L390
[a-cli-portable]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/cli.py#L400-L408
[a-cli-auth]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/cli.py#L669-L670
[a-cli-hook]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/cli.py#L688-L698
[a-cli-dispatch]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/cli.py#L833-L835
[a-gaps-plan]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_gaps.py#L388-L462
[a-gaps-fetch]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_gaps.py#L598-L673
[a-gaps-fetch-into]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_gaps.py#L598-L640
[a-gaps-stopped]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_gaps.py#L643-L673
[a-gaps-verify]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_gaps.py#L676-L708
[a-gaps-apply]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_gaps.py#L789-L851
[a-gaps-r803]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_gaps.py#L803
[a-gaps-r848]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_gaps.py#L848
[a-align-target]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_alignment.py#L45-L132
[a-align-lock]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_alignment.py#L120-L124
[a-align-ready]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_alignment.py#L126-L132
[a-align-fetch]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_alignment.py#L288-L306
[a-align-selected]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_alignment.py#L309-L348
[a-align-install]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_alignment.py#L589-L628
[a-align-align]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_alignment.py#L690-L732
[a-align-persist]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_alignment.py#L712
[a-align-locked]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_alignment.py#L729
[a-align-run]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_alignment.py#L749-L813
[a-align-mismatch]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_alignment.py#L763
[a-align-restart]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/asset_alignment.py#L804-L805
[a-prep]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/managed_preparation.py#L480-L620
[a-appr-rw]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/node_approvals.py#L69-L98
[a-appr-write]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/node_approvals.py#L80-L98
[a-appr-persist]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/node_approvals.py#L210-L211
[a-appr-dir]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/node_approvals.py#L101-L169
[a-appr-retry]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/node_approvals.py#L172-L207
[a-appr-auth]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/node_approvals.py#L210-L258
[a-client]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/sdk/client.py#L204-L246
[a-state]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/user_state.py#L109-L188
[a-targets]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/targets.py#L391-L445
[a-settings]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/settings.py#L395-L436
[a-preflight]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/preflight.py#L677-L752
[a-portable]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/comfy_portable.py#L834-L861
[a-receipt]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/astrid/core/generation/engine_contracts.py#L898-L923
[at-sam]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_requirements_preview.py#L31-L32
[at-d1]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_attached_model_download.py#L553-L564
[at-d2]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_attached_model_download.py#L567-L591
[at-d3]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_attached_model_download.py#L594-L628
[at-d4]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_attached_model_download.py#L631-L662
[at-d5]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_attached_model_download.py#L704-L730
[at-d6]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_attached_model_download.py#L733-L747
[at-d7]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_attached_model_download.py#L750-L770
[at-d8]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_attached_model_download.py#L250-L256
[at-d9]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_attached_model_download.py#L773-L793
[at-c1]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_code_consent.py#L45-L60
[at-c2]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_code_consent.py#L63-L69
[at-c3]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_code_consent.py#L110-L121
[at-c4]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_code_consent.py#L124-L137
[at-c5]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_code_consent.py#L140-L154
[at-n1]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_node_approval_contract.py#L14-L30
[at-n2]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_node_approval_contract.py#L33-L53
[at-n3]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_node_approval_contract.py#L56-L60
[at-n4]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_node_approval_contract.py#L75-L96
[at-g1]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_generate_align.py#L185-L190
[at-g2]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_generate_align.py#L198-L206
[at-g3]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_generate_align.py#L229-L236
[at-g4]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_generate_align.py#L554-L560
[at-g5]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_generate_align.py#L563-L580
[at-g6]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_generate_align.py#L583-L592
[at-k1]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_download_compute_gate.py#L93-L97
[at-k2]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_download_compute_gate.py#L100-L113
[at-k3]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_download_compute_gate.py#L116-L124
[at-k4]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_download_compute_gate.py#L127-L146
[at-e1]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_entry_publication_transaction.py#L51-L72
[at-e2]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_entry_publication_transaction.py#L75-L97
[at-e3]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_entry_publication_transaction.py#L100-L134
[at-e4]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_entry_publication_transaction.py#L168-L218
[at-e5]: https://github.com/banodoco/astrid-agent/blob/104514d22d08c4533f7c78c0736168b990ec87d8/tests/core/generation/test_entry_publication_transaction.py#L221-L232
[r-appstate]: https://github.com/banodoco/astrid-runtime/blob/889a4159bb84699a6be51a7e886291446d3bb938/runtime_protocol/service.py#L5034-L5095
[r-max]: https://github.com/banodoco/astrid-runtime/blob/889a4159bb84699a6be51a7e886291446d3bb938/runtime_protocol/service.py#L5035
[r-size]: https://github.com/banodoco/astrid-runtime/blob/889a4159bb84699a6be51a7e886291446d3bb938/runtime_protocol/service.py#L5079-L5080
[r-version]: https://github.com/banodoco/astrid-runtime/blob/889a4159bb84699a6be51a7e886291446d3bb938/runtime_protocol/service.py#L5086-L5088
[r-status]: https://github.com/banodoco/astrid-runtime/blob/889a4159bb84699a6be51a7e886291446d3bb938/runtime_protocol/service.py#L5173-L5180
[r-revocations]: https://github.com/banodoco/astrid-runtime/blob/889a4159bb84699a6be51a7e886291446d3bb938/runtime_protocol/service.py#L5248-L5308
[v-digest]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/requirements/_plan.py#L30-L39
[v-plan]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/requirements/_plan.py#L62-L81
[v-produce]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/requirements/_plan.py#L84-L258
[v-recipe-args]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/requirements/_plan.py#L261-L265
[v-node-req]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/requirements/_plan.py#L325-L432
[v-node-mismatch]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/requirements/_plan.py#L346-L352
[v-arg-options]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/requirements/_packages.py#L129-L130
[v-d1]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/requirements/_plan.py#L418
[v-observe-target]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/requirements/_plan.py#L451-L479
[v-refusals]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/requirements/_public.py#L39-L48
[v-public]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/requirements/_public.py#L150-L202
[v-public-plan]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/requirements/_public.py#L163-L202
[v-readme]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/requirements/README.md#L296-L300
[v-entries]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/entries.py#L163-L252
[v-hook]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/entries.py#L230
[v-swap]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/entries.py#L241
[v-clone]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/node_packs/_install.py#L611-L706
[v-validate]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/node_packs/_install.py#L730-L753
[v-restore]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/node_packs/_install.py#L779-L847
[v-required]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/node_packs/_install.py#L961-L998
[v-pip]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/node_packs/_install.py#L1572-L1599
[v-final]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/node_packs/_install.py#L1680-L1744
[v-sentinel]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/vibecomfy/node_packs/_install.py#L1747-L1809
[vt-plan-1]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_requirements_plan.py#L205-L224
[vt-plan-2]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_requirements_plan.py#L663-L678
[vt-plan-3]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_requirements_plan.py#L90-L105
[vt-plan-4]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_requirements_plan.py#L227-L257
[vt-plan-5]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_requirements_plan.py#L681-L693
[vt-e1]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_entry_publication_transaction.py#L15-L40
[vt-e2]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_entry_publication_transaction.py#L43-L73
[vt-e3]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_entry_publication_transaction.py#L76-L106
[vt-r1]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_node_restore_approval.py#L27-L55
[vt-r2]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_node_restore_approval.py#L71-L89
[vt-r3]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_node_restore_approval.py#L124-L131
[vt-r4]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_node_restore_approval.py#L196-L221
[vt-i1]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_node_recipe_install.py#L61-L83
[vt-i2]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_node_recipe_install.py#L124-L138
[vt-i3]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_node_recipe_install.py#L141-L152
[vt-i4]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_node_recipe_install.py#L193-L199
[vt-i5]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_node_recipe_install.py#L202-L209
[vt-i6]: https://github.com/banodoco/VibeComfy/blob/9d176376d809e08d4208d1521c205dc69696c92f/tests/test_node_recipe_install.py#L212-L219
[old-cas]: https://github.com/banodoco/VibeComfy/blob/eb08a3fa6be26530c7bf68888d6411daf6f3844f/vibecomfy/entries.py#L176-L232
[old-rj]: https://github.com/banodoco/astrid-runtime/blob/b1ba26e86ba284193dfd3461110aefc30192cfe3/runtime_protocol/revocation_journal.py
[old-status]: https://github.com/banodoco/astrid-runtime/blob/b1ba26e86ba284193dfd3461110aefc30192cfe3/runtime_protocol/service.py#L5308-L5316
[old-ws3]: https://github.com/banodoco/astrid-agent/blob/2218b3da6a4e14e3f9673cc9446ac03b1e67e15a/astrid/core/generation/requirements_apply.py#L473-L480
