# Copyright 2026 Phil Pennock — see LICENSE file.

"""The trace history: recent JSON-RPC messages, kept whole and numbered (decision 0020).

Every message sent or received is recorded here, whether or not tracing
is shown, so `/trace save` can write one out in full long after its trace
line scrolled away.  Lines the person typed are kept between them as
comments, like a shell history file.

Memory is bounded by one budget, `size`.  A message of `size / 100`
octets or more is *large*; any other is *small*:

- Small messages, and the typed lines, share the budget and are dropped
  oldest first.  None is as big as 1% of the budget, so the newest 100
  small messages always fit: one huge reply cannot push them all out.
- Only the newest large message is kept whole.  An older one shrinks to
  a stub that keeps its number and a short preview, so numbering never
  has gaps while the message is listed.
- At most `count` messages are kept, so a run of pings cannot pile up.

The worst case is the budget plus one message, and a received message is
already capped by MAX_LINE_BYTES / MAX_RESPONSE_BYTES.

A message is kept as our own compact JSON serialization of what was
parsed or sent, not the bytes on the wire: key order survives, but
whitespace and escapes may differ and duplicate keys collapse.  That is
enough while MCP is JSON; if MCP ever carries non-JSON payloads,
recording the wire bytes should be reconsidered (decision 0020).

Messages are recorded on the main thread, but a lock keeps the ring
consistent if that ever changes.
"""

from __future__ import annotations

import json
import re
import threading
from collections import deque
from dataclasses import dataclass
from typing import Any

DEFAULT_COUNT = 1000
DEFAULT_SIZE = 64 * 1024 * 1024
# How much of a dropped large message its stub keeps for listing.
STUB_PREVIEW = 200

_SIZE = re.compile(r"([0-9]+)\s*([kmg]?)(?:i?b)?", re.IGNORECASE)


@dataclass
class Message:
    number: int
    direction: str  # ">>>" sent, "<<<" received
    note: str
    size: int  # octets of the whole serialization, kept after it is dropped
    data: bytes | None  # None once a newer large message has replaced it
    preview: bytes


@dataclass
class Comment:
    text: str


type Entry = Message | Comment


class Unavailable(LookupError):
    """The message asked for is not (or no longer) in the history."""


def serialize(msg: Any) -> bytes:
    """Compact UTF-8 JSON; \\u escapes only where a lone surrogate would not encode."""
    text = json.dumps(msg, separators=(",", ":"), ensure_ascii=False)
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(msg, separators=(",", ":")).encode("ascii")


def parse_size(text: str) -> int:
    """Octets from 65536, 512k, 64M or 1GiB (powers of 1024).  Raises ValueError."""
    m = _SIZE.fullmatch(text.strip())
    if not m:
        raise ValueError(f"not a size: {text!r}")
    return int(m[1]) * 1024 ** " kmg".index(m[2].lower() or " ")


def _preview(data: bytes) -> bytes:
    return data[:STUB_PREVIEW].decode("utf-8", "ignore").encode("utf-8")


