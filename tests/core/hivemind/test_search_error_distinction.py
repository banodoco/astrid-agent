"""Hivemind search must distinguish infrastructure failure from zero hits.

A search that cannot reach the corpus (missing relation/function, backend
statement timeout, gateway timeout, read timeout) is NOT the same answer as a
search that reached the corpus and legitimately matched nothing.  Before this
test file existed, ``_or_robust`` swallowed a repeated statement timeout and
returned ``[]`` with no recorded error, so a caller saw a clean, successful,
empty result set for an outage.

Pinned contract (JSON emitted on stdout / ``--out``):

  * ``status == "ok"``      — every scope answered; ``errors == []``.
  * ``status == "partial"`` — at least one scope answered and was preserved in
    ``results`` while another named its failure in ``errors``.
  * ``status == "error"``   — no scope produced rows; exit code 2 and no
    ``results`` key, so an outage can never masquerade as an empty page.

``errors`` is a list of ``{"scope", "kind", "detail"}`` with ``kind`` one of
``"surface_missing"``, ``"timeout"`` or ``"error"`` — the taxonomy settled on
``banodoco/hivemind#3`` (amendment ``P2``).
"""

from __future__ import annotations

import email.message
import io
import json
import urllib.error
from pathlib import Path

import pytest

from astrid.core.hivemind.executors.search import run as search_run

ENDPOINT = "https://hivemind.test/rest/v1"
ANON_KEY = "test-anon-key"


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _http_error(code: int, reason: str, body: dict[str, object] | str) -> urllib.error.HTTPError:
    """Build an ``HTTPError`` carrying a PostgREST-style JSON body."""
    payload = body if isinstance(body, str) else json.dumps(body)
    return urllib.error.HTTPError(
        url=f"{ENDPOINT}/message_feed",
        code=code,
        msg=reason,
        hdrs=email.message.Message(),
        fp=io.BytesIO(payload.encode("utf-8")),
    )


def _surface_missing_error() -> urllib.error.HTTPError:
    """PostgREST surfaces undefined_table as HTTP 404 with SQLSTATE 42P01."""
    return _http_error(
        404,
        "Not Found",
        {
            "code": "42P01",
            "details": None,
            "hint": None,
            "message": 'relation "public.message_feed" does not exist',
        },
    )


def _statement_timeout_error() -> urllib.error.HTTPError:
    """PostgREST surfaces the 3s backend budget as HTTP 500 + SQLSTATE 57014."""
    return _http_error(
        500,
        "Internal Server Error",
        {
            "code": "57014",
            "details": None,
            "hint": None,
            "message": "canceling statement due to statement timeout",
        },
    )


def _gateway_timeout_error() -> urllib.error.HTTPError:
    return _http_error(504, "Gateway Timeout", "<html>gateway timeout</html>")


def _resource_row(row_id: str = "res-1") -> dict[str, object]:
    """An accepted current resource head, as ``_is_current_resource_head`` requires."""
    return {
        "id": row_id,
        "title": "wan animate workflow",
        "created_at": "2026-01-02T03:04:05Z",
        "current_revision_id": row_id,
        "resource_revisions": {"id": row_id, "state": "accepted"},
    }


def _message_row(row_id: str = "msg-1") -> dict[str, object]:
    """A minimal ``message_feed`` row."""
    return {
        "message_id": row_id,
        "content": "wan animate workflow",
        "created_at": "2026-01-02T03:04:05Z",
        "author_name": "tester",
        "channel_name": "wan_chatter",
    }


