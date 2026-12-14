"""Use qualified PATH media tools or the pinned archive, with recorded selection."""

import os
import shutil
import ssl
import subprocess
import sys
from pathlib import Path

import pytest

from astrid.installer import tools

TARGET = "windows-x64" if sys.platform == "win32" else "linux-x64"
EXE_SUFFIX = ".exe" if sys.platform == "win32" else ""


def manifest():
    value = {"tools": {
        name: {"version": version, "assets": {TARGET: {"url": f"https://example.invalid/{name}.zip"}}}
        for name, version in (("bun", "1.3.14"), ("node", "20.19.4"), ("ffmpeg", "7.0.2"))
    }}
    value["tools"]["omp"] = {"source": tools.DEFAULT_OMP_SOURCE}
    return value


REPOSITORY_BAD_INPUTS = (
    "https://user%3AFAKE_SECRET%40example.invalid/l.git",
    "https://[::1]/l.git", "https://127.0.0.1/l.git", "https://git\nhub.com/l.git",
    "https://github.com/l.git//", " https://github.com/l.git", "https://github.com/l.git ",
    "HTTPS://github.com/l.git", "https://github.com/l.git?", "https://github.com/l.git#",
    "https://github.com:/l.git", "https://github.com/a\\b", pytest.param("https://github.com/" + "a" * 10000, id="oversized-10000-repository"),
)


@pytest.mark.parametrize("value", REPOSITORY_BAD_INPUTS)
def test_repository_identity_rejects_malformed_public_urls(value):
    from astrid.packs.runpod import managed_sources

    assert tools.repository_identity(value) is None, repr(value)
    assert managed_sources._repository_identity(value) is None, repr(value)
    with pytest.raises(ValueError, match="repository") as caught:
        tools.validate_manifest({"schema_version": 1, "lifecycle": {
            "repo": value, "sha": "a" * 40, "version": "0.3.1.dev0"}})
    assert "FAKE_SECRET" not in str(caught.value)


def test_repository_identity_copies_are_identical():
    from astrid.packs.runpod import managed_sources

    assert [tools.repository_identity(value) for value in REPOSITORY_BAD_INPUTS] == [
        managed_sources._repository_identity(value) for value in REPOSITORY_BAD_INPUTS]
    assert tools.repository_identity("https://GITHUB.com/a/b.git/") == ("github.com", "/a/b.git")
    assert tools.repository_identity("https://github.com/a/b.git") != tools.repository_identity(
        "https://github.com/a/b")


def test_download_sends_astrid_user_agent(tmp_path, monkeypatch):
    import io

    requests = []

    class Response(io.BytesIO):
        pass

    def urlopen(request, *, timeout, context):
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname is True
        requests.append((request, timeout))
        return Response(b"archive bytes")

    monkeypatch.setattr(tools.urllib.request, "urlopen", urlopen)
    target = tmp_path / "archive.zip"

    tools.download("https://example.invalid/archive.zip", target)

    assert requests[0][0].get_header("User-agent") == f"astrid-installer/{tools.ASTRID_VERSION}"
    assert requests[0][1] == 120
    assert target.read_bytes() == b"archive bytes"


def media_binary(directory, name):
    directory.mkdir(parents=True, exist_ok=True)
    executable = directory / (name + EXE_SUFFIX)
    executable.write_bytes(b"test executable")
    executable.chmod(0o755)
    return executable


