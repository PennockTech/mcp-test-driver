# Copyright 2026 Phil Pennock — see LICENSE file.

# ruff: noqa: F811  (the make_repl fixture is imported, then named as a parameter)

"""`${...}` in tool arguments: what the server is sent (decision 0026)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.conftest import read_log
from tests.test_repl import ReplFactory, make_repl  # noqa: F401  (fixture)
from tests.test_values import STRUCTURED, TOOLS


def sent(log_path: Path) -> dict[str, Any]:
    """The arguments of the last tools/call the server received."""
    calls = [m for m in read_log(log_path) if m.get("method") == "tools/call"]
    return calls[-1]["params"]["arguments"]


@pytest.fixture
def repl(make_repl: ReplFactory, capsys: pytest.CaptureFixture[str]):  # noqa: ANN201
    r = make_repl({"tools": TOOLS, **STRUCTURED})
    r.handle_line("data")
    r.handle_line("$d := $")
    capsys.readouterr()
    return r


class TestSent:
    @pytest.mark.parametrize("args, want", [
        ("cursor=${.nextCursor}", {"cursor": "c2"}),                 # the hint's own words
        ("cursor=${$.nextCursor}", {"cursor": "c2"}),                # the $ may be written
        ("item=${d.items[0]}", {"item": {"id": 1, "name": "one"}}),  # by value, not text
        ("ids=${1.items[*].id}", {"ids": [1, 2, 3]}),
        ("count=${d.items:length}", {"count": 3}),
        ("name=${d.items[0].name:text}", {"name": "one"}),
        ("whole=${-1}", {"whole": STRUCTURED["tool_scripts"]["data"][0]["reply"]["structuredContent"]}),
        ('text="page ${d.nextCursor} of ${d.items[1].id}"', {"text": "page c2 of 2"}),
        ('text="first: ${d.items[0]}"', {"text": 'first: {"id":1,"name":"one"}'}),
        ("odd=${d[\"odd key\"]}", {"odd": "yes"}),
        ("list=[${d.items[2].id} 9]", {"list": [3, 9]}),
        ("nest={k: ${d.items[0].name}}", {"nest": {"k": "one"}}),
        ('{"cursor": "${.nextCursor}"}', {"cursor": "c2"}),
        ("cost=$5", {"cost": "$5"}),                                 # only the braced form expands
        ("tmpl=$${HOME}", {"tmpl": "${HOME}"}),
        ('tmpl="a $${x} ${d.nextCursor}"', {"tmpl": "a ${x} c2"}),
    ])
    def test_what_the_server_gets(self, repl, log_path: Path, args: str, want: dict[str, Any]) -> None:  # noqa: ANN001
        repl.handle_line(f"echo {args}")
        assert repl.failures == 0
        assert sent(log_path) == want

    def test_resolved_when_the_line_runs(self, repl, log_path: Path) -> None:  # noqa: ANN001
        repl.handle_line("echo text=one")
        repl.handle_line("echo again=${.text}")
        assert sent(log_path) == {"again": "one"}


class TestRefused:
    @pytest.mark.parametrize("args, why", [
        ("x=${nope}", "No variable $nope"),
        ("x=${d.missing}", "has no key 'missing'"),
        ("x=${d.items", "expected } after the reference"),
        ("x=${MCP}", "part of the $MCP tree"),
        ("x=${d:keys}", "it is not sent"),
        ("x=${d.items:text}", "not text; :text takes a string"),
        ("x=${mcpish}", "reserved"),
    ])
    def test_nothing_is_sent(self, repl, log_path: Path, capsys: pytest.CaptureFixture[str],  # noqa: ANN001
                             args: str, why: str) -> None:
        before = len(read_log(log_path))
        repl.handle_line(f"echo {args}")
        message = capsys.readouterr().out
        assert why in message and "In x:" in message
        assert repl.failures == 1
        assert not [m for m in read_log(log_path)[before:] if m.get("method") == "tools/call"]

    def test_names_in_the_message_are_sanitized(self, repl, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: ANN001
        repl.handle_line("echo x=${d.a\x1b[31m}")
        assert "\x1b" not in capsys.readouterr().out


class TestCompletion:
    def test_a_reference_inside_an_argument(self, repl) -> None:  # noqa: ANN001
        from unittest.mock import patch

        from mcp_test_driver.completion import make_completer
        from tests.test_completion import _BufferRL

        def complete(line: str) -> list[str]:
            completer = make_completer(repl.cache.completion)
            text = line.split(" ")[-1]
            got: list[str] = []
            with patch("mcp_test_driver.completion._get_readline", return_value=_BufferRL(line)):
                while (m := completer(text, len(got))) is not None:
                    got.append(m)
            return got

        assert complete("echo cursor=${.next") == ["cursor=${.nextCursor"]
        assert complete("echo item=${d.it") == ["item=${d.items"]
        assert complete("echo item=${$d.it") == ["item=${$d.items"]
        assert complete("echo done=${d.items}") == []
        assert complete("echo lit=$${d.it") == []
