"""CodexBackend — image generation through ``codex exec``.

This backend drives Codex's built-in ``image_generation`` tool.  It does not
read ``OPENAI_API_KEY``; Codex authenticates through ``~/.codex/auth.json``.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import logging
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from astrid.core.generation.backends.base import (
    BackendAdapter,
    GenerationResult,
    parse_dimension_pair,
    split_feature_support,
)
from astrid.core.model_catalog.schema import ModelEntry

logger = logging.getLogger(__name__)

def _real_home() -> Path:
    """The account home from the password database, ignoring ``HOME``.

    The Runtime can be restarted from a shell whose HOME is the install
    home; ``Path.home()`` then points at ``<install>/home`` while the user
    is logged in under the real home.
    """
    try:
        import pwd

        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (AttributeError, ImportError, KeyError, OSError):
        return Path.home()


def codex_home() -> Path:
    """Configured ``CODEX_HOME``, else ``~/.codex`` under the real home."""
    configured = os.environ.get("CODEX_HOME")
    if configured:
        return Path(configured).expanduser()
    return _real_home() / ".codex"


def codex_auth_file() -> Path:
    return codex_home() / "auth.json"


def __getattr__(name: str) -> Path:
    # Dynamic replacements for the former import-time constants, whose
    # frozen ``Path.home()`` broke when the Runtime HOME was the install home.
    if name == "CODEX_AUTH_FILE":
        return codex_auth_file()
    if name == "CODEX_IMAGE_DIR":
        return codex_home() / "generated_images"
    raise AttributeError(name)
MODEL_RE = re.compile(r"^model:\s*(\S+)", re.MULTILINE)
SESSION_RE = re.compile(r"session id:\s*([0-9a-fA-F-]{36})")
_SECRET_KEY = re.compile(r"(authorization|access.?token|refresh.?token|api.?key|password|secret|cookie|credential)", re.I)
_IMAGE_TOOL = re.compile(r"(?:image_generation|image_gen(?:\.imagegen)?)", re.I)
_DIAGNOSTIC_MAX_BYTES = 8 * 1024 * 1024
_ROLLOUT_READ_BYTES = 1024 * 1024

SIZE_HINTS = {
    "1024x1024": "Use a square 1:1 aspect ratio.",
    "1536x1024": "Use a wide landscape 3:2 aspect ratio.",
    "1024x1536": "Use a tall portrait 2:3 aspect ratio.",
    "auto": "",
}
QUALITY_HINTS = {
    "low": "Draft quality is fine; favour speed.",
    "medium": "",
    "high": "Render at high fidelity and detail.",
    "auto": "",
}
BACKGROUND_HINTS = {
    "transparent": "Make the background fully transparent with no backdrop.",
    "opaque": "",
    "auto": "",
}

SubprocessRunner = Callable[..., subprocess.CompletedProcess[str]]


def codex_unavailable_reason(
    *,
    codex_bin: str = "codex",
    auth_file: Path | None = None,
) -> str | None:
    """Return a cheap unavailable reason, or ``None`` when Codex is usable."""
    resolved_auth = codex_auth_file() if auth_file is None else auth_file.expanduser()
    try:
        codex_bin = _codex_binary(codex_bin)
    except ValueError as exc:
        return str(exc)
    if shutil.which(codex_bin) is None:
        return "`codex` binary not found on PATH"
    try:
        auth_present = resolved_auth.is_file()
    except OSError as exc:
        return f"Codex auth file unreadable: {resolved_auth} ({exc})"
    if not auth_present:
        return f"Codex auth file missing: {resolved_auth}"
    return None


def codex_readiness(
    *,
    codex_bin: str = "codex",
    auth_file: Path | None = None,
) -> dict[str, Any]:
    """Structured Codex binary/auth readiness for ``astrid doctor``.

    Names the exact binary and auth paths checked so a Runtime launched
    with the install home as HOME is diagnosable. Report-only: Codex is
    one optional backend, so missing Codex never fails doctor by itself.
    """
    resolved_auth = codex_auth_file() if auth_file is None else auth_file.expanduser()
    override = os.environ.get("ASTRID_CODEX_BIN") or None
    binary_source = "ASTRID_CODEX_BIN" if override else "PATH"
    try:
        resolved_binary = _codex_binary(codex_bin)
    except ValueError as exc:
        try:
            invalid_auth_present = resolved_auth.is_file()
        except OSError:
            invalid_auth_present = False
        return {
            "status": "invalid_binary_override", "ok": False,
            "binary": override or codex_bin, "binary_source": binary_source,
            "binary_present": False,
            "auth_file": str(resolved_auth), "auth_home": str(resolved_auth.parent),
            "auth_present": invalid_auth_present,
            "detail": str(exc), "fix": "Set ASTRID_CODEX_BIN to an absolute Codex path.",
        }
    binary_present = shutil.which(resolved_binary) is not None
    try:
        auth_present = resolved_auth.is_file()
    except OSError as exc:
        return {
            "status": "error", "ok": False,
            "binary": resolved_binary, "binary_source": binary_source,
            "binary_present": binary_present,
            "auth_file": str(resolved_auth), "auth_home": str(resolved_auth.parent),
            "auth_present": False,
            "detail": str(exc), "fix": "Check that CODEX_HOME is readable.",
        }
    if not binary_present:
        status, detail = "missing_binary", f"`codex` binary not found: {resolved_binary}"
        fix = "Install Codex, or set ASTRID_CODEX_BIN to its absolute path."
    elif not auth_present:
        status, detail = "missing_auth", f"Codex auth file missing: {resolved_auth}"
        fix = "Run codex login."
    else:
        status, detail, fix = "ready", f"Codex binary at {resolved_binary}; auth at {resolved_auth}", ""
    return {
        "status": status, "ok": status == "ready",
        "binary": resolved_binary, "binary_source": binary_source,
        "binary_present": binary_present,
        "auth_file": str(resolved_auth), "auth_home": str(resolved_auth.parent),
        "auth_present": auth_present,
        "detail": detail, "fix": fix,
    }



def _codex_binary(fallback: str) -> str:
    override = os.environ.get("ASTRID_CODEX_BIN")
    if override:
        if not Path(override).is_absolute():
            raise ValueError("ASTRID_CODEX_BIN must be an absolute path")
        return override
    return fallback


_ATTEMPT_HOME_ENV = "ASTRID_CODEX_ATTEMPT_HOME"
_attempt_home_override: str | None = None


@contextlib.contextmanager
def managed_attempt_home(path: str | Path):
    """Bind a managed attempt's private Codex home for this process.

    The pack host's command custody binds the launch environment, and the
    attempt's Git source checks compare against it: writing the home into
    os.environ after launch failed them ("command inventory delegated closure
    is uncertain"). The environment variable still works for standalone use.
    """
    global _attempt_home_override
    previous, _attempt_home_override = _attempt_home_override, str(path)
    try:
        yield
    finally:
        _attempt_home_override = previous


def _managed_home() -> str | None:
    return _attempt_home_override or os.environ.get(_ATTEMPT_HOME_ENV)


class CodexBackend(BackendAdapter):
    """Generate images via Codex's built-in ``image_generation`` tool."""

    def __init__(
        self,
        *,
        runner: SubprocessRunner | None = None,
        codex_bin: str = "codex",
        generated_images_dir: Path | None = None,
    ) -> None:
        self._runner = runner or subprocess.run
        self._codex_bin = codex_bin
        self._generated_images_dir = generated_images_dir or codex_home() / "generated_images"
        self._last_stdout = ""
        self._last_stderr = ""
        self._last_started_at = ""

    def generate(
        self,
        entry: ModelEntry,
        mode: str,
        params: dict[str, Any],
        out_dir: Path,
    ) -> GenerationResult:
        mode_spec = entry.modes[mode]
        out_dir = out_dir.resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        retention_seconds = _diagnostics_retention_seconds(params)

        t0 = time.monotonic()
        started_at = time.time()
        self._last_started_at = dt.datetime.fromtimestamp(started_at, dt.timezone.utc).isoformat()
        # Managed attempts keep Codex's generated files and credentials inside
        # the host's measured scratch tree, never in the user's global cache.
        managed_home = _managed_home()
        if managed_home:
            self._generated_images_dir = Path(managed_home) / "generated_images"
        try:
            session_id, _stdout, _stderr = self._run_codex_once(params)
        except BaseException:
            self._write_diagnostics(out_dir, params, session_id=None, duration_ms=int((time.monotonic() - t0) * 1000))
            raise
        diagnostic_path, backend_metadata = self._write_diagnostics(
            out_dir, params, session_id=session_id,
            duration_ms=int((time.monotonic() - t0) * 1000),
            retention_seconds=retention_seconds,
        )
        model_match = MODEL_RE.search(_stdout + "\n" + _stderr)
        rollout_model = backend_metadata.get("model_actual")
        model_actual = str(rollout_model or params.get("model") or (model_match.group(1) if model_match else ""))
        source_paths = self._collect_new_images(session_id, started_at)
        if not source_paths:
            raise RuntimeError(
                f"codex session {session_id} produced no ig_*.png or exec-*.png in "
                f"{self._generated_images_dir / session_id}\n"
                "--- Codex tool output tail ---\n"
                + _diagnostic_tail(_stdout + "\n" + _stderr)
            )

        size = _requested_size(params)
        image_paths = []
        output_metadata = []
        for src in source_paths:
            dst = self._copy_output(src, out_dir)
            image_paths.append(dst)
            output_metadata.append(_conform_image(dst, size) if size else {})
        duration_ms = int((time.monotonic() - t0) * 1000)
        applied, dropped = split_feature_support(params, mode_spec.supports)
        return GenerationResult(
            image_paths=image_paths,
            seed_used=int(params.get("seed") or 0),
            model_actual=model_actual,
            duration_ms=duration_ms,
            applied_features=applied,
            request_id=session_id,
            source_urls=[str(path) for path in source_paths],
            output_metadata=output_metadata,
            error=None,
            backend_metadata={
                **backend_metadata,
                "model_actual": model_actual,
                "reasoning_effort": backend_metadata.get("reasoning_effort") or params.get("reasoning") or "high",
            },
            diagnostics_path=diagnostic_path,
        )

    def _run_codex_once(self, params: dict[str, Any]) -> tuple[str, str, str]:
        prompt = _build_codex_prompt(params)
        timeout = int(params.get("timeout") or 300)
        reasoning = str(params.get("reasoning") or "high")
        if reasoning not in {"low", "medium", "high", "xhigh"}:
            raise ValueError("Codex reasoning must be low, medium, high, or xhigh")
        # macOS refuses a second seatbelt application inside the host's
        # enforced sandbox. Keep that outer FS/network boundary as the sole
        # owner for managed tasks; standalone CLI use retains read-only.
        policy = json.loads(os.environ.get("ASTRID_NETWORK_POLICY") or "{}")
        broker_policy = policy.get("broker", {})
        host_sandboxed = bool(
            _managed_home()
            and os.environ.get("ASTRID_BROKER_PROXY")
            and policy.get("proxy") == os.environ.get("ASTRID_BROKER_PROXY")
            and broker_policy.get("host_managed")
            and broker_policy.get("enforced")
        )
        cmd = [
            _codex_binary(self._codex_bin),
            "exec",
            prompt,
            "--skip-git-repo-check",
            "--sandbox",
            "danger-full-access" if host_sandboxed else "read-only",
            "-c",
            f"model_reasoning_effort={reasoning}",
            # Skip bundled system skills (e.g. imagegen): the model otherwise
            # detours through them before calling the built-in tool.
            "-c",
            "skills.bundled.enabled=false",
        ]
        if params.get("model"):
            cmd.extend(["-m", str(params["model"])])
        # shell_snapshot runs a login shell at start that exits while its children
        # (sed, wc, tr, a nested zsh) still run; the host's process-custody census
        # cannot prove those orphans' ancestry and fails the attempt ("census child
        # requires unadmitted absent ancestry"). A managed image run uses no shell.
        cmd.extend(["--enable", "image_generation", "--disable", "apps", "--disable", "plugins",
                    "--disable", "shell_snapshot"])
        for ref_path in _reference_paths(params):
            cmd.append(f"--image={ref_path}")
        child_env = dict(os.environ)
        managed_home = _managed_home()
        if managed_home:
            child_env["CODEX_HOME"] = managed_home
            # The OS sandbox cannot consult macOS Keychain trust services.
            # Use the system-maintained PEM roots; never disable TLS checks.
            system_roots = Path("/etc/ssl/cert.pem")
            if system_roots.is_file():
                child_env.setdefault("SSL_CERT_FILE", str(system_roots))
                child_env.setdefault("CODEX_CA_CERTIFICATE", str(system_roots))

        try:
            self._last_stdout = ""
            self._last_stderr = ""
            proc = self._runner(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                text=True,
                env=child_env,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("`codex` CLI not found on PATH") from exc
        except subprocess.TimeoutExpired as exc:
            self._last_stdout = _as_text(exc.stdout)
            self._last_stderr = _as_text(exc.stderr)
            raise RuntimeError(f"codex timed out after {timeout}s") from exc

        output = proc.stdout or ""
        stderr = proc.stderr or ""
        self._last_stdout, self._last_stderr = output, stderr
        combined = output + ("\n" if output and stderr else "") + stderr
        if proc.returncode != 0:
            raise RuntimeError(
                f"codex exited with return code {proc.returncode}\n"
                "--- codex output tail ---\n"
                + _diagnostic_tail(combined)
            )
        # Codex CLI 0.169+ prints the banner on stderr; accept either stream.
        match = SESSION_RE.search(combined)
        if not match:
            raise RuntimeError(
                "could not find a Codex session id in output; image likely "
                "was not generated\n--- codex output tail ---\n"
                + _diagnostic_tail(combined)[-1500:]
            )
        return match.group(1), output, stderr

    def _write_diagnostics(
        self, out_dir: Path, params: dict[str, Any], *, session_id: str | None,
        duration_ms: int, retention_seconds: int | None = None,
    ) -> tuple[Path | None, dict[str, Any]]:
        """Write a bounded, credential-free receipt for this managed attempt."""
        home = _managed_home()
        if not home:
            return None, {}
        home_path = Path(home).resolve()
        rollouts = []
        model_actual = None
        reasoning_effort = None
        timestamps: list[dt.datetime] = []
        image_calls: list[dt.datetime | None] = []
        image_tool_calls: list[dict[str, Any]] = []
        for path in sorted(home_path.glob("sessions/**/rollout-*.jsonl")):
            if not path.is_file() or path.is_symlink():
                continue
            records = []
            try:
                size = path.stat().st_size
                with path.open("rb") as stream:
                    if size <= _ROLLOUT_READ_BYTES:
                        contents = stream.read(_ROLLOUT_READ_BYTES)
                    else:
                        head_size = _ROLLOUT_READ_BYTES // 2
                        tail_size = _ROLLOUT_READ_BYTES - head_size
                        head = stream.read(head_size)
                        stream.seek(size - tail_size)
                        tail = stream.read(tail_size)
                        contents = head + b"\n" + tail.split(b"\n", 1)[-1]
                lines = contents.decode("utf-8", "replace").splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    event = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if not isinstance(event, dict):
                    continue
                safe_event = _redact_value(event)
                records.append(safe_event)
                timestamp = _event_timestamp(event.get("timestamp"))
                if timestamp is not None:
                    timestamps.append(timestamp)
                model, effort = _rollout_settings(event)
                model_actual = model_actual or model
                reasoning_effort = reasoning_effort or effort
                if _is_image_generation_call(event):
                    image_calls.append(timestamp)
                    tool_call = _image_tool_call(event)
                    image_tool_calls.append(tool_call or {"prompt": None})
            rollouts.append({
                "path": path.relative_to(home_path).as_posix(), "events": records,
                "truncated": size > _ROLLOUT_READ_BYTES,
            })
        first_stamp = min(timestamps) if timestamps else None
        last_stamp = max(timestamps) if timestamps else None
        first_image = min((stamp for stamp in image_calls if stamp is not None), default=None)
        metadata = {
            "model_actual": model_actual,
            "reasoning_effort": reasoning_effort or params.get("reasoning") or "high",
            "wall_time_ms": int((last_stamp - first_stamp).total_seconds() * 1000) if first_stamp and last_stamp else duration_ms,
            "time_to_first_image_ms": int((first_image - first_stamp).total_seconds() * 1000) if first_image and first_stamp else None,
            "image_generation_count": len(image_calls),
            "image_tool_calls": image_tool_calls,
            **({"prompt_rewritten": any(
                call.get("prompt") != _verbatim_tool_prompt(params)
                for call in image_tool_calls
            )} if params.get("prompt_mode", "agent") == "verbatim" else {}),
            "rollout_count": len(rollouts),
        }
        payload = {
            "schema": "astrid.codex-session-diagnostics.v1",
            "session_id": session_id,
            "started_at": self._last_started_at,
            "retention_seconds": retention_seconds or _diagnostics_retention_seconds(params),
            "metadata": metadata,
            "image_tool_calls": image_tool_calls,
            "stdout": _redact_text(self._last_stdout)[-65536:],
            "stderr": _redact_text(self._last_stderr)[-65536:],
            "rollouts": rollouts,
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if len(encoded) > _DIAGNOSTIC_MAX_BYTES:
            payload["rollouts"] = []
            payload["rollouts_truncated"] = True
            payload["stdout"] = payload["stdout"][-8192:]
            payload["stderr"] = payload["stderr"][-8192:]
            encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        out_dir.mkdir(parents=True, exist_ok=True)
        diagnostic = out_dir / "codex-session.json"
        diagnostic.write_bytes(encoded + b"\n")
        from astrid.core._shared import run_logs
        log_root = out_dir.parent if out_dir.name == "images" else out_dir
        run_logs.declare(log_root, run_logs.LogDecl(
            name="codex-session", role="run", path=str(diagnostic.resolve()),
            durability="temporary",
        ))
        return diagnostic, metadata

    def _collect_new_images(self, session_id: str, since: float) -> list[Path]:
        session_dir = self._generated_images_dir / session_id
        if not session_dir.is_dir():
            return []
        found = [
            path
            for path in session_dir.glob("*.png")
            if path.name.startswith(("ig_", "exec-"))
            if path.stat().st_size > 0 and path.stat().st_mtime >= since - 1
        ]
        return sorted(found, key=lambda path: path.stat().st_mtime)

    @staticmethod
    def _copy_output(src: Path, out_dir: Path) -> Path:
        index = 0
        while True:
            dst = out_dir / f"codex_{index:03d}.png"
            if not dst.exists():
                break
            index += 1
        shutil.copy2(src, dst)
        return dst


def _requested_size(params: dict[str, Any]) -> tuple[int, int] | None:
    size = parse_dimension_pair(params.get("size"))
    if size and (size[0] <= 0 or size[1] <= 0):
        raise ValueError("Codex image dimensions must be positive")
    return size


def _conform_image(path: Path, size: tuple[int, int]) -> dict[str, Any]:
    from PIL import Image, ImageOps

    with Image.open(path) as image:
        source_size = image.size
        conformed = ImageOps.fit(image, size, method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
        conformed.save(path, format="PNG")
    return {
        "requested_size": list(size),
        "delivered_size": list(size),
        "source_size": list(source_size),
        "conform": "center_crop+resize",
    }


def _build_codex_prompt(params: dict[str, Any]) -> str:
    caller_prompt = str(params.get("prompt") or "")
    prompt = caller_prompt if params.get("prompt_mode", "agent") == "verbatim" else caller_prompt.strip()
    if not prompt.strip():
        raise RuntimeError("codex backend requires a non-empty prompt")
    prompt_mode = params.get("prompt_mode", "agent")
    if prompt_mode not in {"agent", "verbatim"}:
        raise ValueError("Codex prompt_mode must be 'agent' or 'verbatim'")
    references = _references(params)
    if prompt_mode == "verbatim":
        preamble = "\n".join(f"Reference {index}: {item['role']}" for index, item in enumerate(references, 1))
        tool_prompt = f"{preamble}\n\n{caller_prompt}" if preamble else caller_prompt
        instructions = [
            "Call the built-in image_generation tool exactly once. Pass its prompt argument exactly as the text below, unchanged, with no rewriting, additions, or omissions. Make no other tool calls."
        ]
        if references:
            instructions.append(
                f"The {len(references)} attached images are provided in the listed order; include all of them with num_last_images_to_include={len(references)} if the tool exposes that option."
            )
        return "\n".join([
            *instructions,
            "",
            "Exact image tool prompt:",
            tool_prompt,
            "",
            "After the tool returns, reply with exactly the single line: GENERATED",
        ])
    parts = [
        "Use ONLY your built-in image generation tool (image_generation or "
        "image_gen.imagegen, as exposed in this session) to create the image "
        "described below. Do NOT run any shell command, script, curl, python, "
        "or external CLI; do NOT use ~/.claude, run.sh, or any saved-image "
        "helper. Just call the image_generation tool directly.",
        "",
        f"Image: {prompt}",
    ]

    negative_prompt = str(params.get("negative_prompt") or "").strip()
    if negative_prompt:
        parts.extend(["", f"Avoid: {negative_prompt}"])

    references = _reference_paths(params)
    if references:
        # Describe only roles actually attached: a character-only t2i call
        # must not tell the model its character sheet is the source image.
        roles = [reference["role"] for reference in _references(params)]
        parts.extend([
            "",
            "Attached reference images, in order: "
            + "; ".join(f"{index}) {text}" for index, text in enumerate(roles, start=1))
            + ".",
        ])
        parts.append(
            f"The {len(references)} references are already attached to this conversation. "
            f"Use num_last_images_to_include={len(references)} when the tool exposes it; "
            "do not reopen the attachment files through referenced_image_paths."
        )

    size = _requested_size(params)
    size_hint = SIZE_HINTS.get(str(params.get("size") or "auto"), "")
    if size and not size_hint:
        orientation = "widescreen" if size[0] > size[1] else "portrait" if size[0] < size[1] else "square"
        size_hint = f"Use a {size[0] / size[1]:.2f}:1 {orientation} aspect ratio."
    hints = [
        size_hint,
        QUALITY_HINTS.get(str(params.get("quality") or "auto"), ""),
        BACKGROUND_HINTS.get(str(params.get("background") or "auto"), ""),
    ]
    hints = [hint for hint in hints if hint]
    if hints:
        parts.extend(["", " ".join(hints)])

    seed = params.get("seed")
    if seed not in (None, ""):
        parts.extend(["", f"Use seed {seed} as a variation identifier if helpful."])

    parts.extend(
        [
            "",
            "After the tool returns the image, reply with exactly the single "
            "line: GENERATED",
        ]
    )
    return "\n".join(parts)


_REFERENCE_ROLE_TEXT = {
    "image_ref": "the source image: edit this image, keeping its camera, composition "
    "and framing except where the request changes them",
    "style_ref": "the character/style reference: match its art style, and wherever "
    "the request features its character, keep that character's face, hair and clothing",
    "brand_ref": "the brand guide: follow its palette and marks",
}


def _references(params: dict[str, Any]) -> list[dict[str, str]]:
    references = []
    for name in ("image_ref", "style_ref", "brand_ref"):
        if params.get(name):
            references.append({"path": str(params[name]), "role": _REFERENCE_ROLE_TEXT[name], "name": name})
    extra = params.get("extra_refs") or []
    if not isinstance(extra, list):
        raise ValueError("Codex extra_refs must be a list")
    for index, item in enumerate(extra):
        if isinstance(item, str):
            path, role = item, f"additional reference {index + 1}"
        elif isinstance(item, dict):
            path = item.get("path") or item.get("file") or item.get("ref")
            role = item.get("role") or f"additional reference {index + 1}"
            # Managed descriptors are accepted by the SDK boundary; the execution
            # host replaces them with attempt-local paths before backend dispatch.
            path = item.get("materialized_path") or path
        else:
            raise ValueError("Codex extra_refs entries must be paths or managed descriptors")
        if not isinstance(path, str) or not path:
            raise ValueError(f"Codex extra_refs entry {index + 1} needs a materialized path")
        if not isinstance(role, str) or not role.strip():
            raise ValueError(f"Codex extra_refs entry {index + 1} role must be non-empty text")
        references.append({"path": path, "role": role.strip(), "name": f"extra_refs[{index}]"})
    if len(references) > 4:
        raise ValueError("Codex accepts at most four reference images")
    return references


def _verbatim_tool_prompt(params: dict[str, Any]) -> str:
    prompt = str(params.get("prompt") or "")
    references = _references(params)
    if not references:
        return prompt
    return "\n".join([*(f"Reference {i}: {ref['role']}" for i, ref in enumerate(references, 1)), "", prompt])


def _reference_paths(params: dict[str, Any]) -> list[Path]:
    paths = []
    for item in _references(params):
        path = Path(item["path"]).expanduser()
        if not path.is_file():
            raise RuntimeError(f"Codex {item['name']} must be a materialized local image: {path}")
        paths.append(path)
    return paths


def _diagnostic_tail(output: str) -> str:
    # Signed download URLs may occur in provider/plugin errors. Preserve the
    # hostname/path and tool error without leaking query credentials.
    sanitized = re.sub(r"(https?://[^\s?]+)\?[^\s]+", r"\1?<redacted>", output)
    return sanitized[-6000:]


def _as_text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value or "")


def _diagnostics_retention_seconds(params: dict[str, Any]) -> int:
    raw = params.get("diagnostics_retention_seconds")
    if raw in (None, ""):
        raw = os.environ.get("ASTRID_CODEX_DIAGNOSTICS_RETENTION_SECONDS", "900")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("Codex diagnostics retention must be an integer number of seconds") from exc
    if value < 60 or value > 86400:
        raise ValueError("Codex diagnostics retention must be between 60 and 86400 seconds")
    return value


def _event_timestamp(raw: Any) -> dt.datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _redact_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): "<redacted>" if _SECRET_KEY.search(str(key)) else _redact_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value)
    return value


def _redact_text(value: str) -> str:
    value = re.sub(r"(https?://[^\s?]+)\?[^\s]+", r"\1?<redacted>", value)
    value = re.sub(
        r"(?i)(authorization|access[_ -]?token|refresh[_ -]?token|api[_ -]?key|password|secret|cookie)(\s*[:=]\s*)([^\s,;]+)",
        r"\1\2<redacted>", value,
    )
    return value


def _rollout_settings(event: dict[str, Any]) -> tuple[str | None, str | None]:
    values: list[dict[str, Any]] = []
    payload = event.get("payload")
    if isinstance(payload, dict):
        values.append(payload)
        info = payload.get("info")
        if isinstance(info, dict):
            values.append(info)
    values.append(event)
    model = effort = None
    for value in values:
        if not model:
            candidate = value.get("model") or value.get("model_slug")
            if isinstance(candidate, str) and candidate:
                model = candidate
        if not effort:
            candidate = value.get("reasoning_effort") or value.get("effort")
            if isinstance(candidate, str) and candidate:
                effort = candidate
    return model, effort


def _is_image_generation_call(event: dict[str, Any]) -> bool:
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return False
    if payload.get("type") not in {"function_call", "tool_call", "tool_use"}:
        return False
    name = payload.get("name") or payload.get("tool") or payload.get("tool_name")
    return isinstance(name, str) and bool(_IMAGE_TOOL.search(name))


def _image_tool_call(event: dict[str, Any]) -> dict[str, Any] | None:
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return None
    arguments = payload.get("arguments") or payload.get("args") or payload.get("input")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return None
    if not isinstance(arguments, dict):
        return None
    call = {key: arguments[key] for key in ("prompt", "size", "quality") if key in arguments}
    return call