@pytest.fixture(autouse=True)
def _offline_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point resolution at a dummy endpoint; every transport call is patched."""
    monkeypatch.setenv("HIVEMIND_API_URL", ENDPOINT)
    monkeypatch.setenv("HIVEMIND_ANON_KEY", ANON_KEY)


def _install_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler: object,
) -> list[str]:
    """Patch ``postgrest_get`` with *handler*, returning the queried table names."""
    tables: list[str] = []

    def fake_get(table: str, **kwargs: object) -> object:
        tables.append(table)
        return handler(table)  # type: ignore[operator]

    monkeypatch.setattr(search_run, "postgrest_get", fake_get)
    return tables


def _run_search(tmp_path: Path, *extra: str) -> tuple[int, dict[str, object]]:
    out = tmp_path / "search.json"
    code = search_run.main(["--query", "wan animate", "--out", str(out), *extra])
    return code, json.loads(out.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Failure classification (unit)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (_surface_missing_error(), "surface_missing"),
        (_http_error(404, "Not Found", {"code": "PGRST205", "message": "Could not find the table"}), "surface_missing"),
        (_http_error(404, "Not Found", {"code": "PGRST202", "message": "Could not find the function"}), "surface_missing"),
        (_http_error(500, "Internal Server Error", {"code": "42883", "message": 'function "public.nope" does not exist'}), "surface_missing"),
        (_http_error(400, "Bad Request", {"code": "42703", "message": 'column "body" does not exist'}), "surface_missing"),
        (_http_error(404, "Not Found", {"code": "3F000", "message": 'schema "public" does not exist'}), "surface_missing"),
        (_statement_timeout_error(), "timeout"),
        (_gateway_timeout_error(), "timeout"),
        (TimeoutError("read timed out"), "timeout"),
        (urllib.error.URLError(TimeoutError("read timed out")), "timeout"),
        (_http_error(400, "Bad Request", {"code": "PGRST100", "message": "unexpected"}), None),
        (_http_error(500, "Internal Server Error", {"code": "XX000", "message": "internal error"}), None),
    ],
)
def test_classify_failure_names_the_wire_kind(exc: BaseException, expected: str | None) -> None:
    assert search_run._classify_failure(exc) == expected


def test_classification_is_distinct_across_kinds() -> None:
    """Missing schema and timeout must never share a category."""
    assert search_run._classify_failure(_surface_missing_error()) != search_run._classify_failure(
        _statement_timeout_error()
    )


# Missing surface (42P01 / PGRST205 / PGRST202) — never a silent empty page
# ---------------------------------------------------------------------------


def test_surface_missing_surfaces_distinct_error_not_silent_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_transport(monkeypatch, lambda _table: _raise(_surface_missing_error()))

    code, payload = _run_search(tmp_path, "--kinds", "message")

    assert code == 2
    assert payload["status"] == "error"
    assert "results" not in payload
    assert payload["errors"][0]["scope"] == "message_feed"
    assert payload["errors"][0]["kind"] == "surface_missing"
    assert "42P01" in str(payload["error"])


def test_surface_missing_writes_no_empty_results_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A schema outage must not be reported as ``results: []`` with exit 0."""
    _install_transport(monkeypatch, lambda _table: _raise(_surface_missing_error()))

    code, payload = _run_search(tmp_path, "--kinds", "message")

    assert not (code == 0 and payload.get("results") == [])


# ---------------------------------------------------------------------------
# Timeouts — 57014, HTTP 504, TimeoutError, URLError(TimeoutError)
# ---------------------------------------------------------------------------


