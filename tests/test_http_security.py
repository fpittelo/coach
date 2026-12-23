"""Focused HTTP transport security regressions for #136 (AC4-AC6).

Covers the custom bearer middleware on both HTTP transports, stateful
streamable-HTTP session lifecycle limits, protocol-level tools/list and
tools/call (including malformed input and generated output schemas), and the
SDK's 4 MiB request-body limit on both transports.

Note: for SSE the SDK body limit wraps ONLY the POSTed ``/messages/`` handler;
the long-lived ``GET /sse`` stream carries no request body and is outside that
middleware (documented in ``docs/architecture/arc42/03-cross-cutting-and-security.md``).
"""

from __future__ import annotations

import inspect
import json
import logging
import time
from collections.abc import MutableMapping
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest
from mcp.server.streamable_http_manager import (
    DEFAULT_MAX_SESSIONS,
    DEFAULT_SESSION_IDLE_TIMEOUT,
)
from mcp.server.transport_security import (
    DEFAULT_MAX_REQUEST_BODY_SIZE,
    RequestBodyLimitMiddleware,
)
from starlette.testclient import TestClient

from coach_mcp.client import IntervalsClient
from coach_mcp.config import settings
from coach_mcp.server import _build_http_app, mcp

TOKEN = "unit-test-http-security-token"
WRONG_TOKEN = "wrong-unit-test-http-security-token"
SSE_BODY_LIMIT = DEFAULT_MAX_REQUEST_BODY_SIZE
STREAMABLE_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "coach-regression-probe", "version": "0"},
    },
}


@pytest.fixture
def _auth_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "coach_mcp_auth_token", TOKEN)


def _jsonrpc_payload(response: Any) -> dict[str, Any]:
    """Return the JSON-RPC payload from a streamable-HTTP SSE response."""
    data_lines = [
        line[len("data:") :].strip()
        for line in response.text.splitlines()
        if line.startswith("data:")
    ]
    assert data_lines, f"no SSE data line in {response.text!r}"
    payload: dict[str, Any] = json.loads(data_lines[-1])
    return payload


def _result(response: Any) -> dict[str, Any]:
    payload = _jsonrpc_payload(response)
    assert "result" in payload, payload
    result: dict[str, Any] = payload["result"]
    return result


def _open_session(http: TestClient) -> str:
    response = http.post(
        "/mcp",
        json=INITIALIZE,
        headers={**STREAMABLE_HEADERS, "Authorization": f"Bearer {TOKEN}"},
    )
    assert response.status_code == 200
    session_id = response.headers.get("mcp-session-id")
    assert session_id
    return session_id


def _post_jsonrpc(http: TestClient, session_id: str, payload: dict[str, Any]) -> Any:
    return http.post(
        "/mcp",
        json=payload,
        headers={
            **STREAMABLE_HEADERS,
            "Authorization": f"Bearer {TOKEN}",
            "mcp-session-id": session_id,
        },
    )


def _close_session(http: TestClient, session_id: str) -> None:
    response = http.delete(
        "/mcp",
        headers={
            **STREAMABLE_HEADERS,
            "Authorization": f"Bearer {TOKEN}",
            "mcp-session-id": session_id,
        },
    )
    assert response.status_code == 200


async def _capture_sse_handshake(
    headers: list[tuple[bytes, bytes]],
) -> list[MutableMapping[str, Any]]:
    """Run GET /sse on the real ASGI app until the endpoint event arrives."""
    app = _build_http_app("sse")
    messages: list[MutableMapping[str, Any]] = []
    endpoint_sent = anyio.Event()

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/sse",
        "raw_path": b"/sse",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 1234),
        "server": ("testserver", 80),
    }

    async def receive() -> dict[str, Any]:
        await endpoint_sent.wait()
        return {"type": "http.disconnect"}

    async def send(message: MutableMapping[str, Any]) -> None:
        messages.append(message)
        if message.get("type") == "http.response.body" and b"event: endpoint" in message.get(
            "body", b""
        ):
            endpoint_sent.set()

    with anyio.move_on_after(5):
        await app(scope, receive, send)
    return messages


# ---------------------------------------------------------------------------
# AC4: bearer auth on both transports (before SDK), valid protocol flows,
# tokens never in logs
# ---------------------------------------------------------------------------


