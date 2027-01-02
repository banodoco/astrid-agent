"""Focused contract tests for Astrid's installed OMP launcher."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from astrid import omp_agent
from astrid import agent_context
from astrid.core.util import process as _process


# Launcher env that omp_agent reads or writes straight into os.environ. Clearing
# them per test keeps a foreign shell or an earlier test from steering routing.
_LAUNCHER_ENV = (
    "ASTRID_AGENT_IDENTITY",
    "ASTRID_AGENT_LAUNCHER",
    "ASTRID_HOST_EXECUTION_PROFILE",
    "ASTRID_OMP_PYTHON",
    "ASTRID_STOCK_OMP",
    "ASTRID_SYSTEM_PROMPT",
    "ASTRID_SYSTEM_PROMPT_FILE",
    "OMP_AGENT_IDENTITY",
    "OMP_AGENT_IDENTITY_FILE",
    "OMP_AGENT_LAUNCHER",
    "OMP_BIN",
    "OMP_DISPLAY_VERSION",
)


@pytest.fixture(autouse=True)
def stub_preferences_context(monkeypatch):
    monkeypatch.setattr(agent_context, "current_context", lambda: "")


@pytest.fixture(autouse=True)
def isolate_launcher_environment(monkeypatch):
    # monkeypatch only records a name it already sees, so setenv-then-delenv
    # records the true prior state of every name. Teardown then restores it
    # even for names that were absent and that main() writes directly.
    for name in _LAUNCHER_ENV:
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


def test_installed_mode_uses_shipped_profile_despite_user_profile(monkeypatch) -> None:
    captured: dict[str, object] = {}
    reads = []
    monkeypatch.setenv("ASTRID_HOST_EXECUTION_PROFILE", "installed")
    monkeypatch.setattr(agent_context, "current_context", lambda: (reads.append("read") or "Saved prefs"))
    monkeypatch.setattr(omp_agent, "_has_named_agent_profile", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(omp_agent, "_find_launcher", lambda: (_ for _ in ()).throw(AssertionError("global launcher/cache must not run")))
    monkeypatch.setattr(omp_agent, "_resolve_omp_bin", lambda: "/private/installed/omp")
    monkeypatch.setattr(omp_agent, "_select_omp_bin", lambda: None)
    monkeypatch.setattr(omp_agent, "replace_process", lambda argv: captured.update(file=argv[0], argv=argv))

    assert omp_agent.main(["--mode=acp"]) == 1
    assert captured["file"] == "/private/installed/omp"
    argv = captured["argv"]
    assert argv[:3] == ["/private/installed/omp", "--system-prompt", omp_agent.ASTRID_SYSTEM_PROMPT]
    assert "--mode=acp" in argv
    assert argv[argv.index("--append-system-prompt") + 1].endswith("Saved prefs")
    assert reads == ["read"]


def test_main_uses_shipped_profile_without_materializing_a_user_agent(monkeypatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.delenv("ASTRID_SYSTEM_PROMPT", raising=False)
    monkeypatch.delenv("ASTRID_SYSTEM_PROMPT_FILE", raising=False)

    monkeypatch.setattr(omp_agent, "_has_named_agent_profile", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(omp_agent, "_resolve_omp_bin", lambda: "/fake/omp")
    monkeypatch.setattr(omp_agent, "_select_omp_bin", lambda: None)
    monkeypatch.setattr(omp_agent, "replace_process", lambda argv: captured.update(file=argv[0], argv=argv))

    assert omp_agent.main(["make a shot list"]) == 1
    assert captured["file"] == "/fake/omp"
    argv = captured["argv"]
    assert argv[:2] == ["/fake/omp", "--system-prompt"]
    assert argv[2] == omp_agent.ASTRID_SYSTEM_PROMPT
    assert "--append-system-prompt" in argv
    assert "Hivemind contributor login status:" in argv[argv.index("--append-system-prompt") + 1]
    assert argv[-2:] == ["--print", "make a shot list"]


def test_existing_project_or_user_profile_keeps_the_omp_agent_route(monkeypatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(omp_agent, "_has_named_agent_profile", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(omp_agent, "_find_launcher", lambda: Path("/fake/agent"))
    monkeypatch.setattr(omp_agent, "_select_omp_bin", lambda: None)
    monkeypatch.setattr(omp_agent, "replace_process", lambda argv: captured.update(file=argv[0], argv=argv))

    assert omp_agent.main([]) == 1
    assert captured["file"] == "/fake/agent"
    assert captured["argv"][:3] == ["/fake/agent", "run", "astrid"]


def test_explicit_astrid_prompt_override_is_appended(monkeypatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setenv("ASTRID_SYSTEM_PROMPT", "extra Astrid guidance")
    monkeypatch.setattr(omp_agent, "_has_named_agent_profile", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(omp_agent, "_find_launcher", lambda: Path("/fake/agent"))
    monkeypatch.setattr(omp_agent, "_select_omp_bin", lambda: None)
    monkeypatch.setattr(omp_agent, "replace_process", lambda argv: captured.update(file=argv[0], argv=argv))

    omp_agent.main(["make a shot list"])

    argv = captured["argv"]
    prompt = argv[argv.index("--append-system-prompt") + 1]
    assert "extra Astrid guidance" in prompt
    assert "Hivemind contributor login status:" in prompt


def test_bundled_prompt_has_safe_startup_update_contract() -> None:
    prompt = omp_agent.ASTRID_SYSTEM_PROMPT
    assert "first action in each new session" in prompt
    assert "python3 -m astrid.skills sync" in prompt
    assert "bun run build" in prompt
    assert "never stash, reset, merge, rebase, or overwrite user work" in prompt
    assert "next `astrid` launch" in prompt


def test_installed_named_profile_has_safe_startup_update_contract() -> None:
    profile = omp_agent._AGENT_PROFILE_FILE
    text = profile.read_text(encoding="utf-8")
    assert text.startswith("---\nname: astrid\ndescription: ")
    assert "first action in each new session" in text
    assert "python3 -m astrid.skills sync" in text
    assert "bun run build" in text
    assert "/reload-plugins" in text
    assert "next `astrid` launch" in text
    assert omp_agent._read_agent_profile_body() == omp_agent.ASTRID_SYSTEM_PROMPT


def test_packaged_profile_resolves_skills_inside_selected_installation() -> None:
    package_root = Path(omp_agent.__file__).resolve().parent
    core = package_root / "packs" / "_core" / "docs" / "SKILL.md"
    # The media pack moved to poms_packs (config/astrid-beta-capabilities.json,
    # "Moved to poms_packs; install with `astrid packs add media`"), so the
    # profile's shipped pack-guide example is the vibecomfy one.
    vibecomfy = package_root / "packs" / "vibecomfy" / "docs" / "SKILL.md"
    assert core.is_file() and vibecomfy.is_file()
    assert str(core) in omp_agent.ASTRID_SYSTEM_PROMPT
    assert str(vibecomfy) in omp_agent.ASTRID_SYSTEM_PROMPT
    assert "{{ASTRID_PACKAGE_ROOT}}" not in omp_agent.ASTRID_SYSTEM_PROMPT
    assert "Read the discovered `astrid` skill first" not in omp_agent.ASTRID_SYSTEM_PROMPT


def test_installed_prompt_notice_preserves_overrides_and_names_packaged_skills() -> None:
    flags = omp_agent._prompt_args([], env={
        "ASTRID_HOST_EXECUTION_PROFILE": "installed", "ASTRID_SYSTEM_PROMPT": "Custom guidance",
    })
    assert flags[0] == "--append-system-prompt"
    assert "Custom guidance" in flags[1]
    assert str(Path(omp_agent.__file__).resolve().parent / "core" / "resources" / "skills" / "SKILL.md") in flags[1]
    assert omp_agent._prompt_args([], agent="scout", env={"ASTRID_HOST_EXECUTION_PROFILE": "installed"}) == []


def test_prompt_args_appends_preferences_after_existing_prompt_text():
    result = omp_agent._prompt_args([], env={"ASTRID_SYSTEM_PROMPT": "Existing"}, preferences_context="Saved prefs")
    assert result[0] == "--append-system-prompt"
    assert result[1].startswith("Existing\n\nHivemind contributor login status:")
    assert result[1].endswith("Saved prefs")
    assert omp_agent._prompt_args(["--append-system-prompt", "custom"], preferences_context="Saved") == []


def test_profile_file_lookup_is_read_only_and_returns_installed_resource(capsys, monkeypatch) -> None:
    monkeypatch.setattr(omp_agent, "_find_launcher", lambda: (_ for _ in ()).throw(AssertionError("launcher lookup")))
    monkeypatch.setattr(omp_agent, "_select_omp_bin", lambda: (_ for _ in ()).throw(AssertionError("OMP lookup")))
    assert omp_agent.main(["--agent-profile-file"]) == 0
    assert capsys.readouterr().out.strip() == str(Path(omp_agent._AGENT_PROFILE_FILE))


def test_agent_context_flag_prints_block_and_always_succeeds(capsys, monkeypatch):
    monkeypatch.setattr(agent_context, "current_context", lambda: "Preferences block")
    assert omp_agent.main(["--agent-context"]) == 0
    assert capsys.readouterr().out == "Preferences block\n"
    monkeypatch.setattr(agent_context, "current_context", lambda: (_ for _ in ()).throw(RuntimeError()))
    assert omp_agent.main(["--agent-context"]) == 0
    assert capsys.readouterr().out == ""


def test_main_injects_context_for_default_agent_only_and_respects_overrides(monkeypatch):
    captured = []
    monkeypatch.setattr(agent_context, "current_context", lambda: "Saved prefs")
    monkeypatch.setattr(omp_agent, "_has_named_agent_profile", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(omp_agent, "_find_launcher", lambda: Path("/fake/agent"))
    monkeypatch.setattr(omp_agent, "_select_omp_bin", lambda: None)
    monkeypatch.setattr(omp_agent, "replace_process", lambda argv: captured.append(argv))

    omp_agent.main([])
    assert "Saved prefs" in captured[-1][captured[-1].index("--append-system-prompt") + 1]
    omp_agent.main(["--agent", "scout"])
    assert "--append-system-prompt" not in captured[-1]
    omp_agent.main(["--system-prompt", "custom"])
    assert "Saved prefs" not in captured[-1]


def test_gateway_console_script_is_astrid_tools_and_module_entry_is_unchanged() -> None:
    metadata = Path(__file__).parents[1] / "pyproject.toml"
    text = metadata.read_text(encoding="utf-8")
    assert 'astrid-tools = "astrid.core.gateway:main"' in text
    assert 'astrid = "astrid.console:main"' in text
    module_main = (metadata.parent / "astrid" / "__main__.py").read_text(encoding="utf-8")
    assert "from .core.gateway import main" in module_main


def test_omp_bin_override_and_astrid_identity(monkeypatch) -> None:
    monkeypatch.setenv("OMP_BIN", "/custom/omp")
    monkeypatch.delenv("ASTRID_STOCK_OMP", raising=False)
    assert omp_agent._resolve_omp_bin({"OMP_BIN": "/custom/omp"}) == "/custom/omp"

    captured: dict[str, object] = {}
    monkeypatch.setattr(omp_agent, "_has_named_agent_profile", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(omp_agent, "_find_launcher", lambda: Path("/fake/agent"))
    monkeypatch.setattr(omp_agent, "_select_omp_bin", lambda: None)
    monkeypatch.setattr(omp_agent, "replace_process", lambda argv: captured.update(file=argv[0], argv=argv))
    omp_agent.main([])
    assert os.environ["OMP_AGENT_IDENTITY"] == "astrid"
    assert os.environ["ASTRID_AGENT_IDENTITY"] == "astrid"
    assert captured["argv"][:3] == ["/fake/agent", "run", "astrid"]


def test_astrid_command_overrides_inherited_identity(monkeypatch) -> None:
    """A prior Arnold launch must not tint the next Astrid process."""
    monkeypatch.setenv("OMP_AGENT_IDENTITY", "arnold")
    monkeypatch.setenv("ASTRID_AGENT_IDENTITY", "arnold")
    captured: dict[str, object] = {}
    monkeypatch.setattr(omp_agent, "_has_named_agent_profile", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(omp_agent, "_find_launcher", lambda: Path("/fake/agent"))
    monkeypatch.setattr(omp_agent, "_select_omp_bin", lambda: None)
    monkeypatch.setattr(omp_agent, "replace_process", lambda argv: captured.update(file=argv[0], argv=argv))

    omp_agent.main([])

    assert os.environ["OMP_AGENT_IDENTITY"] == "astrid"
    assert os.environ["ASTRID_AGENT_IDENTITY"] == "astrid"
    assert captured["argv"][:3] == ["/fake/agent", "run", "astrid"]


def test_packaged_identity_asset_contract_and_package_data() -> None:
    """The OMP mark reproduces Astrid's favicon with colored block pixels.

    Provenance: ../app-main/public/astrid-favicon.svg in the sibling app
    checkout, introduced as "Set favicon" (c388c3c1c); related favicon
    history includes 4bb1280a3, 78d1f0773, and bc57b0ed3. The expected grid
    records source pixels as O=orange, C=cream, #=ink, space=clear; each
    non-space pixel becomes a solid block with a matching cell color override.
    """
    identity_path = omp_agent._AGENT_IDENTITY_FILE
    identity = json.loads(identity_path.read_text(encoding="utf-8"))

    assert identity["id"] == "astrid"
    assert identity["displayName"] == "Astrid"
    favicon_pixels = [
        "                ",
        "        ####    ",
        "      ##OOOO#   ",
        "     #OOOOOOO###",
        "   ##OOOO##OOO##",
        "  #OOOOOO##OOOC#",
        "  #O#OOOOOOCCC# ",
        "  #OOOOOOCCCC#  ",
        "   #OOOOCCCC#   ",
        "   #OOOCCC##    ",
        "  #OOOOCCC#     ",
        "  #OOOCCCC#     ",
        " ##OOOCCCC#     ",
        "##OOOOCCCC#     ",
        "OOOOOCCCC#      ",
        "OOOOOCCCC#      ",
    ]
    colors = {"O": "#FF7A2E", "C": "#F7E6CF", "#": "#151311"}
    assert identity["logo"] == [
        "".join("█" if pixel != " " else " " for pixel in row) for row in favicon_pixels
    ]
    assert identity["cellOverrides"] == [
        {"row": row, "col": col, "color": colors[pixel], "char": "█"}
        for row, pixels in enumerate(favicon_pixels)
        for col, pixel in enumerate(pixels)
        if pixel != " "
    ]
    assert len({len(line) for line in identity["logo"]}) == 1
    assert identity["themeColors"] == {
        "accent": "#FF7A2E",
        "borderAccent": "#F7E6CF",
        "background": "#151311",
    }
    gradient = identity["gradient"]
    assert len(gradient["stops"]) >= 2
    assert all(
        isinstance(color, list)
        and len(color) == 3
        and all(isinstance(channel, int) and 0 <= channel <= 255 for channel in color)
        for color in gradient["stops"]
    )
    assert gradient["ramp256"] and all(
        isinstance(color, int) and 0 <= color <= 255 for color in gradient["ramp256"]
    )
    assert all(
        isinstance(color, str) and re.fullmatch(r"#[0-9A-Fa-f]{6}", color)
        for color in identity["themeColors"].values()
    )

    package_data = (identity_path.parents[2] / "pyproject.toml").read_text(encoding="utf-8")
    assert '"agent_profiles/*.identity.json"' in package_data


def test_default_agent_passes_packaged_identity_file_to_child(monkeypatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setenv("OMP_AGENT_IDENTITY_FILE", "/stale/inherited/identity.json")
    monkeypatch.setattr(omp_agent, "_has_named_agent_profile", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(omp_agent, "_find_launcher", lambda: Path("/fake/agent"))
    monkeypatch.setattr(omp_agent, "_select_omp_bin", lambda: None)
    monkeypatch.setattr(
        omp_agent,
        "replace_process",
        lambda argv: captured.update(argv=argv, env=os.environ.copy()),
    )

    assert omp_agent.main([]) == 1
    child_env = captured["env"]
    assert child_env["OMP_AGENT_IDENTITY"] == "astrid"
    assert child_env["ASTRID_AGENT_IDENTITY"] == "astrid"
    assert child_env["OMP_AGENT_IDENTITY_FILE"] == str(omp_agent._AGENT_IDENTITY_FILE.resolve())


def test_alternate_agent_clears_inherited_astrid_identity_file(monkeypatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setenv("OMP_AGENT_IDENTITY_FILE", "/stale/astrid.identity.json")
    monkeypatch.setattr(omp_agent, "_has_named_agent_profile", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(omp_agent, "_find_launcher", lambda: Path("/fake/agent"))
    monkeypatch.setattr(omp_agent, "_select_omp_bin", lambda: None)
    monkeypatch.setattr(
        omp_agent,
        "replace_process",
        lambda argv: captured.update(argv=argv, env=os.environ.copy()),
    )

    assert omp_agent.main(["--agent", "scout"]) == 1
    child_env = captured["env"]
    assert child_env["OMP_AGENT_IDENTITY"] == "scout"
    assert child_env["ASTRID_AGENT_IDENTITY"] == "scout"
    assert "OMP_AGENT_IDENTITY_FILE" not in child_env


def test_default_agent_unsets_identity_file_if_packaged_resource_is_unavailable(monkeypatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setenv("OMP_AGENT_IDENTITY_FILE", "/stale/inherited/identity.json")
    monkeypatch.setattr(omp_agent, "_AGENT_IDENTITY_FILE", Path("/missing/astrid.identity.json"))
    monkeypatch.setattr(omp_agent, "_has_named_agent_profile", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(omp_agent, "_find_launcher", lambda: Path("/fake/agent"))
    monkeypatch.setattr(omp_agent, "_select_omp_bin", lambda: None)
    monkeypatch.setattr(
        omp_agent,
        "replace_process",
        lambda argv: captured.update(argv=argv, env=os.environ.copy()),
    )

    assert omp_agent.main([]) == 1
    assert "OMP_AGENT_IDENTITY_FILE" not in captured["env"]


def test_bare_agent_subcommand_is_an_explicit_interactive_agent_route(monkeypatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(omp_agent, "_has_named_agent_profile", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(omp_agent, "_find_launcher", lambda: Path("/fake/agent"))
    monkeypatch.setattr(omp_agent, "_select_omp_bin", lambda: None)
    monkeypatch.setattr(omp_agent, "replace_process", lambda argv: captured.update(file=argv[0], argv=argv))

    assert omp_agent.main(["agent"]) == 1
    assert captured["argv"][:3] == ["/fake/agent", "run", "astrid"]
    assert "--print" not in captured["argv"]


def test_terminal_agent_uses_service_profile_and_explicit_profile_wins(monkeypatch) -> None:
    monkeypatch.setattr(omp_agent, "_service_profile", lambda: "app-profile")
    monkeypatch.setattr(omp_agent, "_has_named_agent_profile", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(omp_agent, "_find_launcher", lambda: Path("/fake/agent"))
    monkeypatch.setattr(omp_agent, "_select_omp_bin", lambda: None)
    calls = []
    monkeypatch.setattr(omp_agent, "replace_process", lambda argv: calls.append(argv))

    assert omp_agent.main(["agent"]) == 1
    assert omp_agent.main(["agent", "--profile", "user-profile"]) == 1
    assert calls[0][calls[0].index("--profile") + 1] == "app-profile"
    assert calls[1][calls[1].index("--profile") + 1] == "user-profile"


def test_model_commands_use_service_profile(monkeypatch) -> None:
    captured = []
    monkeypatch.setattr(omp_agent, "_resolve_omp_bin", lambda: "/fake/omp")
    monkeypatch.setattr(omp_agent, "_service_profile", lambda: "app-profile")
    monkeypatch.setattr(omp_agent, "_omp_model_snapshot", lambda _omp, profile: captured.append(profile) or {"providers": []})
    monkeypatch.setattr(omp_agent, "_merge_login_providers", lambda _omp, _snapshot, profile: captured.append(profile))
    monkeypatch.setattr(omp_agent, "_add_model_usage", lambda _omp, _snapshot, profile: captured.append(profile))

    assert omp_agent.main(["agent", "models", "--json"]) == 0
    assert omp_agent.main(["agent", "models", "--profile", "user-profile", "--json"]) == 0
    assert captured == [
        "app-profile", "app-profile", "app-profile",
        "user-profile", "user-profile", "user-profile",
    ]


def test_service_profile_is_read_from_install_selection(monkeypatch, tmp_path) -> None:
    from astrid.installer import service

    selection = tmp_path / "astrid-install.json"
    selection.write_text('{"chat_settings":{"ASTRID_ACP_PROFILE":"app-profile"}}')
    monkeypatch.setattr(service, "install_selection", lambda _home, _system: selection)
    assert omp_agent._service_profile() == "app-profile"


def test_toolkit_families_and_help_delegate_to_gateway(monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(omp_agent, "_dispatch_toolkit", lambda argv: calls.append(argv) or 7)

    assert omp_agent.main(["projects", "list", "--json"]) == 7
    assert omp_agent.main(["help"]) == 7
    assert omp_agent.main(["install", "--help"]) == 7
    assert omp_agent.main(["skills", "sync"]) == 7
    assert calls == [["projects", "list", "--json"], ["help"], ["install", "--help"], ["skills", "sync"]]


def test_registered_gateway_commands_delegate_without_a_launcher_allowlist(monkeypatch) -> None:
    from astrid.core.gateway import dispatch

    calls = []
    monkeypatch.setattr(omp_agent, "_dispatch_toolkit", lambda argv: calls.append(argv) or 7)
    for command in dispatch._top_level_commands():
        args = [command, "some-argument", "--json"]
        assert omp_agent.main(args) == 7
        assert calls[-1] == args

    # A newly registered command must not require editing this launcher.
    monkeypatch.setattr(dispatch, "_top_level_commands", lambda: frozenset({"future-command"}))
    assert omp_agent.main(["future-command", "--json"]) == 7
    assert calls[-1] == ["future-command", "--json"]


def test_generate_managed_dry_run_without_comfyui_returns_target_not_ready(
    monkeypatch, capsys,
) -> None:
    from astrid.core.generation import entries, preflight

    # Exercise the shipped catalog entry without discovering unrelated entries.
    monkeypatch.setattr(entries, "ready_entries", lambda: [])
    # VibeComfy is available, but neither managed ComfyUI discovery route is.
    monkeypatch.setattr(preflight, "_module_available", lambda name: name == "vibecomfy")
    monkeypatch.setattr(preflight.shutil, "which", lambda _name: None)

    assert omp_agent.main([
        "generate", "image", "--entry", "qwen-image-2.1-turbo", "--mode", "t2i",
        "--placement", "managed", "--dry-run", "a blue lighthouse", "--json",
    ]) == 2

    output = capsys.readouterr()
    # ``--json`` prints the blocked readiness envelope on stdout and exits 2
    # (astrid/core/generation/cli.py); the human rendering is not used.
    report = json.loads(output.out)
    assert report["status"] == "blocked"
    issue, = report["issues"]
    assert issue["details"]["engine_code"] == "COMFY_TARGET_NOT_READY"
    assert issue["details"]["field"] == "target"
    assert "ComfyUI runtime" in issue["message"]


@pytest.mark.parametrize("args,expected", [
    (["draw a dog"], ["--print", "draw a dog"]),
    (["-c", "follow-up"], ["--print", "follow-up"]),
    (["unregistered-word", "more"], ["--print", "unregistered-word", "more"]),
])
def test_conversation_still_reaches_omp(monkeypatch, args, expected) -> None:
    captured = []
    monkeypatch.setattr(omp_agent, "_dispatch_toolkit", lambda _args: pytest.fail("gateway route"))
    monkeypatch.setattr(omp_agent, "_installed_pack_families", lambda: frozenset())
    monkeypatch.setattr(omp_agent, "_has_named_agent_profile", lambda *_a, **_kw: True)
    monkeypatch.setattr(omp_agent, "_find_launcher", lambda: Path("/fake/agent"))
    monkeypatch.setattr(omp_agent, "_select_omp_bin", lambda: None)
    monkeypatch.setattr(omp_agent, "replace_process", lambda argv: captured.append(argv))
    assert omp_agent.main(args) == 1
    assert captured[0][:3] == ["/fake/agent", "run", "astrid"]
    assert captured[0][-len(expected):] == expected
    if args[0] == "-c":
        assert "-c" in captured[0]


def test_login_keeps_auth_route(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(omp_agent, "run_auth", lambda argv: calls.append(argv) or 13)
    monkeypatch.setattr(omp_agent, "_dispatch_toolkit", lambda _args: pytest.fail("gateway route"))
    assert omp_agent.main(["login"]) == 13
    assert calls == [["login"]]


def test_top_level_status_routes_to_gateway_runtime_status(monkeypatch) -> None:
    gateway_calls = []
    monkeypatch.setattr(omp_agent, "run_auth", lambda argv: pytest.fail(f"auth route for {argv}"))
    monkeypatch.setattr(omp_agent, "_dispatch_toolkit", lambda argv: gateway_calls.append(argv) or 17)
    assert omp_agent.main(["status", "--json"]) == 17
    assert omp_agent.main(["status"]) == 17
    assert gateway_calls == [["status", "--json"], ["status"]]


def test_auth_status_keeps_auth_route(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(omp_agent, "run_auth", lambda argv: calls.append(argv) or 13)
    monkeypatch.setattr(omp_agent, "_dispatch_toolkit", lambda _args: pytest.fail("gateway route"))
    assert omp_agent.main(["auth", "status"]) == 13
    assert calls == [["status"]]


@pytest.mark.skipif(os.name == "nt", reason="the POSIX fake interpreter uses a shebang")
def test_installed_launcher_dispatches_generate_json(tmp_path) -> None:
    from astrid.installer.launcher import install

    root = tmp_path / "Astrid Program Folder"
    version_root = root / "versions" / "v1"
    python = version_root / "py" / "bin" / "python"
    python.parent.mkdir(parents=True)
    (root / "current").write_text("v1\n", encoding="utf-8")
    (version_root / "version.json").write_text(json.dumps({
        "root": str(version_root), "python": str(python),
        "env": {"ASTRID_INSTALL_RELEASE": "0", "ASTRID_INSTALL_MANAGED_BY": ""},
    }), encoding="utf-8")
    launcher, _ = install(root)
    source_root = str(Path(__file__).resolve().parents[1])
    python.write_text(
        f"#!{sys.executable}\n"
        "import runpy, sys\n"
        f"sys.path.insert(0, {source_root!r})\n"
        "if sys.argv[4].endswith('run_astrid.py'):\n"
        "    script = sys.argv[4]; sys.argv = [script, *sys.argv[5:]]\n"
        "    runpy.run_path(script, run_name='__main__')\n"
        "else:\n"
        "    assert sys.argv[1:5] == ['-X', 'utf8', '-I', '-m']\n"
        "    assert sys.argv[5] == 'astrid.omp_agent'\n"
        "    from astrid.core.generation import listing\n"
        "    listing.generation_rows = lambda kind: [{'id': 'fake-generation'}]\n"
        "    sys.argv = [sys.argv[5], *sys.argv[6:]]\n"
        "    runpy.run_module('astrid.omp_agent', run_name='__main__')\n",
        encoding="utf-8",
    )
    python.chmod(0o755)
    result = subprocess.run(
        [str(launcher), "generate", "list", "--json"], cwd=tmp_path,
        env={"HOME": str(tmp_path), "PATH": os.environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [{"id": "fake-generation"}]
    assert "flags must precede the message" not in result.stderr


def test_setup_is_a_conversational_message(monkeypatch) -> None:
    captured = {}
    monkeypatch.setattr(omp_agent, "_dispatch_toolkit", lambda _argv: pytest.fail("setup has no gateway route"))
    monkeypatch.setattr(omp_agent, "_installed_pack_families", lambda: frozenset())
    monkeypatch.setattr(omp_agent, "_has_named_agent_profile", lambda *_a, **_kw: True)
    monkeypatch.setattr(omp_agent, "_find_launcher", lambda: Path("/fake/agent"))
    monkeypatch.setattr(omp_agent, "_select_omp_bin", lambda: None)
    monkeypatch.setattr(omp_agent, "replace_process", lambda argv: captured.update(argv=argv))

    assert omp_agent.main(["setup"]) == 1
    assert captured["argv"][:3] == ["/fake/agent", "run", "astrid"]
    assert captured["argv"][-2:] == ["--print", "setup"]


def test_top_level_help_describes_unified_agent_and_toolkit_surface(capsys) -> None:
    assert omp_agent.main(["--help"]) == 0
    output = capsys.readouterr().out
    assert "interactive Astrid agent" in output
    assert "astrid agent" in output
    for family in ("projects", "timelines", "media", "tasks", "runs", "doctor", "backup"):
        assert family in output
    for command in ("astrid login", "astrid status", "astrid logout", "astrid revoke"):
        assert command in output


def test_alternate_agent_does_not_receive_astrid_packaged_prompt(monkeypatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(omp_agent, "_find_launcher", lambda: Path("/fake/agent"))
    monkeypatch.setattr(omp_agent, "_select_omp_bin", lambda: None)
    monkeypatch.setattr(omp_agent, "replace_process", lambda argv: captured.update(file=argv[0], argv=argv))

    assert omp_agent.main(["--agent", "scout", "inspect this scene"]) == 1
    argv = captured["argv"]
    assert argv[:3] == ["/fake/agent", "run", "scout"]
    assert "--system-prompt" not in argv
    assert "--append-system-prompt" not in argv


@pytest.mark.parametrize("route", ["packaged", "named", "onboard"])
def test_windows_handoffs_wait_and_propagate_child_exit(monkeypatch, route):
    captured = {}
    executable = "/selected program/omp.exe" if route != "named" else "/selected program/agent.exe"
    monkeypatch.setattr(omp_agent, "_has_named_agent_profile", lambda *_a, **_kw: route == "named")
    monkeypatch.setattr(omp_agent, "_find_launcher", lambda: Path(executable))
    monkeypatch.setattr(omp_agent, "_resolve_omp_bin", lambda: executable)
    monkeypatch.setattr(omp_agent, "_select_omp_bin", lambda: None)
    monkeypatch.setattr(omp_agent, "_omp_supports_onboard", lambda _bin: True)
    monkeypatch.setenv("ASTRID_HOST_EXECUTION_PROFILE", "source")
    monkeypatch.setenv("ASTRID_SYSTEM_PROMPT", 'extra "quoted" guidance')
    monkeypatch.delenv("ASTRID_SYSTEM_PROMPT_FILE", raising=False)
    monkeypatch.setattr(_process.sys, "platform", "win32")
    for name in ("execvpe", "execvp", "execve"):
        monkeypatch.setattr(_process.os, name, lambda *_a: pytest.fail("Windows must wait for its child"))

    def run(argv, **kwargs):
        captured.update(argv=argv, kwargs=kwargs)
        signal.raise_signal(signal.SIGINT)
        return subprocess.CompletedProcess(argv, 23)

    monkeypatch.setattr(_process.subprocess, "run", run)
    message = 'inspect "this scene" together'
    args = ["--onboard"] if route == "onboard" else ["--mode=acp", message]
    previous_handler = signal.getsignal(signal.SIGINT)
    with pytest.raises(SystemExit) as exc:
        omp_agent.main(args)
    assert exc.value.code == 23
    assert captured["argv"][0] == executable
    assert captured["kwargs"] == {"env": None, "check": False}
    assert signal.getsignal(signal.SIGINT) is previous_handler
    if route == "onboard":
        assert captured["argv"] == [executable, "onboard"]
    else:
        assert captured["argv"][-2:] == ["--print", message]
        if route == "packaged":
            assert captured["argv"][:3] == [executable, "--system-prompt", omp_agent.ASTRID_SYSTEM_PROMPT]
        else:
            assert captured["argv"][:3] == [executable, "run", "astrid"]
        prompt = captured["argv"][captured["argv"].index("--append-system-prompt") + 1]
        assert 'extra "quoted" guidance' in prompt


@pytest.mark.parametrize("output,returncode,supported", [
    (b"detect-first provider onboarding", 0, True),
    (b"detect-first provider onboarding", 1, False),
    (b"Install optional Python dependencies", 0, False),
    (b"Unknown command: onboard", 0, False),
])
def test_onboard_checks_for_the_provider_setup_command(monkeypatch, output, returncode, supported):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, returncode, stdout=output, stderr=b"")

    monkeypatch.setattr(omp_agent.subprocess, "run", run)
    assert omp_agent._omp_supports_onboard("/selected/omp") is supported
    assert calls == [["/selected/omp", "onboard", "--help"]]


@pytest.mark.parametrize("help_flag", ["--help", "-h"])
def test_onboard_forwards_help_without_an_interactive_terminal(monkeypatch, help_flag):
    monkeypatch.setattr(omp_agent, "_resolve_omp_bin", lambda: "/selected/omp")
    monkeypatch.setattr(omp_agent, "_omp_supports_onboard", lambda _: True)
    calls = []
    monkeypatch.setattr(omp_agent, "replace_process", lambda argv: calls.append(argv))
    assert omp_agent.main(["--onboard", help_flag]) == 1
    assert calls == [["/selected/omp", "onboard", help_flag]]


@pytest.mark.parametrize("args", [[], ["--help"], ["--version"], ["help"],
                                  ["projects", "list", "--json"], ["agent", "--mode=acp"]])
def test_console_delegates_other_arguments_unchanged(monkeypatch, args):
    from astrid import console
    seen = []
    monkeypatch.setattr(omp_agent, "main", lambda argv: seen.append(argv) or 37)
    assert console.main(args) == 37
    assert seen == [args]


def test_console_normalizes_implicit_argv(monkeypatch):
    from astrid import console
    import sys
    seen = []
    monkeypatch.setattr(sys, "argv", ["astrid", "help", "--topic"])
    monkeypatch.setattr(omp_agent, "main", lambda argv: seen.append(argv) or 23)
    assert console.main() == 23
    assert seen == [["help", "--topic"]]


def test_console_engine_dispatch(monkeypatch):
    from astrid import console
    from astrid.core import engine_cli
    seen = []
    monkeypatch.setattr(engine_cli, "main", lambda argv: seen.append(argv) or 19)
    monkeypatch.setattr(omp_agent, "main", lambda argv: pytest.fail("OMP route"))
    assert console.main(["engines", "status", "--help"]) == 19
    assert seen == [["status", "--help"]]


def test_installed_entry_routes_packs_to_the_pack_cli(monkeypatch):
    """run-astrid execs `python -m astrid.omp_agent`, so `astrid packs add …` must route here too."""
    from astrid.core.pack import cli as pack_cli
    seen = []
    monkeypatch.setattr(pack_cli, "main", lambda argv: seen.append(argv) or 17)
    command = ["packs", "add", "https://github.com/banodoco/poms_packs", "--revision", "main",
               "--pack-id", "astrid_motion", "--subpath", "astrid_motion"]
    assert omp_agent.main(command) == 17
    assert seen == [command[1:]]


def test_installed_entry_routes_project_pack_to_the_element_cli(monkeypatch):
    """run-astrid execs `python -m astrid.omp_agent`, so `astrid project-pack admit …` must route here too."""
    from astrid.core.element import cli as element_cli
    seen = []
    monkeypatch.setattr(element_cli, "main", lambda argv: seen.append(argv) or 17)
    command = ["project-pack", "admit", "--realm", "realm-1", "--project", "project-1"]
    assert omp_agent.main(command) == 17
    assert seen == [command]


def test_installed_entry_routes_elements_to_the_element_cli(monkeypatch):
    """The element CLI's own `astrid elements …` family must reach it from the installed entry too."""
    from astrid.core.element import cli as element_cli
    seen = []
    monkeypatch.setattr(element_cli, "main", lambda argv: seen.append(argv) or 17)
    command = ["elements", "project-pack", "admit", "--realm", "realm-1", "--project", "project-1"]
    assert omp_agent.main(command) == 17
    assert seen == [command[1:]]


