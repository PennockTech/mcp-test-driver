# Copyright 2026 Phil Pennock — see LICENSE file.

"""Tests for active probes, the check suite, and the non-interactive modes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any

import pytest

from mcp_test_driver import probe
from mcp_test_driver.negotiate import ConnectOptions, connect
from mcp_test_driver.probe import Outcome
from mcp_test_driver.protocol import McpSession
from mcp_test_driver.repl import Repl, SessionCache
from mcp_test_driver.transport import HttpTransport, StdioTransport
from tests.conftest import SAMPLE_TOOLS

HANDSHAKE = {"versions": ["2025-11-25"], "tools": SAMPLE_TOOLS, "capabilities": {"tools": {}}}
STATELESS = {"mode": "stateless", "versions": ["2026-07-28"], "tools": SAMPLE_TOOLS}


def _run(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-m", "mcp_test_driver", *args],
                          capture_output=True, text=True, timeout=60, **kw)


def _by_id(results: list[probe.Result]) -> dict[str, probe.Result]:
    return {r.id: r for r in results}


@pytest.fixture
def stdio_ctx(fake_stdio):  # noqa: ANN001, ANN201
    made: list[McpSession] = []

    def make(scenario: dict[str, Any], **opts: Any) -> probe.Context:
        t = StdioTransport(fake_stdio(scenario), timeout=10)
        t.trace = False
        s = McpSession(t)
        connect(s, ConnectOptions(**opts))
        made.append(s)
        return probe.context(s, SessionCache.build(s))

    yield make
    for s in made:
        s.transport.close()


@pytest.fixture
def http_ctx(fake_http):  # noqa: ANN001, ANN201
    """A connected context, and the scenario, which a test may change from then on."""
    made: list[McpSession] = []

    def make(scenario: dict[str, Any]) -> tuple[probe.Context, dict[str, Any]]:
        srv = fake_http(dict(scenario))
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        s = McpSession(t)
        connect(s, ConnectOptions())
        made.append(s)
        return probe.context(s, SessionCache.build(s)), srv.scenario

    yield make
    for s in made:
        s.transport.close()


class TestProbes:
    def test_handshake_server(self, stdio_ctx) -> None:  # noqa: ANN001
        ctx = stdio_ctx(HANDSHAKE)
        r = _by_id(probe.run(probe.PROBES, ctx))
        assert r["method:server/discover"].outcome == Outcome.UNCLEAR  # "not initialized"
        assert r["method:ping"].outcome == Outcome.SUPPORTED and r["method:ping"].claimed
        assert r["method:tasks/list"].outcome == Outcome.UNSUPPORTED
        assert r["method:tasks/list"].claimed is False  # tasks capability not advertised
        assert r["feature:batch"].outcome == Outcome.SUPPORTED
        codes = {f.code for f in ctx.session.findings}
        assert "probe-feature:batch" in codes  # batches after 2025-03-26
        assert not any(c.startswith("probe-method:tasks") for c in codes)

    def test_stateless_server(self, stdio_ctx) -> None:  # noqa: ANN001
        r = _by_id(probe.run(probe.PROBES, stdio_ctx(STATELESS)))
        assert r["method:server/discover"].outcome == Outcome.SUPPORTED
        assert r["method:ping"].outcome == Outcome.UNSUPPORTED and not r["method:ping"].claimed

    def test_matrix_rows(self, stdio_ctx) -> None:  # noqa: ANN001
        rows = {row[0]: row for row in probe.matrix_rows(probe.run(probe.PROBES, stdio_ctx(HANDSHAKE)))}
        assert rows["ping"][2:] == ("yes", "yes")
        assert rows["JSON-RPC batch"][1] == "2025-03-26"

    def test_versions_sweep(self, stdio_ctx) -> None:  # noqa: ANN001
        ctx = stdio_ctx({**HANDSHAKE, "versions": ["2025-03-26", "2025-11-25"]}, era="handshake")
        rows = dict(probe.probe_versions(ctx.session))
        assert rows["2025-03-26"].startswith("2025-03-26 via initialize")
        assert "counter-offer" in rows["2024-11-05"]
        assert rows["2026-07-28"].startswith("refused")
        assert ctx.session.state.version == "2025-11-25"  # reconnected as before


    def test_get_405_is_not_flagged(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http(HANDSHAKE)  # no get_events: GET gets 405, which the spec allows
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        s = McpSession(t)
        connect(s, ConnectOptions())
        ctx = probe.context(s, SessionCache.build(s))
        r = _by_id(probe.run([probe.probe_get_stream], ctx))
        assert r["feature:get-stream"].outcome == Outcome.UNSUPPORTED
        assert r["feature:get-stream"].claimed is False
        assert not any(f.code == "probe-feature:get-stream" for f in s.findings)
        t.close()


    def test_get_stream_in_use_is_left_open(self, http_ctx) -> None:  # noqa: ANN001
        ctx, _ = http_ctx({**HANDSHAKE, "get_events": []})
        assert ctx.session.transport.listening  # opened when connecting
        r = _by_id(probe.run([probe.probe_get_stream], ctx))
        assert r["feature:get-stream"].outcome == Outcome.SUPPORTED
        assert ctx.session.transport.listening


class TestChecks:
    @pytest.mark.parametrize("base", [HANDSHAKE, STATELESS], ids=["handshake", "stateless"])
    def test_conforming_http_server_passes_everything(self, http_ctx, base: dict[str, Any]) -> None:  # noqa: ANN001
        """No false accusations: whatever checks are added, a server that does it right gets no complaint."""
        ctx, _ = http_ctx({**base, "strict": True, "completions": ["x"], "get_events": [],
                           "prompts": [{"name": "p", "arguments": [{"name": "a"}]}],
                           "capabilities": {"tools": {}, "prompts": {}, "resources": {}, "completions": {}}})
        results = probe.run(probe.CHECKS, ctx)
        assert {r.id: (r.outcome, r.detail) for r in results if r.outcome not in (Outcome.PASS, Outcome.SKIP)} == {}
        r = _by_id(results)
        assert r["dns-rebinding-protection"].outcome == r["check:protocol-version-header"].outcome == Outcome.PASS
        assert r["check:http-header-validation"].outcome == (Outcome.PASS if base is STATELESS else Outcome.SKIP)

    def test_failed_request_is_not_called_accepted(self, http_ctx) -> None:  # noqa: ANN001
        """A redirect is never followed, so it says nothing about how the server validates headers."""
        ctx, scenario = http_ctx(STATELESS)
        scenario["status_for"] = {"tools/list": [307, None, {"Location": "/elsewhere"}]}
        for r in probe.run([probe.probe_version_header, probe.probe_method_header, probe.probe_origin], ctx):
            assert r.outcome == Outcome.ERROR and "redirect" in r.detail, r

    def test_wrong_rejection_status_is_named(self, http_ctx) -> None:  # noqa: ANN001
        ctx, scenario = http_ctx(HANDSHAKE)
        scenario["status_for"] = {"tools/list": [500, None, {}]}
        r = _by_id(probe.run([probe.probe_version_header], ctx))["check:protocol-version-header"]
        assert r.outcome == Outcome.FAIL and "500" in r.detail and "accepted" not in r.detail

    @pytest.mark.parametrize("step,outcome", [
        ({"reply": {"content": [], "isError": True}}, Outcome.WARN),
        ({"reply_error": {"code": -32603, "message": "?"}}, Outcome.WARN),
        ({"reply": {"content": []}}, Outcome.FAIL),
    ])
    def test_unknown_tool_answers(self, stdio_ctx, step: dict[str, Any], outcome: Outcome) -> None:  # noqa: ANN001
        ctx = stdio_ctx({**HANDSHAKE, "tool_scripts": {probe._NO_SUCH_TOOL: [step]}})
        [r] = probe.run([probe.check_unknown_tool], ctx)
        assert r.outcome == outcome
        assert "check-check:unknown-tool" in {f.code for f in ctx.session.findings}

    def test_stdio_checks(self, stdio_ctx) -> None:  # noqa: ANN001
        r = _by_id(probe.run(probe.CHECKS, stdio_ctx({**HANDSHAKE, "capabilities": {"tools": {}, "completions": {}, "prompts": {},
                                                                                     "resources": {}},
                                                     "prompts": [{"name": "p", "arguments": [{"name": "a"}]}],
                                                     "completions": ["x"]})))
        assert r["tools-list"].outcome == Outcome.PASS
        assert r["check:unknown-method"].outcome == Outcome.PASS
        assert r["check:unknown-tool"].outcome == Outcome.PASS
        assert r["sep-2164-resource-not-found"].outcome == Outcome.PASS  # -32002 before 2026
        assert r["check:parse-error"].outcome == Outcome.PASS
        assert r["completion-complete"].outcome == Outcome.PASS
        assert r["dns-rebinding-protection"].outcome == Outcome.SKIP

    def test_stateless_resource_not_found(self, stdio_ctx) -> None:  # noqa: ANN001
        r = _by_id(probe.run(probe.CHECKS, stdio_ctx({**STATELESS, "capabilities": {"tools": {}, "resources": {}}})))
        assert r["sep-2164-resource-not-found"].outcome == Outcome.PASS  # -32602 in 2026
        assert r["caching"].outcome == Outcome.PASS

    def test_resource_not_found_skipped_without_capability(self, stdio_ctx) -> None:  # noqa: ANN001
        ctx = stdio_ctx(HANDSHAKE)  # advertises tools only, so -32601 would be right
        r = _by_id(probe.run(probe.CHECKS, ctx))
        assert r["sep-2164-resource-not-found"].outcome == Outcome.SKIP
        assert not any("resource-not-found" in f.code for f in ctx.session.findings)

    def test_origin_downgraded_with_bearer_token(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({**STATELESS, "require_bearer": "tok"})
        t = HttpTransport(srv.url, timeout=10, extra_headers={"Authorization": "Bearer tok"})
        t.trace = False
        s = McpSession(t)
        connect(s, ConnectOptions())
        r = _by_id(probe.run([probe.probe_origin], probe.context(s, SessionCache.build(s))))
        assert r["dns-rebinding-protection"].outcome == Outcome.WARN
        assert "bearer" in r["dns-rebinding-protection"].detail
        t.close()

    def test_http_header_checks_fail_on_lenient_server(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http(STATELESS)  # the fake does not validate headers or Origin
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        s = McpSession(t)
        connect(s, ConnectOptions())
        r = _by_id(probe.run(probe.CHECKS, probe.context(s, SessionCache.build(s))))
        assert r["check:protocol-version-header"].outcome == Outcome.FAIL
        assert r["check:http-header-validation"].outcome == Outcome.FAIL
        assert r["dns-rebinding-protection"].outcome == Outcome.FAIL
        t.close()


class TestCli:
    def test_check_exit_status_and_json(self, fake_stdio) -> None:  # noqa: ANN001
        r = _run(["--check", "--json", *fake_stdio(HANDSHAKE)])
        assert r.returncode == 0, r.stderr
        doc = json.loads(r.stdout)
        assert doc["result"] == "pass" and doc["protocol"]["version"] == "2025-11-25"
        assert {c["id"] for c in doc["checks"]} >= {"tools-list", "check:unknown-method"}

    def test_check_fails_on_bad_server(self, fake_stdio) -> None:  # noqa: ANN001
        bad = {**HANDSHAKE, "tools": [{"name": "a", "inputSchema": {"type": "object"}}, {"name": "a"}]}
        r = _run(["--check", "-q", "--no-trace", *fake_stdio(bad)])
        assert r.returncode == 1
        assert "Result: FAIL" in r.stdout

    def test_check_unreachable_is_2(self) -> None:
        assert _run(["--check", "/nonexistent/server"]).returncode == 2
        assert _run(["--check", "--no-trace", "http://127.0.0.1:1/mcp"]).returncode == 2
        assert _run(["/nonexistent/server"]).returncode == 1  # interactive mode keeps 1

    def test_probe_versions_cli(self, fake_stdio) -> None:  # noqa: ANN001
        r = _run(["--probe-versions", "--json", *fake_stdio({**HANDSHAKE, "versions": ["2025-06-18"]})])
        doc = json.loads(r.stdout)
        assert {v["offered"] for v in doc["versions"]} == {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "2026-07-28"}

    def test_exec(self, fake_stdio) -> None:  # noqa: ANN001
        r = _run(["-q", "--no-trace", "-c", "echo text=one", "-c", "/ping", *fake_stdio(HANDSHAKE)])
        assert r.returncode == 0 and '"text": "one"' in r.stdout
        r = _run(["-q", "--no-trace", "-c", "/send no/such", *fake_stdio(HANDSHAKE)])
        assert r.returncode == 1

    def test_conformance_client_mode(self, fake_stdio) -> None:  # noqa: ANN001
        env = {**os.environ, "MCP_CONFORMANCE_SCENARIO": "tools_call", "MCP_CONFORMANCE_PROTOCOL_VERSION": "2025-11-25"}
        r = _run(["--conformance-client", *fake_stdio({**HANDSHAKE, "log_path": "/dev/null"})], env=env)
        assert r.returncode == 0, r.stderr
        assert '"a": 2' in r.stdout

    def test_conformance_tool_calls_from_context(self, fake_stdio) -> None:  # noqa: ANN001
        ctx = {"toolCalls": [{"name": "echo", "arguments": {"text": "ctx"}}]}
        env = {**os.environ, "MCP_CONFORMANCE_SCENARIO": "x", "MCP_CONFORMANCE_CONTEXT": json.dumps(ctx)}
        r = _run(["--conformance-client", *fake_stdio(HANDSHAKE)], env=env)
        assert '"text": "ctx"' in r.stdout


def test_repl_commands(fake_stdio, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: ANN001
    t = StdioTransport(fake_stdio(HANDSHAKE), timeout=10)
    t.trace = False
    s = McpSession(t)
    connect(s, ConnectOptions(era="handshake"))
    r = Repl(s)
    r.handle_line("/probe")
    assert "JSON-RPC batch" in capsys.readouterr().out
    r.handle_line("/matrix")
    assert "claimed" in capsys.readouterr().out
    r.handle_line("/check")
    assert "unknown method" in capsys.readouterr().out
    t.close()


def test_auto_elicitation_defaults() -> None:
    from mcp_test_driver.interactive import AutoElicitationHandler

    result = AutoElicitationHandler().handle({"requestedSchema": {"type": "object", "properties": {
        "s": {"type": "string", "default": "d"}, "n": {"type": "integer"}, "b": {"type": "boolean"},
        "e": {"type": "string", "enum": ["x", "y"]}, "opt": {"type": "string"}}, "required": ["n", "b", "e"]}})
    assert result == {"action": "accept", "content": {"s": "d", "n": 0, "b": True, "e": "x"}}
