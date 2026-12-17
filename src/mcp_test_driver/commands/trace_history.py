# Copyright 2026 Phil Pennock — see LICENSE file.

"""/trace list, show, save and keep: reading the trace history (decision 0020)."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from ..color import cyan_out, dim, red, yellow_out
from ..provenance import Provenance
from ..render import human_size
from ..sanitize import sanitize
from ..tracelog import HISTORY, Comment, Message, Unavailable, parse_size
from ..transport.base import cut, trace_limit
from .saving import save_args, save_to_file

if TYPE_CHECKING:
    from ..repl import Repl

# /trace list cuts lines to this many columns when stdout is not a terminal.
NO_TTY_WIDTH = 160

_NON_ASCII = re.compile(r"[^\x00-\x7f]")
_NUMBER = re.compile(r"-?[0-9]+")


def _message_number(word: str) -> int | None:
    """A message number: positive, or negative to count back from the newest (-1)."""
    if not _NUMBER.fullmatch(word) or int(word) == 0:
        return None
    return int(word)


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


def _list_line(m: Message, width: int) -> str:
    note = f"{sanitize(m.note)} " if m.note else ""
    head = f"{m.number:>6} {m.direction} {note}"
    if m.data is None:
        # The preview is never the whole message, so the marker always shows.
        body = _ascii(m.preview.decode("utf-8", "ignore"))
        tail = f"…[dropped, {human_size(m.size)}]"
        line = _fit(head, body + tail, tail, width)
    else:
        raw = m.data if width <= 0 else m.data[:width]  # never fewer columns than octets
        body = _ascii(raw.decode("utf-8", "ignore"))
        line = _fit(head, body, f"…[{human_size(m.size)}]", width)
    return line.replace(m.direction, _arrow(m.direction), 1)


def trace_list(words: list[str]) -> None:
    usage = "Usage: /trace list [-w WIDTH] [n]"
    width: int | None = None
    newest: int | None = None
    args = list(words)
    while args:
        word = args.pop(0)
        if word == "-w" and args and args[0].isdigit():
            width = int(args.pop(0))
        elif word.startswith("-w") and word[2:].isdigit():
            width = int(word[2:])
        elif word.isdigit() and int(word) > 0 and newest is None:
            newest = int(word)
        else:
            print(red(usage))
            return
    if not HISTORY.enabled:
        print(dim("The trace history is off; turn it on with /trace keep."))
        return
    if width is None:
        width = _width()
    items = HISTORY.entries(newest)
    messages = [i for i in items if isinstance(i, Message)]
    first = HISTORY.first()
    if messages and messages[0].number == first and first > 1:
        print(dim(f"# messages 1–{first - 1} dropped from the history"))
    for item in items:
        if isinstance(item, Comment):
            print(dim(_fit("# ", sanitize(item.text), "…", width)))  # typed by the person, so not escaped
        else:
            print(_list_line(item, width))
    if not messages:
        print(dim("No messages recorded yet."))


def trace_show(words: list[str]) -> None:
    usage = "Usage: /trace show [--limit=<n>] [<N>]   (N may be negative: -1 is the newest)"
    limit = trace_limit()
    n = -1
    args = list(words)
    seen_n = False
    while args:
        word = args.pop(0)
        if word.startswith("--limit="):
            value = word.removeprefix("--limit=")
        elif word == "--limit" and args:
            value = args.pop(0)
        elif (number := _message_number(word)) is not None and not seen_n:
            n, seen_n = number, True
            continue
        else:
            print(red(usage))
            return
        if not value.isdigit():
            print(red(usage))
            return
        limit = int(value) or None
    try:
        m = HISTORY.get(n)
    except Unavailable as e:
        print(red(str(e)))
        return
    note = f"  {sanitize(m.note)}" if m.note else ""
    if m.data is None:
        text = _ascii(m.preview.decode("utf-8", "ignore"))
        print(f"{m.number} {_arrow(m.direction)} {text}…{note}")
        print(red(_dropped(m)))
        return
    # The same text the live trace shows: json.dumps escapes everything unprintable.
    text = json.dumps(json.loads(m.data))
    print(f"{m.number} {_arrow(m.direction)} {cut(text, limit)}{note}")


def _dropped(m: Message) -> str:
    return (f"Message {m.number} ({human_size(m.size)}) was dropped: only the newest message of "
            f"{human_size(HISTORY.threshold)} or more is kept whole (see /trace keep).")


def trace_save(repl: Repl, words: list[str]) -> None:
    usage = "Usage: /trace save [-f] <N> <file>   (N may be negative: -1 is the newest)"
    force, args = save_args(words)
    if len(args) != 2 or (n := _message_number(args[0])) is None:
        print(red(usage))
        return
    try:
        m = HISTORY.get(n)
    except Unavailable as e:
        print(red(str(e)))
        return
    if m.data is None:
        print(red(_dropped(m)))
        return
    path = Path(args[1])
    prov = Provenance(referrer_url=getattr(repl.session.transport, "url", None), mime_type="application/json")
    data = m.data + b"\n"
    if save_to_file(path, data, prov, force=force):
        sent = "sent" if m.direction == ">>>" else "received"
        print(dim(f"Wrote message {m.number} ({sent}, {len(data)} octets of JSON) to {path}."))


def trace_keep(words: list[str]) -> None:
    usage = "Usage: /trace keep [<count>] [<size>] | /trace keep off"
    if words == ["off"]:
        HISTORY.configure(count=0)
    elif words:
        if len(words) > 2 or not words[0].isdigit():
            print(red(usage))
            return
        try:
            size = parse_size(words[1]) if len(words) > 1 else None
        except ValueError:
            print(red(usage))
            return
        HISTORY.configure(count=int(words[0]), size=size)
    if not HISTORY.enabled:
        print(dim("The trace history is off."))
        return
    print(dim(f"Keeping up to {HISTORY.count} messages in {human_size(HISTORY.size)}; only the newest "
              f"message of {human_size(HISTORY.threshold)} or more is kept whole."))
