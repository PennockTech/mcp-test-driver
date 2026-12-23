# Copyright 2026 Phil Pennock — see LICENSE file.

# ruff: noqa: F811  (the make_repl fixture is imported, then named as a parameter)

"""Sending values to outside commands: `$ref | cmd` and `$ref |! cmd` (decision 0024)."""

from __future__ import annotations

import json
import shutil

import pytest

from mcp_test_driver.pipes import as_json, split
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
        r.handle_line("/result show $1 1 | cat")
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
        r.handle_line("/result list | cat")  # a command that cannot pipe sees its words as before
        assert "Unexpected '|'" in capfd.readouterr().out
