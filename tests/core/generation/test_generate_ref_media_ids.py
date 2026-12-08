"""``generate --ref`` accepts media ids (parse level); a real local file stays a path."""

from __future__ import annotations

import pytest

from astrid.core.generation.cli import _parse_codex_ref

FULL = "sha256:" + "ab" * 32


def test_full_digest_forms_are_digest_descriptors():
    assert _parse_codex_ref(FULL) == {"digest": FULL, "role": "additional reference"}
    assert _parse_codex_ref("ab" * 32) == {"digest": FULL, "role": "additional reference"}


@pytest.mark.parametrize("text", ["abcdef12", "sha256:abcdef12", "run:r1", "run:r1/image#1", "task:t1/image", "ref:Presenter#1"])
def test_ids_and_handles_are_carried_for_resolution(text):
    assert _parse_codex_ref(text) == {"handle": text, "role": "additional reference"}


def test_role_annotation_still_parses():
    assert _parse_codex_ref("abcdef12 role=the hero") == {"handle": "abcdef12", "role": "the hero"}


def test_a_missing_path_is_still_a_path(tmp_path):
    missing = str(tmp_path / "nope.png")
    assert _parse_codex_ref(missing) == {"path": missing, "role": "additional reference"}
    assert _parse_codex_ref("pictures/cat.png") == {"path": "pictures/cat.png", "role": "additional reference"}


def test_an_existing_non_hex_file_named_like_a_handle_is_a_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "run:r1").write_bytes(b"x")
    assert _parse_codex_ref("run:r1")["path"].endswith("run:r1")


def test_a_bare_hex_name_that_is_also_a_file_is_refused_not_guessed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "abcdef12").write_bytes(b"x")
    with pytest.raises(ValueError, match=r"\./abcdef12"):
        _parse_codex_ref("abcdef12")
    assert _parse_codex_ref("./abcdef12")["path"].endswith("abcdef12")


def test_a_bare_64_hex_is_always_a_digest_even_beside_a_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ("ab" * 32)).write_bytes(b"x")
    assert _parse_codex_ref("ab" * 32)["digest"] == FULL
