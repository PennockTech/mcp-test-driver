# Copyright 2026 Phil Pennock — see LICENSE file.

# ruff: noqa: F811  (the make_repl fixture is imported, then named as a parameter)

"""Results, variables and `$` references, as someone at the prompt uses them (decision 0024)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mcp_test_driver.commands import display_tool_name
from mcp_test_driver.negotiate import ConnectOptions, connect
from mcp_test_driver.protocol import McpSession
from mcp_test_driver.repl import Repl
from mcp_test_driver.transport import HttpTransport
from mcp_test_driver.tracelog import HISTORY
from mcp_test_driver.values import (
    RefError,
    Result,
    ResultStore,
    Values,
    completions,
    hint,
    keys_of,
    parse_ref,
    value_of,
)
from tests.test_repl import ReplFactory, make_repl  # noqa: F401  (fixture)

STRUCTURED = {"tool_scripts": {"data": [{"reply": {
    "content": [{"type": "text", "text": "see structuredContent"}],
    "structuredContent": {"items": [{"id": 1, "name": "one"}, {"id": 2, "name": "two"}, {"id": 3}],
                          "odd key": "yes", "nextCursor": "c2"},
}}]}}
TOOLS = [{"name": "echo", "inputSchema": {"type": "object"}}, {"name": "data", "inputSchema": {"type": "object"}}]


def out(capsys: pytest.CaptureFixture[str]) -> str:
    return capsys.readouterr().out


def resp(result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "result": result}


def received(store: ResultStore, response: dict[str, Any]) -> Result:
    """What the REPL does with a reply: the transport records it, then it becomes a result."""
    HISTORY.record("<<<", response)
    return store.add(response)


class TestKeptInTheTraceHistory:
    """Results live in the trace history, under its one memory budget (decisions 0020, 0024)."""

    def test_the_budget_drops_old_results_but_not_the_newest(self) -> None:
        HISTORY.configure(size=100 * 1024)  # large is 1 KiB or more
        store = ResultStore()
        first = received(store, resp({"structuredContent": {"n": 0}}))
        for n in range(1, 4):
            received(store, resp({"structuredContent": {"big": "x" * 2000, "n": n}}))
        assert store.get(-1).value["n"] == 3  # the newest large one is whole
        with pytest.raises(RefError, match="only the newest large message is kept whole"):
            store.get(2)
        assert store.get(1) is first and first.value == {"n": 0}  # one big reply cannot push out small ones
        assert [r.number for r in store] == [1, 4]

    def test_a_variable_keeps_its_result(self) -> None:
        HISTORY.configure(size=100 * 1024)
        values = Values()
        received(values.results, resp({"structuredContent": {"big": "x" * 2000, "n": 1}}))
        values.assign("keep", values.results.get(-1), "$")
        received(values.results, resp({"structuredContent": {"big": "y" * 2000, "n": 2}}))
        with pytest.raises(RefError):
            values.results.get(1)
        kept = values.variables["keep"].value
        assert isinstance(kept, Result) and kept.value["n"] == 1 and kept.response["id"] == 1

    def test_with_the_history_off_only_the_newest_is_kept(self) -> None:
        HISTORY.configure(count=0)
        store = ResultStore()
        received(store, resp({"structuredContent": {"n": 1}}))
        received(store, resp({"structuredContent": {"n": 2}}))
        assert store.get(-1).value == {"n": 2}
        with pytest.raises(RefError, match="the trace history is off"):
            store.get(1)


class TestValueOfAResult:
    def test_structured_content_first(self) -> None:
        r = resp({"content": [{"type": "text", "text": '{"a": 1}'}], "structuredContent": {"b": 2}})
        assert value_of(r) == {"b": 2}

    def test_json_in_the_only_text_block(self) -> None:
        assert value_of(resp({"content": [{"type": "text", "text": ' [1, 2] '}]})) == [1, 2]
        assert value_of(resp({"contents": [{"uri": "x", "text": '{"r": 1}'}]})) == {"r": 1}

    def test_otherwise_the_result_object(self) -> None:
        plain = resp({"content": [{"type": "text", "text": "hello"}]})
        assert value_of(plain) == plain["result"]
        two = resp({"content": [{"type": "text", "text": "{}"}, {"type": "text", "text": "{}"}]})
        assert value_of(two) == two["result"]

    def test_envelope_mode_and_errors(self) -> None:
        r = resp({"content": [{"type": "text", "text": '{"a": 1}'}]})
        assert value_of(r, "envelope") == r["result"]
        assert value_of({"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "m"}}) == {
            "code": -1, "message": "m"}


class TestReferences:
    def test_shapes_that_parse(self) -> None:
        assert parse_ref("$").base == "latest"
        assert parse_ref("$.a[0]").steps == (("key", "a"), ("index", 0))
        assert parse_ref("$[-1]").steps == (("index", -1),)
        assert parse_ref("$-2").arg == -2 and parse_ref("$12").arg == 12
        assert parse_ref('$x["odd key"][*]:keys').steps == (("key", "odd key"), ("star", None))
        assert parse_ref("$x:raw.result").steps == (("raw", None), ("key", "result"))
        assert parse_ref("$MCP.LATEST").base == "mcp"
        assert parse_ref("$MCP.LATEST:raw").steps == (("key", "LATEST"), ("raw", None))

    @pytest.mark.parametrize("text", ["$x.", "$x[", "$x[a]", "$x:keys.a", '$x["a', "$mcp", "$Mcpthing", "$x y"])
    def test_shapes_that_do_not(self, text: str) -> None:
        with pytest.raises(RefError):
            parse_ref(text)

    def test_numbers_count_from_one_and_back_from_the_newest(self) -> None:
        store = ResultStore(keep=2)
        for n in range(3):
            received(store, resp({"structuredContent": {"n": n}}))
        assert store.get(-1).value == {"n": 2} and store.get(2).value == {"n": 1}
        with pytest.raises(RefError, match="no longer kept; the oldest kept is 2"):
            store.get(1)
        with pytest.raises(RefError, match="numbered 1 to 3"):
            store.get(4)
        with pytest.raises(RefError, match="No results yet"):
            ResultStore().get(-1)


class TestAtThePrompt:
    def test_latest_numbered_and_paths(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"tools": TOOLS, **STRUCTURED})
        r.handle_line("echo text=hi")
        r.handle_line("data")
        out(capsys)
        for line, want in [("$1.text", '"hi"'), ("$-2.text", '"hi"'), ("$.items[1].name", '"two"'),
                           ("$[\"odd key\"]", '"yes"'), ("$.items[-1]", '"id": 3'),
                           ("$.items[*].name", '"one",\n  "two"'), ("$MCP.LATEST.nextCursor", '"c2"'),
                           ("$MCP.RESULTS[1].text", '"hi"'), ("$MCP.LATEST:raw.jsonrpc", '"2.0"'),
                           ("$.items:length", "3"), ("$:length", "3"), ("$.items[1].name:length", "3"),
                           ("$1:length", "1"), ("$.items[*].name:length", "[\n  3,\n  3\n]"),
                           ("$:raw:length", "3"),
("$2:raw.result.content[0].type", '"text"')]:
            r.handle_line(line)
            assert want in out(capsys), line
        assert r.failures == 0

    def test_variables(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"tools": TOOLS, **STRUCTURED})
        r.handle_line("data")
        r.handle_line("$d := $")
        r.handle_line("/let first $d.items[0]")
        r.handle_line("/var set n $first.id")
        r.handle_line("echo text=later")  # $ moves on; the variables do not
        out(capsys)
        r.handle_line("$first.name")
        assert '"one"' in out(capsys)
        r.handle_line("$d:raw.id")  # a variable set to a whole result keeps its response
        assert out(capsys).strip().isdigit()
        r.handle_line("/var")
        listing = out(capsys)
        assert "$d" in listing and "result $1" in listing and "$first" in listing and "$d.items[0]" in listing
        r.handle_line("/var unset first $n")
        assert "Unset $first, $n." in out(capsys)
        r.handle_line("/var")
        assert "$first" not in out(capsys)
        assert r.failures == 0

    @pytest.mark.parametrize("line, why", [
        ("$mcpthing := $", "reserved"),
        ("/var set MCP_X $", "reserved"),
        ("/var set 9lives $", "not a variable name"),
        ("$nope", "No variable $nope"),
        ("$1.missing", "has no key 'missing'"),
        ("$1.text[0]", "not a list"),
        ("$1.text:raw", "$1.text is not a result, so it has no :raw"),
        ("$1:raw:raw", "is not a result, so it has no :raw"),
        ("$1.text:length.x", "is a number, so it has no key 'x'"),
        ("$MCP:length", "is part of the $MCP tree; :length counts"),
        ("$MCP.NOPE", "$MCP has no .NOPE"),
        ("$MCP.RESULTS.x", "Index $MCP.RESULTS by result number"),
        ("$7", "numbered 0 to 1"),
        ("$x := $MCP", "part of the $MCP tree"),
        ("$1.text := $", "not a variable name"),
    ])
    def test_mistakes_are_counted_failures(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str],
                                           line: str, why: str) -> None:
        r = make_repl()
        r.handle_line("echo text=hi")
        out(capsys)
        r.handle_line(line)
        assert why in out(capsys)
        assert r.failures == 1

    def test_keys(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"tools": TOOLS, **STRUCTURED})
        r.handle_line("data")
        out(capsys)
        r.handle_line("$:keys")
        text = out(capsys)
        assert "items" in text and "list" in text and "3 items" in text and "odd key" in text
        r.handle_line("/var keys $.items")
        text = out(capsys)
        assert "[0]..[2]" in text and "object ×3" in text and "keys id, name" in text
        r.handle_line("$MCP:keys")
        assert "LATEST" in out(capsys)

    def test_the_mcp_tree_is_listed_never_dumped(self, make_repl: ReplFactory,
                                                capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line("echo text=hi")
        out(capsys)
        r.handle_line("$MCP")
        text = out(capsys)
        assert "$MCP.LATEST" in text and "$MCP.TOOLS" in text and '"name": "echo"' not in text
        r.handle_line("$MCP.TOOLS[0].name")
        assert '"echo"' in out(capsys)
        r.handle_line("$MCP.URL")  # stdio: no URL
        assert out(capsys).strip() == "null"
        r.handle_line("$MCP.RESULTS")
        assert "$1" in out(capsys)

    def test_result_commands_take_a_reference(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str],
                                              tmp_path: Path) -> None:
        r = make_repl()
        r.handle_line("echo text=first")
        r.handle_line("echo text=second")
        out(capsys)
        r.handle_line("/result $1")
        assert "first" in out(capsys)
        r.handle_line("/result show $1 0")
        assert "first" in out(capsys)
        r.handle_line("/result show 0")  # a bare number is still a block of the last response
        assert "second" in out(capsys)
        r.handle_line("/result blocks $-2")
        assert "00-text.txt  $-2:raw.result.content[0]" in out(capsys)
        r.handle_line("/result blocks")
        assert "$2:raw.result.content[0]" in out(capsys)
        r.handle_line(f"/result save $1 0 {tmp_path / 'one.txt'}")
        assert json.loads((tmp_path / "one.txt").read_text()) == {"text": "first"}
        r.handle_line("/result show $1.text")
        assert "not a result" in out(capsys) and r.failures == 1

    def test_zero_is_the_handshake(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"tools": TOOLS, **STRUCTURED, "server_info": {"name": "srv", "version": "1"}})
        for line, want in [("$0.serverInfo.name", '"srv"'), ("$.serverInfo.name", '"srv"'),  # nothing newer yet
                           ("$-1.serverInfo.name", '"srv"'), ("$MCP.LATEST.serverInfo.name", '"srv"'),
                           ("$MCP.RESULTS[0].serverInfo.name", '"srv"'), ("$0:raw.jsonrpc", '"2.0"')]:
            r.handle_line(line)
            assert want in out(capsys), line
        r.handle_line("echo text=hi")
        r.handle_line("data")
        out(capsys)
        for line, want in [("$.items:length", "3"), ("$MCP.RESULTS[1].text", '"hi"'),
                           ("$MCP.RESULTS[-1].nextCursor", '"c2"'), ("$-3.serverInfo.name", '"srv"')]:
            r.handle_line(line)
            assert want in out(capsys), line
        # A later handshake (/reconnect) replaces $0 and renumbers nothing.
        r.session.state.handshake = {"jsonrpc": "2.0", "id": 99, "result": {"serverInfo": {"name": "again"}}}
        r.handle_line("$0.serverInfo.name")
        assert '"again"' in out(capsys)
        r.handle_line("$1.text")
        assert '"hi"' in out(capsys)
        assert r.failures == 0

    def test_result_list_is_every_result(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"tools": TOOLS, **STRUCTURED})
        r.handle_line("/result list")
        assert "$0    initialize" in out(capsys)  # the handshake, before any command
        r.handle_line("echo text=hi")
        r.handle_line("data")
        out(capsys)
        r.handle_line("/result list")
        listing = out(capsys)
        assert "$1" in listing and "tools/call echo" in listing and "{text: \"hi\"}" in listing
        assert "$2" in listing and "tools/call data" in listing and "items: list[3]" in listing
        r.handle_line("/results")  # the slip does what was meant
        assert out(capsys) == listing
        from mcp_test_driver import commands

        assert "/results" not in commands.all_words()  # hidden: Tab never offers it
        r.handle_line("$MCP.RESULTS")
        assert "tools/call data" in out(capsys)
        r.handle_line("/help /result")
        usage = out(capsys)
        assert "blocks" in usage and "every result" in usage and "/results" not in usage

    def test_var_save(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
        r = make_repl({"tools": TOOLS, **STRUCTURED})
        r.handle_line("data")
        r.handle_line(f"/var save $.items {tmp_path / 'items.json'}")
        r.handle_line(f"/var save $.items[0].name {tmp_path / 'name.txt'}")
        assert json.loads((tmp_path / "items.json").read_text())[2] == {"id": 3}
        assert (tmp_path / "name.txt").read_text() == "one"  # a string is saved as its text
        r.handle_line(f"/var save $.items {tmp_path / 'items.json'}")
        assert "-f" in out(capsys) and r.failures == 1

    def test_hints_only_at_an_interactive_prompt(self, make_repl: ReplFactory,
                                                capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line("echo text=hi")  # as under --exec: no hint
        assert "→ $1" not in out(capsys)
        r.handle_line("/hints off")
        assert "Result hints off." in out(capsys) and r.hints is False


class TestHints:
    def shape(self, result: dict[str, Any], n: int = 7) -> str:
        return hint(Result(n, resp(result), 100), 200)

    def test_json_shape_with_counts(self) -> None:
        line = self.shape({"structuredContent": {"results": [{"character": "a", "name": "b", "hex": "c", "x": 1}],
                                                 "count": 168, "total": 168}})
        assert line == "→ $7  {results: list[1] of {character, name, hex, …}, count: 168, total: 168}"

    def test_text_that_is_not_json(self) -> None:
        assert self.shape({"content": [{"type": "text", "text": "x" * 2048}]}) == "→ $7  text 2.0 KiB"

    def test_one_next_step_from_the_data(self) -> None:
        assert self.shape({"structuredContent": {"nextCursor": "abc"}}).endswith("· next page: ${.nextCursor}")
        png = {"content": [{"type": "text", "text": "hi"}, {"type": "image", "mimeType": "image/png", "data": "AAAA"}]}
        assert self.shape(png).endswith("· /result save $7 1 FILE")
        big = {"structuredContent": {"k": "v" * 3000}}
        assert self.shape(big).endswith("· $7:keys")
        assert "·" not in self.shape({"structuredContent": {"k": 1}})

    def test_cut_to_the_width_keeping_the_step(self) -> None:
        line = hint(Result(3, resp({"structuredContent": {f"key{i}": i for i in range(50)} | {
            "nextCursor": "c"}}), 10), 60)
        assert len(line) <= 60 and line.endswith("…  · next page: ${.nextCursor}")

    def test_server_text_is_sanitized(self) -> None:
        line = self.shape({"structuredContent": {"\x1b]0;pwned\x07evil": "\x1b[31mred"}})
        assert "\x1b" not in line and "evil" in line


class TestCompletion:
    def test_keys_variables_and_the_tree(self, make_repl: ReplFactory) -> None:
        from mcp_test_driver.values import completions

        r = make_repl({"tools": TOOLS, **STRUCTURED})
        r.handle_line("data")
        r.handle_line("$d := $")
        words = dict(completions(r, "$d.it"))
        assert list(words) == ["$d.items"] and "3 items" in words["$d.items"]
        assert [w for w, _ in completions(r, "$d.")] == ["$d.items", '$d["odd key"]', "$d.nextCursor"]
        assert [w for w, _ in completions(r, "$d.items[")][:2] == ["$d.items[0]", "$d.items[1]"]
        assert {w for w, _ in completions(r, "$")} == {"$d", "$MCP", "$-1"}
        assert [w for w, _ in completions(r, "$MCP.L")] == ["$MCP.LATEST"]
        assert completions(r, "$nope.") == []

    def test_modifiers_that_apply(self, make_repl: ReplFactory) -> None:
        from mcp_test_driver.values import completions

        r = make_repl({"tools": TOOLS, **STRUCTURED})
        r.handle_line("data")
        r.handle_line("$d := $")

        def offered(text: str) -> list[str]:
            return [w for w, _ in completions(r, text)]

        assert offered("$1:") == ["$1:raw", "$1:keys", "$1:length"]
        assert offered("$d.items:le") == ["$d.items:length"]
        assert dict(completions(r, "$d.items:le"))["$d.items:length"] == "3 items"
        assert offered("$d.nextCursor:") == ["$d.nextCursor:length", "$d.nextCursor:text"]
        assert offered("$d.items[0].id:") == []  # a number has none
        assert offered("$MCP:") == ["$MCP:keys"]
        assert offered("$1:raw:") == ["$1:raw:keys", "$1:raw:length"]
        assert offered("$1:keys:") == [] and offered("$d.nextCursor:text:") == []
        assert offered('$d["odd:') == []  # inside a quoted key, a colon is part of it


def test_a_tool_cannot_be_named_like_a_reference() -> None:
    assert display_tool_name("$evil") == "evil"


def test_keys_of_a_scalar() -> None:
    assert keys_of("abc") == [{"key": "", "type": "string", "detail": "3 characters"}]
    assert Values().variables == {}


class TestEnvironment:
    def test_one_variable_at_a_time(self, make_repl: ReplFactory, capsys: pytest.CaptureFixture[str],  # noqa: F811
                                    monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("MTD_PLAIN", "plain value")
        monkeypatch.setenv("MTD_SECRET", "hunter2")
        r = make_repl({"tools": TOOLS})
        out(capsys)
        r.handle_line("$MCP.ENV.MTD_PLAIN")
        assert out(capsys).strip() == '"plain value"'
        for line in ("$MCP.ENV", "$MCP.ENV:keys", "$MCP"):  # names, never values
            r.handle_line(line)
            shown = out(capsys)
            assert "hunter2" not in shown and ("MTD_SECRET" in shown or line == "$MCP"), line
        assert ("$MCP.ENV.MTD_SECRET", "environment variable") in completions(r, "$MCP.ENV.MTD_S")
        r.handle_line("echo dir=${MCP.ENV.MTD_PLAIN}/x")
        assert '"dir": "plain value/x"' in out(capsys)
        assert r.failures == 0
        for line, why in [("$MCP.ENV.MTD_NOPE", "$MCP.ENV has no .MTD_NOPE; it is not set"),
                          ("echo d=${MCP.ENV}", "not a value to send"),
                          ("$e := $MCP.ENV", "part of the $MCP tree"),
                          (f"/var save $MCP.ENV {tmp_path / 'e'}", "part of the $MCP tree")]:
            r.handle_line(line)
            assert why in out(capsys), line
        assert not (tmp_path / "e").exists()

    def test_tilde_slash_for_stdio_only(self, make_repl: ReplFactory, fake_http,  # noqa: ANN001, F811
                                        capsys: pytest.CaptureFixture[str]) -> None:
        home = str(Path.home())
        r = make_repl({"tools": TOOLS})
        out(capsys)
        r.handle_line("echo repo=~/.personal")
        shown = out(capsys)
        assert f"~/ is your home directory: repo={home}/.personal" in shown
        assert f'"repo": "{home}/.personal"' in shown
        r.handle_line('echo repo="~/.personal"')
        assert '"repo": "~/.personal"' in out(capsys)
        srv = fake_http({"tools": TOOLS})
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        s = McpSession(t)
        connect(s, ConnectOptions(era="handshake"))
        h = Repl(s)
        out(capsys)
        h.handle_line("echo repo=~/.personal")
        shown = out(capsys)
        assert '"repo": "~/.personal"' in shown and "home directory" not in shown
        t.close()
