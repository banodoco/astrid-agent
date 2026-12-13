"""Concrete Runtime and tool operations used by the install transaction."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from runtime_protocol import platform
from runtime_protocol.door import DEFAULT_DOOR_PORT

from ..core.generation.vibecomfy_dependency import VIBECOMFY_ENGINE_REVISION
from ._pack_cleanup import remove_pack_tree
from .core import (
    BackupSpaceError,
    RuntimeOperationError,
    VerificationError,
    Version,
    absolute,
    current,
    install_identity,
    install_release,
    linked,
    new_version_id,
    persist_install_identity,
    read_json,
    windows_private,
    write_json,
)
from .launcher import install_shim, owned_shim, remove_owned_command
from .service import LABEL, Service, bootstrap_root, platform_target, venv_python
from .support import reveal_bundle
from .tls_fallback import open_with_tls_fallback
from .tools import (
    asset_downloads,
    binary,
    clone_source,
    install_tools,
    repository_identity,
    require_git,
    source,
    validate_pack_build,
)


def open_astrid_browser(url: str = "https://astrid.haus/?connect=1") -> None:
    """Open Astrid's connect page when the install is interactive."""
    try:
        if os.environ.get("ASTRID_NO_BROWSER") != "1" and sys.stdin is not None and sys.stdin.isatty():
            webbrowser.open(url)
    except OSError:
        pass


class _LegacyStopAdmission:
    """Ephemeral installer/C1 join; no serialized process authority."""
    def __init__(self, backend, version, data, inspection, supervisor):
        self.backend, self.version, self.data = backend, version, data
        self.inspection = inspection
        self.owner = inspection.owner
        self.supervisor = supervisor
        self.record = backend.service.recorded()
        self.on_admitted = None
        self.on_validate = None
        self.admitted = False
        self.consumed = False
        operation = getattr(backend, "_update_job_operation_id", None)
        self.job = read_json(backend.root / "install.json").get("update_job") if operation else None
        if operation and (not isinstance(self.job, dict) or self.job.get("operation_id") != operation
                          or self.job.get("state") != "active"):
            raise RuntimeOperationError("The accepted update job is no longer the active worker operation.",
                                        details={"safe": False})

    def validate(self, inspection):
        if self.consumed or inspection != self.inspection:
            raise RuntimeOperationError("The admitted legacy Runtime owner or realm selection changed; update deferred.",
                                        details={"safe": False})
        if (self.backend.service.recorded() != self.record
                or current(self.backend.root) != self.version):
            raise RuntimeOperationError("The selected installation changed before update stop.",
                                        details={"safe": False})
        if self.job is not None and read_json(self.backend.root / "install.json").get("update_job") != self.job:
            raise RuntimeOperationError("The accepted update job changed before the final stop fence.",
                                        details={"safe": False})
        if self.on_validate is not None:
            self.on_validate(inspection)
        self.backend._validate_legacy_foreground(inspection)
        if self.supervisor is not None:
            self.supervisor.validate(inspection.owner)
        elif inspection.owner is not None:
            raise RuntimeOperationError("A detached legacy Runtime has no retained stop authority.",
                                        details={"safe": False, "deferred_until_quiescent": True})

    def admit(self):
        # Publish transaction intent once, inside the final Runtime fence.
        if self.admitted:
            raise RuntimeOperationError("The update stop admission was already consumed.")
        self.admitted = True
        if self.on_admitted is not None:
            self.on_admitted()

    def stop(self, owner):
        if self.supervisor is None:
            raise RuntimeOperationError("Detached legacy warm update remains unavailable.")
        self.supervisor.stop(owner)

    def verify_stopped(self):
        if self.supervisor is not None:
            self.supervisor.assert_stopped()

    @property
    def systemd_enabled(self):
        return getattr(self.supervisor, "enabled_state", None)


class _HttpsRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise ValueError("Shared-module lock redirect must use HTTPS.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _stage_pack_toolchain(folder: Path, agent: Path, env: dict[str, str], manifest: dict) -> Path:
    """Admit the selected App lock and publish a private managed descriptor."""
    from .. import pack_build
    from ..core.pack.cli_manage import _TOOLCHAIN_FIELDS

    spec = validate_pack_build(manifest["pack_build"])
    if manifest["tools"]["node"]["version"] != "20.19.4":
        raise ValueError("Pack-build requires Node 20.19.4.")
    folder = absolute(folder)

    def read_input(path: Path) -> bytes:
        if (not path.is_absolute() or not path.is_relative_to(folder)
                or any(part in {".", ".."} for part in path.parts)):
            raise ValueError("Pack-build input is outside the staged version.")
        # Open every component without following links. Never change source or
        # npm-cache inodes: executables and API are copied into the private stage.
        if os.name == "nt":
            current_path = folder
            for part in path.relative_to(folder).parts:
                current_path = current_path / part
                if current_path.is_symlink():
                    raise ValueError("Aliased pack-build input.")
            if not current_path.is_file():
                raise ValueError("Pack-build input must be a regular file.")
            return current_path.read_bytes()
        opened = []
        try:
            directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            opened.append(directory)
            if os.fstat(directory).st_uid != os.geteuid():
                raise ValueError("Foreign-owned pack-build stage.")
            parts = path.relative_to(folder).parts
            for part in parts[:-1]:
                directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                opened.append(directory)
                info = os.fstat(directory)
                if info.st_uid != os.geteuid():
                    raise ValueError("Foreign-owned pack-build input.")
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            opened.append(fd)
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or not stat.S_ISREG(info.st_mode):
                raise ValueError("Pack-build input must be an owned regular file.")
            with os.fdopen(os.dup(fd), "rb") as source_file:
                return source_file.read()
        except OSError as exc:
            raise ValueError("Missing or aliased pack-build input.") from exc
        finally:
            for fd in reversed(opened):
                os.close(fd)

    source_node = Path(env["ASTRID_NODE_EXECUTABLE"])
    if not source_node.is_relative_to(folder / "tools" / "node") or agent != folder / "a":
        raise ValueError("Pack-build tools must come from the managed version.")
    modules_dir = agent / "remotion" / "node_modules"
    source_api = modules_dir / "esbuild" / "lib" / "main.js"
    if os.name == "nt":
        matches = list((modules_dir / "@esbuild").glob("win32-*/esbuild.exe"))
        if len(matches) != 1:
            raise ValueError("Expected exactly one managed native esbuild executable.")
        source_esbuild = matches[0]
    else:
        source_esbuild = modules_dir / "esbuild" / "bin" / "esbuild"
    node_bytes, esbuild_bytes = read_input(source_node), read_input(source_esbuild)
    api_bytes = read_input(source_api)
    if hashlib.sha256(api_bytes).hexdigest() != pack_build._API_HASH:
        raise ValueError("Pack-build JavaScript API does not match the pinned compiler.")
    destination = folder / "pack-build"
    destination.mkdir(mode=0o700)  # exclusive creation rejects existing aliases
    node = destination / ("node.exe" if os.name == "nt" else "node")
    esbuild = destination / "esbuild" / "bin" / ("esbuild.exe" if os.name == "nt" else "esbuild")
    api = esbuild.parent.parent / "lib" / "main.js"
    for target, content, mode in ((node, node_bytes, 0o700), (esbuild, esbuild_bytes, 0o700), (api, api_bytes, 0o600)):
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "wb") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
    clean_env = {"PATH": "", "LANG": "C.UTF-8", "ESBUILD_BINARY_PATH": str(esbuild)}
    for executable, expected in ((node, "v20.19.4"), (esbuild, "0.27.7")):
        result = subprocess.run([str(executable), "--version"], env=clean_env, capture_output=True,
                                text=True, timeout=15, check=True)
        if result.stdout.strip() != expected:
            raise ValueError("Pack-build tool version does not match the release pin.")

    shared = spec["shared_modules"]
    request = urllib.request.Request(shared["url"], headers={"User-Agent": "astrid-installer"})
    with open_with_tls_fallback(request, timeout=120, handlers=(_HttpsRedirect(),)) as response:
        payload = response.read(1024 * 1024 + 1)
    if len(payload) > 1024 * 1024 or hashlib.sha256(payload).hexdigest() != shared["sha256"]:
        raise ValueError("Shared-module lock checksum mismatch.")
    lock = json.loads(payload)
    if (not isinstance(lock, dict) or set(lock) != {"version", "shared_modules"}
            or type(lock["version"]) is not int or lock["version"] != 1):
        raise ValueError("Invalid shared-module lock.")
    modules = lock["shared_modules"]
    if not isinstance(modules, dict) or set(modules) != pack_build._SINGLETONS:
        raise ValueError("Invalid shared-module contract.")
    for item in modules.values():
        if (not isinstance(item, dict) or set(item) != {"url", "sha256", "version"}
                or not isinstance(item["url"], str) or not item["url"].startswith("/")
                or item["url"].startswith("//") or "%" in item["url"]
                or not pack_build._relative(item["url"][1:])
                or not isinstance(item["sha256"], str) or not pack_build._HASH.fullmatch(item["sha256"])
                or not isinstance(item["version"], str) or not pack_build._VERSION.fullmatch(item["version"])):
            raise ValueError("Invalid shared-module binding.")

    lock_path, descriptor = destination / "shared-modules.json", destination / "toolchain.json"
    value = {"version": 1, "node_path": str(node), "node_version": "20.19.4",
             "node_sha256": hashlib.sha256(node.read_bytes()).hexdigest(),
             "esbuild_path": str(esbuild), "esbuild_version": "0.27.7",
             "esbuild_sha256": hashlib.sha256(esbuild.read_bytes()).hexdigest(),
             "shared_modules_lock": str(lock_path)}
    if set(value) != _TOOLCHAIN_FIELDS:
        raise ValueError("Pack-build descriptor contract changed.")
    for target, content in ((lock_path, payload), (descriptor, json.dumps(value, sort_keys=True).encode() + b"\n")):
        fd, temporary = platform.private_temporary(destination, ".pack-build-")
        with os.fdopen(fd, "wb") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        platform.durable_replace(Path(temporary), target)
    return descriptor


def _secure_installed_schema_inputs(folder: Path, product_root: Path) -> None:
    """Secure only the new venv's guarded inputs, detaching shared file inodes."""
    if os.name == "nt":
        return  # Windows admission uses ACLs rather than POSIX modes.
    from ..core.rendering._local_schema import (
        READER_INPUTS,
        SCHEMA_RELATIVE_PATH,
        runtime_lock_path,
    )

    venv_root = folder / "py"
    try:
        relative_root = product_root.relative_to(venv_root)
    except ValueError as exc:
        raise ValueError("installed timeline schema root is outside the candidate") from exc
    if not relative_root.parts or ".." in relative_root.parts:
        raise ValueError("installed timeline schema root is outside the candidate")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    opened = []
    current = Path(folder.name)  # the input being opened, named if it is missing
    try:
        # Walk from the candidate itself: no resolved alias may escape it.
        fd = os.open(folder, flags)
        opened.append(fd)
        walked = Path()
        for part in ("py", *relative_root.parts):
            walked = walked / part
            current = walked  # the product-root directory, relative to the candidate
            fd = os.open(part, flags, dir_fd=fd)
            opened.append(fd)
            facts = os.fstat(fd)
            if facts.st_uid != os.geteuid() or not stat.S_ISDIR(facts.st_mode):
                raise ValueError("installed timeline schema input has a foreign owner or type")
        root_fd = fd
        dirs = {(): root_fd}
        # The reader's pin source, resolved exactly as the reader resolves it (installed copy, else package data).
        current = Path("runtime.lock.json")
        lock = runtime_lock_path(product_root)
        try:
            lock_relative = lock.relative_to(product_root)
        except ValueError as exc:
            raise ValueError("installed Runtime lock is outside the candidate") from exc
        files = (SCHEMA_RELATIVE_PATH, lock_relative, *READER_INPUTS)
        # Check all path components without following links before modifying any.
        for relative in files:
            current = relative
            parent = root_fd
            for index, part in enumerate(relative.parts[:-1], 1):
                key = relative.parts[:index]
                if key not in dirs:
                    child = os.open(part, flags, dir_fd=parent)
                    opened.append(child)
                    facts = os.fstat(child)
                    if facts.st_uid != os.geteuid() or not stat.S_ISDIR(facts.st_mode):
                        raise ValueError("installed timeline schema input has a foreign owner or type")
                    dirs[key] = child
                parent = dirs[key]
            leaf = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            opened.append(leaf)
            facts = os.fstat(leaf)
            if facts.st_uid != os.geteuid() or not stat.S_ISREG(facts.st_mode):
                raise ValueError("installed timeline schema input has a foreign owner or type")
        for directory in dirs.values():
            # Explicit, umask-independent: the reader refuses group/other-writable dirs.
            os.fchmod(directory, 0o755)
        # Each replacement is private even if uv linked its original to cache.
        for relative in files:
            current = relative
            parent = dirs[relative.parts[:-1]]
            source_fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            opened.append(source_fd)
            facts = os.fstat(source_fd)
            if facts.st_uid != os.geteuid() or not stat.S_ISREG(facts.st_mode):
                raise ValueError("installed timeline schema input has a foreign owner or type")
            name = ".astrid-schema-" + uuid.uuid4().hex
            dest_fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                              0o600, dir_fd=parent)
            opened.append(dest_fd)
            with os.fdopen(os.dup(source_fd), "rb") as src, os.fdopen(os.dup(dest_fd), "wb") as dst:
                shutil.copyfileobj(src, dst)
            os.fchmod(dest_fd, 0o644)
            os.replace(name, relative.name, src_dir_fd=parent, dst_dir_fd=parent)
    except FileNotFoundError as exc:
        raise ValueError(f"staged Agent is missing: {current}") from exc
    except OSError as exc:
        raise ValueError("staged Agent has an aliased local canonical timeline schema input") from exc
    finally:
        for descriptor in reversed(opened):
            os.close(descriptor)


def _last_logged_error(log: Path, *, tail: int = 65536, after: int = 0) -> str | None:
    """The last ``error`` field the Runtime wrote to its service log, if any."""
    try:
        with log.open("rb") as stream:
            size = log.stat().st_size
            start = max(after, size - tail)
            stream.seek(start)
            text = stream.read().decode("utf-8", "replace")
    except OSError:
        return None
    decoder = json.JSONDecoder()
    found = None
    index = text.find("{")
    while index != -1:
        try:
            value, end = decoder.raw_decode(text, index)
        except ValueError:
            index = text.find("{", index + 1)
            continue
        if isinstance(value, dict) and isinstance(value.get("error"), str) and value["error"]:
            found = value["error"]
        index = text.find("{", end)
    return found


def _last_service_log(log: Path, *, tail: int = 8192) -> str:
    try:
        with log.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            stream.seek(max(0, size - tail))
            value = stream.read(tail)
    except FileNotFoundError:
        return "Service log capture: absent."
    except OSError as exc:
        # Keep the failure class useful while avoiding machine-specific error
        # strings or other details from the filesystem exception.
        return f"Service log capture: read_error={type(exc).__name__}."
    if not value:
        return f"Service log capture: empty (bytes={size})."
    text = value.decode("utf-8", "replace").strip()
    prefix = f"Service log capture: bytes={size}; tail_bytes={len(value)}; truncated={size > len(value)}."
    return f"{prefix}\n{text}" if text else prefix


