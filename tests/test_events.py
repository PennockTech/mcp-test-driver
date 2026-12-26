# Copyright 2026 Phil Pennock — see LICENSE file.

"""Tests for the Events extension: /event, its limits, and sampling."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from mcp_test_driver import events
from mcp_test_driver.completion import make_completer
from mcp_test_driver.events import Sampling, Subscription, id_digest
from mcp_test_driver.protocol import RequestCancelled
from mcp_test_driver.repl import Repl
from mcp_test_driver.tracelog import HISTORY
from tests.conftest import read_log, wait_until
from tests.test_subscriptions import (
    ReplFactory,
    _codes,
    _idle_until,
    http_repl,  # noqa: F401
    make_repl,  # noqa: F401
)

Capsys = pytest.CaptureFixture[str]
SCHEMA = json.loads((Path(__file__).parent.parent / "docs/specs/ext-events/schema.json").read_text())


def _type(name: str, *delivery: str, **more: Any) -> dict[str, Any]:
    return {"name": name, "description": f"What {name} says", "delivery": list(delivery),
            "inputSchema": {"type": "object", "properties": {"level": {"enum": ["low", "high"]}, "q": {}}},
            "payloadSchema": {"type": "object"}, **more}


def _past(n: int, name: str = "beat") -> list[dict[str, Any]]:
    return [{"eventId": f"{name}-{i}", "name": name, "timestamp": "2026-01-01T00:00:00Z", "data": {"n": i}}
            for i in range(n)]


def scenario(**more: Any) -> dict[str, Any]:
    scripts: dict[str, list[dict[str, Any]]] = {
        "one": [{"emit": {"name": "beat"}}],
        "many": [{"emit": {"name": "beat", "count": 37}}],
        "flood": [{"emit": {"name": "beat", "count": 1200}}],
        "big": [{"emit": {"name": "beat", "pad": events.EVENT_OCTETS}}],
        "again": [{"emit": {"name": "beat", "count": 3, "same_id": True}}],
        "warn": [{"event_note": {"method": "error", "params": {"error": {"code": -32603, "message": "hiccup"}}}}],
        "gap": [{"event_note": {"method": "active", "params": {"cursor": "9", "truncated": True, "heartbeatMs": 30000}}}],
        "revoke": [{"event_note": {"method": "terminated",
                                   "params": {"error": {"code": -32024, "message": "no longer allowed"}}}}],
        "hangup": [{"end_subscriptions": "drop"}],
        **more.pop("scripts", {}),
    }
    return {
        "capabilities": {"tools": {}, "extensions": {"io.modelcontextprotocol/events": {}}},
        "events": [_type("beat", "webhook", "push", "poll", title="Heart beat"), _type("slow", "poll"),
                   _type("hook", "webhook")],
        "tools": [{"name": n, "inputSchema": {"type": "object"}} for n in scripts],
        "tool_scripts": {n: [*steps, {"reply": {"content": []}}] for n, steps in scripts.items()},
        **more,
    }


def _settle(r: Repl, n: int) -> None:
    """Wait until subscription 0 has received n events; on stdio they are read before a prompt."""
    if r.session.transport.kind == "http":
        wait_until(lambda: r.events.subscriptions[0].counts.received == n, 5)


def _run(r: Repl, capsys: Capsys, *lines: str) -> str:
    """What some lines print, up to and without the next prompt's output."""
    capsys.readouterr()
    for line in lines:
        r.handle_line(line)
    return capsys.readouterr().out


def _watch_until(r: Repl, capsys: Capsys, text: str) -> str:
    seen = ""

    def shown() -> bool:
        nonlocal seen
        r.handle_line("/event watch 0.3")
        seen += capsys.readouterr().out
        return text in seen

    wait_until(shown, 4)
    return seen


def _numbers(out: str) -> list[int]:
    return [int(n) for n in re.findall(r'\{"n": (\d+)', out)]


