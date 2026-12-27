"""One private loss channel per locally approved graphical instance."""
import json
import os
import subprocess
import sys
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest
from runtime_protocol.local_reference_host import LocalEditorChoice, ManagedLocalEditorPicker

from astrid.installer import supervised_local_editor as window

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux local graphical seat only")
SEAT = ("7", "seat0")


@pytest.mark.parametrize("change", [
    {}, {"User": "-1"}, {"Active": "no"}, {"Remote": "yes"}, {"LockedHint": "yes"},
    {"Type": "tty"}, {"Class": "manager"}, {"Seat": ""}, {"Id": ""}, {"Active": "yes\nActive=yes"},
    {"Active": "yes\nbad-line"},
])
def test_local_session_requires_every_check(monkeypatch, change):
    def loginctl(argv, **kwargs):
        assert argv[:4] == ["/usr/bin/loginctl", "--no-pager", "show-session", "self"]
        assert kwargs["env"] == {"LANG": "C", "PATH": "/usr/bin:/bin"}
        assert kwargs["stdin"] == subprocess.DEVNULL and kwargs["check"] and kwargs["timeout"] == 1
        data = dict(Id="7", Seat="seat0", Class="user", User=str(os.getuid()), Type="wayland",
                    Active="yes", Remote="no", LockedHint="no")
        assert set(argv[4:]) == {"--property=" + name for name in data}
        data.update(change)
        return SimpleNamespace(stdout="\n".join(f"{k}={v}" for k, v in data.items()).encode())

    monkeypatch.setattr(subprocess, "run", loginctl)
    assert window._desktop() == (None if change else SEAT)


def test_missing_session_manager_denies(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", missing)
    assert window._desktop() is None


@pytest.fixture
def installation(tmp_path, monkeypatch):
    root = tmp_path / "astrid"
    version = root / "versions" / "v1"
    version.mkdir(parents=True)
    (tmp_path / "install-mode.json").write_text(json.dumps({"schema_version": 1, "mode": "local"}))
    flags = SimpleNamespace(utf8_mode=True, isolated=True)
    monkeypatch.setattr(window, "sys", SimpleNamespace(prefix=str(version / "py"), flags=flags, platform="linux"))
    monkeypatch.setattr(window, "__file__", str(version / "agent" / "astrid" / "installer" / "supervised_local_editor.py"))
    monkeypatch.setattr(window.local_editor, "__file__", str(version / "agent" / "astrid" / "installer" / "local_editor.py"))
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(os, "environ", {})
    assert window._installation() == root
    return root


@pytest.mark.parametrize("key", [
    "SSH_TTY", "SSH_CLIENT", "SSH_CONNECTION", "CI", "ASTRID_INSTALL_CUSTODY",
    "ASTRID_APP_LOOPBACK_ORIGIN", "ASTRID_APP_PAIRED_RELAY_ORIGIN",
])
def test_remote_unattended_and_update_paths_are_closed(installation, monkeypatch, key):
    monkeypatch.setenv(key, "present")
    with pytest.raises(ValueError):
        window._installation()


@pytest.mark.parametrize("mode", [None, "remote", "paired", "hosted"])
def test_mode_mismatch_is_closed(installation, mode):
    marker = installation.parent / "install-mode.json"
    if mode is None:
        marker.unlink()
    else:
        marker.write_text(json.dumps({"schema_version": 1, "mode": mode}))
    with pytest.raises(ValueError):
        window._installation()


@pytest.fixture
def terminal(monkeypatch):
    master, tty = os.openpty()
    state = SimpleNamespace(tty=tty, master=master, seat=SEAT, foreground=True)
    monkeypatch.setattr(window, "_desktop", lambda: state.seat)
    monkeypatch.setattr(window, "_foreground", lambda fd: state.foreground)
    try:
        yield state
    finally:
        if state.master is not None:
            os.close(state.master)
        os.close(tty)


def picker():
    return ManagedLocalEditorPicker(lambda _: None, lambda _: nullcontext())


@pytest.mark.parametrize("event", ["disconnect", "data", "tty", "foreground", "desktop", "normal", "failure"])
def test_window_retirement_before_cleanup_only_for_this_generation(terminal, event):
    owner = picker()
    metadata, closed, writers = {}, [], []

    @contextmanager
    def present(view, writer):
        assert view is metadata and not os.get_inheritable(writer)
        with os.fdopen(os.dup(writer), "wb", buffering=0) as channel:
            writers.append(channel)
            try:
                yield
            finally:
                closed.append(owner.retired)

    with pytest.raises(RuntimeError) if event == "failure" else nullcontext():
        with window._lifetime(owner, present, metadata, terminal.tty, SEAT):
            assert not owner.retired
            if event == "disconnect":
                writers[0].close()
            elif event == "data":
                writers[0].write(b"APPROVE 1\n")
            elif event == "tty":
                os.close(terminal.master)
                terminal.master = None
            elif event == "foreground":
                terminal.foreground = False
            elif event == "desktop":
                terminal.seat = ("8", "seat0")
            elif event == "failure":
                raise RuntimeError("owner stopped")
            if event != "normal":
                assert owner._retired.wait(4)
    assert closed == [True] and writers[0].closed


def test_window_loss_is_private_to_one_generation(terminal):
    one, two = picker(), picker()
    channels = []

    @contextmanager
    def present(view, writer):
        with os.fdopen(os.dup(writer), "wb") as channel:
            channels.append(channel)
            yield

    with window._lifetime(one, present, {}, terminal.tty, SEAT):
        with window._lifetime(two, present, {}, terminal.tty, SEAT):
            channels[0].close()
            assert one._retired.wait(1)
            assert not two.retired
            channels[1].close()
            assert two._retired.wait(1)


def test_crashed_presenter_has_no_last_message(terminal):
    owner = picker()
    children = []

    @contextmanager
    def present(view, writer):
        with subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"],
                              pass_fds=(writer,), stdin=subprocess.PIPE, env={}) as child:
            children.append(child)
            yield

    with window._lifetime(owner, present, {}, terminal.tty, SEAT):
        child, = children
        assert not owner.retired and child.poll() is None
        child.kill()
        child.wait(timeout=5)
        assert owner._retired.wait(1)


