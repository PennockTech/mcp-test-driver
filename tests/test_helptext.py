# Copyright 2026 Phil Pennock — see LICENSE file.

"""Tests for /help: the overview, topics, search and what F1 finds (decision 0027)."""

from __future__ import annotations

import io
import os
import re
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from mcp_test_driver import cli, commands, helptext
from mcp_test_driver.completion import CompletionState, make_completer
from mcp_test_driver.sanitize import sanitize
from mcp_test_driver.topics import TOPICS, Topic, find_topic
from tests.conftest import read_log
from tests.test_repl import ReplFactory, make_repl  # noqa: F401  (a fixture)

TOOLS = [
    {"name": "echo", "description": "Echo text", "inputSchema": {"type": "object", "properties": {"text": {}}}},
    {"name": "results", "description": "Named like a topic"},
    {"name": "list", "description": "Named like \x1b[31ma command"},
]
STATE = CompletionState.from_tools(TOOLS)
NO_TOOLS = CompletionState()


def help_for(capsys: pytest.CaptureFixture[str], text: str, state: CompletionState = NO_TOOLS) -> str:
    helptext.show_context_help_for(state, text)
    return capsys.readouterr().out


def sanitize_lines(text: str) -> list[str]:
    return [sanitize(line) for line in text.splitlines()]


def found(capsys: pytest.CaptureFixture[str], words: str) -> list[str]:
    """What a search shows, best first."""
    out = help_for(capsys, words)
    return [m[1].strip() for m in re.finditer(r"^  ([$/]\S+(?: [a-z]+)?)(?:  |$)", out, re.MULTILINE)]


class TestOverview:
    @pytest.mark.parametrize("width", [50, 60, 73, 74, 80, 100, 112, 120, 150, 200, 300])
    def test_fits_a_screen_and_names_every_topic_and_command(self, width: int) -> None:
        lines = [sanitize(line) for line in helptext.overview(width)]
        assert len(lines) <= 23 and max(map(len, lines)) <= width  # a line is left for the prompt
        words = " ".join(lines).split()
        assert set(commands.REGISTRY) <= set(words)
        for topic in TOPICS:
            assert any(f"/help {topic}" in line for line in lines)

    @pytest.mark.parametrize(("width", "across"), [(73, 0), (74, 2), (111, 2), (112, 3), (149, 3), (150, 4), (400, 4)])
    def test_as_many_panels_as_fit_up_to_four(self, width: int, across: int) -> None:
        assert sanitize(helptext.overview(width)[0]).count("── /help") == across

    def test_plain_rules_when_the_terminal_cannot_show_lines(self) -> None:
        with patch.object(sys, "stdout", io.TextIOWrapper(io.BytesIO(), encoding="ascii")):
            assert helptext.overview(80)[0].startswith("-- /help calling ---")

    def test_the_terminal_width_is_used(self, capsys: pytest.CaptureFixture[str]) -> None:
        with patch("sys.stdout.isatty", return_value=True), \
                patch("shutil.get_terminal_size", return_value=os.terminal_size((160, 24))):
            helptext.show_general_help()
        assert sanitize(capsys.readouterr().out).splitlines()[0].count("/help") == 4

    def test_no_terminal_gets_one_command_a_line(self, capsys: pytest.CaptureFixture[str]) -> None:
        out = help_for(capsys, "")
        assert out == help_for(capsys, "all")
        for c in commands.REGISTRY.values():
            assert [line for line in out.splitlines() if line.split()[:1] == [c.name] and c.summary in line], c.name

    def test_f1_is_left_out_where_it_cannot_be_bound(self) -> None:
        with patch("mcp_test_driver.completion.readline_info", return_value=("libedit", "unknown")):
            assert "F1" not in "\n".join(helptext.overview(80))