def harness(tmp_path, monkeypatch, *, availability="qualified"):
    existing = tmp_path / "existing media"
    other = tmp_path / "unrelated path"
    other.mkdir()
    ffmpeg = media_binary(existing, "ffmpeg") if availability != "missing" else None
    ffprobe = media_binary(existing / "probe", "ffprobe") if availability not in {"missing", "missing_ffprobe"} else None
    if sys.platform == "win32":
        monkeypatch.setenv("PATHEXT", ".exe")
    monkeypatch.setenv("PATH", os.pathsep.join((str(existing), str(existing / "probe"), str(other))))
    root = tmp_path / "installed tools"
    downloads, calls = [], []

    def fetch(url, destination, **_kwargs):
        downloads.append(url)
        name = destination.name
        media_binary(destination / "bundle", name)
        if name == "ffmpeg":
            media_binary(destination / "bundle", "ffprobe")

    def run(argv, *, extra_env=None, timeout=None):
        executable, *args = [str(value) for value in argv]
        calls.append((executable, args))
        if args == ["--version"]:
            return "1.3.14" if Path(executable).stem == "bun" else "v20.19.4"
        host = executable in {str(ffmpeg), str(ffprobe)}
        if host and availability == "broken_ffprobe" and executable == str(ffprobe):
            raise subprocess.CalledProcessError(1, executable)
        if args == ["-version"]:
            name = Path(executable).stem
            if host and availability == "unidentifiable":
                return "unknown tool"
            return f"{name} version {'6.1.2-system' if host else '7.0.2-static'} Copyright test"
        if args == ["-hide_banner", "-encoders"]:
            encoders = tools.ENCODERS - ({"libopus"} if host and availability == "missing_encoder" else set())
            return "\n".join(f" V..... {name} encoder" for name in encoders)
        if args == ["-hide_banner", "-filters"]:
            filters = tools.FILTERS - ({"loudnorm"} if host and availability == "missing_filter" else set())
            return "\n".join(f" ... {name} filter" for name in filters)
        raise AssertionError(f"Unexpected tool invocation: {argv}")

    monkeypatch.setattr(tools, "fetch_archive", fetch)
    # These cases isolate media selection; the source recipe has dedicated
    # source/lock/ABI/launcher tests.
    def omp_source(_selected, _root, _run, env, **_kwargs):
        media_binary(Path(env["BUN_INSTALL_BIN"]), "omp")

    monkeypatch.setattr(tools, "_install_omp_package", omp_source)
    return root, ffmpeg, ffprobe, other, downloads, calls, run


def test_qualified_path_media_tools_are_selected_and_recorded(tmp_path, monkeypatch):
    root, ffmpeg, ffprobe, other, downloads, calls, run = harness(tmp_path, monkeypatch)

    env = tools.install_tools(manifest(), root, TARGET, run)

    assert downloads == ["https://example.invalid/bun.zip", "https://example.invalid/node.zip"]
    assert env["ASTRID_FFMPEG_EXECUTABLE"] == str(ffmpeg)
    assert env["ASTRID_FFPROBE_EXECUTABLE"] == str(ffprobe)
    assert env["ASTRID_INSTALL_FFMPEG_SOURCE"] == "path"
    assert env["ASTRID_INSTALL_FFMPEG_VERSION"] == "6.1.2-system"
    assert env["ASTRID_INSTALL_FFPROBE_VERSION"] == "6.1.2-system"
    path = env["PATH"].split(os.pathsep)
    assert str(ffmpeg.parent) in path and str(ffprobe.parent) in path
    assert shutil.which("ffmpeg", path=env["PATH"]) == str(ffmpeg)
    assert shutil.which("ffprobe", path=env["PATH"]) == str(ffprobe)
    assert str(other) not in path
    assert (str(ffmpeg), ["-hide_banner", "-encoders"]) in calls
    assert (str(ffmpeg), ["-hide_banner", "-filters"]) in calls
    assert not (root / "ffmpeg").exists()


def test_generated_service_environment_uses_utf8_stdio(tmp_path, monkeypatch):
    root, *_unused, run = harness(tmp_path, monkeypatch)
    env = tools.install_tools(manifest(), root, TARGET, run)
    assert env["PYTHONIOENCODING"] == "utf-8"


@pytest.mark.parametrize("availability", ["missing", "missing_ffprobe", "missing_encoder", "missing_filter",
                                         "broken_ffprobe", "unidentifiable"])
def test_absent_or_unqualified_media_tools_download_pinned_fallback(tmp_path, monkeypatch, availability):
    root, host_ffmpeg, host_ffprobe, _other, downloads, calls, run = harness(tmp_path, monkeypatch, availability=availability)

    env = tools.install_tools(manifest(), root, TARGET, run)

    ffmpeg = root / "ffmpeg" / "bundle" / ("ffmpeg" + EXE_SUFFIX)
    ffprobe = root / "ffmpeg" / "bundle" / ("ffprobe" + EXE_SUFFIX)
    assert downloads == [f"https://example.invalid/{name}.zip" for name in ("bun", "node", "ffmpeg")]
    assert env["ASTRID_FFMPEG_EXECUTABLE"] == str(ffmpeg)
    assert env["ASTRID_FFPROBE_EXECUTABLE"] == str(ffprobe)
    assert env["ASTRID_INSTALL_FFMPEG_SOURCE"] == "download"
    assert env["ASTRID_INSTALL_FFMPEG_VERSION"] == "7.0.2-static"
    assert env["ASTRID_INSTALL_FFPROBE_VERSION"] == "7.0.2-static"
    assert (str(ffmpeg), ["-hide_banner", "-encoders"]) in calls
    assert (str(ffmpeg), ["-hide_banner", "-filters"]) in calls
    path = env["PATH"].split(os.pathsep)
    for executable in (host_ffmpeg, host_ffprobe):
        if executable:
            assert str(executable.parent) not in path