def test_streamable_http_valid_token_reaches_protocol_initialize(
    _auth_token: None,
) -> None:
    """Valid bearer token reaches the real initialize protocol response."""
    app = _build_http_app("streamable-http")
    with TestClient(app) as http:
        response = http.post(
            "/mcp",
            json=INITIALIZE,
            headers={**STREAMABLE_HEADERS, "Authorization": f"Bearer {TOKEN}"},
        )
        session_id = response.headers.get("mcp-session-id")
        assert session_id
        _close_session(http, session_id)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    result = _result(response)
    assert result["serverInfo"]["name"] == "Coach"
    assert result["protocolVersion"] == "2025-11-25"


def test_streamable_http_rejects_missing_and_wrong_token_before_sdk(
    _auth_token: None,
) -> None:
    """Missing/wrong tokens answer 401 with no session opened."""
    app = _build_http_app("streamable-http")
    with TestClient(app) as http:
        for authorization in (None, f"Bearer {WRONG_TOKEN}"):
            headers = dict(STREAMABLE_HEADERS)
            if authorization is not None:
                headers["Authorization"] = authorization
            response = http.post("/mcp", json=INITIALIZE, headers=headers)
            assert response.status_code == 401
            assert response.headers["WWW-Authenticate"] == "Bearer"
            assert "mcp-session-id" not in response.headers
            assert response.json() == {"error": "unauthorized"}


async def test_sse_valid_token_reaches_endpoint_event(_auth_token: None) -> None:
    """Valid bearer token reaches the real SSE endpoint handshake event."""
    messages = await _capture_sse_handshake(
        [
            (b"authorization", f"Bearer {TOKEN}".encode()),
            (b"host", b"testserver"),
            (b"accept", b"text/event-stream"),
        ]
    )
    starts = [m for m in messages if m.get("type") == "http.response.start"]
    assert starts and starts[0]["status"] == 200
    header_map = {key.lower(): value for key, value in starts[0]["headers"]}
    assert header_map[b"content-type"].startswith(b"text/event-stream")
    body = b"".join(m.get("body", b"") for m in messages if m.get("type") == "http.response.body")
    assert b"event: endpoint" in body
    assert b"/messages/?session_id=" in body


def test_sse_rejects_missing_and_wrong_token_before_sdk(_auth_token: None) -> None:
    """Missing/wrong tokens answer 401 on SSE GET and message POST."""
    app = _build_http_app("sse")
    with TestClient(app) as http:
        for path, method in (("/sse", "get"), ("/messages/?session_id=deadbeef", "post")):
            kwargs = {"json": INITIALIZE} if method == "post" else {}
            missing = getattr(http, method)(path, **kwargs)
            wrong = getattr(http, method)(
                path, headers={"Authorization": f"Bearer {WRONG_TOKEN}"}, **kwargs
            )
            for response in (missing, wrong):
                assert response.status_code == 401
                assert response.headers["WWW-Authenticate"] == "Bearer"
                assert response.json() == {"error": "unauthorized"}


