"""Managed pack-management helper entry beside the installer update job.

The selected installation's Python imports this module and calls ``main``: the
Runtime door writes the fixed pack-management v1 payload to stdin and reads the
JSON reply from stdout, exactly as it drives ``astrid.installer.update_job``.
The door requires the ``packs:manage`` change permission before it dispatches
and answers cancellation locally, so this entry only serves ``view``, ``choices``,
``preview`` and ``commit``.

Support is omitted when this file is absent: the Runtime then reports pack
management as unavailable rather than falling back. A refusal prints
``{"reason": ..., "message": ...}`` and exits non-zero, which the door projects
as its refusal reason.

This module writes no transaction or release-manifest file of its own; the
commit goes through the existing group transaction.
"""

from __future__ import annotations

import json
import sys


def _refuse(reason: str, message: str) -> None:
    sys.stdout.write(json.dumps({"reason": reason, "message": message}, sort_keys=True))
    raise SystemExit(1)


def main() -> None:
    from astrid.core.pack.install import PackInstallError
    from astrid.core.pack.pack_management import handle

    try:
        request = json.loads(sys.stdin.read())
    except (TypeError, ValueError):
        _refuse("invalid_request", "Pack management needs a JSON request on stdin.")
        return
    try:
        reply = handle(request)
    except PackInstallError as exc:
        _refuse(exc.code, str(exc))
        return
    except (OSError, ValueError, RuntimeError) as exc:
        _refuse("refused", " ".join(str(exc).split()) or "Pack management was refused.")
        return
    sys.stdout.write(json.dumps(reply, sort_keys=True))


if __name__ == "__main__":
    main()
