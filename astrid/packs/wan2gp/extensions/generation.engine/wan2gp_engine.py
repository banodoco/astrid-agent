"""Wan2GP contribution to generation.engine.

Requirements are read straight off the shipped platform recipe: the model rows
come from the recipe's packed model lock, ``base`` is the pinned upstream source
revision, and ``extra`` names the platform recipe a consumer re-resolves. Alignment
builds the same install plan the shared planner does (``engine_runner.plan_install``);
``align`` mode reports that plan's steps, while native execution stays unwired (W3).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from astrid.core.generation import engine_recipe as recipes

MODES = ("align", "check", "trust")

#: The recipe a manifest without an explicit platform re-resolves against.
DEFAULT_PLATFORM = "linux-x86_64-cu130"

#: The shipped upstream source the recipe pins; ``base`` is its immutable revision.
SOURCE = "wan2gp"


class _Wan2GPValidationError(ValueError):
    missing: list[str]


def _key(row: Any) -> str:
    return f"{row.get('subdir') or ''}/{row['name']}".lstrip("/")


def _row(model: Any) -> dict[str, Any]:
    """One packed model-lock row in the portable manifest shape."""
    subdir, _, name = model.destination.rpartition("/")
    return {"name": name, "subdir": subdir, "url": model.url,
            "sha256": model.sha256.removeprefix("sha256:"), "size": model.bytes}


def _present(models_root: Any, row: Any) -> bool:
    if not models_root:
        return False
    path = Path(models_root) / _key(row)
    return path.is_file() and (row.get("size") is None or path.stat().st_size == row["size"])


class Wan2GPEngine:
    name = "wan2gp"

    def requirements(self, entry: Any, inputs: Any) -> dict[str, Any]:
        """The one portable manifest, read from the platform recipe and its model lock."""
        platform = (entry or {}).get("platform") or DEFAULT_PLATFORM
        recipe = recipes.load_recipe(self.name, platform)
        lock = recipes.load_recipe_model_lock(self.name, platform)
        base = next((source.pin.revision for source in recipe.sources if source.name == SOURCE), None)
        extra = {"platform": recipe.platform}
        self.validate_extra(extra)
        return {"engine": self.name, "base": base, "models": [_row(model) for model in lock.models],
                "extra": extra}

    def validate_extra(self, extra: Any) -> None:
        """``extra`` names exactly one platform recipe."""
        if (not isinstance(extra, dict) or set(extra) != {"platform"}
                or not isinstance(extra.get("platform"), str) or not extra["platform"]):
            raise _Wan2GPValidationError("wan2gp extra must name a single platform recipe")

    def align(self, manifest: Any, mode: str, *, workflow: Any = None) -> Any:
        """Align this disk to the manifest through the shared install planner.

        check: report the packed model rows missing under ``models_root``; touch nothing.
        trust: accept the manifest as declared; the result is marked unverified.
        align: build the recipe's install plan with ``engine_runner.plan_install`` and
        report its steps. Native installation and model fetching are W3's; the plan is
        the wiring, not the execution.
        """
        if mode not in MODES:
            raise ValueError(f"align mode must be one of {MODES}, not {mode!r}")
        platform = (manifest.get("extra") or {}).get("platform") or DEFAULT_PLATFORM
        missing = [row for row in manifest.get("models") or () if not _present(manifest.get("models_root"), row)]
        result = {"mode": mode, "platform": platform, "missing": [_key(row) for row in missing],
                  "fetched": [], "verified": mode != "trust"}
        if mode == "trust":
            result["status"] = "unverified"
            return result
        if mode == "check":
            result["status"] = "ready" if not missing else "missing"
            return result
        from astrid.core.generation.engine_runner import plan_install

        plan = plan_install(recipes.load_recipe(self.name, platform), root=manifest["root"],
                            placement=manifest["placement"], models_root=manifest.get("models_root"))
        result.update(status="ready", steps=[step.id for step in plan.steps])
        return result

    def execute(self, job: Any) -> Any:
        """Run a machine job the common runner dispatched here (Plan 12 W3a).

        A thin delegation to the pack's ``run_dispatched_job`` binder, which owns the
        persistent native session and the harvest into ``job["out"]``.
        """
        from astrid.core.generation.local_job import MACHINE_JOB
        if job.get("kind") != MACHINE_JOB:
            raise ValueError("wan2gp executes only a dispatched machine job")
        if job.get("engine") != self.name:
            raise ValueError(f"wan2gp cannot execute a job selected for engine {job.get('engine')!r}")
        from astrid.packs.wan2gp.local_job import run_dispatched_job
        return run_dispatched_job(job)


ENGINE = Wan2GPEngine()