def test_downloaded_media_tools_still_require_every_capability(tmp_path, monkeypatch):
    root, *_unused, run = harness(tmp_path, monkeypatch, availability="missing")

    def missing_filter(argv, **kwargs):
        output = run(argv, **kwargs)
        if [str(value) for value in argv[1:]] == ["-hide_banner", "-filters"]:
            return output.replace("loudnorm", "absent")
        return output

    with pytest.raises(ValueError, match="loudnorm"):
        tools.install_tools(manifest(), root, TARGET, missing_filter)


def test_an_older_managed_version_cannot_supply_media_tools_to_its_successor(tmp_path, monkeypatch):
    _root, *_unused, run = harness(tmp_path, monkeypatch)
    versions = tmp_path / "program" / "versions"
    old_media = versions / "old" / "tools" / "ffmpeg"
    media_binary(old_media, "ffmpeg")
    media_binary(old_media, "ffprobe")
    monkeypatch.setenv("PATH", str(old_media))
    root = versions / "new" / "tools"

    env = tools.install_tools(manifest(), root, TARGET, run)

    assert env["ASTRID_INSTALL_FFMPEG_SOURCE"] == "download"
    assert Path(env["ASTRID_FFMPEG_EXECUTABLE"]).is_relative_to(root)
    assert Path(env["ASTRID_FFPROBE_EXECUTABLE"]).is_relative_to(root)
    assert str(old_media) not in env["PATH"].split(os.pathsep)


@pytest.mark.parametrize("selected", [tools.DEFAULT_OMP_SOURCE,
    {"repo": "https://github.com/owner/fixed-fork", "sha": "c" * 40}])
def test_install_routes_the_authoritative_source_without_an_implicit_fork(tmp_path, monkeypatch, selected):
    root, *_unused, run = harness(tmp_path, monkeypatch)
    pins = manifest()
    pins["tools"]["omp"] = {"source": selected}
    choices = []

    def npm(package, _root, _run, env):
        choices.append(package)
        media_binary(Path(env["BUN_INSTALL_BIN"]), "omp")

    def fork(source, _recipe, _root, _target, _run, env):
        choices.append(source)
        media_binary(Path(env["BUN_INSTALL_BIN"]), "omp")

    monkeypatch.setattr(tools, "_install_omp_package", npm)
    monkeypatch.setattr(tools, "_install_omp_source", fork)
    tools.install_tools(pins, root, TARGET, run)
    assert choices == [selected]


def test_launcher_must_resolve_inside_the_owned_prefix(tmp_path, monkeypatch):
    root, *_unused, run = harness(tmp_path, monkeypatch)
    outside = media_binary(tmp_path / "outside", "unowned-omp")

    def redirect(_selected, _root, _run, env):
        (Path(env["BUN_INSTALL_BIN"]) / ("omp" + EXE_SUFFIX)).symlink_to(outside)

    monkeypatch.setattr(tools, "_install_omp_package", redirect)
    with pytest.raises(ValueError, match="launcher escapes"):
        tools.install_tools(manifest(), root, TARGET, run)


def test_a_git_that_is_not_git_does_not_block_the_install(tmp_path, monkeypatch):
    root, *_unused, run = harness(tmp_path, monkeypatch)
    # The harness answers every --version with a Node or Bun version, never "git version".
    fake_git = media_binary(tmp_path / "user git", "git")
    monkeypatch.setenv("PATH", os.environ["PATH"] + os.pathsep + str(fake_git.parent))
    notes = []

    env = tools.install_tools(manifest(), root, TARGET, run, note=notes.append)

    assert "ASTRID_GIT_EXECUTABLE" not in env
    assert notes == [f"Git for pack installs was not recorded: {fake_git} did not identify itself as Git."]


