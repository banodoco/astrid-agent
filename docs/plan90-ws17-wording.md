# Plan 90 WS-17 — proposed warning and refusal copy

**Draft only.** Author: r16-p90-ws17-author. Agent base `cf0708b161dd8e7bf2e4a65c7c1490a9404e5b04`; VibeComfy producer inspection at `5e9a9177e811f6cd7b0dc26e0655c15de8b1dda5`. [Dispatch](https://github.com/banodoco/astrid-dev/issues/2449#issuecomment-7319060677) · [parallel ruling](https://github.com/banodoco/astrid-dev/issues/2449#issuecomment-7318833372) · [reconciliation §3](https://github.com/banodoco/astrid-dev/blob/main/plans/90-workflow-setup-exact-plan/evidence/r16-90-0-reconciliation.md#3-current-seams-and-proposed-contracts). No live requirements renderer or apply code is changed here. WS-9 owns preview/transport; WS-3 owns apply. Use their final structured facts, not matching arbitrary error strings.

## Before → proposed after

The “before” column is source inspection, not a capture of the yet-unimplemented requirements command. Bracketed values below are placeholders for verified, public structured facts, not literal output, raw remote stderr or secrets. Example values use a fictitious pack/target. Do not invent missing facts.

| Case | Before (at inspected bases) | Proposed visible words and next step |
| --- | --- | --- |
| Unreviewed pack | Agent `asset_alignment.py:738`: “has no matching shipped pin or local code approval”; producer `_plan.py:306–310`: approval state `needs_approval`, gap `node_code_unapproved`, `who=human`. | **This node pack is not covered by a matching reviewed pin or saved approval.** [repository] at [full commit], recipe [hash], target [kind and selected identity, or not selected]. Review the source and dependency list below. Ask the person whether they want to allow this exact code on that target. Preview does not install or approve it. |
| Needs approval | Agent `node_approvals.py:238–252`: “Node code requires approval of the displayed source, recipe and target.” Existing human instruction warns about files, credentials, network, install-time resolution and install.py. | **Approval is required before this code can run.** On [target], installing packages and loading this third-party code can execute code with the target process's access to files, credentials and network. Review the exact source, commit, recipe and destination below; dependencies of declared packages may be resolved at install time. If you accept those risks, give the displayed approval for this exact plan and code. Otherwise stop or choose a different source. No approval was inferred from preview. |
| Conflicting pin | Agent `asset_alignment.py:451`: “Conflicting bundle node pack pins or recipes for [name]”; VibeComfy `_plan.py:135–140,182`: `conflicting_node_refs`; `custom_node_refs.py:173,476`: conflicting exact ref / pin conflict. | **Two different versions or installation instructions are requested for [pack].** Requested: [repository/commit/recipe]. Conflicting declaration or installed version: [observed facts]. I cannot choose between them. Choose one compatible pin and recipe, then preview again. A changed pin or recipe needs a new applicable approval; do not reuse the previous approval. If the conflict is with a person's existing checkout, keep it and resolve the conflict manually or explicitly select another suitable environment. |
| Protected change | VibeComfy `node_packs/_install.py:1482`: “custom-node pip resolution would change protected runtime package [package] from [current] to [planned]”; `:1593`: separate observed-change diagnostic after a pip phase. | **Stopped: installing [pack] would change protected package [package] from [current] to [planned].** This is not a request for permission to override protection. Choose compatible dependencies or a separately selected suitable environment, then preview again. For a person's own ComfyUI, do not automatically replace installed packages or existing pack folders. If a change was already observed during apply, say instead: **Stopped: [phase] changed [package] from [current] to [observed].** Inspect the reported environment and verified progress before retrying; manual repair may be needed. Never assert “nothing changed” or “rolled back” without evidence. |
| install.py not run | Agent `node_approvals.py:241–245`: “install.py is never run”; VibeComfy `node_packs/_install.py:1612`: explicit requirements only, no install.py execution. | **This pack contains install.py ([observed SHA-256]). Astrid will not run that script, even if you approve the pack.** Only the listed controlled installation steps are eligible. If it needs extra packages, review the script as text, declare the supported requirements or no-deps packages explicitly through the supported input, and preview again. If it needs other setup steps, arrange those manually; this plan cannot complete them for you. If script presence is unknown, say “I could not verify whether install.py exists; Astrid will not run it.” If verified absent, say “No install.py found in the inspected tree.” |

For conflict and protection, preserve the original typed distinction and observed phase. A preflight refusal is not evidence that an earlier apply had no effects. For a refusal with verified partial progress, display the verified done/failed/pending actions and whether restart is required; do not suggest replaying successful actions. For unverified target, say “No target has been verified. Select a target and preview again.” Do not supply an apply instruction for that preview.

## Show the decision context together

Illustrative terminal excerpt (not a CLI capture; all identities/values are fake):

> Approval is required before this code can run.
>
> Source: https://example.test/consent-pack.git @ aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
>
> Target: local, [selected environment identity]. Code can access files, credentials and the network that the target process can access.
>
> Recipe: deps/requirements.txt; pip without dependencies: first==1, last==2. Dependencies of requirements-file packages may be resolved at install time. This is not a complete lock or a safety guarantee.
>
> install.py: present; SHA-256 [observed hash]; Astrid will not run it.
>
> Destination: [verified planned path]. Download size: unknown (not measured).
>
> Approval: not granted for this plan. No install or approval was made by this preview.
>
> Next: show this warning and the exact plan to the person. If they approve, use only the applicable exact-plan and code approval values supplied by the actual command; if they decline, stop.

When facts are available, enumerate exact package declarations (preserve recipe order), source/tree/recipe hashes, target identity, destination, observed or unknown sizes, and current authorization evidence. Do not infer safety from a hash, a saved record, a catalog entry, or a token. Do not print credentials, private raw error tails or unadmitted source data. Use the existing public view and digest without editing it after hashing. A P56 consent code is a displayed approval-binding value, not evidence that a human actually saw or approved the warning. Keep user-environment permission separate; no implicit rental, spend or restart of the person's own ComfyUI.

## Transport / next-step handoff

- `needs_approval` is an action/authorization state, not a new setup issue code. Preserve `needs_consent` on the existing P56 error path. Producer gap and public view retain their actual codes; WS-9/WS-3 decide the typed adapter. Do not alter status, severity, issue links, digest, recipe, approval record or retry binding just to improve copy.
- Human instructions remain `who: human` and an instruction, not a directly runnable agent fix. Keep exact source/commit/recipe/placement and selected target binding, and the actual fresh plan digest when applicable. Retain the P56 `code=<12 lowercase hex>` rule; bare code, stale code, or user_env alone does not grant node-code approval. Never auto-run then_argv or turn it into recovery_command. Do not print a guessed command, literal fake digest/token, unsupported flag, or a command that silently switches targets.
- Read-only preview is not apply. If the final public FILE preview supports the planned `astrid generate requirements FILE --json`, use that read-only command as the next inspection step only after verifying the actual parser and supported source shape. ENTRY/Python are not assumed supported. The planned apply spelling is not an executable example here; its final exact command and prerequisites belong to the joined WS-3 proof.
- Terminal output must include every blocking issue and human instruction, not just the first issue. JSON remains noninteractive and retains the public representation, structured fixes and scope. No added prompt or JSON-only warning is permission. The owner must see the warning before granting approval; the terminal/agent boundary must not imply human authentication or sandboxing.
- When joined, update the existing generation skill subsection (P56 WS-6b) with only proven spellings; no second walkthrough. This draft does not touch the skill, requirements.py, cli.py, preflight.py or existing assertions.

## Proof and remaining acceptance checks

Existing-path baseline controls, dedicated test file `tests/core/generation/test_plan90_ws17_wording.py`:

```sh
python -m pytest -q tests/core/generation/test_plan90_ws17_wording.py::test_preview_reports_unreviewed_without_selecting_or_writing tests/core/generation/test_plan90_ws17_wording.py::test_json_refusal_keeps_human_warning_and_no_effect
```

The first calls existing read-only alignment with a temporary fake target and fictitious manifest; the second invokes the existing align CLI with mocked catalog/entry lookup and fail-on-selection/approval-write/subprocess guards. The second simulates a refused apply with user_env only; it does not execute the displayed follow-up. Neither is a requirements CLI test or proof of the proposed copy. Existing P56 tests are untouched. Local clone DNS failed; hosted focused proof must supply the actual run result.

Join checklist for the orchestrator (not claimed passed):
1. Exercise actual supported FILE preview and blocked apply through real CLI using recorded source/tree metadata, fake selected target and recording no-effect adapters. Compare all five examples above to actual terminal text and structured JSON. Verify full issue and human instruction visibility for multi-issue output; JSON has no interaction, public plan/digest unchanged.
2. Assert source/recipe/target/destination/size facts and unknowns derive from admitted data; verify stale/bare/missing approval and source/target changes do not perform any action or publish approval. A human instruction never becomes recovery_command. Keep original P56 refusal, digest and consent cases.
3. Exercise conflicting declarations and installed pins, protected dry-run refusal versus observed post-phase change, install.py present/absent/unknown. Keep no installer invocation for blocked or preview paths and no script execution in recording installer even after valid approval; no fabricated rollback statement. Check progress and restart refusal from WS-3 journal.
4. Confirm exact next-step spellings with final parser, existing consent token and exact apply digest requirements. Run fresh-agent SAM walkthrough with fake services, stop at approval, and present warning to owner for wording review. Final joined renderer, skill and owner visibility are not proven by this draft.

No real install, allocation, GPU, pin, merge or PR. Adjacent edits: none.