def test_repeated_statement_timeouts_never_collapse_to_silent_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both the bounded ordered attempt and its retry time out; both are named."""
    tables = _install_transport(monkeypatch, lambda _table: _raise(_statement_timeout_error()))

    rows, failures = search_run._run_scope(
        "message_feed",
        ["wan", "animate"],
        sources=None,
        since=None,
        limit=5,
        endpoint=ENDPOINT,
        anon_key=ANON_KEY,
    )

    assert rows == []
    assert tables == ["message_feed", "message_feed"], "the bounded unordered retry still runs"
    assert len(failures) == 1
    assert failures[0]["kind"] == "timeout"
    assert failures[0]["scope"] == "message_feed"
    assert "57014" in failures[0]["detail"]


def test_statement_timeout_reported_as_error_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_transport(monkeypatch, lambda _table: _raise(_statement_timeout_error()))

    code, payload = _run_search(tmp_path, "--kinds", "message")

    assert code == 2
    assert payload["status"] == "error"
    assert payload["errors"][0]["kind"] == "timeout"
    assert "57014" in str(payload["error"])
    assert "results" not in payload


def test_read_timeout_exception_reported_as_error_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_transport(monkeypatch, lambda _table: _raise(TimeoutError("read timed out")))

    code, payload = _run_search(tmp_path, "--kinds", "message")

    assert code == 2
    assert payload["status"] == "error"
    assert payload["errors"][0]["kind"] == "timeout"


def test_urlerror_wrapping_timeout_reported_as_error_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_transport(monkeypatch, lambda _table: _raise(urllib.error.URLError(TimeoutError("timed out"))))

    code, payload = _run_search(tmp_path, "--kinds", "message")

    assert code == 2
    assert payload["status"] == "error"
    assert payload["errors"][0]["kind"] == "timeout"


def test_gateway_timeout_reported_as_error_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_transport(monkeypatch, lambda _table: _raise(_gateway_timeout_error()))

    code, payload = _run_search(tmp_path, "--kinds", "message")

    assert code == 2
    assert payload["status"] == "error"
    assert payload["errors"][0]["kind"] == "timeout"
    assert "504" in str(payload["error"])


# ---------------------------------------------------------------------------
# Partial results — a timed-out scope must not erase a healthy scope
# ---------------------------------------------------------------------------


def test_partial_timeout_preserves_successful_scope_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def handler(table: str) -> object:
        if table == "resources":
            return [_resource_row()]
        return _raise(_statement_timeout_error())

    _install_transport(monkeypatch, handler)

    code, payload = _run_search(tmp_path, "--kinds", "message,workflow")

    assert code == 0, "partial results are still a usable answer"
    assert payload["status"] == "partial"
    assert [hit["item_id"] for hit in payload["results"]] == ["res-1"]  # type: ignore[index]
    assert payload["errors"][0]["scope"] == "message_feed"
    assert payload["errors"][0]["kind"] == "timeout"
    assert any("message_feed" in warning for warning in payload["warnings"])  # type: ignore[union-attr]


def test_partial_surface_missing_preserves_successful_scope_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def handler(table: str) -> object:
        if table == "resources":
            return [_resource_row()]
        return _raise(_surface_missing_error())

    _install_transport(monkeypatch, handler)

    code, payload = _run_search(tmp_path, "--kinds", "message,workflow")

    assert code == 0
    assert payload["status"] == "partial"
    assert len(payload["results"]) == 1  # type: ignore[arg-type]
    assert payload["errors"][0]["kind"] == "surface_missing"


# ---------------------------------------------------------------------------
# Genuine zero hits — a clean, successful, empty answer
# ---------------------------------------------------------------------------


def test_genuine_zero_hits_is_a_clean_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tables = _install_transport(monkeypatch, lambda _table: [])

    code, payload = _run_search(tmp_path)

    assert tables, "the transport really was exercised"
    assert code == 0
    assert payload["status"] == "ok"
    assert payload["results"] == []
    assert payload["count"] == 0
    assert payload["errors"] == []
    assert "warnings" not in payload


def test_zero_hits_and_timeout_are_never_the_same_payload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_transport(monkeypatch, lambda _table: [])
    empty_code, empty_payload = _run_search(tmp_path, "--kinds", "message")

    _install_transport(monkeypatch, lambda _table: _raise(_statement_timeout_error()))
    timeout_code, timeout_payload = _run_search(tmp_path, "--kinds", "message")

    assert (empty_code, empty_payload["status"]) == (0, "ok")
    assert (timeout_code, timeout_payload["status"]) == (2, "error")
    assert empty_payload != timeout_payload


# ---------------------------------------------------------------------------
# Transient degradation — one bounded retry that succeeds is NOT a failure
# ---------------------------------------------------------------------------


def test_ordered_or_timeout_that_degrades_to_unordered_or_is_not_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The bounded ordered attempt timing out is a recovered degradation."""
    calls: list[int] = []

    def handler(_table: str) -> object:
        calls.append(len(calls))
        if len(calls) == 1:
            return _raise(_statement_timeout_error())
        return [_message_row()]

    _install_transport(monkeypatch, handler)

    code, payload = _run_search(tmp_path, "--kinds", "message")

    assert len(calls) == 2, "the unordered retry answered"
    assert code == 0
    assert payload["status"] == "ok"
    assert payload["errors"] == []
    assert [hit["item_id"] for hit in payload["results"]] == ["msg-1"]  # type: ignore[index]


def _raise(exc: BaseException) -> object:
    raise exc