class TraceHistory:
    def __init__(self, count: int = DEFAULT_COUNT, size: int = DEFAULT_SIZE) -> None:
        self._lock = threading.Lock()
        self._items: deque[Entry] = deque()
        self._count = count
        self._size = size
        self._small_bytes = 0
        self._messages = 0
        self._comments = 0
        self._large: Message | None = None
        self._last = -1  # number of the newest message ever recorded; messages count from 0

    # ── configuration ──────────────────────────────────────────────────

    @property
    def count(self) -> int:
        return self._count

    @property
    def size(self) -> int:
        return self._size

    @property
    def threshold(self) -> int:
        """Messages this big or bigger are large: only the newest is kept whole."""
        return max(self._size // 100, 1)

    @property
    def enabled(self) -> bool:
        return self._count > 0 and self._size > 0

    def configure(self, count: int | None = None, size: int | None = None) -> None:
        """Change the limits and apply them now; a count or size of 0 turns history off and empties it."""
        with self._lock:
            if count is not None:
                self._count = max(count, 0)
            if size is not None:
                self._size = max(size, 0)
            if not self.enabled:
                self._clear()
                return
            self._reclassify()
            self._evict()

    def clear(self) -> None:
        with self._lock:
            self._clear()
            self._last = -1

    def _clear(self) -> None:
        self._items.clear()
        self._small_bytes = self._messages = self._comments = 0
        self._large = None

    def _reclassify(self) -> None:
        """Recount after the threshold moved: keep only the newest large message whole."""
        self._small_bytes = 0
        self._large = None
        for item in reversed(self._items):
            if isinstance(item, Comment):
                self._small_bytes += len(item.text.encode("utf-8", "replace"))
            elif item.data is None:
                continue
            elif item.size >= self.threshold:
                if self._large is None:
                    self._large = item
                else:
                    item.data = None
            else:
                self._small_bytes += item.size

    # ── recording ──────────────────────────────────────────────────────

    def record(self, direction: str, msg: Any, note: str = "") -> None:
        if not self.enabled:
            return
        data = serialize(msg)
        with self._lock:
            self._last += 1
            m = Message(self._last, direction, note, len(data), data, _preview(data))
            if m.size >= self.threshold:
                if self._large is not None:
                    self._large.data = None
                self._large = m
            else:
                self._small_bytes += m.size
            self._items.append(m)
            self._messages += 1
            self._evict()

    def comment(self, text: str) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._items.append(Comment(text))
            self._comments += 1
            self._small_bytes += len(text.encode("utf-8", "replace"))
            self._evict()

    def _evict(self) -> None:
        while self._items and (self._messages > self._count or self._comments > self._count
                               or self._small_bytes > self._size):
            item = self._items.popleft()
            if isinstance(item, Comment):
                self._comments -= 1
                self._small_bytes -= len(item.text.encode("utf-8", "replace"))
                continue
            self._messages -= 1
            if item is self._large:
                self._large = None
            elif item.data is not None:
                self._small_bytes -= item.size

    # ── reading ────────────────────────────────────────────────────────

    @property
    def last(self) -> int:
        return self._last

    def first(self) -> int | None:
        """Number of the oldest message still listed, or None if none is."""
        with self._lock:
            return next((i.number for i in self._items if isinstance(i, Message)), None)

    def resolve(self, n: int) -> int:
        """A message number from n; -1 is the newest, -2 the one before, and so on."""
        return self._last + 1 + n if n < 0 else n

    def get(self, n: int) -> Message:
        """Message n (negative counts back from the newest).  Raises Unavailable saying why."""
        number = self.resolve(n)
        with self._lock:
            if self._last < 0:
                raise Unavailable("No messages have been recorded yet.")
            if number < 0 or number > self._last:
                raise Unavailable(f"No message {n}: messages are numbered 0 to {self._last}.")
            found = next((i for i in self._items if isinstance(i, Message) and i.number == number), None)
            if found is None:
                oldest = next((i.number for i in self._items if isinstance(i, Message)), None)
                where = f"the oldest kept is {oldest}" if oldest else "none are kept now"
                raise Unavailable(f"Message {number} has been dropped from the history; {where}.")
            return found

    def find_received(self, data: bytes, within: int = 50) -> int | None:
        """The number of a recently received message serialized as `data`, or None.

        Results find their message this way: the response was recorded on
        its way in, just before the REPL saw it.
        """
        with self._lock:
            for item in list(reversed(self._items))[:within]:
                if (isinstance(item, Message) and item.direction == "<<<" and item.size == len(data)
                        and item.data == data):
                    return item.number
        return None

    def find_request(self, request_id: object, within: int = 50) -> dict[str, Any] | None:
        """The recently sent request with this id, parsed, or None."""
        with self._lock:
            sent = [i for i in list(reversed(self._items))[:within]
                    if isinstance(i, Message) and i.direction == ">>>" and i.data is not None]
        for m in sent:
            try:
                msg = json.loads(m.data or b"")
            except ValueError:
                continue
            if isinstance(msg, dict) and "method" in msg and msg.get("id") == request_id:
                return msg
        return None

    def entries(self, newest: int | None = None) -> list[Entry]:
        """The entries for the `newest` messages (all if None), each with the lines typed
        before it, and any lines typed since the last message."""
        with self._lock:
            items = list(self._items)
        if newest is None:
            return items
        at = [i for i, item in enumerate(items) if isinstance(item, Message)]
        if newest >= len(at):
            return items
        return items[at[-newest - 1] + 1:]


HISTORY = TraceHistory()
