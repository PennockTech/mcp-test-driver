# Copyright 2026 Phil Pennock — see LICENSE file.

"""Registry of REPL builtin commands.

One table drives dispatch, /help, and tab-completion.  Command modules
register themselves with @command; importing this package loads them all.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from ..sanitize import sanitize

if TYPE_CHECKING:
    from ..repl import Repl

# Builtin command prefix.  Tool names are stripped of this prefix during
# sanitization so that a malicious server cannot shadow builtins.
BUILTIN_PREFIX = "/"


def display_tool_name(raw: str) -> str:
    """What a tool is called at the prompt: sanitized, no spaces, no builtin prefix."""
    return sanitize(raw).replace(" ", "_").lstrip(BUILTIN_PREFIX)


class Arg(StrEnum):
    """What a command's first argument is, for tab-completion."""

    NONE = "none"
    TOOL = "tool"
    PROMPT = "prompt"
    RESOURCE = "resource"
    RESOURCE_TARGET = "resource_target"  # a listed URI, or a resource's unambiguous name
    COMMAND = "command"
    METHOD = "method"
    LEVEL = "level"
    APP = "app"
    SKILL = "skill"
    FREE = "free"


# Display order of groups in /help.
GROUPS = ("Tools", "Resources", "Prompts", "Server", "Client", "Protocol", "Diagnostics", "Auth", "Session")

class CommandError(Exception):
    """A command could not do what was asked.  The REPL prints the text in red and
    counts a failure, so `--exec` exits 1.  The text is printed as given: sanitize
    anything a server supplied before putting it in."""


class UsageError(CommandError):
    """The words typed do not fit the command: the REPL prints why, when given, and the
    command's usage."""


def on_off(word: str) -> bool | None:
    """An on/off command's argument: True for on, False for off, None for nothing typed,
    which every such command takes as "show the state", never as a toggle."""
    match word.strip().lower():
        case "":
            return None
        case "on":
            return True
        case "off":
            return False
        case _:
            raise UsageError(f"Expected on or off, not {sanitize(word.strip())!r}")


# A handler returns False to end the REPL; anything else continues.
Handler = Callable[["Repl", str], "bool | None"]


@dataclass(frozen=True)
class Command:
    name: str
    aliases: tuple[str, ...]
    summary: str
    usage: str
    group: str
    arg: Arg
    func: Handler
    # Literal words accepted as the first argument (completed with Tab).
    words: tuple[str, ...] = ()
    # What follows one of those words (after any -flags), for Tab.
    word_args: Mapping[str, Arg] = field(default_factory=dict)


REGISTRY: dict[str, Command] = {}
ALIASES: dict[str, str] = {}
# Old names kept working after a rename, but left out of /help and Tab so they fade away.
HIDDEN_ALIASES: dict[str, str] = {}


def command(
    name: str,
    *,
    summary: str,
    group: str,
    alias: str | tuple[str, ...] = (),
    usage: str = "",
    arg: Arg = Arg.NONE,
    words: tuple[str, ...] = (),
    word_args: Mapping[str, Arg] | None = None,
    hidden_alias: tuple[str, ...] = (),
) -> Callable[[Handler], Handler]:
    assert name.startswith(BUILTIN_PREFIX) and group in GROUPS, name
    aliases = (alias,) if isinstance(alias, str) and alias else tuple(alias)

    def register(func: Handler) -> Handler:
        taken = REGISTRY.keys() | ALIASES.keys() | HIDDEN_ALIASES.keys()
        if name in taken or any(a in taken for a in (*aliases, *hidden_alias)):
            raise ValueError(f"duplicate command {name}")
        REGISTRY[name] = Command(name, aliases, summary, usage or name, group, arg, func, words,
                                 dict(word_args or {}))
        for a in aliases:
            ALIASES[a] = name
        for a in hidden_alias:
            HIDDEN_ALIASES[a] = name
        return func

    return register


def resolve(word: str) -> Command | None:
    return REGISTRY.get(ALIASES.get(word) or HIDDEN_ALIASES.get(word, word))


def all_words() -> set[str]:
    """What Tab offers as a first word: hidden aliases are left out."""
    return set(REGISTRY) | set(ALIASES)


def by_group() -> list[tuple[str, list[Command]]]:
    out = []
    for g in GROUPS:
        cmds = sorted((c for c in REGISTRY.values() if c.group == g), key=lambda c: c.name)
        if cmds:
            out.append((g, cmds))
    return out


# Register the command modules.  Imported last: they use `command` above.
from . import client, core, diag, ext, protocol_cmds, server, streams, web  # noqa: E402, F401  # isort: skip
