# Copyright 2026 Phil Pennock — see LICENSE file.

"""MCP Streamable HTTP transport (2025-03-26 onwards).

Each client message is a POST.  The reply is 202 (nothing to say), a JSON
body, or an SSE stream which may carry notifications and server requests
before the response.  In 2025-03-26 to 2025-11-25 a GET opens a listening
stream for unsolicited server messages, and broken streams resume with
Last-Event-ID; 2026-07-28 drops both.

A request may be marked open-ended (`open_ended`): its stream carries
notifications until one side ends it, so silence is no fault, its missing
response is not waited for, and it is dropped only by itself, never along
with the streams of other requests.

Every open SSE stream gets a reader thread that only parses and queues; the
main thread takes items off the queue, so it alone prints, and receive()
honours its timeout however many streams are open.

Security: redirects are refused (SSRF), bodies and streams are size-capped,
TLS is verified unless explicitly disabled, header values are checked for
CR/LF injection, and the session ID is restricted to visible ASCII.
"""

from __future__ import annotations

import base64
import json
import queue
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

import urllib3
import urllib3.exceptions
import urllib3.util

from ..color import bold_err, eprint, red
from ..lineinput import leave_job_signals_to_main
from ..messages import JsonObject, Payload, expand
from ..net import HttpClient, NetConfig, ProxyConfigError, bare_url, describe_error, redact_url
from ..sanitize import sanitize
from .base import (
    DEFAULT_TIMEOUT,
    HTTP_CONNECT_TIMEOUT,
    MAX_RESPONSE_BYTES,
    AuthProvider,
    AuthRequiredError,
    ConnectionClosed,
    HttpStatusError,
    NoPendingMessages,
    ReceiveTimeout,
    SessionExpiredError,
    TransportError,
    TransportKind,
    WireProfile,
    check_header,
    trace_info,
    trace_recv,
    trace_send,
)
from .sse import SseEvent, SseLimitExceeded, SseParser, iter_events

# Header-safe characters for Mcp-Name / Mcp-Param-* values (SEP-2243): plain
# printable ASCII without leading/trailing space.  Anything else, or text that
# looks like our sentinel, is sent base64-encoded.
_HEADER_SAFE = re.compile(r"[\x21-\x7e]([\x20-\x7e]*[\x21-\x7e])?")
_B64_PREFIX = "=?base64?"
# The parameter each method repeats in Mcp-Name.  The events/* ones are the Events extension's.
_NAME_PARAM = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri",
               "events/poll": "name", "events/stream": "name",
               "events/subscribe": "name", "events/unsubscribe": "name"}
# Limits on Last-Event-ID resumption, so a flapping server can't loop us.
_MAX_RESUMES = 5
_MAX_RETRY_WAIT = 30.0


def encode_header_value(value: str) -> str:
    if _HEADER_SAFE.fullmatch(value) and not value.startswith(_B64_PREFIX):
        return value
    return _B64_PREFIX + base64.b64encode(value.encode()).decode() + "?="


def _iter_lines(resp: Any) -> Iterator[bytes]:
    """Lines from a streaming response as soon as each arrives; a line without end is refused.

    urllib3's own line iterator reads 64 KiB at a time and blocks until it
    has them, which stalls a live SSE stream; read1() returns what is there.
    """
    parts: list[bytes] = []  # of the line not yet ended
    size = 0
    while chunk := resp.read1(65536):
        *ended, rest = chunk.split(b"\n")
        for line in ended:
            yield b"".join((*parts, line, b"\n"))
            parts, size = [], 0
        parts.append(rest)
        size += len(rest)
        if size > MAX_RESPONSE_BYTES:
            raise SseLimitExceeded(f"SSE line exceeds {MAX_RESPONSE_BYTES} octets")
    if size:
        yield b"".join(parts)


class OpenEnded(Protocol):
    """What a stream needs of the open-ended request it carries: see protocol.OpenRequest."""

    def intake(self, msg: JsonObject, octets: int) -> bool: ...

    @property
    def hang_up(self) -> bool: ...


@dataclass(frozen=True)
class _OpenEnd:
    """In the inbox, after the last message of an open-ended request whose stream has ended."""

    request_id: Any
    why: str


