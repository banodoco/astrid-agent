# Plan 87 / 87-04 — RN-14 consumer proof

Status: source proof requested; installed proof blocked, not qualified.

Assigned Agent base: `45355b2abeff89b2d15484a4b5611c816b3260e0`. Plan 93 delivery join `de377ea4eaedce359baba404822901f51cda3d20` is an ancestor (GitHub compare: behind 0). No product or test assertions changed.

## Independent source checks

The card's defaults/release-manifest files plus the four DELIVERY-owned loader/transaction/adapter/order files from [Agent #701](https://github.com/banodoco/astrid-agent/pull/701), and the original definitions-record file (unchanged blob `d6519fdd5ed4bff392e43334694e9cfc0a0556c1` in #701's report head and assigned base). The [committed report](https://github.com/banodoco/astrid-agent/blob/32d2512b934c0c3da9b922c9840439d6ebbc2921/evidence/r16-pack-delivery/accepted-pair/README.md) describes the focused loader/rollback/adapter/order and original definitions boundary. Its historical results apply to `a82d483d`, not this checkout. The four DELIVERY test paths were confirmed from the PR's changed-file list; all seven selector files exist at the assigned SHA.

```sh
bash scripts/worker-env/agent-pytest.sh tests/core/pack/test_defaults.py tests/core/pack/test_release_manifest.py tests/core/pack/test_release_delivery_transactions.py tests/core/pack/test_release_loader_authority.py tests/test_installer_default_packs.py tests/test_installer_default_packs_order.py tests/core/pack/test_definitions_record.py
```

Local Linux x86_64 `git ls-remote https://github.com/banodoco/astrid-agent.git refs/heads/release/17/plan-87` failed with `Could not resolve host: github.com`; no local checkout or pytest run. Use the existing Focused proof workflow, which runs each selector separately with the pinned CI dependencies and JUnit reports. This is source-only and does not execute the public installer. No outcome is asserted until its exact-SHA run completes.

## Installed consumer boundary — blocked

The [orchestrator ruling](https://github.com/banodoco/astrid-dev/issues/3192#issuecomment-7499003737) limits the immediate installed witness to isolated fresh Linux HOME, pack listing, host discovery, and kill/retry. The orchestrator owns the manifest and tuple. The App `release/17/plan-87` manifest blob `8bda86fdf260d379dcd4a1834103ec7d3c8c0efb` pins Agent `d6e0ef6334ec20598eb9a6d9c290989dde7bd727`; App `release/17/main` manifest blob `c590846519017e295f616298ef541d754a2f19e5` pins Agent `a2551e02d559eecd88e80ab78c466f5617828111`. Neither has been authorized as this card's candidate. Do not repin or synthesize a manifest. [BLOCKED](https://github.com/banodoco/astrid-dev/issues/2848#issuecomment-7499302970) requests an immutable approved wrapper/manifest and single $0 hosted Linux proof venue.

When authorized, use distinct empty temporary homes for the normal and interrupted cases. Run the exact card command with the approved manifest, `--yes --no-browser`, no manual pack add. Capture the selected installed executable, actual `packs list --json` output (exactly one `astrid_motion`), actual pack-host startup status/logs (no duplicate rendering ID), and the observed publication boundary before killing the installer process group. Require evidence that SIGKILL happened after publication and before normal completion; rerun the identical command with the same interrupted home/program/data roots and capture exit and pack listing. If exit is nonzero, retain the explicit motion-pack diagnostic. An arbitrary sleep, a fixture-only publication, or a successful command without the pack is not proof. Stop only task-owned processes afterward. No installed pass is claimed here.

Claims left: all installed checks; 87-03 film-shaped/am-type render is recorded as Release 18 in the current task table and needs separate ruling; App sprite-phase test and full PACK-C source on the authorized App tuple remain unexecuted. No GPUs, paid resources, product changes, PR or merge.
