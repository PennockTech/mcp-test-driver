# Copyright 2026 Phil Pennock — see LICENSE file.

"""/trace: showing traffic as it passes, and reading the trace history (decision 0020)."""

from __future__ import annotations

import json
import os
import re
import sys
from typing import TYPE_CHECKING

from ..color import cyan_out, dim, yellow_out
from ..messages import JsonObject
from ..render import human_size
from ..sanitize import sanitize
from ..tracelog import HISTORY, Comment, Message, Unavailable, parse_size
from ..transport.base import DEFAULT_TRACE_LIMIT, cut, set_trace_limit, trace_limit
from . import Args, Command, CommandError, Flag, OnOffCommand, Param, ViewCommand, positive_number, whole_number
from .saving import UNTRUSTED, Payload, SaveCommand, server_provenance

if TYPE_CHECKING:
    from ..repl import Repl

# /trace list cuts lines to this many columns when stdout is not a terminal.
NO_TTY_WIDTH = 160

_NON_ASCII = re.compile(r"[^\x00-\x7f]")
_NUMBER = re.compile(r"-?[0-9]+")


def message_number(word: str) -> int:
    """A message number: from 0, or negative to count back from the newest (-1)."""
    if not _NUMBER.fullmatch(word):
        raise ValueError(f"A message number is a whole number, from 0 or negative, not {sanitize(word)!r}")
    return int(word)


def _limit(word: str) -> int:
    return 0 if word.lower() == "off" else whole_number(word)


def _count(word: str) -> int:
    return 0 if word.lower() == "off" else whole_number(word)


def _ascii(text: str) -> str:
    """Text as the live trace shows it: non-ASCII as JSON \\u escapes, one column each."""
    return sanitize(_NON_ASCII.sub(lambda m: json.dumps(m[0])[1:-1], text))


def _arrow(direction: str) -> str:
    return cyan_out(direction) if direction == ">>>" else yellow_out(direction)


def _width() -> int:
    if sys.stdout.isatty():
        try:
            return os.get_terminal_size(sys.stdout.fileno()).columns
        except OSError:
            pass
    return NO_TTY_WIDTH


def _fit(head: str, body: str, tail: str, width: int) -> str:
    """head + body, with body cut and `tail` appended if the whole will not fit in width."""
    if width <= 0 or len(head) + len(body) <= width:
        return head + body
    return head + body[: max(width - len(head) - len(tail), 0)] + tail


def _entry(item: Message | Comment) -> JsonObject:
    """A history entry as data: a typed line, or a message with its JSON as text.  A dropped
    message has only the start of its text."""
    if isinstance(item, Comment):
        return {"typed": item.text}
    kept = item.preview if item.data is None else item.data
    return {"number": item.number, "direction": item.direction, "note": item.note, "size": item.size,
            "whole": item.data is not None, "text": kept.decode("utf-8", "ignore")}


def _list_line(m: JsonObject, width: int) -> str:
    note = f"{sanitize(m['note'])} " if m["note"] else ""
    head = f"{m['number']:>6} {m['direction']} {note}"
    text = m["text"] if width <= 0 else m["text"][:width]  # never fewer columns than characters
    if m["whole"]:
        line = _fit(head, _ascii(text), f"…[{human_size(m['size'])}]", width)
    else:
        # The start is never the whole message, so the marker always shows.
        tail = f"…[dropped, {human_size(m['size'])}]"
        line = _fit(head, _ascii(text) + tail, tail, width)
    return line.replace(m["direction"], _arrow(m["direction"]), 1)


class Trace(OnOffCommand, name="/trace", alias="/t", group="protocol", also="history log wire debug",
            summary="JSON-RPC protocol tracing; list and save past messages"):
    own_usage = "show the trace settings, or turn tracing on or off"
    notes = "Messages are recorded in the history even with tracing off."

    def set(self, repl: Repl, on: bool) -> None:
        repl.trace_enabled = on
        repl.session.transport.trace = on

    def show(self, repl: Repl, *, changed: bool) -> None:
        print(dim(f"Protocol tracing {'on' if repl.trace_enabled else 'off'}."))
        if not changed:
            show_limit()
            show_keep()


class TraceLimit(Command, parent=Trace, name="limit",
                 summary=f"cut each traced message past n octets (default {DEFAULT_TRACE_LIMIT}); 0 or off shows it whole"):
    params = (Param("n", convert=_limit, optional=True, shown="[<n>|off]"),)

    def run(self, repl: Repl, a: Args) -> None:
        n = a.opt_number("n")
        if n is not None:
            set_trace_limit(n or None)
        show_limit()


