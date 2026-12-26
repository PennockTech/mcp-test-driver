# Copyright 2026 Phil Pennock — see LICENSE file.

"""Builtins for discovery and for listening to unsolicited server messages."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from ..color import dim, yellow
from ..sanitize import safe_json, sanitize
from ..subscriptions import ListenRequest
from ..transport import HttpStatusError, HttpTransport, TransportError
from . import Args, Command, CommandError, Param

if TYPE_CHECKING:
    from ..repl import Repl

_DEFAULT_LISTEN_SECS = 30.0
_FILTER_WORDS = {"tools": "toolsListChanged", "prompts": "promptsListChanged", "resources": "resourcesListChanged",
                 "events": "eventsListChanged"}
_DEFAULT_WORDS = ("tools", "prompts", "resources")  # eventsListChanged is the Events extension's


class Discover(Command, name="/discover", group="server",
               summary="Send server/discover (2026-07-28) and show the result, in any era"):
    def run(self, repl: Repl, a: Args) -> None:
        repl.show(repl.session.send_request("server/discover"))


def _parse_listen(words: Sequence[str]) -> tuple[float, dict[str, Any]]:
    secs = _DEFAULT_LISTEN_SECS
    flt: dict[str, Any] = {}
    uris: list[str] = []
    for word in words:
        if word.replace(".", "", 1).isdigit():
            secs = float(word)
        elif word in _FILTER_WORDS:
            flt[_FILTER_WORDS[word]] = True
        else:
            uris.append(word)
    if uris:
        flt["resourceSubscriptions"] = uris
    if not flt:
        flt = {_FILTER_WORDS[w]: True for w in _DEFAULT_WORDS}
    return secs, flt


class Listen(Command, name="/listen", group="server", also="notification wait",
             summary="Listen for unsolicited server messages for a while (Ctrl-C stops)"):
    params = (Param("filter", rest=True, optional=True, choices=tuple(_FILTER_WORDS),
                    shown="[secs] [tools] [prompts] [resources] [events] [uri ...]"),)
    notes = ("2026-07-28: opens subscriptions/listen with the given filter (default: all\n"
             "list changes; URIs subscribe to resource updates).\n"
             "Earlier revisions over HTTP: opens the GET listening stream.\n"
             "stdio, earlier revisions: just waits, showing whatever arrives.")

    def run(self, repl: Repl, a: Args) -> None:
        _listen(repl, *_parse_listen((a.opt_text("filter") or "").split()))


def _listen(repl: Repl, secs: float, flt: dict[str, Any]) -> None:
    session = repl.session
    if session.state.era == "stateless":
        _listen_stateless(repl, secs, flt)
        return
    transport = session.transport
    opened = False
    if transport.kind == "http" and isinstance(transport, HttpTransport) and not transport.listening:
        try:
            transport.open_listen_stream()
            opened = True
        except HttpStatusError as e:
            if e.status == 405:
                print(dim("Server does not offer a GET listening stream (405); waiting on open streams only."))
            else:
                raise
    print(dim(f"Listening for {secs:g}s (Ctrl-C to stop)..."))
    try:
        _drain_for(repl, secs)
    finally:
        if opened and isinstance(transport, HttpTransport):
            transport.close_listen_stream()


def _drain_for(repl: Repl, secs: float, stop: Callable[[], bool] = lambda: False) -> None:
    """Show incoming messages until time runs out, `stop()` says so, or Ctrl-C."""
    try:
        repl.session.serve_until(stop, secs)
    except KeyboardInterrupt:
        print()


def _listen_stateless(repl: Repl, secs: float, flt: dict[str, Any]) -> None:
    session = repl.session
    r = ListenRequest(session, flt)
    print(dim(f"subscriptions/listen {safe_json(flt, indent=None)} for {secs:g}s (Ctrl-C to stop)..."))
    try:
        session.open_request(r)
        _drain_for(repl, secs, lambda: r.ended is not None)
        if r.response is not None and r.error is not None:
            repl.remember(r.response)
            raise r.error
        if r.ended is not None:
            print(yellow(f"The subscription is over: {sanitize(r.ended)}."))
            return
        session.stop_request(r, "listen period over")
        r.note_if_unconfirmed()
    except TransportError as e:
        raise CommandError(f"Transport error: {sanitize(str(e))}") from e
