"""Singular pack names must point at the matching plural product family.

``timeline``, ``project``, ``task``, ``run`` and ``document`` are both
installed pack names and the singular of a product command family, so a
singular invocation falls through to the pack dispatcher. Its no-command
message must name the plural family command the user meant.
"""

from __future__ import annotations

import pytest

from astrid.core.gateway.hivemind import dispatch


def test_timeline_visualize_hint_names_timelines_visualize(capsys) -> None:
    code = dispatch("timeline", ["visualize", "tl-1", "--project", "p"])

    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert code == 2
    assert "astrid timelines" in combined
    assert "astrid timelines visualize" in combined


def test_timeline_no_args_hint_names_timelines(capsys) -> None:
    code = dispatch("timeline", [])

    captured = capsys.readouterr()
    assert code == 0
    assert "astrid timelines" in captured.out


def test_timeline_help_hint_names_timelines(capsys) -> None:
    code = dispatch("timeline", ["--help"])

    captured = capsys.readouterr()
    assert code == 0
    assert "astrid timelines" in captured.out


@pytest.mark.parametrize(
    ("pack", "args", "expected"),
    [
        ("project", ["list"], "astrid projects list"),
        ("task", ["list"], "astrid tasks list"),
        ("run", ["show", "run-1"], "astrid runs show"),
        ("document", ["list"], "astrid documents list"),
    ],
)
def test_other_singular_families_hint_at_plural(pack, args, expected, capsys) -> None:
    code = dispatch(pack, args)

    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert code == 2
    assert expected in combined


def test_unrelated_pack_gets_no_family_hint(capsys) -> None:
    code = dispatch("somepack", ["frobnicate"])

    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert code == 2
    assert "Did you mean" not in combined
    assert "astrid timelines" not in combined
