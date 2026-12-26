# Copyright 2026 Phil Pennock — see LICENSE file.

"""Builtins for the Events extension: /event and its subcommands.  The work is in ../events.py."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from ..color import bold, colour_json, dim, yellow
from ..events import (
    EVENT_OCTETS,
    LIMITS_HELP,
    MODES,
    PROMPT_EVENTS,
    QUEUE_EVENTS,
    QUEUE_OCTETS,
    WATCH_EVENTS,
    Sampling,
    Subscription,
    error_line,
)
from ..lineinput import Keys, keys
from ..messages import JsonObject, as_obj
from ..protocol import McpError, RequestCancelled, error_from
from ..render import human_duration, human_size
from ..sanitize import safe_json, sanitize, sanitize_any
from ..tracelog import parse_size
from ..transport import TransportError
from ..transport.params import param_headers
from ..versions import Feature
from . import Arg, Args, Command, CommandError, Flag, ListCommand, Param, UsageError, ViewCommand, whole_number

if TYPE_CHECKING:
    from ..repl import Repl

# How long to wait for the server to say that a push subscription is in effect.
_ACK_WAIT = 10.0


class Event(Command, name="/event", group="server", hidden_alias=("/events",),
            also="notification push poll stream sampling",
            summary="Events extension: list what a server can tell you about, subscribe, watch"):
    default = "list"
    notes = LIMITS_HELP


def _delivery(event: JsonObject) -> list[str]:
    modes = event.get("delivery")
    return [str(m) for m in modes] if isinstance(modes, list) else []


def _load(repl: Repl) -> list[JsonObject]:
    """Fetch events/list, remembering the names and arguments for Tab."""
    hub = repl.events
    if not hub.advertised:
        repl.cache.notes.append(dim("Server does not advertise the Events extension; asking anyway."))
    types = hub.fetch_types()
    repl.cache.completion.set_events(types)
    return types


class EventList(ListCommand, parent=Event, name="list", summary="the event types the server offers (events/list)"):
    empty = "No event types listed."

    def provide(self, repl: Repl, a: Args) -> list[JsonObject]:
        return _load(repl)

    def lines(self, item: JsonObject) -> list[str]:
        title = item.get("title")
        modes = _delivery(item)
        out = [f"  {bold(sanitize_any(item.get('name', '(no name)')))}"
               + (f"  {sanitize_any(title)}" if title else "")
               + f"  {dim('by ' + sanitize(', '.join(modes)) if modes else 'no delivery mode given')}"]
        if item.get("description"):
            out.append(f"    {dim(sanitize_any(item['description']))}")
        if modes and not set(modes) & set(MODES):
            out.append(f"    {dim('we cannot subscribe to it: we do not support webhook delivery yet')}")
        return out


class EventDescribe(ViewCommand[JsonObject], parent=Event, name="describe",
                    summary="its arguments and what its events hold"):
    params = (Param("name", complete=Arg.EVENT),)

    def provide(self, repl: Repl, a: Args) -> JsonObject:
        name = a.text("name")
        if repl.events.find(name) is None:
            _load(repl)
        found = repl.events.find(name)
        if found is None:
            raise CommandError(f"The server lists no event type {sanitize(name)!r}; /event list shows them.")
        return found

    def render(self, repl: Repl, data: JsonObject) -> None:
        for line in EventList().lines(data):
            print(line)
        for label, key in (("Arguments", "inputSchema"), ("Data of each event", "payloadSchema")):
            print(bold(f"  {label}:"))
            print(colour_json(safe_json(data.get(key))))


# ── subscribing ────────────────────────────────────────────────────────


def _mode(word: str) -> str:
    if word.lower() not in MODES:
        raise ValueError(f"Expected {' or '.join(MODES)}, not {word!r}")
    return word.lower()


class EventSubscribe(Command, parent=Event, name="subscribe",
                     summary="show its events: a few before each prompt, or live in /event watch"):
    params = (Param("name", complete=Arg.EVENT), Param("arguments", rest=True, optional=True, shown="[key=val ...]"))
    notes = ("--via: how the events come; push if the server offers it, else poll.\n"
             "--sample=2%: keep that share of them, chosen by event ID, and always the first.\n"
             "--limit, --limit-size: end the subscription after so much.\n"
             "--cursor, --max-age: start with past events, if the server can replay them.")
    flags = (Flag("--via", "via", value=_mode, meta="|".join(MODES)), Flag("--sample", "sample", value=Sampling, meta="PERCENT%"),
             Flag("--limit", "limit", value=whole_number, meta="EVENTS"),
             Flag("--limit-size", "limit_size", value=parse_size, meta="SIZE"),
             Flag("--cursor", "cursor", value=str), Flag("--max-age", "max_age", value=whole_number, meta="SECS"))

    def run(self, repl: Repl, a: Args) -> None:
        name = a.text("name")
        if name.startswith("--"):
            raise UsageError(f"Unknown option {sanitize(name)!r}")
        arguments = repl.arguments(a.opt_text("arguments") or "")
        event = _event_type(repl, name)
        sub = Subscription(
            name, arguments, _choose_mode(name, event, a.opt_text("via")), cursor=a.opt_text("cursor"),
            max_age=a.opt_number("max_age"), sampling=cast("Sampling | None", a.value("sample")),
            limit=a.opt_number("limit") or None, limit_octets=a.opt_number("limit_size") or None)
        if repl.session.transport.kind == "http" and repl.session.spec.has(Feature.METHOD_HEADERS):
            sub.headers = param_headers(as_obj(event).get("inputSchema", {}), arguments) or None
        refusal = repl.events.open(sub, wait=_ACK_WAIT)
        if refusal is not None:
            repl.remember(refusal)
            if (err := error_from(refusal)) is not None:
                raise err
        _announce(sub)


def _event_type(repl: Repl, name: str) -> JsonObject | None:
    if repl.events.types is None:
        try:
            _load(repl)
        except (McpError, TransportError) as e:
            repl.cache.notes.append(yellow(f"events/list failed: {sanitize(str(e))}"))
        repl.cache.flush_notes()
    event = repl.events.find(name)
    if event is None:
        print(dim(f"The server does not list {sanitize(name)}; asking anyway."))
    return event


def _choose_mode(name: str, event: JsonObject | None, asked: str | None) -> str:
    offered = _delivery(event) if event is not None else []
    if asked is not None:
        if offered and asked not in offered:
            print(dim(f"The server offers {sanitize(name)} by {sanitize(', '.join(offered))} only; asking anyway."))
        return asked
    if offered and not set(offered) & set(MODES):
        raise CommandError(f"The server offers {sanitize(name)} by {sanitize(', '.join(offered))} only, which we do "
                           "not support yet.  --via=push or --via=poll asks anyway.")
    return next((m for m in MODES if m in offered), MODES[0])


def _announce(sub: Subscription) -> None:
    """Say what was agreed, and every limit in force, before the first event."""
    if sub.stopping is not None:
        return  # it is over already, which is said before the next prompt
    if sub.via == "poll":
        how = "by polling, which happens before a prompt and during /event watch"
    else:
        how = "by push" + (f", with a heartbeat every {sub.heartbeat:g}s" if sub.heartbeat else "")
    print(f"{bold(f'event {sub.number}')}: subscribed to {sanitize(sub.name)} {how}.")
    if not sub.confirmed:
        print(yellow("  The server has not confirmed it yet."))
    if sub.sampling is not None:
        print(f"  Sampling: the first event, then {sub.sampling.text} of them, chosen by event ID.")
    own = [f"{sub.limit:,} events" if sub.limit else "", human_size(sub.limit_octets) if sub.limit_octets else ""]
    if any(own):
        print(f"  It ends after {' or '.join(filter(None, own))}.")
    print(dim(f"  Limits: {PROMPT_EVENTS} events shown before a prompt, {WATCH_EVENTS} a second in /event watch, "
              f"{QUEUE_EVENTS:,} events or {human_size(QUEUE_OCTETS)} waiting, {human_size(EVENT_OCTETS)} for one "
              "event.  You are told whenever one drops events."))
    print(dim("  This is for diagnosing events, not for connecting systems.  "
              f"/event watch shows them live; /event unsubscribe {sub.number} ends it."))


# ── afterwards ─────────────────────────────────────────────────────────


class EventStatus(ListCommand, parent=Event, name="status",
                  summary="each subscription: what was received, kept, shown and dropped, and its cursor"):
    empty = "No subscriptions; /event subscribe makes one."

    def provide(self, repl: Repl, a: Args) -> list[JsonObject]:
        return [s.as_json() for s in repl.events.subscriptions]

    def lines(self, item: JsonObject) -> list[str]:
        c = item["counts"]
        state = f"open for {human_duration(item['seconds'])}" if item["open"] else f"over: {sanitize(item['ended'])}"
        args = f" {safe_json(item['arguments'], indent=None)}" if item["arguments"] else ""
        out = [f"  {bold('event ' + str(item['number']))}  {sanitize(item['name'])}{args}  {dim(item['via'] + ', ' + state)}"]
        parts = [f"{c[key]:,} {label}" for key, label in _COUNTS if c[key] or key == "shown"]
        out.append(f"    {c['received']:,} received: {', '.join(parts)}")
        if item["sampling"]:
            out.append(f"    {item['sampling']}")
        if item["gaps"]:
            out.append(yellow(f"    the server skipped events {item['gaps']} time{'' if item['gaps'] == 1 else 's'}"))
        if item["errors"]:
            out.append(yellow(f"    {item['errors']:,} error{'' if item['errors'] == 1 else 's'}, the last: "
                              f"{sanitize(error_line(item['last_error']))}"))
        if item["last_event_seconds"] is not None:
            out.append(dim(f"    last event {human_duration(item['last_event_seconds'])} ago"))
        cursor = item["cursor"]
        out.append(dim(f"    cursor: {sanitize(cursor) if cursor is not None else 'none'}"))
        if item["resume"]:
            out.append(dim(f"    {item['resume']}"))
        return out


_COUNTS = (("shown", "shown"), ("waiting", "waiting"), ("not_shown", "not shown"),
           ("dropped", "dropped (queue full)"), ("too_big", "dropped (too big)"),
           ("repeated", "repeated"), ("sampled_out", "left out by sampling"))


def _seconds(word: str) -> float:
    if not word.replace(".", "", 1).isdigit():
        raise ValueError(f"Expected a number of seconds, not {word!r}")
    return float(word)


class EventWatch(Command, parent=Event, name="watch",
                 summary="show events live, until a key stops it or for some seconds; the subscriptions stay"):
    params = (Param("secs", convert=_seconds, optional=True),)
    notes = ("Space pauses and goes on again: events wait meanwhile, up to the limits.  "
             "Any other character, Enter or Ctrl-C stops.")

    def run(self, repl: Repl, a: Args) -> None:
        hub = repl.events
        if not hub.active:
            raise CommandError("No subscriptions to watch; /event subscribe makes one.")
        secs = cast("float | None", a.value("secs"))
        # A server that we started shares our terminal, and would get the signal of a Ctrl-C.
        with keys(take_interrupt=repl.session.transport.kind == "stdio") as k:
            how = "Ctrl-C to stop" if k is None else "space pauses, any other key stops"
            print(dim(f"Watching{'' if secs is None else f' for {secs:g}s'} ({how}); "
                      f"at most {WATCH_EVENTS} events a second are shown..."))
            _watch(repl, secs, k)


def _watch(repl: Repl, secs: float | None, k: Keys | None) -> None:
    session = repl.session
    paused = False

    def look() -> bool:
        """Act on the keys pressed.  False always: it is no reason for serve_until() to end."""
        nonlocal paused
        try:
            pressed = k.pressed() if k is not None else ""
        except EOFError:
            raise KeyboardInterrupt from None
        for key in pressed:
            if key == " ":
                paused = not paused
            elif key.isprintable() or key in "\r\n\x03\x04":
                raise KeyboardInterrupt
        return False

    try:
        session.while_waiting = look if k is not None else None
        repl.events.watch(secs, lambda: session.serve_until(look, 0.1), lambda: paused)
    except (KeyboardInterrupt, RequestCancelled):
        print(dim("Stopped watching; the subscriptions stay.") if k is not None else "")
    finally:
        session.while_waiting = None


def _which(word: str) -> int | None:
    if word.lower() == "all":
        return None
    try:
        return int(word)
    except ValueError:
        raise ValueError(f"Expected the number of a subscription, or all, not {word!r}") from None


class EventUnsubscribe(Command, parent=Event, name="unsubscribe", summary="end one subscription, or all"):
    params = (Param("which", convert=_which, shown="<n|all>"),)

    def run(self, repl: Repl, a: Args) -> None:
        hub = repl.events
        n = a.opt_number("which")
        if n is None:
            if not hub.active:
                print(dim("No subscriptions."))
            for sub in hub.active:
                hub.unsubscribe(sub)
            return
        if not -len(hub.subscriptions) <= n < len(hub.subscriptions):
            raise CommandError(f"There is no event {n}; /event status lists the subscriptions.")
        sub = hub.subscriptions[n]
        if sub.ended is not None:
            raise CommandError(f"event {sub.number} is over already: {sanitize(sub.ended)}.")
        hub.unsubscribe(sub)
