from __future__ import annotations

from pathlib import Path

import yaml


def test_generate_audio_declares_fal_key_as_required_secret() -> None:
    manifest_path = Path(__file__).resolve().parents[1] / "astrid/packs/generation/pack.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))

    required = manifest["actions"]["generate_audio"]["metadata"]["secrets_required"]
    assert "FAL_KEY" in required