class TestSampling:
    @pytest.mark.parametrize(("text", "share"), [("100%", 1.0), ("50%", 0.5), ("2%", 0.02), ("0.02%", 0.0002)])
    def test_keeps_about_that_share(self, text: str, share: float) -> None:
        s, n = Sampling(text), 50_000
        kept = sum(s.keeps(id_digest(f"event-{i}")) for i in range(n))
        assert abs(kept - n * share) <= max(5 * (n * share * (1 - share)) ** 0.5, 1e-9)

    def test_a_smaller_sample_is_part_of_a_larger_one(self) -> None:
        small, large = Sampling("2%"), Sampling("20%")
        ids = [id_digest(str(i)) for i in range(5000)]
        assert {d for d in ids if small.keeps(d)} < {d for d in ids if large.keeps(d)}

    @pytest.mark.parametrize("text", ["2", "0%", "101%", "-1%", "%", "nan%", "inf%", "x%", ""])
    def test_refuses_what_is_not_a_percentage(self, text: str) -> None:
        with pytest.raises(ValueError, match="Expected"):
            Sampling(text)

    def _take(self, sub: Subscription, *ids: Any) -> None:
        for i in ids:
            sub.intake({"eventId": i, "data": {}}, 10, {})

    def test_first_and_nameless_events_are_always_kept(self) -> None:
        sub = Subscription("e", {}, "push", sampling=Sampling("0.0000001%"))
        self._take(sub, *(f"id-{i}" for i in range(100)), None, 7, "")
        assert (sub.counts.received, sub.counts.kept, sub.counts.sampled_out) == (103, 4, 99)
        first = sub.take()
        assert first is not None and first.first and first.occurrence["eventId"] == "id-0"
        assert sub.sampling_line() == "kept 4 of 103 received (sampling 0.0000001%)"

    def test_the_cursor_moves_past_what_is_left_out(self) -> None:
        sub = Subscription("e", {}, "push", sampling=Sampling("0.0000001%"))
        for i in range(5):
            sub.intake({"eventId": f"id-{i}", "cursor": f"c{i}"}, 10, {})
        assert sub.take() is not None
        assert sub.cursor == "c4"

    def test_said_when_subscribing_and_with_the_events(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario())
        out = _run(r, capsys, "/event subscribe --sample=0.0000001% beat")
        assert "Sampling: the first event, then 0.0000001% of them" in out
        r.handle_line("many")
        _settle(r, 37)
        out = _idle_until(r, capsys, "of 37 received")
        assert _numbers(out) == [0] and "(the first event; sampling starts after it)" in out
        assert "event 0: kept 1 of 37 received (sampling 0.0000001%)" in out
        out = _run(r, capsys, "/event unsubscribe 0")
        assert "kept 1 of 37 received (sampling 0.0000001%)" in out
        assert "--cursor=37 --sample=0.0000001% beat" in out


class TestCounts:
    def test_every_event_received_is_counted_once(self) -> None:
        sub = Subscription("e", {}, "push", sampling=Sampling("50%"))
        for i in range(3000):
            sub.intake({"eventId": f"id-{i % 2900}"}, events.EVENT_OCTETS + 1 if i % 100 == 0 else 100, {})
        assert sub.take() is None or sub.counts.shown == 1
        sub.leave_the_rest()
        c = sub.counts
        assert c.received == 3000 == sum((c.shown, c.waiting, c.not_shown, c.dropped, c.too_big, c.repeated, c.sampled_out))
        assert c.waiting == 0 and min(c.not_shown, c.dropped, c.too_big, c.sampled_out) > 0

    def test_the_queue_is_bounded_by_events_and_octets(self) -> None:
        sub = Subscription("e", {}, "push")
        for i in range(events.QUEUE_EVENTS + 5):
            sub.intake({"eventId": str(i)}, 1, {})
        assert (sub.counts.waiting, sub.counts.dropped) == (events.QUEUE_EVENTS, 5)
        sub = Subscription("e", {}, "push")
        for i in range(20):
            sub.intake({"eventId": str(i)}, events.EVENT_OCTETS, {})
        assert (sub.counts.waiting, sub.counts.dropped) == (16, 4)

    def test_only_the_latest_ids_are_remembered(self) -> None:
        sub = Subscription("e", {}, "push")
        for i in range(events.REMEMBERED_IDS + 1):
            sub.intake({"eventId": str(i)}, 1, {})
        for i in (1, 0):
            sub.intake({"eventId": str(i)}, 1, {})
        assert sub.counts.repeated == 1


