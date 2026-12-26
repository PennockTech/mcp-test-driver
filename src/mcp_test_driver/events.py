# Copyright 2026 Phil Pennock — see LICENSE file.

"""MCP Events (the io.modelcontextprotocol/events extension): subscriptions by push and poll.

This is for seeing what a server's events do, not for connecting systems
with them.  The server decides how many events it sends and how big they
are, so everything here is bounded, and whatever a limit or sampling
leaves out is counted and said when it happens (decision 0029).

A `Subscription` holds the counts, the cursor and a bounded queue.
Events enter it through intake(), which may run on an HTTP reader thread
and so never prints.  `EventHub`, which belongs to the REPL, takes them
out on the main thread: a few before each prompt, or live in
/event watch.  They do not pass through the transport's own queue, which
has no bound.
"""

from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from .color import bold, dim, red, yellow
from .features import EVENTS_EXTENSION
from .messages import JsonObject, JsonValue, as_obj
from .protocol import META_CLIENT_CAPABILITIES, McpError, OpenRequest, RequestCancelled, error_from
from .render import human_size
from .sanitize import safe_json, sanitize, sanitize_any
from .transport import ConnectionClosed, TransportError
from .transport.base import cut, trace_recv
from .versions import EVENTS_NOTIFICATIONS

if TYPE_CHECKING:
    from .protocol import McpSession

MODES = ("push", "poll")  # the delivery modes we can use, in the order we prefer them

# The limits.  LIMITS_HELP, the user guide and /event subscribe all say what they are.
EVENT_OCTETS = 1024 * 1024
QUEUE_EVENTS = 1000
QUEUE_OCTETS = 16 * 1024 * 1024
PROMPT_EVENTS = 10
WATCH_EVENTS = 20  # a second
PAYLOAD_OCTETS = 1024  # of each event's data shown
REMEMBERED_IDS = 1000
POLL_PAGES = 10  # before giving the prompt back
POLL_EVENTS = 100  # asked for in one poll
CONTROL_MESSAGES = 50  # kept to be traced
# Our own pace: the spec's floor between polls, and how long a poll may hold up the prompt.
MIN_POLL_SECS = 1.0
MAX_RETRY_SECS = 60.0
PAUSED_REPORT_SECS = 10.0  # between reports while /event watch is paused, so that the screen keeps still
POLL_TIMEOUT = 10.0

LIMITS_HELP = (
    f"There are limits, so that a busy server cannot flood you: {PROMPT_EVENTS} events are shown before a prompt "
    f"and {WATCH_EVENTS} a second in /event watch, {QUEUE_EVENTS:,} events or {human_size(QUEUE_OCTETS)} wait in "
    f"between, one event may take {human_size(EVENT_OCTETS)}, and {PAYLOAD_OCTETS} octets of its data are shown.  "
    "Whatever goes over is dropped, and you are told how many and by which limit.  This is a tool for diagnosing "
    "events: do not use it to connect systems."
)

PROMPT_LIMIT = f"{PROMPT_EVENTS} before a prompt; /event watch shows up to {WATCH_EVENTS} a second"
WATCH_LIMIT = f"{WATCH_EVENTS} a second in /event watch"

# JSON-RPC errors that asking again cannot cure: bad params, no such event, not allowed, not supported.
_FINAL_ERRORS = frozenset({-32600, -32601, -32602, -32020, -32023, -32024, -32026})


# ── sampling ───────────────────────────────────────────────────────────

_BITS = 56


