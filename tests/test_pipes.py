# Copyright 2026 Phil Pennock — see LICENSE file.

# ruff: noqa: F811  (the make_repl fixture is imported, then named as a parameter)

"""Sending values to outside commands: `$ref | cmd` and `$ref |! cmd` (decision 0024)."""

from __future__ import annotations

import json
import shutil

import pytest

from mcp_test_driver.pipes import Pipe, PipeError, as_json, settle, split
from tests.conftest import read_log
from tests.test_repl import ReplFactory, make_repl  # noqa: F401  (fixture)

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="needs /bin/sh")


class TestSplit:
    def test_at_the_first_bar_outside_quotes_and_brackets(self) -> None:
        p = split("$x | jq '.a | .b'")
        assert p is not None and (p.left, p.command, p.raw) == ("$x", "jq '.a | .b'", False)
        p = split('$x["a|b"] |! less -R')
        assert p is not None and (p.left, p.command, p.raw) == ('$x["a|b"]', "less -R", True)
        assert split('$x["a|b"]') is None

    def test_json_sent_is_exact(self) -> None:
        assert json.loads(as_json({"k": "é\x1b[31m"})) == {"k": "é\x1b[31m"}
        assert json.loads(as_json("\ud800")) == "\ud800"  # a lone surrogate cannot be UTF-8


class TestAtThePrompt:
    def test_value_goes_in_as_json(self, make_repl: ReplFactory, capfd: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line("echo text=hi")
        capfd.readouterr()
        r.handle_line("$ | cat")
        assert json.loads(capfd.readouterr().out) == {"text": "hi"}
        r.handle_line("$.text |! cat")  # straight to the terminal
        assert capfd.readouterr().out.strip() == '"hi"'
        r.handle_line("/var show $.text | cat")
        assert capfd.readouterr().out.strip() == '"hi"'
        r.handle_line("/result | cat")
        assert json.loads(capfd.readouterr().out)["result"]["content"][0]["type"] == "text"
        r.handle_line("/result show $1 0 | cat")
        assert json.loads(capfd.readouterr().out) == {"text": "hi"}
        assert r.failures == 0

    def test_output_and_errors_are_sanitized(self, make_repl: ReplFactory,
                                             capfd: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line("echo text=hi")
        capfd.readouterr()
        r.handle_line(r"$ | printf 'a\033]0;pwned\007b\n'")
        assert capfd.readouterr().out == "ab\n"
        r.handle_line(r"$ |! printf 'x\033[2Jy\n' >&2")  # stderr is sanitized even with |!
        assert capfd.readouterr().err == "xy\n"

    def test_a_failing_command_is_a_counted_failure(self, make_repl: ReplFactory,
                                                    capfd: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line("echo text=hi")
        r.handle_line("$ | exit 3")
        assert "Exited with status 3" in capfd.readouterr().out and r.failures == 1
        r.handle_line("$ |")
        assert "Name a command after |" in capfd.readouterr().out and r.failures == 2

    def test_a_bar_elsewhere_is_left_alone(self, make_repl: ReplFactory, capfd: pytest.CaptureFixture[str],
                                           log_path) -> None:  # noqa: ANN001
        r = make_repl()
        r.handle_line("echo text=a|b")  # a tool's arguments are sent as typed
        calls = [m for m in read_log(log_path) if m.get("method") == "tools/call"]
        assert calls[-1]["params"]["arguments"] == {"text": "a|b"}
        r.handle_line("/result blocks | cat")  # a command that cannot pipe sees its words as before
        assert "Unexpected '|'" in capfd.readouterr().out


class TestTheLastPipe:
    """`|!` belongs to whoever ends the pipeline, so it may be written at the last pipe too."""

    @pytest.mark.parametrize("command, shell, raw", [
        ("jq -r . |! less", "jq -r . | less", True),
        ("jq -r . | sort |! less -R", "jq -r . | sort | less -R", True),
        ("jq -r '.a |! .b'", "jq -r '.a |! .b'", False),     # quoted: the shell's, untouched
        ('grep "x|!y"', 'grep "x|!y"', False),
        (r"grep x\|!y", r"grep x\|!y", False),                # escaped
        ("false || less", "false || less", False),          # || is "or"
        ("cat | ! grep x", "cat | ! grep x", False),        # | ! is the shell's negation
    ])
    def test_settled(self, command: str, shell: str, raw: bool) -> None:
        p = settle(Pipe("$x", command, False))
        assert (p.command, p.raw) == (shell, raw)

    def test_both_ends_mean_the_same(self) -> None:
        assert settle(Pipe("$x", "jq . |! less", True)) == Pipe("$x", "jq . | less", True)

    def test_in_the_middle_it_is_refused(self) -> None:
        with pytest.raises(PipeError, match="first pipe or the last one"):
            settle(Pipe("$x", "jq . |! sort | less", False))

    def test_at_the_prompt(self, make_repl: ReplFactory, capfd: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line("echo text=hi")
        capfd.readouterr()
        r.handle_line(r"$ | cat |! printf 'x\033[2Jy\n'")  # raw: the escape reaches the terminal
        assert capfd.readouterr().out == "x\033[2Jy\n"
        r.handle_line("$ | cat |! cat | cat")
        assert "first pipe or the last one" in capfd.readouterr().out and r.failures == 1

    def test_a_pager_through_a_plain_pipe_gets_a_hint(self, make_repl: ReplFactory,
                                                      capfd: pytest.CaptureFixture[str],
                                                      tmp_path) -> None:  # noqa: ANN001
        pager = tmp_path / "less"
        pager.write_text("#!/bin/sh\ncat\n")
        pager.chmod(0o755)
        r = make_repl()
        r.handle_line("echo text=hi")
        capfd.readouterr()
        r.handle_line(f"$ | cat | {pager}")
        assert "less gets the terminal only with |!" in capfd.readouterr().out
        r.handle_line(f"$ | cat |! {pager}")
        assert "gets the terminal" not in capfd.readouterr().out


class TestText:
    def test_a_string_as_its_text(self, make_repl: ReplFactory, capfd: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"tool_scripts": {"echo": [{"reply": {"content": [], "structuredContent": {
            "message": "line one\nline two \x1b[31mred"}}}]}})
        r.handle_line("echo")
        capfd.readouterr()
        r.handle_line("$.message:text")
        assert capfd.readouterr().out == "line one\nline two red\n"  # real lines, still sanitized
        r.handle_line("$.message:text | cat -v")  # the text itself goes in, as jq -r gives it
        assert capfd.readouterr().out == "line one\nline two ^[[31mred\n"
        r.handle_line("$m := $.message:text")
        r.handle_line("$m:length")
        assert capfd.readouterr().out.strip() == "26"
        r.handle_line("$:text")
        assert "is an object, not text; :text takes a string" in capfd.readouterr().out
        r.handle_line("$.message:raw")
        assert "for a string's text, use :text" in capfd.readouterr().out
        assert r.failures == 2
