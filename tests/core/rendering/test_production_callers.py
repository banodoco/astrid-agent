"""Repository source-topology allowlist for concrete renderer dependencies.

The ``rendering.render`` executor is a backend-neutral facade: concrete
renderers (``astrid.packs.rendering.rendering.renderers.*``) are pluggable
implementations that production code must reach only through the rendering
registry / ``RenderService``.  This gate greps the checked-in ``astrid/``
source tree (site-packages and vendored code are never scanned) and fails
if any production module:

* imports ``astrid.packs.rendering.rendering.renderers.*``,
* references the facade runtime module
  (``astrid.packs.rendering.actions.render.run``) in argv / imports —
  i.e. spawns ``python -m astrid.packs.rendering.actions.render.run``
  or imports the facade entrypoint directly.

Exemptions are explicit and listed below with their reasons: executor
manifests (data, not code), the backend implementations themselves, the
facade package, the legacy engine module it preserves, and the pack
raw-command launcher that backend renderer manifests execute.
"""

from __future__ import annotations

import ast
import hashlib
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
ASTRID_DIR = REPO_ROOT / "astrid"

# ---------------------------------------------------------------------------
# Patterns
# ---------------------------------------------------------------------------

# ``import astrid.packs.rendering.rendering.renderers...`` or
# ``from astrid.packs.rendering.rendering.renderers... import ...`` (any depth).
_BACKEND_IMPORT = r"(?:import|from)\s+astrid\.packs\.rendering\.rendering\.renderers(?:\.[A-Za-z_]\w*)*"

# The retired legacy engine import pattern, retained only as a negative scan.
# (``import astrid.packs.rendering.actions.render.legacy_engine`` /
# ``from astrid.packs.rendering.actions.render.legacy_engine import ...``)
# or as a name in a package import
# (``from astrid.packs.rendering.actions.render import legacy_engine``).
_LEGACY_ENGINE_IMPORT = (
    r"(?:"
    r"(?:import|from)\s+astrid\.packs\.rendering\.actions\.render\.legacy_engine"
    r"|from\s+astrid\.packs\.rendering\.actions\.render\s+import\s+[^\n]*legacy_engine"
    r")"
)

# Any literal reference to the facade runtime module: ``-m
# astrid.packs.rendering.actions.render.run`` argv spawns, argv-list
# strings, and direct imports.  Executor manifests declare this module in
# their argv and ``metadata.runtime_module`` and are exempt as data.
_RENDER_RUN_REF = r"astrid\.packs\.rendering\.actions\.render\.run"

_PY_GLOBS = ("--glob", "*.py")
_SPAWN_GLOBS = ("--glob", "*.py", "--glob", "*.yaml", "--glob", "*.yml", "--glob", "*.json")

# ---------------------------------------------------------------------------
# Allowlist
# ---------------------------------------------------------------------------

# Backend implementations: any module inside the rendering/renderers package is the
# implementation of a pluggable renderer and may import sibling renderers
# (e.g. the FFmpeg backend reuses the Remotion transport lock).
_BACKEND_IMPL_PREFIX = "astrid/packs/rendering/rendering/renderers/"

