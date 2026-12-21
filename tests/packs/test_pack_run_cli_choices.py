"""Parser-introspection coverage for pack run.py static choice helpers."""

from __future__ import annotations

import argparse
import importlib
import os
import unittest
from unittest.mock import patch

from astrid.core.cli_choices import StaticChoices


def _parser_action(
    parser: argparse.ArgumentParser,
    *,
    dest: str,
    parser_path: tuple[str, ...] = (),
) -> argparse.Action:
    current = parser
    for name in parser_path:
        subparsers = next(
            action
            for action in current._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        current = subparsers.choices[name]
    return next(action for action in current._actions if action.dest == dest)


class PackRunCliChoicesTests(unittest.TestCase):
    def test_importable_pack_parsers_use_static_choices(self) -> None:
        # D10: rows for the executors that moved to poms_packs (understanding,
        # editorial, foley and video_editing) are dropped; they are no longer
        # under astrid/packs, so importlib.import_module fails. Each pack is
        # recorded as "Moved to poms_packs" in config/astrid-beta-capabilities.json
        # (lines 1105, 83, 323 and 122) and is tested in its own repository.
        # D5: the sprite_sheet FAL AI-upscale path (`--ai-upscale-provider`,
        # `--ai-upscale-model`, `--ai-upscale-creativity` and
        # `ai_upscale_frames_with_fal`) was removed from the shipped pack by
        # d4665c5c3 ("Port retained core-pack consumers without moving-pack
        # overlap"), which narrowed the module to local image-edit and resize
        # helpers; its parser-choice row is retired rather than fixed.
        cases = [
            ("astrid.packs.generation.actions.generate_image.run", (), "mode"),
            ("astrid.packs.generation.actions.generate_video.run", (), "enable_safety_checker"),
            ("astrid.packs.generation.actions.generate_video.run", (), "enable_prompt_expansion"),
            ("astrid.packs.generation.actions.generate_video.run", (), "acceleration"),
            ("astrid.packs.generation.actions.generate_image_openai.run", (), "preset"),
            ("astrid.packs.generation.actions.generate_image_openai.run", (), "background"),
            ("astrid.packs.generation.actions.generate_image_openai.run", (), "moderation"),
            ("astrid.packs.rendering.actions.sprite_sheet.run", (), "upscale_filter"),
            ("astrid.packs.training.actions.search_loras.run", (), "mode"),
            ("astrid.packs.training.actions.search_loras.run", (), "match_mode"),
            ("astrid.packs.training.actions.search_loras.run", (), "direction"),
            ("astrid.packs.runpod.shared.common", ("exec",), "upload_mode"),
            ("astrid.packs.runpod.shared.common", ("session",), "upload_mode"),
            ("astrid.packs.vibecomfy.actions.run.run", (), "command"),
            ("astrid.packs.vibecomfy.actions.validate.run", (), "command"),
        ]

        with patch.dict(os.environ, {"ASTRID_INTERNAL_INVOCATION": "1"}):
            for module_name, parser_path, dest in cases:
                with self.subTest(module=module_name, parser_path=parser_path, dest=dest):
                    module = importlib.import_module(module_name)
                    parser = module.build_parser()
                    action = _parser_action(parser, dest=dest, parser_path=parser_path)
                    self.assertIsInstance(action.choices, StaticChoices)

if __name__ == "__main__":
    unittest.main()
