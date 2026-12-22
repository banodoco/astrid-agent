"""Attempt-scratch reclaim for the generic pack host.

Extracted from ``generic_host.py`` under the host decomposition
(https://github.com/banodoco/astrid-dev/issues/2324) so the host keeps its size
ratchet while a settled attempt's scratch is still reclaimed.

GenericPackHost reconciles a lost terminal publication out of band. Once Runtime
itself records the attempt's terminal verdict the host-owned spool is no longer
needed as recovery evidence, so the host may reclaim it. Only host-owned scratch
is eligible: a caller-owned ``attempt_root`` and a caller's ``keep_attempt``
request keep every byte, as does any attempt whose terminal publication is still
unresolved. A root that cannot be removed keeps its latched doubt and is left for
the next admission, which measures the real bytes.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

from astrid.core._shared.result_manifest import write_json_atomic


class AttemptReclaimMixin:
    """The attempt-scratch reclaim step, mixed into the execution host."""

    if TYPE_CHECKING:
        # The execution host this mixin composes with (``GenericPackHost``)
        # owns these; declared here so the mixin's own methods type-check.
        attempt_root: Path | None

        def _write_task_result(
            self, terminal: dict[str, Any], *, _minimal: bool = False
        ) -> None: ...
        def _cleanup_ephemeral_attempt_or_latch(self, root: Path) -> None: ...

    def _reclaim_settled_attempt_scratch(self, terminal: Mapping[str, Any]) -> bool:
        """Reclaim one attempt root whose terminal verdict Runtime already holds.

        Only scratch this host owns is eligible. A caller-owned ``attempt_root``
        and a caller's ``keep_attempt`` request keep every byte, as does any
        attempt whose terminal publication is still unresolved: that spool is the
        recovery evidence for the outstanding custody. A root that cannot be
        removed keeps its latched doubt and is left for the next admission, which
        measures the real bytes.
        """
        root = terminal.get("root")
        if (root is None or self.attempt_root is not None
                or terminal.get("keep_attempt")
                or not terminal.get("recorded")
                or terminal.get("evidence_pending") or terminal.get("publication_pending")):
            return False
        root = Path(root)
        try:
            self._cleanup_ephemeral_attempt_or_latch(root)
        except Exception:  # noqa: BLE001 - the latch and its receipt carry the doubt
            return False
        self._last_cleanup_receipt = {
            "path": str(root),
            "intended_disposition": "deleted",
            "status": "deleted",
            "observed_absent": True,
        }
        return True

    def _finish_reconciled_publication(
        self, terminal: dict[str, Any], *, task_id: str, completion_lock: Any, runtime_verdict: bool
    ) -> None:
        """Write the reconciled receipt, then reclaim scratch once Runtime holds the verdict."""
        print(f"generic host: terminal publication recorded for {task_id}", file=sys.stderr, flush=True)
        terminal.pop("evidence_pending", None)
        terminal.pop("publication_pending", None)
        if terminal.get("status") == "succeeded":
            for key in ("error", "forced", "minimal", "receipt_final"):
                terminal.pop(key, None)
        terminal["write_attempted"] = False
        self._write_task_result(terminal)
        if terminal.get("reconciliation_warning") and terminal.get("receipt_final"):
            # The forced receipt is final; add only the reconciliation outcome,
            # atomically, without reopening artifact harvesting or other writers.
            with completion_lock:
                receipt_path = terminal["root"] / "result.json"
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                warnings = receipt.setdefault("warnings", [])
                if terminal["reconciliation_warning"] not in warnings:
                    warnings.append(terminal["reconciliation_warning"])
                write_json_atomic(receipt_path, receipt)
        if runtime_verdict:
            # Runtime holds the terminal verdict, so this attempt's scratch is
            # reclaimable now; a caller-owned root or an unresolved verdict keeps
            # every byte (see the reclaim helper's contract above).
            self._reclaim_settled_attempt_scratch(terminal)
