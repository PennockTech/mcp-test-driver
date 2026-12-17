# Copyright 2026 Phil Pennock — see LICENSE file.

"""Session-level builtins: help, quit, tracing, reconnecting, the cache."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..color import dim, red
from ..sanitize import sanitize
from ..transport.base import DEFAULT_TRACE_LIMIT, set_trace_limit, trace_limit
from . import Arg, command

if TYPE_CHECKING:
    from ..repl import Repl


@command("/help", alias=("/h", "/?"), group="Session", arg=Arg.COMMAND,
         summary="Show help (or /help <tool|command>)")
def cmd_help(repl: Repl, rest: str) -> None:
    from ..completion import schedule_restore_input
    from ..helptext import show_context_help_for, show_general_help

    if rest.strip():
        show_context_help_for(repl.cache.completion, rest)
        # The F1 macro submits "/help <line>"; put the line back afterwards.
        schedule_restore_input(rest)
    else:
        show_general_help()


@command("/quit", alias="/q", group="Session", summary="Exit")
def cmd_quit(repl: Repl, rest: str) -> bool:
    return False


@command("/trace", alias="/t", group="Session", summary="Toggle JSON-RPC protocol tracing",
         usage="/trace [on|off]          toggle, or turn on or off\n"
               "/trace limit [<n>|off]   cut each traced message past n octets (default "
               f"{DEFAULT_TRACE_LIMIT});\n"
               "                         off shows it whole",
         words=("on", "off", "limit"))
def cmd_trace(repl: Repl, rest: str) -> None:
    words = rest.lower().split()
    if words[:1] == ["limit"]:
        _trace_limit_cmd(words[1:])
        return
    arg = words[0] if words else ""
    if arg in ("on", "off"):
        repl.trace_enabled = arg == "on"
    else:
        repl.trace_enabled = not repl.trace_enabled
    repl.session.transport.trace = repl.trace_enabled
    print(dim(f"Protocol tracing {'on' if repl.trace_enabled else 'off'}."))


def _trace_limit_cmd(args: list[str]) -> None:
    if len(args) > 1 or (args and args[0] != "off" and not args[0].isdigit()):
        print(red("Usage: /trace limit [<n>|off]"))
        return
    if args:
        set_trace_limit(None if args[0] == "off" else int(args[0]))
    limit = trace_limit()
    print(dim(f"Traced messages are cut past {limit} octets." if limit else "Traced messages are shown whole."))


@command("/reconnect", alias="/rc", group="Session",
         summary="Reconnect and re-negotiate with the server",
         usage=("/reconnect           reconnect to the same addresses\n"
                "/reconnect resolve   look hostnames up in DNS again first (they are pinned per session)"),
         words=("resolve",))
def cmd_reconnect(repl: Repl, rest: str) -> None:
    from ..negotiate import reconnect

    word = rest.strip()
    if word not in ("", "resolve"):
        print(red(f"Unknown /reconnect option {sanitize(word)!r}"))
        return
    if word == "resolve":
        net = getattr(repl.session.transport, "net", None) or repl.net
        if net is not None:
            net.pins.forget()
        print(dim("Forgot pinned DNS answers; hostnames are resolved again on the next connection."))
    reconnect(repl.session)
    repl.cache.fetch_advertised(repl.session)
    repl.refresh_readline()
    print(dim(f"Reconnected. {len(repl.cache.tools)} tools available."))


@command("/cache-flush", alias="/cf", group="Session",
         summary="Re-fetch tools, resources and prompts from the server")
def cmd_cache_flush(repl: Repl, rest: str) -> None:
    repl.cache.fetch_advertised(repl.session)
    repl.refresh_readline()
    print(dim(f"Cache flushed. {len(repl.cache.tools)} tools available."))
