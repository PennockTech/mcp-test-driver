# Copyright 2026 Phil Pennock — see LICENSE file.

"""Rules every builtin command follows, checked across the whole registry (decision 0021).

A command declared wrongly fails when its class is created; one that skips
the shared helpers fails the source scan at the end.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from mcp_test_driver import commands
from mcp_test_driver.commands import (
    FORCE,
    Arg,
    Args,
    Command,
    CommandError,
    Flag,
    OnOffCommand,
    Param,
    UsageError,
    ViewCommand,
    positive_number,
)
from mcp_test_driver.commands.base import ListCommand, parse, synopsis
from mcp_test_driver.commands.saving import FORCE_HELP, SaveCommand
from mcp_test_driver.commands.web import AuthCommand
from mcp_test_driver.helptext import overview, show_general_help
from mcp_test_driver.protocol import McpError
from tests.test_repl import ReplFactory, make_repl  # noqa: F401  (fixture)

COMMANDS_DIR = Path(commands.__file__).parent


@pytest.fixture
def scratch_registry() -> Iterator[None]:
    """Commands defined by a test are forgotten afterwards."""
    saved = (dict(commands.REGISTRY), dict(commands.ALIASES), dict(commands.HIDDEN_ALIASES))
    yield
    for table, old in zip((commands.REGISTRY, commands.ALIASES, commands.HIDDEN_ALIASES), saved, strict=True):
        table.clear()
        table.update(old)


def all_commands() -> list[type[Command]]:
    return [c for top in commands.REGISTRY.values() for c in (top, *top.subcommands.values())]


class TestDeclaration:
    """Mistakes in a declaration fail when the class is created, saying what to do."""

    @pytest.mark.parametrize("make", [
        lambda: type("X", (Command,), {}, name="/x1", group="session"),  # no summary
        lambda: type("X", (Command,), {}, name="/x2", group="Nowhere", summary="s"),
        lambda: type("X", (Command,), {}, name="x3", group="session", summary="s"),  # no prefix
        lambda: type("X", (Command,), {"params": (Param("a", optional=True), Param("b"))},
                     name="/x4", group="session", summary="s"),
        lambda: type("X", (Command,), {"params": (Param("a", rest=True), Param("b"))},
                     name="/x5", group="session", summary="s"),
        lambda: type("X", (Command,), {"params": (Param("force"),), "flags": (FORCE,)},
                     name="/x6", group="session", summary="s"),
        lambda: type("X", (Command,), {}, parent=commands.REGISTRY["/trace"], name="Odd", summary="s"),
        lambda: type("X", (Command,), {}, parent=commands.REGISTRY["/trace"], name="odd", summary="s",
                     group="session"),
        lambda: type("X", (Command,), {}, group="session"),  # abstract, yet placed
    ])
    def test_refused_with_the_skill_named(self, make, scratch_registry: None) -> None:  # noqa: ANN001
        with pytest.raises(TypeError, match="add-command skill"):
            make()

    def test_final_run_cannot_be_overridden(self, scratch_registry: None) -> None:
        with pytest.raises(TypeError, match=r"OnOffCommand\.run\(\) is final; implement set\(\) and show\(\)"):
            class Bad(OnOffCommand, name="/bad", group="session", summary="s"):
                def run(self, repl, a):  # noqa: ANN001, ANN202  # ty: ignore[override-of-final-method]
                    pass

    @pytest.mark.parametrize(("base", "body", "missing"), [
        (OnOffCommand, {}, r"set\(\) and show\(\)"),
        (OnOffCommand, {"set": lambda self, repl, on: None}, r"show\(\)"),
        (ViewCommand, {}, r"provide\(\) and render\(\)"),
        (ListCommand, {}, r"lines\(\) and provide\(\)"),  # it implements render() itself
        (SaveCommand, {"params": (Param("file"),)}, r"fetch\(\)"),
        (AuthCommand, {}, r"auth\(\)"),
    ])
    def test_abstract_methods_must_be_implemented(self, base: type[Command], body: dict[str, object], missing: str,
                                                  scratch_registry: None) -> None:
        with pytest.raises(TypeError, match=rf"X: {missing} must be implemented.*add-command skill"):
            type("X", (base,), body, name="/x", group="session", summary="s")
        assert "/x" not in commands.REGISTRY

    def test_an_unnamed_base_may_leave_methods_abstract(self, scratch_registry: None) -> None:
        half = type("Half", (OnOffCommand,), {"set": lambda self, repl, on: None})
        with pytest.raises(TypeError, match=r"X: show\(\) must be implemented"):
            type("X", (half,), {}, name="/x", group="session", summary="s")
        type("X", (half,), {"show": lambda self, repl, *, changed: None}, name="/x", group="session", summary="s")
        assert "/x" in commands.REGISTRY

    def test_save_declarations_checked(self, scratch_registry: None) -> None:
        parent = type("Top", (Command,), {}, name="/top", group="session", summary="s")
        with pytest.raises(TypeError, match="last parameter is where to write"):
            type("X", (SaveCommand,), {}, parent=parent, name="dump", summary="s")
        with pytest.raises(TypeError, match="last parameter is where to write"):
            type("X", (SaveCommand,), {"params": (Param("file", optional=True),)}, parent=parent, name="dump",
                 summary="s")
        with pytest.raises(TypeError, match="takes FORCE"):
            type("X", (SaveCommand,), {"params": (Param("file"),), "flags": ()}, parent=parent, name="dump",
                 summary="s")
        with pytest.raises(TypeError, match=r"SaveCommand\.run\(\) is final; implement fetch\(\)"):
            class Bad(SaveCommand, parent=parent, name="dump", summary="s"):
                params = (Param("file"),)

                def run(self, repl, a):  # noqa: ANN001, ANN202  # ty: ignore[override-of-final-method]
                    pass
        ok = type("X", (SaveCommand,), {"params": (Param("file"),), "fetch": lambda self, repl, a: None},
                  parent=parent, name="dump", summary="write it")
        assert ok.summary == f"write it; {FORCE_HELP}" and "[-f] <file>" in parent.usage

    def test_duplicates_refused(self, scratch_registry: None) -> None:
        with pytest.raises(ValueError, match="duplicate command"):
            type("X", (Command,), {}, name="/help", group="session", summary="s")
        with pytest.raises(ValueError, match="duplicate command"):  # any alias clashing is enough
            type("X", (Command,), {}, name="/fresh", alias=("/fr", "/?"), group="session", summary="s")
        assert "/fresh" not in commands.REGISTRY and "/fr" not in commands.ALIASES
        with pytest.raises(ValueError, match="duplicate subcommand"):
            type("X", (Command,), {}, parent=commands.REGISTRY["/trace"], name="save", summary="s")

    def test_usage_and_tab_words_come_from_the_declaration(self, scratch_registry: None) -> None:
        class Demo(Command, name="/demo", group="session", summary="A demo"):
            default = "list"

        class DemoList(Command, parent=Demo, name="list", summary="list them"):
            def run(self, repl, a: Args) -> None:  # noqa: ANN001
                pass

        class DemoSave(Command, parent=Demo, name="save", hidden_alias=("keep",), summary="save one"):
            flags = (FORCE,)
            params = (Param("n", convert=positive_number, complete=Arg.TOOL), Param("file"))

            def run(self, repl, a: Args) -> None:  # noqa: ANN001
                pass

        assert Demo.usage.splitlines() == ["/demo [list]             list them",
                                           "/demo save [-f] <n> <file>   save one"]
        assert Demo.words == ("list", "save") and Demo.word_args == {"save": Arg.TOOL}
        assert Demo._select("KEEP 1 x") == (DemoSave, "1 x")  # any case; hidden aliases still work
        assert Demo._select("") == (DemoList, "")
        with pytest.raises(UsageError, match="Unknown /demo subcommand 'frob'"):
            Demo._select("frob")


class TestGrammar:
    FLAGS = (FORCE, Flag("--limit", "limit", value=int), Flag("-w", "width", value=int, attached=True))
    PARAMS = (Param("n", convert=positive_number), Param("file", optional=True))

    @pytest.mark.parametrize("text", ["-f 3 out", "3 -f out", "3 out -f", "--limit=5 -f 3 out",
                                      "--limit 5 3 -f out", "-w80 3 out -f", "-w 80 -f 3 out"])
    def test_flags_anywhere(self, text: str) -> None:
        a = parse(self.PARAMS, self.FLAGS, text)
        assert a.number("n") == 3 and a.text("file") == "out" and a.flag("force")

    def test_double_dash_ends_flags(self) -> None:
        a = parse(self.PARAMS, self.FLAGS, "3 -- -f")
        assert a.text("file") == "-f" and not a.flag("force")

    def test_rest_keeps_spaces_and_skips_flags(self) -> None:
        a = parse((Param("m"), Param("args", rest=True)), (FORCE,), 'tools/call {"x": "-f  y"}  ')
        assert a.text("args") == '{"x": "-f  y"}' and not a.flag("force")

    @pytest.mark.parametrize(("text", "why"), [
        ("", ""), ("0", "Expected a number from 1, not '0'"), ("3 out extra", "Unexpected 'extra'"),
        ("--limit", "--limit needs a value"), ("--limit=x 3", "--limit: invalid literal"),
        ("3 \x1b[31mred", ""),
    ])
    def test_usage_errors(self, text: str, why: str) -> None:
        params = (*self.PARAMS[:1], Param("file")) if text.startswith("3 \x1b") else self.PARAMS
        with pytest.raises(UsageError) as e:
            parse(params + ((Param("x", convert=positive_number),) if text.startswith("3 \x1b") else ()),
                  self.FLAGS, text)
        assert why in str(e.value) and "\x1b" not in str(e.value)

    def test_a_parameter_with_only_is_skipped_when_the_word_does_not_fit(self) -> None:
        params = (Param("ref", optional=True, only=lambda w: w.startswith("$")), Param("n"), Param("file"))
        a = parse(params, (FORCE,), "$3 1 out")
        assert (a.text("ref"), a.text("n"), a.text("file")) == ("$3", "1", "out")
        a = parse(params, (FORCE,), "1 out -f")
        assert a.opt_text("ref") is None and a.text("n") == "1" and a.flag("force")
        with pytest.raises(UsageError):
            parse(params, (), "$3 1")

    def test_only_must_be_optional(self, scratch_registry: None) -> None:
        with pytest.raises(TypeError, match="has only=, so it must be optional"):
            type("X", (Command,), {"params": (Param("x", only=str.isdigit),), "run": lambda self, r, a: None},
                 name="/x-only", group="session", summary="s")


class TestRegistry:
    def test_every_command_has_usage_and_summary(self) -> None:
        for c in all_commands():
            assert c.summary and c.usage, c.path()

    def test_every_subcommand_is_in_its_parents_usage(self) -> None:
        for top in commands.REGISTRY.values():
            for sub in top.subcommands.values():
                assert synopsis(sub) in " ".join(top.usage.split()), sub.path()

    def test_every_save_is_a_save_command(self) -> None:
        for c in all_commands():
            if c.name == "save":
                assert issubclass(c, SaveCommand) and FORCE in c.flags, c.path()
                assert c.summary.endswith(FORCE_HELP), c.path()

    def test_hidden_aliases_resolve_but_are_never_shown(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert commands.HIDDEN_ALIASES  # /resources and /last at least
        show_general_help()
        shown = capsys.readouterr().out + "\n".join(overview(80))
        for alias, name in commands.HIDDEN_ALIASES.items():
            assert commands.resolve(alias) is commands.REGISTRY[name]
            assert alias not in commands.all_words()
            assert not re.search(rf"(^|\s){re.escape(alias)}(\s|$)", shown), alias

    def test_views_provide_json_without_printing(self, make_repl: ReplFactory,  # noqa: F811
                                                 capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl({"resources": [{"uri": "file:///a", "name": "a", "size": 3}],
                       "templates": [{"uriTemplate": "file:///{x}", "name": "t"}],
                       "prompts": [{"name": "p", "arguments": [{"name": "x", "required": True}]}]})
        r.handle_line("echo text=hi")  # something for /result
        capsys.readouterr()
        views = [c for c in all_commands() if issubclass(c, ViewCommand)]
        assert {"/list", "/prompts", "/templates", "/features", "/findings", "/icon", "/info", "/describe",
                "/trace list", "/trace show", "/auth status"} <= {c.path() for c in views}
        for c in views:
            words = {"/describe": "echo", "/event describe": "x"}.get(c.path(), "")
            try:
                data = c().provide(r, parse(c.params, c.flags, words))
            except McpError:  # the fake does not serve tasks/list, skills/list or events/list
                continue
            json.dumps(data)
            assert capsys.readouterr().out == "", c.path()
        r.cache.flush_notes()
        capsys.readouterr()
        r.handle_line("/resource")
        assert "file:///a" in capsys.readouterr().out

    def test_unknown_subcommand_is_a_counted_failure(self, make_repl: ReplFactory,  # noqa: F811
                                                     capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        tops = [c for c in commands.REGISTRY.values() if c.subcommands and not c.params]
        assert len(tops) > 10
        for n, top in enumerate(tops, 1):
            r.handle_line(f"{top.name} zzbogus")
            out = capsys.readouterr().out
            assert r.failures == n, top.name
            assert f"Unknown {top.name} subcommand 'zzbogus'" in out and "Usage: " in out, top.name

    def test_usage_error_shows_only_the_subcommand_typed(self, make_repl: ReplFactory,  # noqa: F811
                                                         capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line("/trace save 1")
        out = capsys.readouterr().out
        assert "Usage: /trace save [-f] <N> <file>" in out and "/trace list" not in out
        assert r.failures == 1

    def test_command_errors_are_counted(self, make_repl: ReplFactory,  # noqa: F811
                                       capsys: pytest.CaptureFixture[str]) -> None:
        r = make_repl()
        r.handle_line("/roots add here")
        assert "Roots are not enabled" in capsys.readouterr().out and r.failures == 1
        with pytest.raises(CommandError):
            raise CommandError("CommandError is what handlers raise")


class TestSourceRules:
    """The boilerplate the shared helpers replace must not creep back."""

    FORBIDDEN = {
        r'print\(red\(f?"Usage': "raise UsageError; the registered usage is printed for you",
        r"\brest\.split\(": "declare params; the shared parser splits the words",
        r"def cmd_\w+\(repl": "a command is a Command subclass, not a function",
        r"save_args\(": "declare flags = (FORCE,)",
        r"save_to_file\(|save_new_file\(|replace_file\(|open_tree\(": "subclass SaveCommand and return a Payload or Tree",
        r"\bWrote\b": "SaveCommand says what was written",
        r"print_findings\(": "findings print before every prompt; repl.flush_findings() where order matters",
        r"base64\.b64decode\(": "results.content_data decodes resource contents",
    }

    @pytest.mark.parametrize("path", sorted(COMMANDS_DIR.glob("*.py")), ids=lambda p: p.name)
    def test_no_hand_rolled_boilerplate(self, path: Path) -> None:
        if path.name in ("base.py", "saving.py"):
            return
        text = path.read_text()
        for pattern, instead in self.FORBIDDEN.items():
            assert not re.search(pattern, text), f"{path.name}: {pattern}: {instead}"