def test_http_logs_never_contain_tokens(
    _auth_token: None, caplog: pytest.LogCaptureFixture
) -> None:
    """Neither rejected nor successful flows log the configured or presented token."""
    with caplog.at_level(logging.DEBUG):
        app = _build_http_app("streamable-http")
        with TestClient(app) as http:
            http.post("/mcp", json=INITIALIZE, headers=STREAMABLE_HEADERS)
            http.post(
                "/mcp",
                json=INITIALIZE,
                headers={**STREAMABLE_HEADERS, "Authorization": f"Bearer {WRONG_TOKEN}"},
            )
            session_id = _open_session(http)
            http.post(
                "/mcp",
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers={
                    **STREAMABLE_HEADERS,
                    "Authorization": f"Bearer {TOKEN}",
                    "mcp-session-id": session_id,
                },
            )
            _post_jsonrpc(
                http,
                session_id,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            _close_session(http, session_id)
    assert TOKEN not in caplog.text
    assert WRONG_TOKEN not in caplog.text


# ---------------------------------------------------------------------------
# AC5: stateful session lifecycle (defaults, cap, DELETE, refused-open, idle)
# ---------------------------------------------------------------------------


def test_default_session_and_body_limit_settings_preserved() -> None:
    """SDK 30-minute idle timeout, 10,000-session cap and 4 MiB body default."""
    assert DEFAULT_SESSION_IDLE_TIMEOUT == 30 * 60
    assert DEFAULT_MAX_SESSIONS == 10_000
    assert DEFAULT_MAX_REQUEST_BODY_SIZE == 4 * 1024 * 1024

    for method in (mcp.sse_app, mcp.streamable_http_app):
        params = inspect.signature(method).parameters
        assert params["max_request_body_size"].default == DEFAULT_MAX_REQUEST_BODY_SIZE
    streamable_params = inspect.signature(mcp.streamable_http_app).parameters
    assert streamable_params["session_idle_timeout"].default == DEFAULT_SESSION_IDLE_TIMEOUT
    assert streamable_params["max_sessions"].default == DEFAULT_MAX_SESSIONS

    _build_http_app("streamable-http")
    manager = mcp.session_manager
    assert manager.session_idle_timeout == 30 * 60
    assert manager.max_sessions == 10_000
    assert manager.max_request_body_size == DEFAULT_MAX_REQUEST_BODY_SIZE
    assert isinstance(manager.asgi_app, RequestBodyLimitMiddleware)
    assert manager.asgi_app.max_body_size == DEFAULT_MAX_REQUEST_BODY_SIZE


def _limited_streamable_app(
    *, max_sessions: int = 1, session_idle_timeout: float = 10.0
) -> TestClient:
    app = mcp.streamable_http_app(
        host=settings.mcp_host,
        max_sessions=max_sessions,
        session_idle_timeout=session_idle_timeout,
    )
    return TestClient(app)


def test_stateful_session_cap_delete_and_refused_open_cleanup() -> None:
    """Session cap refuses new sessions; DELETE and refused opens free capacity."""
    with _limited_streamable_app(max_sessions=1) as http:
        session_id = _open_session(http)

        capped = http.post("/mcp", json=INITIALIZE, headers=STREAMABLE_HEADERS)
        assert capped.status_code == 503
        assert "Too many open sessions" in capped.json()["error"]["message"]

        existing = _post_jsonrpc(
            http,
            session_id,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert existing.status_code == 200

        deleted = http.delete("/mcp", headers={"mcp-session-id": session_id})
        assert deleted.status_code == 200
        assert len(mcp.session_manager._server_instances) == 0
        missing = _post_jsonrpc(
            http,
            session_id,
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
        )
        assert missing.status_code == 404

        # Refused opening request (non-initialize without session id) is cleaned up.
        refused = http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
            headers=STREAMABLE_HEADERS,
        )
        assert refused.status_code == 400
        assert len(mcp.session_manager._server_instances) == 0

        reopened = _open_session(http)
        _close_session(http, reopened)


def test_stateful_session_idle_expiry_cleanup() -> None:
    """An idle stateful session is closed and its ID answers 404."""
    with _limited_streamable_app(max_sessions=1, session_idle_timeout=0.2) as http:
        session_id = _open_session(http)
        time.sleep(0.8)
        expired = _post_jsonrpc(
            http,
            session_id,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert expired.status_code == 404
        assert len(mcp.session_manager._server_instances) == 0
        reopened = _open_session(http)
        _close_session(http, reopened)


def test_streamable_protocol_tools_list_provides_output_schemas(
    _auth_token: None,
) -> None:
    """Protocol-level tools/list returns every tool with a generated output schema."""
    app = _build_http_app("streamable-http")
    with TestClient(app) as http:
        session_id = _open_session(http)
        response = _post_jsonrpc(
            http,
            session_id,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        _close_session(http, session_id)
    assert response.status_code == 200
    tools = _result(response)["tools"]
    assert len(tools) == 29
    assert all(tool.get("outputSchema") for tool in tools)
    for tool in tools:
        schema = tool["outputSchema"]
        assert schema["type"] == "object"
        assert schema["properties"]["result"]["type"] == "string"
        assert schema["required"] == ["result"]


def test_streamable_protocol_tools_call_malformed_input_rejected(
    _auth_token: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Malformed tool input returns an isError result without touching the API client."""
    called = AsyncMock(side_effect=AssertionError("network client must not be called"))
    monkeypatch.setattr(IntervalsClient, "get_athlete_profile", called)
    app = _build_http_app("streamable-http")
    with TestClient(app) as http:
        session_id = _open_session(http)
        response = _post_jsonrpc(
            http,
            session_id,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "intervals_get_athlete_profile",
                    "arguments": {"params": {"athlete_id": "not-a-valid-id"}},
                },
            },
        )
        _close_session(http, session_id)
    assert response.status_code == 200
    result = _result(response)
    assert result["isError"] is True
    assert "validation error" in result["content"][0]["text"].lower()
    called.assert_not_awaited()


def test_streamable_protocol_tools_call_success_and_unknown_tool(
    _auth_token: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A valid protocol tool call succeeds; an unknown tool is an isError result."""
    fake_profile = AsyncMock(return_value={"name": "Test Athlete", "id": "0"})
    monkeypatch.setattr(IntervalsClient, "get_athlete_profile", fake_profile)
    app = _build_http_app("streamable-http")
    with TestClient(app) as http:
        session_id = _open_session(http)
        success = _post_jsonrpc(
            http,
            session_id,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "intervals_get_athlete_profile",
                    "arguments": {"params": {"athlete_id": "0"}},
                },
            },
        )
        unknown = _post_jsonrpc(
            http,
            session_id,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "nonexistent_tool", "arguments": {}},
            },
        )
        _close_session(http, session_id)
    success_result = _result(success)
    assert success_result.get("isError") is not True
    assert "Test Athlete" in success_result["content"][0]["text"]
    fake_profile.assert_awaited_once()
    unknown_result = _result(unknown)
    assert unknown_result["isError"] is True
    assert "Unknown tool" in unknown_result["content"][0]["text"]


