from __future__ import annotations

import http.client
import json
import socket
import threading
import time
import urllib.request
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from astrid.packs.vibecomfy.actions.run.run import _stage_managed_asset_manifest
from astrid.packs.vibecomfy.asset_manifest import read_archive
from astrid.packs.vibecomfy import local as local_scan
from astrid.packs.vibecomfy.local import pack_images, scan


class _ComfyHandler(BaseHTTPRequestHandler):
    base_dir: Path
    requested: list[str] = []

    def do_GET(self) -> None:
        self.requested.append(self.path)
        parsed = urlsplit(self.path)
        if parsed.path == "/system_stats":
            payload = {
                "system": {
                    "comfyui_version": "0.3.32",
                    "python_version": "3.11.8",
                    "embedded_python": False,
                    "argv": ["main.py", "--output-directory", str(self.base_dir / "renders")],
                },
                "devices": [],
            }
        elif parsed.path == "/internal/folder_paths":
            payload = {"custom_nodes": [str(self.base_dir / "custom_nodes")]}
        elif parsed.path == "/userdata":
            # P4.11a: the scan asks for edit times (full_info)
            assert parse_qs(parsed.query) == {
                "dir": ["workflows"],
                "full_info": ["true"],
                "recurse": ["true"],
            }
            payload = ["portrait_flux.json", "nested/wan_i2v.json"]
        elif parsed.path == "/object_info":
            payload = {"KSampler": {"input": {"required": {}}}}
        else:
            self.send_error(404)
            return
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *_args: object) -> None:
        return


class _PinokioHandler(BaseHTTPRequestHandler):
    payload: dict[str, object]
    started: threading.Event | None = None
    release: threading.Event | None = None
    stream_until_release = False
    default_requests_seen = 0

    def do_GET(self) -> None:
        assert self.path == "/pinokio/info"
        type(self).default_requests_seen = len(_ComfyHandler.requested)
        if self.started is not None:
            self.started.set()
        if self.stream_until_release and self.release is not None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "10000")
            self.end_headers()
            self.wfile.write(b'{"home":')
            self.wfile.flush()
            while not self.release.wait(timeout=0.05):
                self.wfile.write(b" ")
                self.wfile.flush()
            return
        body = json.dumps(self.payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *_args: object) -> None:
        return


