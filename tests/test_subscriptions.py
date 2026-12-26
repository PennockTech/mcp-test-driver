# Copyright 2026 Phil Pennock — see LICENSE file.

"""Tests for requests that stay open: subscriptions/listen, /resource subscribe."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from mcp_test_driver.negotiate import ConnectOptions, connect
from mcp_test_driver.protocol import McpSession
from mcp_test_driver.repl import Repl
from mcp_test_driver.transport import HttpTransport, StdioTransport
from tests.conftest import read_log, wait_until
from tests.fakes.http_server import FakeHttpServer

URI = "file:///a"
STATELESS: dict[str, Any] = {
    "mode": "stateless", "versions": ["2026-07-28"], "http_mode": "sse",
    "tools": [{"name": n, "inputSchema": {"type": "object"}} for n in ("touch", "other", "end", "die")],
    "tool_scripts": {
        "touch": [{"touch": URI}, {"reply": {"content": []}}],
        "other": [{"touch": "file:///b"}, {"reply": {"content": []}}],
    },
}

ReplFactory = Callable[..., Repl]


@pytest.fixture
def http_repl(fake_http: Callable[[dict[str, Any]], FakeHttpServer]) -> Iterator[Callable[..., tuple[Repl, Any]]]:
    made: list[Repl] = []

    def make(scenario: dict[str, Any] | None = None, *, timeout: float = 10) -> tuple[Repl, FakeHttpServer]:
        srv = fake_http({**STATELESS, **(scenario or {})})
        t = HttpTransport(srv.url, timeout=timeout)
        t.trace = False
        s = McpSession(t)
        connect(s, ConnectOptions())
        made.append(Repl(s))
        return made[-1], srv

    yield make
    for r in made:
        r.session.transport.close()


@pytest.fixture(params=["stdio", "http"])
def make_repl(request: pytest.FixtureRequest, fake_stdio: Callable[..., list[str]],
              http_repl: Callable[..., tuple[Repl, Any]], log_path: Path) -> Iterator[ReplFactory]:
    """A REPL on the same scenario over either transport."""
    made: list[Repl] = []

    def make(scenario: dict[str, Any] | None = None) -> Repl:
        full = {**STATELESS, "log_path": str(log_path), **(scenario or {})}
        if request.param == "http":
            return http_repl(full)[0]
        t = StdioTransport(fake_stdio(full), timeout=10)
        t.trace = False
        s = McpSession(t)
        connect(s, ConnectOptions())
        made.append(Repl(s))
        return made[-1]

    yield make
    for r in made:
        r.session.transport.close()


def _codes(r: Repl) -> set[str]:
    return {f.code for f in r.session.findings}


def _idle_until(r: Repl, capsys: pytest.CaptureFixture[str], text: str) -> str:
    """What printing before prompts shows, once it holds `text` or the time is up."""
    seen = ""

    def shown() -> bool:
        nonlocal seen
        r.before_prompt()
        got = capsys.readouterr()
        seen += got.out + got.err
        return text in seen

    wait_until(shown, 3)
    return seen


class TestResourceSubscribe:
    def test_updates_arrive_until_unsubscribed(self, make_repl: ReplFactory, log_path: Path,
                                               capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line(f"/resource subscribe {URI}")
        assert f"Subscribed to {URI}" in capsys.readouterr().out
        listen = [m for m in read_log(log_path) if m.get("method") == "subscriptions/listen"]
        assert [m["params"]["notifications"] for m in listen] == [{"resourceSubscriptions": [URI]}]
        r.handle_line("touch")
        assert f'"uri": "{URI}"' in _idle_until(r, capsys, "resources/updated")
        r.handle_line(f"/resource unsubscribe {URI}")
        assert f"Unsubscribed from {URI}" in capsys.readouterr().out
        assert not r.session.open_requests and not r.failures
        r.handle_line("touch")
        r.handle_line("/listen 0.2")
        assert "resources/updated" not in capsys.readouterr().err
        assert "unmatched-response-id" not in _codes(r)

    def test_old_names_still_work(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        for sub, unsub in (("/subscribe", "/unsubscribe"), ("/sub", "/unsub")):
            r.handle_line(f"{sub} {URI}")
            r.handle_line(f"{unsub} {URI}")
            out = capsys.readouterr().out
            assert f"Subscribed to {URI}" in out and f"Unsubscribed from {URI}" in out
        r.handle_line("/help resources")
        out = capsys.readouterr().out
        assert "/subscribe" not in out and "/unsub" not in out
        assert not r.failures

    def test_each_subscription_ends_alone(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line(f"/resource subscribe {URI}")
        r.handle_line("/resource subscribe file:///b")
        r.handle_line(f"/resource unsubscribe {URI}")
        r.handle_line("/listen 0.1 tools")  # opens and closes a request of its own
        capsys.readouterr()
        r.handle_line("touch")
        r.handle_line("other")
        seen = _idle_until(r, capsys, "resources/updated")
        assert "file:///b" in seen and URI not in seen
        r.handle_line(f"/resource unsubscribe {URI}")
        assert "Subscribed to: file:///b." in capsys.readouterr().out
        assert r.failures == 1

    @pytest.mark.parametrize(("how", "why"), [("result", "the server closed it"),
                                              ("cancelled", "the server cancelled it")])
    def test_server_ends_it(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str], how: str,
                            why: str) -> None:
        r = make_repl({"tool_scripts": {"end": [{"end_subscriptions": how}, {"reply": {"content": []}}]}})
        r.handle_line(f"/resource subscribe {URI}")
        r.handle_line("end")
        assert f"Subscription to {URI} is over: {why}." in _idle_until(r, capsys, "is over")
        assert not r.session.open_requests
        assert "unmatched-response-id" not in _codes(r)

    def test_declined(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"listen_support": ["toolsListChanged"]})
        r.handle_line(f"/resource subscribe {URI}")
        assert f"The server declined to send updates of {URI}" in capsys.readouterr().out
        assert r.failures == 1 and not r.session.open_requests

    def test_reconnect_says_the_subscription_is_over(self, make_repl: ReplFactory,
                                                     capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line(f"/resource subscribe {URI}")
        r.handle_line("/reconnect")
        assert f"Subscription to {URI} is over: the connection was restarted." in capsys.readouterr().out
        assert not r.session.open_requests

    def test_refused(self, http_repl: Callable[..., tuple[Repl, Any]], capsys: pytest.CaptureFixture[str]) -> None:
        err = {"jsonrpc": "2.0", "id": 2, "error": {"code": -32601, "message": "no such method"}}
        r, srv = http_repl()
        err["id"] = r.session._id_seq + 1
        srv.scenario["status_for"] = {"subscriptions/listen": [404, err, {}]}
        r.handle_line(f"/resource subscribe {URI}")
        assert "no such method" in capsys.readouterr().out
        assert r.failures == 1 and not r.session.open_requests
        assert r.last_response == err

    def test_server_process_dies(self, fake_stdio: Callable[..., list[str]],
                                 capsys: pytest.CaptureFixture[str]) -> None:
        t = StdioTransport(fake_stdio({**STATELESS, "tool_scripts": {"die": [{"exit": 3}]}}), timeout=10)
        t.trace = False
        s = McpSession(t)
        connect(s, ConnectOptions())
        r = Repl(s)
        r.handle_line(f"/resource subscribe {URI}")
        r.handle_line("die")
        assert f"Subscription to {URI} is over: Server closed its stdout" in capsys.readouterr().out
        assert not s.open_requests
        t.close()


class TestHttpStream:
    """What only a stream per request can get wrong."""

    def test_unsubscribing_closes_only_its_stream(self, http_repl: Callable[..., tuple[Repl, FakeHttpServer]]) -> None:
        r, srv = http_repl()
        r.handle_line(f"/resource subscribe {URI}")
        r.handle_line("/resource subscribe file:///b")
        first, second = r.session.open_requests
        r.handle_line(f"/resource unsubscribe {URI}")
        assert wait_until(lambda: srv.hung_up)
        assert srv.hung_up == {first} and list(r.session.open_requests) == [second]
        assert not srv.headers_for("notifications/cancelled")

    def test_silence_is_no_fault(self, http_repl: Callable[..., tuple[Repl, FakeHttpServer]],
                                 capsys: pytest.CaptureFixture[str]) -> None:
        r, _ = http_repl({"silent_streams": True}, timeout=0.3)
        r.handle_line(f"/resource subscribe {URI}")
        r.handle_line("/listen 0.8 tools")
        r.handle_line("touch")
        assert "resources/updated" in _idle_until(r, capsys, "resources/updated")
        assert r.session.open_requests and not r.failures

    def test_a_cancelled_call_leaves_it_open(self, http_repl: Callable[..., tuple[Repl, FakeHttpServer]],
                                             capsys: pytest.CaptureFixture[str]) -> None:
        r, _ = http_repl({"tool_scripts": {**STATELESS["tool_scripts"], "end": [{"sleep": 1}, {"reply": {}}]}},
                         timeout=0.3)
        r.handle_line(f"/resource subscribe {URI}")
        r.handle_line("end")  # times out, which cancels it
        assert r.failures == 1
        r.handle_line("touch")
        assert "resources/updated" in _idle_until(r, capsys, "resources/updated")

    def test_an_unanswered_call_still_fails_fast(self, http_repl: Callable[..., tuple[Repl, FakeHttpServer]],
                                                 capsys: pytest.CaptureFixture[str]) -> None:
        r, srv = http_repl()
        r.handle_line(f"/resource subscribe {URI}")
        srv.scenario["drop_after"] = 1
        srv.scenario["tool_scripts"] = {"end": [{"notify": {"jsonrpc": "2.0", "method": "notifications/message",
                                                          "params": {"level": "info", "data": "x"}}}, {"reply": {}}]}
        r.handle_line("end")
        assert "closed the POST tools/call stream without answering" in capsys.readouterr().out
        assert r.session.open_requests

    def test_dropped_stream_is_reported(self, http_repl: Callable[..., tuple[Repl, FakeHttpServer]],
                                        capsys: pytest.CaptureFixture[str]) -> None:
        r, _ = http_repl({"tool_scripts": {"end": [{"end_subscriptions": "drop"}, {"reply": {}}]}})
        r.handle_line(f"/resource subscribe {URI}")
        r.handle_line("end")
        assert "is over: the server closed its stream." in _idle_until(r, capsys, "is over")

    def test_answer_without_a_stream(self, http_repl: Callable[..., tuple[Repl, FakeHttpServer]],
                                     capsys: pytest.CaptureFixture[str]) -> None:
        r, srv = http_repl({"http_mode": "json"})
        r.handle_line(f"/resource subscribe {URI}")
        _idle_until(r, capsys, "is over: the server answered without opening a stream.")
        assert not r.session.open_requests
        srv.scenario["status_for"] = {"subscriptions/listen": [202, None, {}]}
        r.handle_line(f"/resource subscribe {URI}")
        assert f"Not subscribed to {URI}: the server answered without opening a stream." in capsys.readouterr().out

    def test_size_limit_is_per_event(self, http_repl: Callable[..., tuple[Repl, FakeHttpServer]],
                                     monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        monkeypatch.setattr("mcp_test_driver.transport.http.MAX_RESPONSE_BYTES", 1000)
        r, _ = http_repl()
        r.handle_line(f"/resource subscribe {URI}")
        for _ in range(12):  # well over 1000 octets in all
            r.handle_line("touch")
        assert "resources/updated" in _idle_until(r, capsys, "resources/updated")
        assert wait_until(lambda: not r.before_prompt() and len(r.session.open_requests) == 1)

    def test_server_that_never_answers(self, http_repl: Callable[..., tuple[Repl, FakeHttpServer]],
                                       capsys: pytest.CaptureFixture[str]) -> None:
        r, srv = http_repl(timeout=0.3)
        real = srv.mcp.handle

        def stall(msg: Any) -> Any:
            if msg.get("method") == "subscriptions/listen":
                srv.stopping.wait(2)
            return real(msg)

        srv.mcp.handle = stall  # ty: ignore[invalid-assignment]
        r.handle_line(f"/resource subscribe {URI}")
        assert "Server sent nothing for 0.3s" in capsys.readouterr().out
        assert not r.session.open_requests


@pytest.mark.parametrize(("method", "params", "name"), [
    ("events/poll", {"name": "tick"}, "tick"), ("events/stream", {"name": "tick"}, "tick"),
    ("events/subscribe", {"name": "tick"}, "tick"), ("events/unsubscribe", {"name": "tick"}, "tick"),
    ("events/list", {}, None),
])
def test_events_methods_send_mcp_name(http_repl: Callable[..., tuple[Repl, FakeHttpServer]], method: str,
                                      params: dict[str, Any], name: str | None) -> None:
    r, srv = http_repl()
    r.session.send_request(method, params)
    assert srv.headers_for(method)[0].get("Mcp-Name") == name
