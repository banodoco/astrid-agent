#!/usr/bin/env python3
"""R1.2 Agent-only proof adaptation of 09-B1 (App b7d279ed).

Runs the candidate's actual public bootstrap, direct cold install and forced
same-revision update on a disposable standard GitHub-hosted runner. An explicit
real backup of that generated workspace is a separate observation, not proof
of a schema-changing migration or a bound on a user's existing data.

Polling observes, but cannot prove an instantaneous maximum. The report keeps
the raw class/volume samples, absolute and operation-incremental peaks, and a
conservative empirical margin proposal with its arithmetic inputs. It is NOT
a pin.mjs capacity receipt. Never publish from partial or unqualified evidence.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time

CANDIDATE = "0c3a366b369febf4481b0adcff518d76bdf5f1d7"
AGENT = "02d05a0d452e3dd4b4ff20956209c976cbb7055b"
PRODUCT_PARENTS = ("1a21d6bd5a3f6d425ccafb3aa780007ce930a024",
                   "fb2dd718cbaa86a5924cfe36f56835fb0fee1273")
REVISION = "sha256:d21f1a1dcc3915830c373e759daf05115490fb3f0f8ad2e8e06a58c1afe4f5d4"
RUNTIME = "35a1cda7701f0b58f0bc012efaac2e80ffb4577b"
REF = "refs/heads/proof/09/R1.2-windows-768-diagnostic"
PROOF_DIR = "tests/proof/09-r1.2-capacity"
WORKFLOW = ".github/workflows/09-r1-2-capacity-proof.yml"
LEAD_MAPPING = "https://github.com/banodoco/astrid-dev/issues/2686#issuecomment-7446960211"
RULING = "https://github.com/banodoco/astrid-dev/issues/2686#issuecomment-7639077952"
TARGETS = {
    "linux-x64": ("Linux", {"x86_64", "amd64"}),
    "linux-arm64": ("Linux", {"aarch64", "arm64"}),
    "macos-x64": ("Darwin", {"x86_64", "amd64"}),
    "macos-arm64": ("Darwin", {"arm64", "aarch64"}),
    "windows-x64": ("Windows", {"amd64", "x86_64"}),
}
CLASSES = ("program", "python", "uv_cache", "npm_cache", "browser_cache", "temp", "packs")
# The seven producer classes do not include arbitrary user workspace data.
# Retain a supplemental class rather than silently dropping it or assigning
# its variable bytes to a destination on another volume.
ALL_CLASSES = CLASSES + ("workspace_support",)
SAMPLE_SECONDS = 0.1
INSTALL_FLAGS = ("--yes", "--no-browser", "--autostart", "off",
                 "--command", "off", "--skills", "off", "--skill-copies", "off")
PHASES = ("cold_direct_install", "retained_version_update", "workspace_backup")


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def git(directory, *args):
    return subprocess.check_output(["git", "-C", str(directory), *args], text=True).strip()


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def emit(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def admit(args):
    # The only authorized activation is the non-landing Agent proof ref.
    require(os.environ.get("GITHUB_ACTIONS") == "true"
            and os.environ.get("B1_RUNNER_ENVIRONMENT") == "github-hosted"
            and os.environ.get("GITHUB_REPOSITORY") == "banodoco/astrid-agent"
            and os.environ.get("GITHUB_REF") == REF
            and os.environ.get("GITHUB_EVENT_NAME") == "push"
            and os.environ.get("GITHUB_RUN_ATTEMPT") == "1",
            "not the authorized standard hosted Agent proof ref/first attempt")
    require(os.environ.get("B1_APPROVED_TARGET") == args.target == "windows-x64"
            and os.environ.get("B1_LEAD_MAPPING") == LEAD_MAPPING
            and os.environ.get("R12_RULING") == RULING,
            "explicit Lead target mapping and orchestrator ruling required")
    proof_sha = git(args.proof_source, "rev-parse", "HEAD")
    require(proof_sha == os.environ.get("GITHUB_SHA") == os.environ.get("GITHUB_WORKFLOW_SHA")
            and proof_sha == os.environ.get("B1_APPROVED_PROOF_SHA"),
            "event, workflow, approved collector checkout SHAs must match")
    require(git(args.proof_source, "rev-parse", "HEAD^") == AGENT,
            "proof commit is not a direct child of the exact measured Agent")
    require(git(args.proof_source, "show", "-s", "--format=%P", "HEAD") == AGENT
            and git(args.proof_source, "show", "-s", "--format=%P", AGENT).split() == list(PRODUCT_PARENTS),
            "expected one proof parent and both exact product merge parents")
    require(set(git(args.proof_source, "diff", "--name-only", "HEAD^", "HEAD").splitlines())
            == {WORKFLOW, PROOF_DIR + "/capacity-collector.py", PROOF_DIR + "/manifest-inputs.json"},
            "proof commit changes files outside the isolated harness")
    require(git(args.candidate, "rev-parse", "HEAD") == CANDIDATE,
            "wrong exact App bootstrap/producer source")
    for checkout in (args.candidate, args.proof_source):
        require(not git(checkout, "status", "--porcelain", "--untracked-files=no"),
                "tracked checkout is dirty")
    require(Path(__file__).resolve() == (args.proof_source / PROOF_DIR / "capacity-collector.py").resolve(),
            "collector is not running from its proof checkout")
    expected_os, machines = TARGETS[args.target]
    require(platform.system() == expected_os and platform.machine().lower() in machines,
            "runner OS/architecture differs from the selected target")
    frozen_file = args.proof_source / PROOF_DIR / "manifest-inputs.json"
    frozen_blob = git(args.proof_source, "rev-parse", "HEAD:" + PROOF_DIR + "/manifest-inputs.json")
    require(git(args.proof_source, "hash-object", str(frozen_file)) == frozen_blob,
            "frozen manifest Git blob changed")
    inputs = read(frozen_file)
    expected = read(args.candidate / "public/install-manifest.json")
    require(expected["release"] == 16 and expected["version"] == "0.1.0" and "capacity" not in expected,
            "unexpected App base manifest")
    expected["release"] = 17
    expected["version"] = "0.1.1"
    expected["versions"]["17"] = "0.1.1"
    expected["agent"]["sha"] = AGENT
    expected["runtime"]["sha"] = RUNTIME
    expected["runtime"]["schema_digest"] = "sha256:b34b4e1b7efeab23c7c85508a5b5249a0da496863babe7dd982bacd96b4abd22"
    expected["vibecomfy"]["sha"] = "9d176376d809e08d4208d1521c205dc69696c92f"
    require(inputs == expected and inputs["runtime"]["sha"] == RUNTIME,
            "frozen inputs differ from the scoped prospective R17 tuple")
    require(all(args.target in inputs["tools"][tool]["assets"]
                for tool in ("bun", "node", "ffmpeg")), "incomplete manifest asset target")
    # Use the exact App producer to verify the actual Agent's runtime/source
    # pins and compute the revision. The generated unmeasured result is never
    # written; no App pin is advanced.
    revision = subprocess.check_output(
        ["node", "--input-type=module", "-e",
         "import{readFileSync}from'node:fs';"
         "import{capacityRevision,canonical,pinManifest}from'./scripts/installer/pin.mjs';"
         "const inputs=JSON.parse(readFileSync(process.argv[1]));"
         "const {capacity,...checked}=await pinManifest(inputs,inputs.agent.sha);"
         "if(JSON.stringify(canonical(inputs))!==JSON.stringify(canonical(checked)))"
         "throw Error('frozen candidate disagrees with Agent-derived pins');"
         "console.log(capacityRevision(inputs))", str(frozen_file)],
        cwd=args.candidate, text=True).strip()
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", revision), "invalid producer revision")
    require(revision == REVISION, "wrong Windows diagnostic capacity revision")
    return proof_sha, frozen_file, frozen_blob, inputs, revision


def measurement_fixture(inputs, revision):
    # The existing Agent tests/installer_capacity_fixtures.py supplies this
    # explicit synthetic setup. It is an input to a disposable measurement,
    # NEVER a qualified capacity receipt or a release pin. The real installer,
    # _stage_capacity, volume resolution, and all other checks run unchanged.
    fixture = dict(inputs)
    fixture["capacity"] = {
        "schema_version": 1,
        "revision": revision,
        "targets": {
            target: {
                "evidence": {"url": "https://example.invalid/synthetic-capacity",
                             "sha256": "1" * 64, "method": "test fixture only"},
                "destinations": {
                    name: {"measured_peak_bytes": 100, "margin_bytes": 10, "peak_bytes": 110}
                    for name in CLASSES
                },
            } for target in TARGETS
        },
    }
    return fixture

class Layout:
    """One disposable volume, with the actual installer paths partitioned by class."""

    def __init__(self, work):
        self.work = work
        self.home = work / "h"
        self.data = work / "d"
        self.temp = work / "t"
        self.uv_cache = work / "c/uv"
        self.npm_cache = work / "c/npm"
        self.bun_cache = self.npm_cache / "bun"
        self.xdg_data = self.home / ".local/share"
        self.xdg_state = self.home / ".local/state"
        self.xdg_cache = self.home / ".cache"
        self.local = self.home / "AppData/Local"
        if os.name == "nt":
            self.program = self.local / "Astrid"
            self.bootstrap = self.local / "Astrid Installer/bootstrap"
            self.browser = self.local / "astrid-remotion-browser"
            self.log_dir = self.local / "Astrid Runtime/logs"
        else:
            self.program = self.xdg_data / "astrid"
            self.bootstrap = self.program / "bootstrap"
            if sys.platform == "darwin":
                self.browser = self.home / "Library/Caches/astrid-remotion-browser"
                self.log_dir = self.home / "Library/Logs/Astrid Runtime"
            else:
                self.browser = self.xdg_cache / "astrid-remotion-browser"
                self.log_dir = self.xdg_state / "astrid-runtime/logs"
        self.packs = self.home / "Astrid/packs"
        # Create only the disposable profile parent; the actual bootstrap and
        # installer still create and verify their private Astrid directories.
        if os.name == "nt":
            self.local.mkdir(parents=True, exist_ok=True)
        for root in (self.home, self.temp, self.uv_cache, self.npm_cache):
            root.mkdir(parents=True, exist_ok=True)
        self.paths = {
            "program": [self.program, self.bootstrap.parent if os.name == "nt" else self.program],
            "python": [self.bootstrap / "python", self.program / "versions/<version>/py"],
            "uv_cache": [self.uv_cache],
            "npm_cache": [self.npm_cache, self.bun_cache],
            "browser_cache": [self.browser],
            "temp": [self.temp],
            "packs": [self.packs],
            "workspace_support": [self.data, self.home, self.work],
        }

    def classify(self, path):
        # The installed Python venv and pinned bootstrap Python belong to
        # python, not program; a temporary bootstrap venv belongs to temp.
        if path.is_relative_to(self.bootstrap / "python"):
            return "python"
        if path.is_relative_to(self.program / "versions"):
            parts = path.relative_to(self.program / "versions").parts
            if len(parts) >= 2 and parts[1] == "py":
                return "python"
        for key, root in (("uv_cache", self.uv_cache), ("npm_cache", self.npm_cache),
                          ("browser_cache", self.browser), ("temp", self.temp),
                          ("packs", self.packs), ("program", self.program),
                          ("program", self.bootstrap.parent)):
            if path.is_relative_to(root):
                return key
        return "workspace_support"

    def environment(self):
        # Do not let a runner's prewarmed user caches or external providers
        # substitute for the cold production download/build route.
        env = {k: v for k, v in os.environ.items()
               if not k.upper().startswith(("ASTRID_", "UV_", "BUN_", "NPM_CONFIG_", "PIP_",
                                            "XDG_", "PLAYWRIGHT_", "PYTHON"))
               and k.upper() not in ("NODE_OPTIONS", "GITHUB_TOKEN", "GH_TOKEN")}
        env.update({
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "LOCALAPPDATA": str(self.local), "APPDATA": str(self.home / "AppData/Roaming"),
            "XDG_DATA_HOME": str(self.xdg_data), "XDG_STATE_HOME": str(self.xdg_state),
            "XDG_CONFIG_HOME": str(self.home / ".config"), "XDG_CACHE_HOME": str(self.xdg_cache),
            "TEMP": str(self.temp), "TMP": str(self.temp), "TMPDIR": str(self.temp),
            "UV_CACHE_DIR": str(self.uv_cache), "PIP_CACHE_DIR": str(self.uv_cache / "pip"),
            "npm_config_cache": str(self.npm_cache / "npm"), "BUN_INSTALL_CACHE_DIR": str(self.bun_cache),
            "PLAYWRIGHT_BROWSERS_PATH": str(self.browser),
            "GIT_TERMINAL_PROMPT": "0", "CI": "true", "ASTRID_NO_BROWSER": "1",
        })
        if os.name == "nt":
            # Never inherit PowerShell 7 module paths into Windows PowerShell
            # 5.1. Native 5.1 constructs its own default PSModulePath.
            env = {k: v for k, v in env.items() if k.upper() != "PSMODULEPATH"}
        return env


class Allocation:
    """Measure allocated path bytes, not compressed download lengths.

    File allocations are counted per path (conservative for hardlinks/clones);
    an inode-deduplicated total is also retained for volume reconciliation.
    Directory and filesystem metadata not represented in file allocations is
    explicitly reserved in the empirical margin, not silently counted as zero.
    """

    def __init__(self, root):
        self.device = root.stat().st_dev
        if os.name != "nt":
            self.unit = os.statvfs(root).f_frsize
            self.method = "lstat.st_blocks * 512 (allocated blocks, per path)"
            return

        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)

        class FileStandardInfo(ctypes.Structure):
            _fields_ = [("allocation", ctypes.c_longlong), ("eof", ctypes.c_longlong),
                        ("links", wintypes.DWORD), ("delete_pending", ctypes.c_ubyte),
                        ("directory", ctypes.c_ubyte)]

        self.info = FileStandardInfo
        self.open_file = kernel.CreateFileW
        self.open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        self.open_file.restype = wintypes.HANDLE
        self.query = kernel.GetFileInformationByHandleEx
        self.query.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        self.query.restype = wintypes.BOOL
        self.close = kernel.CloseHandle
        self.close.argtypes = [wintypes.HANDLE]
        self.close.restype = wintypes.BOOL
        self.invalid = ctypes.c_void_p(-1).value
        get_space = kernel.GetDiskFreeSpaceW
        get_space.argtypes = [wintypes.LPCWSTR] + [ctypes.POINTER(wintypes.DWORD)] * 4
        get_space.restype = wintypes.BOOL
        sectors, sector_size, free_clusters, total_clusters = (wintypes.DWORD() for _ in range(4))
        require(get_space(root.anchor, ctypes.byref(sectors), ctypes.byref(sector_size),
                          ctypes.byref(free_clusters), ctypes.byref(total_clusters)),
                "cannot query Windows allocation unit")
        self.unit = sectors.value * sector_size.value
        self.method = "Windows FileStandardInfo.AllocationSize (allocated file bytes, per path)"

    def bytes(self, path, info):
        if os.name != "nt":
            return info.st_blocks * 512
        if not stat.S_ISREG(info.st_mode):
            return 0
        # No data access; share read/write/delete so observation does not
        # prevent product writes or cleanup. Never dereference a reparse point.
        name = str(path)
        if not name.startswith("\\\\?\\"):
            name = "\\\\?\\" + name
        handle = self.open_file(name, 0, 7, None, 3, 0x00200000, None)
        if handle == self.invalid:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            result = self.info()
            if not self.query(handle, 1, ctypes.byref(result), ctypes.sizeof(result)):
                raise ctypes.WinError(ctypes.get_last_error())
            require(result.allocation >= 0, "negative Windows allocation")
            return result.allocation
        finally:
            self.close(handle)


def vanished(error):
    return isinstance(error, FileNotFoundError) or getattr(error, "winerror", None) in (2, 3)


def snapshot(layout, allocation):
    started = time.monotonic_ns()
    free_before = shutil.disk_usage(layout.work).free
    rows = {key: {"allocated": 0, "logical": 0, "entries": 0} for key in ALL_CLASSES}
    unique = 0
    seen = set()
    lost = 0
    unknown_inode = 0
    stack = [layout.work]
    while stack:
        path = stack.pop()
        try:
            info = path.lstat()
            # A directory junction or symlink is a path entry, not authority to
            # follow a foreign tree. Mounted external volumes are not accepted.
            reparse = bool(getattr(info, "st_file_attributes", 0) & 0x400)
            if info.st_dev != allocation.device:
                detail = {"time_ns": time.time_ns(), "path": str(path),
                          "expected_st_dev": allocation.device, "observed_st_dev": info.st_dev,
                          "reparse": reparse, "mode": info.st_mode, "inode": info.st_ino}
                message = "unexpected volume in proof root: " + json.dumps(detail)
                print(message, flush=True)
                raise RuntimeError(message)
            key = layout.classify(path)
            size = 0 if reparse else allocation.bytes(path, info)
            item = rows[key]
            item["allocated"] += size
            item["entries"] += 1
            if stat.S_ISREG(info.st_mode) and not reparse:
                item["logical"] += info.st_size
            identity = (info.st_dev, info.st_ino)
            if info.st_ino:
                if identity not in seen:
                    unique += size
                    seen.add(identity)
            else:
                unique += size
                unknown_inode += 1
            if stat.S_ISDIR(info.st_mode) and not reparse and not path.is_symlink():
                with os.scandir(path) as children:
                    stack.extend(Path(child.path) for child in children)
        except OSError as error:
            if not vanished(error):
                raise
            lost += 1
    return {"start_ns": started, "end_ns": time.monotonic_ns(),
            "volume_free_before": free_before, "volume_free_after": shutil.disk_usage(layout.work).free,
            "classes": rows, "deduplicated_allocated_bytes": unique,
            "vanished_entries": lost, "unknown_inode_entries": unknown_inode}


def free(row):
    return min(row["volume_free_before"], row["volume_free_after"])


def positive_steps(series):
    return [max(0, b - a) for a, b in zip(series, series[1:])]


def summarize(samples, unit):
    require(len(samples) >= 2, "phase has no endpoint measurements")
    base = samples[0]
    base_unique = base["deduplicated_allocated_bytes"]
    total_deficits = [max(0, free(base) - free(row)) for row in samples]
    unexplained = [max(0, deficit - (row["deduplicated_allocated_bytes"] - base_unique))
                   for deficit, row in zip(total_deficits, samples)]
    # Independent filesystem-free readings include deleted-open files, metadata,
    # other runner writes and allocation not assigned to a named root. They are
    # corroborating observations, not an instantaneous high-water counter.
    volume_step = max(positive_steps([-free(row) for row in samples]), default=0)
    residual = max(unexplained)
    classes = {}
    for key in ALL_CLASSES:
        values = [row["classes"][key]["allocated"] for row in samples]
        growth = max(0, max(values) - values[0])
        steps = positive_steps(values)
        gross = sum(steps)
        churn = max(0, gross - growth)
        peak_entries = max(row["classes"][key]["entries"] for row in samples)
        metadata_reserve = unit * max(1, peak_entries)
        # A measured, conservative empirical reserve: one largest observed
        # allocation interval, all observed positive churn beyond the peak,
        # independent volume residual, and one filesystem unit per path.
        # Applying the volume terms to every class is intentionally
        # conservative (not a claim that those bytes belong to that class).
        proposed = max(max(steps, default=0), volume_step) + churn + residual + metadata_reserve
        classes[key] = {
            "baseline_allocated_bytes": values[0],
            "absolute_observed_peak_bytes": max(values),
            "incremental_observed_peak_bytes": growth,
            "final_allocated_bytes": values[-1],
            "logical_observed_peak_bytes": max(row["classes"][key]["logical"] for row in samples),
            "gross_positive_sampled_growth_bytes": gross,
            "observed_churn_bytes": churn,
            "largest_class_positive_step_bytes": max(steps, default=0),
            "peak_path_entries": peak_entries,
            "metadata_reserve_bytes": metadata_reserve,
            "proposed_empirical_margin_bytes": proposed,
        }
    # Retain exactly which existing snapshots produced each observed maximum.
    # This is a per-phase sampled high-water witness, not a continuous OS
    # allocator high-water mark or a bound on between-scan transient use.
    def witness(index, allocated):
        row = samples[index]
        return {
            "sample_index": index,
            "sample_start_ns": row["start_ns"],
            "sample_end_ns": row["end_ns"],
            "observed_bytes": allocated,
        }

    sampled_high_water_classes = {}
    for key in ALL_CLASSES:
        index = max(range(len(samples)),
                    key=lambda i: samples[i]["classes"][key]["allocated"])
        sampled_high_water_classes[key] = witness(
            index, samples[index]["classes"][key]["allocated"])
    volume_index = max(range(len(samples)), key=lambda i: total_deficits[i])
    sampled_high_water = {
        "coverage": "observed snapshots only; not a between-scan peak bound",
        "classes": sampled_high_water_classes,
        "incremental_volume": witness(volume_index, total_deficits[volume_index]),
    }
    return {
        "sample_count": len(samples),
        "sampled_high_water": sampled_high_water,
        "max_sample_start_gap_ns": max(b["start_ns"] - a["start_ns"] for a, b in zip(samples, samples[1:])),
        "max_scan_ns": max(row["end_ns"] - row["start_ns"] for row in samples),
        "vanished_entries_total": sum(row["vanished_entries"] for row in samples),
        "unknown_inode_entries_max": max(row["unknown_inode_entries"] for row in samples),
        "baseline_volume_free_bytes": free(base),
        "min_observed_volume_free_bytes": min(map(free, samples)),
        "peak_observed_incremental_volume_use_bytes": max(total_deficits),
        "largest_observed_volume_allocation_step_bytes": volume_step,
        "max_unexplained_volume_deficit_bytes": residual,
        "peak_simultaneous_class_sum_bytes": max(sum(x["allocated"] for x in row["classes"].values())
                                                  for row in samples),
        "classes": classes,
    }


# This is a contemporaneous observation, not a trace of the isolated child.
# Backend.stage can delete a refused candidate before the installer exits.
# Never write into the candidate, import its environment or alter its checks.
def validator_for(folder):
    # Runtime 35a1cda7701f0b58f0bc012efaac2e80ffb4577b, stdlib-only module.
    path = folder
    for part in ("r", "runtime_protocol", "windows_security.py"):
        path = path / part
        info = path.lstat()
        require(not stat.S_ISLNK(info.st_mode) and not info.st_file_attributes & 0x400,
                "observer refuses linked Runtime source")
    require(stat.S_ISREG(info.st_mode) and info.st_size < 65536, "unexpected validator file")
    source = path.read_bytes().replace(b"\r\n", b"\n")
    require(hashlib.sha256(source).hexdigest() ==
            "89675360410af6fb1c71b3fe9eb67a3dfa5ae7db2719fe5161fa0e7318a22c92",
            "observer validator digest mismatch")
    namespace = {"__name__": "capacity_observer"}
    exec(compile(source, str(path), "exec"), namespace)
    return namespace["_validate_handle"]


def release_probe(path, allocation, validate):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        return "stat.S_ISLNK"
    if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return "FILE_ATTRIBUTE_REPARSE_POINT"
    if info.st_dev != allocation.device:
        return "unknown: volume differs"
    if validate:
        # Same descriptor check behind is_owner_only, but share delete as
        # well as read/write. Never prevent candidate replacement or cleanup.
        handle = allocation.open_file(str(path), 0x20000, 7, None, 3, 0x02200000, None)
        if handle == allocation.invalid:
            return f"unknown: open error {ctypes.get_last_error()}"
        try:
            validate(handle)
        except OSError as error:
            return "not platform.is_owner_only: " + str(error)
        finally:
            allocation.close(handle)
    return "observed" if validate else "stat only"


def observe_release(layout, allocation, artifact, name, stop):
    root = layout.program
    versions = root / "versions"
    validate = None
    prior = None
    with (artifact / (name + ".release-paths.jsonl")).open("w", encoding="utf-8") as log:
        def record(state):
            nonlocal prior
            if state != prior:
                print(json.dumps({"time_ns": time.time_ns(), "observed_only": state}),
                      file=log, flush=True)
                prior = state

        record({"status": "unknown until sampled; no child instrumentation"})
        while not stop.wait(SAMPLE_SECONDS):
            state = {}
            try:
                for path in (root, versions):
                    state[str(path)] = release_probe(path, allocation, validate)
                    if state[str(path)] not in ("stat only", "observed"):
                        break
                else:
                    for folder in versions.iterdir():
                        state[str(folder)] = release_probe(folder, allocation, validate)
                        if state[str(folder)] not in ("stat only", "observed"):
                            continue
                        if validate is None:
                            validate = validator_for(folder)
                            break  # start a complete observation on the next poll
                        for path in (folder / "py", folder / "manifest.json", folder / "version.json"):
                            try:
                                state[str(path)] = release_probe(path, allocation, validate)
                            except OSError as error:
                                state[str(path)] = "unknown: " + str(error)
            except Exception as error:
                state["unknown"] = str(error)
            record(state)


def phase(name, argv, env, layout, allocation, artifact, timeout):
    samples = []
    errors = []
    stop = threading.Event()
    raw = artifact / (name + ".samples.jsonl")

    def sample(stream):
        row = snapshot(layout, allocation)
        samples.append(row)
        stream.write(json.dumps(row, separators=(",", ":")) + "\n")
        stream.flush()

    def watch(stream):
        try:
            while not stop.wait(SAMPLE_SECONDS):
                sample(stream)
        except Exception as error:
            errors.append(str(error))

    code = None
    with raw.open("w", encoding="utf-8") as stream:
        sample(stream)  # synchronous baseline before any product work
        worker = threading.Thread(target=watch, args=(stream,), daemon=True)
        observer = None
        if os.name == "nt" and name in PHASES[:2]:
            observer = threading.Thread(target=observe_release, daemon=True,
                                        args=(layout, allocation, artifact, name, stop))
            observer.start()
        worker.start()
        try:
            with ((artifact / (name + ".stdout.txt")).open("wb") as output,
                  (artifact / (name + ".stderr.txt")).open("wb") as child_stderr):
                result = subprocess.run([str(x) for x in argv], env=env, cwd=layout.work,
                                        stdin=subprocess.DEVNULL, stdout=output,
                                        stderr=child_stderr, timeout=timeout, check=False)
                code = result.returncode
        except subprocess.TimeoutExpired:
            code = 124
            errors.append("phase timeout; descendants may remain until runner disposal")
        finally:
            stop.set()
            worker.join(timeout=120)
            if observer:
                observer.join(timeout=5)
                require(not observer.is_alive(), "release path observer did not finish")
            require(not worker.is_alive(), "observer did not finish")
            sample(stream)  # synchronous endpoint, including post-process cleanup
    result = summarize(samples, allocation.unit)
    result.update({"exit_code": code, "sampling_errors": errors,
                   "raw_samples_sha256": digest(raw)})
    return result


def current(layout):
    name = (layout.program / "current").read_text(encoding="utf-8").strip()
    require(bool(name) and Path(name).name == name and name not in (".", ".."),
            "invalid selected version name")
    version = layout.program / "versions" / name
    require(version.is_dir() and not version.is_symlink(), "invalid selected version directory")
    return version


def inspect_selected(layout, manifest, *, fresh):
    version = current(layout)
    require(read(version / "manifest.json") == manifest, "installed manifest differs from exact pins")
    prepared = read(version / "default-packs-prepared.json")
    require(prepared["manifest_sha256"] == digest(version / "manifest.json")
            and set(prepared["proofs"]) == set(manifest["packs"]), "default pack preparation incomplete")
    if fresh:
        applied = read(version / "default-packs.json")
        require(applied["status"] == "applied" and set(applied["proofs"]) == set(manifest["packs"]),
                "fresh pack apply receipt incomplete")
    receipt = read(layout.log_dir / "last-run.json")
    require(receipt["format"] == "astrid-last-run/v1"
            and receipt["exit_code"] == 0 and receipt["still"] == manifest["release"]
            and receipt["runtime_running"] is True and not receipt["warnings"],
            "installer receipt is not a fully ready, warning-free exact release")
    require((version / "a/remotion/node_modules/.astrid-package-lock.sha256").is_file()
            and layout.browser.is_dir() and layout.packs.is_dir(), "renderer/default pack paths absent")
    return {"version": version.name, "manifest_sha256": digest(version / "manifest.json"),
            "prepared_pack_ids": sorted(prepared["proofs"]),
            "fresh_pack_apply": fresh, "receipt_kind": receipt["kind"],
            "runtime_running": receipt["runtime_running"], "warnings": receipt["warnings"]}


# Real installed Backend methods on the proof-owned selected workspace.
# The explicit test-only admission fixture changes no frozen tuple input.
# There is no fabricated schema difference or simulated byte count.
# The same-schema normal update skips migration/backup; we separately observe
# the applicable real backup allocator with old+new versions already retained.
BACKUP_CODE = """
import json, sys
from pathlib import Path
from astrid.installer.backend import Backend
from astrid.installer.core import current
from astrid.installer.app_update import locked
from astrid.installer.service import installer_lock_path
from runtime_protocol import platform
root, data, log, uv = map(Path, sys.argv[1:])
backend = Backend(root, log, uv)
lock_path = installer_lock_path(backend.service.home, backend.service.system)
with lock_path.open("a+b") as lock:
    platform.lock_file(lock.fileno(), blocking=False)
    try:
        with locked(root / ".app-update.lock"):
            version = current(root)
            realm = backend.workspace(version, data)
            backend.preflight_stop(data)
            backend.publish_launch_admission(version, data)
            backend.stop(version, data)
            backup = backend.backup(version, data, realm)
            print(json.dumps(backup))
    finally:
        platform.unlock_file(lock.fileno())