# Explicitly allowlisted production files, each with its reason.  The facade
# owns all dispatch; the legacy engine module is the characterized
# pre-facade implementation preserved verbatim for parity fixtures; the pack
# launcher is the raw-command entrypoint that backend renderer manifests
# execute (it dispatches by the transport-selected qualified backend id).
_ALLOWED_FILES: dict[str, str] = {
    "astrid/core/rendering/remotion_runtime.py": (
        "Remotion runtime owner: lazily imports the concrete remotion "
        "renderer's lock and run modules because it IS the server-owned "
        "Remotion runtime (project discovery, render lock, frame capture), "
        "not a backend-neutral caller"
    ),
    "astrid/core/rendering/_effect_registry.py": (
        "product-owned registry generator: settles outputs under the shared Remotion lock "
        "and returns the inherited lock receipt"
    ),
    "astrid/packs/rendering/run.py": (
        "pack raw-command launcher: entrypoint that backend renderer "
        "manifests execute; dispatches to the transport-selected backend"
    ),
    "astrid/packs/rendering/actions/render/run.py": (
        "render facade: neutral adapter that delegates all dispatch to "
        "RenderService"
    ),
    "astrid/packs/video_editing/orchestrators/hype/steps.py": (
        "hype render step: orchestrator child invocation of the neutral "
        "render facade (the gateway `executors run` family was retired with "
        "the task-mode runtime; pack orchestrators invoke capability run "
        "modules directly under ASTRID_INTERNAL_INVOCATION, same as the "
        "editorial children). Reaches only the facade, never a backend."
    ),
    "astrid/sdk/host_bootstrap.py": (
        "host bootstrap probe: names the render action module as a string in "
        "the importlib.util.find_spec probe table; it only locates the module "
        "to bind the installed product root and never imports or spawns it"
    ),
    "astrid/packs/rendering/actions/timeline_visualize/composed_frame.py": (
        "timeline_visualize composed-frame capture: lazily imports the "
        "remotion renderer's frame-capture entrypoints "
        "(capture_remotion_frames, PersistentRemotionFrameSession); "
        "there is no registry-level frame-capture API, and this is the only "
        "action that needs per-frame Remotion stills"
    ),
    "astrid/core/rendering/routing.py": (
        "shared renderer routing rule: delegates the structural decision to "
        "the FFmpeg backend's public API, whose backend-owned support rule "
        "must remain the single source of truth"
    ),
    "astrid/packs/rendering/actions/timeline_visualize/ffmpeg_frame_grab.py": (
        "timeline_visualize FFmpeg frame-grab action: uses the FFmpeg "
        "backend's public still-frame helpers for the frames that backend "
        "can render without Remotion"
    ),
    "astrid/packs/rendering/actions/render/__init__.py": (
        "render facade package marker"
    ),
    "astrid/packs/rendering/actions/render/audio_reactive_colour.py": (
        "render facade compatibility alias: keeps the historical module path "
        "for the FFmpeg backend specialization"
    ),
}

# Single-statement exemptions: the file is NOT allowlisted wholesale; only the
# exact import statements listed here are permitted for it. Any other backend
# import from the same file still fails the gate.
_ALLOWED_STATEMENTS: dict[str, dict[str, str]] = {
    "astrid/core/execution/host_render_support.py": {
        "from astrid.packs.rendering.rendering.renderers.ffmpeg import element_clips": (
            "host render preflight: asks the FFmpeg backend's public "
            "element_clips helper whether a timeline needs the Remotion "
            "element pass, so the host validates the Remotion runtime for "
            "exactly the timelines the backend will hand to it"
        ),
    },
    "astrid/packs/rendering/actions/render/task_adapter.py": {
        "from astrid.packs.rendering.rendering.renderers.ffmpeg.support import _canvas": (
            "managed clip render (Plan 128 CR-3): the frozen-snapshot clip "
            "task reads the timeline canvas (width, height, fps) with the "
            "FFmpeg backend's own geometry helper, so an isolated clip frame "
            "matches the film frame that backend will render"
        ),
        "from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter": (
            "managed clip render (Plan 128 CR-3): the clip task drives the "
            "FFmpeg backend's window adapter directly (prepare_window, "
            "render_window, renderer_digest, owned-subprocess communication); "
            "no registry- or RenderService-level API exposes a managed clip "
            "check/copy. Plan 128 CR-10 replaces this coupling with one "
            "internal runner interface"
        ),
        "from astrid.packs.rendering.rendering.renderers.ffmpeg import elements, python_adapter": (
            "managed clip render (Plan 128 CR-3): resolves the clip's "
            "renderer owner through the FFmpeg backend's element lookup, then "
            "prepares that owner's window; Plan 128 CR-10 replaces this "
            "coupling with one internal runner interface"
        ),
        "from astrid.packs.rendering.rendering.renderers.ffmpeg import elements": (
            "resolved renderer eligibility (Plan 125 R1.9-agent): before any "
            "clip task is admitted, the clip task adapter asks the FFmpeg "
            "backend's element lookup whether the element's resolved renderer "
            "is a pack runner, so a browser-rendered element is refused "
            "instead of admitted and failed later inside the render; Plan 128 "
            "CR-10 replaces this coupling with one internal runner interface"
        ),
    },
}

# Manifests (executor / renderer declarations) are data, not code: their argv
# and metadata declare the facade runtime module and neutral selectors.
_MANIFEST_SUFFIXES = {".yaml", ".yml", ".json"}

# Only these two source contexts can be exempted from the render-run scan.
# Neither file is allowlisted: additional references remain violations.
_REFUSAL_PATH = "astrid/core/pack/entrypoint.py"
_LOCATOR_PATH = "astrid/installer/backend.py"
_REFUSAL_DOCSTRING = """Canonical entrypoint guard for pack run.py modules.

Each pack's ``run.py`` ``__main__`` block should call
``guard_canonical_entrypoint("<pack_id>")`` *before* any other logic. The
guard refuses direct invocation (e.g. ``python -m astrid.packs.rendering.actions.render.run``)
and only allows the call to proceed when launched from the canonical Astrid
runners, which set ``ASTRID_INTERNAL_INVOCATION=1`` in the subprocess env, or
from the sanctioned in-process runtime context.
"""

