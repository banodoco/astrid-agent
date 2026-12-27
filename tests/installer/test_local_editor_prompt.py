"""A product-owned terminal may select one exact SDK row. The terminal is not authentication."""
import os
from types import SimpleNamespace

import pytest

from astrid.installer import local_editor
from runtime_protocol.local_reference_host import LocalEditorChoice

pytestmark = pytest.mark.skipif(os.name != "posix", reason="No controlling POSIX terminal")


@pytest.fixture
def rows():
    return (LocalEditorChoice("actor", "realm", "project", "a\n\x1b[31m"),
            LocalEditorChoice("actor", "realm", "project", "b"))


@pytest.fixture
def tty(monkeypatch):
    import termios

    state = SimpleNamespace(printed=[], closed=[], fg=12, answer=b"APPROVE 2\n",
                            queued=False, timeout=False, canonical=True, read=[])
    def open_tty(path, flags):
        assert path == "/dev/tty" and flags & os.O_CLOEXEC and flags & os.O_NOCTTY
        return 91
    monkeypatch.setattr(local_editor, "os", SimpleNamespace(
        name="posix", O_RDWR=os.O_RDWR, O_CLOEXEC=os.O_CLOEXEC, O_NOCTTY=os.O_NOCTTY,
        open=open_tty, isatty=lambda fd: fd == 91, tcgetpgrp=lambda fd: state.fg, getpgrp=lambda: 12,
        read=lambda fd, n: state.read.append(fd) or state.answer,
        write=lambda fd, data: state.printed.append(data) or len(data), close=state.closed.append))
    monkeypatch.setattr(termios, "tcgetattr", lambda fd: [0, 0, 0, termios.ICANON if state.canonical else 0])
    def readable(fds, write, err, duration):
        assert fds == [91] and duration in {0, 60}
        ready = state.queued if duration == 0 else not state.timeout
        return (fds if ready else [], [], [])
    monkeypatch.setattr(local_editor, "select", SimpleNamespace(select=readable))
    return state


def test_only_the_original_row_is_returned(tty, rows):
    assert local_editor.approve_local_editor(rows) is rows[1]
    assert tty.read == [91] and tty.closed == [91]
    prompt, = tty.printed
    assert b'"a\\n\\u001b[31m"' in prompt and b'\x1b' not in prompt
    assert b'actor' in prompt and b'realm' in prompt and b'project' in prompt


@pytest.mark.parametrize("answer", [b"", b"\n", b"2\n", b"APPROVE 3\n", b"APPROVE 0\n",
                                    b"approve 1\n", b"APPROVE 1", b"APPROVE 2\nextra\n"])
def test_decline_malformed_or_ambiguous_never_selects(tty, rows, answer):
    tty.answer = answer
    assert local_editor.approve_local_editor(rows) is None
    assert tty.closed == [91]


@pytest.mark.parametrize("key, value", [("queued", True), ("fg", 44), ("canonical", False), ("timeout", True)])
def test_requires_foreground_canonical_and_new_answer(tty, rows, key, value):
    setattr(tty, key, value)
    assert local_editor.approve_local_editor(rows) is None
    assert tty.read == [] and tty.closed == [91]


def test_empty_mixed_or_reconstructed_rows_are_rejected_before_display(tty, rows):
    assert local_editor.approve_local_editor(()) is None
    assert local_editor.approve_local_editor(({"timeline_id": "b"},)) is None
    assert local_editor.approve_local_editor((*rows, LocalEditorChoice("other", "realm", "project", "c"))) is None
    assert not tty.printed and not tty.read


def test_absent_terminal_never_falls_back_to_input(tty, rows, monkeypatch):
    def unavailable(*_):
        raise OSError("no controlling terminal")
    monkeypatch.setattr(local_editor.os, "open", unavailable)
    assert local_editor.approve_local_editor(rows) is None
    assert not tty.printed and not tty.read