def test_update_stages_recorded_git_from_restricted_service_environment(tmp_path, monkeypatch):
    from astrid.installer import backend as backend_module
    from astrid.installer.service import Version

    root, *_unused, tool_run = harness(tmp_path, monkeypatch)
    git = media_binary(tmp_path / "Program Files" / "Git" / "cmd", "git")
    monkeypatch.setenv("PATH", str(git.parent))

    def run(argv, **kwargs):
        if str(argv[0]) == str(git):
            return "git version 2.47.0"
        if str(argv[0]) == str(installer.uv):
            return "uv 1.0.0" if argv[1:] == ["--version"] else ""
        return tool_run(argv, **kwargs)

    installer = backend_module.Backend(tmp_path / "program", tmp_path / "log", tmp_path / "uv")
    installer.uv.touch()
    initial = tools.install_tools(manifest(), root, TARGET, run)
    assert initial["ASTRID_GIT_EXECUTABLE"] == str(git)
    assert str(git.parent) not in initial["PATH"].split(os.pathsep)
    old = Version(tmp_path / "old", tmp_path / "old/python", tmp_path / "old/profile", initial)
    # The update worker overlays the actual old.env onto its inherited environment.
    for key, value in old.env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(backend_module, "current", lambda _root: old)
    monkeypatch.setattr(backend_module, "source", lambda _name, _sha, destination, **_kw: destination)
    monkeypatch.setattr(installer, "_verify_local_timeline_schema", lambda *_args: None)
    monkeypatch.setattr(installer, "run", run)
    monkeypatch.setattr(backend_module, "require_git", lambda **kwargs: str(git))
    captured = {}
    original_install_tools = backend_module.install_tools

    class Staged(Exception):
        pass

    def capture(*args, **kwargs):
        captured.update(original_install_tools(*args, **kwargs))
        raise Staged

    monkeypatch.setattr(backend_module, "install_tools", capture)
    pins = manifest()
    pins.update({"agent": {"sha": "a" * 40}, "runtime": {"sha": "b" * 40}})
    pins["tools"].update({"uv": {"version": "1.0.0"}, "python": {"version": "3.11.9"}})
    with pytest.raises(Staged):
        installer.stage(pins, installer.root, tmp_path / "data")
    assert captured["ASTRID_GIT_EXECUTABLE"] == str(git)


def test_stage_protects_every_folder_the_installed_release_manifest_admits(tmp_path, monkeypatch):
    """Windows admits the installed release manifest only through protected DACLs.

    installed_release_manifest refuses the program root, versions, version and
    venv folders unless each is owner-only, and a folder created normally on
    Windows inherits its DACL, which never qualifies. The installer itself must
    protect versions and the venv (sys.prefix), the venv before packages fill it.
    """
    from astrid.installer import backend as backend_module

    events = []

    class Staged(Exception):
        pass

    installer = backend_module.Backend(tmp_path / "program", tmp_path / "log", tmp_path / "uv")
    installer.uv.touch()

    def run(argv, **_kwargs):
        if argv[1:] == ["--version"]:
            return "uv 1.0.0"
        events.append(("run", str(argv[1])))
        if argv[1] == "venv":
            Path(argv[-1]).mkdir()
        return ""

    def install_tools(*_args, **_kwargs):
        raise Staged

    monkeypatch.setattr(backend_module, "current", lambda _root: None)
    monkeypatch.setattr(installer, "existing", lambda _data: None)
    monkeypatch.setattr(backend_module, "require_git", lambda **_kwargs: "git")
    monkeypatch.setattr(backend_module, "source", lambda _name, _sha, destination, **_kw: destination)
    monkeypatch.setattr(installer, "_verify_local_timeline_schema", lambda *_args: None)
    monkeypatch.setattr(installer, "run", run)
    monkeypatch.setattr(backend_module, "install_tools", install_tools)
    monkeypatch.setattr(backend_module, "windows_private", lambda path: events.append(("private", Path(path))))
    pins = manifest()
    pins.update({"agent": {"sha": "a" * 40}, "runtime": {"sha": "b" * 40}})
    pins["tools"].update({"uv": {"version": "1.0.0"}, "python": {"version": "3.11.9"}})

    with pytest.raises(Staged):
        installer.stage(pins, installer.root, tmp_path / "data")

    versions = installer.root / "versions"
    [folder] = [path for kind, path in events if kind == "private" and path.parent == versions]
    assert events[:2] == [("private", versions), ("private", folder)]
    venv = events.index(("run", "venv"))
    assert events[venv + 1] == ("private", folder / "py")
    assert all(kind == "run" and action == "pip" for kind, action in events[venv + 2:])
