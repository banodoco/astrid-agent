"""Test-only second generation.engine (Plan 12 E1). It imports nothing from ComfyUI or VibeComfy.

execute() writes one deterministic file under the job's out directory and counts its calls.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

CALLS: list[dict[str, Any]] = []


class StubEngine:
    name = "stub"

    def requirements(self, entry: Any, inputs: Any) -> dict[str, Any]:
        return {"engine": self.name, "base": None, "models": [], "extra": {}}

    def align(self, manifest: Any, mode: str) -> Any:
        return {"mode": mode, "missing": [], "fetched": [], "verified": mode != "trust", "status": "ready"}

    def execute(self, job: Any) -> Any:
        out = Path(job["out"])
        out.mkdir(parents=True, exist_ok=True)
        CALLS.append({"entry": job.get("entry"), "task": job.get("task_identity"),
                      "attempt": job.get("attempt_identity")})
        body = json.dumps({"engine": self.name, "inputs": job.get("inputs") or {},
                           "task": job.get("task_identity")}, sort_keys=True).encode()
        (out / "stub.json").write_bytes(body)
        return {"engine": self.name, "outputs": ["stub.json"],
                "sha256": hashlib.sha256(body).hexdigest()}


ENGINE = StubEngine()
