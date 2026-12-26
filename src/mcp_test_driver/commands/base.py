# Copyright 2026 Phil Pennock — see LICENSE file.

"""What every builtin command shares: declaring it, parsing its words, its usage and errors.

A command is a class.  The class statement names it and its place; the body
declares its parameters and flags and implements `run()`:

    class Read(Command, name="/read", alias="/r", group="resources", summary="Read a resource by URI"):
        params = (Param("uri", complete=Arg.RESOURCE),)

        def run(self, repl: Repl, a: Args) -> None:
            repl.show(repl.session.read_resource(a.text("uri")))

    class TasksGet(Command, parent=Tasks, name="get", summary="Show a task's status"):
        params = (Param("task-id"),)
        ...

Creating the class checks the declaration and registers it, so a mistake
fails at import, in every test run, with a message that says what to do.
Dispatch, flag parsing, usage text, /help, Tab words and usage errors all
come from the declaration; a command never parses its own words or writes
its own usage line (decision 0021).

The grammar, the same for every command: subcommand words are matched in
any case; flags may come anywhere before `--` or before a parameter that
takes the rest of the line, written `-f`, `--limit=5` or `--limit 5`; any
other word is the next parameter.
"""

from __future__ import annotations

import re
import textwrap
from abc import abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, cast, final

from ..color import dim
from ..messages import JsonObject
from ..sanitize import sanitize
from ..topics import TOPICS

if TYPE_CHECKING:
    from ..repl import Repl

# Builtin command prefix.  Tool names are stripped of this prefix during
# sanitization so that a malicious server cannot shadow builtins.
BUILTIN_PREFIX = "/"

# The help topics, in display order; every command belongs to one.
GROUPS = tuple(TOPICS)

SKILL_HINT = "See the add-command skill (.claude/skills/add-command/SKILL.md)."


class Arg(StrEnum):
    """What a parameter is, for tab-completion."""

    NONE = "none"
    TOOL = "tool"
    PROMPT = "prompt"
    RESOURCE = "resource"
    RESOURCE_TARGET = "resource_target"  # a listed URI, or a resource's unambiguous name
    HELP = "help"  # what /help takes: topics, commands, tools
    METHOD = "method"
    LEVEL = "level"
    APP = "app"
    SKILL = "skill"
    EVENT = "event"
    FREE = "free"


class CommandError(Exception):
    """A command could not do what was asked.  The REPL prints the text in red and
    counts a failure, so `--exec` exits 1.  The text is printed as given: sanitize
    anything a server supplied before putting it in."""


class UsageError(CommandError):
    """The words typed do not fit the command: the REPL prints why, when given, and
    the usage of the command or subcommand that was typed."""

    def __init__(self, why: str = "") -> None:
        super().__init__(why)
        self.command: type[Command] | None = None


# ── parameters and flags ───────────────────────────────────────────────


def on_off(word: str) -> bool:
    """An on/off word, in any case."""
    match word.lower():
        case "on":
            return True
        case "off":
            return False
        case _:
            raise ValueError(f"Expected on or off, not {word!r}")


def whole_number(word: str) -> int:
    if not word.isdigit():
        raise ValueError(f"Expected a whole number, not {word!r}")
    return int(word)


def positive_number(word: str) -> int:
    if not word.isdigit() or int(word) == 0:
        raise ValueError(f"Expected a number from 1, not {word!r}")
    return int(word)


@dataclass(frozen=True)
class Param:
    """A positional parameter.  `convert` turns the word into its value; a ValueError
    from it is a usage error that shows its message (sanitized)."""

    name: str
    convert: Callable[[str], object] = str
    optional: bool = False
    # Takes the rest of the line as typed, spaces and all (key=val arguments, JSON, a path).
    rest: bool = False
    # Takes every remaining word, as a list.
    many: bool = False
    complete: Arg = Arg.NONE
    # Literal words: offered by Tab, and the only ones accepted unless `rest`.
    choices: tuple[str, ...] = ()
    # How the usage line shows it, when <name> or [<name>] would not do.
    shown: str = ""
    # With `rest`: keep trailing spaces, as typed.
    verbatim: bool = False
    # For an optional parameter: it takes a word only when this says yes, and is skipped
    # otherwise, so it may come before required ones (`/result show [$ref] [n]`).
    only: Callable[[str], bool] | None = None

    def synopsis(self) -> str:
        if self.shown:
            return self.shown
        core = "|".join(self.choices) if self.choices else f"<{self.name}>"
        if self.many:
            core += " ..."
        return f"[{core}]" if self.optional else core


