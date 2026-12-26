# Copyright 2026 Phil Pennock — see LICENSE file.

"""Tests for the stdio and Streamable HTTP transports and the SSE parser."""

from __future__ import annotations

import json
import os
import queue
import signal
import sys
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest

from mcp_test_driver.protocol import McpSession
from mcp_test_driver.transport import (
    ConnectionClosed,
    HttpStatusError,
    HttpTransport,
    NoPendingMessages,
    ReceiveTimeout,
    StdioTransport,
    TransportError,
    encode_header_value,
)
from mcp_test_driver.transport.sse import SseParser, iter_events
from mcp_test_driver.transport.stdio import _frame
from tests.conftest import wait_until


def _req(i: int, method: str = "ping", params: dict | None = None) -> dict[str, Any]:
    m: dict[str, Any] = {"jsonrpc": "2.0", "id": i, "method": method}
    if params is not None:
        m["params"] = params
    return m


def _python(code: str) -> list[str]:
    return [sys.executable, "-c", code]


class TestFrame:
    def test_compact_newline_terminated(self) -> None:
        assert _frame({"a": 1, "b": [1, 2]}) == b'{"a":1,"b":[1,2]}\n'

    def test_utf8(self) -> None:
        out = _frame({"c": "✓"})
        assert out.endswith(b"\n")
        assert json.loads(out)["c"] == "✓"