@dataclass(eq=False)
class Stream:
    resp: Any  # urllib3 BaseHTTPResponse
    parser: SseParser
    origin: str  # "POST tools/call", "GET", ...
    # The request this POST stream must answer, for resumption decisions.
    request_id: Any = None
    answered: bool = False
    abandoned: bool = False
    resumes: int = 0
    events: int = 0
    # The open-ended request it answers, if that is what it is for.
    request: OpenEnded | None = None
    done: threading.Event = field(default_factory=threading.Event)


class HttpTransport:
    kind: TransportKind = "http"

    def __init__(
        self,
        url: str,
        *,
        net: NetConfig | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        self.url = url
        self.trace = True
        self.timeout = timeout
        self.net = net if net is not None else NetConfig.from_env()
        self.wire = WireProfile()
        for k, v in (extra_headers or {}).items():
            check_header(k, v)
        self.wire.extra_headers.update(extra_headers or {})
        # Authorization is kept apart from extra_headers so OAuth can swap it.
        self.authorization: str | None = None
        self.auth: AuthProvider | None = None
        self._session_id: str | None = None
        self._inbox: deque[Any] = deque()
        self._q: queue.Queue[tuple[str, Any, Any]] = queue.Queue()
        self._streams: set[Stream] = set()
        self._get_stream: Stream | None = None
        # A request stream that ended unanswered, cannot be resumed, and is
        # reported once no open stream still owes a response (_owed).
        self._unanswered: str | None = None
        # Open-ended requests, by ID.  The session adds one before sending it, and is told
        # through on_open_end(id, why), on the main thread, if its stream ends without a response.
        self.open_ended: dict[Any, OpenEnded] = {}
        self.on_open_end: Callable[[Any, str], None] | None = None
        self.batches_received = 0
        self.resumptions = 0
        self.primed_streams = 0
        self.last_status: int | None = None
        self.last_headers: dict[str, str] = {}
        self._pool = HttpClient(
            self.net,
            retries=urllib3.util.Retry(total=3, redirect=0),
            timeout=urllib3.util.Timeout(connect=HTTP_CONNECT_TIMEOUT, read=timeout),
        )

    @property
    def verify_tls(self) -> bool:
        return self.net.verify_tls

    def via(self) -> str:
        """' via proxy …' when requests to the server are proxied, else ''."""
        route = self._pool.route_for(self.url)
        return f" via proxy {redact_url(route.proxy)}" if route.proxy else ""

    # ── headers ────────────────────────────────────────────────────────

    @property
    def session_id(self) -> str | None:
        return self._session_id

    def describe(self) -> str:
        return f"Streamable HTTP: {self.url}{self.via()}"

    def brief(self) -> str:
        return bare_url(self.url)

    def base_headers(self) -> dict[str, str]:
        h = dict(self.wire.extra_headers)
        if self.authorization:
            h["Authorization"] = self.authorization
        if self.wire.sessions and self._session_id:
            h["Mcp-Session-Id"] = self._session_id
        if self.wire.version_header and self.wire.protocol_version:
            h["MCP-Protocol-Version"] = self.wire.protocol_version
        return h

    def _post_headers(self, payload: Payload, extra: Mapping[str, str] | None) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        h.update(self.base_headers())
        if self.wire.method_headers and isinstance(payload, dict):
            method = payload.get("method")
            if isinstance(method, str):
                h["Mcp-Method"] = method
                params = payload.get("params")
                if isinstance(params, dict) and method in _NAME_PARAM:
                    target = params.get(_NAME_PARAM[method])
                    if isinstance(target, str):
                        h["Mcp-Name"] = encode_header_value(target)
        for k, v in (extra or {}).items():
            check_header(k, v)
            h[k] = v
        return h

    # ── sending ────────────────────────────────────────────────────────

    def _request(
        self, method: str, headers: dict[str, str], body: bytes | None, *, url: str | None = None,
        read_timeout: float | None | bool = False,
    ) -> Any:
        kw: dict[str, Any] = {}
        if read_timeout is not False:
            kw["timeout"] = urllib3.util.Timeout(connect=HTTP_CONNECT_TIMEOUT, read=read_timeout)
        try:
            return self._pool.request(
                method,
                url or self.url,
                body=body,
                headers=headers,
                preload_content=False,
                redirect=False,
                **kw,
            )
        except urllib3.exceptions.MaxRetryError as e:
            raise TransportError(describe_error(self._pool, url or self.url, e.reason or e)) from None
        except (urllib3.exceptions.SSLError, urllib3.exceptions.ProxyError, ProxyConfigError) as e:
            raise TransportError(describe_error(self._pool, url or self.url, e)) from None
        except urllib3.exceptions.HTTPError as e:
            raise TransportError(f"HTTP error: {e}") from None

    def _request_open_ended(self, headers: dict[str, str], body: bytes) -> Any:
        """POST a request whose reply has no time limit once it has started.

        One read timeout covers both the wait for the headers and every
        read after them.  The first still needs a limit, so the POST runs
        without one on its own thread and the limit is on waiting for it."""
        box: queue.Queue[Any] = queue.Queue()
        given_up = threading.Event()

        def post() -> None:
            leave_job_signals_to_main()
            try:
                got = self._request("POST", headers, body, url=self.post_url(), read_timeout=None)
            except Exception as e:
                got = e
            box.put(got)
            if given_up.is_set() and not isinstance(got, Exception):
                got.close()

        threading.Thread(target=post, daemon=True).start()
        try:
            got = box.get(timeout=self.timeout)
        except (queue.Empty, KeyboardInterrupt) as e:
            given_up.set()
            if not box.empty() and not isinstance(late := box.get(), Exception):
                late.close()  # it came just as we gave up
            if isinstance(e, KeyboardInterrupt):
                raise
            raise ReceiveTimeout(f"Server sent nothing for {self.timeout:g}s") from None
        if isinstance(got, Exception):
            raise got
        return got

    def post_url(self) -> str:
        return self.url

    def _authorized(self, attempt: int, do: Callable[[], None]) -> None:
        """Run an HTTP exchange, renewing credentials on 401/403 if we can."""
        while True:
            if self.auth is not None:
                header = self.auth.current_header()
                if header:
                    self.authorization = header
            try:
                do()
                return
            except AuthRequiredError as e:
                if self.auth is None:
                    raise
                header = self.auth.handle_challenge(e.status, e.www_authenticate or None, attempt)
                if not header:
                    raise
                self.authorization = header
                attempt += 1

    def send(self, payload: Payload, *, headers: Mapping[str, str] | None = None) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode()
        trace_send(payload, show=self.trace)
        origin = "POST"
        request_id = None
        if isinstance(payload, dict) and isinstance(payload.get("method"), str):
            origin = f"POST {payload['method']}"
            request_id = payload.get("id")

        def post() -> None:
            hdrs = self._post_headers(payload, headers)
            if self._is_open_ended(request_id):
                resp = self._request_open_ended(hdrs, body)
            else:
                resp = self._request("POST", hdrs, body, url=self.post_url())
            self._handle_response(resp, origin, request_id)

        self._authorized(1, post)

    def send_bytes(self, data: bytes) -> None:
        """POST raw bytes as the body, for malformed-input testing."""
        if self.trace:
            trace_info(f"POST raw body: {sanitize(data.decode('utf-8', errors='replace'))}")
        resp = self._request("POST", self._post_headers({}, None), data, url=self.post_url())
        self._handle_response(resp, "POST raw", None)

    def _handle_response(self, resp: Any, origin: str, request_id: Any) -> None:
        keep_open = False
        self._unanswered = None  # a new exchange: an older unanswered stream is old news
        try:
            self.last_status = resp.status
            self.last_headers = dict(resp.headers)
            if self.trace:
                trace_info(f"HTTP {resp.status} {resp.headers.get('Content-Type', '')}".rstrip())
            self._check_status(resp)
            new_session_id = resp.headers.get("Mcp-Session-Id")
            if new_session_id and self.wire.sessions:
                # Per spec, session IDs are visible ASCII (0x21-0x7E).  Strip
                # anything else so it can't inject headers when echoed back.
                self._session_id = re.sub(r"[^\x21-\x7e]", "", new_session_id)
            ctype = resp.headers.get("Content-Type", "")
            if "text/event-stream" in ctype:
                self._start_stream(resp, origin, request_id)
                keep_open = True
            elif "application/json" in ctype:
                self._read_json_body(resp)
            elif resp.status == 202 or not ctype:
                resp.read()
            else:
                data = resp.read(1024)
                raise TransportError(
                    f"Unexpected Content-Type {sanitize(ctype)!r} "
                    f"(status {resp.status}): {sanitize(repr(data[:200]))}"
                )
            if not keep_open and self._is_open_ended(request_id):
                self._over(request_id, "the server answered without opening a stream")
        finally:
            if not keep_open:
                resp.release_conn()

    def _check_status(self, resp: Any) -> None:
        status = resp.status
        if 300 <= status < 400:
            location = sanitize(resp.headers.get("Location", "(none)"))
            resp.read()
            raise TransportError(
                f"Server returned redirect {status} to {location}; redirects are not followed for security"
            )
        if status < 400:
            return
        body = resp.read(64 * 1024)
        messages: list[Any] = []
        if "json" in resp.headers.get("Content-Type", ""):
            try:
                messages, _ = expand(json.loads(body))
            except (json.JSONDecodeError, UnicodeDecodeError):
                pass
        for m in messages:
            trace_recv(m, f"(HTTP {status})", show=self.trace)
        headers = dict(resp.headers)
        if status == 404 and self._session_id:
            self._session_id = None
            raise SessionExpiredError("Session expired (HTTP 404); re-initialize with /reconnect")
        preview = sanitize(repr(body[:200]))
        cls = AuthRequiredError if status in (401, 403) else HttpStatusError
        raise cls(status, f"HTTP {status} from server: {preview}", headers=headers, body=body, messages=messages)

    def _read_json_body(self, resp: Any) -> None:
        data = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(data) > MAX_RESPONSE_BYTES:
            raise TransportError(f"Response body exceeds {MAX_RESPONSE_BYTES} octets")
        if not data.strip():
            return
        try:
            obj = json.loads(data)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            eprint(red(f"Malformed JSON from server: {e}"))
            eprint(red(f"  Raw body: {sanitize(repr(data[:200]))}"))
            return
        self._enqueue(obj)

    def _enqueue(self, obj: Any) -> None:
        trace_recv(obj, show=self.trace)
        items, is_batch = expand(obj)
        if is_batch:
            self.batches_received += 1
        self._inbox.extend(items)

    # ── streams ────────────────────────────────────────────────────────

    def _start_stream(self, resp: Any, origin: str, request_id: Any, *, parser: SseParser | None = None,
                      resumes: int = 0) -> Stream:
        request = self.open_ended.get(request_id) if self._is_open_ended(request_id) else None
        s = Stream(resp, parser or SseParser(MAX_RESPONSE_BYTES, per_event=request is not None), origin, request_id,
                   resumes=resumes, request=request)
        self._streams.add(s)
        threading.Thread(target=self._read_stream, args=(s,), daemon=True).start()
        return s

    def _read_stream(self, s: Stream) -> None:
        """Reader thread: parse events, queue them or give them to the request; never prints."""
        leave_job_signals_to_main()
        hung_up = False
        try:
            for ev in iter_events(_iter_lines(s.resp), s.parser):
                if s.abandoned:
                    return
                s.events += 1
                if ev.event != "message":
                    self._q.put(("event", s, ev))
                    continue
                try:
                    obj = json.loads(ev.data)
                except json.JSONDecodeError as e:
                    self._q.put(("warn", s, f"Malformed JSON in SSE event: {e}; payload {ev.data[:200]!r}"))
                    continue
                if s.request_id is not None and isinstance(obj, dict) and obj.get("id") == s.request_id \
                        and "method" not in obj:
                    s.answered = True
                if s.request is None or not isinstance(obj, dict) or not s.request.intake(obj, len(ev.data.encode())):
                    self._q.put(("msg", s, obj))
                elif s.request.hang_up:
                    hung_up = True
                    return
        except SseLimitExceeded as e:
            if not s.abandoned:
                self._q.put(("error", s, TransportError(str(e))))
        except urllib3.exceptions.ReadTimeoutError:
            if not s.abandoned:
                self._q.put(("error", s, ReceiveTimeout(f"Server sent nothing for {self.timeout:g}s")))
        except Exception as e:
            # Closing a response from the main thread (abandon) races with
            # http.client inside read1(), which can then raise almost
            # anything (AttributeError on a cleared socket, ValueError, ...).
            if not s.abandoned:
                self._q.put(("broken", s, e))
        finally:
            if s.abandoned or hung_up:
                try:
                    s.resp.close()  # hang up, which tells the server; the pool would keep the connection open
                except Exception:
                    pass
            s.done.set()
            self._q.put(("end", s, None))

    def _handle_event(self, s: Stream, ev: SseEvent) -> None:
        """Non-"message" SSE events.  Subclasses (HTTP+SSE) override."""
        if self.trace:
            trace_info(f"SSE event {sanitize(ev.event)!r} ignored")

    def _stream_ended(self, s: Stream, error: Exception | None) -> None:
        self._streams.discard(s)
        if s is self._get_stream:
            self._get_stream = None
        try:
            s.resp.release_conn()
        except Exception:
            pass
        if s.abandoned:
            return
        if s.parser.primed:
            self.primed_streams += 1
        if s.request_id is not None and not s.answered:
            if self._can_resume(s):
                self._resume(s)
                return
            if s.request is not None:
                self._over(s.request_id, f"its stream broke: {error}" if error else "the server closed its stream")
                return
            if error is not None:
                raise ConnectionClosed(f"Response stream for {s.origin} broke: {error}") from None
            self._unanswered = s.origin

    def _owed(self) -> bool:
        """Whether an open POST stream has yet to carry its response.

        A response comes only on its request's stream or a resumption of
        it, never on the GET stream; so once no open stream owes one, a
        dead request stream's answer can never arrive, and waiting out the
        timeout would only delay saying so."""
        return any(s.request_id is not None and not s.answered and s.request is None for s in self._streams)

    def _take_unanswered(self) -> NoPendingMessages | None:
        if self._unanswered is None or self._owed():
            return None
        origin, self._unanswered = self._unanswered, None
        return NoPendingMessages(f"Server closed the {origin} stream without answering")

    def _can_resume(self, s: Stream) -> bool:
        # Resumption (2025-03-26 to 2025-11-25) needs an event id to resume from.
        return self.wire.sessions and s.parser.last_event_id is not None and s.resumes < _MAX_RESUMES

    def _resume(self, s: Stream) -> None:
        wait = min((s.parser.retry_ms or 0) / 1000, _MAX_RETRY_WAIT)
        if self.trace:
            trace_info(f"resuming {s.origin} stream from event {sanitize(s.parser.last_event_id or '')}"
                       + (f" after {wait:g}s" if wait else ""))
        if wait:
            time.sleep(wait)
        self.resumptions += 1
        headers = {"Accept": "text/event-stream", **self.base_headers()}
        headers["Last-Event-ID"] = s.parser.last_event_id or ""
        resp = self._request("GET", headers, None)
        try:
            self._check_status(resp)
        except Exception:
            resp.release_conn()
            raise
        parser = SseParser(MAX_RESPONSE_BYTES)
        parser.last_event_id = s.parser.last_event_id
        self._start_stream(resp, s.origin + " (resumed)", s.request_id, parser=parser, resumes=s.resumes + 1)

    # ── receiving ──────────────────────────────────────────────────────

    def _process(self, kind: str, s: Stream, item: Any) -> None:
        if kind == "msg":
            if not s.abandoned:
                self._enqueue(item)
        elif kind == "event":
            self._handle_event(s, item)
        elif kind == "warn":
            eprint(red(sanitize(item)))
        elif kind == "error":
            self._streams.discard(s)
            if s.request is not None:
                self._over(s.request_id, str(item))
                return
            raise item
        elif kind == "broken":
            s.done.set()
            self._stream_ended(s, item)
        elif kind == "end":
            if s in self._streams:
                self._stream_ended(s, None)

    def _is_open_ended(self, request_id: Any) -> bool:
        # A user may send any JSON as an ID, a list included, to see what the server does.
        return isinstance(request_id, (int, str)) and request_id in self.open_ended

    def _over(self, request_id: Any, why: str) -> None:
        """An open-ended request has ended without a response."""
        self.open_ended.pop(request_id, None)
        # Told in turn, once the messages that came before it have been handled.
        self._inbox.append(_OpenEnd(request_id, why))

    def _tell_open_ends(self) -> None:
        """Say which open-ended requests are over, for those at the front of the inbox."""
        while self._inbox and isinstance(end := self._inbox[0], _OpenEnd):
            self._inbox.popleft()
            if self.on_open_end is not None:
                self.on_open_end(end.request_id, end.why)

    def receive(self, timeout: float | None = None) -> Any:
        wait = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + wait
        while True:
            self._tell_open_ends()
            if self._inbox:
                return self._inbox.popleft()
            if (dead := self._take_unanswered()) is not None:
                raise dead
            if not self._streams and self._q.empty():
                raise NoPendingMessages("No open response stream from server")
            remaining = deadline - time.monotonic()
            try:
                kind, s, item = self._q.get(timeout=max(remaining, 0)) if remaining > 0 else self._q.get_nowait()
            except queue.Empty:
                raise ReceiveTimeout(f"Server sent nothing for {wait:g}s") from None
            self._process(kind, s, item)

    def poll(self) -> list[Any]:
        while True:
            try:
                kind, s, item = self._q.get_nowait()
            except queue.Empty:
                break
            try:
                self._process(kind, s, item)
            except TransportError as e:
                eprint(red(f"Stream error: {e}"))
        if (dead := self._take_unanswered()) is not None:
            eprint(red(f"Stream error: {dead}"))
        self._tell_open_ends()
        out: list[Any] = []
        while self._inbox and not isinstance(self._inbox[0], _OpenEnd):
            out.append(self._inbox.popleft())
        return out

    def abandon_streams(self) -> None:
        """Drop open POST response streams (after Ctrl-C or a timeout), but not open-ended ones."""
        for s in list(self._streams):
            if s is not self._get_stream and s.request is None:
                self._abandon(s)

    def abandon_request(self, request_id: Any) -> None:
        """Drop one open-ended request's stream; from 2026-07-28 that is how it is cancelled."""
        self.open_ended.pop(request_id, None)
        for s in list(self._streams):
            if s.request is not None and s.request_id == request_id:
                self._abandon(s)

    def _abandon(self, s: Stream) -> None:
        s.abandoned = True
        self._streams.discard(s)
        shutdown = getattr(s.resp, "shutdown", None)
        try:
            if shutdown is not None:
                shutdown()  # wakes the reader thread, which then closes it
            else:
                s.resp.release_conn()
        except Exception:
            pass

    # ── GET listening stream (2025-03-26 to 2025-11-25) ────────────────

    def open_listen_stream(self) -> None:
        """Open the GET stream for unsolicited server messages; raises on 405."""
        if self._get_stream is not None:
            return

        def get() -> None:
            headers = {"Accept": "text/event-stream", **self.base_headers()}
            if self.trace:
                trace_info(f"GET {self.url} (listening stream)")
            resp = self._request("GET", headers, None, read_timeout=None)
            try:
                if self.trace:
                    trace_info(f"HTTP {resp.status} {resp.headers.get('Content-Type', '')}".rstrip())
                self._check_status(resp)
                if "text/event-stream" not in resp.headers.get("Content-Type", ""):
                    raise TransportError("GET did not return an SSE stream")
            except Exception:
                resp.release_conn()
                raise
            self._get_stream = self._start_stream(resp, "GET", None)

        self._authorized(1, get)

    def close_listen_stream(self) -> None:
        if self._get_stream is not None:
            self._abandon(self._get_stream)
            self._get_stream = None

    @property
    def listening(self) -> bool:
        return self._get_stream is not None

    # ── lifecycle ──────────────────────────────────────────────────────

    def close(self) -> None:
        for s in list(self._streams):
            self._abandon(s)
        self._get_stream = None
        self.open_ended.clear()
        # Per spec (2025-03-26 to 2025-11-25), DELETE ends the session.
        if self._session_id and self.wire.sessions:
            try:
                resp = self._request("DELETE", self.base_headers(), None)
                resp.read()
                resp.release_conn()
            except Exception:
                pass  # best-effort; we're closing anyway
        self._session_id = None
        self._inbox.clear()
        self._pool.clear()

    def reconnect(self) -> None:
        eprint(bold_err("Starting a new HTTP session..."))
        self.close()
