"""Plan 37 G5 — the CLI flags, ``generate land`` and the skill section's commands.

CPU only, against the in-process Runtime at the pinned commit, with the same
fake attached ComfyUI and stand-in generator as G4. The one ``generate`` applies
the whole destination; the CLI spells it as flags or as a ``--destination-json``
file, exits 4 when only the timeline step failed, and ``generate land`` retries
just that step, once. The last node runs the exact commands the generation
skill's "Say where the result goes" section shows.
"""
from __future__ import annotations

import json
import re
import shlex
import threading
from contextlib import contextmanager, nullcontext
from pathlib import Path

import pytest

from astrid.core.generation import cli
from astrid.core.generation.destination import parse as parse_destination
from tests.core.generation.test_generate_target_journey import (  # noqa: F401
    loopback_comfy as comfy_loopback,
)
from tests.sdk.test_generate_destination import (  # noqa: F401
    TIMELINE,
    _clips,
    _Generator,
    _place,
    _seed_generation,
    _shorten,
    rt as rt,
)

pytestmark = pytest.mark.integration

SKILL = Path(__file__).resolve().parents[3] / "astrid" / "packs" / "generation" / "docs" / "SKILL.md"
SECTION = "## Say where the result goes"
LAUNCHER = '"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid"'
FLAG_FORM = ["--variant-of", "gen-1:var-2", "--promote",
             "--timeline", "film", "--track", "V1", "--at", "2.5", "--for", "4"]
JSON_FORM = {"variant_of": {"generation_id": "gen-1", "variant_id": "var-2"},
             "primary": "promote",
             "timeline": {"timeline": "film", "track": "V1", "at": 2.5, "for": 4.0}}


class _ResultGenerator(_Generator):
    """G4's stand-in generator, settling outputs in the role real executors declare.

    The Runtime stamps a managed manifest row's ``role`` from the settlement
    output, and local delivery exports only ``result`` rows, so this is the shape
    the CLI delivers.
    """

    def _settlement(self, attempt: dict) -> dict:
        settlement = super()._settlement(attempt)
        for output in settlement["outputs"]:
            output["role"] = "result"
        return settlement


@contextmanager
def _generator(rt, **kwargs):
    """Run the stand-in generator for the duration of one call."""
    generator = _ResultGenerator(rt, **kwargs)
    thread = threading.Thread(target=generator.run, daemon=True)
    thread.start()
    try:
        yield generator
    finally:
        generator.stop.set()
        thread.join(timeout=30)
        assert not thread.is_alive()
    if generator.failure is not None:
        raise generator.failure


def _client(rt, monkeypatch):
    """The CLI's one Runtime connection, bound to this test's in-process client."""
    monkeypatch.setattr(cli, "_open_client", lambda: nullcontext(rt.client))


def _variant_of(source):
    return f"{source['generation_id']}:{source['variant_id']}"


def _task_id_from(out: str) -> str:
    match = re.search(r"retry: astrid generate land (\S+) --timeline", out)
    assert match, out
    return match.group(1)


def _variant_id_from(out: str) -> str:
    match = re.search(r"destination: saved generation \S+, variant (\S+) ", out)
    assert match, out
    return match.group(1)


def _failed_generate(rt, tmp_path, monkeypatch, capsys):
    """Run the CLI's image command whose placement is refused mid-run.

    Returns ``(exit_code, stdout, task_id, generation_id, variant_id)``; the
    generation is kept even though the placement is not.
    """
    _client(rt, monkeypatch)
    source = _seed_generation(rt, slug="cli-source")
    seeded = _place(rt, slug="cli-room", on=0.0, duration=5.0)
    clip_id = _clips(rt, seeded["data"]["accepted_revision_id"])[0]["id"]
    with _generator(rt) as generator:
        generator.before_settle = lambda attempt: _shorten(rt, clip_id)
        code = cli.main(["image", "--entry", "z-image", "--prompt", "one boat",
                         "--placement", "auto", "--project", rt.project,
                         "--out", str(tmp_path / "out"),
                         "--variant-of", _variant_of(source),
                         "--timeline", TIMELINE, "--track", "V1", "--at", "2.0"])
    out = capsys.readouterr().out
    return code, out, _task_id_from(out), source["generation_id"], _variant_id_from(out)


def test_cli_flags_and_json_parse_to_the_same_destination(tmp_path):
    """G5 — every generate command reads the flags and the JSON file as one destination."""
    document = tmp_path / "destination.json"
    document.write_text(json.dumps(JSON_FORM), encoding="utf-8")
    for command, extra in (("image", []), ("video", []), ("audio", ["--mode", "music"]),
                           ("workflow", ["clip.py"])):
        parser = cli._parser()
        from_flags = cli._destination_value(parser.parse_args([command, *extra, *FLAG_FORM]), parser)
        from_json = cli._destination_value(
            parser.parse_args([command, *extra, "--destination-json", str(document)]), parser)
        assert from_flags == from_json == JSON_FORM, command
        # Both resolve through Destination.parse to the same typed value.
        assert parse_destination(from_flags) == parse_destination(from_json)
        # A bare generation id is the one-variant spelling.
        bare = cli._destination_value(parser.parse_args([command, *extra, "--variant-of", "gen-1"]), parser)
        assert bare == {"variant_of": "gen-1"}
        # The JSON file is exclusive with the flag form.
        with pytest.raises(SystemExit):
            cli._destination_value(
                parser.parse_args([command, *extra, "--destination-json", str(document), "--promote"]),
                parser)


