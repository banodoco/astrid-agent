"""Seinfeld example parity through generic training_run."""

from __future__ import annotations

from pathlib import Path

import pytest

from astrid.packs.training.actions.training_run.run import main as training_run_main

REPO_ROOT = Path(__file__).resolve().parents[4]
EXAMPLE_CONFIG = REPO_ROOT / "examples" / "configs" / "training" / "seinfeld-training.yaml"


# D5 retirement (Plan 91 AG-C1b). The former happy-path test here —
# test_seinfeld_example_dry_run_uses_config_not_generic_literals — ran the public
# training.training_run action to completion. Since 30af70b47 (04_G17_HONEST_AVAILABILITY)
# _cmd_run refuses at entry through require_action_available("training.checkpoint_review_sampler"),
# which astrid/packs/training/pack.yaml (extensions.astrid.generation_availability.actions)
# declares `available: false` with error code `generation_action_unavailable`; the same state is
# recorded at astrid/packs/_core/docs/references/capabilities.md:193. The declaration is the
# product statement of current behaviour, so the public action is unreachable and no user path
# exercises the sampler (verdict AG-WC-CA34). The still-supported surface — the example config
# and the trainer-adapter config generation — is covered by
# tests/packs/builtin/training_run/test_defaults.py and
# tests/packs/builtin/training_run/test_config_manifest_trainer.py. The refusal itself is the
# current behaviour and is asserted below (the `410 retired_route` pattern).


def test_seinfeld_training_run_refuses_when_checkpoint_review_sampler_unavailable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = training_run_main(["--config", str(EXAMPLE_CONFIG), "--dry-run", "--json"])

    assert rc == 2
    assert "code: generation_action_unavailable" in capsys.readouterr().err