class _NonComfyHandler(BaseHTTPRequestHandler):
    requested: list[str] = []

    def do_GET(self) -> None:
        self.requested.append(self.path)
        body = json.dumps({"status": "another local app"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *_args: object) -> None:
        return


def _server(tmp_path: Path) -> tuple[ThreadingHTTPServer, threading.Thread]:
    custom_nodes = tmp_path / "custom_nodes"
    (custom_nodes / "ComfyUI-Manager").mkdir(parents=True)
    (tmp_path / "venv" / "bin").mkdir(parents=True)
    (tmp_path / "venv" / "bin" / "python").touch()
    _ComfyHandler.base_dir = tmp_path
    _ComfyHandler.requested = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ComfyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _pinokio_server(
    payload: dict[str, object],
    *,
    started: threading.Event | None = None,
    release: threading.Event | None = None,
    stream_until_release: bool = False,
) -> tuple[ThreadingHTTPServer, threading.Thread]:
    _PinokioHandler.payload = payload
    _PinokioHandler.started = started
    _PinokioHandler.release = release
    _PinokioHandler.stream_until_release = stream_until_release
    _PinokioHandler.default_requests_seen = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _PinokioHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _non_comfy_server() -> tuple[ThreadingHTTPServer, threading.Thread]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _NonComfyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


@pytest.fixture(autouse=True)
def _default_to_absent_pinokio(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_scan, "_PINOKIO_INFO_URL", "http://127.0.0.1:1/pinokio/info")


def test_scan_reports_local_comfyui_and_endpoint_data(tmp_path: Path) -> None:
    server, thread = _server(tmp_path)
    try:
        result = scan([server.server_address[1]])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result["errors"] == []
    assert len(result["servers"]) == 1
    found = result["servers"][0]
    assert found == {
        "url": f"http://127.0.0.1:{server.server_address[1]}",
        "comfyui_version": "0.3.32",
        "python_version": "3.11.8",
        "embedded_python": False,
        "argv": ["main.py", "--output-directory", str(tmp_path / "renders")],
        "folder_paths": {"custom_nodes": [str(tmp_path / "custom_nodes")]},
        "base_dir": str(tmp_path),
        "output_dir": str(tmp_path / "renders"),
        "workflows": ["portrait_flux.json", "nested/wan_i2v.json"],
        # P4.11a: the scan asks for edit times (full_info)
        "workflows_detail": [
            {"name": "portrait_flux.json", "modified": None},
            {"name": "nested/wan_i2v.json", "modified": None},
        ],
        "manager_present": True,
        "python": str(tmp_path / "venv" / "bin" / "python"),
    }
    assert _ComfyHandler.requested == [
        "/system_stats",
        "/internal/folder_paths",
        # P4.11a: the scan asks for edit times (full_info)
        "/userdata?dir=workflows&full_info=true&recurse=true",
    ]


def test_scan_treats_a_port_with_nothing_listening_as_a_probe_miss() -> None:
    result = scan([1])
    assert result["servers"] == []
    assert result["errors"] == []


class _FailingStatsHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_error(500)

    def log_message(self, _format: str, *_args: object) -> None:
        return


def test_scan_reports_a_server_that_answers_system_stats_with_an_error() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FailingStatsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = scan([server.server_address[1]])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result["servers"] == []
    assert [(error["port"], error["endpoint"]) for error in result["errors"]] == [
        (server.server_address[1], "/system_stats"),
    ]


class _NoWorkflowFolderHandler(_ComfyHandler):
    def do_GET(self) -> None:
        if urlsplit(self.path).path == "/userdata":
            self.requested.append(self.path)
            self.send_error(404)
            return
        super().do_GET()


def test_scan_treats_a_missing_workflow_folder_as_no_saved_workflows(tmp_path: Path) -> None:
    server, thread = _server(tmp_path)
    server.RequestHandlerClass = _NoWorkflowFolderHandler
    try:
        result = scan([server.server_address[1]])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result["errors"] == []
    assert len(result["servers"]) == 1
    assert result["servers"][0]["workflows"] == []
    assert result["servers"][0]["workflows_detail"] == []


def test_scan_discovers_pinokio_running_comfyui_and_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    comfy, comfy_thread = _server(tmp_path / "app")
    pinokio_home = tmp_path / "pinokio"
    pinokio, pinokio_thread = _pinokio_server({
        "home": str(pinokio_home),
        "apps": ["comfy.git"],
        "scripts": [{
            "path": "comfy.git/start.js",
            "app": "comfy.git",
            "local": {"url": f"http://localhost:{comfy.server_address[1]}"},
        }],
    })
    env_python = tmp_path / "app" / "env" / "bin" / "python"
    env_python.parent.mkdir(parents=True)
    env_python.touch()
    monkeypatch.setattr(
        local_scan,
        "_PINOKIO_INFO_URL",
        f"http://127.0.0.1:{pinokio.server_address[1]}/pinokio/info",
    )
    try:
        result = scan([])
    finally:
        comfy.shutdown()
        comfy.server_close()
        comfy_thread.join(timeout=2)
        pinokio.shutdown()
        pinokio.server_close()
        pinokio_thread.join(timeout=2)

    assert result["pinokio"] == {"available": True, "home": str(pinokio_home)}
    assert len(result["servers"]) == 1
    found = result["servers"][0]
    assert found["url"] == f"http://127.0.0.1:{comfy.server_address[1]}"
    assert found["base_dir"] == str(tmp_path / "app")
    assert found["output_dir"] == str(tmp_path / "app" / "renders")
    assert found["python"] == str(env_python)
    assert found["pinokio_apps"] == ["comfy.git"]
    assert result["errors"] == []


def test_scan_continues_pinokio_discovery_after_incomplete_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken, broken_thread = _server(tmp_path / "broken")
    available, available_thread = _server(tmp_path / "available")
    pinokio_home = tmp_path / "pinokio"
    pinokio, pinokio_thread = _pinokio_server({
        "home": str(pinokio_home),
        "scripts": [
            {
                "app": "broken.git",
                "local": {"url": f"http://localhost:{broken.server_address[1]}"},
            },
            {
                "app": "available.git",
                "local": {"url": f"http://localhost:{available.server_address[1]}"},
            },
        ],
    })
    original_get_json = local_scan._get_json

    def get_json(url: str, timeout: float = 2) -> object:
        if url.endswith(f"{broken.server_address[1]}/system_stats"):
            raise http.client.IncompleteRead(b"", 1)
        return original_get_json(url, timeout=timeout)

    monkeypatch.setattr(local_scan, "_get_json", get_json)
    monkeypatch.setattr(
        local_scan,
        "_PINOKIO_INFO_URL",
        f"http://127.0.0.1:{pinokio.server_address[1]}/pinokio/info",
    )
    try:
        result = scan([])
    finally:
        broken.shutdown()
        broken.server_close()
        broken_thread.join(timeout=2)
        available.shutdown()
        available.server_close()
        available_thread.join(timeout=2)
        pinokio.shutdown()
        pinokio.server_close()
        pinokio_thread.join(timeout=2)

    assert result["pinokio"] == {"available": True, "home": str(pinokio_home)}
    assert [server["url"] for server in result["servers"]] == [
        f"http://127.0.0.1:{available.server_address[1]}"
    ]
    assert result["servers"][0]["pinokio_apps"] == ["available.git"]


def test_scan_reports_pinokio_when_no_script_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinokio_home = tmp_path / "pinokio"
    pinokio, thread = _pinokio_server({"home": str(pinokio_home), "scripts": []})
    monkeypatch.setattr(
        local_scan,
        "_PINOKIO_INFO_URL",
        f"http://127.0.0.1:{pinokio.server_address[1]}/pinokio/info",
    )
    try:
        result = scan([])
    finally:
        pinokio.shutdown()
        pinokio.server_close()
        thread.join(timeout=2)

    assert result == {
        "servers": [],
        "errors": [],
        "pinokio": {"available": True, "home": str(pinokio_home)},
        "installations": [],
    }


def test_scan_continues_when_pinokio_is_absent() -> None:
    result = scan([])

    assert result == {
        "servers": [],
        "errors": [],
        "pinokio": {"available": False, "home": None},
        "installations": [],
    }


def test_scan_probes_default_ports_before_a_stalled_pinokio_control_plane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    comfy, comfy_thread = _server(tmp_path / "app")
    started = threading.Event()
    release = threading.Event()
    pinokio, pinokio_thread = _pinokio_server(
        {"home": str(tmp_path / "pinokio"), "scripts": []},
        started=started,
        release=release,
        stream_until_release=True,
    )
    monkeypatch.setattr(
        local_scan,
        "_PINOKIO_INFO_URL",
        f"http://127.0.0.1:{pinokio.server_address[1]}/pinokio/info",
    )
    outcome: dict[str, object] = {}
    done = threading.Event()

    def run_scan() -> None:
        outcome["result"] = scan([comfy.server_address[1]])
        done.set()

    scan_thread = threading.Thread(target=run_scan, daemon=True)
    scan_thread.start()
    try:
        assert started.wait()
        assert _PinokioHandler.default_requests_seen == 3
        assert done.wait()
        assert not release.is_set()
        result = outcome["result"]
        assert isinstance(result, dict)
        assert len(result["servers"]) == 1
    finally:
        release.set()
        scan_thread.join()
        comfy.shutdown()
        comfy.server_close()
        comfy_thread.join()
        pinokio.shutdown()
        pinokio.server_close()
        pinokio_thread.join()
        assert local_scan._PINOKIO_SCAN_LOCK.acquire()
        local_scan._PINOKIO_SCAN_LOCK.release()


def test_scan_caps_extra_pinokio_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _NonComfyHandler.requested = []
    unrelated = [_non_comfy_server() for _ in range(local_scan._PINOKIO_MAX_EXTRA_PORTS)]
    comfy, comfy_thread = _server(tmp_path / "comfy")
    scripts = [
        {
            "app": f"unrelated-{index}.git",
            "local": {
                "url": f"http://127.0.0.1:{server.server_address[1]}",
                "details": {"url": f"http://127.0.0.1:{comfy.server_address[1]}"}
                if index == 0 else {},
            },
        }
        for index, (server, _) in enumerate(unrelated)
    ]
    scripts.append({
        "app": "comfy.git",
        "local": {"url": f"http://127.0.0.1:{comfy.server_address[1]}"},
    })
    pinokio, pinokio_thread = _pinokio_server(
        {"home": str(tmp_path / "pinokio"), "scripts": scripts}
    )
    monkeypatch.setattr(
        local_scan,
        "_PINOKIO_INFO_URL",
        f"http://127.0.0.1:{pinokio.server_address[1]}/pinokio/info",
    )
    try:
        result = scan([])
    finally:
        for server, thread in unrelated:
            server.shutdown()
            server.server_close()
            thread.join()
        comfy.shutdown()
        comfy.server_close()
        comfy_thread.join()
        pinokio.shutdown()
        pinokio.server_close()
        pinokio_thread.join()

    assert len(_NonComfyHandler.requested) == local_scan._PINOKIO_MAX_EXTRA_PORTS
    assert _ComfyHandler.requested == []
    assert result["servers"] == []


def test_scan_omits_non_comfyui_pinokio_responder(monkeypatch: pytest.MonkeyPatch) -> None:
    _NonComfyHandler.requested = []
    other, other_thread = _non_comfy_server()
    pinokio, pinokio_thread = _pinokio_server({
        "home": "/fake/pinokio",
        "scripts": [{
            "app": "other.git",
            "local": {"url": f"http://localhost:{other.server_address[1]}"},
        }],
    })
    monkeypatch.setattr(
        local_scan,
        "_PINOKIO_INFO_URL",
        f"http://127.0.0.1:{pinokio.server_address[1]}/pinokio/info",
    )
    try:
        result = scan([])
    finally:
        other.shutdown()
        other.server_close()
        other_thread.join()
        pinokio.shutdown()
        pinokio.server_close()
        pinokio_thread.join()

    assert _NonComfyHandler.requested == ["/system_stats"]
    assert result["servers"] == []


class _WorkflowListingHandler(_ComfyHandler):
    listing: object = []
    methods: list[str] = []

    def do_GET(self) -> None:
        type(self).methods.append(self.command)
        if urlsplit(self.path).path != "/userdata":
            super().do_GET()
            return
        self.requested.append(self.path)
        body = json.dumps(type(self).listing).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        type(self).methods.append(self.command)
        self.send_error(405)

    do_PUT = do_POST
    do_PATCH = do_POST
    do_DELETE = do_POST


def _listing_server(tmp_path: Path, listing: object) -> tuple[ThreadingHTTPServer, threading.Thread]:
    (tmp_path / "custom_nodes" / "ComfyUI-Manager").mkdir(parents=True)
    (tmp_path / "venv" / "bin").mkdir(parents=True)
    (tmp_path / "venv" / "bin" / "python").touch()
    _WorkflowListingHandler.base_dir = tmp_path
    _WorkflowListingHandler.requested = []
    _WorkflowListingHandler.methods = []
    _WorkflowListingHandler.listing = listing
    server = ThreadingHTTPServer(("127.0.0.1", 0), _WorkflowListingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_scan_lists_saved_workflows_newest_first_with_edit_times(tmp_path: Path) -> None:
    listing = [
        {"path": "old.json", "size": 10, "modified": 1700000000000},
        {"path": "nested/new.json", "size": 10, "modified": 1800000000000},
        {"path": "mid.json", "size": 10, "modified": 1750000000000},
    ]
    server, thread = _listing_server(tmp_path, listing)
    try:
        result = scan([server.server_address[1]])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result["errors"] == []
    found = result["servers"][0]
    assert found["workflows"] == ["nested/new.json", "mid.json", "old.json"]
    assert found["workflows_detail"] == [
        {"name": "nested/new.json", "modified": "2027-01-15T08:00:00Z"},
        {"name": "mid.json", "modified": "2025-06-15T15:06:40Z"},
        {"name": "old.json", "modified": "2023-11-14T22:13:20Z"},
    ]
    assert parse_qs(urlsplit(_WorkflowListingHandler.requested[-1]).query) == {
        "dir": ["workflows"],
        "full_info": ["true"],
        "recurse": ["true"],
    }


def test_scan_accepts_plain_name_listing_from_older_server(tmp_path: Path) -> None:
    server, thread = _listing_server(tmp_path, ["portrait_flux.json", "nested/wan_i2v.json"])
    try:
        result = scan([server.server_address[1]])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result["errors"] == []
    found = result["servers"][0]
    assert found["workflows"] == ["portrait_flux.json", "nested/wan_i2v.json"]
    assert found["workflows_detail"] == [
        {"name": "portrait_flux.json", "modified": None},
        {"name": "nested/wan_i2v.json", "modified": None},
    ]


def test_scan_only_issues_get_requests_for_workflow_listing(tmp_path: Path) -> None:
    listing = [{"path": "a.json", "size": 1, "modified": 1800000000000}]
    server, thread = _listing_server(tmp_path, listing)
    try:
        scan([server.server_address[1]])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert _WorkflowListingHandler.methods
    assert set(_WorkflowListingHandler.methods) == {"GET"}


def test_pack_images_round_trips_through_manifest_and_run_staging(tmp_path: Path) -> None:
    image = tmp_path / "portrait.png"
    image.write_bytes(b"fake image bytes")
    second_image = tmp_path / "reference.png"
    second_image.write_bytes(b"second image bytes")
    archive_path = tmp_path / "managed-assets.zip"

    result = pack_images(str(archive_path), [str(image), str(second_image)])

    resolved = read_archive(archive_path)
    assert result == {
        "zip": str(archive_path),
        "names": [record["member"].split("/")[-1] for record in resolved.manifest["assets"]],
    }
    assert resolved.bindings["image"] == result["names"][0]
    assert resolved.bindings["image_2"] == result["names"][1]
    output_root = tmp_path / "worker-output"
    staged = _stage_managed_asset_manifest(
        str(archive_path), readiness_profile=None, output_root=output_root
    )
    staged_file = output_root / "engine-input" / result["names"][0]
    assert staged.bindings["image"] == result["names"][0]
    assert staged.bindings["image_2"] == result["names"][1]
    assert staged_file.read_bytes() == image.read_bytes()
    assert (output_root / "engine-input" / result["names"][1]).read_bytes() == second_image.read_bytes()


def test_pack_images_refuses_to_overwrite(tmp_path: Path) -> None:
    image = tmp_path / "still.png"
    image.write_bytes(b"image")
    output = tmp_path / "managed.zip"
    output.write_bytes(b"keep")

    try:
        pack_images(str(output), [str(image)])
    except FileExistsError:
        pass
    else:
        raise AssertionError("existing ZIP must not be overwritten")
    assert output.read_bytes() == b"keep"


def test_wan2gp_probe_reads_files_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    install = tmp_path / "Wan2GP"
    (install / "outputs").mkdir(parents=True)
    (install / "wgp.py").write_text("# entrypoint, never executed by the probe\n")

    found = local_scan.wan2gp_folder(str(install))
    assert found == {
        "path": str(install),
        "exists": True,
        "is_wan2gp": True,
        "outputs": str(install / "outputs"),
    }

    other = tmp_path / "not-wan2gp"
    other.mkdir()
    assert local_scan.wan2gp_folder(str(other)) == {
        "path": str(other), "exists": True, "is_wan2gp": False, "outputs": None,
    }
    absent = tmp_path / "absent"
    assert local_scan.wan2gp_folder(str(absent))["exists"] is False

    assert local_scan.main(["wan2gp", str(install)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["is_wan2gp"] is True


@contextmanager
def loopback_observation_server(*, payload=None, status=200, redirect_to=None,
                                redirect_path=None, drip=None):
    """Real local transport for the HTTP observation repair's adversarial cases."""
    requests = []
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            started.set()
            try:
                if drip == "headers":
                    self.connection.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                    while not release.wait(0.025):
                        self.connection.sendall(b"x")
                    self.connection.sendall(b"\r\nContent-Length: 2\r\n\r\n{}")
                    return
                if redirect_to is not None and (redirect_path is None or self.path == redirect_path):
                    self.send_response(302)
                    self.send_header("Location", redirect_to + self.path)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                if drip == "body":
                    self.send_header("Content-Length", "1000000")
                    self.end_headers()
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    while not release.wait(0.025):
                        self.wfile.write(b" ")
                        self.wfile.flush()
                    return
                body = json.dumps(payload(self.path) if callable(payload) else payload).encode()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # A bounded observer may close while the fixture is still sending.
            finally:
                finished.set()

        def log_message(self, _format, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        yield SimpleNamespace(url=f"http://127.0.0.1:{port}", port=port, requests=requests,
                              started=started, release=release, finished=finished)
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()
        if started.is_set():
            assert finished.wait(2)


@contextmanager
def refusing_loopback_endpoint():
    # A bound, non-listening socket can time out on macOS. Release the
    # temporary reservation, then require genuine refusal on this proof host.
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    with socket.socket() as probe:
        probe.settimeout(1.0)
        with pytest.raises(ConnectionRefusedError):
            probe.connect(("127.0.0.1", port))
    yield SimpleNamespace(url=f"http://127.0.0.1:{port}", port=port, requests=[])


def record_real_connections(monkeypatch):
    connections = []
    original = socket.create_connection

    def connect(address, *args, **kwargs):
        connections.append(address)
        return original(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", connect)
    return connections


def set_loopback_environment_proxy(monkeypatch, url):
    for key in ("http_proxy", "HTTP_PROXY"):
        monkeypatch.setenv(key, url)
    for key in ("no_proxy", "NO_PROXY"):
        monkeypatch.setenv(key, "")
    # Keep the old raw urlopen path sensitive to this environment in the
    # regression control, even if a preceding test initialized its opener.
    monkeypatch.setattr(urllib.request, "_opener", None)
    assert urllib.request.getproxies()["http"] == url
    assert not urllib.request.proxy_bypass("127.0.0.1")


@pytest.mark.parametrize("destination", ["refusing", "responding"])
def test_pinokio_refusal_observation_never_follows_redirects(destination, monkeypatch):
    with ExitStack() as stack:
        target = stack.enter_context(refusing_loopback_endpoint() if destination == "refusing"
                                     else loopback_observation_server(payload={"home": "/other"}))
        source = stack.enter_context(loopback_observation_server(redirect_to=target.url))
        monkeypatch.setattr(local_scan, "_PINOKIO_INFO_URL", source.url + "/pinokio/info")
        connections = record_real_connections(monkeypatch)
        assert local_scan._bounded_pinokio_refusal() is False
        assert source.requests == ["/pinokio/info"]
        assert target.requests == []
        assert connections == [("127.0.0.1", source.port)]


def test_pinokio_original_refusal_bypasses_environment_proxy(monkeypatch):
    with refusing_loopback_endpoint() as original, loopback_observation_server(payload={}) as proxy:
        set_loopback_environment_proxy(monkeypatch, proxy.url)
        monkeypatch.setattr(local_scan, "_PINOKIO_INFO_URL", original.url + "/pinokio/info")
        connections = record_real_connections(monkeypatch)
        assert local_scan._bounded_pinokio_refusal() is True
        assert proxy.requests == []
        assert connections == [("127.0.0.1", original.port)]


@pytest.mark.parametrize("status", [200, 401, 403, 500])
def test_pinokio_answer_or_denial_never_proves_absence(status, monkeypatch):
    with loopback_observation_server(status=status, payload={}) as server:
        monkeypatch.setattr(local_scan, "_PINOKIO_INFO_URL", server.url + "/pinokio/info")
        assert local_scan._bounded_pinokio_refusal() is False
        assert server.requests == ["/pinokio/info"]


@pytest.mark.parametrize("drip", ["headers", "body"])
def test_pinokio_refusal_observation_has_whole_operation_budget(drip, monkeypatch):
    with loopback_observation_server(drip=drip) as server:
        monkeypatch.setattr(local_scan, "_PINOKIO_INFO_URL", server.url + "/pinokio/info")
        started = time.monotonic()
        assert local_scan._bounded_pinokio_refusal() is False
        elapsed = time.monotonic() - started
        assert elapsed < local_scan._PINOKIO_SCAN_BUDGET_SECONDS + 0.3
        assert server.started.is_set() and not server.release.is_set()
        assert server.requests == ["/pinokio/info"]
        if drip == "headers":
            # Bytes keep arriving inside the inactivity timeout, so the worker
            # is still live after the caller's whole-operation budget expires.
            assert local_scan._PINOKIO_SCAN_LOCK.locked()
            workers = set(threading.enumerate())
            for _ in range(5):
                assert local_scan._bounded_pinokio_refusal() is False
                assert local_scan._bounded_pinokio_discovery(set()) == (None, {}, [], [])
            assert server.requests == ["/pinokio/info"]
            assert set(threading.enumerate()) <= workers
        else:
            # Receipt of headers is sufficient; no JSON body completion is needed.
            assert not local_scan._PINOKIO_SCAN_LOCK.locked()
    assert local_scan._PINOKIO_SCAN_LOCK.acquire(timeout=2)
    local_scan._PINOKIO_SCAN_LOCK.release()


def test_outstanding_scan_prevents_repeated_pinokio_refusal_workers(monkeypatch):
    with loopback_observation_server(drip="body") as server:
        monkeypatch.setattr(local_scan, "_PINOKIO_INFO_URL", server.url + "/pinokio/info")
        connections = record_real_connections(monkeypatch)
        assert local_scan._bounded_pinokio_discovery(set()) == (None, {}, [], [])
        assert server.started.is_set() and local_scan._PINOKIO_SCAN_LOCK.locked()
        workers = set(threading.enumerate())
        started = time.monotonic()
        for _ in range(5):
            assert local_scan._bounded_pinokio_refusal() is False
            assert local_scan._bounded_pinokio_discovery(set()) == (None, {}, [], [])
        assert time.monotonic() - started < local_scan._PINOKIO_SCAN_BUDGET_SECONDS
        assert connections == [("127.0.0.1", server.port)]
        assert server.requests == ["/pinokio/info"]
        assert set(threading.enumerate()) <= workers
        assert not server.release.is_set()
    assert local_scan._PINOKIO_SCAN_LOCK.acquire(timeout=2)
    local_scan._PINOKIO_SCAN_LOCK.release()
    with refusing_loopback_endpoint() as endpoint:
        monkeypatch.setattr(local_scan, "_PINOKIO_INFO_URL", endpoint.url + "/pinokio/info")
        assert local_scan._bounded_pinokio_refusal() is True
