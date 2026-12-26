# Copyright 2026 Phil Pennock — see LICENSE file.

"""Tests for the REPL: cache, command dispatch, banner, help restore."""

from __future__ import annotations

import base64
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from mcp_test_driver.negotiate import ConnectOptions, connect
from mcp_test_driver.net import NetConfig
from mcp_test_driver.protocol import McpSession
from mcp_test_driver.repl import Repl
from mcp_test_driver.transport import HttpTransport, StdioTransport
from tests.conftest import SAMPLE_TOOLS, read_log

ReplFactory = Callable[..., Repl]


@pytest.fixture
def make_repl(fake_stdio, log_path: Path) -> Iterator[ReplFactory]:  # noqa: ANN001
    made: list[Repl] = []

    def make(scenario: dict[str, Any] | None = None, *, initialize: bool = True) -> Repl:
        sc = {"log_path": str(log_path), "tools": SAMPLE_TOOLS, **(scenario or {})}
        t = StdioTransport(fake_stdio(sc), timeout=10)
        t.trace = False
        s = McpSession(t)
        if initialize:
            s.initialize()
        r = Repl(s)
        made.append(r)
        return r

    yield make
    for r in made:
        r.session.transport.close()


class TestSessionCache:
    def test_tools_always_fetched(self, make_repl: ReplFactory) -> None:
        r = make_repl({"capabilities": {}})
        assert [t["name"] for t in r.cache.tools] == ["echo"]
        assert "echo" in r.cache.completion.tool_names
        # Answering tools/list without the capability is worth flagging.
        assert any(f.code == "tools-without-capability" for f in r.session.findings)

    def test_advertised_lists_fetched(self, make_repl: ReplFactory) -> None:
        r = make_repl({
            "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
            "resources": [{"uri": "file:///a.txt", "name": "a"}],
            "prompts": [{"name": "greet"}],
        })
        assert r.cache.resources[0]["uri"] == "file:///a.txt"
        assert r.cache.completion.resource_uris == ["file:///a.txt"]
        assert r.cache.completion.prompt_names == ["greet"]
        assert "templates" in r.cache.lists

    def test_unadvertised_lists_not_fetched_until_asked(self, make_repl: ReplFactory, log_path: Path,
                                                         capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"capabilities": {"tools": {}}, "prompts": [{"name": "p"}]})
        assert "prompts" not in r.cache.lists
        assert not any(m.get("method") == "prompts/list" for m in read_log(log_path))
        r.handle_line("/prompts")
        out = capsys.readouterr().out
        assert "does not advertise 'prompts'; asking anyway" in out
        assert "p" in out

    def test_list_changed_refreshes(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        note = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
        r = make_repl({"tool_scripts": {"echo": [{"notify": note}, {"reply": {"content": []}}]}})
        r.handle_line("echo")
        assert "tools" in r.cache.stale
        r.before_prompt()
        assert not r.cache.stale
        assert "lists refreshed" in capsys.readouterr().out


class TestCommands:
    def test_tool_invocation_and_render(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line("echo text=hi mode=loud")
        out = capsys.readouterr().out
        assert '"text": "hi"' in out and '"mode": "loud"' in out
        assert r.last_response is not None

    def test_unknown_tool(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line("nope")
        assert "Unknown tool 'nope'" in capsys.readouterr().out

    def test_tool_called_by_real_name(self, make_repl: ReplFactory, log_path: Path) -> None:
        r = make_repl({"tools": [{"name": "two words", "inputSchema": {"type": "object"}}]})
        r.handle_line("two_words")
        calls = [m for m in read_log(log_path) if m.get("method") == "tools/call"]
        assert calls[0]["params"]["name"] == "two words"

    def test_unknown_command(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        assert r.handle_line("/bogus") is True
        assert "Unknown command" in capsys.readouterr().out

    def test_quit(self, make_repl: ReplFactory) -> None:
        r = make_repl()
        assert r.handle_line("/quit") is False
        assert r.handle_line("/q") is False

    def test_list_shows_title_and_hints(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"tools": [{"name": "t", "title": "Tee", "annotations": {"readOnlyHint": True},
                                  "inputSchema": {"type": "object"}}]})
        r.handle_line("/list")
        out = capsys.readouterr().out
        assert "t (Tee)" in out and "read-only" in out

    def test_describe_shows_output_schema(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"tools": [{"name": "t", "inputSchema": {"type": "object"},
                                  "outputSchema": {"type": "object", "properties": {"n": {"type": "number"}}}}]})
        r.handle_line("/describe t")
        assert "Output schema" in capsys.readouterr().out and r.failures == 0

    def test_describe_unknown_tool_fails_but_help_does_not(self, make_repl: ReplFactory,
                                                           capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        for failures, line in enumerate(("/help /describe nope", "/describe nope")):
            r.handle_line(line)
            assert "Unknown tool: nope" in capsys.readouterr().out and r.failures == failures

    def test_prompt_arguments_are_strings(self, make_repl: ReplFactory, log_path: Path) -> None:
        r = make_repl({"prompts": [{"name": "greet"}]})
        r.handle_line("/prompt greet n=42 flag=true")
        req = [m for m in read_log(log_path) if m.get("method") == "prompts/get"][0]
        assert req["params"]["arguments"] == {"n": "42", "flag": "true"}

    def test_complete_command(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"completions": ["alice", "bob"]})
        r.handle_line("/complete prompt greet who=a")
        assert "alice" in capsys.readouterr().out

    def test_read_resource(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"resource_contents": {"file:///a": [{"uri": "file:///a", "text": "hello"}]}})
        r.handle_line("/read file:///a")
        assert "hello" in capsys.readouterr().out
        r.handle_line("/read file:///missing")
        assert "Resource not found" in capsys.readouterr().out

    def test_resource_list_and_hidden_alias(self, make_repl: ReplFactory,
                                            capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"capabilities": {"tools": {}, "resources": {}},
                       "resources": [{"uri": "file:///a.txt", "name": "a"}]})
        for line in ("/resource", "/resource list", "/lr", "/resources"):
            r.handle_line(line)
            assert "file:///a.txt" in capsys.readouterr().out, line
        r.handle_line("/help")
        out = capsys.readouterr().out
        assert "/resource" in out and "/resources" not in out

    def test_resource_save(self, make_repl: ReplFactory, tmp_path: Path,
                           capsys: pytest.CaptureFixture[str]) -> None:
        blob = bytes(range(256))
        r = make_repl({"resource_contents": {
            "file:///a": [{"uri": "file:///a", "mimeType": "text/plain", "text": "héllo"}],
            "file:///b": [{"uri": "file:///b", "blob": base64.b64encode(blob).decode()}],
            "file:///bad": [{"uri": "file:///bad", "blob": "not base64!"}],
            "file:///dir": [{"uri": "file:///dir/x", "text": "x"}, {"uri": "file:///dir", "text": "me"},
                            {"uri": "file:///dir/y", "text": "y"}],
        }})
        out = tmp_path / "a.txt"
        r.handle_line(f"/resource save file:///a {out}")
        assert out.read_bytes() == "héllo".encode()
        out.write_text("mine")
        r.handle_line(f"/resource save file:///a {out}")
        assert "already exists" in capsys.readouterr().out and out.read_text() == "mine"
        target = tmp_path / "target"
        target.write_text("keep")
        out.unlink()
        out.symlink_to(target)
        r.handle_line(f"/resource save -f file:///a {out}")
        assert not out.is_symlink() and out.read_text() == "héllo" and target.read_text() == "keep"
        r.handle_line(f"/resources save file:///b {tmp_path / 'b.bin'}")
        assert (tmp_path / "b.bin").read_bytes() == blob
        capsys.readouterr()
        r.handle_line(f"/resource save file:///bad {tmp_path / 'bad'}")
        assert "not valid base64" in capsys.readouterr().out and not (tmp_path / "bad").exists()
        r.handle_line(f"/resource save file:///dir {tmp_path / 'dir'}")
        assert (tmp_path / "dir").read_text() == "me" and "3 parts" in capsys.readouterr().out
        r.handle_line(f"/resource save file:///missing {tmp_path / 'm'}")
        assert "Resource not found" in capsys.readouterr().out and not (tmp_path / "m").exists()
        r.handle_line("/resource save file:///a")
        assert "Usage" in capsys.readouterr().out

    def test_resource_save_by_name(self, make_repl: ReplFactory, tmp_path: Path,
                                   capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({
            "capabilities": {"tools": {}, "resources": {}},
            "resources": [{"uri": "ui://s/get-me", "name": "get_me_ui"},
                          {"uri": "file:///one", "name": "dup"}, {"uri": "file:///two", "name": "dup"},
                          {"uri": "file:///shadow", "name": "ui://s/get-me"}],
            "resource_contents": {"ui://s/get-me": [{"uri": "ui://s/get-me", "text": "me"}],
                                  "file:///one": [{"uri": "file:///one", "text": "1"}],
                                  "file:///shadow": [{"uri": "file:///shadow", "text": "shadow"}]},
        })
        r.handle_line(f"/resource save get_me_ui {tmp_path / 'a'}")
        assert (tmp_path / "a").read_text() == "me"
        r.handle_line(f"/resource save ui://s/get-me {tmp_path / 'b'}")
        assert (tmp_path / "b").read_text() == "me"  # a listed URI beats a name that looks like it
        capsys.readouterr()
        r.handle_line(f"/resource save dup {tmp_path / 'c'}")
        out = capsys.readouterr().out
        assert "2 resources are named 'dup'" in out and "file:///two" in out and not (tmp_path / "c").exists()
        r.handle_line(f"/resource save file:///one {tmp_path / 'd'}")
        assert (tmp_path / "d").read_text() == "1"

    def test_result_list_and_save(self, make_repl: ReplFactory, tmp_path: Path,
                                  capsys: pytest.CaptureFixture[str]) -> None:
        png = b"\x89PNG\r\n\x1a\n"
        reply = {"content": [
            {"type": "text", "text": "hi"},
            {"type": "image", "mimeType": "image/png", "data": base64.b64encode(png).decode()},
            {"type": "resource", "resource": {"uri": "ui://app/page.html", "text": "<link href=style.css>"}},
            {"type": "resource", "resource": {"uri": "ui://app/style.css", "text": "p{}"}},
            {"type": "resource_link", "uri": "file:///elsewhere"},
        ]}
        r = make_repl({"tool_scripts": {"echo": [{"reply": reply}]}})
        r.handle_line("/result blocks")
        assert "No response yet" in capsys.readouterr().out
        r.handle_line("echo")
        capsys.readouterr()
        r.handle_line("/result")
        assert '"ui://app/style.css"' in capsys.readouterr().out
        r.handle_line("/result blocks")
        out = capsys.readouterr().out
        assert "→ 01-image.png" in out and "→ page.html" in out and "file:///elsewhere" in out
        r.handle_line("/result show")
        out = capsys.readouterr().out
        assert "hi" in out and "[image image/png" in out and "[link]" in out
        r.handle_line("/result show 2")  # blocks count from 0
        out = capsys.readouterr().out
        assert "ui://app/page.html" in out and "hi" not in out
        r.handle_line("/result show -1")  # and back from the last
        assert "[link]" in capsys.readouterr().out
        r.handle_line("/result show 5")
        assert "blocks 0 to 4" in capsys.readouterr().out
        r.handle_line(f"/result save 1 {tmp_path / 'i.png'}")
        assert (tmp_path / "i.png").read_bytes() == png
        r.handle_line(f"/result save 4 {tmp_path / 'link'}")
        assert "nothing to save" in capsys.readouterr().out and not (tmp_path / "link").exists()
        r.handle_line(f"/result save 9 {tmp_path / 'nine'}")
        assert "blocks 0 to 4" in capsys.readouterr().out
        r.handle_line(f"/result save all:dir {tmp_path / 'd'}")
        assert sorted(p.name for p in (tmp_path / "d").iterdir()) == [
            "00-text.txt", "01-image.png", "manifest.json", "page.html", "style.css"]
        assert (tmp_path / "d" / "style.css").read_text() == "p{}"
        r.handle_line(f"/result save all:dir {tmp_path / 'd'}")
        assert "already exists" in capsys.readouterr().out
        (tmp_path / "d" / "style.css").write_text("mine")
        r.handle_line(f"/result save -f all:dir {tmp_path / 'd'}")  # -f writes into it, as for every save
        assert "Wrote 5 files under" in capsys.readouterr().out
        assert (tmp_path / "d" / "style.css").read_text() == "p{}"
        (tmp_path / "f").symlink_to(tmp_path / "d")
        r.handle_line(f"/result save all:dir {tmp_path / 'f'}")
        assert "already exists" in capsys.readouterr().out
        r.handle_line(f"/result save all:zip {tmp_path / 'r.zip'}")
        with zipfile.ZipFile(tmp_path / "r.zip") as z:
            assert z.read("01-image.png") == png and "manifest.json" in z.namelist()
        r.handle_line(f"/result save all:zip {tmp_path / 'r.zip'}")
        assert "already exists" in capsys.readouterr().out
        r.handle_line(f"/result save -f all:zip {tmp_path / 'r.zip'}")
        assert "Wrote 4 blocks" in capsys.readouterr().out
        r.handle_line("/help")
        out = capsys.readouterr().out
        assert "/result" in out and "/last" not in out

    def test_every_shown_reply_is_the_last_response(self, make_repl: ReplFactory) -> None:
        r = make_repl({"completions": ["alpha"], "prompts": [{"name": "p", "arguments": [{"name": "x"}]}]})
        for line, method in [("/ping", None), ("/complete prompt p x=a", "completion/complete"),
                             ("/subscribe file:///a", None), ("/loglevel --rpc info", None),
                             ('/raw {"jsonrpc":"2.0","id":900,"method":"ping"}', None)]:
            r.last_response = None
            r.handle_line(line)
            assert r.last_response is not None and "result" in r.last_response, line
            if method == "completion/complete":
                assert r.last_response["result"]["completion"]["values"] == ["alpha"]
        assert r.last_response["id"] == 900

    def test_result_show_read_and_structured(self, make_repl: ReplFactory,
                                             capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"resource_contents": {"file:///a": [{"uri": "file:///a", "text": '{"k": [1, 2]}'}]},
                       "tool_scripts": {"echo": [{"reply": {"content": [], "structuredContent": {"n": 1}}}]}})
        r.handle_line("/read file:///a")
        capsys.readouterr()
        r.handle_line("/result show 0")
        out = capsys.readouterr().out
        assert "file:///a" in out and '"k": [' in out  # JSON text is pretty-printed, as when first shown
        r.handle_line("echo")
        capsys.readouterr()
        r.handle_line("/result show 0")
        assert '"n": 1' in capsys.readouterr().out

    def test_send_and_notify(self, make_repl: ReplFactory, log_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line('/send tools/call {"name": "echo", "arguments": {"x": 1}}')
        assert '"x": 1' in capsys.readouterr().out
        r.handle_line("/notify notifications/custom a=1")
        r.handle_line("/ping")
        assert any(m.get("method") == "notifications/custom" for m in read_log(log_path))

    def test_raw_json_and_garbage(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line('/raw {"jsonrpc":"2.0","id":"r1","method":"ping"}')
        out = capsys.readouterr().out
        assert "response id=r1" in out
        r.handle_line("/raw }{ not json")
        assert "-32700" in capsys.readouterr().out

    def test_meta_and_header(self, make_repl: ReplFactory, log_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line("/meta com.example/k=v")
        r.handle_line("/ping")
        ping = [m for m in read_log(log_path) if m.get("method") == "ping"][-1]
        assert ping["params"]["_meta"]["com.example/k"] == "v"
        r.handle_line("/meta clear")
        r.handle_line("/header X-Test: 1")
        assert "X-Test: 1" in capsys.readouterr().out
        r.handle_line("/header bad")
        assert "Usage" in capsys.readouterr().out

    def test_loglevel(self, make_repl: ReplFactory, log_path: Path) -> None:
        r = make_repl()
        r.handle_line("/loglevel warning")
        assert any(m.get("method") == "logging/setLevel" for m in read_log(log_path))
        r.session.state.era = "stateless"
        r.handle_line("/loglevel debug")
        assert r.session.log_level == "debug"

    def test_roots_add_sends_list_changed(self, make_repl: ReplFactory, tmp_path: Path, log_path: Path) -> None:
        base = tmp_path / "base"
        (base / "sub").mkdir(parents=True)
        r = make_repl(initialize=False)
        r.session.enable_roots(base)
        r.session.initialize()
        r.handle_line(f"/roots add {base / 'sub'}")
        r.handle_line("/ping")
        assert any(m.get("method") == "notifications/roots/list_changed" for m in read_log(log_path))

    def test_info_and_findings(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"tools": [{"name": "bad name", "inputSchema": {"type": "object"}}]})
        r.handle_line("/info")
        out = capsys.readouterr().out
        assert "Connection" in out and "Server capabilities" in out and "SEP-986" in out
        r.handle_line("/findings")
        assert "SEP-986" in capsys.readouterr().out
        r.handle_line("/last")  # the hidden alias of /result

    def test_client_capability_commands(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line("/elicitation on form,url")
        r.handle_line("/sampling on")
        r.handle_line("/progress on")
        caps = r.session.client_capabilities()
        assert caps["elicitation"] == {"form": {}, "url": {}} and caps["sampling"] == {}
        assert r.session.progress
        r.handle_line("/elicitation on bogus")
        assert "form and/or url" in capsys.readouterr().out
        r.handle_line("/elicitation off")
        r.handle_line("/sampling off")
        assert r.session.client_capabilities() == {}
        r.handle_line("/client")
        assert "per-request" in capsys.readouterr().out

    def test_bare_on_off_commands_show_state(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line("/trace on")
        assert r.session.transport.trace
        for line in ("/trace", "/progress", "/otel", "/sampling", "/elicitation", "/loglevel"):
            r.handle_line(line)
        out = capsys.readouterr().out
        assert r.session.transport.trace and not r.session.progress and not r.session.otel  # nothing toggled
        assert "Protocol tracing on." in out and "Traced messages are" in out and "Progress tokens off." in out
        assert "Per-request log level: (none)" in out and r.failures == 0
        r.handle_line("/trace OFF")
        assert not r.session.transport.trace
        r.handle_line("/otel maybe")
        assert "Expected on or off, not 'maybe'" in capsys.readouterr().out and r.failures == 1

    def test_trace_limit(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        from mcp_test_driver.transport.base import DEFAULT_TRACE_LIMIT, set_trace_limit, trace_limit

        r = make_repl()
        try:
            r.handle_line("/trace limit")
            assert f"past {DEFAULT_TRACE_LIMIT} octets" in capsys.readouterr().out
            r.handle_line("/trace limit 300")
            assert trace_limit() == 300 and r.session.transport.trace is not None
            r.handle_line("/trace limit off")
            assert trace_limit() is None and "shown whole" in capsys.readouterr().out
            r.handle_line("/trace limit lots")
            assert "Usage" in capsys.readouterr().out and trace_limit() is None
        finally:
            set_trace_limit(DEFAULT_TRACE_LIMIT)

    def test_trace_history_list_show_save(self, make_repl: ReplFactory, tmp_path: Path,
                                          capsys: pytest.CaptureFixture[str]) -> None:
        import json

        uri = "file:///big.json"
        big = "é" * 3000 + "end"
        r = make_repl({"resource_contents": {uri: [{"uri": uri, "text": big}]}})
        assert not r.session.transport.trace  # recorded even with tracing off
        r.handle_line(f"/read {uri}")
        capsys.readouterr()
        r.handle_line("/trace list -w 100 2")
        out = capsys.readouterr().out.splitlines()
        assert out[0] == f"# /read {uri}"
        assert ">>> " in out[1] and "resources/read" in out[1]
        assert "<<< " in out[2] and len(out[2]) == 100 and out[2].endswith("KiB]")
        r.handle_line("/trace list -w 200 1")
        assert '"text":"\\u00e9\\u00e9' in capsys.readouterr().out  # escaped, as the live trace shows it
        r.handle_line("/trace list")  # no tty: 160 columns, everything since connecting
        out = capsys.readouterr().out.splitlines()
        assert all(len(line) <= 160 for line in out) and any("initialize" in line for line in out)
        assert not any(line.startswith("# /trace") for line in out)  # reading the history is not recorded

        r.handle_line("/trace show -1")
        shown = capsys.readouterr().out
        assert "more octets]" in shown
        r.handle_line("/trace show --limit=0 -1")
        assert "end" in capsys.readouterr().out

        out_file = tmp_path / "msg.json"
        r.handle_line(f"/trace save -1 {out_file}")
        saved = json.loads(out_file.read_text(encoding="utf-8"))
        assert saved["result"]["contents"][0]["text"] == big  # whole, whatever the limits
        assert "é" in out_file.read_text(encoding="utf-8")  # UTF-8, not escapes
        assert out_file.read_bytes().endswith(b"}\n") and out_file.read_bytes().count(b"\n") == 1
        r.handle_line(f"/trace save -1 {out_file}")
        assert "already exists" in capsys.readouterr().out
        r.handle_line(f"/trace save -f -2 {out_file}")
        assert json.loads(out_file.read_text())["method"] == "resources/read"

    def test_trace_history_errors_and_keep(self, make_repl: ReplFactory, tmp_path: Path,
                                           capsys: pytest.CaptureFixture[str]) -> None:
        from mcp_test_driver.tracelog import HISTORY

        r = make_repl()
        r.handle_line("/trace save 9999 x.json")
        assert "numbered 0 to" in capsys.readouterr().out
        r.handle_line("/trace save 1")
        assert "Usage" in capsys.readouterr().out
        r.handle_line("/trace list -w")
        assert "Usage" in capsys.readouterr().out
        r.handle_line("/trace bogus")
        assert "Expected on or off, not 'bogus'" in capsys.readouterr().out
        r.handle_line("/trace keep 2 1M")
        assert HISTORY.count == 2 and HISTORY.size == 1 << 20 and "up to 2 messages" in capsys.readouterr().out
        r.handle_line("/tools")
        r.handle_line("/trace list")
        assert "dropped from the history" in capsys.readouterr().out
        r.handle_line(f"/trace save 1 {tmp_path / 'gone.json'}")
        assert "dropped from the history" in capsys.readouterr().out
        r.handle_line("/trace keep off")
        assert "off" in capsys.readouterr().out and not HISTORY.enabled
        r.handle_line("/trace list")
        assert "history is off" in capsys.readouterr().out

    def test_reconnect_relaunches(self, make_repl: ReplFactory) -> None:
        r = make_repl()
        pid = r.session.transport.pid  # type: ignore[attr-defined]
        r.handle_line("/reconnect")
        assert r.session.transport.pid != pid  # type: ignore[attr-defined]
        assert r.session.state.initialized

    def test_expired_http_session(self, fake_http, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: ANN001
        srv = fake_http({"tools": SAMPLE_TOOLS, "session_id": "sess"})
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        s = McpSession(t)
        connect(s, ConnectOptions(era="handshake"))
        r = Repl(s)
        srv.scenario["status_for"] = {"tools/call": [404, None, {}]}
        assert r.handle_line("echo text=a") is True  # the REPL carries on
        assert "/reconnect" in capsys.readouterr().out
        del srv.scenario["status_for"]
        r.handle_line("/reconnect")
        r.handle_line("echo text=back")
        assert '"text": "back"' in capsys.readouterr().out
        t.close()

    def test_info_instructions_whole_and_changed_on_reconnect(self, fake_http, tmp_path: Path,  # noqa: ANN001
                                                              capfd: pytest.CaptureFixture[str]) -> None:
        text = "".join(f"line {i}\n" for i in range(12)) + "evil \x1b[2J end"
        srv = fake_http({"tools": SAMPLE_TOOLS, "instructions": text})
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        s = McpSession(t)
        connect(s, ConnectOptions(era="handshake"))
        r = Repl(s)
        capfd.readouterr()
        r.handle_line("/info")
        assert "5 more lines; /info instructions shows them all" in capfd.readouterr().out
        r.handle_line("/info instructions")
        shown = capfd.readouterr().out
        assert "line 0" in shown and "line 11" in shown and "\x1b" not in shown and "end" in shown
        r.handle_line(f"/info instructions | cat > {tmp_path / 'i.txt'}")
        assert (tmp_path / "i.txt").read_text().startswith("line 0\nline 1\n")  # plain text, not JSON
        r.handle_line("/reconnect")
        assert "changed" not in capfd.readouterr().out
        srv.scenario["instructions"] = "new rules"
        srv.scenario["capabilities"] = {"tools": {}, "logging": {}}
        r.handle_line("/reconnect")
        out = capfd.readouterr().out
        assert "instructions and capabilities changed" in out and "/info instructions" in out
        r.handle_line("/info instructions")
        assert capfd.readouterr().out == "new rules\n"
        del srv.scenario["instructions"]
        r.handle_line("/reconnect")
        r.handle_line("/info instructions")
        assert "The server sent no instructions." in capfd.readouterr().out
        r.handle_line("/info instructions | cat")
        assert r.failures == 1
        t.close()

    def test_reconnect_resolve_forgets_pins(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.net = NetConfig.from_env({})
        r.net.pins.pin("mcp.example.test", "192.0.2.1")
        r.handle_line("/reconnect resolve")
        assert not r.net.pins.items() and "Forgot pinned DNS answers" in capsys.readouterr().out
        r.handle_line("/reconnect sideways")
        assert "Unknown /reconnect subcommand 'sideways'" in capsys.readouterr().out


class TestCmdHelp:
    """/help restores the input buffer (F1 macro) with trailing spaces intact."""

    def test_restore_with_original_rest(self, make_repl: ReplFactory) -> None:
        r = make_repl()
        with patch("mcp_test_driver.completion.schedule_restore_input") as restore:
            r.handle_line("/help echo arg= ")
        restore.assert_called_once_with("echo arg= ")

    def test_no_restore_when_empty(self, make_repl: ReplFactory) -> None:
        r = make_repl()
        with patch("mcp_test_driver.completion.schedule_restore_input") as restore:
            r.handle_line("/help")
            r.handle_line("/help    ")
        restore.assert_not_called()

    def test_context_help(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        with patch("mcp_test_driver.completion.schedule_restore_input"):
            r.handle_line("/help echo mode=")
            assert "enum: loud, quiet" in capsys.readouterr().out
            r.handle_line("/help /describe")
            assert "/describe" in capsys.readouterr().out


class TestReplStartup:
    """Startup banner reflects the active readline library correctly."""

    @pytest.fixture
    def run_once(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]):  # noqa: ANN201
        def run(rl_name: str, rl_version: str) -> str:
            repl = make_repl({"server_info": {"name": "test-srv", "version": "1"}})
            capsys.readouterr()
            with patch("mcp_test_driver.repl.readline_info", return_value=(rl_name, rl_version)):
                with patch("mcp_test_driver.repl.setup_readline"):
                    with patch("builtins.input", side_effect=EOFError):
                        repl.run()
            return capsys.readouterr().out

        return run

    def test_libedit_warning(self, run_once) -> None:  # noqa: ANN001
        out = run_once("libedit", "4.2")
        assert "libedit" in out and "Warning" in out
        assert "tab-completion" in out.lower() and ("F1" in out or "Esc" in out)

    def test_gnu_readline(self, run_once) -> None:  # noqa: ANN001
        out = run_once("readline", "8.3")
        assert "Warning" not in out
        assert "F1" in out and "Esc-h" in out and "Esc-H" not in out
        assert "8.3" in out and "test-srv" in out

    def test_libedit_tab_line_has_no_f1_hint(self, run_once) -> None:  # noqa: ANN001
        out = run_once("libedit", "4.2")
        tab_lines = [line for line in out.splitlines() if "Tab-completion" in line]
        assert tab_lines and all("F1" not in line and "Esc-h" not in line for line in tab_lines)