def show_limit() -> None:
    limit = trace_limit()
    print(dim(f"Traced messages are cut past {limit} octets." if limit else "Traced messages are shown whole."))


class TraceList(ViewCommand[JsonObject | None], parent=Trace, name="list",
                summary="number the n newest messages (default all), one line each, with the lines typed "
                        f"before them as # comments; WIDTH defaults to the terminal's, or {NO_TTY_WIDTH}; 0 is uncut"):
    flags = (Flag("-w", "width", value=whole_number, meta="WIDTH", attached=True),)
    params = (Param("n", convert=positive_number, optional=True),)
    empty = "The trace history is off; turn it on with /trace keep."

    def provide(self, repl: Repl, a: Args) -> JsonObject | None:
        if not HISTORY.enabled:
            return None
        items = HISTORY.entries(a.opt_number("n"))
        oldest = next((i.number for i in items if isinstance(i, Message)), None)
        # Say what is gone only when the list reaches back to it.
        dropped = oldest if oldest is not None and oldest == HISTORY.first() else 0
        return {"dropped": dropped, "entries": [_entry(i) for i in items]}

    def render(self, repl: Repl, data: JsonObject | None) -> None:
        if data is None:
            return
        width = self.args.opt_number("width")
        if width is None:
            width = _width()
        if data["dropped"]:
            print(dim(f"# messages 0–{data['dropped'] - 1} dropped from the history"))
        for e in data["entries"]:
            if "typed" in e:
                print(dim(_fit("# ", sanitize(e["typed"]), "…", width)))  # typed by the person, so not escaped
            else:
                print(_list_line(e, width))
        if all("typed" in e for e in data["entries"]):
            print(dim("No messages recorded yet."))


class TraceShow(ViewCommand[JsonObject], parent=Trace, name="show",
                summary="show message N (default -1, the newest; negative counts back), cut at the trace "
                        "limit; --limit=0 shows it whole"):
    flags = (Flag("--limit", "limit", value=whole_number, meta="<n>"),)
    params = (Param("N", convert=message_number, optional=True, shown="[<N>]"),)

    def provide(self, repl: Repl, a: Args) -> JsonObject:
        n = a.opt_number("N")
        return _entry(_message(-1 if n is None else n))

    def render(self, repl: Repl, data: JsonObject) -> None:
        limit = self.args.opt_number("limit")
        note = f"  {sanitize(data['note'])}" if data["note"] else ""
        head = f"{data['number']} {_arrow(data['direction'])}"
        if not data["whole"]:
            print(f"{head} {_ascii(data['text'])}…{note}")
            raise CommandError(_dropped(data["number"], data["size"]))
        # The same text the live trace shows: json.dumps escapes everything unprintable.
        text = json.dumps(json.loads(data["text"]))
        print(f"{head} {cut(text, trace_limit() if limit is None else limit or None)}{note}")


def _message(n: int) -> Message:
    try:
        return HISTORY.get(n)
    except Unavailable as e:
        raise CommandError(str(e)) from None


def _dropped(number: int, size: int) -> str:
    return (f"Message {number} ({human_size(size)}) was dropped: only the newest message of "
            f"{human_size(HISTORY.threshold)} or more is kept whole (see /trace keep).")


class TraceSave(SaveCommand, parent=Trace, name="save", summary="write message N, always whole, as one line of JSON"):
    params = (Param("N", convert=message_number), Param("file"))

    def fetch(self, repl: Repl, a: Args) -> Payload:
        m = _message(a.number("N"))
        if m.data is None:
            raise CommandError(_dropped(m.number, m.size))
        sent = m.direction == ">>>"
        return Payload(m.data + b"\n", server_provenance(repl, "application/json"),
                       f"message {m.number} ({'sent' if sent else 'received'}, JSON)",
                       advice="" if sent else UNTRUSTED)


class TraceKeep(Command, parent=Trace, name="keep",
                summary="how many messages, in how many octets (64M, 512k), the history keeps; only the "
                        "newest message of 1% of the size or more is kept whole; off stops recording"):
    params = (Param("count", convert=_count, optional=True, shown="[<count>|off]"),
              Param("size", convert=parse_size, optional=True, shown="[<size>]"))

    def run(self, repl: Repl, a: Args) -> None:
        count = a.opt_number("count")
        if count == 0:
            HISTORY.configure(count=0)
        elif count is not None:
            HISTORY.configure(count=count, size=a.opt_number("size"))
        show_keep()


def show_keep() -> None:
    if not HISTORY.enabled:
        print(dim("The trace history is off."))
        return
    print(dim(f"Keeping up to {HISTORY.count} messages in {human_size(HISTORY.size)}; only the newest "
              f"message of {human_size(HISTORY.threshold)} or more is kept whole."))