# SHA-256 of ast.get_source_segment(source, Backend._installed_product_root)
# at the reviewed source cut. Pin the method, not the file or a line number:
# the isolated -I -B -c probe uses find_spec(module).origin only and validates
# origins against the selected installed tree. Any change to its script, use,
# or surrounding method fails closed for review, even if the matched line
# itself is unchanged.
_LOCATOR_METHOD_SHA256 = "ccb14c5b2789747a8c015e4931f834ab9e2e8f389fe1386122160ca9f106105f"


# ---------------------------------------------------------------------------
# Machinery
# ---------------------------------------------------------------------------


def _run_grep(pattern: str, globs: tuple[str, ...]) -> list[str]:
    """Run ripgrep over ``astrid/`` and return matching ``path:line:...`` lines.

    Falls back to a Python regex scan when ripgrep is unavailable. An exit
    code of 1 (no matches) is not an error.
    """
    try:
        result = subprocess.run(
            ["rg", "--no-heading", "-n", *globs, pattern, str(ASTRID_DIR)],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except FileNotFoundError:
        # macOS ships BSD grep, which does not implement ``-P``. Keep this
        # source-topology gate working on clean hosts without ripgrep by
        # applying the same regex to the requested file suffixes in Python.
        suffixes = {glob[1:] for glob in globs if glob.startswith("*")}
        expression = re.compile(pattern)
        matches = []
        for path in sorted(ASTRID_DIR.rglob("*")):
            if not path.is_file() or path.suffix not in suffixes:
                continue
            lines = path.read_text(encoding="utf-8").splitlines()
            matches.extend(
                f"{path}:{line_number}:{line}"
                for line_number, line in enumerate(lines, start=1)
                if expression.search(line)
            )
        return matches
    if result.returncode not in (0, 1):
        raise RuntimeError(f"source scan failed: {result.stderr}")
    return [line for line in result.stdout.splitlines() if line.strip()]


def _rel_path(match: str) -> str:
    """Return the repo-relative source path for a grep match line."""
    raw = match.split(":", 1)[0]
    path = Path(raw).resolve()
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def _allowed(match: str, *, manifests_ok: bool) -> bool:
    """Whether a match line is covered by the allowlist."""
    rel = _rel_path(match)
    if rel.startswith(_BACKEND_IMPL_PREFIX):
        return True
    if rel in _ALLOWED_FILES:
        return True
    parts = match.split(":", 2)
    if len(parts) == 3 and parts[2].strip() in _ALLOWED_STATEMENTS.get(rel, {}):
        return True
    if manifests_ok and Path(rel).suffix in _MANIFEST_SUFFIXES:
        return True
    return False


def _documented_render_ref(match: str) -> bool:
    """Accept only the reviewed refusal docstring or installed-root locator."""
    rel = _rel_path(match)
    if rel not in {_REFUSAL_PATH, _LOCATOR_PATH}:
        return False

    try:
        _, raw_number, line = match.split(":", 2)
        number = int(raw_number)
        source = (REPO_ROOT / rel).read_text(encoding="utf-8")
        lines = source.splitlines()
        if (
            not 1 <= number <= len(lines)
            or lines[number - 1] != line
            or len(re.findall(_RENDER_RUN_REF, line)) != 1
        ):
            return False
        tree = ast.parse(source)
    except (OSError, UnicodeError, ValueError, SyntaxError):
        return False

    def contains(node: ast.Constant) -> bool:
        return (
            isinstance(node.value, str)
            and node.lineno < number < node.end_lineno
        )

    if rel == _REFUSAL_PATH:
        if (
            ast.get_docstring(tree, clean=False) != _REFUSAL_DOCSTRING
            or line != (
                "guard refuses direct invocation (e.g. ``python -m "
                "astrid.packs.rendering.actions.render.run``)"
            )
        ):
            return False
        doc = tree.body[0]
        return (
            isinstance(doc, ast.Expr)
            and isinstance(doc.value, ast.Constant)
            and contains(doc.value)
        )

    methods = [
        method
        for cls in tree.body
        if isinstance(cls, ast.ClassDef) and cls.name == "Backend"
        for method in cls.body
        if isinstance(method, ast.FunctionDef)
        and method.name == "_installed_product_root"
    ]
    if len(methods) != 1:
        return False
    method = methods[0]
    segment = ast.get_source_segment(source, method)
    if (
        segment is None
        or hashlib.sha256(segment.encode("utf-8")).hexdigest() != _LOCATOR_METHOD_SHA256
    ):
        return False
    # Anchor the actual grep hit inside the known probe string, not an
    # arbitrary line within the method or elsewhere in the installer.
    return any(
        isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)
        and stmt.targets[0].id == "probe"
        and isinstance(stmt.value, ast.Constant)
        and contains(stmt.value)
        for stmt in method.body
    )