def test_cli_partial_failure_exit_code_and_retry_line(rt, tmp_path, monkeypatch, capsys):
    """G5 — a refused placement keeps the generation, exits 4, and names the retry."""
    code, out, task_id, generation_id, variant_id = _failed_generate(rt, tmp_path, monkeypatch, capsys)
    assert code == 4, out
    assert "destination: timeline placement failed (time_out_of_range)" in out
    assert f"saved generation {generation_id}, variant {variant_id}" in out
    assert f"retry: astrid generate land {task_id} --timeline {TIMELINE} --track V1 --at 2.0" in out

    # The generation kept its appended variant; the timeline gained no clip.
    variants = rt.service.list_variants(generation_id)["items"]
    assert variant_id in [row["variant_id"] for row in variants]
    head = rt.service.get_project_timeline(rt.project, TIMELINE)["head_revision_id"]
    assert all(clip.get("asset") != variant_id for clip in _clips(rt, head))


def test_land_is_idempotent(rt, tmp_path, monkeypatch, capsys):
    """G5 — ``generate land`` places the kept variant once, and never twice."""
    code, out, task_id, _, variant_id = _failed_generate(rt, tmp_path, monkeypatch, capsys)
    assert code == 4, out

    # Still no room at T: the retry writes nothing and still exits 4.
    assert cli.main(["land", task_id, "--timeline", TIMELINE, "--track", "V1", "--at", "2.0"]) == 4
    head = rt.service.get_project_timeline(rt.project, TIMELINE)["head_revision_id"]
    assert all(clip.get("asset") != variant_id for clip in _clips(rt, head))

    # Give the timeline room past T, then retry: one clip, one clip id.
    _place(rt, slug="land-room", on=10.0, duration=5.0, track="V2")
    assert cli.main(["land", task_id, "--timeline", TIMELINE, "--track", "V1", "--at", "2.0"]) == 0
    placed = capsys.readouterr().out
    assert "destination: placed clip" in placed
    head = rt.service.get_project_timeline(rt.project, TIMELINE)["head_revision_id"]
    landed = [clip for clip in _clips(rt, head) if clip.get("asset") == variant_id]
    assert len(landed) == 1, landed

    assert cli.main(["land", task_id, "--timeline", TIMELINE, "--track", "V1", "--at", "2.0"]) == 0
    capsys.readouterr()
    head = rt.service.get_project_timeline(rt.project, TIMELINE)["head_revision_id"]
    assert [clip["id"] for clip in _clips(rt, head)
            if clip.get("asset") == variant_id] == [landed[0]["id"]]


def _section_commands() -> list[list[str]]:
    """The launcher commands the skill section shows, as argv lists."""
    text = SKILL.read_text(encoding="utf-8")
    start = text.index(SECTION)
    rest = text[start + len(SECTION):]
    end = rest.find("\n## ")
    section = rest if end == -1 else rest[:end]
    commands = []
    for block in section.split("```sh")[1:]:
        body = block.split("```", 1)[0]
        for line in body.replace("\\\n", " ").splitlines():
            line = line.strip()
            if not line.startswith(LAUNCHER):
                continue
            tokens = shlex.split(line)
            assert tokens[0] == LAUNCHER.strip('"') and tokens[1] == "generate", tokens
            commands.append(tokens[2:])
    assert len(commands) == 2, commands
    return commands


def _substitute(argv: list[str], values: dict[str, str]) -> list[str]:
    return [values.get(token, token) for token in argv]


def test_skill_section_commands_run(rt, tmp_path, monkeypatch, capsys):
    """G5 — every command in the skill section runs, on the fake executor, as written."""
    _client(rt, monkeypatch)
    # The section's commands name no --project: the workspace's own selection is
    # what a reader would have, so the test selects one too.
    assert rt.client.projects.select(rt.project, idempotency_key="g5-skill-select").ok
    source = _seed_generation(rt, slug="skill-source")
    # Room past the section's T, so its placement and its retry both fit.
    _place(rt, slug="skill-room", on=15.0, duration=5.0)

    generate_argv, land_argv = _section_commands()
    with _generator(rt):
        code = cli.main(_substitute(generate_argv, {"GEN": source["generation_id"], "TL": TIMELINE}))
    out = capsys.readouterr().out
    assert code == 0, out
    variants = rt.service.list_variants(source["generation_id"])["items"]
    appended = next(row for row in variants
                    if row["metadata"].get("source_variant_id") == source["variant_id"])
    assert [row["variant_id"] for row in variants if row["metadata"].get("is_primary") is True] \
        == [appended["variant_id"]]
    head = rt.service.get_project_timeline(rt.project, TIMELINE)["head_revision_id"]
    placed = [clip for clip in _clips(rt, head) if clip.get("asset") == appended["variant_id"]]
    assert len(placed) == 1, placed

    # The section's retry command runs as written, against the settled task, and
    # replays the same clip rather than adding one.
    assert cli.main(_substitute(land_argv, {"TASK_ID": _task_for_variant(rt, appended["variant_id"]),
                                            "TL": TIMELINE})) == 0
    assert "destination: placed clip" in capsys.readouterr().out
    head = rt.service.get_project_timeline(rt.project, TIMELINE)["head_revision_id"]
    assert [clip["id"] for clip in _clips(rt, head)
            if clip.get("asset") == appended["variant_id"]] == [placed[0]["id"]]


def _task_for_variant(rt, variant_id: str) -> str:
    """The settled task that appended *variant_id*."""
    for task in rt.service.list_project_tasks(rt.project)["items"]:
        result = task.get("result") or {}
        appended = result.get("generation_variant") or {}
        if appended.get("variant_id") == variant_id:
            return task["task_id"]
    raise AssertionError(f"no settled task appended {variant_id}")