@dataclass(frozen=True)
class Flag:
    """A flag: a switch when `value` is None, else it takes a value (`--limit=5`, `--limit 5`)."""

    name: str
    key: str
    value: Callable[[str], object] | None = None
    meta: str = ""
    # Also accept the value joined on, as `-w80`, for a one-letter flag.
    attached: bool = False

    def synopsis(self) -> str:
        if self.value is None:
            return f"[{self.name}]"
        joiner = "=" if self.name.startswith("--") else " "
        return f"[{self.name}{joiner}{self.meta or '<' + self.key + '>'}]"


# Every command that writes a file takes -f to replace one that exists.
FORCE = Flag("-f", "force")
# The argument of an on/off command (see OnOffCommand).
ON_OFF = Param("state", convert=on_off, optional=True, choices=("on", "off"))


class Args:
    """The parsed words, with typed getters so a handler states what it expects."""

    def __init__(self, values: dict[str, object]) -> None:
        self.values = values

    def text(self, key: str) -> str:
        return cast(str, self.values[key])

    def opt_text(self, key: str) -> str | None:
        return cast("str | None", self.values.get(key))

    def number(self, key: str) -> int:
        return cast(int, self.values[key])

    def opt_number(self, key: str) -> int | None:
        return cast("int | None", self.values.get(key))

    def path(self, key: str) -> Path:
        return Path(cast(str, self.values[key]))

    def flag(self, key: str) -> bool:
        return self.values.get(key) is True

    def words(self, key: str) -> list[str]:
        return cast("list[str]", self.values.get(key) or [])

    def value(self, key: str) -> object:
        return self.values.get(key)


_WORD = re.compile(r"\S+")


def parse(params: tuple[Param, ...], flags: tuple[Flag, ...], text: str) -> Args:
    """Parse a command's words by the grammar in the module docstring."""
    values: dict[str, object] = {f.key: False if f.value is None else None for f in flags}
    tokens = list(_WORD.finditer(text))
    pending = list(params)
    flags_done = False
    i = 0
    while i < len(tokens):
        if pending and pending[0].rest:
            p = pending.pop(0)
            rest = text[tokens[i].start():]
            values[p.name] = _convert(p, rest if p.verbatim else rest.rstrip())
            break
        tok = tokens[i].group()
        i += 1
        if not flags_done and tok == "--":
            flags_done = True
            continue
        flag, joined = (None, None) if flags_done else _flag(flags, tok)
        if flag is not None:
            if flag.value is None:
                values[flag.key] = True
                continue
            if joined is None:
                if i >= len(tokens):
                    raise UsageError(f"{flag.name} needs a value")
                joined = tokens[i].group()
                i += 1
            try:
                values[flag.key] = flag.value(joined)
            except ValueError as e:
                raise UsageError(f"{flag.name}: {sanitize(str(e))}") from None
            continue
        while pending and pending[0].only is not None and not pending[0].only(tok):
            values.setdefault(pending.pop(0).name, None)
        if not pending:
            raise UsageError(f"Unexpected {sanitize(tok)!r}")
        p = pending[0]
        if p.many:
            cast("list[object]", values.setdefault(p.name, [])).append(_convert(p, tok))
            continue
        values[p.name] = _convert(p, tok)
        pending.pop(0)
    for p in pending:
        if not p.optional and not (p.many and values.get(p.name)):
            raise UsageError
        values.setdefault(p.name, None)
    return Args(values)


def _flag(flags: tuple[Flag, ...], tok: str) -> tuple[Flag | None, str | None]:
    for f in flags:
        if tok == f.name:
            return f, None
        if f.value is not None and tok.startswith(f.name + "="):
            return f, tok[len(f.name) + 1:]
        if f.attached and f.value is not None and tok.startswith(f.name) and len(tok) > len(f.name):
            return f, tok[len(f.name):]
    return None, None