"""

STOP_CODE = """
import sys
from pathlib import Path
from astrid.installer.backend import Backend
from astrid.installer.core import current
from astrid.installer.app_update import locked
from astrid.installer.service import installer_lock_path
from runtime_protocol import platform
root, data, log, uv = map(Path, sys.argv[1:])
backend = Backend(root, log, uv)
lock_path = installer_lock_path(backend.service.home, backend.service.system)
with lock_path.open("a+b") as lock:
    platform.lock_file(lock.fileno(), blocking=False)
    try:
        with locked(root / ".app-update.lock"):
            version = current(root)
            if version is not None:
                backend.preflight_stop(data)
                backend.publish_launch_admission(version, data)
                backend.stop(version, data)
    finally:
        platform.unlock_file(lock.fileno())
"""


def installed_command(layout, code):
    version = current(layout)
    python = version / "py" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    uv = layout.bootstrap / ("uv.exe" if os.name == "nt" else "uv")
    return [python, "-I", "-X", "utf8", "-c", code,
            layout.program, layout.data, layout.log_dir / "install.log", uv]


def windows_powershell():
    return Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"


def windows_preflight(layout, env, artifact):
    # Diagnose the prior Get-Acl module-load failure in the *same* environment
    # as the installer. This is setup only; the bootstrap must still run every
    # one of its native private-directory checks.
    code = (
        "$ErrorActionPreference='Stop'; "
        "$PSVersionTable | Out-String | Write-Output; "
        "Write-Output $env:PSModulePath; "
        "Import-Module Microsoft.PowerShell.Security -ErrorAction Stop; "
        "Get-Acl -LiteralPath . | Out-String | Write-Output"
    )
    result = subprocess.run([str(windows_powershell()), "-NoProfile", "-NonInteractive",
                             "-Command", code], env=env, cwd=layout.work,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, timeout=90, check=False)
    (artifact / "windows-powershell-preflight.txt").write_bytes(result.stdout)
    require(result.returncode == 0, "native Windows PowerShell ACL module preflight failed")


def installer_command(candidate, layout, manifest_file):
    if os.name == "nt":
        command = [str(windows_powershell()), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                   "-File", candidate / "public/install.ps1"]
    else:
        command = ["sh", candidate / "public/install"]
    return command + ["--manifest", manifest_file, "--root", layout.program,
                      "--data-root", layout.data, *INSTALL_FLAGS]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True, choices=TARGETS)
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--proof-source", required=True, type=Path)
    parser.add_argument("--artifact", required=True, type=Path)
    args = parser.parse_args()
    args.candidate = args.candidate.resolve(strict=True)
    args.proof_source = args.proof_source.resolve(strict=True)
    args.artifact = args.artifact.resolve()
    proof_sha, frozen_file, frozen_blob, inputs, revision = admit(args)
    runner_temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    require(args.artifact.is_relative_to(runner_temp), "artifact must stay in hosted runner temp")
    args.artifact.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="b1-", dir=runner_temp))
    require(not args.artifact.is_relative_to(work), "evidence writes must not enter measured tree")
    layout = Layout(work)
    manifest = measurement_fixture(inputs, revision)
    manifest_file = work / "measurement-only-manifest.json"
    emit(manifest_file, manifest)
    allocation = Allocation(work)
    require(allocation.unit > 0, "filesystem allocation unit unavailable")
    env = layout.environment()
    report = {
        "schema": "astrid.b1-capacity-observation.v2", "status": "incomplete-observation-only",
        "candidate_app_sha": CANDIDATE, "collector_checkout_sha": proof_sha,
        "collector_file_sha256": digest(Path(__file__)),
        "manifest_git_blob": frozen_blob, "frozen_inputs_sha256": digest(frozen_file),
        "manifest_sha256": digest(manifest_file),
        "capacity_revision": revision, "agent_sha": AGENT, "runtime_sha": RUNTIME,
        "measurement_input": "synthetic test-only admission fixture, never a release pin",
        "frozen_inputs": inputs,
        "orchestrator_ruling": RULING,
        "collector_origin": "banodoco/astrid-app:b7d279edc9132c2cba6c68ea85c07149b26ef435",
        "target": args.target, "lead_mapping": os.environ["B1_LEAD_MAPPING"],
        "run_id": os.environ["GITHUB_RUN_ID"], "run_attempt": os.environ["GITHUB_RUN_ATTEMPT"],
        "event_sha": os.environ["GITHUB_SHA"], "workflow_sha": os.environ["GITHUB_WORKFLOW_SHA"],
        "host": {"system": platform.system(), "machine": platform.machine(),
                 "image_os": os.environ.get("ImageOS"), "image_version": os.environ.get("ImageVersion")},
        "destination_paths": {key: [str(x) for x in paths] for key, paths in layout.paths.items()},
        "volume": {"device": allocation.device, "root": str(work), "allocation_unit_bytes": allocation.unit,
                   "total_bytes": shutil.disk_usage(work).total, "all_paths_share_volume": True},
        "measurement_method": allocation.method,
        "requested_sample_period_seconds": SAMPLE_SECONDS,
        "coverage": {
            "cold_direct_install": "public bootstrap downloads pinned uv/Python, builds temporary installer; actual archive/source, tools, Python, npm/Bun, browser, default-pack prepare/apply, workspace creation and foreground Runtime readiness",
            "retained_version_update": "same manifest forced update; old program, installed Python, caches and packs coexist with candidate through staging/validation/switch/readiness/cleanup",
            "workspace_backup": "real selected Backend.backup after stop, on the generated workspace with both versions retained; separate from actual same-schema update",
            "not_qualified": ["schema-changing migration or R0 copy-only adoption", "arbitrary lived-in workspace/support or local-pack copies (B2 dynamic inputs)",
                              "changed pack pins/rollback fault injection", "cross-volume placement and Windows reparse/foreign volumes",
                              "optional sign-in registration, user PATH and external-agent skill copies", "provider/GPU or physical machine"],
        },
        "installer_flags": list(INSTALL_FLAGS),
        "phases": {},
        "margin_method": {
            "status": "empirical-proposal-not-an-instantaneous-upper-bound",
            "formula_per_phase": "max(largest_class_positive_step, largest_independent_volume_allocation_step) + observed_positive_churn_beyond_peak + max_unexplained_volume_deficit + allocation_unit * max(1, peak_path_entries)",
            "aggregation": "max incremental observed peak per class across complete phases; max empirical reserve per class across phases; absolute co-resident peaks retained separately",
            "caveat": "file tree scans and volume free-space reads can miss short-lived allocation between reads; class peaks are sampled, not atomic. No mathematical bound on missed peak or user-specific allocations is asserted. Do not turn proposal into a production receipt without an accepted evidence/margin disposition.",
        },
    }
    output = args.artifact / "observation.json"
    emit(output, report)
    try:
        if os.name == "nt":
            windows_preflight(layout, env, args.artifact)
        argv = installer_command(args.candidate, layout, manifest_file)
        result = phase(PHASES[0], argv, env, layout, allocation, args.artifact, 2700)
        report["phases"][PHASES[0]] = result
        emit(output, report)
        require(result["exit_code"] == 0 and not result["sampling_errors"], "cold install or observation failed")
        result["selected"] = inspect_selected(layout, manifest, fresh=True)
        emit(output, report)
        prior = current(layout)

        result = phase(PHASES[1], argv + ["--update"], env, layout, allocation, args.artifact, 2700)
        report["phases"][PHASES[1]] = result
        emit(output, report)
        require(result["exit_code"] == 0 and not result["sampling_errors"], "retained-version update or observation failed")
        result["selected"] = inspect_selected(layout, manifest, fresh=False)
        require(current(layout) != prior and prior.is_dir(), "update did not create and retain distinct versions")
        transaction = read(layout.program / "update-transaction.json")
        require(transaction["step"] == "complete", "update transaction is not complete")
        result["transaction"] = {"step": transaction["step"], "kind": transaction["transaction_kind"],
                                 "has_backup": transaction.get("backup") is not None,
                                 "old_version": prior.name, "new_version": current(layout).name}
        emit(output, report)

        result = phase(PHASES[2], installed_command(layout, BACKUP_CODE), env, layout,
                       allocation, args.artifact, 1200)
        report["phases"][PHASES[2]] = result
        emit(output, report)
        require(result["exit_code"] == 0 and not result["sampling_errors"], "backup or observation failed")
        backups = list((layout.program / "backups").glob("*/backup.json"))
        require(bool(backups), "no real backup receipt")
        result["backup_receipts"] = [{"name": path.parent.name, "kind": read(path)["kind"],
                                      "sha256": digest(path)} for path in backups]
        emit(output, report)

        report["destinations"] = {}
        for key in CLASSES:
            evidence = [report["phases"][name]["classes"][key] for name in PHASES]
            peak = max(row["incremental_observed_peak_bytes"] for row in evidence)
            require(peak > 0, "missing positive class allocation: " + key)
            margin = max(row["proposed_empirical_margin_bytes"] for row in evidence)
            report["destinations"][key] = {
                "measured_incremental_sampled_peak_bytes": peak,
                "absolute_sampled_peak_bytes": max(row["absolute_observed_peak_bytes"] for row in evidence),
                "proposed_empirical_margin_bytes": margin,
                "proposed_peak_plus_margin_bytes": peak + margin,
                # Not the producer's admitted receipt schema.
                "approved_margin_bytes": None,
            }
        report["status"] = "complete-phase-observation-only-margin-unqualified"
    except Exception as error:
        report["error"] = str(error)
    finally:
        # Never delete or stop anything by process name. If a selected version
        # was installed, use its own exact stop route only; all roots are
        # runner-owned and discarded at job end. Do not upload raw user logs.
        if report["status"] == "complete-phase-observation-only-margin-unqualified":
            report["cleanup"] = "backup path stopped selected Runtime; Backend.backup owns temporary daemon cleanup"
        elif (layout.program / "current").is_file():
            try:
                stop = subprocess.run([str(x) for x in installed_command(layout, STOP_CODE)],
                                      env=env, cwd=work, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      timeout=180, check=False)
                report["cleanup_stop_exit_code"] = stop.returncode
                if stop.returncode:
                    report["status"] = "incomplete-observation-only"
            except Exception as error:
                report["cleanup_error"] = str(error)
                report["status"] = "incomplete-observation-only"
        emit(output, report)
    # Retain exact observed numbers in the job log as well as the raw artifact.
    # No pin or producer-shaped measured receipt is emitted.
    print(json.dumps({
        "target": report["target"], "status": report["status"],
        "capacity_revision": revision, "frozen_inputs_sha256": report["frozen_inputs_sha256"],
        "run_id": report["run_id"], "observation_sha256": digest(output),
        "destinations": report.get("destinations"),
        "phase_summaries": {name: {
            "exit_code": row["exit_code"], "sample_count": row["sample_count"],
            "max_sample_start_gap_ns": row["max_sample_start_gap_ns"],
            "max_scan_ns": row["max_scan_ns"],
            "peak_observed_incremental_volume_use_bytes": row["peak_observed_incremental_volume_use_bytes"],
        } for name, row in report["phases"].items()},
        "error": report.get("error"),
    }, sort_keys=True), flush=True)
    # Full phase execution can succeed while the margin is not qualified.
    return 0 if report["status"] == "complete-phase-observation-only-margin-unqualified" else 1


if __name__ == "__main__":
    raise SystemExit(main())
