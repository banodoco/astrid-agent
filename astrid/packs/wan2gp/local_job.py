"""Wan2GP's half of a machine job the common runner dispatched to ``Wan2GPEngine.execute``.

The common runner (``astrid.core.generation.local_job``) has already verified the job
file, its admission and the selected engine; this binder owns one persistent Wan2GP
session across tasks.  It compiles the portable settings, injects the pinned model
*content* digest that residency admission requires, drives ``PersistentWan2GPSession``
over a fresh native spool, and harvests the exact native bytes into the job's attempt
spool through ``driver.materialize_host_result`` (Plan 12 W3a).

The native ``shared.api.init() -> WanGPSession.submit_task()`` seam is host-owned and
only present in the pinned upstream checkout.  When no checkout is resolved the binder
refuses before admission instead of guessing an implementation.  Real native inference
is not provable on CPU workers and stays in the card's ``claims left:``.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

from astrid.core.generation import engine_recipe as recipes

from .src.driver import (
    compile_host_settings,
    materialize_host_result,
    resolve_wan2gp_root,
    snapshot_native_outputs,
)
from .src.persistent import PersistentWan2GPSession

#: The platform recipe a manifest without an explicit platform re-resolves against.
DEFAULT_PLATFORM = "linux-x86_64-cu130"


class Wan2GPJobError(RuntimeError):
    """A Wan2GP machine job cannot be bound to a native session on this machine."""


def _model_row(model: Any) -> dict[str, Any]:
    """One packed model-lock row in the portable manifest shape."""
    subdir, _, name = str(model.destination).rpartition("/")
    return {"name": name, "subdir": subdir,
            "sha256": str(model.sha256).removeprefix("sha256:")}


def model_artifact_digest(platform: str = DEFAULT_PLATFORM) -> str:
    """The content digest residency admission needs, read from the engine's own model lock.

    Residency may not reuse a session whose model bytes are identified by name alone
    (``src.persistent._require_residency_attestation``).  The lock is the engine's own
    declaration of the resident artifact set, so the digest is deterministic over it.
    """
    lock = recipes.load_recipe_model_lock("wan2gp", platform)
    rows = sorted((_model_row(model) for model in lock.models), key=lambda row: (row["subdir"], row["name"]))
    canonical = json.dumps(rows, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def residency_settings(inputs: Mapping[str, Any]) -> dict[str, Any]:
    """The compiled host settings with the residency model-content digest completed.

    Residency admission refuses a session whose model bytes are named alone, so both the
    host route and the local binder complete the compiled request with the engine's own
    content digest before admission (Plan 12 W3a).
    """
    settings = compile_host_settings(inputs)
    settings.setdefault(
        "model_artifact_digest",
        inputs.get("model_artifact_digest")
        or model_artifact_digest(inputs.get("platform") or DEFAULT_PLATFORM),
    )
    return settings


def _load_native_api(root: Path) -> Any:
    module_path = root / "shared" / "api.py"
    spec = importlib.util.spec_from_file_location("wan2gp_shared_api", module_path)
    if spec is None or spec.loader is None:
        raise Wan2GPJobError(f"native Wan2GP api module is not importable at {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def native_session_factory(inputs: Mapping[str, Any], *, output_dir: str | Path) -> Callable[[str], Any]:
    """Bind the pinned upstream session: ``shared.api.init`` -> ``WanGPSession``.

    The returned object is handed to ``PersistentWan2GPSession`` unchanged; a session
    that does not expose the explicit persistence protocol is refused there rather than
    guessed at here.
    """
    root = resolve_wan2gp_root(inputs.get("wan2gp_path"))
    if root is None:
        raise Wan2GPJobError(
            "no native Wan2GP checkout with shared/api.py was resolved; "
            "set inputs.wan2gp_path to the pinned source root"
        )
    api = _load_native_api(root)

    def factory(key: str) -> Any:
        del key
        return api.init(str(root), output_dir=str(output_dir))

    return factory


def run_dispatched_job(
    job: Mapping[str, Any],
    *,
    session_factory: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Run one Wan2GP machine job and harvest its exact bytes into ``job["out"]``.

    ``session_factory`` is the one native seam; tests supply a fake, production resolves
    the pinned checkout.  ``job["out"]`` is the empty harvest root the runtime owns; the
    native session gets its own spool beside it.
    """
    inputs = dict(job["inputs"])
    out = Path(job["out"])
    settings = residency_settings(inputs)
    out.parent.mkdir(parents=True, exist_ok=True)
    spool = Path(tempfile.mkdtemp(prefix=f"{out.name}.native-", dir=str(out.parent)))
    try:
        factory = session_factory
        if factory is None:
            factory = native_session_factory(inputs, output_dir=spool)
        owner = PersistentWan2GPSession(factory)
        try:
            result = owner.run(settings, attempt_root=spool)
        finally:
            owner.close()
        if result.status != "succeeded":
            raise Wan2GPJobError(
                "native Wan2GP job did not produce a result: "
                + "; ".join(result.errors or ("no terminal evidence",))
            )
        generated = list(result.generated_files)
        evidence = {
            "result": {"success": True, "generated_files": generated, "errors": []},
            "terminal": True,
            "native_job_id": f"wan2gp:{result.resident_key[:16]}:{result.generation}",
            "source_root": str(spool),
            "output_snapshots": snapshot_native_outputs(generated, spool),
            "events": [],
        }
        return materialize_host_result(evidence, attempt_root=out, inputs=inputs)
    finally:
        shutil.rmtree(spool, ignore_errors=True)