def _assert_no_violations(
    matches: list[str], *, manifests_ok: bool, label: str,
    documented_render_refs: bool = False,
) -> None:
    violations = [
        m for m in matches
        if not _allowed(m, manifests_ok=manifests_ok)
        and not (documented_render_refs and _documented_render_ref(m))
    ]
    assert not violations, (
        f"{label} found outside the allowlist ({len(violations)}):\n"
        + "\n".join(violations)
        + "\n\nAllowlisted files:\n"
        + "\n".join(f"  {path} — {reason}" for path, reason in _ALLOWED_FILES.items())
        + "".join(
            f"\n  {path}: `{stmt}` only — {reason}"
            for path, stmts in _ALLOWED_STATEMENTS.items()
            for stmt, reason in stmts.items()
        )
        + f"\n  {_BACKEND_IMPL_PREFIX}* — backend implementations"
        + ("\n  *.yaml/*.yml/*.json — manifests" if manifests_ok else "")
    )


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------


def test_backend_import_pattern_still_observes_known_importers() -> None:
    """Sanity: the backend-import grep must observe the known importer set.

    Guards against regex rot that would make the allowlist pass vacuously.
    """
    matches = _run_grep(_BACKEND_IMPORT, _PY_GLOBS)
    paths = {_rel_path(m) for m in matches}

    assert "astrid/packs/rendering/actions/render/audio_reactive_colour.py" in paths
    assert "astrid/packs/rendering/run.py" in paths
    assert any(p.startswith(_BACKEND_IMPL_PREFIX) for p in paths)


def test_grep_fallback_scans_source_when_ripgrep_is_unavailable(monkeypatch) -> None:
    """The clean-host fallback must not depend on GNU grep's unsupported -P flag."""

    def missing_ripgrep(*args, **kwargs):
        raise FileNotFoundError("rg")

    monkeypatch.setattr(subprocess, "run", missing_ripgrep)
    matches = _run_grep(_BACKEND_IMPORT, _PY_GLOBS)
    paths = {_rel_path(match) for match in matches}

    assert "astrid/packs/rendering/actions/render/audio_reactive_colour.py" in paths
    assert "astrid/packs/rendering/run.py" in paths


def test_no_production_backend_imports_outside_allowlist() -> None:
    """No production module imports ``astrid.packs.rendering.rendering.renderers.*``."""
    matches = _run_grep(_BACKEND_IMPORT, _PY_GLOBS)
    assert matches, "backend-import grep found nothing; pattern may be broken"
    _assert_no_violations(matches, manifests_ok=False, label="backend imports")


def test_no_production_legacy_engine_imports_outside_allowlist() -> None:
    """No production module imports the legacy engine module."""
    matches = _run_grep(_LEGACY_ENGINE_IMPORT, _PY_GLOBS)
    _assert_no_violations(
        matches, manifests_ok=False, label="legacy engine imports"
    )


def test_no_production_render_run_references_outside_allowlist() -> None:
    """The facade runtime module is referenced only by approved contexts.

    Production code must not spawn ``python -m
    astrid.packs.rendering.actions.render.run`` or import the facade
    entrypoint directly: dispatch goes through the executor registry /
    ``RenderService``.
    """
    matches = _run_grep(_RENDER_RUN_REF, _SPAWN_GLOBS)
    assert matches, "render-run grep found nothing; pattern may be broken"
    _assert_no_violations(
        matches, manifests_ok=True, label="render.run references",
        documented_render_refs=True,
    )


