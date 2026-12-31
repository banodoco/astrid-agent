"""The Recorder's agent guide: declared by the pack, found by discovery, and true.

Two failures this test exists for. A guide a pack declares but discovery cannot
find is a guide no agent ever reads, so the manifest and the discovery scan are
held against each other, path for path. A guide that sends an agent to a command
or a tool that does not exist — or to the right command with a flag it does not
take — is worse than no guide at all, so every `astrid documents ...` line and
every `documents_...` tool the guide names is looked up in the command surface
the runtime actually builds (`family_parsers`, which is also what the MCP server
derives its tools from), and the options the guide gives are checked against the
ones those commands really take.

The last test pins the one promise this version must not make: the Recorder has
no recording yet, and the guide has to say so. RP-12 adds recording and changes
that sentence; when it does, this test changes with it.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from astrid.core.cli.domain_product import family_parsers
from astrid.mcp_server import build_tools
from astrid.skills import discovery

ROOT = Path(__file__).resolve().parents[3]
PACK = ROOT / "astrid" / "packs" / "recorder"
GUIDE = PACK / "docs" / "SKILL.md"

CLI_LINE = re.compile(r"^astrid documents (?P<verb>[a-z]+)(?P<rest>.*)$", re.MULTILINE)
FLAG = re.compile(r"--[a-z][a-z0-9-]*")
TOOL_NAME = re.compile(r"\bdocuments_[a-z]+\b")


def manifest() -> dict:
    return yaml.safe_load((PACK / "pack.yaml").read_text(encoding="utf-8")) or {}


def guide_text() -> str:
    return GUIDE.read_text(encoding="utf-8")


def documents_tools() -> dict[str, dict]:
    """Every `astrid documents ...` command, as the MCP server builds it from the CLI."""
    return {name: tool for name, tool in build_tools().items() if tool["path"][0] == "documents"}


def test_pack_declares_a_guide_in_a_file_that_exists() -> None:
    declared = manifest().get("documentation")

    assert declared == {"kind": "skill", "path": "docs/SKILL.md"}
    assert GUIDE.is_file(), f"{GUIDE} is declared but not there"


def test_discovery_finds_the_recorder_guide() -> None:
    descriptor = discovery.get("recorder")

    assert descriptor.pack_id == "recorder"
    assert descriptor.name == "recorder"
    assert descriptor.description.strip() != ""
    assert descriptor.skill_md.resolve() == GUIDE.resolve()
    assert descriptor in discovery.list_skills()
    assert [problem for problem in discovery.discovery_problems() if "recorder" in problem] == []


def test_every_command_the_guide_names_exists_with_the_options_it_gives() -> None:
    tools = documents_tools()
    verbs = {name.split("_", 1)[1] for name in tools}
    lines = CLI_LINE.findall(guide_text())

    assert lines, "the guide tells the agent to run no document command at all"
    for verb, rest in lines:
        assert verb in verbs, f"the guide runs `astrid documents {verb}`, which does not exist"
        tool = tools[f"documents_{verb}"]
        takes = {arg["option"] for arg in tool["args"] if arg["option"]}
        # `--json` belongs to every command, so the MCP server keeps it out of the
        # per-tool arguments and records only that the command takes it.
        if tool["json"]:
            takes.add("--json")
        for flag in FLAG.findall(rest):
            assert flag in takes, f"the guide passes {flag} to `astrid documents {verb}`, which does not take it"


def test_every_tool_the_guide_names_exists() -> None:
    named = set(TOOL_NAME.findall(guide_text()))
    tools = documents_tools()

    assert named, "the guide names no MCP tool"
    assert named <= set(tools), f"the guide names tools that do not exist: {sorted(named - set(tools))}"


def test_the_guide_says_recording_is_the_persons_and_where_their_takes_live() -> None:
    said = " ".join(guide_text().lower().split())

    assert "recording exists" in said
    # A take on the device is invisible; one added to Astrid is a recorder.take document the agent may read.
    assert "a take that is only on their device is invisible to you" in said
    assert "add to astrid" in said
    assert "--kind recorder.take" in said
    # What a clip's app.recorder reference means, and that the agent does not place takes.
    assert "app.recorder.take_id" in said
    assert "you do not place takes" in said
    # The agent starts nothing and claims nothing about a take it cannot see.
    assert "never start a recording for them" in said
    assert "never say a take exists" in said
    # The words it must leave alone while a take is being read.
    assert "make no changes to the words of the cards being read" in said
    assert "recording a pickup never marks it recorded" in said