def _convert(p: Param, word: str) -> object:
    if p.choices and not p.rest and word.lower() not in p.choices:
        raise UsageError(f"Expected {' or '.join(p.choices)}, not {sanitize(word)!r}")
    try:
        return p.convert(word)
    except ValueError as e:
        raise UsageError(sanitize(str(e))) from None


# ── commands ───────────────────────────────────────────────────────────

REGISTRY: dict[str, type[Command]] = {}
ALIASES: dict[str, str] = {}
# Old names kept working after a rename, but left out of /help and Tab so they fade away.
HIDDEN_ALIASES: dict[str, str] = {}
# Hidden top-level words for a subcommand: "/results" runs "/result list".
LINE_ALIASES: dict[str, str] = {}

# Usage lines: the form, then what it does from this column, wrapped at USAGE_WIDTH or the terminal's.
_DESC_COL = 25
USAGE_WIDTH = 96


class Command:
    """A builtin command or subcommand.  Subclass it with class keywords (see the module
    docstring); a class without `name` is an abstract base and is not registered."""

    # From the class keywords.
    name: ClassVar[str] = ""
    parent: ClassVar[type[Command] | None] = None
    aliases: ClassVar[tuple[str, ...]] = ()
    hidden_aliases: ClassVar[tuple[str, ...]] = ()
    group: ClassVar[str] = ""
    summary: ClassVar[str] = ""
    # Other words people may search /help for; never shown.
    also: ClassVar[str] = ""

    # Declared in the class body.
    params: ClassVar[tuple[Param, ...]] = ()
    flags: ClassVar[tuple[Flag, ...]] = ()
    # For a command: what it does when typed with only its own parameters, on its usage line.
    own_usage: ClassVar[str] = ""
    # Lines added to the usage after the generated ones.
    notes: ClassVar[str] = ""
    # The subcommand a bare command runs, when it has no form of its own.
    default: ClassVar[str | None] = None
    # For an abstract base whose run() is final: what a subclass implements instead.
    hook: ClassVar[str] = ""

    # Derived from the above; read by dispatch, /help and Tab.
    subcommands: ClassVar[dict[str, type[Command]]] = {}
    sub_words: ClassVar[dict[str, str]] = {}
    usage: ClassVar[str] = ""
    arg: ClassVar[Arg] = Arg.NONE
    words: ClassVar[tuple[str, ...]] = ()
    word_args: ClassVar[dict[str, Arg]] = {}

    def __init_subclass__(
        cls,
        *,
        name: str = "",
        parent: type[Command] | None = None,
        group: str = "",
        summary: str = "",
        also: str = "",
        alias: str | tuple[str, ...] = (),
        hidden_alias: tuple[str, ...] = (),
        hidden_top_alias: tuple[str, ...] = (),
        **kw: object,
    ) -> None:
        super().__init_subclass__(**kw)
        _check_final(cls)
        _check_params(cls)
        if not name:
            if parent or group or summary or also or alias or hidden_alias or hidden_top_alias:
                _refuse(cls, "an abstract base takes no parent, group, summary, also or aliases; give it a name")
            return
        if not summary:
            _refuse(cls, "give summary=, the line /help (or the parent's usage) shows for it")
        _check_abstract(cls)
        if cls.default is not None and "run" in vars(cls):
            _refuse(cls, "a command with a default subcommand has no run() of its own")
        cls.name, cls.parent, cls.summary, cls.also = name, parent, summary, also
        cls.aliases = (alias,) if isinstance(alias, str) else tuple(alias)
        cls.hidden_aliases = tuple(hidden_alias)
        cls.subcommands, cls.sub_words = {}, {}
        if parent is None:
            _register_top(cls, group)
        else:
            _register_sub(cls, parent, group)
        if hidden_top_alias:
            _register_line_aliases(cls, hidden_top_alias)
        _derive(cls)

    def run(self, repl: Repl, a: Args) -> bool | None:
        """Do the command; return False only to end the REPL."""
        raise UsageError

    def pipe_data(self, repl: Repl, a: Args) -> bytes:
        """What `command | outside-command` sends: a command that shows a value implements it."""
        raise CommandError(f"{self.path()} cannot be piped; pipe a value, as $ref | jq .")

    @classmethod
    def usage_at(cls, width: int) -> str:
        """The usage text, wrapped to a width: every form of a command, or one subcommand's."""
        lines: list[str] = []
        subs = list(cls.subcommands.values())
        if cls.has_own_form() or not subs:
            lines += _form_lines(cls, cls.own_usage if cls.parent is None else cls.summary, width)
        for s in subs:
            lines += _form_lines(s, s.summary, width)
        if cls.parent is None:
            for note in cls.notes.splitlines():
                lines += textwrap.wrap(note, width) or [""]
        return "\n".join(lines)

    @classmethod
    def pipes(cls) -> bool:
        """Whether the command can send its value down a pipe."""
        return any("pipe_data" in vars(c) for c in cls.__mro__ if c is not Command and issubclass(c, Command))

    @classmethod
    def pipe_target(cls, rest: str) -> type[Command] | None:
        """The (sub)command these words select, if it can be piped; never raises."""
        try:
            target, _ = cls._select(rest)
        except UsageError:
            return None
        return target if target.pipes() else None

    @classmethod
    def dispatch_pipe(cls, repl: Repl, rest: str) -> bytes:
        target, rest = cls._select(rest)
        try:
            return target().pipe_data(repl, parse(target.params, target.flags, rest))
        except UsageError as e:
            if e.command is None:
                e.command = target
            raise

    @classmethod
    def has_own_form(cls) -> bool:
        """Whether the command does something itself, beyond holding subcommands."""
        return any("run" in vars(c) for c in cls.__mro__ if c is not Command and issubclass(c, Command))

    @classmethod
    def path(cls) -> str:
        return f"{cls.parent.path()} {cls.name}" if cls.parent else cls.name

    @classmethod
    def dispatch(cls, repl: Repl, rest: str) -> bool | None:
        target, rest = cls._select(rest)
        try:
            return target().run(repl, parse(target.params, target.flags, rest))
        except UsageError as e:
            if e.command is None:
                e.command = target
            raise

    @classmethod
    def _select(cls, rest: str) -> tuple[type[Command], str]:
        if not cls.subcommands:
            return cls, rest
        parts = rest.split(None, 1)
        if not parts:
            if cls.default is not None:
                return cls.subcommands[cls.default]._select("")
            return cls, ""
        sub = cls.sub_words.get(parts[0].lower())
        if sub is not None:
            return cls.subcommands[sub]._select(parts[1] if len(parts) > 1 else "")
        if not cls.has_own_form() or not cls.params:
            e = UsageError(f"Unknown {cls.path()} subcommand {sanitize(parts[0])!r}")
            e.command = cls
            raise e
        return cls, rest