class TestListing:
    def test_list_and_describe(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario())
        out = _run(r, capsys, "/event")
        assert "beat  Heart beat  by webhook, push, poll" in out and "What slow says" in out
        assert out.count("we do not support webhook delivery yet") == 1
        out = _run(r, capsys, "/event describe beat")
        assert "Arguments:" in out and '"level"' in out and "Data of each event:" in out
        assert "no event type 'nope'" in _run(r, capsys, "/event describe nope")
        assert r.failures == 1

    def test_requests_and_fake_messages_fit_the_schema(self, make_repl: ReplFactory, log_path: Path,  # noqa: F811
                                                       capsys: Capsys) -> None:
        jsonschema = pytest.importorskip("jsonschema")

        def check(what: str, value: Any) -> None:
            jsonschema.validate(value, {**SCHEMA, "$ref": f"#/$defs/{what}"})

        r = make_repl(scenario())
        got: list[dict[str, Any]] = []
        real = events.trace_recv
        with patch.object(events, "trace_recv", lambda m, **kw: (got.append(m), real(m, **kw))):
            r.handle_line("/event subscribe --max-age=60 beat level=low")
            r.handle_line("/event subscribe --via=poll --max-age=60 beat level=low")
            r.handle_line("many")
            _watch_until(r, capsys, '"n": 0}')
        sent = {m["method"]: m for m in read_log(log_path) if str(m.get("method")).startswith("events/")}
        check("ListEventsRequest", sent["events/list"])
        check("PollEventsRequest", sent["events/poll"])
        check("StreamEventsRequest", sent["events/stream"])
        assert sent["events/stream"]["params"]["maxAgeMs"] == 60000
        for m in sent.values():
            caps = m["params"]["_meta"]["io.modelcontextprotocol/clientCapabilities"]
            assert caps["extensions"] == {"io.modelcontextprotocol/events": {}}
        for m in got:
            check({"notifications/events/active": "EventsActiveNotification",
                   "notifications/events/event": "EventNotification"}[m["method"]], m)

    def test_asks_a_server_that_does_not_advertise_it(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario(capabilities={"tools": {}}))
        assert "does not advertise the Events extension; asking anyway" in _run(r, capsys, "/event list")
        out = _run(r, capsys, "/event subscribe nope")
        assert "does not list nope; asking anyway" in out and "Unknown event type: nope" in out
        assert r.failures == 1 and not r.events.subscriptions

    def test_tab_completes_names_and_arguments(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario())
        r.handle_line("/event")

        def tab(line: str) -> list[str]:
            text = "" if line.endswith(" ") else line.split()[-1]

            class Rl:
                def get_line_buffer(self) -> str:
                    return line

                def get_begidx(self) -> int:
                    return len(line) - len(text)

            with patch("mcp_test_driver.completion._get_readline", return_value=Rl()):
                complete = make_completer(r.cache.completion)
                out: list[str] = []
                while (m := complete(text, len(out))) is not None:
                    out.append(m)
                return out

        assert tab("/event sub") == ["subscribe"]
        assert tab("/event subscribe ") == ["beat", "hook", "slow"]
        assert tab("/event subscribe --sample=2% b") == ["beat"]
        assert tab("/event subscribe beat ") == ["level=", "q="]
        assert tab("/event subscribe beat level=h") == ["level=high"]
        r.cache.rebuild_completion()
        assert tab("/event describe s") == ["slow"]


