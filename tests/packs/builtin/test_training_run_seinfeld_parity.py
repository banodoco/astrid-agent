"""Seinfeld-by-config parity coverage for training.training_run."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from astrid.packs.training.actions.training_run.defaults import (
    AI_TOOLKIT_LTX_DEFAULTS,
    RUNPOD_LTX_DEFAULTS,
)
from astrid.packs.training.actions.training_run.run import main as training_run_main

REPO_ROOT = Path(__file__).resolve().parents[3]
EXAMPLE_CONFIG = REPO_ROOT / "examples" / "configs" / "training" / "seinfeld-training.yaml"


def _example_payload() -> dict[str, Any]:
    return yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))


def test_seinfeld_example_config_preserves_legacy_defaults_without_wrapper() -> None:
    payload = _example_payload()
    compute = payload["compute"]
    lora = payload["lora_config"]

    assert compute["image"] == RUNPOD_LTX_DEFAULTS["image"]
    assert compute["ports"] == RUNPOD_LTX_DEFAULTS["ports"]
    assert compute["storage_name"] == "seinfeld-dataset"
    assert compute["gpu_type"] == RUNPOD_LTX_DEFAULTS["gpu_type"]
    assert compute["container_disk_gb"] == RUNPOD_LTX_DEFAULTS["container_disk_gb"]
    assert compute["max_runtime_seconds"] == RUNPOD_LTX_DEFAULTS["max_runtime_seconds"]
    assert payload["base_model"] == AI_TOOLKIT_LTX_DEFAULTS["base_model_default"]
    assert lora["lora_id"] == "seinfeld-scene-v1"
    assert lora["trigger_word"] == "seinfeld scene"
    assert lora["rank"] == AI_TOOLKIT_LTX_DEFAULTS["rank"]
    assert lora["alpha"] == AI_TOOLKIT_LTX_DEFAULTS["rank"]
    assert lora["steps"] == AI_TOOLKIT_LTX_DEFAULTS["steps_default"]
    assert lora["learning_rate"] == AI_TOOLKIT_LTX_DEFAULTS["learning_rate"]
    assert lora["seed"] == AI_TOOLKIT_LTX_DEFAULTS["seed_default"]
    assert lora["width"] == AI_TOOLKIT_LTX_DEFAULTS["resolution"]
    assert lora["height"] == 768
    assert lora["num_frames"] == AI_TOOLKIT_LTX_DEFAULTS["num_frames"]
    assert lora["fps"] == AI_TOOLKIT_LTX_DEFAULTS["fps"]
    assert lora["batch_size"] == AI_TOOLKIT_LTX_DEFAULTS["batch_size"]
    assert lora["gradient_accumulation_steps"] == AI_TOOLKIT_LTX_DEFAULTS["gradient_accumulation_steps"]
    assert lora["save_every"] == AI_TOOLKIT_LTX_DEFAULTS["save_every"]
    assert lora["sample_every"] == AI_TOOLKIT_LTX_DEFAULTS["sample_every"]
    assert not (REPO_ROOT / "astrid" / "packs" / "seinfeld" / "training_run").exists()
    assert not (REPO_ROOT / "astrid" / "packs" / "seinfeld" / "builtin_training_run").exists()


# D5 retirement (Plan 91 AG-C1b). The two former happy-path tests here —
# test_seinfeld_config_dry_run_emits_equivalent_ai_toolkit_config and
# test_seinfeld_config_live_pause_and_resume_registration_metadata — ran the public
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