@pytest.mark.parametrize("scanner", [pytest.param("rg", marks=pytest.mark.ripgrep), "python"])
@pytest.mark.parametrize(
    "mutation, expected_matches, expected_violations",
    [
        ("none", 2, 0),
        ("refusal-import", 3, 1),
        ("refusal-spawn", 3, 1),
        ("locator-import", 3, 1),
        ("locator-spawn", 3, 1),
        ("changed-refusal", 2, 1),
        ("changed-locator-script", 2, 1),
        ("changed-locator-use", 2, 1),
        ("changed-locator-argv", 2, 1),
    ],
)
def test_documented_render_refs_remain_narrow(
    tmp_path, monkeypatch, scanner, mutation, expected_matches, expected_violations,
) -> None:
    """Exercise the same guard against both scanner paths and real source contexts."""
    sources = {
        rel: (REPO_ROOT / rel).read_text(encoding="utf-8")
        for rel in (_REFUSAL_PATH, _LOCATOR_PATH)
    }
    module = "astrid.packs.rendering.actions.render.run"
    if mutation.endswith(("-import", "-spawn")):
        rel = _REFUSAL_PATH if mutation.startswith("refusal-") else _LOCATOR_PATH
        if mutation.endswith("-import"):
            sources[rel] += f"\nimport {module}\n"
        else:
            sources[rel] += (
                "\nimport subprocess, sys\n"
                f"subprocess.run([sys.executable, '-m', '{module}'], check=True)\n"
            )
    elif mutation == "changed-refusal":
        original = sources[_REFUSAL_PATH]
        sources[_REFUSAL_PATH] = original.replace(
            "guard refuses direct invocation", "guard allows direct invocation", 1,
        )
        assert sources[_REFUSAL_PATH] != original
    elif mutation.startswith("changed-locator-"):
        original = sources[_LOCATOR_PATH]
        if mutation == "changed-locator-script":
            old, new = (
                "importlib.util.find_spec(module).origin",
                "importlib.import_module(module).__file__",
            )
        elif mutation == "changed-locator-use":
            old, new = (
                '        try:\n            value = json.loads(self.run(\n'
                '                [python, "-X", "utf8", "-I", "-B", "-c", probe]',
                '        exec(probe)\n        try:\n            value = json.loads(self.run(\n'
                '                [python, "-X", "utf8", "-I", "-B", "-c", probe]',
            )
        else:
            old, new = '"-I", "-B", "-c", probe', '"-I", "-B", "-m", probe'
        assert original.count(old) == 1
        sources[_LOCATOR_PATH] = original.replace(old, new, 1)

    for rel, source in sources.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")

    monkeypatch.setitem(globals(), "REPO_ROOT", tmp_path)
    monkeypatch.setitem(globals(), "ASTRID_DIR", tmp_path / "astrid")
    if scanner == "python":
        def missing_ripgrep(*args, **kwargs):
            raise FileNotFoundError("rg")

        monkeypatch.setattr(subprocess, "run", missing_ripgrep)
    else:
        assert shutil.which("rg") is not None, "ripgrep is required for the rg controls"
        actual_run = subprocess.run

        def require_ripgrep(argv, **kwargs):
            assert argv[0] == "rg"
            try:
                return actual_run(argv, **kwargs)
            except FileNotFoundError as exc:
                raise AssertionError("actual ripgrep scanner could not execute") from exc

        monkeypatch.setattr(subprocess, "run", require_ripgrep)

    matches = _run_grep(_RENDER_RUN_REF, _SPAWN_GLOBS)
    assert len(matches) == expected_matches
    assert not any(_allowed(m, manifests_ok=True) for m in matches)
    violations = [m for m in matches if not _documented_render_ref(m)]
    assert len(violations) == expected_violations
    if expected_violations:
        with pytest.raises(AssertionError, match="render.run references found outside"):
            test_no_production_render_run_references_outside_allowlist()
    else:
        test_no_production_render_run_references_outside_allowlist()


def test_statement_exemption_permits_only_the_named_import() -> None:
    """A single-statement exemption must not widen to the rest of the file."""
    path = "astrid/core/execution/host_render_support.py"
    base = "astrid.packs.rendering.rendering.renderers"
    full = str(REPO_ROOT / path)
    permitted = f"{full}:143:    from {base}.ffmpeg import element_clips"
    assert _allowed(permitted, manifests_ok=False)
    for other in (
        f"from {base}.ffmpeg import element_clips, other_helper",
        f"from {base}.ffmpeg.support import element_clips",
        f"from {base}.remotion import run",
        f"import {base}.ffmpeg",
    ):
        assert not _allowed(f"{full}:9:    {other}", manifests_ok=False), other
    # The same statement is not exempt in any other file.
    other_file = str(REPO_ROOT / "astrid/core/rendering/other.py")
    assert not _allowed(
        f"{other_file}:1:from {base}.ffmpeg import element_clips", manifests_ok=False
    )