class TestSubscribe:
    def test_push_shows_events_until_unsubscribed(self, make_repl: ReplFactory, log_path: Path, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario())
        out = _run(r, capsys, "/event subscribe beat level=low")
        assert "event 0: subscribed to beat by push, with a heartbeat every 30s." in out
        assert "Limits: 10 events shown before a prompt" in out and "not for connecting systems" in out
        r.handle_line("one")
        out = _idle_until(r, capsys, '{"n": 0}')
        assert "event 0  beat  2026-01-01T00:00:00Z  id beat-0" in out and "not shown" not in out
        out = _run(r, capsys, "/event unsubscribe 0")
        assert "event 0: over: you unsubscribed." in out
        assert 'to go on from there: /event subscribe --via=push --cursor=1 beat {"level": "low"}' in out
        assert not r.session.open_requests and not r.failures
        assert _codes(r) <= {"no-server-info-meta"}
        assert "over already" in _run(r, capsys, "/event unsubscribe -1")
        assert "no event 1" in _run(r, capsys, "/event unsubscribe 1")

    def test_resuming_goes_on_where_it_stopped(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario(event_log={"beat": _past(8)}))
        for via in ("push", "poll"):
            r.handle_line(f"/event subscribe --via={via} --cursor=2 --limit=3 beat")
            out = _idle_until(r, capsys, "to go on from there")
            assert _numbers(out) == [2, 3, 4], via
            assert "over: it kept 3 events (limit: --limit=3)." in out
            again = re.search(r"to go on from there: (.*)", out)
            assert again is not None and "--cursor=5 --limit=3" in again[1]
            r.handle_line(again[1])
            out = _idle_until(r, capsys, "to go on from there")
            assert _numbers(out) == [5, 6, 7], via
        assert not r.failures and not r.session.open_requests

    def test_poll_is_used_when_push_is_not_offered(self, make_repl: ReplFactory, log_path: Path, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario(event_log={"slow": _past(25, "slow")}))
        out = _run(r, capsys, "/event subscribe --cursor=20 slow")
        assert "subscribed to slow by polling" in out
        assert _numbers(_idle_until(r, capsys, '"n": 24')) == [20, 21, 22, 23, 24]
        out = _run(r, capsys, "/event status")
        assert "5 received: 5 shown" in out and "cursor: 25" in out
        assert "events/stream" not in [m.get("method") for m in read_log(log_path)]

    def test_webhook_only_is_refused_unless_told(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario())
        assert "by webhook only, which we do not support yet" in _run(r, capsys, "/event subscribe hook")
        out = _run(r, capsys, "/event subscribe --via=poll hook")
        assert "by webhook only; asking anyway" in out and "subscribed to hook" in out

    def test_refusals_are_failures(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        err = {"code": -32024, "message": "not for you"}
        r = make_repl(scenario(event_errors={"events/poll": err, "events/stream": err}))
        for via in ("push", "poll"):
            assert "not for you" in _run(r, capsys, f"/event subscribe --via={via} beat")
        assert r.failures == 2 and not r.events.subscriptions and not r.session.open_requests

    @pytest.mark.parametrize("words", ["--sample=2 beat", "--sample=0% beat", "--via=webhook beat", "--limit=x beat",
                                       "--limit-size=big beat", "--bogus beat", ""])
    def test_usage_errors(self, make_repl: ReplFactory, capsys: Capsys, words: str) -> None:  # noqa: F811
        r = make_repl(scenario())
        assert "Usage: /event subscribe" in _run(r, capsys, f"/event subscribe {words}")
        assert r.failures == 1

    def test_mcp_param_headers(self, http_repl: Callable[..., Any], capsys: Capsys) -> None:  # noqa: F811
        beat = _type("beat", "push", "poll")
        beat["inputSchema"]["properties"]["q"] = {"type": "string", "x-mcp-header": "Region"}
        r, srv = http_repl(scenario(events=[beat]))
        for via in ("push", "poll"):
            r.handle_line(f"/event subscribe --via={via} beat q=eu")
        for method in ("events/stream", "events/poll"):
            headers = srv.headers_for(method)[0]
            assert (headers["Mcp-Param-Region"], headers["Mcp-Name"]) == ("eu", "beat")


class TestLimitsAreSaid:
    def test_before_a_prompt(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario())
        r.handle_line("/event subscribe beat")
        r.before_prompt()
        r.handle_line("many")
        _settle(r, 37)
        capsys.readouterr()
        r.before_prompt()
        out = capsys.readouterr().out
        assert _numbers(out) == list(range(10))
        assert "event 0: 27 events not shown (limit: 10 before a prompt; /event watch shows up to 20 a second)" in out
        out = _run(r, capsys, "/event status")
        assert "37 received: 10 shown, 27 not shown" in out and "cursor: 37" in out

    def test_in_watch(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario())
        r.handle_line("/event subscribe beat")
        r.handle_line("many")
        _settle(r, 37)
        out = _run(r, capsys, "/event watch 1.3")
        assert _numbers(out) == list(range(20))
        assert "event 0: 17 events not shown (limit: 20 a second in /event watch)" in out

    def test_a_full_queue(self, http_repl: Callable[..., Any], capsys: Capsys) -> None:  # noqa: F811
        r, _ = http_repl(scenario())
        r.handle_line("/event subscribe beat")
        r.handle_line("flood")
        wait_until(lambda: r.events.subscriptions[0].counts.received == 1200, 5)
        capsys.readouterr()
        r.before_prompt()
        out = capsys.readouterr().out
        assert "event 0: 200 events dropped (limit: 1,000 events or 16.0 MiB waiting to be shown)" in out
        assert "event 0: 990 events not shown" in out

    def test_one_big_event(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario())
        r.handle_line("/event subscribe beat")
        r.handle_line("big")
        out = _idle_until(r, capsys, "dropped")
        assert "event 0: 1 event dropped (limit: 1.0 MiB for one event)" in out
        assert "event-too-big" in _codes(r)
        r.handle_line("one")
        assert _numbers(_idle_until(r, capsys, '"n": 1')) == [1]

    def test_long_data_is_cut_and_says_so(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario(scripts={"long": [{"emit": {"name": "beat", "pad": 5000}}]}))
        r.handle_line("/event subscribe beat")
        r.handle_line("long")
        assert re.search(r"xxx…\[\d+ more octets\]", _idle_until(r, capsys, "more octets"))

    def test_the_limits_asked_for(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario(event_log={"beat": _past(30)}))
        out = _run(r, capsys, "/event subscribe --limit-size=300 --cursor=0 beat")
        assert "It ends after 300 octets." in out or r.events.subscriptions[0].stopping
        out = _idle_until(r, capsys, "to go on")
        assert "(limit: --limit-size, 300 octets)" in out
        assert _run(r, capsys, "/event unsubscribe all") == "No subscriptions.\n"
        out = _run(r, capsys, "/event subscribe --limit=0 --limit-size=0 beat")
        assert "It ends after" not in out

    def test_help_and_usage_say_there_are_limits(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        out = " ".join(_run(make_repl(scenario()), capsys, "/help /event").split())
        for said in ("10 events are shown before a prompt", "20 a second", "1,000 events or 16.0 MiB",
                     "do not use it to connect systems", "--sample=2%"):
            assert said in out


class TestWhatServersDo:
    def test_repeats_gaps_and_errors_are_said(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario())
        r.handle_line("/event subscribe beat")
        for tool in ("again", "warn", "gap"):
            r.handle_line(tool)
        out = _idle_until(r, capsys, "skipped events")
        assert "event 0: 2 events left out: the event ID had come before" in out
        assert "event 0: error: hiccup (-32603)" in out
        assert "it could not go back as far as the cursor" in out
        out = _run(r, capsys, "/event status")
        assert "3 received: 1 shown, 2 repeated" in out and "1 error, the last: hiccup" in out
        assert "skipped events 1 time" in out and "cursor: 9" in out

    @pytest.mark.parametrize(("tool", "why"), [("revoke", "the server ended it: no longer allowed (-32024)"),
                                               ("cancelled", "the server cancelled it"),
                                               ("closed", "the server closed it")])
    def test_the_server_ends_it(self, make_repl: ReplFactory, capsys: Capsys, tool: str, why: str) -> None:  # noqa: F811
        r = make_repl(scenario(scripts={"cancelled": [{"end_subscriptions": "cancelled"}],
                                        "closed": [{"end_subscriptions": "result"}]}))
        r.handle_line("/event subscribe beat")
        r.handle_line("one")
        r.handle_line(tool)
        out = _idle_until(r, capsys, "to go on from there")
        assert f"event 0: over: {why}." in out and "--cursor=1 beat" in out
        assert _numbers(out) == [0]
        assert "No subscriptions to watch" in _run(r, capsys, "/event watch 5")

    def test_a_dropped_stream(self, http_repl: Callable[..., Any], capsys: Capsys) -> None:  # noqa: F811
        r, _ = http_repl(scenario())
        r.handle_line("/event subscribe beat")
        r.handle_line("hangup")
        assert "event 0: over: the server closed its stream." in _idle_until(r, capsys, "to go on")

    def test_a_silent_stream_is_dead_after_three_heartbeats(self, http_repl: Callable[..., Any],  # noqa: F811
                                                            capsys: Capsys) -> None:
        r, srv = http_repl(scenario(event_heartbeat_ms=50))
        r.handle_line("/event subscribe beat")
        out = _idle_until(r, capsys, "to go on")
        assert "the server promised a heartbeat every 0.05s" in out
        wait_until(lambda: bool(srv.hung_up), 3)
        assert srv.hung_up

    def test_our_limit_closes_the_stream_at_once(self, http_repl: Callable[..., Any], capsys: Capsys) -> None:  # noqa: F811
        r, srv = http_repl(scenario())
        r.handle_line("/event subscribe --limit=1 beat")
        r.session.call_tool("one", {})
        wait_until(lambda: bool(srv.hung_up), 3)  # though nothing has returned to the prompt
        assert srv.hung_up

    def test_no_cursor_means_no_resuming(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        ev = {**_past(1)[0], "cursor": None}
        r = make_repl(scenario(scripts={"bare": [{"emit": {"name": "beat", "events": [ev]}}]}))
        r.handle_line("/event subscribe beat")
        r.handle_line("bare")
        _idle_until(r, capsys, '"n": 0')
        assert "none can be replayed" in _run(r, capsys, "/event unsubscribe all")

    def test_hostile_text_is_sanitized(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        esc = "\x1b[2J"
        ev = {"eventId": f"i{esc}", "name": f"n{esc}", "timestamp": [esc], "data": {esc: esc}, "cursor": f"c{esc}"}
        r = make_repl(scenario(events=[_type("beat", "push", title=f"t{esc}")],
                               scripts={"evil": [{"emit": {"name": "beat", "events": [ev, 7, {}]}}]}))
        out = _run(r, capsys, "/event", "/event subscribe beat")
        r.handle_line("evil")
        out += _idle_until(r, capsys, "event 0  n")
        out += _run(r, capsys, "/event status", "/event unsubscribe all")
        assert "\x1b[2J" not in out and "cannot be typed at the prompt" in out

    def test_poll_errors_pass_or_end_it(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario())
        r.handle_line("/event subscribe --via=poll beat")
        sub = r.events.subscriptions[0]
        answers = [{"error": {"code": -32603, "message": "busy"}}, {"error": {"code": -32023, "message": "gone"}}]
        with patch.object(r.events, "_ask", lambda *a, **kw: answers.pop(0)):
            for _ in range(2):
                sub.next_poll = 0
                r.before_prompt()
        out = capsys.readouterr().out
        assert "event 0: error: busy (-32603)" in out
        assert "event 0: over: the server refused a poll: gone (-32023)." in out

    def test_polls_keep_the_pace_asked_for(self, make_repl: ReplFactory, log_path: Path, capsys: Capsys) -> None:  # noqa: F811
        def polls() -> int:
            return sum(m.get("method") == "events/poll" for m in read_log(log_path))

        r = make_repl(scenario())
        r.handle_line("/event subscribe --via=poll beat")
        for _ in range(5):
            r.before_prompt()
        assert polls() == 1  # the floor is a second, though the server says 0
        r.events.subscriptions[0].next_poll = 0
        r.handle_line("flood")
        r.before_prompt()
        assert polls() == 11  # hasMore asks again at once, but only for so many pages
        out = capsys.readouterr().out
        assert "990 events not shown" in out
        r.before_prompt()
        assert polls() == 13
        assert "190 events not shown" in capsys.readouterr().out


class TestSession:
    def test_reconnecting_ends_push_but_not_poll(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario())
        r.handle_line("/event subscribe beat")
        r.handle_line("/event subscribe --via=poll beat")
        r.handle_line("/reconnect")
        r.before_prompt()
        out = capsys.readouterr().out
        assert "event 0: over: the connection was restarted." in out
        assert [s.number for s in r.events.active] == [1]
        r.handle_line("/event subscribe beat")  # numbers are never used again
        assert "event 2: subscribed" in capsys.readouterr().out

    def test_closing_says_what_was_open(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario())
        r.handle_line("/event subscribe --sample=5% beat")
        r.events.close()
        out = capsys.readouterr().out
        assert "event 0: over: mcp-test-driver is closing." in out and "(sampling 5%)" in out

    def test_a_dead_server_ends_them_all(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario(scripts={"die": [{"exit": 3}]}))
        if r.session.transport.kind == "http":
            pytest.skip("only a stdio server's connection is one with the server")
        r.handle_line("/event subscribe beat")
        r.handle_line("/event subscribe --via=poll beat")
        r.handle_line("die")
        for s in r.events.subscriptions:
            s.next_poll = 0
        out = _idle_until(r, capsys, "event 1: over")
        assert "event 0: over: " in out and not r.events.active

    def test_features_and_trace(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario())
        assert re.search(r"events\s+yes", _run(r, capsys, "/features"))
        r.handle_line("/event subscribe beat")
        r.session.transport.trace = True
        r.handle_line("many")
        _settle(r, 37)
        event = '<<< {"jsonrpc": "2.0", "method": "notifications/events/event"'
        assert _idle_until(r, capsys, "not shown").count(event) == 10  # the printing limit holds for the trace
        assert len([m for m in HISTORY.entries() if "events/event" in str(m)]) >= 37

    def test_list_changed(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        r = make_repl(scenario(listen_support=["eventsListChanged"], listen_events=[
            {"jsonrpc": "2.0", "method": "notifications/events/list_changed", "params": {}}]))
        r.handle_line("/event")
        assert r.events.types
        r.handle_line("/listen 0.3 events")
        assert r.events.types is None and "unknown-notification" not in _codes(r)


class TestPause:
    @staticmethod
    def _paused_while(r: Repl, count: int, secs: float) -> None:
        """Watch, with `count` events coming during a pause of just over a second."""
        r.handle_line("/event subscribe beat")
        sub, start, sent = r.events.subscriptions[0], time.monotonic(), False

        def tick() -> None:
            nonlocal sent
            if not sent:
                sent = True
                for i in range(count):
                    sub.intake({"eventId": f"p{i}", "name": "beat", "data": {"n": i}}, 50)
            time.sleep(0.05)

        r.events.watch(secs, tick, lambda: time.monotonic() - start < 1.2)

    def test_events_that_waited_are_all_shown(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        self._paused_while(make_repl(scenario()), 45, 4.5)
        out = capsys.readouterr().out
        before, _, after = out.partition("Going on, with 45 events that waited, 20 a second.")
        assert "Paused.  Up to 1,000 events" in before and not _numbers(before)
        assert _numbers(after) == list(range(45))
        assert "not shown" not in after

    def test_what_a_pause_drops_is_said_during_it(self, make_repl: ReplFactory, capsys: Capsys) -> None:  # noqa: F811
        self._paused_while(make_repl(scenario()), 1007, 1.5)
        during = capsys.readouterr().out.partition("Going on")[0]
        assert during.count("event 0: 7 events dropped (limit: 1,000 events") == 1

    def test_a_key_can_stop_a_request(self, make_repl: ReplFactory, log_path: Path) -> None:  # noqa: F811
        r = make_repl(scenario(tools=[{"name": "stuck", "inputSchema": {"type": "object"}}],
                               scripts={"stuck": [{"sleep": 5}]}))

        def stop() -> None:
            raise KeyboardInterrupt

        r.session.while_waiting = stop
        start = time.monotonic()
        with pytest.raises(RequestCancelled):
            r.session.send_request("tools/call", {"name": "stuck", "arguments": {}})
        assert time.monotonic() - start < 3

    def test_nothing_is_polled_during_a_pause(self, make_repl: ReplFactory, log_path: Path,  # noqa: F811
                                              capsys: Capsys) -> None:
        r = make_repl(scenario())
        r.handle_line("/event subscribe --via=poll beat")
        polls = [m for m in read_log(log_path) if m.get("method") == "events/poll"]
        r.events.watch(1.5, lambda: time.sleep(0.05), lambda: True)
        assert [m for m in read_log(log_path) if m.get("method") == "events/poll"] == polls
        r.events.watch(0.3, lambda: time.sleep(0.05), lambda: False)
        assert len([m for m in read_log(log_path) if m.get("method") == "events/poll"]) == len(polls) + 1
