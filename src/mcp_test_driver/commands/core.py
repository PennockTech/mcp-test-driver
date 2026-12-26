# Copyright 2026 Phil Pennock — see LICENSE file.

"""Session-level builtins: help, quit, reconnecting, the cache.  /trace is in trace_history.py."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING

from ..color import dim
from . import Arg, Args, Command, Param

if TYPE_CHECKING:
    from ..repl import Repl


class Help(Command, name="/help", alias=("/h", "/?"), group="session",
           also="search",
           summary="Show the help topics, or help on one, a command or a tool; other words are searched for"):
    params = (Param("topic", rest=True, optional=True, complete=Arg.HELP,
                    shown="[<topic|command|tool|words>]", verbatim=True),)

    def run(self, repl: Repl, a: Args) -> None:
        from ..completion import schedule_restore_input
        from ..helptext import is_input_line, show_context_help_for, show_general_help

        topic = a.opt_text("topic")
        if topic:
            show_context_help_for(repl.cache.completion, topic)
            # The F1 macro submits "/help <line>"; put the line back afterwards, but not a
            # topic or a search, which only /help itself could take.
            if is_input_line(repl.cache.completion, topic):
                schedule_restore_input(topic)
        else:
            show_general_help()


class Quit(Command, name="/quit", alias="/q", group="session", also="leave bye stop", summary="Exit"):
    def run(self, repl: Repl, a: Args) -> bool:
        return False


class Reconnect(Command, name="/reconnect", alias="/rc", group="session", also="restart",
                summary="Reconnect and re-negotiate with the server"):
    own_usage = "reconnect to the same addresses"

    def run(self, repl: Repl, a: Args) -> None:
        _reconnect(repl)


def _reconnect(repl: Repl) -> None:
    from ..negotiate import reconnect

    old = repl.session.state
    before = (old.instructions, copy.deepcopy(old.capabilities))
    reconnect(repl.session)
    state = repl.session.state  # reconnecting starts a new one
    repl.events.forget()
    repl.cache.fetch_advertised(repl.session)
    repl.refresh_readline()
    print(dim(f"Reconnected. {len(repl.cache.tools)} tools available."))
    # $0 is now the new handshake; say what changed, since nothing else would.
    changed = [what for what, old, new in (("instructions", before[0], state.instructions),
                                           ("capabilities", before[1], state.capabilities)) if old != new]
    if changed:
        print(dim(f"The server's {' and '.join(changed)} changed: $0 holds the new handshake"
                  + ("; /info instructions shows them." if "instructions" in changed else ", as $0.capabilities.")))


class ReconnectResolve(Command, parent=Reconnect, name="resolve",
                       summary="look hostnames up in DNS again first (they are pinned per session)"):
    def run(self, repl: Repl, a: Args) -> None:
        net = repl.session.transport.net or repl.net
        if net is not None:
            net.pins.forget()
        print(dim("Forgot pinned DNS answers; hostnames are resolved again on the next connection."))
        _reconnect(repl)


class CacheFlush(Command, name="/cache-flush", alias="/cf", group="session", also="refresh reload",
                 summary="Re-fetch tools, resources and prompts from the server"):
    def run(self, repl: Repl, a: Args) -> None:
        repl.cache.fetch_advertised(repl.session)
        repl.refresh_readline()
        print(dim(f"Cache flushed. {len(repl.cache.tools)} tools available."))
