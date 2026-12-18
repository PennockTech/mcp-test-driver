# Copyright 2026 Phil Pennock — see LICENSE file.

"""Session-level builtins: help, quit, reconnecting, the cache.  /trace is in trace_history.py."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..color import dim
from . import Arg, Args, Command, Param

if TYPE_CHECKING:
    from ..repl import Repl


class Help(Command, name="/help", alias=("/h", "/?"), group="Session",
           summary="Show help (or /help <tool|command>)"):
    params = (Param("topic", rest=True, optional=True, complete=Arg.COMMAND, shown="[<tool|command>]",
                    verbatim=True),)

    def run(self, repl: Repl, a: Args) -> None:
        from ..completion import schedule_restore_input
        from ..helptext import show_context_help_for, show_general_help

        topic = a.opt_text("topic")
        if topic:
            show_context_help_for(repl.cache.completion, topic)
            # The F1 macro submits "/help <line>"; put the line back afterwards.
            schedule_restore_input(topic)
        else:
            show_general_help()


class Quit(Command, name="/quit", alias="/q", group="Session", summary="Exit"):
    def run(self, repl: Repl, a: Args) -> bool:
        return False


class Reconnect(Command, name="/reconnect", alias="/rc", group="Session",
                summary="Reconnect and re-negotiate with the server"):
    own_usage = "reconnect to the same addresses"

    def run(self, repl: Repl, a: Args) -> None:
        _reconnect(repl)


def _reconnect(repl: Repl) -> None:
    from ..negotiate import reconnect

    reconnect(repl.session)
    repl.cache.fetch_advertised(repl.session)
    repl.refresh_readline()
    print(dim(f"Reconnected. {len(repl.cache.tools)} tools available."))


class ReconnectResolve(Command, parent=Reconnect, name="resolve",
                       summary="look hostnames up in DNS again first (they are pinned per session)"):
    def run(self, repl: Repl, a: Args) -> None:
        net = getattr(repl.session.transport, "net", None) or repl.net
        if net is not None:
            net.pins.forget()
        print(dim("Forgot pinned DNS answers; hostnames are resolved again on the next connection."))
        _reconnect(repl)


class CacheFlush(Command, name="/cache-flush", alias="/cf", group="Session",
                 summary="Re-fetch tools, resources and prompts from the server"):
    def run(self, repl: Repl, a: Args) -> None:
        repl.cache.fetch_advertised(repl.session)
        repl.refresh_readline()
        print(dim(f"Cache flushed. {len(repl.cache.tools)} tools available."))
