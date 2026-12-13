"""Parser-introspection coverage for pack run.py static choice helpers."""

from __future__ import annotations

import argparse
import contextlib
import importlib
import io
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
        # Dropped under D10 (moved to poms_packs; first "Moved to poms_packs"
        # line in config/astrid-beta-capabilities.json): understanding :1105,
        # editorial :83, foley :323, video_editing :122.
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

    def test_sprite_sheet_parser_refuses_retired_ai_upscale_flags(self) -> None:
        module = importlib.import_module(
            "astrid.packs.rendering.actions.sprite_sheet.run"
        )
        parser = module.build_parser()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(
            SystemExit
        ) as ctx:
            parser.parse_args(
                [
                    "--animation",
                    "run",
                    "--subject",
                    "cat",
                    "--ai-upscale-provider",
                    "fal",
                ]
            )
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("--ai-upscale-provider", stderr.getvalue())

if __name__ == "__main__":
    unittest.main()