def _door_endpoint_for_diagnostic(endpoint: object) -> str:
    """Return only a loopback host and port; never include URL secrets or paths."""
    if not isinstance(endpoint, str):
        return "<unavailable endpoint>"
    try:
        parsed = urlsplit(endpoint)
        # Accessing .port can raise for malformed or out-of-range ports.
        port = parsed.port
    except ValueError:
        return "<unparseable endpoint>"
    if parsed.hostname != "127.0.0.1":
        return "<non-loopback endpoint>"
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return "<unsupported-scheme endpoint>"
    suffix = str(port) if port is not None else "<no-port>"
    return f"{scheme}://127.0.0.1:{suffix}"


def _runtime_instance_for_diagnostic(value: object) -> str:
    """Emit only Runtime's random 128-bit hex instance identifiers."""
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{32}", value) is None:
        return "<unavailable>"
    return value


def _runtime_error_for_diagnostic(value: object) -> str:
    """Summarize known startup errors without exposing raw logs or paths."""
    message = str(value or "").casefold()
    if "admission" in message and ("refus" in message or "denied" in message):
        return "Runtime admission refusal (details withheld)"
    if "startup" in message or "start" in message:
        return "Runtime startup error (details withheld)"
    if message:
        return "Runtime status error (details withheld)"
    return "<none observed>"


def _door_discovery_for_diagnostic(data: Path) -> tuple[str, object]:
    """Read only the safe endpoint and instance fields from current discovery."""
    try:
        discovery = read_json(data / "runtime" / "discovery.json")
    except (OSError, ValueError):
        return "<discovery unavailable>", None
    if not discovery:
        return "<no discovery>", None
    return (_door_endpoint_for_diagnostic(discovery.get("door_endpoint")),
            discovery.get("runtime_instance_id"))


def _classify_services(services, ready_file: Path) -> tuple[str, dict | None, dict | None]:
    """Classify one health snapshot as ready, crashed, or still starting."""
    if not isinstance(services, list):
        services = []
    pack_host = next((service for service in services
                      if isinstance(service, dict) and service.get("name") == "pack-host"), None)
    failed = next((service for service in services
                   if isinstance(service, dict) and service.get("state") == "failed"), None)
    if failed is not None:
        return "crashed", pack_host, failed
    if pack_host and pack_host.get("state") == "running" and ready_file.is_file():
        return "ready", pack_host, None
    # A prior exit is historical evidence, not proof of terminal failure: the
    # supervisor may be restarting or the replacement may still be warming.
    # Only an explicit failed state is terminal; otherwise the declared
    # readiness deadline bounds the retry period.
    return "starting", pack_host, None


def _runtime_json(output: str) -> dict:
    """Runtime's one JSON result, after any stderr notes merged into output."""
    start = next((match.start() for match in re.finditer(r"^\{", output, re.MULTILINE)), 0)
    return json.loads(output[start:])


_PIN_REMEDY = ("Install a release manifest whose pins match this Agent, or change "
               "astrid/packs/runpod/pins.json in the Agent checkout to the pin you want to test.")


def _public_pin(value: object) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) else "<invalid>"


def _public_repository(value: object) -> str:
    identity = repository_identity(value)
    return f"https://{identity[0]}{identity[1]}" if identity is not None else "<invalid>"


def _public_version(value: object) -> str:
    return value if isinstance(value, str) and re.fullmatch(
        r"[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:\.dev[0-9]+)?", value) else "<invalid>"


