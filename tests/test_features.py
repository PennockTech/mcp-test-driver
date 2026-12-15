# Copyright 2026 Phil Pennock — see LICENSE file.

"""/features: what the server offers, from what is already known, and the start-up summary."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from mcp_test_driver import cards
from mcp_test_driver.features import APPS_EXTENSION, Facility, facilities, summary
from mcp_test_driver.negotiate import ConnectOptions, connect
from mcp_test_driver.protocol import McpSession
from mcp_test_driver.repl import Repl
from mcp_test_driver.report import print_report
from mcp_test_driver.tasks import TASKS_EXTENSION
from mcp_test_driver.transport import HttpTransport, StdioTransport
from tests.conftest import SAMPLE_TOOLS, read_log

ECHO = {"name": "echo", "inputSchema": {"type": "object"}}
CHART = {"name": "chart", "inputSchema": {"type": "object"}, "_meta": {"ui": {"resourceUri": "ui://c"}}}
PNG = "data:image/png;base64,iVBORw0KGgo="

type Factory = Callable[[dict[str, Any]], Repl]


@pytest.fixture
def make(fake_stdio, log_path: Path) -> Iterator[Factory]:  # noqa: ANN001
    made: list[Repl] = []

    def build(scenario: dict[str, Any]) -> Repl:
        t = StdioTransport(fake_stdio({"log_path": str(log_path), **scenario}), timeout=10)
        t.trace = False
        s = McpSession(t)
        connect(s, ConnectOptions(era="handshake"))
        r = Repl(s)
        made.append(r)
        return r

    yield build
    for r in made:
        r.session.transport.close()


def _by_name(r: Repl) -> dict[str, Facility]:
    return {f.name: f for f in facilities(r.session, r.cache.lists, r.server_card)}


class TestFacilities:
    def test_declared_and_seen(self, make: Factory) -> None:
        r = make({"capabilities": {"tools": {}, "logging": {}, "resources": {"subscribe": True},
                                   "extensions": {TASKS_EXTENSION: {}, APPS_EXTENSION: {}}},
                  "tools": [ECHO, CHART], "resources": [{"uri": "file:///a", "name": "a"}],
                  "server_info": {"name": "s", "version": "1", "icons": [{"src": PNG}]}})
        f = _by_name(r)
        assert (f["tools"].status, f["tools"].detail) == ("yes", "2 tools")
        assert (f["resources"].status, f["resources"].detail) == ("yes", "1 resource")
        assert f["subscribe"].status == f["logging"].status == "yes"
        assert f["prompts"].status == f["completions"].status == f["skills"].status == "no"
        assert (f["tasks"].status, f["tasks"].detail) == ("yes", "extension")
        assert (f["apps"].status, f["apps"].detail) == ("yes", "1 tool")
        assert (f["icons"].status, f["icons"].detail) == ("yes", "1 icon")
        assert "server card" not in f  # stdio: no origin to have one
        assert f["tools"].commands.startswith("/list")

    def test_seen_but_not_declared(self, make: Factory) -> None:
        r = make({"capabilities": {}, "tools": [ECHO, CHART]})
        f = _by_name(r)
        assert (f["tools"].status, f["tools"].detail) == ("yes", "2 tools, listed but not declared")
        assert (f["apps"].status, f["apps"].detail) == ("yes", "1 tool, not declared")

    def test_tasks_capability_and_templates(self, make: Factory) -> None:
        r = make({"capabilities": {"tools": {}, "tasks": {}, "resources": {}},
                  "resources": [], "templates": [{"uriTemplate": "file:///{p}", "name": "t"}]})
        f = _by_name(r)
        assert f["tasks"].detail == "2025-11-25 capability"
        assert (f["resources"].status, f["resources"].detail) == ("yes", "0 resources, 1 template")

    def test_unknown_extensions_listed_sanitized(self, make: Factory) -> None:
        r = make({"capabilities": {"tools": {}, "extensions": {"com.example/\x1b[31mx": {}}}})
        rows = [f for f in facilities(r.session, r.cache.lists) if f.name == "extension"]
        assert [f.detail for f in rows] == ["com.example/x"]

    def test_summary_names_each_once(self) -> None:
        rows = [Facility("tools", "yes", "", ""), Facility("prompts", "no", "", ""),
                Facility("extension", "yes", "a", ""), Facility("extension", "yes", "b", ""),
                Facility("server card", "?", "", "")]
        assert summary(rows) == "tools, extension"


class TestCommand:
    def test_sends_nothing(self, make: Factory, log_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        r = make({"tools": SAMPLE_TOOLS})
        before = len(read_log(log_path))
        r.handle_line("/features")
        out = capsys.readouterr().out
        assert len(read_log(log_path)) == before
        assert "tools" in out and "/describe" in out and "never stops you" in out

    def test_report_summary_line(self, make: Factory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make({"capabilities": {"tools": {}, "logging": {}}, "tools": SAMPLE_TOOLS})
        capsys.readouterr()
        print_report(r.session, r.cache)
        out = capsys.readouterr().out
        assert "Features" in out and "tools, logging" in out and "/features for details" in out

    def test_server_card_known_only_after_asking(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({"tools": SAMPLE_TOOLS})
        card = {"$schema": cards.CARD_SCHEMA_URI, "name": "com.example/x", "version": "1.0.0",
                "description": "x", "icons": [{"src": PNG}]}
        srv.scenario["documents"] = {"/mcp/server-card": card}
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        s = McpSession(t)
        connect(s, ConnectOptions(era="handshake"))
        r = Repl(s)
        assert (_by_name(r)["server card"].status, _by_name(r)["server card"].detail) == ("?", "not checked")
        r.handle_line("/server-card")
        f = _by_name(r)
        assert f["server card"].status == "yes"
        assert f["icons"].detail == "1 icon"
        t.close()