def _refuse(cls: type, why: str) -> None:
    raise TypeError(f"{cls.__module__}.{cls.__qualname__}: {why}.  {SKILL_HINT}")


def _check_final(cls: type[Command]) -> None:
    """typing.final is checked by ty, not by Python: check it here too."""
    for base in cls.__mro__[1:]:
        for attr, value in vars(base).items():
            if getattr(value, "__final__", False) and attr in vars(cls):
                hook = getattr(base, "hook", "") or "the method it calls"
                _refuse(cls, f"{base.__name__}.{attr}() is final; implement {hook} instead")


def _check_abstract(cls: type[Command]) -> None:
    """Python enforces abc.abstractmethod only for an ABC, and only when the class is
    instantiated, which here is when the command is typed: check it at import instead.
    `__abstractmethods__` is not set until after __init_subclass__, so look at the methods."""
    missing = [f"{attr}()" for attr in dir(cls) if getattr(getattr(cls, attr), "__isabstractmethod__", False)]
    if missing:
        _refuse(cls, f"{' and '.join(missing)} must be implemented; a base for other commands takes no name=")


def _check_params(cls: type[Command]) -> None:
    seen_optional = False
    keys = [f.key for f in cls.flags]
    for i, p in enumerate(cls.params):
        keys.append(p.name)
        if (p.rest or p.many) and i != len(cls.params) - 1:
            _refuse(cls, f"parameter {p.name!r} takes the rest of the line, so it must come last")
        if p.only is not None and not p.optional:
            _refuse(cls, f"parameter {p.name!r} has only=, so it must be optional")
        if seen_optional and not p.optional:
            _refuse(cls, f"required parameter {p.name!r} follows an optional one")
        seen_optional = seen_optional or (p.optional and p.only is None)
    if len(set(keys)) != len(keys):
        _refuse(cls, "two parameters or flags share a name")
    if any(not f.name.startswith("-") or f.name == "--" for f in cls.flags):
        _refuse(cls, "a flag's name starts with - or --")


