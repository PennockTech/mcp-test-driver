# Copyright 2026 Phil Pennock — see LICENSE file.

"""The one-line session summary shown on resume."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import pytest

from mcp_test_driver.negotiate import connect
from mcp_test_driver.oauth import OAuthClient, OAuthOptions, TokenSet
from mcp_test_driver.protocol import McpSession
from mcp_test_driver.report import resume_line
from mcp_test_driver.transport import HttpTransport, StdioTransport
from tests.fakes.http_server import FakeHttpServer


@pytest.fixture
def http_session(fake_http: Callable[[dict[str, Any]], FakeHttpServer]) -> Callable[..., McpSession]:
    def make(headers: dict[str, str] | None = None) -> McpSession:
        server = fake_http({"mode": "stateless", "versions": ["2026-07-28"]})
        transport = HttpTransport(server.url, extra_headers=headers)
        transport.trace = False
        session = McpSession(transport)
        connect(session)
        return session

    return make


def test_http(http_session: Callable[..., McpSession]) -> None:
    session = http_session()
    session.state.connected_at = time.time() - 32 * 60
    assert (f"Resuming MCP session to {session.transport.url}, auth: none, protocol 2026-07-28, connected 32m ago"
            in resume_line(session))


@pytest.mark.parametrize(("headers", "expected"), [
    ({"Authorization": "Bearer SECRET"}, "auth: bearer,"),
    ({"Authorization": "SECRET"}, "auth: Authorization header,"),
    ({"X-Api-Key": "SECRET"}, "auth: none (extra headers: X-Api-Key),"),
])
def test_auth_is_named_without_the_secret(http_session: Callable[..., McpSession],
                                          headers: dict[str, str], expected: str) -> None:
    line = resume_line(http_session(headers))
    assert expected in line and "SECRET" not in line


def test_oauth(http_session: Callable[..., McpSession]) -> None:
    session = http_session()
    assert isinstance(session.transport, HttpTransport)
    client = OAuthClient(session.transport.url, OAuthOptions(), session.findings)
    session.transport.auth = client
    assert "auth: oauth (not logged in)," in resume_line(session)
    client.tokens = TokenSet(access_token="SECRET", expires_at=time.time() + 60)
    assert "auth: oauth," in resume_line(session)
    client.tokens.expires_at = time.time() - 60
    line = resume_line(session)
    assert "auth: oauth (access token expired)," in line and "SECRET" not in line


def test_url_loses_what_may_be_a_credential(http_session: Callable[..., McpSession]) -> None:
    session = http_session()
    assert isinstance(session.transport, HttpTransport)
    session.transport.url = "https://SECRET:SECRET@[::1]:8443/mcp?key=SECRET#SECRET"
    assert "session to https://[::1]:8443/mcp?…, auth" in resume_line(session)


def test_stdio_leaves_out_arguments_and_auth(fake_stdio: Callable[[dict[str, Any]], list[str]]) -> None:
    transport = StdioTransport([*fake_stdio({"server_info": {"name": "a\n\x1b[31mb"}}), "--token=SECRET"])
    transport.trace = False
    try:
        session = McpSession(transport)
        assert "Resuming, not connected to stdio: python" in resume_line(session)
        session.initialize()
        line = resume_line(session)
    finally:
        transport.close()
    assert "SECRET" not in line and "auth" not in line
    assert "\n" not in line and "\x1b[31m" not in line and "(stdio: python" in line