def test_element_route_argv_rules():
    from astrid.core.element.cli import route_argv
    assert route_argv(["elements", "are", "broken"]) is None
    assert route_argv(["elements"]) is None
    assert route_argv(["elements", "list", "--pack", "x"]) == ["list", "--pack", "x"]
    assert route_argv(["project-pack", "admit", "", "a b", "--", "x"]) == ["project-pack", "admit", "", "a b", "--", "x"]
    assert route_argv(["something"]) is None


def test_console_elements_routes_only_real_subcommands(monkeypatch):
    from astrid import console
    from astrid.core.element import cli as element_cli
    seen = []
    monkeypatch.setattr(element_cli, "main", lambda argv: seen.append(argv) or 23)
    monkeypatch.setattr(omp_agent, "main", lambda argv: ("agent", argv))
    assert console.main(["elements", "list", "--json"]) == 23
    assert seen == [["list", "--json"]]
    assert console.main(["elements", "are", "broken"]) == ("agent", ["elements", "are", "broken"])
    assert console.main(["elements"]) == ("agent", ["elements"])
    assert console.main(["project-pack", "admit", "", "a b", "--", "x"]) == 23
    assert seen[-1] == ["project-pack", "admit", "", "a b", "--", "x"]


def test_python_m_astrid_routes_project_pack_and_elements():
    import subprocess, sys
    for argv in (["project-pack", "--help"], ["elements", "list", "--help"]):
        r = subprocess.run([sys.executable, "-m", "astrid", *argv], capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, (argv, r.stdout, r.stderr)
        assert "unknown command" not in r.stderr


def test_console_project_pack_dispatch(monkeypatch):
    from astrid import console
    from astrid.core.element import cli as element_cli
    seen = []
    monkeypatch.setattr(element_cli, "main", lambda argv: seen.append(argv) or 19)
    monkeypatch.setattr(omp_agent, "main", lambda argv: pytest.fail("OMP route"))
    command = ["project-pack", "admit", "--realm", "realm-1", "--project", "project-1"]
    assert console.main(command) == 19
    assert seen == [command]


def test_installed_runner_execs_the_omp_agent_entry_that_routes_packs():
    from astrid.installer import launcher
    import inspect
    assert '"-m", "astrid.omp_agent"' in inspect.getsource(launcher)