def _register_top(cls: type[Command], group: str) -> None:
    if not cls.name.startswith(BUILTIN_PREFIX):
        _refuse(cls, f"a command's name starts with {BUILTIN_PREFIX!r}; a subcommand takes parent=")
    if group not in GROUPS:
        _refuse(cls, f"group= must be one of {', '.join(GROUPS)}")
    names = (cls.name, *cls.aliases, *cls.hidden_aliases)
    if any(not n.startswith(BUILTIN_PREFIX) for n in names):
        _refuse(cls, f"aliases start with {BUILTIN_PREFIX!r}")
    taken = REGISTRY.keys() | ALIASES.keys() | HIDDEN_ALIASES.keys() | LINE_ALIASES.keys()
    if any(n in taken for n in names) or len(set(names)) != len(names):
        raise ValueError(f"duplicate command {cls.name}")
    cls.group = group
    REGISTRY[cls.name] = cls
    ALIASES.update(dict.fromkeys(cls.aliases, cls.name))
    HIDDEN_ALIASES.update(dict.fromkeys(cls.hidden_aliases, cls.name))


def _register_sub(cls: type[Command], parent: type[Command], group: str) -> None:
    if group:
        _refuse(cls, "a subcommand takes its group from its parent; drop group=")
    if not parent.name or parent.parent is not None:
        _refuse(cls, "parent= is a registered top-level command")
    words = (cls.name, *cls.aliases, *cls.hidden_aliases)
    if any(not w.isalpha() or w != w.lower() for w in words):
        _refuse(cls, "a subcommand's name and aliases are lower-case words")
    if any(w in parent.sub_words for w in words):
        raise ValueError(f"duplicate subcommand {parent.name} {cls.name}")
    cls.group = parent.group
    parent.subcommands[cls.name] = cls
    parent.sub_words.update(dict.fromkeys(words, cls.name))
    _derive(parent)


def _register_line_aliases(cls: type[Command], words: tuple[str, ...]) -> None:
    parent = cls.parent
    if parent is None:
        _refuse(cls, "hidden_top_alias= is for a subcommand; a top-level command takes hidden_alias=")
        return
    if any(not w.startswith(BUILTIN_PREFIX) for w in words):
        _refuse(cls, f"aliases start with {BUILTIN_PREFIX!r}")
    taken = REGISTRY.keys() | ALIASES.keys() | HIDDEN_ALIASES.keys() | LINE_ALIASES.keys()
    if clash := [w for w in words if w in taken]:
        raise ValueError(f"duplicate command name {clash[0]}")
    LINE_ALIASES.update(dict.fromkeys(words, f"{parent.name} {cls.name}"))


def unalias(line: str) -> str:
    """A line that starts with a hidden top-level alias of a subcommand, written out in full."""
    word, _, rest = line.partition(" ")
    target = LINE_ALIASES.get(word)
    return line if target is None else f"{target} {rest}".rstrip()


def _derive(cls: type[Command]) -> None:
    """The usage text and Tab words, from the declaration."""
    first = cls.params[0] if cls.params else None
    cls.arg = first.complete if first is not None else Arg.NONE
    subs = list(cls.subcommands.values())
    cls.words = tuple(dict.fromkeys([w for s in subs for w in (s.name, *s.aliases)]
                                    + list(first.choices if first is not None else ())))
    cls.word_args = {s.name: s.params[0].complete for s in subs
                     if s.params and s.params[0].complete is not Arg.NONE}
    cls.usage = cls.usage_at(USAGE_WIDTH)


def _form_lines(cls: type[Command], desc: str, width: int) -> list[str]:
    lines = _usage_line(cls, desc, width)
    for note in cls.notes.splitlines() if cls.parent is not None else []:
        lines += [" " * _DESC_COL + line for line in textwrap.wrap(note, max(width - _DESC_COL, 20))]
    return lines