# ---------------------------------------------------------------------------
# AC6: SDK 4 MiB RequestBodyLimitMiddleware on both transports with bearer auth
# ---------------------------------------------------------------------------


def _oversized_chunks(total: int = SSE_BODY_LIMIT + 1) -> Any:
    chunk = b"x" * 65536
    remaining = total
    while remaining > 0:
        size = min(len(chunk), remaining)
        yield chunk[:size]
        remaining -= size


def test_body_limit_rejects_oversized_bodies_on_streamable_http(
    _auth_token: None,
) -> None:
    """Declared and streamed >4 MiB bodies answer 413 on streamable HTTP with auth."""
    app = _build_http_app("streamable-http")
    with TestClient(app) as http:
        auth = {**STREAMABLE_HEADERS, "Authorization": f"Bearer {TOKEN}"}
        declared = http.post(
            "/mcp",
            content=b"{}",
            headers={**auth, "Content-Length": str(SSE_BODY_LIMIT + 1)},
        )
        streamed = http.post("/mcp", content=_oversized_chunks(), headers=auth)
        unauthenticated = http.post(
            "/mcp",
            content=b"{}",
            headers={"Content-Type": "application/json", "Content-Length": str(SSE_BODY_LIMIT + 1)},
        )
    assert declared.status_code == 413
    assert declared.text == "Request body too large"
    assert streamed.status_code == 413
    assert streamed.text == "Request body too large"
    assert unauthenticated.status_code == 401


def test_body_limit_rejects_oversized_sse_post_messages(_auth_token: None) -> None:
    """Declared and streamed >4 MiB POSTed SSE messages answer 413.

    The SDK ``RequestBodyLimitMiddleware`` wraps ``SseServerTransport.handle_post_message``
    (POSTed messages only); the long-lived GET /sse stream is not body-limited.
    """
    app = _build_http_app("sse")
    with TestClient(app) as http:
        auth = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {TOKEN}",
        }
        path = "/messages/?session_id=deadbeef"
        declared = http.post(
            path,
            content=b"{}",
            headers={**auth, "Content-Length": str(SSE_BODY_LIMIT + 1)},
        )
        streamed = http.post(path, content=_oversized_chunks(), headers=auth)
        unauthenticated = http.post(
            path,
            content=b"{}",
            headers={"Content-Type": "application/json", "Content-Length": str(SSE_BODY_LIMIT + 1)},
        )
    assert declared.status_code == 413
    assert declared.text == "Request body too large"
    assert streamed.status_code == 413
    assert streamed.text == "Request body too large"
    assert unauthenticated.status_code == 401
