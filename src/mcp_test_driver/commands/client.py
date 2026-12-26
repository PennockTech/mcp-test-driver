# Copyright 2026 Phil Pennock — see LICENSE file.

"""Builtins for the client side: which capabilities we declare."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from ..color import bold, dim
from ..sanitize import safe_json
from ..messages import JsonObject
from . import Args, Command, OnOffCommand, Param, ViewCommand

if TYPE_CHECKING:
    from ..repl import Repl

_REQUIRES_RECONNECT = "Handshake-era servers see this after /reconnect."


def _client(repl: Repl) -> JsonObject:
    session = repl.session
    per_request = (["progress tokens"] if session.progress else []) + (
        ["OpenTelemetry traceparent"] if session.otel else [])
    return {"capabilities": session.client_capabilities(), "per_request": per_request}


def _render_client(data: JsonObject) -> None:
    caps = data["capabilities"]
    print(f"  {bold('capabilities')}: {safe_json(caps, indent=None) if caps else dim('(none)')}")
    if data["per_request"]:
        print(f"  {bold('per-request')}: {', '.join(data['per_request'])}")


def _status(repl: Repl) -> None:
    _render_client(_client(repl))


class Client(ViewCommand[JsonObject], name="/client", group="client",
             summary="Show the capabilities and per-request options we send"):
    def provide(self, repl: Repl, a: Args) -> JsonObject:
        return _client(repl)

    def render(self, repl: Repl, data: JsonObject) -> None:
        _render_client(data)


class Elicitation(Command, name="/elicitation", group="client",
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
        from ..report import resume_line

        modes = a.value("modes")
        repl.session.enable_elicitation(ConsolePrompter(suspend_completion, partial(resume_line, repl.session)),
                                        modes if isinstance(modes, frozenset) else frozenset({"form", "url"}))
        _status(repl)
        print(dim(_REQUIRES_RECONNECT))


class ElicitationOff(Command, parent=Elicitation, name="off", summary="stop declaring elicitation"):
    def run(self, repl: Repl, a: Args) -> None:
        repl.session.disable("elicitation/create")
        _status(repl)
        print(dim(_REQUIRES_RECONNECT))


class Sampling(OnOffCommand, name="/sampling", group="client",
               summary="Answer server sampling requests yourself (you play the LLM)"):
    own_usage = "show the client capabilities, or turn sampling on or off"

    def set(self, repl: Repl, on: bool) -> None:
        from ..completion import suspend_completion
        from ..interactive import ConsolePrompter
        from ..report import resume_line

        if on:
            repl.session.enable_sampling(ConsolePrompter(suspend_completion, partial(resume_line, repl.session)))
        else:
            repl.session.disable("sampling/createMessage")

    def show(self, repl: Repl, *, changed: bool) -> None:
        _status(repl)
        if changed:
            print(dim(_REQUIRES_RECONNECT))


class Progress(OnOffCommand, name="/progress", group="client",
               summary="Attach progress tokens to calls, so servers can report progress"):
    own_usage = "show whether progress tokens are sent, or turn them on or off"

    def set(self, repl: Repl, on: bool) -> None:
        repl.session.progress = on

    def show(self, repl: Repl, *, changed: bool) -> None:
        print(dim(f"Progress tokens {'on' if repl.session.progress else 'off'}."))


class Otel(OnOffCommand, name="/otel", group="client",
           summary="Send an OpenTelemetry traceparent with each request (printed, for correlation)"):
    own_usage = "show whether a traceparent is sent, or turn it on or off"

    def set(self, repl: Repl, on: bool) -> None:
        repl.session.otel = on

    def show(self, repl: Repl, *, changed: bool) -> None:
        print(dim(f"traceparent {'on' if repl.session.otel else 'off'}."))