class Sampling:
    """Keep a share of the events, chosen by event ID and not by chance.

    OpenTelemetry's threshold method: 56 bits of randomness at or above a
    threshold are kept.  It takes the bits from a trace ID; we take them
    from a hash of the event ID.  So the same event is kept or left out
    every time, however it arrives, and a replay shows the same sample."""

    def __init__(self, text: str) -> None:
        number, percent = text[:-1], text[-1:]
        try:
            share = Decimal(number)
        except InvalidOperation:
            share = Decimal(-1)
        if percent != "%" or not share.is_finite():
            raise ValueError(f"Expected a percentage, as 2% or 0.02%, not {text!r}")
        if not 0 < share <= 100:
            raise ValueError(f"Expected more than 0% and at most 100%, not {text!r}")
        self.text = text
        self._threshold = min(int((1 - share / 100) * 2**_BITS), 2**_BITS - 1)

    def keeps(self, digest: bytes) -> bool:
        return int.from_bytes(digest[-_BITS // 8:]) >= self._threshold


def id_digest(event_id: str) -> bytes:
    return hashlib.sha256(event_id.encode("utf-8", "surrogatepass")).digest()


# ── one subscription ───────────────────────────────────────────────────


@dataclass(frozen=True)
class Event:
    """One occurrence on its way to being shown."""

    occurrence: JsonObject
    message: JsonObject | None  # the notification it came in, to print in the trace; None by poll
    octets: int
    first: bool


@dataclass
class Counts:
    """What happened to a subscription's events; every one received is in exactly one of the others."""

    received: int = 0
    shown: int = 0
    waiting: int = 0
    not_shown: int = 0  # over a printing limit
    dropped: int = 0  # the queue was full
    too_big: int = 0
    repeated: int = 0
    sampled_out: int = 0

    @property
    def kept(self) -> int:
        return self.received - self.sampled_out - self.repeated

    @property
    def distinct(self) -> int:
        return self.received - self.repeated


@dataclass
class _Reported:
    """The counts already told to the user."""

    counts: Counts = field(default_factory=Counts)
    errors: int = 0
    gaps: int = 0


class Subscription:
    """One /event subscribe.  Everything below `_lock` may be changed by a reader thread."""

    def __init__(self, name: str, arguments: JsonObject, via: str, *, cursor: str | None = None,
                 max_age: int | None = None, sampling: Sampling | None = None, limit: int | None = None,
                 limit_octets: int | None = None) -> None:
        self.number = -1  # given once the server has accepted it
        self.name = name
        self.arguments = arguments
        self.via = via
        self.start_cursor = cursor
        self.max_age = max_age
        self.sampling = sampling
        self.limit = limit
        self.limit_octets = limit_octets
        self.started = time.monotonic()
        # Over HTTP push messages come on a reader thread, so the trace of them is printed later.
        self.off_thread = False
        self.headers: dict[str, str] | None = None
        # Push: the request that is open.  Poll: when to ask next, and how often it has failed.
        self.stream: EventStream | None = None
        self.next_poll = 0.0
        self.failures = 0
        self.poll_cursor = cursor
        # Why it is over, once it has been told; `stopping` is why it should be, until then.
        self.ended: str | None = None
        self.stopping: str | None = None

        self._lock = threading.Lock()
        self._queue: deque[Event] = deque()
        self._queue_octets = 0
        self._seen: deque[bytes] = deque()
        self._seen_set: set[bytes] = set()
        self._controls: deque[JsonObject] = deque(maxlen=CONTROL_MESSAGES)
        self._kept_octets = 0
        self.counts = Counts()
        self.late = 0  # arrived after a limit had stopped it
        # Where to resume: after the last event shown or given up on.  _newest is after the last received.
        self.cursor = cursor
        self._newest = cursor
        self.last_heard = time.monotonic()
        self.last_event: float | None = None
        self.heartbeat: float | None = None
        self.confirmed = False
        self.gaps = 0
        self.errors = 0
        self.last_error: JsonValue = None
        self.reported = _Reported()

    # ── arriving (any thread) ──────────────────────────────────────────

    def heard(self) -> None:
        self.last_heard = time.monotonic()

    def intake(self, occurrence: JsonObject, octets: int, message: JsonObject | None = None) -> None:
        """Count an event, and queue it unless a limit or the sampling leaves it out."""
        with self._lock:
            self.heard()
            if self.stopping is not None:
                self.late += 1  # the cursor stays before it, so resuming finds it
                return
            self.counts.received += 1
            self.last_event = time.monotonic()
            self._take(occurrence, octets, message)
            if "cursor" in occurrence:
                self._move(occurrence["cursor"])
            if message is not None:  # a page of a poll is taken whole: its cursor comes after the last event
                self._check_limits()

    def _take(self, occurrence: JsonObject, octets: int, message: JsonObject | None) -> None:
        event_id = occurrence.get("eventId")
        digest = id_digest(event_id) if isinstance(event_id, str) and event_id else None
        if digest is not None and self._repeats(digest):
            self.counts.repeated += 1
            return
        first = self.counts.distinct == 1
        # An event without an ID is itself a fault worth seeing, so sampling never hides one.
        if self.sampling is not None and digest is not None and not first and not self.sampling.keeps(digest):
            self.counts.sampled_out += 1
            return
        self._kept_octets += octets
        if octets > EVENT_OCTETS:
            self.counts.too_big += 1
        elif len(self._queue) >= QUEUE_EVENTS or self._queue_octets + octets > QUEUE_OCTETS:
            self.counts.dropped += 1
        else:
            self._queue.append(Event(occurrence, message, octets, first))
            self._queue_octets += octets
            self.counts.waiting += 1

    def _check_limits(self) -> None:
        if self.limit is not None and self.counts.kept >= self.limit:
            self.stopping = f"it kept {_events(self.counts.kept)} (limit: --limit={self.limit})"
        elif self.limit_octets is not None and self._kept_octets >= self.limit_octets:
            self.stopping = (f"it kept {human_size(self._kept_octets)} "
                             f"(limit: --limit-size, {human_size(self.limit_octets)})")

    def _repeats(self, digest: bytes) -> bool:
        if digest in self._seen_set:
            return True
        self._seen.append(digest)
        self._seen_set.add(digest)
        if len(self._seen) > REMEMBERED_IDS:
            self._seen_set.discard(self._seen.popleft())
        return False

    def _move(self, cursor: JsonValue) -> None:
        self._newest = cursor if isinstance(cursor, str) else None
        if not self._queue:
            self.cursor = self._newest

    def page_done(self, cursor: JsonValue) -> None:
        """A poll's page is in; the server has looked as far as this cursor."""
        with self._lock:
            self._move(cursor)
            self._check_limits()

    def control(self, msg: JsonObject) -> None:
        """A message of the push stream that is not an event."""
        params = as_obj(msg.get("params"))
        method = msg.get("method")
        with self._lock:
            self.heard()
            if self.off_thread:
                self._controls.append(msg)
            if method in ("notifications/events/active", "notifications/events/heartbeat") and self.stopping is None:
                self._move(params.get("cursor"))
            if method == "notifications/events/active":
                self.heartbeat = _millis(params.get("heartbeatMs"))
                self.confirmed = True
            elif method == "notifications/events/error":
                self.errors += 1
                self.last_error = params.get("error")
            elif method == "notifications/events/terminated" and self.stopping is None:
                self.last_error = params.get("error")
                self.stopping = f"the server ended it: {error_line(self.last_error)}"
        if params.get("truncated") is True:
            self.gap()

    def gap(self) -> None:
        with self._lock:
            self.gaps += 1

    def failed(self, error: JsonValue) -> None:
        with self._lock:
            self.errors += 1
            self.last_error = error

    def stop(self, why: str) -> None:
        with self._lock:
            if self.stopping is None:
                self.stopping = why

    # ── leaving (the main thread) ──────────────────────────────────────

    def take(self) -> Event | None:
        """The next event to show, if any."""
        with self._lock:
            event = self._pop()
            if event is not None:
                self.counts.shown += 1
            return event

    def leave_the_rest(self) -> None:
        """Give up on what is queued: it is over a printing limit."""
        with self._lock:
            while self._pop() is not None:
                self.counts.not_shown += 1

    def _pop(self) -> Event | None:
        if not self._queue:
            return None
        event = self._queue.popleft()
        self._queue_octets -= event.octets
        self.counts.waiting -= 1
        if not self._queue:
            self.cursor = self._newest
        elif "cursor" in event.occurrence:
            cursor = event.occurrence["cursor"]
            self.cursor = cursor if isinstance(cursor, str) else None
        return event

    def take_controls(self) -> list[JsonObject]:
        with self._lock:
            out = list(self._controls)
            self._controls.clear()
            return out

    def snapshot(self) -> tuple[Counts, int, int]:
        with self._lock:
            return Counts(**vars(self.counts)), self.errors, self.gaps

    # ── describing ─────────────────────────────────────────────────────

    def silent_for_too_long(self) -> str | None:
        """Why a push stream counts as dead: nothing for three heartbeats."""
        if not self.heartbeat or (silence := time.monotonic() - self.last_heard) <= 3 * self.heartbeat:
            return None
        return f"nothing came for {silence:.0f}s, and the server promised a heartbeat every {self.heartbeat:g}s"

    def sampling_line(self) -> str:
        c = self.counts
        return "" if self.sampling is None else \
            f"kept {c.kept:,} of {c.distinct:,} received (sampling {self.sampling.text})"

    def resume_command(self) -> str:
        """What to type to go on after the last event, or why nothing will do."""
        cursor = self.cursor
        if cursor is None:
            return "the server gives no cursor for these events, so none can be replayed"
        if not cursor or any(c.isspace() for c in cursor) or sanitize(cursor) != cursor:
            return "its cursor cannot be typed at the prompt; send it with /send events/poll"
        words = ["/event subscribe", f"--via={self.via}", f"--cursor={cursor}"]
        if self.sampling is not None:
            words.append(f"--sample={self.sampling.text}")
        if self.limit is not None:
            words.append(f"--limit={self.limit}")
        if self.limit_octets is not None:
            words.append(f"--limit-size={self.limit_octets}")
        words.append(sanitize(self.name))
        if self.arguments:
            words.append(sanitize(json.dumps(self.arguments, ensure_ascii=False)))
        return "to go on from there: " + " ".join(words)

    def as_json(self) -> JsonObject:
        """For /event status: plain data, server text as it was sent."""
        c, errors, gaps = self.snapshot()
        now = time.monotonic()
        return {
            "number": self.number, "name": self.name, "arguments": self.arguments, "via": self.via,
            "open": self.ended is None, "ended": self.ended, "seconds": now - self.started,
            "counts": {**vars(c), "kept": c.kept}, "sampling": self.sampling_line(), "cursor": self.cursor,
            "last_event_seconds": None if self.last_event is None else now - self.last_event,
            "errors": errors, "last_error": self.last_error, "gaps": gaps,
            "resume": self.resume_command() if self.ended is not None else "",
        }


class EventStream(OpenRequest):
    """An open events/stream request, feeding its subscription."""

    def __init__(self, sub: Subscription, params: JsonObject) -> None:
        super().__init__("events/stream", params)
        self.sub = sub

    def intake(self, msg: JsonObject, octets: int) -> bool:
        if msg.get("method") not in EVENTS_NOTIFICATIONS:
            return False
        self.sub.off_thread = True
        trace_recv(msg, show=False)
        self._take(msg, octets)
        return True

    @property
    def hang_up(self) -> bool:
        return self.sub.stopping is not None

    def on_notification(self, msg: JsonObject) -> bool:
        if msg.get("method") not in EVENTS_NOTIFICATIONS:
            return False
        self._take(msg, octets_of(msg))
        return True

    def _take(self, msg: JsonObject, octets: int) -> None:
        if msg.get("method") == "notifications/events/event":
            self.sub.intake(as_obj(msg.get("params")), octets, msg)
        else:
            self.sub.control(msg)
            self.confirmed = self.sub.confirmed

    def on_end(self) -> None:
        self.sub.stop(f"{self.ended}: {error_line(self.response['error'])}"
                      if self.response is not None and "error" in self.response else self.ended or "")


def octets_of(msg: JsonValue) -> int:
    return len(json.dumps(msg, ensure_ascii=False).encode("utf-8", "surrogatepass"))


def _events(n: int) -> str:
    return f"{n:,} event{'' if n == 1 else 's'}"


def _millis(value: JsonValue) -> float | None:
    """A server's number of milliseconds, in seconds, if it is one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return None
    return value / 1000


def error_line(error: JsonValue) -> str:
    """A JSON-RPC error object on one line, not yet sanitized."""
    e = as_obj(error)
    text = f"{e.get('message', 'no reason given')} ({e.get('code', '?')})"
    return text + (f" {json.dumps(e['data'], ensure_ascii=False)}" if "data" in e else "")


# ── all of them ────────────────────────────────────────────────────────


class EventHub:
    """The event types a server lists, and the subscriptions, numbered from 0.  Main thread only."""

    def __init__(self, session: McpSession) -> None:
        self.session = session
        self.types: list[JsonObject] | None = None
        self.subscriptions: list[Subscription] = []
        self.printing = PROMPT_LIMIT  # the printing limit now in force, as the user is told of it

    @property
    def active(self) -> list[Subscription]:
        return [s for s in self.subscriptions if s.ended is None]

    @property
    def advertised(self) -> bool:
        return EVENTS_EXTENSION in as_obj(self.session.server_capabilities.get("extensions"))

    # ── requests ───────────────────────────────────────────────────────

    def declared(self, params: JsonObject) -> JsonObject:
        """Params that declare the extension, as the spec asks of requests that use it."""
        session = self.session
        if session.state.era != "stateless" or META_CLIENT_CAPABILITIES in session.meta_overrides:
            return params
        caps = session.client_capabilities()
        caps["extensions"] = {EVENTS_EXTENSION: {}, **as_obj(caps.get("extensions"))}
        return {**params, "_meta": {META_CLIENT_CAPABILITIES: caps}}

    def fetch_types(self) -> list[JsonObject]:
        self.types = self.session.paginated_list("events/list", "events", self.declared({}))
        return self.types

    def find(self, name: str) -> JsonObject | None:
        return next((t for t in self.types or [] if t.get("name") == name), None)

    def _params(self, sub: Subscription, cursor: str | None) -> JsonObject:
        params: JsonObject = {"name": sub.name, "arguments": sub.arguments, "cursor": cursor}
        if sub.max_age is not None and not sub.counts.received and cursor == sub.start_cursor:
            params["maxAgeMs"] = sub.max_age * 1000  # for the replay only: a later, slow poll must lose nothing
        return self.declared(params)

    def open(self, sub: Subscription, *, wait: float) -> JsonObject | None:
        """Start a subscription; the error response if the server refused it."""
        if sub.via == "push":
            r = sub.stream = EventStream(sub, self._params(sub, sub.start_cursor))
            self.session.open_request(r, headers=sub.headers, wait=wait)
            if r.response is not None and r.error is not None:
                return r.response
        else:
            resp = self._ask(sub, timeout=None)
            if error_from(resp) is not None:
                return resp
            self._absorb(sub, resp)
        sub.number = len(self.subscriptions)
        self.subscriptions.append(sub)
        return None

    def _ask(self, sub: Subscription, timeout: float | None) -> JsonObject:
        params = self._params(sub, sub.poll_cursor)
        params["maxEvents"] = POLL_EVENTS if sub.limit is None else \
            max(min(POLL_EVENTS, sub.limit - sub.counts.kept), 1)
        return self.session.send_request("events/poll", params, timeout=timeout, headers=sub.headers)

    def _absorb(self, sub: Subscription, resp: JsonObject) -> bool:
        """Take in a poll's result; whether the server has more to give now."""
        result = as_obj(resp.get("result"))
        found = result.get("events")
        for e in found if isinstance(found, list) else []:
            # By poll the cursor belongs to the whole result, so an event's own is not looked at.
            occurrence = {k: v for k, v in as_obj(e).items() if k != "cursor"}
            sub.intake(occurrence, octets_of(e))
        if result.get("truncated") is True:
            sub.gap()
        cursor = result.get("cursor")
        sub.poll_cursor = cursor if isinstance(cursor, str) else None
        sub.page_done(cursor)
        sub.confirmed, sub.failures = True, 0
        sub.next_poll = time.monotonic() + max(_millis(result.get("nextPollMs")) or 0, MIN_POLL_SECS)
        return result.get("hasMore") is True

    def _poll(self, sub: Subscription, pages: int) -> None:
        end = time.monotonic() + POLL_TIMEOUT
        try:
            for _ in range(pages):
                resp = self._ask(sub, timeout=POLL_TIMEOUT)
                err = error_from(resp)
                if err is not None:
                    self._poll_failed(sub, resp.get("error"), final=err.code in _FINAL_ERRORS)
                    return
                if not self._absorb(sub, resp) or sub.stopping is not None:
                    return
                if time.monotonic() > end:
                    break
            sub.next_poll = 0  # more is waiting: ask again at the next chance
        except ConnectionClosed as e:
            sub.stop(str(e))
        except (McpError, TransportError) as e:
            self._poll_failed(sub, {"message": str(e)}, final=False)

    @staticmethod
    def _poll_failed(sub: Subscription, error: JsonValue, *, final: bool) -> None:
        sub.failed(error)
        if final:
            sub.stop(f"the server refused a poll: {error_line(error)}")
            return
        sub.failures += 1
        sub.next_poll = time.monotonic() + min(MIN_POLL_SECS * 2**sub.failures, MAX_RETRY_SECS)

    def poll_due(self, pages: int) -> None:
        for sub in self.active:
            if sub.via == "poll" and sub.stopping is None and time.monotonic() >= sub.next_poll:
                self._poll(sub, pages)

    def forget(self) -> None:
        """The connection is a new one, which may list other events.  A push stream ended with the old one."""
        self.types = None

    # ── ending ─────────────────────────────────────────────────────────

    def unsubscribe(self, sub: Subscription) -> None:
        sub.stop("you unsubscribed")
        self._finish(sub)

    def close(self) -> None:
        """The program is about to end, and the subscriptions with it."""
        for sub in self.active:
            sub.stop("mcp-test-driver is closing")
            self._finish(sub)

    def _finish(self, sub: Subscription) -> None:
        """Say that a subscription is over, and make it so: the server must not go on sending."""
        self.show(PROMPT_EVENTS, [sub])
        sub.leave_the_rest()
        self.report(sub)
        sub.ended = sub.stopping or "it ended"
        if sub.stream is not None and sub.stream.ended is None:
            try:
                self.session.stop_request(sub.stream, "unsubscribed")
            except TransportError as e:
                print(red(f"Could not tell the server: {sanitize(str(e))}"))
        print(yellow(f"event {sub.number}: over: {sanitize(sub.ended)}."))
        if sub.late:
            print(dim(f"  {_events(sub.late)} came after that and were left out."))
        if line := sub.sampling_line():
            print(dim(f"  {line}"))
        print(dim(f"  {sub.resume_command()}"))

    # ── showing ────────────────────────────────────────────────────────

    def before_prompt(self) -> None:
        """Poll what is due, then show a few of the events that came while idle."""
        if not self.active:
            return
        try:
            self.poll_due(POLL_PAGES)
        except RequestCancelled:
            pass  # Ctrl-C: give the prompt back
        self.show(PROMPT_EVENTS)
        for sub in self.active:
            sub.leave_the_rest()
            self.report(sub)
        self._end_those_over()

    def show(self, room: int, subs: list[Subscription] | None = None) -> int:
        """Show up to `room` events; how many it showed."""
        shown = 0
        for sub in self.active if subs is None else subs:
            for msg in sub.take_controls():
                trace_recv(msg, show=self.session.transport.trace, record=False)
            while shown < room and (event := sub.take()) is not None:
                self._show(sub, event)
                shown += 1
        return shown

    def _show(self, sub: Subscription, event: Event) -> None:
        if event.message is not None:
            trace_recv(event.message, show=self.session.transport.trace, record=False)
        o = event.occurrence
        note = "  (the first event; sampling starts after it)" if event.first and sub.sampling is not None else ""
        name = sanitize_any(o.get("name", sub.name))
        when = sanitize_any(o.get("timestamp", "(no timestamp)"))
        event_id = sanitize_any(o.get("eventId", "(none)"))
        print(f"{bold(f'event {sub.number}')}  {name}  {dim(when)}  {dim('id ' + event_id)}{dim(note)}")
        print("  " + cut(safe_json(o.get("data"), indent=None), PAYLOAD_OCTETS))

    def report(self, sub: Subscription) -> bool:
        """Say what was left out since the last report, each kind with its count and its limit.

        Whether there was anything to say."""
        c, errors, gaps = sub.snapshot()
        old = sub.reported
        sub.reported = _Reported(c, errors, gaps)

        said = False

        def say(text: str) -> None:
            nonlocal said
            said = True
            print(yellow(f"event {sub.number}: {text}"))

        if n := c.not_shown - old.counts.not_shown:
            say(f"{_events(n)} not shown (limit: {self.printing})")
        if n := c.dropped - old.counts.dropped:
            say(f"{_events(n)} dropped (limit: {QUEUE_EVENTS:,} events or {human_size(QUEUE_OCTETS)} waiting to be shown)")
        if n := c.too_big - old.counts.too_big:
            say(f"{_events(n)} dropped (limit: {human_size(EVENT_OCTETS)} for one event)")
            self.session.findings.note(
                "event-too-big", f"{sanitize(sub.name)} sent an event over {human_size(EVENT_OCTETS)}, our own limit",
                shown=True)
        if n := c.repeated - old.counts.repeated:
            say(f"{_events(n)} left out: the event ID had come before")
        if n := gaps - old.gaps:
            say("the server skipped events: it could not go back as far as the cursor"
                + (f" ({n} times)" if n > 1 else ""))
        if n := errors - old.errors:
            say((f"{n} errors, the last: " if n > 1 else "error: ") + sanitize(error_line(sub.last_error)))
        if sub.sampling is not None and c.sampled_out != old.counts.sampled_out:
            print(dim(f"event {sub.number}: {sub.sampling_line()}"))
            said = True
        return said

    def _end_those_over(self) -> None:
        for sub in self.active:
            if sub.stopping is None and sub.via == "push" and self.session.transport.kind == "http" \
                    and (why := sub.silent_for_too_long()):
                sub.stop(why)
            if sub.stopping is not None and not sub.counts.waiting:
                self._finish(sub)

    def _say_pause(self, paused: bool) -> int:
        """Say that showing has stopped or goes on; how many events waited."""
        if paused:
            print(yellow(f"Paused.  Up to {QUEUE_EVENTS:,} events or {human_size(QUEUE_OCTETS)} wait meanwhile; "
                         "space goes on, any other key stops."))
            return 0
        waiting = sum(sub.counts.waiting for sub in self.active)
        print(yellow(f"Going on, with {_events(waiting)} that waited"
                     + (f", {WATCH_EVENTS} a second." if waiting > WATCH_EVENTS else ".")))
        return waiting

    def watch(self, secs: float | None, tick: Callable[[], None], is_paused: Callable[[], bool]) -> None:
        """Show events live, for a while or until none is subscribed to.  Keys and Ctrl-C are the caller's."""
        end = math.inf if secs is None else time.monotonic() + secs
        second, room = -math.inf, 0
        paused, quiet_until = False, -math.inf
        owed = 0  # events that waited during a pause: these are all shown, however many a second come now
        self.printing = WATCH_LIMIT
        try:
            while self.active and (now := time.monotonic()) < end:
                if is_paused() is not paused:
                    paused = not paused
                    if not paused:
                        self.poll_due(POLL_PAGES)  # these waited at the server
                    owed, quiet_until = self._say_pause(paused), -math.inf
                if now >= second + 1:
                    second, room = now, WATCH_EVENTS
                    if now >= quiet_until and any([self.report(sub) for sub in self.active]) and paused:
                        quiet_until = now + PAUSED_REPORT_SECS
                if not paused:
                    self.poll_due(1)
                    shown = self.show(room)
                    room -= shown
                    owed = max(owed - shown, 0) if room <= 0 else 0  # room left: nothing waits
                if room <= 0 and not owed and not paused:
                    for sub in self.active:
                        sub.leave_the_rest()
                self._end_those_over()
                try:
                    tick()
                except ConnectionClosed:
                    self.before_prompt()  # which says what that ended
                    raise
        finally:
            for sub in self.active:
                self.report(sub)
            self.printing = PROMPT_LIMIT