class TestTopics:
    def test_topics_page_lists_each_with_its_sentence_in_order(self, capsys: pytest.CaptureFixture[str]) -> None:
        out = help_for(capsys, "topics")
        assert re.findall(r"^  /help (\w+)  +\S", out, re.MULTILINE)[:len(TOPICS)] == sorted(TOPICS)
        assert all(t.summary in out for t in TOPICS.values())

    def test_a_topic_needs_a_sentence(self) -> None:
        for summary in ("", "not a sentence"):
            with pytest.raises(ValueError, match="'x': summary must be a short sentence"):
                Topic("x", summary, see=())

    def test_a_tool_called_topics_does_not_hide_the_page(self, capsys: pytest.CaptureFixture[str]) -> None:
        state = CompletionState.from_tools([{"name": "topics", "description": "A tool"}])
        out = help_for(capsys, "topics", state)
        assert "A tool" in out and "/help topic topics" in out
        assert "/help calling" in help_for(capsys, "topic topics", state)

    def test_lead_commands_are_in_their_topic(self) -> None:
        for t in TOPICS.values():
            assert set(t.lead) <= {c.name for c in commands.in_group(t.name)}, t.name

    def test_a_topic_page_has_its_commands_and_subcommands(self, capsys: pytest.CaptureFixture[str]) -> None:
        for t in TOPICS.values():
            out = help_for(capsys, t.name)
            for c in commands.in_group(t.name):
                assert f"  {c.name}" in out
                assert ", ".join(c.subcommands) in out

    def test_other_names_open_a_topic(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert help_for(capsys, "tools") == help_for(capsys, "topic Tool") == help_for(capsys, "calling")
        for t in TOPICS.values():
            for alias in t.aliases:
                assert alias not in TOPICS and commands.resolve(f"/{alias}") is None, alias
                assert find_topic(alias) is t
                assert alias not in TestRestoreAndTab.tab("/help ")

    def test_every_topic_names_related_ones(self, capsys: pytest.CaptureFixture[str]) -> None:
        for t in TOPICS.values():
            assert t.see and set(t.see) <= set(TOPICS) - {t.name}, t.name
        assert "See also: /help calling, /help protocol" in help_for(capsys, "results")

    def test_results_topic_lists_the_mcp_fields(self, capsys: pytest.CaptureFixture[str]) -> None:
        for text in ("results", "Results", "topic results", "$MCP.RESULTS", "$x.foo"):
            assert "$MCP.RESULTS" in help_for(capsys, text), text

    def test_every_form_works_as_typed(self, make_repl: ReplFactory,  # noqa: F811
                                       capsys: pytest.CaptureFixture[str]) -> None:
        reply = {"content": [], "structuredContent": {"id": 7, "items": [{"name": "n"}]}}
        r = make_repl({"tool_scripts": {"echo": [{"reply": reply}]}})
        for topic in TOPICS.values():
            for form, _ in topic.forms:
                for _ in range(3):  # so that $3 and $-2 exist, and $ is the reply
                    r.handle_line("echo")
                for typed in form.split("  "):
                    r.handle_line(typed.replace("TOOL", "echo").replace("jq .", "cat").replace("less", "cat"))
                    assert r.failures == 0, (typed, capsys.readouterr().out)


class TestNames:
    def test_commands_and_subcommands_with_or_without_the_slash(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert help_for(capsys, "/trace") == help_for(capsys, "trace")
        one = help_for(capsys, "/trace save")
        assert one == help_for(capsys, "trace save") == help_for(capsys, "/trace save 3 x")
        assert "/trace save [-f] <N> <file>" in one and "/trace list" not in one

    def test_a_hidden_alias_of_a_subcommand_gets_its_help(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert help_for(capsys, "/results") == help_for(capsys, "/result list")

    def test_part_of_a_command_lists_what_it_could_be(self, capsys: pytest.CaptureFixture[str]) -> None:
        out = help_for(capsys, "/res")
        assert "/resource " in out and "/result " in out and "/resources" not in out and "Unknown" not in out

    def test_a_tool_wins_over_a_topic_and_says_so(self, capsys: pytest.CaptureFixture[str]) -> None:
        out = help_for(capsys, "results", STATE)
        assert "Named like a topic" in out and "/help topic results" in out
        assert "$MCP.RESULTS" in help_for(capsys, "topic results", STATE)

    def test_words_after_a_tools_name_are_a_search(self, capsys: pytest.CaptureFixture[str]) -> None:
        out = help_for(capsys, "list of results so far", STATE)
        assert "$MCP.RESULTS" in out and "Tools on this server:" not in out  # they match one word of four
        out = help_for(capsys, "named like anything", STATE)
        assert "Tools on this server:" in out and "\x1b" not in out
        assert "Echo text" in help_for(capsys, "echo te", STATE)
        assert "Echo text" in help_for(capsys, "echo text=a b c", STATE)

    def test_unknown_command_suggests_close_names(self, make_repl: ReplFactory,  # noqa: F811
                                                  capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line("/resuls")
        out = capsys.readouterr().out
        assert "Unknown command: /resuls" in out and "Did you mean /result" in out and r.failures == 1
        r.handle_line("/zzz")
        assert "Did you mean" not in capsys.readouterr().out


    def test_a_command_typed_without_its_slash(self, make_repl: ReplFactory,  # noqa: F811
                                               capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        for typed, meant in (("help", "/help"), ("?", "/help"), ("help me", "/help"), ("Quit", "/quit"),
                             ("results", "/result list"), ("resources", "/resource")):
            r.handle_line(typed)
            assert f"Did you mean {meant}?" in capsys.readouterr().out, typed
        r.handle_line("nonesuch")
        assert "Did you mean" not in capsys.readouterr().out
        assert r.failures == 7

    def test_a_tool_called_help_is_called(self, make_repl: ReplFactory,  # noqa: F811
                                          capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"tools": [{"name": "help", "description": "d", "inputSchema": {"type": "object"}}]})
        r.handle_line("help")
        assert "Did you mean" not in capsys.readouterr().out and r.failures == 0


class TestHelpWord:
    def test_help_after_a_command_shows_its_page(self, make_repl: ReplFactory,  # noqa: F811
                                                 capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        for top in commands.REGISTRY.values():
            if top.subcommands or not top.params:  # the others can take any word
                for word in ("help", "--help", "-h"):
                    capsys.readouterr()
                    r.handle_line(f"{top.name} {word}")
                    assert capsys.readouterr().out == help_for(capsys, top.name), (top.name, word)
        r.handle_line("/resource save help")
        assert capsys.readouterr().out == help_for(capsys, "/resource save")
        assert r.failures == 0

    def test_help_can_still_be_a_value(self, make_repl: ReplFactory, log_path: Path,  # noqa: F811
                                       capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"resources": [{"uri": "help", "name": "h"}]})
        r.handle_line("/read help")
        assert any(m.get("method") == "resources/read" for m in read_log(log_path))
        r.handle_line("/resource bogus help")
        assert "Unknown /resource subcommand" in capsys.readouterr().out

    def test_a_page_names_the_other_commands_of_its_topic(self, capsys: pytest.CaptureFixture[str]) -> None:
        for typed in ("/resource", "/resource save"):
            out = help_for(capsys, typed)
            assert "See also: /read, /templates, /subscribe, /unsubscribe, /app, /skills" in out
        for top in commands.REGISTRY.values():
            see = help_for(capsys, top.name).split("See also: ")[1].split("Topic:")[0].replace(",", " ").split()
            assert see == [c.name for c in commands.in_group(top.group) if c is not top], top.name


class TestWidth:
    @pytest.mark.parametrize("width", [72, 80, 96, 200])
    def test_pages_fit_the_terminal(self, capsys: pytest.CaptureFixture[str], width: int) -> None:
        with patch("sys.stdout.isatty", return_value=True), \
                patch("shutil.get_terminal_size", return_value=os.terminal_size((width, 24))):
            for name in (*TOPICS, "topics", *commands.REGISTRY):
                for line in sanitize_lines(help_for(capsys, name)):
                    assert len(line) <= width, name

    def test_a_long_form_keeps_its_description_readable(self) -> None:
        lines = commands.REGISTRY["/result"].usage_at(76).splitlines()
        at = lines.index("/result save [-f] [$ref] <n|all:dir|all:zip> <path>")
        assert lines[at + 1].startswith(" " * 25 + "write block n")


class TestCli:
    """The cli topic: the options, from the argument parser."""

    def test_every_option_is_listed_once(self, capsys: pytest.CaptureFixture[str]) -> None:
        out = help_for(capsys, "cli")
        assert out == help_for(capsys, "options")
        given = {n for a in cli.build_parser()._actions for n in a.option_strings if n.startswith("--")}
        assert given == {n for o in cli.options() for n in o.names if n.startswith("--")}
        for o in cli.options():
            assert len(re.findall(rf"^  {re.escape(o.name)}(?: |$)", out, re.MULTILINE)) == 1, o.name
        assert "%" not in "".join(o.help for o in cli.options()).replace("1%", "")

    def test_what_does_the_same_exists(self) -> None:
        names = {o.name for o in cli.options()}
        assert set(cli.AT_PROMPT) | set(cli.IN_CONFIG) <= names
        for typed in cli.AT_PROMPT.values():
            name, *rest = typed.split()
            assert not rest or rest[0] in commands.REGISTRY[name].words, typed

    def test_one_option_in_full(self, capsys: pytest.CaptureFixture[str]) -> None:
        out = help_for(capsys, "--timeout")
        assert "--timeout SECS" in out and "how long to wait for a reply (default 120)" in out and "--probe" not in out
        assert "At this prompt: /trace limit" in help_for(capsys, "--trace-limit=5")
        assert "[oauth] token_cache" in help_for(capsys, "--token-cache")
        assert "--exec, -c LINE" in help_for(capsys, "-c")
        assert "handshake  initialize only" in help_for(capsys, "--era")
        both = help_for(capsys, "--trace-k")
        assert "--trace-keep " in both and "--trace-keep-size" in both
        assert "Unknown option:" in help_for(capsys, "--zz")

    def test_search_and_tab_find_options(self, capsys: pytest.CaptureFixture[str]) -> None:
        for words in ("timeout", "how long to wait"):
            out = help_for(capsys, words)
            assert "Options of mcp-test-driver itself:" in out and "  --timeout " in out
        assert TestRestoreAndTab.tab("/help --trace-k") == ["--trace-keep", "--trace-keep-size"]


class TestSearch:
    """Each is something a person might type who knows the task, not the command."""

    @pytest.mark.parametrize(("words", "first"), [
        ("list of results so far", "/result list"),
        ("results so far", "/result list"),
        ("all previous results", "/result list"),
        ("save image", "/icon save"),
        ("save an icon", "/icon save"),
        ("log in", "/auth login"),
        ("message history", "/trace"),
        ("reload tools", "/cache-flush"),
    ])
    def test_finds_the_command_in_the_first_three(self, capsys: pytest.CaptureFixture[str], words: str,
                                                  first: str) -> None:
        assert first in found(capsys, words)[:3]

    def test_the_list_of_results_comes_first(self, capsys: pytest.CaptureFixture[str]) -> None:
        first, *others = found(capsys, "list of results so far")
        assert first == "/result list" and {"$MCP.RESULTS", "/help results"} <= set(others)

    def test_a_hidden_alias_matches_but_is_not_shown(self, capsys: pytest.CaptureFixture[str]) -> None:
        out = help_for(capsys, "last thing")
        assert "/result " in out and "/last" not in out

    @pytest.mark.parametrize("words", ["zzbogus", "how do i", "\x1b[31mzz"])
    def test_nothing_found(self, capsys: pytest.CaptureFixture[str], words: str) -> None:
        out = help_for(capsys, words)
        assert "Nothing matches" in out and "/help topics" in out and "\x1b" not in out


class TestRestoreAndTab:
    @pytest.mark.parametrize(("text", "kept"), [
        ("/res", True), ("/trace save", True), ("$x.y", True), ("echo", True), ("ech", True), ("echo text=a", True),
        ("protocol", False), ("save image", False), ("list of results so far", False), ("", False),
    ])
    def test_only_a_prompt_line_is_put_back(self, text: str, kept: bool) -> None:
        assert helptext.is_input_line(STATE, text) is kept

    @staticmethod
    def tab(line: str, state: CompletionState = STATE) -> list[str]:
        text = line.rsplit(" ", 1)[-1]

        class Readline:
            def get_line_buffer(self) -> str:
                return line

            def get_begidx(self) -> int:
                return len(line) - len(text)

        with patch("mcp_test_driver.completion._get_readline", return_value=Readline()):
            complete = make_completer(state)
            out: list[str] = []
            while (word := complete(text, len(out))) is not None:
                out.append(word)
        return out

    def test_tab_offers_topics_first_then_everything(self) -> None:
        assert self.tab("/help ") == sorted([*TOPICS, "all", "topics"])
        assert self.tab("/help ec") == ["echo"]
        assert self.tab("/help /res") == ["/resource", "/result"]
        assert self.tab("/help topic re") == ["resources", "results"]
        assert self.tab("/help /trace s") == ["save", "show"]
        assert self.tab("/help /describe e") == ["echo"]
        assert self.tab("/help zz more") == []
