"""Log lines of the running server: JSON, fixed fields, the request id."""

import json
import logging
import os
import re
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.database import script_head
from primer_report import FAILED_EVENT, JsonFormatter
from tests.conftest import BACKEND, RELEASE, settings_env
from tests.failing import FAILING_FACTORY, FAILING_MESSAGE, FAILING_PATH
from tests.served import KEYS_FILE_VARIABLE, SERVED_FACTORY

# Protocol 9.4, written out here and not imported from primer_report.
FIELDS = ["ts", "level", "service", "release", "request_id", "event", "msg"]
CTX = "ctx"

LEVELS = {"debug", "info", "warning", "error", "critical"}
GENERATED_ID = re.compile(r"^[0-9a-f]{32}$")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


def _serve_and_log(
    database_url: str,
    requests: list[dict[str, str]],
    keys_file: Path,
    factory: str = SERVED_FACTORY,
    path: str = "/health",
) -> tuple[list[str], str, list[str]]:
    """Run the image's server command, send ``requests`` to ``path``, stop it.

    ``factory`` is what ``uvicorn --factory`` builds: the image's on the
    test's ``keys_file`` (``tests.served``), unless a test needs a route the
    product does not have. Changed by DM-174: ``create_app()`` reads the
    consumer keys at start, from a path a test cannot write.

    Returns stdout lines, stderr and the response request ids. Output is read
    only after the process exits, so buffering cannot reorder or lose it; the
    child gets no PYTHONUNBUFFERED, as on the runner.
    """
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}
    # Changed by DM-176: the whole environment of the app, the entry
    # signing secret and meet's host with the build's two.
    env.update(settings_env(), DATABASE_URL=database_url)
    env[KEYS_FILE_VARIABLE] = str(keys_file)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "--factory",
            factory,
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-config",
            "logging.json",
        ],
        cwd=BACKEND,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    ids: list[str] = []
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                httpx.get(f"http://127.0.0.1:{port}/ready", timeout=1)
                break
            except httpx.TransportError:
                if time.monotonic() > deadline or proc.poll() is not None:
                    raise
                time.sleep(0.1)
        for headers in requests:
            response = httpx.get(
                f"http://127.0.0.1:{port}{path}", headers=headers, timeout=10
            )
            ids.append(response.headers["x-request-id"])
    finally:
        proc.terminate()
        out, err = proc.communicate(timeout=20)
    return out.splitlines(), err, ids


def test_probe_DM_26_logs_are_json_with_fixed_fields(
    unreachable_url: str, keys_file: Path
) -> None:
    """Every line: the seven fields of protocol 9.4 and, given, ``ctx`` last.

    Changed by DM-66 (protocol 9.1/9.4 v1.7: the optional ``details``,
    ``ctx``; 9.5: a revision that is not read is ``db: error``): a line may
    carry ``ctx``, checked apart from the seven -- an object; ``app.started``
    carries the edition and the migrations' head.

    Changed by DM-70 (by the dispatcher's word, before the change): the stack
    is named by its repository; the blank is ``name: primer-blank`` (contract
    3 rule 32, DM-70).

    Changed by DM-173: the service is ``meet`` and its one edition
    ``standard`` is fixed in the code -- names only.

    Changed by DM-174: ``app.started`` carries the number of consumers of
    the keys file too -- the number, never an id or a key.
    """
    sent = [
        {},
        {"X-Request-ID": "probe-26.a_b"},
        {"X-Request-ID": ""},
        {"X-Request-ID": "has space"},
        {"X-Request-ID": "x" * 129},
    ]
    lines, err, ids = _serve_and_log(unreachable_url, sent, keys_file)

    assert err == ""
    assert lines
    records = [json.loads(line) for line in lines]
    for record in records:
        if CTX in record:
            assert list(record) == [*FIELDS, CTX]
            assert isinstance(record[CTX], dict)
        else:
            assert list(record) == FIELDS
        assert record["level"] in LEVELS
        assert record["service"] == "meet"
        assert record["release"] == RELEASE
        assert isinstance(record["event"], str)
        assert record["event"]
        assert isinstance(record["msg"], str)
        datetime.fromisoformat(record["ts"])

    started = [r for r in records if r["event"] == "app.started"]
    assert len(started) == 1
    assert started[0]["request_id"] is None
    assert started[0][CTX] == {
        "edition": "standard",
        "script_head": script_head(),
        "consumers": 1,
    }

    access = [
        r for r in records if r["event"] == "uvicorn.access" and "/health" in r["msg"]
    ]
    assert [r["request_id"] for r in access] == ids
    assert ids[1] == "probe-26.a_b"
    for generated in (ids[0], ids[2], ids[3], ids[4]):
        assert GENERATED_ID.fullmatch(generated)
    assert len(set(ids)) == len(ids)


def test_a_traceback_stays_inside_one_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRIMER_RELEASE", RELEASE)
    formatter = JsonFormatter(service="meet")
    try:
        raise ValueError("boom")
    except ValueError:
        record = logging.getLogger("t").makeRecord(
            "t", logging.ERROR, __file__, 1, "failed", (), sys.exc_info()
        )
    line = formatter.format(record)
    assert "\n" not in line
    parsed = json.loads(line)
    assert list(parsed) == FIELDS
    assert "ValueError: boom" in parsed["msg"]
    assert parsed["event"] == "t"


