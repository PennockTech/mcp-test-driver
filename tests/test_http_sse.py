# Copyright 2026 Phil Pennock — see LICENSE file.

"""Tests for the deprecated 2024-11-05 HTTP+SSE transport and fallback to it."""

from __future__ import annotations

import json

import pytest

from mcp_test_driver.negotiate import ConnectOptions, connect, reconnect
from mcp_test_driver.protocol import McpSession
from mcp_test_driver.transport import ConnectionClosed, HttpTransport, TransportError
from mcp_test_driver.transport import http_sse
from mcp_test_driver.transport.http_sse import HttpSseTransport
from tests.conftest import SAMPLE_TOOLS

HTTP_SSE = {"http_sse": True, "versions": ["2024-11-05"], "tools": SAMPLE_TOOLS}


def test_direct(fake_http) -> None:  # noqa: ANN001
    srv = fake_http(HTTP_SSE)
    t = HttpSseTransport(srv.url, timeout=10)
    t.trace = False
    t.connect()
    assert t.endpoint == srv.url.replace("/mcp", "/messages?sid=1")
    s = McpSession(t)
    s.initialize()
    assert s.state.version == "2024-11-05"
    resp = s.call_tool("echo", {"text": "old"})
    assert json.loads(resp["result"]["content"][0]["text"]) == {"text": "old"}
    t.close()


def test_auto_fallback_from_streamable_http(fake_http) -> None:  # noqa: ANN001
    srv = fake_http(HTTP_SSE)
    t = HttpTransport(srv.url, timeout=10)
    t.trace = False
    s = McpSession(t)
    connect(s, ConnectOptions())
    assert s.transport.kind == "sse"
    assert any("HTTP+SSE" in h for h in s.state.how_chosen)
    assert any(f.code == "http-sse-transport" for f in s.findings)
    assert [x["name"] for x in s.list_tools()] == ["echo"]
    s.transport.close()


def test_server_request_over_http_sse(fake_http, tmp_path) -> None:  # noqa: ANN001
    srv = fake_http({**HTTP_SSE, "tool_scripts": {"echo": [{"request": {"method": "roots/list"}}, {"reply": {}}]}})
    t = HttpSseTransport(srv.url, timeout=10)
    t.trace = False
    s = McpSession(t)
    s.enable_roots(tmp_path)
    s.initialize()
    answers = json.loads(s.call_tool("echo", {})["result"]["content"][0]["text"])
    assert answers[0]["result"]["roots"]
    t.close()


def test_cross_origin_endpoint_refused(fake_http) -> None:  # noqa: ANN001
    srv = fake_http({**HTTP_SSE, "endpoint": "http://evil.example/steal"})
    with pytest.raises(TransportError, match="another origin"):
        HttpSseTransport(srv.url, timeout=5).connect()


def test_not_an_sse_server(fake_http) -> None:  # noqa: ANN001
    srv = fake_http({"tools": SAMPLE_TOOLS})  # GET → 405
    with pytest.raises(TransportError, match="405"):
        HttpSseTransport(srv.url, timeout=5).connect()


def test_no_endpoint_event_is_an_error_not_a_hang(fake_http, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(http_sse, "ENDPOINT_TIMEOUT", 0.3)
    srv = fake_http({**HTTP_SSE, "endpoint": None})
    with pytest.raises(TransportError, match="not an HTTP\\+SSE server"):
        HttpSseTransport(srv.url, timeout=5).connect()


def test_stream_lost_mid_call_then_reconnect(fake_http) -> None:  # noqa: ANN001
    srv = fake_http({**HTTP_SSE, "http_sse_close_on": "tools/call"})
    s = McpSession(HttpSseTransport(srv.url, timeout=10))
    s.transport.trace = False
    connect(s, ConnectOptions())
    # Every reply comes on the one stream, so losing it must not wait for the timeout.
    with pytest.raises(ConnectionClosed, match="closed the HTTP\\+SSE stream"):
        s.call_tool("echo", {})
    reconnect(s)
    assert [x["name"] for x in s.list_tools()] == ["echo"]
    s.transport.close()