class TestStdioTransport:
    def _start(self, fake_stdio, scenario: dict) -> StdioTransport:  # noqa: ANN001
        t = StdioTransport(fake_stdio(scenario), timeout=10)
        t.trace = False
        return t

    def test_round_trip(self, fake_stdio) -> None:  # noqa: ANN001
        t = self._start(fake_stdio, {"mode": "handshake"})
        t.send(_req(1, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "x", "version": "1"}}))
        msg = t.receive()
        assert msg["id"] == 1 and msg["result"]["protocolVersion"] == "2025-11-25"
        t.close()

    @pytest.fixture
    def sigint(self) -> Iterator[None]:
        """Python's own handling of Ctrl-C, which is missing if the tests run in the background."""
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        yield
        signal.signal(signal.SIGINT, old)

    @pytest.mark.usefixtures("sigint")
    def test_ctrl_c_ends_a_write_to_a_server_that_does_not_read(self) -> None:
        t = StdioTransport(_python("import time; time.sleep(60)"), timeout=5)
        t.trace = False
        threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGINT)).start()
        with pytest.raises(TransportError, match="/reconnect"):
            t.send(_req(1, "x", {"pad": "p" * 2_000_000}))
        with pytest.raises(TransportError, match="/reconnect"):
            t.send(_req(2, "x", {}))  # it could only follow half a message
        start = time.monotonic()
        t.close()
        assert time.monotonic() - start < 2

    def test_eof_raises_connection_closed(self) -> None:
        t = StdioTransport(_python("pass"), timeout=5)
        t.trace = False
        with pytest.raises(ConnectionClosed, match="exit status 0"):
            t.receive()
        t.close()

    def test_eof_before_exit_still_reports_status(self) -> None:
        # stdout closes before the process exits; the status must not be lost.
        t = StdioTransport(_python("import os, time; os.close(1); time.sleep(0.3)"), timeout=5)
        t.trace = False
        with pytest.raises(ConnectionClosed, match="exit status 0"):
            t.receive()
        t.close()

    def test_eof_while_still_running_does_not_wait_long(self) -> None:
        import time

        t = StdioTransport(_python("import os, time; os.close(1); time.sleep(30)"), timeout=5)
        t.trace = False
        start = time.monotonic()
        with pytest.raises(ConnectionClosed) as exc:
            t.receive()
        assert "exit status" not in str(exc.value)
        assert time.monotonic() - start < 4
        t.close()

    def test_timeout_even_on_partial_line(self) -> None:
        # A server that writes half a message and stalls must not hang us.
        code = "import sys,time; sys.stdout.write('{\"jsonrpc\"'); sys.stdout.flush(); time.sleep(30)"
        t = StdioTransport(_python(code), timeout=0.5)
        t.trace = False
        with pytest.raises(ReceiveTimeout):
            t.receive()
        t.close()

    def test_final_message_without_newline_delivered(self) -> None:
        code = "import sys; sys.stdout.write('{\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{}}')"
        t = StdioTransport(_python(code), timeout=5)
        t.trace = False
        assert t.receive()["id"] == 1
        t.close()

    def test_malformed_json_skipped(self, capsys: pytest.CaptureFixture[str]) -> None:
        code = "print('not json'); print('{\"jsonrpc\":\"2.0\",\"id\":7,\"result\":{}}')"
        t = StdioTransport(_python(code), timeout=5)
        t.trace = False
        assert t.receive()["id"] == 7
        assert "Malformed JSON" in capsys.readouterr().err
        t.close()

    def test_batch_expanded(self) -> None:
        code = "print('[{\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{}},{\"jsonrpc\":\"2.0\",\"method\":\"n\"}]')"
        t = StdioTransport(_python(code), timeout=5)
        t.trace = False
        assert t.receive()["id"] == 1
        assert t.receive()["method"] == "n"
        assert t.batches_received == 1
        t.close()

    def test_poll_does_not_block(self) -> None:
        t = StdioTransport(_python("import time; time.sleep(30)"), timeout=5)
        t.trace = False
        assert t.poll() == []
        t.close()

    def test_poll_reads_what_came_while_idle_and_says_once_that_the_server_went(self) -> None:
        t = StdioTransport(_python("print('{\"jsonrpc\":\"2.0\",\"method\":\"n\"}', flush=True); input()"), timeout=5)
        t.trace = False
        got: list[Any] = []
        wait_until(lambda: bool(got) or bool(got.extend(t.poll())), 5)
        assert [m["method"] for m in got] == ["n"]
        t.send({"jsonrpc": "2.0", "method": "bye"})

        def gone() -> bool:
            try:
                return t.poll() != []
            except ConnectionClosed:
                return True

        wait_until(gone, 5)
        assert t.poll() == []
        with pytest.raises(ConnectionClosed):
            t.receive()
        t.close()

    def test_a_server_that_never_pauses_does_not_keep_the_prompt(self, capsys: pytest.CaptureFixture[str],
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("mcp_test_driver.protocol._PUMP_SECS", 0.3)
        code = "line = '{\"jsonrpc\":\"2.0\",\"method\":\"n\"}\\n' * 1000\nwhile True: print(line, end='', flush=True)"
        t = StdioTransport(_python(code), timeout=5)
        t.trace = False
        t.receive()
        start = time.monotonic()
        McpSession(t).pump()
        assert time.monotonic() - start < 5
        assert "Messages kept coming for 0.3s" in capsys.readouterr().err
        t.close()

    def test_stderr_is_sanitized_and_printed_by_caller(self, capsys: pytest.CaptureFixture[str]) -> None:
        code = "import sys; sys.stderr.write('\\x1b[31mhello\\n'); sys.stderr.flush()"
        t = StdioTransport(_python(code), timeout=5)
        t.trace = False
        with pytest.raises(ConnectionClosed):
            t.receive()
        err = capsys.readouterr().err
        assert "[server stderr] hello" in err
        assert "\x1b[31m" not in err
        t.close()

    def test_command_not_found(self) -> None:
        with pytest.raises(TransportError, match="Command not found"):
            StdioTransport(["/nonexistent/mcp-server-xyz"])

    def test_send_after_exit(self) -> None:
        t = StdioTransport(_python("pass"), timeout=5)
        t.trace = False
        t._proc.wait()  # type: ignore[union-attr]
        with pytest.raises((ConnectionClosed, TransportError)):
            for _ in range(50):  # the pipe may buffer the first writes
                t.send(_req(1))
        t.close()

    def test_close_idempotent_and_reconnect(self, fake_stdio) -> None:  # noqa: ANN001
        t = self._start(fake_stdio, {})
        first = t.pid
        t.reconnect()
        assert t.pid is not None and t.pid != first
        t.close()
        t.close()

    def test_trace(self, fake_stdio, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: ANN001
        t = self._start(fake_stdio, {"mode": "handshake", "on_unknown_pre_init": "error"})
        t.trace = True
        t.send(_req(1, "tools/list"))
        t.receive()
        err = capsys.readouterr().err
        assert ">>>" in err and "<<<" in err
        t.close()


class TestSseParser:
    def _events(self, raw: bytes) -> tuple[list, SseParser]:
        parser = SseParser(1 << 20)
        return list(iter_events(raw.splitlines(keepends=True), parser)), parser

    def test_single_event(self) -> None:
        evs, _ = self._events(b"event: message\ndata: {\"a\":1}\n\n")
        assert [(e.event, e.data) for e in evs] == [("message", '{"a":1}')]

    def test_default_event_type_and_no_space(self) -> None:
        evs, _ = self._events(b"data:{\"a\":1}\n\n")
        assert evs[0].event == "message" and evs[0].data == '{"a":1}'

    def test_multiline_data(self) -> None:
        evs, _ = self._events(b"data: {\"a\":\ndata: 1}\n\n")
        assert json.loads(evs[0].data) == {"a": 1}

    def test_comments_ignored(self) -> None:
        evs, _ = self._events(b": keepalive\n\ndata: x\n\n")
        assert [e.data for e in evs] == ["x"]

    def test_priming_event_sets_id_without_dispatch(self) -> None:
        evs, p = self._events(b"id: abc\ndata:\n\nretry: 1500\n\n")
        assert evs == []
        assert p.primed and p.last_event_id == "abc" and p.retry_ms == 1500

    def test_priming_does_not_leak_into_next_event(self) -> None:
        evs, _ = self._events(b"id: p\ndata:\n\ndata: real\n\n")
        assert [e.data for e in evs] == ["real"]

    def test_ids_persist(self) -> None:
        evs, p = self._events(b"id: 1\ndata: a\n\ndata: b\n\n")
        assert evs[0].id == "1" and evs[1].id is None and p.last_event_id == "1"

    def test_trailing_event_without_blank_line(self) -> None:
        evs, _ = self._events(b"data: tail")
        assert [e.data for e in evs] == ["tail"]

    def test_crlf(self) -> None:
        evs, _ = self._events(b"data: x\r\n\r\n")
        assert evs[0].data == "x"


class TestHttpTransport:
    def _t(self, srv) -> HttpTransport:  # noqa: ANN001
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        return t

    def _init(self, version: str = "2025-11-25") -> dict:
        return _req(1, "initialize", {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})

    def test_json_response(self, fake_http) -> None:  # noqa: ANN001
        t = self._t(fake_http({}))
        t.send(self._init())
        assert t.receive()["result"]["serverInfo"]["name"] == "fake-server"

    def test_history_recorded_with_trace_off(self, fake_http) -> None:  # noqa: ANN001
        from mcp_test_driver.tracelog import HISTORY, Message

        t = self._t(fake_http({"http_mode": "sse"}))
        t.send(self._init())
        t.receive()
        kept = [(m.direction, json.loads(m.data or b"").get("id")) for m in HISTORY.entries() if isinstance(m, Message)]
        assert kept == [(">>>", 1), ("<<<", 1)]

    def test_sse_response_carries_all_messages(self, fake_http) -> None:  # noqa: ANN001
        notify = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progressToken": 1, "progress": 1}}
        srv = fake_http({
            "http_mode": "sse",
            "tools": [{"name": "t", "inputSchema": {"type": "object"}}],
            "tool_scripts": {"t": [{"notify": notify}, {"reply": {"content": []}}]},
        })
        t = self._t(srv)
        t.send(self._init())
        t.receive()
        t.send(_req(2, "tools/call", {"name": "t"}))
        assert t.receive()["method"] == "notifications/progress"
        assert t.receive()["id"] == 2
        with pytest.raises(NoPendingMessages):
            t.receive()

    def test_server_request_answered_mid_stream(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({
            "http_mode": "sse",
            "tool_scripts": {"t": [{"request": {"method": "roots/list"}}, {"reply": {}}]},
        })
        t = self._t(srv)
        t.send(self._init())
        t.receive()
        t.send(_req(2, "tools/call", {"name": "t"}))
        req = t.receive()
        assert req["method"] == "roots/list"
        t.send({"jsonrpc": "2.0", "id": req["id"], "result": {"roots": []}})
        resp = t.receive()
        assert resp["id"] == 2
        assert json.loads(resp["result"]["content"][0]["text"])[0]["result"] == {"roots": []}

    def test_session_id_round_trip_and_delete(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({"session_id": "abc123"})
        t = self._t(srv)
        t.send(self._init())
        t.receive()
        assert t.session_id == "abc123"
        t.send(_req(2, "tools/list"))
        t.receive()
        assert srv.headers_for("tools/list")[0]["Mcp-Session-Id"] == "abc123"
        t.close()
        assert any(m == "DELETE" for (m, *_) in srv.requests)

    def test_notification_202(self, fake_http) -> None:  # noqa: ANN001
        t = self._t(fake_http({}))
        t.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert t.last_status == 202
        assert t.poll() == []

    def test_wire_headers(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({"tools": [{"name": "café tool", "inputSchema": {"type": "object"}}]})
        t = self._t(srv)
        t.send(self._init())
        t.receive()
        t.wire.protocol_version = "2026-07-28"
        t.wire.version_header = True
        t.wire.method_headers = True
        t.send(_req(2, "tools/call", {"name": "café tool"}))
        t.receive()
        h = srv.headers_for("tools/call")[0]
        assert h["MCP-Protocol-Version"] == "2026-07-28"
        assert h["Mcp-Method"] == "tools/call"
        assert h["Mcp-Name"] == encode_header_value("café tool")
        assert h["Mcp-Name"].startswith("=?base64?")

    def test_error_status_keeps_jsonrpc_body(self, fake_http) -> None:  # noqa: ANN001
        body = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32022, "message": "Unsupported"}}
        t = self._t(fake_http({"status_for": {"server/discover": [400, body, {}]}}))
        with pytest.raises(HttpStatusError) as ei:
            t.send(_req(1, "server/discover"))
        assert ei.value.status == 400
        assert ei.value.messages[0]["error"]["code"] == -32022

    def test_extra_and_authorization_headers(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({})
        t = HttpTransport(srv.url, extra_headers={"X-Test": "1"})
        t.trace = False
        t.authorization = "Bearer s3cret"
        t.send(self._init())
        t.receive()
        h = srv.headers_for("initialize")[0]
        assert h["X-Test"] == "1" and h["Authorization"] == "Bearer s3cret"

    def test_header_injection_rejected(self) -> None:
        with pytest.raises(ValueError):
            HttpTransport("http://127.0.0.1:1/mcp", extra_headers={"X": "a\r\nInjected: 1"})

    def test_connection_failure(self) -> None:
        t = HttpTransport("http://127.0.0.1:1/mcp", timeout=2)
        t.trace = False
        with pytest.raises(TransportError, match="Connection failed"):
            t.send(_req(1))


class TestHeaderEncoding:
    def test_plain_ascii_unchanged(self) -> None:
        assert encode_header_value("get_weather") == "get_weather"
        assert encode_header_value("file:///a/b.json") == "file:///a/b.json"

    def test_non_ascii_and_sentinel_lookalikes_encoded(self) -> None:
        assert encode_header_value("naïve").startswith("=?base64?")
        assert encode_header_value("=?base64?abc?=").startswith("=?base64?")
        assert encode_header_value(" padded").startswith("=?base64?")


class TestHttpStreams:
    def _init(self, t: HttpTransport) -> None:
        t.send(_req(1, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}))
        t.receive()

    def _scenario(self, **extra: Any) -> dict:
        note = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progressToken": 1, "progress": 1}}
        return {
            "http_mode": "sse", "session_id": "sess", "resumable": True,
            "tools": [{"name": "t", "inputSchema": {"type": "object"}}],
            "tool_scripts": {"t": [{"notify": note}, {"notify": note}, {"reply": {"content": []}}]},
            **extra,
        }

    def test_resumes_with_last_event_id(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http(self._scenario(drop_after=1, sse_retry_ms=10))
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        self._init(t)
        t.send(_req(2, "tools/call", {"name": "t"}))
        assert t.receive()["method"] == "notifications/progress"
        assert t.receive()["method"] == "notifications/progress"
        assert t.receive()["id"] == 2
        gets = [h for (m, _, h, _) in srv.requests if m == "GET"]
        # Stream s1 carried initialize; s2 is the tools/call stream.
        assert gets and gets[0]["Last-Event-ID"] == "s2-1"
        assert gets[0]["Mcp-Session-Id"] == "sess"
        assert t.resumptions == 1
        t.close()

    def test_malformed_event_reported_and_skipped(self, fake_http, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: ANN001
        srv = fake_http(self._scenario(sse_prelude="data: {oops\n\n"))
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        self._init(t)
        t.send(_req(2, "tools/call", {"name": "t"}))
        while t.receive().get("id") != 2:
            pass
        assert "Malformed JSON in SSE event" in capsys.readouterr().err
        t.close()

    def test_no_resume_without_event_ids(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http(self._scenario(drop_after=1, resumable=False))
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        self._init(t)
        t.send(_req(2, "tools/call", {"name": "t"}))
        t.receive()
        with pytest.raises(NoPendingMessages, match="without answering"):
            t.receive()
        t.close()

    def test_unanswered_stream_reported_whichever_stream_ends_last(self, fake_http) -> None:  # noqa: ANN001
        # Reader threads report stream ends in any order.  Force the order that
        # once fell through to "No open response stream": the initialize stream
        # reports its end only after the tools/call stream has ended unanswered.
        class LateInitializeEnd(queue.Queue):
            def put(self, item: Any, block: bool = True, timeout: float | None = None) -> None:
                kind, s, _ = item
                if kind == "end" and s.request_id == 1:
                    time.sleep(0.5)
                super().put(item, block, timeout)

        srv = fake_http(self._scenario(drop_after=1, resumable=False))
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        t._q = LateInitializeEnd()
        self._init(t)
        t.send(_req(2, "tools/call", {"name": "t"}))
        t.receive()
        with pytest.raises(NoPendingMessages, match="tools/call stream without answering"):
            t.receive()
        t.close()

    def test_unanswered_stream_fails_fast_with_get_stream_open(self, fake_http) -> None:  # noqa: ANN001
        # The GET stream never carries a response, so it must not keep us
        # waiting out the timeout for an answer that cannot come.
        srv = fake_http(self._scenario(drop_after=1, resumable=False, get_events=[]))
        t = HttpTransport(srv.url, timeout=5)
        t.trace = False
        self._init(t)
        t.open_listen_stream()
        t.send(_req(2, "tools/call", {"name": "t"}))
        t.receive()
        start = time.monotonic()
        with pytest.raises(NoPendingMessages, match="tools/call stream without answering"):
            t.receive()
        assert time.monotonic() - start < 2
        t.close()

    def test_unanswered_stream_waits_for_another_owed_response(self, fake_http) -> None:  # noqa: ANN001
        # Another request still in flight may be what the caller waits for.
        scen = self._scenario(drop_after=1, resumable=False)
        scen["tools"].append({"name": "slow", "inputSchema": {"type": "object"}})
        scen["tool_scripts"]["slow"] = [{"sleep": 1}, {"reply": {"content": []}}]
        srv = fake_http(scen)
        t = HttpTransport(srv.url, timeout=5)
        t.trace = False
        self._init(t)
        t.send(_req(2, "tools/call", {"name": "slow"}))
        t.send(_req(3, "tools/call", {"name": "t"}))
        got: list[Any] = []
        while not any(m.get("id") == 2 for m in got):  # must not raise for 3 first
            got.append(t.receive())
        with pytest.raises(NoPendingMessages, match="without answering"):
            t.receive()
        t.close()

    def test_poll_reports_an_unanswered_stream(self, fake_http, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: ANN001
        srv = fake_http(self._scenario(drop_after=1, resumable=False))
        t = HttpTransport(srv.url, timeout=5)
        t.trace = False
        self._init(t)
        t.send(_req(2, "tools/call", {"name": "t"}))
        deadline = time.monotonic() + 5
        while "without answering" not in capsys.readouterr().err and time.monotonic() < deadline:
            t.poll()
            time.sleep(0.05)
        assert time.monotonic() < deadline
        t.close()

    def test_no_resume_in_stateless_era(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http(self._scenario(drop_after=1, session_id=None))
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        self._init(t)
        t.wire.sessions = False
        t.send(_req(2, "tools/call", {"name": "t"}))
        t.receive()
        with pytest.raises(NoPendingMessages):
            t.receive()
        t.close()

    def test_priming_event_counted(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http(self._scenario(sse_prelude="id: p-0\ndata:\n\n"))
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        self._init(t)
        t.send(_req(2, "tools/call", {"name": "t"}))
        while t.receive().get("id") != 2:
            pass
        with pytest.raises((NoPendingMessages, ReceiveTimeout)):
            t.receive(timeout=1)
        assert t.primed_streams == 2  # the prelude primes both streams
        t.close()

    def test_get_listening_stream(self, fake_http) -> None:  # noqa: ANN001
        note = {"jsonrpc": "2.0", "method": "notifications/resources/updated", "params": {"uri": "x"}}
        srv = fake_http({**self._scenario(), "get_events": [note]})
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        self._init(t)
        t.open_listen_stream()
        assert t.listening
        assert t.receive(timeout=5)["method"] == "notifications/resources/updated"
        with pytest.raises(ReceiveTimeout):
            t.receive(timeout=0.3)
        t.close_listen_stream()
        assert not t.listening
        t.close()

    def test_get_405(self, fake_http) -> None:  # noqa: ANN001
        t = HttpTransport(fake_http({}).url, timeout=10)
        t.trace = False
        with pytest.raises(HttpStatusError) as ei:
            t.open_listen_stream()
        assert ei.value.status == 405



class TestTraceTruncation:
    def test_whole_message_cut_on_character_boundary(self, capsys: pytest.CaptureFixture[str]) -> None:
        from mcp_test_driver.transport.base import trace_recv, trace_truncated

        # Many short strings, none long on its own: the line as a whole is what is cut.
        msg = {"result": {"tools": [{"name": f"t{i}", "description": "short"} for i in range(50)]}}
        whole = json.dumps(msg)
        with trace_truncated(120):
            trace_recv(msg, "(HTTP 200)")
        assert whole[:120] + f"…[{len(whole) - 120} more octets]  (HTTP 200)" in capsys.readouterr().err
        trace_recv(msg)  # outside the save, the default 1024 applies
        assert whole[:1024] + f"…[{len(whole) - 1024} more octets]" in capsys.readouterr().err

    def test_short_messages_untouched(self, capsys: pytest.CaptureFixture[str]) -> None:
        from mcp_test_driver.transport.base import trace_info, trace_send, trace_truncated

        payload = {"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "ui://a"}}
        with trace_truncated(200):
            trace_send(payload)
            trace_info("HTTP 200 application/json")
        err = capsys.readouterr().err
        assert json.dumps(payload) in err and "more octets" not in err

    def test_multibyte_character_not_split(self, capsys: pytest.CaptureFixture[str]) -> None:
        from mcp_test_driver.transport.base import trace_info, trace_truncated

        with trace_truncated(5):
            trace_info("ab€€")  # 2 + 3 + 3 octets; the second € would be split
        assert "--- ab€…[3 more octets]" in capsys.readouterr().err

    def test_configured_limit(self, capsys: pytest.CaptureFixture[str]) -> None:
        from mcp_test_driver.transport.base import (
            DEFAULT_TRACE_LIMIT, set_trace_limit, trace_limit, trace_recv, trace_truncated)

        msg = {"result": {"text": "a" * 5000}}
        whole = json.dumps(msg)
        try:
            trace_recv(msg)
            assert f"[{len(whole) - DEFAULT_TRACE_LIMIT} more octets]" in capsys.readouterr().err
            set_trace_limit(0)
            trace_recv(msg)
            assert whole in capsys.readouterr().err
            with trace_truncated(200):  # a save still cuts when the general limit is off
                assert trace_limit() == 200
            set_trace_limit(100)
            with trace_truncated(200):  # and the tighter of the two wins
                assert trace_limit() == 100
        finally:
            set_trace_limit(DEFAULT_TRACE_LIMIT)


def test_transport_attributes_are_typed() -> None:
    """A getattr() on a transport hides a typo from ty; use the Transport protocol's
    attributes, or narrow with isinstance for what only one transport has."""
    import re
    from pathlib import Path

    import mcp_test_driver

    src = Path(mcp_test_driver.__file__).parent
    for path in sorted(src.rglob("*.py")):
        for n, line in enumerate(path.read_text().splitlines(), 1):
            assert not re.search(r"getattr\([^,]*transport\b", line), f"{path.relative_to(src)}:{n}: {line.strip()}"
