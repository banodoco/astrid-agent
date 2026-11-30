"""Opt-in temporary JSONL timing trace used by the I17b render sweep."""
from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


def enabled() -> bool:
    return bool(os.environ.get("ASTRID_TRACE_FILE"))


def event(stage: str, event_name: str, **detail: Any) -> None:
    target = os.environ.get("ASTRID_TRACE_FILE")
    if not target:
        return
    row = {"t": time.time(), "pid": os.getpid(), "stage": stage,
           "event": event_name, "detail": detail}
    try:
        with Path(target).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, separators=(",", ":"), default=str) + "\n")
    except OSError:
        pass


@contextmanager
def span(stage: str, **detail: Any) -> Iterator[None]:
    event(stage, "start", **detail)
    try:
        yield
    finally:
        event(stage, "end", **detail)