def synopsis(cls: type[Command]) -> str:
    """The form of a command, as its usage line shows it; a bare command's default
    subcommand is shown optional, as `/tasks [list]`."""
    path = cls.path()
    if cls.parent is not None and cls.parent.default == cls.name:
        path = f"{cls.parent.path()} [{cls.name}]"
    return " ".join([path, *(f.synopsis() for f in cls.flags), *(p.synopsis() for p in cls.params)])


def _usage_line(cls: type[Command], desc: str, width: int) -> list[str]:
    left = synopsis(cls)
    if not desc:
        return [left]
    if len(left) > width:  # wrap the form itself, under the command's words
        lines = textwrap.wrap(left, width, subsequent_indent=" " * 8, break_long_words=False, break_on_hyphens=False)
        return lines + [" " * _DESC_COL + line for line in textwrap.wrap(desc, max(width - _DESC_COL, 20))]
    rest = max(width - _DESC_COL, 20)
    short = len(left) < _DESC_COL - 1
    first_width = rest if short else width - len(left) - 3
    if first_width < min(30, rest):  # no room beside a long form: start under it
        return [left] + [" " * _DESC_COL + line for line in textwrap.wrap(desc, rest)]
    wrapped = textwrap.wrap(desc, width=first_width)
    head = (left.ljust(_DESC_COL) if short else left + "   ") + wrapped[0]
    more = textwrap.wrap(" ".join(wrapped[1:]), rest) if len(wrapped) > 1 else []
    return [head] + [" " * _DESC_COL + line for line in more]


class OnOffCommand(Command):
    """A setting turned on or off.  Bare, it only shows the setting: no on/off command
    toggles, so typing one to look never changes anything."""

    hook = "set() and show()"
    params = (ON_OFF,)

    @final
    def run(self, repl: Repl, a: Args) -> None:
        state = a.value("state")
        if isinstance(state, bool):
            self.set(repl, state)
        self.show(repl, changed=isinstance(state, bool))

    @abstractmethod
    def set(self, repl: Repl, on: bool) -> None:
        raise NotImplementedError

    @abstractmethod
    def show(self, repl: Repl, *, changed: bool) -> None:
        raise NotImplementedError


class ViewCommand[T](Command):
    """A command that lists or shows something.  provide() gathers it as JSON-shaped data
    (dicts, lists, strings, numbers) and never prints; render() prints it, sanitizing what a
    server sent.  When provide() returns something empty, `empty` is printed instead.

    A flag that only changes how the data is printed (a width, a limit) is render()'s, which
    finds the parsed words in `self.args`; provide() gathers the same data whatever it says."""

    hook = "provide() and render()"
    empty: ClassVar[str] = ""
    args: Args

    @final
    def run(self, repl: Repl, a: Args) -> None:
        self.args = a
        data = self.provide(repl, a)
        repl.cache.flush_notes()
        if not data and self.empty:
            print(dim(self.empty))
            return
        self.render(repl, data)

    @abstractmethod
    def provide(self, repl: Repl, a: Args) -> T:
        raise NotImplementedError

    @abstractmethod
    def render(self, repl: Repl, data: T) -> None:
        raise NotImplementedError


class ListCommand(ViewCommand[list[JsonObject]]):
    """A list of things, each shown as lines(item)."""

    hook = "provide() and lines()"

    def render(self, repl: Repl, data: list[JsonObject]) -> None:
        for item in data:
            for line in self.lines(item):
                print(line)

    @abstractmethod
    def lines(self, item: JsonObject) -> list[str]:
        raise NotImplementedError


def resolve(word: str) -> type[Command] | None:
    return REGISTRY.get(ALIASES.get(word) or HIDDEN_ALIASES.get(word, word))


def all_words() -> set[str]:
    """What Tab offers as a first word: hidden aliases are left out."""
    return set(REGISTRY) | set(ALIASES)


def in_group(group: str) -> list[type[Command]]:
    """A topic's commands, in the order help shows them."""
    lead = TOPICS[group].lead
    return sorted((c for c in REGISTRY.values() if c.group == group),
                  key=lambda c: (lead.index(c.name) if c.name in lead else len(lead), c.name))


def display_tool_name(raw: str) -> str:
    """What a tool is called at the prompt: sanitized, no spaces, no builtin prefix, and no
    leading `$`, which starts a reference to a result or variable."""
    return sanitize(raw).replace(" ", "_").lstrip(BUILTIN_PREFIX + "$")