def _check_lifecycle_pin(manifest: dict, agent: Path) -> None:
    """Refuse at install a lifecycle pin the staged Agent would refuse at every RunPod run.

    Stdlib only: the installer's import closure is a fixed file list.
    """
    pin = manifest.get("lifecycle")
    if pin is None:
        return  # older release manifests carry no lifecycle source
    path = agent / "astrid" / "packs" / "runpod" / "pins.json"
    try:
        canonical = json.loads(path.read_text(encoding="utf-8"))["sources"]["lifecycle"]
        expected = (canonical["repository"], canonical["revision"], canonical["version"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError("The staged Agent has no readable lifecycle pin in astrid/packs/runpod/pins.json.") from exc
    given = (pin.get("repo"), pin.get("sha"), pin.get("version"))
    equivalent = (repository_identity(given[0]) == repository_identity(expected[0])
                  and given[1:] == expected[1:])
    if not equivalent:
        raise ValueError(
            "The manifest's lifecycle pin differs from the staged Agent's canonical pin. "
            f"Manifest: repository {_public_repository(given[0])} revision {_public_pin(given[1])} "
            f"version {_public_version(given[2])}. "
            f"Agent (astrid/packs/runpod/pins.json): repository {_public_repository(expected[0])} "
            f"revision {_public_pin(expected[1])} version {_public_version(expected[2])}. {_PIN_REMEDY}")


def _npm_rules_allow(rules, value: str) -> bool:
    """npm's os/cpu/libc rule: a list of names, or negations written with a leading '!'."""
    if not rules:
        return True
    blocked = {rule[1:] for rule in rules if rule.startswith("!")}
    allowed = {rule for rule in rules if not rule.startswith("!")}
    return value not in blocked and (not allowed or value in allowed)


def _npm_target() -> tuple[str, str, str | None] | None:
    """This host as npm's (os, cpu, libc), from the installer's own platform map.

    None when the host is not a platform the installer supports; the check then
    makes no claim rather than failing an install that cannot have reached it.
    """
    try:
        system, _, cpu = platform_target().partition("-")
    except ValueError:
        return None
    os_name = {"macos": "darwin", "linux": "linux", "windows": "win32"}[system]
    libc = None
    if os_name == "linux":
        musl = any(True for root in ("/lib", "/usr/lib") for _ in Path(root).glob("ld-musl-*"))
        libc = "musl" if musl else "glibc"
    return os_name, cpu, libc


def _declared_entry(data: dict) -> str | None:
    """The file Node loads for the package's root import, when the manifest declares one."""
    exports = data.get("exports")
    if isinstance(exports, dict) and "." in exports:
        exports = exports["."]
    if isinstance(exports, dict):
        exports = next((exports[key] for key in ("import", "require", "default")
                        if isinstance(exports.get(key), str)), None)
    if isinstance(exports, str):
        return exports
    main = data.get("main")
    return main if isinstance(main, str) else None


def _package_complete(folder: Path, meta: dict) -> bool:
    """The installed package is the one the lock names and its declared entry exists."""
    try:
        data = json.loads((folder / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    if isinstance(meta.get("version"), str) and data.get("version") != meta["version"]:
        return False
    entry = _declared_entry(data)
    if not entry or "*" in entry or folder.name.startswith("@types/") or folder.parent.name == "@types":
        # No declared root file, a pattern npm resolves itself, or declarations only:
        # @types packages name a runtime file that their tarball never ships.
        return True
    target = folder / entry
    return any(candidate.is_file() for candidate in (target, target.with_name(target.name + ".js"),
                                                    target / "index.js"))


def _patch_gaps(remotion: Path) -> list[str]:
    """Reviewed postinstall patches whose postimage is not on disk (the postinstall never ran)."""
    gaps = []
    for manifest_path in sorted((remotion / "patches").glob("*.json")):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            package = manifest["package"]
            folder = remotion / "node_modules" / package
            metadata = json.loads((folder / "package.json").read_text(encoding="utf-8"))
            if metadata.get("version") != manifest["version"]:
                gaps.append(f"{package} (patch target)")
                continue
            for entry in manifest["files"]:
                target = folder / entry["path"]
                if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest() != entry["after_sha256"]:
                    gaps.append(f"{package}/{entry['path']} (postinstall patch)")
        except (OSError, ValueError, KeyError, TypeError):
            gaps.append(f"{manifest_path.name} (patch manifest)")
    return gaps


def _remotion_tree_gaps(remotion: Path, target: tuple[str, str, str | None] | None = None) -> list[str]:
    """What the lock promises for this platform but the tree does not hold, by package name.

    npm ci can exit 0 and leave package folders empty, tolerates failed optional
    packages silently, and does not run postinstall or link binaries when it
    fails part-way. The lock is the reference: every package that applies to
    this platform (os, cpu, libc) must be installed at its locked version with
    its declared entry file; links, workspace entries and other platforms are
    skipped; unconstrained optional packages are skipped because npm may drop
    them. The reviewed postinstall patches and the .bin links are checked too.
    An unreadable lock counts as a gap.
    """
    try:
        packages = json.loads((remotion / "package-lock.json").read_text(encoding="utf-8")).get("packages", {})
    except (OSError, ValueError, AttributeError):
        return ["package-lock.json"]
    host = target if target is not None else _npm_target()
    if host is None:
        return []
    os_name, cpu, libc = host
    modules = remotion / "node_modules"
    gaps = []
    needs_bin = False
    for key, meta in packages.items():
        if not key.startswith("node_modules/") or not isinstance(meta, dict) or meta.get("link"):
            continue
        if meta.get("optional") and not (meta.get("os") or meta.get("cpu") or meta.get("libc")):
            continue
        if not (_npm_rules_allow(meta.get("os"), os_name)
                and _npm_rules_allow(meta.get("cpu"), cpu)
                and (os_name != "linux" or libc is None or _npm_rules_allow(meta.get("libc"), libc))):
            continue  # npm never installs a package for another platform
        name = key[len("node_modules/"):]
        if not _package_complete(remotion / key, meta):
            gaps.append(name)
        needs_bin = needs_bin or bool(meta.get("bin"))
    if needs_bin and not (modules / ".bin").is_dir():
        gaps.append(".bin links")
    gaps.extend(_patch_gaps(remotion))
    return gaps


class Backend:
    def __init__(self, root: Path, log: Path, uv: Path, *, say=print,
                 process_control: str | None = None, managed_by: str | None = None):
        self.root, self.log, self.uv, self.say = root, log, uv, say
        # The public entry point keeps command diagnostics on the console until
        # it has resolved the selected roots and checked the log destination.
        self.console_diagnostics = False
        self.managed_by = managed_by
        # None keeps the workspace's current setting (strict on a new one).
        self.process_control = process_control
        if process_control:
            from runtime_protocol import platform

            platform.configure_process_control(process_control)  # this process signals too
        self.service = Service(root, log, self.run, say=say)
        # A no-systemd foreground stop can be retried after its owner record is
        # retired. Keep that receipt local to this controller so an initial
        # unvalidated service definition still requires an ownership check.
        self._foreground_stop_retired = False

    def run(self, argv, *, extra_env=None, cwd=None, timeout=1800, clean_bun_env=False,
            separate_stderr=False) -> str:
        # Never inherit a developer's Python import path or Runtime connection.
        env = {k: v for k, v in os.environ.items() if k not in {
            "PYTHONPATH", "PYTHONHOME", "ASTRID_WORKSPACE_ENDPOINT",
            "ASTRID_WORKSPACE_CREDENTIAL", "ASTRID_RUNTIME_SOURCE_MANIFEST",
            "ASTRID_RUNTIME_DATA_ROOT", "ASTRID_PACKS_PATH", "ASTRID_INSTALLER_OPERATION_ID",
            "ASTRID_TIMELINE_SCHEMA_PYTHONPATH"}
               and not (clean_bun_env and (k.startswith("BUN_") or k == "NODE_OPTIONS"))}
        env.update({"PYTHONIOENCODING": "utf-8"})
        env.update(extra_env or {})
        # A caller that parses stdout as a machine-readable result keeps stderr
        # (warnings, log lines) out of it; both still reach the install log.
        result = subprocess.run([str(s) for s in argv], cwd=cwd, env=env, check=False,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE if separate_stderr else subprocess.STDOUT,
                                encoding="utf-8", errors="replace", timeout=timeout)
        self.diagnostic(result.stdout)
        if separate_stderr and result.stderr:
            self.diagnostic(result.stderr)
        if result.returncode:
            raise subprocess.CalledProcessError(result.returncode, [str(argv[0])], output=result.stdout)
        return result.stdout.strip()

    def diagnostic(self, text: str) -> None:
        """Append command output or one installer line to the install log."""
        if not getattr(self, "console_diagnostics", False):
            try:
                with self.log.open("a", encoding="utf-8") as stream:
                    platform.owner_only(stream.fileno())
                    # Do not log inherited environments or credentials.
                    stream.write(text + "\n")
            except OSError:
                # Diagnostics must never prevent manager stop/recovery.
                self.console_diagnostics = True
        if getattr(self, "console_diagnostics", False) and text:
            getattr(self, "say", print)(text.rstrip("\n"))

    def install_remotion_dependencies(self, agent: Path, env: dict[str, str], npm: Path) -> bool:
        """Install the renderer's frozen dependencies, reusing an identical and complete tree."""
        remotion = agent / "remotion"
        lock_hash = hashlib.sha256((remotion / "package-lock.json").read_bytes()).hexdigest()
        modules = remotion / "node_modules"
        marker = modules / ".astrid-package-lock.sha256"
        # Each run states its own renderer result; a rolled-back run never leaves one behind.
        self._record_renderer(True)
        reusable = (modules.is_dir() and marker.is_file()
                    and marker.read_text(encoding="ascii").strip() == lock_hash)
        if not (reusable and not _remotion_tree_gaps(remotion)):
            # npm can exit 0 with package folders left empty (for example after a
            # TLS failure on every tarball). Drop the marker first so an interrupted
            # or incomplete run is never reused as complete.
            marker.unlink(missing_ok=True)
            # Node's official archives expose npm through this JavaScript entrypoint
            # on every OS; neither shell shims nor an ambient npm are required.
            try:
                self.run([env["ASTRID_NODE_EXECUTABLE"], npm, "ci", "--no-audit", "--no-fund"],
                         cwd=remotion, extra_env=env)
            except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                self.say(f"Rendering unavailable: Remotion npm ci failed ({self._command_failure(exc)}). Details are in the installer log at {self.log}; retry the install.")
                self._record_renderer(False, "tree")
                return False
            gaps = _remotion_tree_gaps(remotion)
            if gaps:
                self.say(f"Rendering unavailable: npm ci finished but {len(gaps)} renderer package(s) are incomplete, first {', '.join(gaps[:3])}. Details are in the installer log at {self.log}; retry the install.")
                self._record_renderer(False, "tree")
                return False
            marker.write_text(lock_hash + "\n", encoding="ascii")
        # Renders never download: fetch Remotion's browser now, once per Remotion
        # version into the shared cache (a no-op when it is already there).
        try:
            self.run([env["ASTRID_NODE_EXECUTABLE"], remotion / "scripts" / "fetch-shared-browser.mjs"],
                     cwd=remotion, extra_env=env)
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            self.say(f"Rendering unavailable: Remotion browser setup failed ({self._command_failure(exc)}). Check network access and retry the install.")
            self._record_renderer(False, "browser")
        return True

    def _record_renderer(self, ok: bool, reason: str | None = None) -> None:
        """The renderer result for this run's receipt; the receipt reads it after the run."""
        renderer = {"ok": ok} if ok else {"ok": False, "reason": reason or "tree"}
        self.outcomes = {**(getattr(self, "outcomes", None) or {}), "renderer": renderer}

    @staticmethod
    def _command_failure(exc: Exception) -> str:
        if isinstance(exc, subprocess.CalledProcessError):
            return f"exit code {exc.returncode}"
        if isinstance(exc, subprocess.TimeoutExpired):
            return "timed out"
        return str(exc)

    def runtime(self, version: Version | None, data: Path, *args, profile=False, timeout=1800) -> dict:
        python = version.python if version else Path(sys.executable)
        argv = [python, "-X", "utf8", "-I", "-m", "astrid_runtime", *args, "--data-root", str(data), "--json"]
        if profile and version:
            argv += ["--source-manifest", str(version.profile)]
        launch_env = dict(version.env) if version else {}
        launch_env.pop("ASTRID_INSTALLER_OPERATION_ID", None)
        try:
            output = self.run(argv, extra_env=launch_env or None, timeout=timeout)
        except subprocess.CalledProcessError as exc:
            # Runtime deliberately returns nonzero for a structured refusal.
            # Retain that result instead of losing it in subprocess's summary.
            try:
                result = _runtime_json(exc.output or "")
            except (TypeError, ValueError):
                raise RuntimeOperationError("Runtime command failed without a valid result.") from exc
            self._raise_runtime_error(result)
            raise RuntimeOperationError("Runtime command exited unsuccessfully.") from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeOperationError(f"Runtime command failed: {self._command_failure(exc)}") from exc
        try:
            result = _runtime_json(output)
        except (TypeError, ValueError) as exc:
            raise RuntimeOperationError("Runtime command returned an invalid result.") from exc
        self._raise_runtime_error(result)
        return result

    @staticmethod
    def _raise_runtime_error(result: dict) -> None:
        if not isinstance(result, dict):
            raise RuntimeOperationError("Runtime command returned an invalid result.")
        if result.get("ok") is False:
            error = result.get("error")
            if isinstance(error, dict):
                details = error.get("details")
                raise RuntimeOperationError(str(error.get("message") or "Runtime command failed."),
                                            details=details)
            raise RuntimeOperationError(str(error or "Runtime command failed."))

    def existing(self, data: Path) -> Version | None:
        record = self.service.recorded()
        if record.get("uninstalled"):
            return None
        version = current(self.root)
        if version is not None:
            return version if version.python.is_file() else None
        profile = data / "runtime" / "source-profiles" / "astrid.json"
        value = read_json(profile)
        if not value:
            return None
        environment = absolute(value["runtime_environment"])
        python = venv_python(environment)
        if not python.is_file():
            return None  # The bootstrap Runtime can inspect a retained workspace.
        return Version(environment.parent, python, profile,
                       {"PATH": str(python.parent) + os.pathsep + os.defpath},
                       managed_by=self.managed_by)

    def has_workspace(self, data: Path) -> bool:
        # A nonempty selected root is never mistaken for a fresh installation.
        return data.exists() and any(p.name != "logs" for p in data.iterdir())

    def reinstallable(self, data: Path) -> bool:
        record = self.service.recorded()
        return (record.get("owner") == "haus.astrid.runtime"
                and record.get("data_root") == str(data)
                and (data / "runtime" / "catalog.json").is_file())

    @staticmethod
    def _prior_chat_settings(old: Version | None, retained: dict | None = None) -> tuple[Path | None, dict[str, str]]:
        """Carry the selected chat store and supported options across updates."""
        values = retained or {}
        if old is not None:
            profile = read_json(old.profile)
            declaration_path = profile.get("service_declaration")
            if isinstance(declaration_path, str) and Path(declaration_path).is_absolute():
                declaration = read_json(Path(declaration_path))
                chat = next((row for row in declaration.get("services", [])
                             if isinstance(row, dict) and row.get("name") == "chat"), None)
                values = chat.get("env", {}) if isinstance(chat, dict) else values
        if not isinstance(values, dict):
            return None, {}
        cwd = values.get("ASTRID_ACP_CWD")
        chat_cwd = Path(cwd) if isinstance(cwd, str) and Path(cwd).is_absolute() else None
        option_names = {
            "ASTRID_ACP_PROFILE", "ASTRID_ACP_SESSION_DIR", "ASTRID_ACP_SYSTEM_PROMPT_FILE",
            "ASTRID_ACP_COMMAND",
        }
        options = {key: value for key, value in values.items()
                   if key in option_names and isinstance(value, str) and value}
        return chat_cwd, options

    def _selected_chat_settings(self, old: Version | None, data: Path, *, copy_from: Path | None = None) -> tuple[Path, dict[str, str]]:
        record = self.service.recorded()
        retained = record.get("chat_settings") if record.get("data_root") in {str(data), str(copy_from)} else None
        chat_cwd, chat_options = self._prior_chat_settings(old, retained)
        if chat_cwd is None:
            chat_cwd = Path(os.environ.get("ASTRID_ACP_CWD") or data / "chat")
        if copy_from is not None:
            # The full-root copy carries these stores too. No supervised R1
            # service may retain an absolute write path into the R0 source,
            # including an inherited setting or a symlink alias of that root.
            source_root = absolute(copy_from)
            def relocate(value):
                path = Path(value)
                resolved = path.resolve() if path.is_absolute() else path
                return str(data / resolved.relative_to(source_root)) if resolved.is_relative_to(source_root) else str(path)
            chat_cwd = Path(relocate(chat_cwd))
            for key in ("ASTRID_ACP_PROFILE", "ASTRID_ACP_SESSION_DIR", "ASTRID_ACP_SYSTEM_PROMPT_FILE", "ASTRID_ACP_COMMAND"):
                value = chat_options.get(key, os.environ.get(key, ""))
                chat_options[key] = relocate(value) if value else ""
        return chat_cwd, chat_options

    def _external_chat_command(self, command: str) -> bool:
        try:
            path = Path(command)
            resolved = path.resolve(strict=True)
            versions = (self.root / "versions").resolve()
            if sys.platform == "win32":
                # Node launches exe/com directly; cmd/bat go through cmd.exe.
                suffix = path.suffix.lower()
                launchable = suffix in {".exe", ".com", ".cmd", ".bat"}
                if suffix in {".cmd", ".bat"} and any(c in command for c in '\r\n"%'):
                    launchable = False
            else:
                launchable = os.access(resolved, os.X_OK)
            return (path.is_absolute() and resolved.is_file()
                    and launchable
                    and not resolved.is_relative_to(versions)
                    and not Path(os.path.abspath(path)).is_relative_to(Path(os.path.abspath(self.root / "versions"))))
        except (OSError, ValueError, RuntimeError):
            return False

    def repair_chat_command(self, version: Version) -> bool:
        """Repair a stale command in the installed service declaration."""
        profile = read_json(version.profile)
        declaration_path = profile.get("service_declaration")
        if not isinstance(declaration_path, str) or not Path(declaration_path).is_absolute():
            return False
        path = Path(declaration_path)
        declaration = read_json(path)
        chat = next((row for row in declaration.get("services", [])
                       if isinstance(row, dict) and row.get("name") == "chat"), None)
        if not isinstance(chat, dict) or not isinstance(chat.get("env"), dict):
            return False
        env = chat["env"]
        default = str(version.python.with_name("astrid.exe")) if sys.platform == "win32" else "astrid"
        command = env.get("ASTRID_ACP_COMMAND")
        if command == default or (isinstance(command, str) and self._external_chat_command(command)):
            return False
        env["ASTRID_ACP_COMMAND"] = default
        write_json(path, declaration)
        # Handled here without the user's help, so it belongs in the log, not the terminal.
        self.diagnostic("Previous chat command is unavailable or belongs to a versioned install; using the selected version's default.")
        return True

    def _declare_services(self, *, folder: Path, agent: Path, data: Path, python: Path,
                          bun: str, env: dict[str, str], old: Version | None, copy_from: Path | None = None) -> Path:
        """Run the candidate package's declaration API and write its profile input."""
        chat_cwd, chat_options = self._selected_chat_settings(old, data, copy_from=copy_from)
        command = chat_options.get("ASTRID_ACP_COMMAND")
        if command and not self._external_chat_command(command):
            self.diagnostic("Previous chat command is unavailable or belongs to a versioned install; using the selected version's default.")
            chat_options.pop("ASTRID_ACP_COMMAND", None)
        # Mask inherited commands so the selected package chooses its default.
        chat_options.setdefault("ASTRID_ACP_COMMAND", "")
        services_path = folder / "services.json"
        script = (
            "import json,sys; from pathlib import Path; "
            "from astrid.services import service_declaration; "
            "value=service_declaration(source_checkout=Path(sys.argv[1]), "
            "data_root=Path(sys.argv[2]), python=sys.argv[3], bun=sys.argv[4], "
            "chat_cwd=Path(sys.argv[5]) if sys.argv[5] else None); "
            "Path(sys.argv[6]).write_text(json.dumps(value, indent=2, sort_keys=True)+'\\n', encoding='utf-8')"
        )
        self.run(
            [python, "-X", "utf8", "-I", "-c", script, str(agent), str(data), str(python), bun,
             str(chat_cwd) if chat_cwd else "", str(services_path)],
            extra_env={**env, **chat_options, "ASTRID_INSTALL_PROGRAM_ROOT": str(self.root)},
        )
        declaration = read_json(services_path)
        for service in declaration.get("services", []):
            if isinstance(service, dict) and service.get("name") == "chat":
                service.setdefault("env", {})["ASTRID_INSTALL_PROGRAM_ROOT"] = str(self.root)
        write_json(services_path, declaration)
        return services_path

    def _installed_product_root(self, python: Path, env: dict[str, str]) -> Path:
        """Return the selected venv's installed Astrid product tree.

        The pinned source checkout is retained for provenance and non-wheel
        assets. Execution identity must instead bind to the noneditable files
        imported by the candidate interpreter.
        """
        probe = """import importlib.util,json,sys,sysconfig
modules={'host':'astrid.core.execution.generic_host','child':'astrid.core.execution.generic_host_worker','action':'astrid.packs.rendering.actions.render.run','client':'astrid_runtime_client','sdk':'astrid.sdk.invocation'}
print(json.dumps({'prefix':sys.prefix,'purelib':sysconfig.get_path('purelib'),'origins':{key:importlib.util.find_spec(module).origin for key,module in modules.items()}}))
"""
        try:
            value = json.loads(self.run(
                [python, "-X", "utf8", "-I", "-B", "-c", probe], extra_env=env,
            ))
            prefix_raw = Path(value["prefix"])
            product_raw = Path(value["purelib"])
            if not prefix_raw.is_absolute() or not product_raw.is_absolute():
                raise ValueError("selected interpreter paths must be absolute")
            prefix = prefix_raw.resolve(strict=True)
            product_root = product_raw.resolve(strict=True)
            selected_venv = python.parent.parent.resolve(strict=True)
            origins = value["origins"]
        except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError,
                subprocess.CalledProcessError) as exc:
            raise RuntimeError("The selected Python did not report an installed Astrid product tree.") from exc
        if (prefix != selected_venv or not product_root.is_relative_to(prefix)
                or not isinstance(origins, dict) or set(origins) != {
            "host", "child", "action", "client", "sdk",
        }):
            raise RuntimeError("The selected Python's product tree is outside its selected virtual environment.")
        for origin in origins.values():
            if not isinstance(origin, str):
                raise RuntimeError("The selected Python did not resolve every installed Astrid module.")
            path = Path(origin)
            if (not path.is_absolute() or not path.is_file()
                    or not path.resolve(strict=True).is_relative_to(product_root)
                    or any(part.is_symlink() for part in (path, *path.parents))):
                raise RuntimeError("The selected Python resolves Astrid code outside its installed product tree.")
        return product_root
    @staticmethod
    def _verify_local_timeline_schema(agent: Path) -> Path:
        """Verify the Agent's vendored schema against its Runtime source pin."""
        relative = Path("astrid/core/timeline/schema/timeline-config.schema.json")
        schema = agent / relative
        if not schema.is_file() or schema.is_symlink():
            raise ValueError("staged Agent is missing the local canonical timeline schema")
        lock = read_json(agent / "runtime.lock.json")
        files = lock.get("files") if isinstance(lock, dict) else None
        pin = files.get(relative.as_posix()) if isinstance(files, dict) else None
        if not isinstance(pin, dict) or pin.get("from") != "contract/schemas/timeline-config.schema.json":
            raise ValueError("staged Agent has no approved Runtime source pin for the local timeline schema")
        expected = pin.get("sha256")
        actual = "sha256:" + hashlib.sha256(schema.read_bytes()).hexdigest()
        if expected != actual:
            raise ValueError("staged Agent local timeline schema does not match its Runtime source pin")
        return schema

    def _verify_installed_timeline_schema(self, python: Path, product_root: Path,
                                          env: dict[str, str]) -> None:
        """Prove admission with the reader and validator the selected Python imports."""
        script = "\n".join((
            "import os,sys",
            "from pathlib import Path",
            "from astrid.core.rendering._local_schema import load_verified_schema",
            "from astrid.core.timeline import banodoco_schema as reader",
            "root = Path(sys.argv[1])",
            "schema = load_verified_schema(root, os.environ['ASTRID_TIMELINE_SCHEMA_PYTHONPATH'])",
            "if reader._shared_timeline_validator().schema != schema:",
            "    raise ValueError('installed timeline validator differs from verified schema')",
        ))
        self.run([python, "-X", "utf8", "-I", "-B", "-c", script, product_root], extra_env=env)

    def workspace(self, version: Version | None, data: Path) -> dict:
        interpreter = version if version is not None and version.python.is_file() else None
        value = self.runtime(interpreter, data, "workspace", "inspect")
        if not value.get("realm_id") or not value.get("realm_root"):
            raise ValueError("The selected workspace has no unambiguous identity.")
        absolute(value["realm_root"])
        return value

    @staticmethod
    def _discovery_owner_state(discovery: dict) -> str:
        """Classify one discovery snapshot without signaling or editing it."""
        if not isinstance(discovery, dict):
            raise RuntimeError("Runtime discovery owner identity is incomplete; refusing to change it.")
        pid = discovery.get("pid")
        birth = discovery.get("process_birth_id")
        if type(pid) is not int or pid <= 0 or not isinstance(birth, str) or not birth.strip():
            raise RuntimeError("Runtime discovery owner identity is incomplete; refusing to change it.")
        try:
            identity = platform.process_identity(pid)
        except OSError as exc:
            raise RuntimeError("Runtime discovery owner identity could not be observed; refusing to change it.") from exc
        if identity is None:
            return "stale"  # Proven absent; Runtime startup owns reconciliation.
        if identity.get("pid") != pid or platform.process_birth_matches(
                birth, str(identity.get("birth_id") or "")) is not True:
            raise RuntimeError("Runtime discovery owner identity changed; refusing to change it.")
        return "live"

    def source_checkout_ownership(self, data: Path, installed: Version | None = None) -> bool:
        """Resolve whether the selected workspace belongs to source checkouts.

        A live owner's captured identity is authoritative even when a managed
        version is selected. When stopped without a selected version, the
        retained Runtime source profile is admitted through Runtime's normal
        validator and its two paths must be Git checkout roots. A managed
        profile names the venv's installed product tree (``source_checkout``)
        and an unpacked Runtime archive (``runtime_checkout``); neither is a
        Git checkout root, so it cannot pass that check.
        """
        from astrid_runtime.bootstrap import SourceProfile
        from astrid_runtime.identity import validate_live_owner_identity
        from astrid_runtime.paths import RuntimePaths
        from astrid_runtime.runtime_boundary import LocalRuntimeBoundary
        from runtime_protocol.source_identity import validate_checkout_root

        paths = RuntimePaths.current(data_root=data)
        try:
            discovery_bytes = paths.discovery_path.read_bytes()
            discovery = json.loads(discovery_bytes)
        except FileNotFoundError:
            discovery_bytes = None
            discovery = None
            state = "stopped"
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("Runtime discovery owner identity cannot be read; refusing to change it.") from exc
        else:
            state = self._discovery_owner_state(discovery)

        def check_discovery_unchanged() -> None:
            try:
                current_bytes = paths.discovery_path.read_bytes()
            except FileNotFoundError:
                current_bytes = None
            except OSError as exc:
                raise RuntimeError("Runtime discovery owner identity cannot be read; refusing to change it.") from exc
            if current_bytes != discovery_bytes:
                raise RuntimeError("Runtime discovery owner identity changed; refusing to change it.")

        live_identity = None
        if state == "live":
            try:
                instance_id = discovery.get("runtime_instance_id")
                endpoint = discovery.get("endpoint")
                if not isinstance(instance_id, str) or not instance_id or not isinstance(endpoint, str) or not endpoint:
                    raise ValueError("Runtime discovery owner identity is incomplete; refusing to change it.")
                boundary = LocalRuntimeBoundary()
                health = boundary.owner_startup_identity(endpoint=endpoint, instance_id=instance_id)
                live_identity = validate_live_owner_identity(health, instance_id=instance_id)
                # Bind the OS and HTTP observations to the same advertisement.
                check_discovery_unchanged()
            except Exception as exc:
                raise RuntimeError("Live Runtime startup identity cannot be verified; refusing to change it.") from exc
            if live_identity.get("managed_by") == "source":
                if installed is not None:
                    raise RuntimeError("Live Runtime source identity conflicts with the selected managed version; refusing to change it.")
                return True

        # Managed profiles can name release archives rather than Git checkouts.
        # Selection does not, by itself, establish the live owner's identity.
        if installed is not None:
            check_discovery_unchanged()
            return False

        profile_path = paths.source_profiles_dir / "astrid.json"
        if not os.path.lexists(profile_path):
            if state == "stale" and installed is None:
                raise RuntimeError("Stale Runtime discovery has no retained configuration to verify; refusing to change it.")
            check_discovery_unchanged()
            return False
        try:
            profile = SourceProfile.load(profile_path, expected_profile="astrid")
            for raw in (profile.runtime_checkout, profile.source_checkout):
                validate_checkout_root(absolute(raw))
        except Exception as exc:
            raise ValueError(f"Retained Runtime source configuration cannot be verified: {exc}") from exc
        if live_identity is not None:
            raise RuntimeError("Live Runtime identity conflicts with retained source checkout configuration; refusing to change it.")
        check_discovery_unchanged()
        return True

    @staticmethod
    def _stop_failure(exc: Exception) -> RuntimeOperationError:
        details = getattr(exc, "details", None)
        return RuntimeOperationError(str(exc), details=details)

    @staticmethod
    def _downstream_stop_failure(exc: Exception) -> RuntimeOperationError:
        """Keep post-C1 failures as context, never as a lifecycle refusal."""
        details = getattr(exc, "details", None)
        return RuntimeOperationError(str(exc), details={"cause_details": details})

    def _pending_restore_selection(self, data: Path):
        """Supply Runtime's narrow context for replaying an interrupted restore."""
        journal_path = self.root / "update-transaction.json"
        active = getattr(self, "_update_transaction", None)
        transaction = active[0] if isinstance(active, tuple) and len(active) == 2 else None
        recovering = bool(isinstance(active, tuple) and len(active) == 2 and active[1])
        if not os.path.lexists(journal_path):
            if recovering:
                raise ValueError("The pending restore journal disappeared before stop admission.")
            return None
        if linked(journal_path) or not journal_path.is_file():
            raise ValueError("The pending restore journal must be a regular, unlinked file.")
        try:
            on_disk = read_json(journal_path)
        except (OSError, UnicodeError, ValueError) as exc:
            raise ValueError("The pending restore journal is unreadable or malformed.") from exc
        if recovering and on_disk != transaction:
            raise ValueError("The on-disk restore journal changed before stop admission.")
        if not recovering or on_disk.get("step") != "recovering":
            return None
        if (not isinstance(on_disk, dict)
                or on_disk.get("format") != "astrid-install-update/v1"
                or on_disk.get("step") != "recovering"
                or absolute(on_disk.get("data_root", "")) != absolute(data)):
            raise ValueError("The pending restore journal does not match this recovery.")
        if on_disk.get("transaction_kind") not in (None, "migration"):
            return None
        backup = on_disk.get("backup")
        if backup is None:
            return None
        realm = on_disk.get("realm")
        if (not isinstance(backup, dict) or not backup.get("root")
                or not isinstance(realm, dict) or not isinstance(realm.get("realm_root"), str)
                or not isinstance(realm.get("realm_id"), str)
                ):
            raise ValueError("The pending restore journal has incomplete recovery identity.")
        from astrid_runtime.bootstrap import RestoreSelection

        return RestoreSelection(journal_path=journal_path, selection_path=self.service.selection)

    def preflight_stop(self, data: Path) -> None:
        """Read-only C1 admission before installer preparation or writes."""
        try:
            from astrid_runtime.bootstrap import preflight_stop
            from astrid_runtime.paths import RuntimePaths

            paths = RuntimePaths.current(data_root=data)
            restore_selection = self._pending_restore_selection(data)
            if restore_selection is not None and (self.service.recorded() or {}).get("foreground") is not None:
                raise ValueError("Restore recovery refuses a retained foreground process record.")
            if restore_selection is None and not paths.runtime_support.exists():
                return
            preflight_stop(paths, restore_selection=restore_selection)
        except Exception as exc:
            raise self._stop_failure(exc) from exc

    def preflight_update(self, version: Version | None, data: Path) -> None:
        """Explicit update entry only; ordinary lifecycle preflight is unchanged."""
        try:
            with self.legacy_update_stop(version, data):
                pass
        except Exception as exc:
            raise self._stop_failure(exc) from exc

    def _legacy_linux_update(self, version: Version | None) -> bool:
        return (version is not None and version.release == 15 and version.managed_by is None
                and self.managed_by != "pinokio" and self.service.system == "linux")

    def _managed_update_version(self, version):
        update = getattr(self, "_update_transaction", None)
        if (update is None or version is None or version.managed_by is not None
                or self.managed_by == "pinokio" or self.service.system != "linux"):
            return False
        transaction = update[0]
        return (transaction.get("transaction_kind") in {None, "migration"}
                and Version.load(transaction["old"]).release == 15
                and version.document() in (Version.load(transaction["old"]).document(), transaction.get("candidate")))

    @contextmanager
    def legacy_update_stop(self, version: Version | None, data: Path, *, realm=None):
        """Read-only R15 admission before update staging, retaining its manager.

        A detached predecessor is deliberately left running with all existing
        selection/data/journal bytes intact. Retry the normal update after its
        ordinary lifecycle exit; that retry must independently prove quiescence.
        No new pending ledger or automatic reboot/old-CLI stop is introduced.
        """
        if not (self._legacy_linux_update(version) or self._managed_update_version(version)):
            yield None
            return
        from astrid_runtime.bootstrap import inspect_upgrade_stop
        from astrid_runtime.paths import RuntimePaths
        from astrid_runtime.runtime_boundary import LocalRuntimeBoundary

        active = getattr(self, "_legacy_stop_admission", None)
        boundary = getattr(self, "_stop_boundary", None)
        if boundary is None:
            boundary = self._stop_boundary = LocalRuntimeBoundary()
        inspection = inspect_upgrade_stop(RuntimePaths.current(data_root=data), boundary)
        selected = current(self.root)
        if version != selected and self._managed_update_version(version):
            # Before switching, a migration may use the candidate offline.
            # Only independently quiescent recovery may select the actual old
            # registered version instead of that offline command's version.
            if inspection.owner is not None or not self._managed_update_version(selected):
                raise RuntimeOperationError("The live managed update version changed before stop.", details={"safe": False})
            version = selected
        self._validate_legacy_foreground(inspection)
        if realm is not None and (inspection.realm_id != realm["realm_id"]
                                  or str(inspection.realm_root) != realm["realm_root"]):
            raise RuntimeOperationError("The update workspace changed before stop admission.",
                                        details={"safe": False})
        owner = inspection.owner
        process = getattr(boundary, "_process", None)
        retained = getattr(process, "_runtime_native_authority", None)
        registration = os.path.lexists(self.service.path) or bool(self.service._systemd_links())
        if (owner is not None and retained is not None and getattr(process, "pid", None) == owner["pid"]
                and not registration and getattr(self, "_systemd_update_session", None) is None):
            # Preserve PR130's existing original-child path. Only its already
            # retained native object qualifies; do not reacquire from a PID or
            # promote a foreground selection/Popen observation into authority.
            retained.verify({"pid": owner["pid"], "birth_id": owner["process_birth_id"],
                             "uid": platform.current_user()})
            yield None
            return
        if active is not None and not active.consumed and active.version == version and active.data == data:
            active.validate(inspection)
            yield active
            return
        with self._legacy_update_manager(version, data, owner) as supervisor:
            admission = _LegacyStopAdmission(self, version, data, inspection, supervisor)
            admission.validate(inspection)
            previous = getattr(self, "_legacy_stop_admission", None)
            self._legacy_stop_admission = admission
            try:
                yield admission
            finally:
                self._legacy_stop_admission = previous

    def _validate_legacy_foreground(self, inspection):
        """A saved foreground claim can veto, never authorize, an update."""
        foreground = self.service.recorded().get("foreground")
        if foreground is None:
            return
        if (not isinstance(foreground, dict) or type(foreground.get("pid")) is not int
                or foreground["pid"] <= 0 or not isinstance(foreground.get("birth_id"), str)
                or not foreground["birth_id"]):
            raise RuntimeOperationError("The retained foreground identity is incomplete.", details={"safe": False})
        owner = inspection.owner
        if owner is not None:
            if (foreground["pid"] != owner["pid"]
                    or platform.process_birth_matches(foreground["birth_id"], owner["process_birth_id"]) is not True):
                raise RuntimeOperationError("The foreground claim differs from the authenticated Runtime owner.",
                                            details={"safe": False})
        else:
            boundary = self._stop_boundary
            try:
                if boundary.is_pid_alive(foreground["pid"]) or boundary.process_birth_identity(foreground["pid"]) is not None:
                    raise ValueError("retained PID is present or reused")
            except Exception as exc:
                raise RuntimeOperationError("The retained foreground process is present, reused or unobservable; update refused.",
                                            details={"safe": False}) from exc

    @contextmanager
    def _legacy_update_manager(self, version, data, owner):
        """Read-only manager admission, also used with existing RestoreSelection."""
        from .choices import resolve_choices

        with ExitStack() as lifetime:
            record = self.service.recorded()
            supervisor = None
            # A recorded foreground process has no independently retained
            # authority in a fresh updater. A configured unit must authenticate
            # its real manager; manager absence must not downgrade to PID stop.
            registration = os.path.lexists(self.service.path) or bool(self.service._systemd_links())
            if registration and (not self.service.path.is_file() or self.service.path.is_symlink()
                                 or record.get("foreground")):
                raise RuntimeOperationError("The legacy systemd registration changed or is ambiguous; update refused.",
                                            details={"safe": False})
            if registration:
                update = getattr(self, "_update_transaction", None)
                recovery = ({"recovery": update} if owner is None and update is not None
                            and update[1] is True and update[0].get("step") in {"recovering", "rollback_selected"}
                            and isinstance(update[0].get("candidate"), dict)
                            and update[0].get("transaction_kind") in {None, "migration"}
                            else {})
                session = getattr(self, "_systemd_update_session", None)
                options = {**recovery, **({"session": session} if session is not None else {})}
                retained = getattr(self, "_update_authority", None)
                holder = retained if retained is not None else lifetime
                supervisor = holder.enter_context(
                    self.service.prepare_supervised_upgrade_stop(version, data, owner, **options))
                admitted_session = getattr(supervisor, "session", None)
                if session is None and admitted_session is not None:
                    self._systemd_update_session = admitted_session
                    holder.callback(setattr, self, "_systemd_update_session", None)
            elif not isinstance(record.get("foreground"), dict) and resolve_choices(
                    saved=record.get("choices"), existing_install=True)["autostart"]:
                raise RuntimeOperationError("The enabled legacy service has no verifiable registration; update refused.",
                                            details={"safe": False})
            elif owner is not None:
                raise RuntimeOperationError(
                    "Update deferred: this detached Release 15 Runtime has no retained stop authority. "
                    "Let it finish its normal lifecycle, then run the normal update at restart; "
                    "selection, workspace and pending work are preserved.",
                    details={"safe": False, "deferred_until_quiescent": True},
                )
            yield supervisor

    def pinokio_stopped(self, data: Path) -> bool:
        """Admit a receipt-free old Stop only under stopped-update custody.

        Old Runtimes remove both owner publications on successful Stop. C1's
        newer completed-stop receipt is neither required nor manufactured here.
        Any remaining publication/foreground claim keeps the normal C1 path.
        """
        custody = getattr(self, "_pinokio_custody", None)
        if self.managed_by != "pinokio" or custody is None:
            return False
        custody.check()
        if self._pending_restore_selection(data) is not None:
            return False  # Restore gaps retain C1's final selection fence.
        from astrid_runtime.paths import RuntimePaths

        paths = RuntimePaths.current(data_root=data)
        if (os.path.lexists(paths.discovery_path) or os.path.lexists(paths.instance_lock_path)
                or self.service.recorded().get("foreground") is not None):
            return False
        # Repeat the read-only durable work/refusal checks at the stop boundary.
        # Custody excludes canonical Start throughout this check and activation.
        self.preflight_stop(data)
        custody.check()
        return True

    def publish_launch_admission(self, version: Version, data: Path) -> None:
        """Refresh the selected install's launch action before its first C1 stop."""
        if self.managed_by == "pinokio":
            return
        session = getattr(self, "_systemd_update_session", None)
        if session is not None:
            # Preserve the admitted stopped definition until the single C2
            # register step. Never issue a fresh systemctl reload here.
            session.guard()
            return
        self.service.publish_launch_admission(version, data)

    def check_update_manager(self):
        session = getattr(self, "_systemd_update_session", None)
        if session is not None:
            session.guard()

    def stop(self, version: Version | None, data: Path, *, stop_manager=None) -> dict | None:
        """Run Runtime's single fenced stop and validated manager handoff.

        Returns C1's result; callers that ignore it are unaffected.
        """
        lifetime = ExitStack()
        try:
            # This adapter belongs only to an explicitly entered update or
            # recovery context. Repair/uninstall/ordinary retained-child stop
            # keep Runtime's existing (PR130 fail-closed) authority path.
            update = getattr(self, "_update_transaction", None)
            active = getattr(self, "_legacy_stop_admission", None)
            admission = None
            restore_selection = self._pending_restore_selection(data)
            supervised = self._legacy_linux_update(version) or self._managed_update_version(version)
            legacy_restore = restore_selection is not None and supervised
            restore_manager = (lifetime.enter_context(self._legacy_update_manager(version, data, None))
                               if legacy_restore else None)
            if (restore_selection is None and supervised
                    and (update is not None or active is not None)):
                realm = update[0]["realm"] if update is not None else None
                admission = lifetime.enter_context(self.legacy_update_stop(version, data, realm=realm))
            from astrid_runtime.bootstrap import down
            from astrid_runtime.paths import RuntimePaths
            from astrid_runtime.runtime_boundary import LocalRuntimeBoundary
            from runtime_protocol import process_control

            record = self.service.recorded()
            if record and (record.get("owner") != LABEL
                           or record.get("program_root") != str(self.root)
                           or record.get("data_root") != str(data)):
                raise ValueError("The service record does not match the selected installation.")
            paths = RuntimePaths.current(data_root=data)
            if (self.managed_by != "pinokio" and self.service.system == "linux"
                    and self._foreground_stop_retired
                    and not record.get("foreground")
                    and not paths.discovery_path.exists()
                    and not paths.instance_lock_path.exists()
                    and not self.service.systemd()):
                return None
            prior_control = process_control.read_setting(paths.runtime_support)
            platform.configure_process_control(self.process_control or prior_control)
            boundary = getattr(self, "_stop_boundary", None)
            if boundary is None:
                boundary = self._stop_boundary = LocalRuntimeBoundary()
            # The pinned Runtime's C1 fence proves matching stale publications
            # before cleanup and refuses inconsistent or uncertain identities.
            # It never signals the process that reused the recorded PID.
            foreground = (record or {}).get("foreground")
            if foreground is not None and not isinstance(foreground, dict):
                raise ValueError("The selected foreground process record is malformed.")
            if restore_selection is not None and foreground is not None:
                raise ValueError("Restore recovery refuses a retained foreground process record.")
            # CLI entry already preflighted; down takes fresh C1 admission for
            # every stop, including recovery and rollback.
            discovery = read_json(paths.discovery_path)
            if discovery and (type(discovery.get("pid")) is not int
                              or discovery["pid"] <= 0
                              or not isinstance(discovery.get("process_birth_id"), str)
                              or not discovery["process_birth_id"].strip()):
                raise ValueError("Runtime discovery owner identity is incomplete; refusing to stop it.")
            owner_pid = discovery.get("pid") if isinstance(discovery, dict) else None
            if type(owner_pid) is not int or owner_pid <= 0:
                owner_pid = None
            # Read-only OS-manager probe. It stays ahead of C1 on every platform:
            # the in-callback recheck runs after Runtime's owner stop and its
            # refusals are downstream-classified. C1 busy admission runs later in
            # down(), so a probe refusal can be reported before the busy message.
            launchd_identity = None
            if self.managed_by != "pinokio" and admission is None and not legacy_restore:
                launchd_identity = self.service.validate_stop_target(version, data, owner_pid=owner_pid)
            def stop_selected_manager():
                current_record = self.service.recorded()
                if current_record and (current_record.get("owner") != LABEL
                                       or current_record.get("program_root") != str(self.root)
                                       or current_record.get("data_root") != str(data)):
                    raise ValueError("The service record changed before manager stop.")
                if ((current_record or {}).get("foreground") != foreground
                        or (record and not current_record)):
                    raise ValueError("The selected service owner changed before manager stop.")
                if legacy_restore:
                    # RestoreSelection owns realm/publication absence even
                    # across a missing catalog. Keep manager admission read-only:
                    # never turn that absence into a mutable-label stop.
                    if restore_manager is not None:
                        restore_manager.validate(None)
                        restore_manager.assert_stopped()
                elif admission is not None:
                    # The exact supervisor invocation already stopped under
                    # C1. Never follow it with a mutable-label stop/disable.
                    admission.verify_stopped()
                elif self.managed_by != "pinokio":
                    if not current_record:
                        if self.service.login_service_exists():
                            raise ValueError("No selected service record authorizes this stop.")
                    else:
                        if (current_record or {}).get("foreground") is None:
                            if self.service.system == "darwin":
                                checked_identity = self.service.validate_stop_target(
                                    version, data, owner_pid=owner_pid,
                                    expected_identity=launchd_identity, require_stopped=True)
                                if launchd_identity is None and checked_identity is not None:
                                    self.service._validated_launchd_stop = None
                                    self.service._validated_launchd_stop_checked = False
                                    raise ValueError("A launchd service appeared after the C1 stop admission.")
                            else:
                                self.service.validate_stop_target(version, data, owner_pid=owner_pid)
                            self.service.disable()
                            self.service.stop()
                if stop_manager is not None:
                    stop_manager()

            def stop_selected_foreground():
                current_record = self.service.recorded()
                if ((current_record or {}).get("owner") != LABEL
                        or (current_record or {}).get("program_root") != str(self.root)
                        or (current_record or {}).get("data_root") != str(data)
                        or (current_record or {}).get("foreground") != foreground):
                    raise ValueError("The foreground selection changed before signal; refusing to stop it.")
                self.service.stop_foreground(expected=foreground)

            extra = ({"supervised_stop": admission, "on_stop_admitted": admission.admit}
                     if admission is not None else {})
            result = down(paths, boundary, stop_manager=stop_selected_manager,
                          stop_foreground=(stop_selected_foreground
                                           if admission is None and restore_selection is None and isinstance(foreground, dict) else None),
                          restore_selection=restore_selection, **extra)
            completed_supervisor = admission.supervisor if admission is not None else restore_manager
            completed_session = getattr(completed_supervisor, "session", None)
            if completed_session is not None:
                try:
                    completed_session.c1_complete(completed_supervisor)
                except Exception as exc:
                    raise self._downstream_stop_failure(exc) from exc
            if admission is not None:
                admission.consumed = True
                if update is not None and admission.systemd_enabled is not None:
                    # Refresh actual enablement only after fresh cold C1. A
                    # stale saved choice/journal must not change the service.
                    update[0]["legacy_systemd_enabled"] = admission.systemd_enabled
            if legacy_restore and restore_manager is not None and update is not None:
                # The existing recovery writer persists this preference after
                # its absence fence; it grants no stop authority.
                update[0]["legacy_systemd_enabled"] = restore_manager.enabled_state
        except Exception as exc:
            raise self._stop_failure(exc) from exc
        finally:
            lifetime.close()

        # The Runtime fence has been released and C1 succeeded. Keep failures
        # from local bookkeeping downstream of the original lifecycle report.
        try:
            if self.process_control:
                self._write_process_control(data)
            # Retire only the unchanged foreground record after C1 completed.
            foreground = (record or {}).get("foreground")
            if isinstance(foreground, dict):
                selected = self.service.recorded()
                if selected.get("foreground") == foreground:
                    selected.pop("foreground")
                    write_json(self.service.selection, selected)
                    self.service._foreground_process = None
                    self._foreground_stop_retired = True
                    stale = getattr(self.service, "stale_foreground", None)
                    if stale:
                        self.diagnostic(stale)
                        self.service.stale_foreground = None
        except Exception as exc:
            raise self._downstream_stop_failure(exc) from exc
        return result

    @staticmethod
    def _backup_ignored(source: Path, parent: Path, names, *, support: bool) -> set[str]:
        ignored = set()
        if support and parent == source:
            ignored.add("logs")
        if support and parent == source / "runtime":
            ignored.update({"realms", "discovery.json", "instance.lock", "bootstrap.lock"})
        for name in set(names) - ignored:
            entry = parent / name
            if linked(entry):
                raise ValueError(f"Backup refused a linked entry: {entry}")
        return ignored.intersection(names)

    def _backup_size(self, source: Path, *, support=False) -> int:
        """Measure the same entries admitted by the support/clone copy."""
        def failed(error):
            raise error

        size = 0
        for folder, directories, files in os.walk(source, onerror=failed):
            parent = Path(folder)
            ignored = self._backup_ignored(source, parent, directories + files, support=support)
            directories[:] = [name for name in directories if name not in ignored]
            size += sum((parent / name).stat().st_size for name in files if name not in ignored)
        return size

    def _copy(self, source: Path, destination: Path, *, clone=False, support=False) -> None:
        from runtime_protocol.fsclone import clone_or_copy_file

        def copy_file(src, dst):
            src, dst = Path(src), Path(dst)
            if linked(src):
                raise ValueError(f"Backup refused a linked entry: {src}")
            if clone:
                clone_or_copy_file(src, dst)
            else:
                shutil.copy2(src, dst)
            return str(dst)

        def ignore(folder, names):
            return self._backup_ignored(source, Path(folder), names, support=support)

        shutil.copytree(source, destination, copy_function=copy_file, ignore=ignore)

    def backup(self, version: Version, data: Path, realm: dict) -> dict:
        from runtime_protocol import platform
        destination = self.root / "backups" / uuid.uuid4().hex[:12]
        kind = "clone" if self.service.system == "darwin" else "runtime"
        realm_root = absolute(realm["realm_root"])
        if kind != "clone":
            size = self._backup_size(realm_root) + self._backup_size(data, support=True)
            margin = max(256 * 1024 * 1024, size // 10)
            platform.private_directory(destination.parent)
            if shutil.disk_usage(self.root).free < size + margin:
                raise BackupSpaceError("There is not enough free disk space to back up your workspace.")
        try:
            platform.private_directory(destination)
            if kind == "clone":
                self._copy(realm_root, destination / "realm", clone=True)
            else:
                # The backup CLI uses authenticated RPC. Start only the neutral
                # daemon (no foreground service supervisor and no browser door).
                try:
                    # The installer owns this bounded, doorless backup daemon.
                    # Invoke the neutral bootstrap directly under installer
                    # custody; public `up` routes managed installs to their
                    # canonical service and must not be used for this job.
                    script = ("from pathlib import Path; import sys; "
                              "from astrid_runtime.bootstrap import BootstrapConfig, bootstrap; "
                              "from astrid_runtime.paths import RuntimePaths; "
                              "from astrid_runtime.runtime_boundary import LocalRuntimeBoundary; "
                              "bootstrap(RuntimePaths.current(data_root=Path(sys.argv[1])), "
                              "LocalRuntimeBoundary(), BootstrapConfig(source_manifest=Path(sys.argv[2])))")
                    self.run([version.python, "-X", "utf8", "-I", "-c", script, data, version.profile],
                             extra_env=dict(version.env))
                    self.runtime(version, data, "backup", "--destination", str(destination / "realm"))
                finally:
                    self.stop(version, data)
            self._copy(data, destination / "support", clone=kind == "clone", support=True)
            result = {"root": str(destination), "kind": kind}
            write_json(destination / "backup.json", result)
            return result
        except BaseException:
            if destination.exists():
                remove_pack_tree(destination)
            raise

    def remove_history_guards(self, candidate: Version, realm_root: str, realm_id: str) -> str | None:
        """Prepare the stopped realm; return a warning reason if the candidate cannot answer.

        An explicit Runtime refusal still blocks rollback. An unavailable
        candidate must not permanently prevent reactivation of the old version.
        """
        root = absolute(realm_root)
        if not isinstance(realm_id, str) or not realm_id:
            raise ValueError("History guard rollback requires the exact realm identity.")
        # Use the candidate's offline protocol CLI, not the Agent-facing CLI.
        argv = [candidate.python, "-X", "utf8", "-I", "-m", "runtime_protocol.cli",
                "remove-history-guards", "--root", str(root),
                "--confirm", f"REMOVE HISTORY GUARDS {realm_id}"]
        env = dict(candidate.env)
        env.pop("ASTRID_INSTALLER_OPERATION_ID", None)
        failure = "Could not remove history guards before activating the previous Runtime"
        exit_code = 0
        try:
            # Bound detached database inspection like the installer schema probe.
            output = self.run(argv, extra_env=env, timeout=120)
        except subprocess.TimeoutExpired:
            return "candidate Runtime command timed out after 120 seconds"
        except OSError:
            return "candidate Runtime interpreter could not be started"
        except subprocess.CalledProcessError as exc:
            exit_code = exc.returncode
            output = exc.output or ""
        try:
            result = _runtime_json(output)
        except (TypeError, ValueError):
            # Only argparse's exact unknown-subcommand diagnostic means an
            # older candidate does not implement this optional maintenance step.
            if exit_code == 2 and isinstance(output, str) and re.search(
                r"(?m)^astrid-runtime-protocol: error: argument command: invalid choice: 'remove-history-guards' \(choose from ",
                output,
            ):
                return None
            return f"candidate Runtime returned no valid result (exit {exit_code})"
        error = result.get("error") if isinstance(result, dict) else None
        if isinstance(result, dict) and result.get("ok") is False and isinstance(error, dict):
            # The candidate has classified an exact historical realm. Layer 1
            # exists only on U33, not on canonical predecessors or legacy v23.
            if error.get("code") == "validation_error" and error.get("message") in (
                "history guard rollback requires exact canonical U33",
                "canonical runtime_schema table is missing",
            ):
                return None
            message = error.get("message") or "Runtime refused the operation."
            raise RuntimeOperationError(f"{failure}: {message}")
        if exit_code:
            return f"candidate Runtime exited unsuccessfully (exit {exit_code})"
        if (not isinstance(result, dict) or result.get("ok") is not True
                or result.get("realm_id") != realm_id
                or type(result.get("changed")) is not bool
                or type(result.get("history_guard_layer")) is not int
                or result["history_guard_layer"] != 0):
            return "candidate Runtime did not verify the removal"
        return None

    def restore(self, old: Version, data: Path, realm: dict, backup: dict) -> None:
        if platform.sys.platform == "win32":
            platform.private_directory(data)
        destination = Path(backup["root"])
        realm_root = absolute(realm["realm_root"])
        restored = realm_root.with_name(realm_root.name + ".restore-" + uuid.uuid4().hex[:8])
        if backup["kind"] == "clone":
            self._copy(destination / "realm", restored, clone=True)
        else:
            # The offline restore API is the same authenticated implementation
            # behind `astrid-runtime restore`, without starting a damaged schema.
            script = ("from pathlib import Path; from runtime_protocol.backup import restore_backup; import sys; "
                      "key=Path(sys.argv[3]); "
                      "restore_backup(sys.argv[1],sys.argv[2],**({'key_path':key} if key.is_file() else {}))")
            retained_key = destination / "support" / "runtime" / "backup-auth.key"
            self.run([old.python, "-X", "utf8", "-I", "-c", script, destination / "realm", restored, retained_key],
                     extra_env=old.env)
        failed = realm_root.with_name(realm_root.name + ".failed-" + uuid.uuid4().hex[:8])
        # Recovery may replay after a process was killed between the two
        # renames. In that state the original is already absent and restoring
        # the retained backup is the required idempotent continuation.
        if realm_root.exists():
            platform.replace_path(realm_root, failed)
        try:
            platform.replace_path(restored, realm_root)
        except BaseException:
            if failed.exists() and not realm_root.exists():
                platform.replace_path(failed, realm_root)
            raise
        for failed_copy in sorted(path for path in realm_root.parent.glob(realm_root.name + ".failed-*")
                                  if path.is_dir() and not path.is_symlink()):
            self.say(f"The failed update's workspace copy is kept at {failed_copy}. You can delete it once Astrid works.")
        # Restore all support metadata, preserving unselected realms and extras.
        def copy_support(source: Path, target: Path) -> None:
            if source.is_dir():
                # copytree recreates inherited, unprotected Windows DACLs.
                platform.private_directory(target)
                for entry in source.iterdir():
                    copy_support(entry, target / entry.name)
                shutil.copystat(source, target)
            else:
                # A killed support restore must leave each file absent or
                # complete. A truncated catalog would block Runtime admission
                # before the retained realm could be restored on the next run.
                if source.name == "catalog.json" and target.parent.name == "runtime":
                    from astrid_runtime.bootstrap import _read_catalog
                    from astrid_runtime.io import atomic_write_json
                    from astrid_runtime.paths import RuntimePaths

                    support_root = source.parent.parent
                    retained_paths = RuntimePaths.current(data_root=support_root)
                    catalog = _read_catalog(replace(retained_paths, catalog_path=source))
                    realm_id = str(catalog.get("selected_realm_id") or "")
                    selected = next((row for row in catalog.get("realms", [])
                                     if str(row.get("realm_id")) == realm_id), None)
                    expected_realm = str(realm.get("realm_id") or "")
                    expected_root = absolute(realm.get("realm_root", ""))
                    if (selected is None or realm_id != expected_realm
                            or absolute(selected.get("data_root", "")) != expected_root):
                        raise ValueError("The retained Runtime catalog does not match the restore realm.")
                    atomic_write_json(target, catalog)
                    return
                descriptor, temporary_name = platform.private_temporary(target.parent, ".restore-")
                os.close(descriptor)
                temporary = Path(temporary_name)
                try:
                    shutil.copy2(source, temporary)
                    if platform.sys.platform == "win32":
                        platform.owner_only(temporary)
                    with temporary.open("rb") as stream:
                        os.fsync(stream.fileno())
                    platform.durable_replace(temporary, target)
                finally:
                    temporary.unlink(missing_ok=True)

        snapshot = destination / "support"
        for item in snapshot.iterdir():
            if item.name == "logs":
                continue  # Also preserve logs when restoring an older snapshot.
            target = data / item.name
            if item.name == "runtime":
                platform.private_directory(target)
                for entry in target.iterdir():
                    # Keep a readable selected catalog until the retained
                    # snapshot replaces it atomically below. A process kill
                    # during restore must not recreate the legacy gap.
                    if entry.name not in {"realms", "catalog.json"}:
                        if entry.is_dir():
                            remove_pack_tree(entry)
                        else:
                            entry.unlink()
                copy_support(item, target)
            else:
                if target.is_dir():
                    remove_pack_tree(target)
                elif target.exists():
                    target.unlink()
                copy_support(item, target)

    @staticmethod
    def _staged_vibecomfy_revision(agent: Path) -> str:
        """Read the target Agent's VibeComfy pin from its runpod pins file, stdlib only.

        packs/runpod/pins.json is the single declaration (one revision for all
        platforms). Its digest is bound by the Windows recipe's pins reference.
        """
        root = agent / "astrid"
        try:
            recipe = json.loads((root / "packs/vibecomfy/recipe.windows-cu130.json").read_bytes())
            ref = recipe["pins"]
            if ref["path"] != "packs/runpod/pins.json":
                raise ValueError("Invalid staged Agent recipe reference.")
            content = (root / ref["path"]).read_bytes()
            if hashlib.sha256(content).hexdigest() != ref["sha256"]:
                raise ValueError("Staged Agent recipe digest mismatch.")
            source = json.loads(content)["sources"]["vibecomfy"]
            revision = source["revision"]
            if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
                raise ValueError("Invalid staged Agent VibeComfy revision.")
            return revision
        except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError("Cannot read staged Agent VibeComfy recipe.") from exc

    def stage(self, manifest: dict, root: Path, data: Path, *, copy_from: Path | None = None) -> Version:
        install_release(manifest)
        if "pack_build" in manifest:
            validate_pack_build(manifest["pack_build"])
            node_pin = manifest["tools"]["node"]
            asset = node_pin.get("assets", {}).get(platform_target())
            if (node_pin.get("version") != "20.19.4" or not isinstance(asset, dict)
                    or any(not checksum for _, checksum in asset_downloads(asset))):
                raise ValueError("Pack-build requires a SHA256-pinned Node 20.19.4 archive.")
        # Repair needs only the installed Runtime. Require bootstrap inputs
        # only when dispatch actually prepares a fresh candidate.
        if not self.uv.is_absolute() or not self.uv.is_file():
            raise ValueError("Run the install line to provide the pinned user-local uv.")
        if self.run([self.uv, "--version"]).split()[1] != manifest["tools"]["uv"]["version"]:
            raise ValueError("The installer needs the manifest's pinned uv.")
        prior = current(root) or self.existing(data)
        git = require_git(recorded=prior.env.get("ASTRID_GIT_EXECUTABLE") if prior else None)
        folder = root / "versions" / new_version_id(manifest)
        folder.parent.mkdir(parents=True, exist_ok=True)
        # The installed interpreter admits its release manifest only when the
        # program root, versions, version and venv folders are all owner-only
        # (astrid.core.pack.release_manifest.installed_release_manifest). On
        # Windows an inherited DACL never qualifies, so protect each one here.
        windows_private(folder.parent)
        folder.mkdir()
        try:
            return self._stage(manifest, folder, data, prior=prior, git=git, copy_from=copy_from)
        except BaseException as failure:
            # Only this newly created candidate is ours to remove; selection and
            # the old Runtime have not changed during prepare.
            try:
                remove_pack_tree(folder)
            except OSError as cleanup:
                failure.add_note(f"Partial installation remains at {folder}: {cleanup}")
                self.say(f"Partial installation remains at {folder}; run the same command again.")
            raise

    def _stage(self, manifest: dict, folder: Path, data: Path, *, prior: Version | None,
               git: str, copy_from: Path | None = None) -> Version:
        root = folder.parent.parent
        windows_private(folder)  # Parent of version.json, profile.json and services.json.
        agent = source("agent", manifest["agent"]["sha"], folder / "a",
                       git_executable=git,
                       **({"repo": manifest["agent"]["repo"]} if "repo" in manifest["agent"] else {}))
        _check_lifecycle_pin(manifest, agent)
        if "vibecomfy" in manifest:
            revision = self._staged_vibecomfy_revision(agent)
            if manifest["vibecomfy"]["sha"] != revision:
                raise ValueError("The manifest VibeComfy pin does not match the staged Agent recipe.")
        # Preserve the historical fallback for manifests without this source.
        manifest = {**manifest, "vibecomfy": manifest.get("vibecomfy", {"sha": VIBECOMFY_ENGINE_REVISION})}
        write_json(folder / "manifest.json", manifest)
        runtime = source("runtime", manifest["runtime"]["sha"], folder / "r",
                         git_executable=git,
                         **({"repo": manifest["runtime"]["repo"]} if "repo" in manifest["runtime"] else {}))
        vibecomfy = source("vibecomfy", manifest["vibecomfy"]["sha"], folder / "v",
                          git_executable=git,
                          **({"repo": manifest["vibecomfy"]["repo"]} if "repo" in manifest["vibecomfy"] else {}))
        sibling_sources = []
        source_install_env = {}
        if "lifecycle" in manifest:
            pin = manifest["lifecycle"]
            sibling_sources.append(clone_source(pin["repo"], pin["sha"], folder / "lifecycle",
                                                git_executable=git))
            source_install_env["SETUPTOOLS_SCM_PRETEND_VERSION_FOR_RUNPOD_LIFECYCLE"] = pin["version"]
        self._verify_local_timeline_schema(agent)
        environment = folder / "py"
        self.run([self.uv, "venv", "--python", manifest["tools"]["python"]["version"], environment])
        windows_private(environment)  # sys.prefix: see stage(); before packages fill it.
        python = venv_python(environment)
        # uv hard-links cached files into the venv by default on Windows. A
        # hard link shares one security descriptor, so installed files would
        # keep the uv cache's DACL (Users read when the cache is outside a
        # private profile, as on the hosted Pinokio row) instead of inheriting
        # the private version tree's, and schema admission refuses them.
        link_mode = ["--link-mode", "copy"] if self.service.system == "win32" else []
        self.run([self.uv, "pip", "install", *link_mode, "--python", python, "--require-hashes",
                  "-r", agent / "requirements" / "runtime.lock"])
        self.run([self.uv, "pip", "install", *link_mode, "--python", python, "--no-deps", runtime,
                  runtime / "packages" / "python", agent, vibecomfy, *sibling_sources],
                 extra_env=source_install_env)
        env = install_tools(manifest, folder / "tools", platform_target(), self.run, note=self.diagnostic,
                            recorded_git=git)
        env.update({"ASTRID_RUNTIME_DATA_ROOT": str(data),
                    "ASTRID_INSTALL_UV": str(self.uv),
                    "ASTRID_RUNTIME_DOOR_PORT": os.environ.get(
                        "ASTRID_RUNTIME_DOOR_PORT",
                        prior.env.get("ASTRID_RUNTIME_DOOR_PORT", str(DEFAULT_DOOR_PORT)) if prior else str(DEFAULT_DOOR_PORT)),
                    "PATH": str(python.parent) + os.pathsep + env["PATH"]})
        profile = folder / "profile.json"
        version = Version(folder, python, profile, env, **install_identity(folder))
        env = version.env
        npm = binary(folder / "tools" / "node", "npm-cli.js")
        remotion_ready = self.install_remotion_dependencies(agent, env, npm)
        if "pack_build" in manifest:
            if not remotion_ready:
                raise ValueError("Pack-build requires successful frozen Remotion dependencies.")
            from ..core.pack.cli_manage import TOOLCHAIN_ENV

            env[TOOLCHAIN_ENV] = str(_stage_pack_toolchain(folder, agent, env, manifest))
        product_root = self._installed_product_root(python, env)
        # The wheel contains the schema and its reader. Retain the producer's
        # unmodified lock beside the installed package, then admit those bytes
        # before declaring services. The source and npm trees never substitute
        # for a missing or changed wheel resource.
        _secure_installed_schema_inputs(folder, product_root)
        # Exclusive creation refuses pre-existing objects (including symlinks).
        with (agent / "runtime.lock.json").open("rb") as source_lock:
            with (product_root / "runtime.lock.json").open("xb") as installed_lock:
                shutil.copyfileobj(source_lock, installed_lock)
                if os.name != "nt":
                    os.fchmod(installed_lock.fileno(), 0o600)
        schema = self._verify_local_timeline_schema(product_root)
        env["ASTRID_TIMELINE_SCHEMA_PYTHONPATH"] = str(schema)
        self._verify_installed_timeline_schema(python, product_root, env)
        # Python files execute from the selected venv's noneditable install.
        # Keep source-only resources explicit because they are not wheel data.
        env["ASTRID_HOST_EXECUTION_PROFILE"] = "installed"
        env["ASTRID_SOURCE_PROVENANCE_ROOT"] = str(agent)
        remotion_project = agent / "remotion"
        if (remotion_project / "package.json").is_file() and (remotion_project / "node_modules").is_dir():
            env["ASTRID_REMOTION_PROJECT_DIR"] = str(remotion_project.resolve())
        capability_matrix = agent / "config" / "astrid-beta-capabilities.json"
        if capability_matrix.is_file():
            env["ASTRID_CAPABILITY_MATRIX_PATH"] = str(capability_matrix.resolve())
        services_path = self._declare_services(
            folder=folder, agent=product_root, data=data, python=python,
            bun=env["ASTRID_BUN_EXECUTABLE"], env=env, old=prior,
            copy_from=copy_from,
        )
        # Compute the admitted source identity in the installed environment.
        digest = self.run([python, "-X", "utf8", "-I", "-c", "from astrid.core.execution.generic_host import source_checkout_digest; import pathlib,sys; print(source_checkout_digest(pathlib.Path(sys.argv[1])))", product_root], extra_env=env)
        write_json(profile, {"profile": "astrid", "runtime_checkout": str(runtime),
                             "source_checkout": str(product_root),
                             "runtime_environment": str(environment),
                             "source_digest": digest, "service_declaration": str(services_path)})
        persist_install_identity(version, root)
        from .boundary_registration import stage_runtime_launcher

        stage_runtime_launcher(version)
        self.prepare_default_packs(version)
        return version

    def _default_packs(self, version: Version, operation: str, previous: Version | None = None) -> dict:
        """Execute the canonical adapter in this version's real installed venv."""
        arguments = [version.python, "-X", "utf8", "-I", "-m", "astrid.installer.default_packs", operation]
        if previous is not None:
            arguments.extend(["--previous", previous.root])
        home = str(self.service.home)
        env = {**version.env, "HOME": home, "USERPROFILE": home}
        return json.loads(self.run(arguments, extra_env=env, separate_stderr=True))

    def prepare_default_packs(self, version: Version) -> None:
        if "packs" in read_json(version.root / "manifest.json"):
            self._default_packs(version, "prepare")

    def _has_default_delivery(self, version: Version) -> bool:
        if "packs" not in read_json(version.root / "manifest.json"):
            return False
        # Retained versions predate this adapter. Probe their real interpreter;
        # a missing preparation receipt in a supporting version is an error,
        # never a switch that disables delivery or its selected authority.
        code = ("import importlib.util,json; "
                "print(json.dumps(importlib.util.find_spec('astrid.installer.default_packs') is not None))")
        supported = json.loads(self.run([version.python, "-I", "-c", code],
                                        extra_env=version.env, separate_stderr=True))
        if not supported and ((version.root / "default-packs-prepared.json").exists()
                              or (version.root / "a/astrid/installer/default_packs.py").exists()):
            raise ValueError("The staged default-delivery adapter is missing from the installed version.")
        return supported

    def default_packs_need_repair(self, version: Version) -> bool:
        if not self._has_default_delivery(version):
            return False
        return self._default_packs(version, "needs-repair")["needed"]

    def apply_default_packs(self, version: Version, previous: Version | None = None) -> None:
        if self._has_default_delivery(version):
            self._default_packs(version, "apply", previous)

    def rollback_default_packs(self, previous: Version | None, candidate: Version | None) -> None:
        if candidate is not None and (candidate.root / "default-packs.json").is_file():
            self._default_packs(candidate, "rollback", previous)

    def validate_candidate(self, version: Version, data: Path, realm: dict) -> None:
        """Admit the staged package against the live workspace without changing it."""
        from .core import inspect_schema

        folder = absolute(version.root)
        if folder.parent != absolute(self.root / "versions"):
            raise ValueError("The candidate is outside the managed versions directory.")
        # The installed profile and the install identity markers describe the same
        # release; refuse a candidate whose environment disagrees with itself.
        if version.env.get("ASTRID_HOST_EXECUTION_PROFILE") == "installed":
            if (version.env.get("ASTRID_INSTALL_RELEASE") != str(version.release)
                    or version.env.get("ASTRID_INSTALL_MANAGED_BY") != (version.managed_by or "")):
                raise ValueError("The installed profile and install identity markers disagree.")
        # Venv interpreters may themselves be links on POSIX; their directory
        # and the source manifest must remain inside the candidate.
        if (not absolute(version.python.parent).is_relative_to(folder)
                or not version.python.is_file()
                or not absolute(version.profile).is_relative_to(folder)
                or not version.profile.is_file()):
            raise ValueError("The staged candidate is incomplete or outside its version directory.")
        profile = read_json(version.profile)
        for key in ("runtime_checkout", "source_checkout", "runtime_environment", "service_declaration"):
            if not profile.get(key) or not absolute(profile[key]).is_relative_to(folder):
                raise ValueError("The staged source profile is incomplete or outside its version directory.")
        # Admission must use the same Runtime owners that will load this profile
        # during upgrade and startup. Path containment alone admits syntactically
        # invalid profiles and service declarations, allowing the old owner to be
        # stopped before those errors are discovered.
        required_directories = ("runtime_checkout", "source_checkout", "runtime_environment")
        for key in required_directories:
            if not absolute(profile[key]).is_dir():
                raise ValueError(f"The staged source profile {key} is missing or is not a directory.")
        declaration = absolute(profile["service_declaration"])
        if not declaration.is_file():
            raise ValueError("The staged service declaration is missing or is not a file.")
        if version.env.get("ASTRID_HOST_EXECUTION_PROFILE") == "installed":
            product_root = absolute(profile["source_checkout"])
            schema = self._verify_local_timeline_schema(product_root)
            if version.env.get("ASTRID_TIMELINE_SCHEMA_PYTHONPATH") != str(schema):
                raise ValueError("The candidate timeline schema differs from its installed package.")
            self._verify_installed_timeline_schema(version.python, product_root, version.env)
        validate_script = "\n".join((
            "import sys",
            "from pathlib import Path",
            "from astrid_runtime.bootstrap import SourceProfile, _validate_source_profile",
            "from astrid_runtime.runtime_boundary import LocalRuntimeBoundary",
            "from runtime_protocol.services import load_service_configuration",
            "profile = SourceProfile.load(Path(sys.argv[1]), expected_profile='astrid')",
            "_validate_source_profile(profile, expected_profile='astrid')",
            "LocalRuntimeBoundary._validate_source(profile)",
            "services = load_service_configuration(profile.service_declaration, "
            "python=sys.executable, source_checkout=profile.source_checkout)",
            "if services is None or not any(item.name == 'pack-host' for item in services.services):",
            "    raise ValueError('Service declaration must include pack-host')",
        ))
        try:
            self.run([version.python, "-X", "utf8", "-I", "-c", validate_script,
                      str(version.profile)], extra_env=version.env, timeout=120)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            raise ValueError(f"The candidate Runtime rejected its source profile or services: {exc}") from exc
        selected = self.workspace(version, data)
        if (selected["realm_id"] != realm["realm_id"]
                or absolute(selected["realm_root"]) != absolute(realm["realm_root"])):
            raise ValueError("The selected workspace changed while preparing the update.")
        # Use the candidate's installed Runtime to classify the exact schema
        # read-only. Supported older layouts are allowed here: migration runs
        # only after the journal and the lifecycle fence.
        inspect_schema(self, version, realm, require_current=False)

    def create(self, version: Version, data: Path) -> dict:
        realm_id = str(uuid.uuid4())
        return self.runtime(version, data, "workspace", "create", "--realm-root",
                            str(data / "runtime" / "realms" / realm_id), "--realm-id", realm_id,
                            *self._process_control_args(), profile=True)

    def attach_existing(self, version: Version, data: Path) -> dict:
        realm = self.workspace(version, data)
        return self.runtime(version, data, "workspace", "attach", "--realm-root", realm["realm_root"],
                            "--realm-id", realm["realm_id"], *self._process_control_args(), profile=True)

    def _write_process_control(self, data: Path) -> None:
        from runtime_protocol import process_control

        support = data / "runtime"
        if support.is_dir() and process_control.read_setting(support) != self.process_control:
            process_control.write_setting(support, self.process_control)

    def _process_control_args(self) -> tuple[str, ...]:
        return ("--process-control", self.process_control) if self.process_control else ()

    def doctor(self, version: Version, data: Path, bundle: Path) -> Path:
        bundle = absolute(bundle)
        before = bundle.stat() if bundle.exists() else None
        argv = [version.python, "-X", "utf8", "-I", "-m", "astrid", "doctor", "--bundle", bundle]
        try:
            self.run(argv, extra_env={**version.env, "ASTRID_RUNTIME_DATA_ROOT": str(data)})
        except subprocess.CalledProcessError:
            after = bundle.stat() if bundle.exists() else None
            if after is None or (before is not None and after.st_mtime_ns == before.st_mtime_ns
                                 and after.st_ino == before.st_ino):
                raise
        reveal_bundle(bundle)
        return bundle

    def upgrade(self, version: Version, data: Path) -> None:
        self.runtime(version, data, "upgrade", profile=True)
        if self.process_control:
            # Runtime upgrade preserves support metadata. Apply the latest
            # install flag before the candidate is started by the service.
            self._write_process_control(data)

    def prepare_r1_registration(self, version: Version, data: Path, realm_id: str, realm: Path) -> Path:
        """C's disabled service registration interface, under the installer lock.

        This does not adopt, select, switch current, or authorize activation.
        The public installer can already recover any interrupted publication.
        """
        from .boundary_registration import BoundaryRegistration

        return BoundaryRegistration(self.service).prepare(version, data, realm_id, realm)

    def recover_r1_registration(self) -> bool:
        from .boundary_registration import BoundaryRegistration, journal_path

        if not os.path.lexists(journal_path(self.service)):
            return False
        return BoundaryRegistration(self.service).recover()

    def register(self, version: Version, data: Path) -> None:
        # A normalised handed-off install keeps its R0 stop intent and R1
        # registration journal as rollback evidence; they authorize nothing here.
        if self.managed_by != "pinokio" and not getattr(self.service, "handed_off", False):
            from .boundary_registration import journal_path
            from .r0_stop import R0StopError, _marker_path

            if any(os.path.lexists(path) for path in (_marker_path(self.service), journal_path(self.service))):
                raise R0StopError("A stopped R0 requires disabled R1 registration and the adoption handoff; legacy registration is refused.")
        if version.managed_by != self.managed_by:
            # The current install context is authoritative for hand-built or
            # legacy Version objects that predate the identity field.
            version = replace(version, managed_by=self.managed_by)
        session = getattr(self, "_systemd_update_session", None)
        update = getattr(self, "_update_transaction", None)
        if session is not None:
            session.begin_registration(version, data, update[0] if update else None)
        self.persist_identity(version)
        chat_cwd, chat_options = self._prior_chat_settings(version)
        if chat_cwd == data / "chat":
            platform.private_directory(chat_cwd)
        if self.managed_by == "pinokio":
            persist_install_identity(version, self.root, selection=self.service.selection, fields={
                "owner": "haus.astrid.runtime", "program_root": str(self.root),
                "data_root": str(data), "managed_by": "pinokio",
            })
        else:
            update = getattr(self, "_update_transaction", None)
            preserved = update[0].get("legacy_systemd_enabled") if update is not None else None
            options = ({"preserve_systemd_enablement": preserved} if preserved is not None else {})
            if session is not None:
                options.update(manager_session=session, preserve_systemd_enablement=session.enabled_state)
            self.service.register(version, data, **options)
        realm = self.workspace(version, data)
        record = self.service.recorded()
        settings = {"ASTRID_ACP_CWD": str(chat_cwd), **chat_options} if chat_cwd else {}
        write_json(self.service.selection, {**record,
                                           "realm_id": realm["realm_id"],
                                           "realm_root": realm["realm_root"], "chat_settings": settings})
        if session is not None:
            session.finish_registration(version, data)

    def persist_identity(self, version: Version, *, persist_choices: bool = True) -> None:
        """Upgrade legacy version and selection records without service changes."""
        choices = getattr(self.service, "choices", None) if persist_choices else None
        fields = {"choices": choices} if choices is not None else None
        if fields is not None and not self.service.recorded():
            # Never publish a choices-only selection: recorded() must be able
            # to authenticate it before startup registration. Fresh installs
            # and healthy legacy repair already have an owned install marker.
            marker = read_json(self.root / "install.json")
            if marker.get("owner") == LABEL and marker.get("data_root"):
                data = absolute(marker["data_root"])
                fields.update(owner=LABEL, program_root=str(self.root), data_root=str(data))
            else:
                fields = None  # Registration will publish the complete receipt.
        persist_install_identity(version, self.root, selection=self.service.selection,
                                 fields=fields)

    def start(self, version: Version, data: Path) -> None:
        if self.managed_by == "pinokio":
            raise RuntimeError("Start Astrid in Pinokio.")
        session = getattr(self, "_systemd_update_session", None)
        if session is not None:
            update = getattr(self, "_update_transaction", None)
            self.service.start(manager_session=session, version=version, data=data,
                               transaction=update[0] if update else None)
        elif not self.service.start():
            self.service.start_foreground(version, data)

    def restart_required(self) -> bool:
        return self.service.restart_required()

    def verify(self, version: Version, data: Path, realm_id: str, *, timeout: float = 90,
               hosted: bool = True, pre_update_instance_id: str | None = None,
               log_offset: int = 0) -> None:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        port = int(version.env.get("ASTRID_RUNTIME_DOOR_PORT", str(DEFAULT_DOOR_PORT))) if hosted else None
        deadline = time.monotonic() + timeout
        identity_ok = False
        last_endpoint = "<no discovery>"
        last_discovery_instance = None
        last_runtime_error = None
        while time.monotonic() < deadline:
            try:
                try:
                    status = self.runtime(version, data, "status", timeout=3)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                    last_endpoint, last_discovery_instance = _door_discovery_for_diagnostic(data)
                    last_runtime_error = _runtime_error_for_diagnostic(exc)
                    raise
                status_error = status.get("health_error") or status.get("error")
                if status_error:
                    last_runtime_error = _runtime_error_for_diagnostic(status_error)
                discovery = read_json(data / "runtime" / "discovery.json")
                if discovery:
                    last_endpoint = _door_endpoint_for_diagnostic(discovery.get("door_endpoint"))
                    last_discovery_instance = discovery.get("runtime_instance_id")
                else:
                    last_endpoint, last_discovery_instance = "<no discovery>", None
                endpoint = discovery.get("door_endpoint", "")
                if hosted and endpoint != f"http://127.0.0.1:{port}":
                    expected_endpoint = f"http://127.0.0.1:{port}"
                    raise ValueError(
                        "Astrid's recorded door is not on the configured loopback port "
                        f"(expected endpoint: {_door_endpoint_for_diagnostic(expected_endpoint)}; "
                        f"observed endpoint: {_door_endpoint_for_diagnostic(endpoint)})."
                    )

                def get(path):
                    if not hosted:
                        return self.runtime(version, data, "status", timeout=3).get("health", {})
                    request = urllib.request.Request(endpoint + path, headers={"Origin": "https://astrid.haus"})
                    with opener.open(request, timeout=2) as response:
                        return json.load(response)

                if hosted:
                    health = get("/api/runtime/v1/health")
                else:
                    from astrid_runtime.runtime_boundary import LocalRuntimeBoundary

                    # The generated status Health model omits startup identity.
                    # Read the existing canonical owner-health handoff directly.
                    health = LocalRuntimeBoundary().owner_startup_identity(
                        endpoint=str(discovery.get("endpoint") or ""),
                        instance_id=str(discovery.get("runtime_instance_id") or ""),
                    )
                    if not isinstance(health, dict):
                        raise ValueError("The local Runtime owner health is unavailable.")
                realm = get("/api/runtime/v1/realm") if hosted else {"realm_id": discovery.get("active_realm")}
                services = health.get("services", [])
                managed_identity = None
                if version.root.parent == self.root / "versions":
                    managed_identity = {"release": version.release, "managed_by": version.managed_by}

                def matches_managed_identity(value):
                    return (isinstance(value, dict) and set(value) == {"release", "managed_by"}
                            and type(value.get("release")) is int
                            and value.get("managed_by") in (None, "pinokio")
                            and value == managed_identity)

                if (health.get("status") != "ok" or realm.get("realm_id") != realm_id
                        or discovery.get("active_realm") != realm_id
                        or health.get("runtime_instance_id") != discovery.get("runtime_instance_id")
                        or (status.get("discovery") or {}).get("runtime_instance_id") != discovery.get("runtime_instance_id")
                        or (managed_identity is not None and
                            (not matches_managed_identity(health.get("identity"))
                             or not matches_managed_identity(discovery.get("identity"))))
                        or status.get("support", {}).get("pid_alive") is not True):
                    raise ValueError("The browser door belongs to a different Runtime, release, or workspace.")
                identity_ok = True
                break
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                time.sleep(0.25)
        if not identity_ok:
            cause = _last_logged_error(self.service.log, after=log_offset)
            if cause:
                raise VerificationError(
                    "Astrid Runtime did not start; "
                    f"expected endpoint: {f'http://127.0.0.1:{port}' if hosted else '<door disabled>'}; "
                    f"observed endpoint: {last_endpoint}; "
                    f"discovery runtime_instance_id: {_runtime_instance_for_diagnostic(last_discovery_instance)}; "
                    f"pre-update runtime_instance_id: {_runtime_instance_for_diagnostic(pre_update_instance_id)}; "
                    f"last Runtime status/startup error: {_runtime_error_for_diagnostic(cause)}.",
                    safe_message="Astrid Runtime didn't start; diagnostic details were redacted.",
                )
            raise VerificationError(
                "Astrid's browser door did not become ready before the verification deadline; "
                f"expected endpoint: {f'http://127.0.0.1:{port}' if hosted else '<door disabled>'}; "
                f"observed endpoint: {last_endpoint}; "
                f"discovery runtime_instance_id: {_runtime_instance_for_diagnostic(last_discovery_instance)}; "
                f"pre-update runtime_instance_id: {_runtime_instance_for_diagnostic(pre_update_instance_id)}; "
                f"last Runtime status/startup error: {last_runtime_error or '<none observed>'}.",
                safe_message="Astrid didn't become reachable from the browser in time; diagnostic details were redacted.",
            )

        ready_file = data / "runtime" / "generic-host.ready.json"
        state, pack_host, failed = _classify_services(services, ready_file)
        if state == "ready":
            return

        def service_failure(*, crashed: bool) -> VerificationError:
            service_name = failed.get("name") if failed else "pack-host"
            service_log = platform.log_dir() / f"service-{service_name}.log"
            tail = _last_service_log(service_log)
            service_state = pack_host.get("state", "missing") if pack_host else "missing"
            reason = pack_host.get("reason") if pack_host else None
            last_exit = pack_host.get("last_exit") if pack_host else None
            label = (
                "An Astrid service stopped while starting"
                if crashed else "Astrid's task host didn't finish starting in time"
            )
            detail = (f"{label}; see the log for the cause. "
                      f"state={service_state}, reason={reason or 'none'}, "
                      f"last_exit={last_exit!r}; log={service_log}")
            if failed is not None:
                detail += (f"; failed_service={failed.get('name')}, failed_state={failed.get('state')}, "
                           f"failed_reason={failed.get('reason') or 'none'}, "
                           f"failed_last_exit={failed.get('last_exit')!r}")
            safe_detail = detail
            if tail:
                detail += f"\nLast service log lines:\n{tail}"
            return VerificationError(detail, safe_message=safe_detail)

        if state == "crashed":
            raise service_failure(crashed=True)
        profile = read_json(version.profile)
        declaration = read_json(Path(profile["service_declaration"]))
        pack_host_declaration = next(
            service for service in declaration.get("services", [])
            if isinstance(service, dict) and service.get("name") == "pack-host"
        )
        ready_deadline = time.monotonic() + pack_host_declaration["ready"]["timeout_seconds"]
        while state == "starting":
            if time.monotonic() >= ready_deadline:
                raise service_failure(crashed=False)
            try:
                health = get("/api/runtime/v1/health")
                observed = read_json(data / "runtime" / "discovery.json")
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                time.sleep(0.25)
                continue
            # A different Runtime or workspace cannot inherit the first
            # owner's successful identity check or its readiness marker.
            if (not isinstance(health, dict) or health.get("status") != "ok"
                    or health.get("runtime_instance_id") != discovery.get("runtime_instance_id")
                    or observed.get("runtime_instance_id") != discovery.get("runtime_instance_id")
                    or observed.get("active_realm") != realm_id
                    or (managed_identity is not None and
                        (not matches_managed_identity(health.get("identity"))
                         or not matches_managed_identity(observed.get("identity"))))):
                raise VerificationError("Astrid Runtime changed while waiting for service readiness.")
            services = health.get("services", [])
            time.sleep(0.25)
            state, pack_host, failed = _classify_services(services, ready_file)
            if state == "crashed":
                raise service_failure(crashed=True)

    def sync_skills(self, version: Version) -> dict:
        """Best-effort install of Astrid's skill view into detected harnesses."""
        choices = getattr(self.service, "choices", None) or {}
        skills_on = choices.get("skills", True)
        copies_on = choices.get("skill_copies", False)
        argv = [version.python, "-X", "utf8", "-I", "-m", "astrid.skills", "sync", "--json",
                "--skills", "on" if skills_on else "off",
                "--skill-copies", "on" if copies_on else "off"]
        # The composed skill views advertise `run-astrid python` only for an installed program root.
        return self._run_skills(version, argv, extra_env={"ASTRID_INSTALL_PROGRAM_ROOT": str(self.root)})

    def remove_skills(self, version: Version) -> dict:
        """Clean proven owned targets without changing the saved install policy."""
        script = "import json; from astrid.skills import disable_owned; print(json.dumps(disable_owned()))"
        return self._run_skills(version, [version.python, "-X", "utf8", "-I", "-c", script], action="cleanup")

    def _run_skills(self, version: Version, argv: list, *, action: str = "sync",
                    extra_env: dict[str, str] | None = None) -> dict:
        failed = False
        try:
            output = self.run(argv, extra_env={**version.env, **(extra_env or {})}, timeout=60,
                              separate_stderr=True)
            report = json.loads(output)
            actions = report.get("actions", [])
            destinations = sorted({
                str(step["target"])
                for action in actions if isinstance(action, dict)
                for step in action.get("steps", [])
                if isinstance(step, dict) and isinstance(step.get("target"), str)
            })
            removed = sorted({
                str(path)
                for action in actions if isinstance(action, dict)
                for path in action.get("removed", [])
                if isinstance(path, str)
            })
            conflicts = [*report.get("conflicts", []), *report.get("ambiguous", [])]
            outcome = f"Astrid skills {action} completed successfully.\n"
            for conflict in conflicts:
                if isinstance(conflict, dict):
                    outcome += f"Preserved skill target {conflict.get('path', '(unknown path)')}: {conflict.get('reason', 'ownership is ambiguous')}.\n"
        except (OSError, subprocess.SubprocessError) as exc:
            failed = True
            output = "" if isinstance(exc, subprocess.CalledProcessError) else (
                getattr(exc, "output", None) or getattr(exc, "stdout", None) or ""
            )
            if isinstance(output, bytes):
                output = output.decode("utf-8", errors="replace")
            outcome = str(output) + f"\nAstrid skills {action} failed ({type(exc).__name__}).\n"
            destinations = []
            removed = []
            conflicts = []
        except (ValueError, TypeError, AttributeError) as exc:
            failed = True
            outcome = f"Astrid skills {action} returned an unreadable result ({type(exc).__name__}).\n"
            destinations = []
            removed = []
            conflicts = []
        with self.log.open("a", encoding="utf-8") as stream:
            platform.owner_only(stream.fileno())
            stream.write(outcome)
        if failed:
            self.say("Couldn't clean up Astrid's skills; see the log." if action == "cleanup" else
                     "Couldn't add Astrid's skill to your agents; see the log.")
        result = {"ok": not failed, "destinations": destinations}
        if removed:
            result["removed"] = removed
        if conflicts:
            result["conflicts"] = conflicts
        return result

    def finish(self, old: Version | None, candidate: Version, backup: dict | None) -> None:
        # Keep the immediately previous program and backup. Failures cleaning an
        # older locked version are residue, not grounds to roll back a good update.
        keep = {candidate.root, old.root if old else candidate.root}
        if self.managed_by != "pinokio":
            from .installation import retained_versions

            # The R0 program stays while the earlier storage move can be rolled back.
            keep |= retained_versions(self.service, self.root)
        for path in (self.root / "versions").iterdir():
            if path not in keep:
                try:
                    remove_pack_tree(path)
                except OSError:
                    pass
        if backup:
            for path in (self.root / "backups").iterdir():
                if path != Path(backup["root"]):
                    try:
                        remove_pack_tree(path)
                    except OSError:
                        pass

    def unregister(self) -> None:
        record = self.service.recorded()
        if record:
            kept = dict(record)
            version = current(self.root)
            if "chat_settings" not in kept and version is not None:
                chat_cwd, options = self._selected_chat_settings(version, Path(record["data_root"]))
                kept["chat_settings"] = {"ASTRID_ACP_CWD": str(chat_cwd), **options}
            write_json(self.service.selection, {**kept, "uninstalled": True})
        if self.managed_by != "pinokio":
            self.service.unregister()

    def preflight_remove(self, root: Path, data: Path, *, delete_data: bool,
                         expected_realm: Path | None = None,
                         expected_realm_id: str | None = None) -> Path | None:
        """Prove that removing programs cannot also remove a workspace."""
        root, data = absolute(root), absolute(data)
        trees = [root]
        bootstrap = bootstrap_root(self.service.home, self.service.system)
        if root != bootstrap.parent and self.uv.parent == bootstrap and bootstrap.exists():
            absolute(bootstrap)
            # The Windows parent also removes the installer lock directory.
            trees.append(absolute(bootstrap.parent if self.service.system == "win32" else bootstrap))

        def overlaps(first, second):
            return first == second or first in second.parents or second in first.parents

        if any(overlaps(data, tree) for tree in trees):
            raise ValueError("The workspace support directory overlaps a program removal directory.")
        record = self.service.recorded()
        recorded_realm = absolute(record["realm_root"]) if record.get("realm_root") else None
        catalog = data / "runtime" / "catalog.json"
        version = current(root) or (self.existing(data) if data.exists() else None)
        realm_root = None
        if expected_realm is not None:
            # Completed handoffs bind the retained R0 realm in their journal.
            # Do not parse R0's legacy Runtime discovery using R1's Runtime.
            from .r0_stop import _selected_realm

            realm_id, realm_root = _selected_realm(data)
            if realm_root != expected_realm or realm_id != expected_realm_id:
                raise ValueError("The selected workspace changed; no files were removed.")
        elif catalog.exists():
            realm_root = absolute(self.workspace(version, data)["realm_root"])
        elif recorded_realm is not None and recorded_realm.exists():
            # Recover through Runtime's public read-only identity API even if a
            # previous uninstall already removed the version and support files.
            args = ["workspace", "inspect", "--realm-root", str(recorded_realm)]
            if record.get("realm_id"):
                args += ["--expected-realm-id", record["realm_id"]]
            value = self.runtime(None, data, *args)
            if not value.get("realm_id") or not value.get("realm_root"):
                raise ValueError("The selected workspace has no unambiguous identity.")
            realm_root = absolute(value["realm_root"])
        elif recorded_realm is None and version is not None and data.exists():
            # Without a retained selection, incomplete support metadata cannot
            # establish that an attached workspace is outside the removal tree.
            realm_root = absolute(self.workspace(version, data)["realm_root"])
        if realm_root is not None and any(overlaps(realm_root, tree) for tree in trees):
            raise ValueError("The attached workspace overlaps a program removal directory.")
        return realm_root

    def remove(self, root: Path, data: Path, *, delete_data: bool,
               expected_realm: Path | None = None,
               expected_realm_id: str | None = None) -> list[Path]:
        residue = []
        # Only directories created and marked by this installer are removable.
        marker = read_json(root / "install.json")
        record = read_json(self.service.selection)
        kept = (record.get("owner") == "haus.astrid.runtime" and record.get("program_root") == str(root)
                and record.get("data_root") == str(data) and record.get("uninstalled") is True)
        bootstrap_only = not root.exists() or all(path.name == "bootstrap" for path in root.iterdir())
        if marker.get("owner") != "haus.astrid.runtime" and not (kept and bootstrap_only):
            raise ValueError("Refusing to remove an unowned installation directory.")
        if expected_realm is None:
            realm_root = self.preflight_remove(root, data, delete_data=delete_data)
        else:
            realm_root = self.preflight_remove(root, data, delete_data=delete_data,
                                               expected_realm=expected_realm,
                                               expected_realm_id=expected_realm_id)
        if expected_realm is not None and realm_root != expected_realm:
            raise ValueError("The selected workspace changed; no files were removed.")
        remove_owned_command(self.service, marker.get("command_shim"), marker.get("command_path"))
        if self.service.system != "win32":
            command_shim = self.service.home / ".local" / "bin" / "astrid"
            if os.path.lexists(command_shim):
                # POSIX command shims live outside the program tree. Keep a
                # retained foreign or edited file visible as uninstall residue.
                residue.append(command_shim)
        data_targets = [data] if delete_data else []
        if delete_data and realm_root is not None and realm_root != data and data not in realm_root.parents:
            data_targets.insert(0, realm_root)
        # Keep the ownership/data-root marker until the last owned file is
        # gone, so rerunning the line can finish removal after a Windows lock.
        for path in list(root.iterdir()) if root.exists() else []:
            if path.name == "install.json":
                continue
            if path.name == "astrid.cmd" and not owned_shim(path):
                residue.append(path)
                continue
            try:
                if path.is_dir() and not linked(path):
                    remove_pack_tree(path)
                else:
                    path.unlink()
            except OSError:
                residue.append(path)
        if not residue and root.exists():
            (root / "install.json").unlink(missing_ok=True)
            try:
                root.rmdir()
            except OSError:
                retained_marker = {**marker, "owner": "haus.astrid.runtime", "data_root": str(data)}
                if record.get("managed_by") == "pinokio":
                    retained_marker["managed_by"] = "pinokio"
                write_json(root / "install.json", retained_marker)
                residue.append(root)
        for data_path in data_targets:
            if not data_path.exists():
                continue
            try:
                remove_pack_tree(data_path)
            except OSError:
                residue.append(data_path)
        # The thin line bootstraps under the default root even when the managed
        # program uses --root. Only remove that exact supplied bootstrap.
        bootstrap = bootstrap_root(self.service.home, self.service.system)
        # Windows' PowerShell parent removes its exact bootstrap and lock after
        # uv and this Python process exit, releasing their executable handles.
        if (self.service.system != "win32" and root != bootstrap.parent
                and self.uv.parent == bootstrap and bootstrap.exists()):
            try:
                absolute(bootstrap)
                remove_pack_tree(bootstrap)
            except (OSError, ValueError):
                residue.append(bootstrap)
            else:
                try:
                    bootstrap.parent.rmdir()
                except OSError:
                    pass  # Other files in the default root remain untouched.
        if not residue and getattr(self, "managed_by", None) == "pinokio":
            # Release the one-user claim only after program removal succeeds.
            # Retain the normal uninstalled receipt for workspace recovery,
            # with no manager or program pointer blocking a later install.
            write_json(self.service.selection, {key: value for key, value in record.items()
                                               if key not in {"managed_by", "program_root"}})
        return residue

    def open(self) -> None:
        def report(line):
            self.say(line)
            with self.log.open("a", encoding="utf-8") as stream:
                platform.owner_only(stream.fileno())
                stream.write(line + "\n")

        marker = self.root / "install.json"
        current_marker = read_json(marker)
        choices = getattr(self.service, "choices", None) or {}
        command_on = choices.get("command", True)
        if not command_on:
            removed = {"shim": False, "path": False}
            error = None
            try:
                removed = remove_owned_command(
                    self.service, current_marker.get("command_shim"), current_marker.get("command_path"))
            except Exception as exc:  # noqa: BLE001 - optional command cleanup must not stop setup
                error = type(exc).__name__
                report(f"Astrid command cleanup failed ({error}); check the recorded shim and PATH entry.")
            command_shim = (self.root / "astrid.cmd" if self.service.system == "win32" else
                            self.service.home / ".local" / "bin" / "astrid")
            preserved_shim = os.path.lexists(command_shim) and not removed["shim"]
            if preserved_shim:
                report(f"Astrid command shim preserved at {command_shim}; ownership could not be verified.")
            self.command_result = {
                "action": "disabled", "path": None, "path_hint": None, "error": error,
                "path_added": None, "path_present": False,
                "removed_shim": removed["shim"], "removed_path": removed["path"],
                "preserved_shim": preserved_shim,
            }
            if error is None:
                write_json(marker, {**current_marker, "command_shim": None, "command_path": None})
            self.say("Connect this computer at https://astrid.haus/?connect=1")
            open_astrid_browser()
            return

        shim = hint = None
        error = None
        effects = {}
        try:
            # Once Astrid has recorded a PATH entry it added, maintenance may
            # retain it but must not restore it after the user removes it. A
            # prior shim receipt also marks this as maintenance: don't add a
            # PATH entry that was pre-existing and later removed by the user.
            previously_owned_path = current_marker.get("command_path")
            shim, hint = install_shim(self.service, say=report,
                                      manage_path=not bool(previously_owned_path or current_marker.get("command_shim")),
                                      details=effects)
        except Exception as exc:  # noqa: BLE001 - the command shim is optional; installation must still finish
            error = type(exc).__name__
            report(f"Astrid command shim setup failed ({type(exc).__name__}); use the run-astrid launcher.")
        self.command_result = {
            "action": "ready" if shim else "skipped",
            "path": str(shim) if shim else None,
            "path_hint": hint,
            "error": error,
            "path_added": effects.get("path_added"),
            "path_present": effects.get("path_present", False),
            "shim_change": effects.get("shim_change"),
        }
        write_json(marker, {**current_marker,
                            "command_shim": str(shim) if shim else current_marker.get("command_shim"),
                            "command_path": effects.get("path_added") or previously_owned_path})
        self.say("Connect this computer at https://astrid.haus/?connect=1")
        open_astrid_browser()
        if hint:
            self.say(hint)
