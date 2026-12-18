# Copyright 2026 Phil Pennock — see LICENSE file.

"""Builtins for the client side: which capabilities we declare."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..color import bold, dim
from ..sanitize import safe_json
from . import Args, Command, OnOffCommand, Param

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


class Client(Command, name="/client", group="Client",
             summary="Show the capabilities and per-request options we send"):
    def run(self, repl: Repl, a: Args) -> None:
        _status(repl)


class Elicitation(Command, name="/elicitation", group="Client",
                  summary="Answer server elicitation requests interactively"):
    own_usage = "show the client capabilities"

    def run(self, repl: Repl, a: Args) -> None:
        _status(repl)


def _modes(word: str) -> frozenset[str]:
    modes = frozenset(word.split(","))
    if not modes <= {"form", "url"}:
        raise ValueError("Modes are form and/or url.")
    return modes


class ElicitationOn(Command, parent=Elicitation, name="on", summary="answer elicitations in these modes"):
    params = (Param("modes", convert=_modes, optional=True, shown="[form|url|form,url]"),)

    def run(self, repl: Repl, a: Args) -> None:
        from ..completion import suspend_completion
        from ..interactive import ConsolePrompter

        modes = a.value("modes")
        repl.session.enable_elicitation(ConsolePrompter(suspend_completion),
                                        modes if isinstance(modes, frozenset) else frozenset({"form", "url"}))
        _status(repl)
        print(dim(_REQUIRES_RECONNECT))


class ElicitationOff(Command, parent=Elicitation, name="off", summary="stop declaring elicitation"):
    def run(self, repl: Repl, a: Args) -> None:
        repl.session.disable("elicitation/create")
        _status(repl)
        print(dim(_REQUIRES_RECONNECT))


class Sampling(OnOffCommand, name="/sampling", group="Client",
               summary="Answer server sampling requests yourself (you play the LLM)"):
    own_usage = "show the client capabilities, or turn sampling on or off"

    def set(self, repl: Repl, on: bool) -> None:
        from ..completion import suspend_completion
        from ..interactive import ConsolePrompter

        if on:
            repl.session.enable_sampling(ConsolePrompter(suspend_completion))
        else:
            repl.session.disable("sampling/createMessage")

    def show(self, repl: Repl, *, changed: bool) -> None:
        _status(repl)
        if changed:
            print(dim(_REQUIRES_RECONNECT))


class Progress(OnOffCommand, name="/progress", group="Client",
               summary="Attach progress tokens to calls, so servers can report progress"):
    own_usage = "show whether progress tokens are sent, or turn them on or off"

    def set(self, repl: Repl, on: bool) -> None:
        repl.session.progress = on

    def show(self, repl: Repl, *, changed: bool) -> None:
        print(dim(f"Progress tokens {'on' if repl.session.progress else 'off'}."))


class Otel(OnOffCommand, name="/otel", group="Client",
           summary="Send an OpenTelemetry traceparent with each request (printed, for correlation)"):
    own_usage = "show whether a traceparent is sent, or turn it on or off"

    def set(self, repl: Repl, on: bool) -> None:
        repl.session.otel = on

    def show(self, repl: Repl, *, changed: bool) -> None:
        print(dim(f"traceparent {'on' if repl.session.otel else 'off'}."))