def test_the_formatter_refuses_to_start_without_a_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PRIMER_RELEASE", raising=False)
    with pytest.raises(RuntimeError, match="PRIMER_RELEASE"):
        JsonFormatter(service="meet")


def test_of_two_request_id_headers_the_last_one_is_taken(
    client_db_down: TestClient,
) -> None:
    """Twin REPEAT: two headers in one request -- the last one, judged alone."""
    response = client_db_down.get(
        "/health", headers=[("X-Request-ID", "first-id"), ("X-Request-ID", "last-id")]
    )
    assert response.headers.get_list("x-request-id") == ["last-id"]

    response = client_db_down.get(
        "/health", headers=[("X-Request-ID", "first-id"), ("X-Request-ID", "bad id")]
    )
    (taken,) = response.headers.get_list("x-request-id")
    assert GENERATED_ID.fullmatch(taken)


def _line_with(monkeypatch: pytest.MonkeyPatch, **extra: object) -> dict[str, object]:
    monkeypatch.setenv("PRIMER_RELEASE", RELEASE)
    record = logging.getLogger("t").makeRecord(
        "t", logging.INFO, __file__, 1, "done", (), None, extra=extra
    )
    line = JsonFormatter(service="meet").format(record)
    parsed: dict[str, object] = json.loads(line)
    return parsed


def test_a_ctx_object_is_written_last(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = {"job": "7", "sqlstate": "40001", "nested": {"n": [1, 2]}}
    parsed = _line_with(monkeypatch, event="job.failed", ctx=ctx)
    assert list(parsed) == [*FIELDS, CTX]
    assert parsed[CTX] == ctx
    assert parsed["event"] == "job.failed"


def test_no_ctx_leaves_the_seven_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    assert list(_line_with(monkeypatch, event="x")) == FIELDS


@pytest.mark.parametrize(
    "ctx",
    ["job 7", ["job", 7], 7, None, {"when": datetime(2026, 11, 5)}],
    ids=["text", "list", "number", "null", "not-json-inside"],
)
def test_a_ctx_that_is_not_a_json_object_is_left_out(
    ctx: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The line is still written, with its seven fields and no ``ctx``."""
    parsed = _line_with(monkeypatch, event="x", ctx=ctx)
    assert list(parsed) == FIELDS
    assert parsed["msg"] == "done"


def test_an_empty_ctx_is_written_as_given(monkeypatch: pytest.MonkeyPatch) -> None:
    """Twin EMPTY: ``{}`` is an object -- written, not dropped."""
    parsed = _line_with(monkeypatch, ctx={})
    assert list(parsed) == [*FIELDS, CTX]
    assert parsed[CTX] == {}


def test_a_ctx_over_8_kb_is_written_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stack does not cut: over 8 KB the deploy machine does (9.4)."""
    ctx = {"tail": "x" * 9 * 1024}
    assert _line_with(monkeypatch, ctx=ctx)[CTX] == ctx


def test_probe_DM_74_500_carries_request_id_and_its_failure_line(
    unreachable_url: str, keys_file: Path
) -> None:
    """A request the application fails: its ``500`` carries ``X-Request-ID``,
    and the line of the failure carries the request's id (protocol 9.4, 9.6).

    The server is the image's command over the product's own factory, with one
    route that raises (``tests/failing.py``). Each request gives exactly one
    ``request.failed`` line at level error, with its id and the traceback; no
    line of the failure is written outside the request (``request_id: null``
    at level error). Twins: a well-formed id is kept, a malformed one and none
    get fresh ids; two failing requests get two lines.
    """
    sent = [
        {"X-Request-ID": "probe-74.a_b"},
        {"X-Request-ID": "has space"},
        {},
    ]
    lines, err, ids = _serve_and_log(
        unreachable_url, sent, keys_file, factory=FAILING_FACTORY, path=FAILING_PATH
    )

    assert err == ""
    records = [json.loads(line) for line in lines]
    failed = [r for r in records if r["event"] == FAILED_EVENT]
    assert [r["request_id"] for r in failed] == ids
    assert ids[0] == "probe-74.a_b"
    for generated in ids[1:]:
        assert GENERATED_ID.fullmatch(generated)
    assert len(set(ids)) == len(ids)
    for record in failed:
        assert record["level"] == "error"
        assert FAILING_PATH in record["msg"]
        assert f"RuntimeError: {FAILING_MESSAGE}" in record["msg"]
    # Changed by DM-215: the closing of terms writes its own error lines on a
    # database out of reach -- outside any request, ``request_id`` null. The
    # request's error lines are its failure lines only.
    errors = [
        r
        for r in records
        if r["level"] in ("error", "critical") and r["request_id"] is not None
    ]
    assert errors == failed
    assert [r for r in records if r["event"] == "term.pass_failed"]
    access = [r for r in records if r["event"] == "uvicorn.access"]
    assert [r["request_id"] for r in access if FAILING_PATH in r["msg"]] == ids
    assert all(" 500" in r["msg"] for r in access if FAILING_PATH in r["msg"])
