# Copyright 2026 Phil Pennock — see LICENSE file.

"""Builtins for the client side: which capabilities we declare."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..color import bold, dim
from ..sanitize import safe_json
from . import CommandError, UsageError, command, on_off

if TYPE_CHECKING:
    from ..repl import Repl

_REQUIRES_RECONNECT = "Handshake-era servers see this after /reconnect."


def _status(repl: Repl) -> None:
    caps = repl.session.client_capabilities()
    print(f"  {bold('capabilities')}: {safe_json(caps, indent=None) if caps else dim('(none)')}")
    flags = []
    if repl.session.progress:
        flags.append("progress tokens")
    if repl.session.otel:
        flags.append("OpenTelemetry traceparent")
    if flags:
        print(f"  {bold('per-request')}: {', '.join(flags)}")


@command("/client", group="Client", summary="Show the capabilities and per-request options we send")
def cmd_client(repl: Repl, rest: str) -> None:
    _status(repl)


@command(
    "/elicitation",
    group="Client",
    summary="Answer server elicitation requests interactively",
    usage="/elicitation                    show the client capabilities\n"
          "/elicitation on [form|url|form,url]\n/elicitation off",
    words=("on", "off"),
)
def cmd_elicitation(repl: Repl, rest: str) -> None:
    from ..completion import suspend_completion
    from ..interactive import ConsolePrompter

    words = rest.split()
    state = on_off(words[0] if words else "")
    if state is None:
        _status(repl)
        return
    if len(words) > (2 if state else 1):
        raise UsageError
    if not state:
        repl.session.disable("elicitation/create")
    else:
        modes = frozenset((words[1] if len(words) > 1 else "form,url").split(","))
        if not modes <= {"form", "url"}:
            raise CommandError("Modes are form and/or url.")
        repl.session.enable_elicitation(ConsolePrompter(suspend_completion), modes)
    _status(repl)
    print(dim(_REQUIRES_RECONNECT))


@command(
    "/sampling",
    group="Client",
    summary="Answer server sampling requests yourself (you play the LLM)",
    usage="/sampling [on|off]    show the client capabilities, or turn sampling on or off",
    words=("on", "off"),
)
def cmd_sampling(repl: Repl, rest: str) -> None:
    from ..completion import suspend_completion
    from ..interactive import ConsolePrompter

    state = on_off(rest)
    if state:
        repl.session.enable_sampling(ConsolePrompter(suspend_completion))
    elif state is False:
        repl.session.disable("sampling/createMessage")
    _status(repl)
    if state is not None:
        print(dim(_REQUIRES_RECONNECT))


@command(
    "/progress",
    group="Client",
    summary="Attach progress tokens to calls, so servers can report progress",
    usage="/progress [on|off]    show whether progress tokens are sent, or turn them on or off",
    words=("on", "off"),
)
def cmd_progress(repl: Repl, rest: str) -> None:
    state = on_off(rest)
    if state is not None:
        repl.session.progress = state
    print(dim(f"Progress tokens {'on' if repl.session.progress else 'off'}."))


@command(
    "/otel",
    group="Client",
    summary="Send an OpenTelemetry traceparent with each request (printed, for correlation)",
    usage="/otel [on|off]        show whether a traceparent is sent, or turn it on or off",
    words=("on", "off"),
)
def cmd_otel(repl: Repl, rest: str) -> None:
    state = on_off(rest)
    if state is not None:
        repl.session.otel = state
    print(dim(f"traceparent {'on' if repl.session.otel else 'off'}."))