@pytest.mark.parametrize("invalid", ["before", "after", "no-holder", "data", "seat-loss", "tty-loss"])
def test_no_stale_or_invalid_view(terminal, invalid):
    owner = picker()
    if invalid == "before":
        owner.retire()

    @contextmanager
    def present(view, writer):
        if invalid == "before":
            pytest.fail("already retired")
        with os.fdopen(os.dup(writer), "wb", buffering=0) as channel:
            if invalid == "no-holder":
                channel.close()
            elif invalid == "data":
                channel.write(b"ignored")
            elif invalid == "seat-loss":
                terminal.seat = None
            elif invalid == "tty-loss":
                terminal.foreground = False
            elif invalid == "after":
                owner.retire()
            yield

    with pytest.raises(ValueError):
        with window._lifetime(owner, present, {}, terminal.tty, SEAT):
            pytest.fail("unsafe view admitted")
    assert owner.retired


@pytest.mark.parametrize("action", ["accept", "decline", "changed"])
def test_only_the_original_live_row_in_a_local_launch(installation, terminal, monkeypatch, action):
    rows = (LocalEditorChoice("actor", "realm", "project", "one"),
            LocalEditorChoice("actor", "realm", "project", "two"))
    launches = []

    def prompt(offered):
        assert offered is rows
        if action == "changed":
            terminal.seat = None
        return None if action == "decline" else offered[1]

    def admit(root, argv, *, local_editor):
        assert root == installation and argv == ["--hosted-origin", "off"]
        assert type(local_editor) is ManagedLocalEditorPicker
        launches.append(local_editor.approve(rows))

    monkeypatch.setattr(window.local_editor, "approve_local_editor", prompt)
    monkeypatch.setattr(window.foreground, "launch", admit)
    old_open = os.open
    monkeypatch.setattr(os, "open", lambda path, *args, **kw: os.dup(terminal.tty) if path == "/dev/tty" else old_open(path, *args, **kw))
    window.launch_local_window(lambda *_: pytest.fail("unexpected presentation"))
    assert len(launches) == 1 and launches[0] is (rows[1] if action == "accept" else None)


@pytest.mark.parametrize("reason", [
    "unselected", "mode-type", "other-os", "root", "isolated", "utf8", "tty", "seat", "missing-view",
])
def test_unqualified_start_never_enters_foreground(installation, terminal, monkeypatch, reason):
    def unexpected(*args, **kwargs):
        pytest.fail("unqualified launch")

    monkeypatch.setattr(window.foreground, "launch", unexpected)
    old_open = os.open
    monkeypatch.setattr(os, "open", lambda path, *args, **kw: os.dup(terminal.tty) if path == "/dev/tty" else old_open(path, *args, **kw))
    if reason == "unselected":
        monkeypatch.setattr(window.local_editor, "__file__", str(installation / "old.py"))
    elif reason == "mode-type":
        (installation.parent / "install-mode.json").write_text(json.dumps({"schema_version": True, "mode": "local"}))
    elif reason == "other-os":
        window.sys.platform = "win32"
    elif reason == "root":
        monkeypatch.setattr(os, "getuid", lambda: 0)
        monkeypatch.setattr(os, "geteuid", lambda: 0)
    elif reason == "isolated":
        window.sys.flags.isolated = False
    elif reason == "utf8":
        window.sys.flags.utf8_mode = False
    elif reason == "tty":
        terminal.foreground = False
    elif reason == "seat":
        terminal.seat = None
    with pytest.raises(ValueError):
        window.launch_local_window(None if reason == "missing-view" else unexpected)


def test_failed_presenter_releases_borrowed_descriptor(terminal):
    owner = picker()
    writers = []

    @contextmanager
    def present(view, writer):
        writers.append(writer)
        raise ValueError("unavailable")
        yield

    with pytest.raises(ValueError, match="unavailable"):
        with window._lifetime(owner, present, {}, terminal.tty, SEAT):
            pytest.fail("unavailable view admitted")
    assert owner.retired
    with pytest.raises(OSError):
        os.fstat(writers[0])
