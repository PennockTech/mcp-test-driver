# Copyright 2026 Phil Pennock — see LICENSE file.

"""Transport protocol, wire profile, errors and tracing shared by all transports."""

from __future__ import annotations

import json
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol

from ..color import cyan, dim, eprint, yellow
from ..messages import JsonObject, Payload
from ..tracelog import HISTORY

if TYPE_CHECKING:
    from ..net import NetConfig

# Size and timeout limits.
MAX_LINE_BYTES = 16 * 1024 * 1024  # 16 MiB per JSON-RPC message
MAX_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MiB for HTTP response bodies
HTTP_CONNECT_TIMEOUT = 10.0  # seconds to establish TCP+TLS
DEFAULT_TIMEOUT = 120.0  # seconds to wait for a reply

TransportKind = Literal["stdio", "http", "sse"]


class TransportError(Exception):
    """A transport-level failure."""


class SessionExpiredError(TransportError):
    """HTTP 404 on a request carrying a session ID: the session has gone."""


class ConnectionClosed(TransportError):
    """The peer closed the connection (EOF on stdio, stream end on HTTP)."""


class ReceiveTimeout(TransportError):
    """Nothing arrived within the timeout."""


class NoPendingMessages(TransportError):
    """HTTP: no open stream or queued message could still carry a reply."""


class HttpStatusError(TransportError):
    """An HTTP error status, with any JSON-RPC messages found in the body."""

    def __init__(
        self,
        status: int,
        message: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes = b"",
        messages: list[object] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.headers = dict(headers or {})
        self.body = body
        self.messages = messages or []


class AuthRequiredError(HttpStatusError):
    """HTTP 401/403: the server wants (different) credentials."""

    @property
    def www_authenticate(self) -> str:
        for k, v in self.headers.items():
            if k.lower() == "www-authenticate":
                return v
        return ""


@dataclass
class WireProfile:
    """How to frame requests for the protocol revision in use.

    The session sets this after negotiation; HTTP transports read it for
    headers.  stdio has no header layer, so only `protocol_version` matters
    there (and only as information).
    """

    protocol_version: str | None = None
    # Send MCP-Protocol-Version (2025-06-18+).
    version_header: bool = False
    # Send Mcp-Method / Mcp-Name (2026-07-28+).
    method_headers: bool = False
    # Track and send Mcp-Session-Id (2025-03-26 to 2025-11-25).
    sessions: bool = True
    extra_headers: dict[str, str] = field(default_factory=dict)


class AuthProvider(Protocol):
    """Supplies and renews the Authorization header for HTTP transports."""

    def current_header(self) -> str | None: ...

    def handle_challenge(self, status: int, www_authenticate: str | None, attempt: int) -> str | None:
        """A new Authorization header after a 401/403, or None to give up."""
        ...

    def brief(self) -> str:
        """What we hold, in a few words, without contacting anyone."""
        ...


class Transport(Protocol):
    """A bidirectional JSON-RPC message pipe.

    The session drives it: `send` a payload, then `receive` messages until
    the reply arrives, handling notifications and server requests on the
    way.  Transports never interpret messages beyond framing.
    """

    trace: bool
    wire: WireProfile
    kind: TransportKind
    timeout: float  # seconds receive() waits unless told otherwise
    # How OAuth answers a challenge (HTTP only; always None on stdio).
    auth: AuthProvider | None
    # Batches received, for diagnostics.
    batches_received: int

    @property
    def url(self) -> str | None:
        """The MCP endpoint, or None on stdio."""
        ...

    @property
    def net(self) -> NetConfig | None:
        """The network settings HTTP requests use, or None on stdio."""
        ...

    def send_bytes(self, data: bytes) -> None:
        """Send octets exactly as given, for malformed-input testing."""
        ...

    def send(self, payload: Payload, *, headers: Mapping[str, str] | None = None) -> None: ...

    def receive(self, timeout: float | None = None) -> JsonObject | Any:
        """Next incoming message.

        Raises ReceiveTimeout, ConnectionClosed, or NoPendingMessages.
        The value is whatever JSON the peer sent; the caller validates it.
        """
        ...

    def poll(self) -> list[Any]:
        """Messages that have already arrived, without blocking; call it again until there are none."""
        ...

    @property
    def session_id(self) -> str | None: ...

    def describe(self) -> str: ...

    def brief(self) -> str:
        """The peer in a few words, without anything that may be a credential."""
        ...

    def close(self) -> None: ...

    def reconnect(self) -> None: ...


# Each traced message is cut after this many octets, so a big data: icon,
# app body or tool list does not flood the terminal.  Module-wide rather
# than per transport because replies can be traced on reader threads and
# after a transport switch.  None traces everything in full.
DEFAULT_TRACE_LIMIT = 1024
_trace_limit: int | None = DEFAULT_TRACE_LIMIT
# A tighter limit for the duration of one command (see trace_truncated).
_trace_override: int | None = None


def set_trace_limit(limit: int | None) -> None:
    """Cut each traced message past `limit` octets from now on; None or 0 shows it whole."""
    global _trace_limit
    _trace_limit = limit if limit and limit > 0 else None


def trace_limit() -> int | None:
    """The limit in force now: the tighter of the configured one and any override."""
    limits = [n for n in (_trace_limit, _trace_override) if n is not None]
    return min(limits, default=None)


@contextmanager
def trace_truncated(limit: int) -> Generator[None]:
    """Trace messages (a saved file's body, say) only up to `limit` octets."""
    global _trace_override
    previous, _trace_override = _trace_override, limit
    try:
        yield
    finally:
        _trace_override = previous


def _cut(text: str) -> str:
    """The text up to the trace limit, saying how much was left out.  The cut is
    for display only: what is cut is no longer valid JSON."""
    return cut(text, trace_limit())


def cut(text: str, limit: int | None) -> str:
    """The text up to `limit` octets (None: all of it), saying how much was left out."""
    if limit is None:
        return text
    raw = text.encode("utf-8", "surrogatepass")
    if len(raw) <= limit:
        return text
    kept = raw[:limit].decode("utf-8", "ignore")  # drop a split character, never mangle one
    return f"{kept}…[{len(raw) - len(kept.encode('utf-8', 'surrogatepass'))} more octets]"


def trace_send(payload: Payload, note: str = "", *, show: bool = True) -> None:
    """Record a sent message in the trace history, and print it if `show`."""
    HISTORY.record(">>>", payload, note)
    if show:
        suffix = f"  {note}" if note else ""
        eprint(cyan(f">>> {_cut(json.dumps(payload))}{suffix}"))


def trace_recv(msg: object, note: str = "", *, show: bool = True, record: bool = True) -> None:
    """Record a received message in the trace history, and print it if `show`.

    An event of the Events extension is recorded when it comes and printed when it is
    shown, so that the limits on showing events hold for the trace too."""
    if record:
        HISTORY.record("<<<", msg, note)
        show = show and not (isinstance(msg, dict) and msg.get("method") == "notifications/events/event")
    if show:
        suffix = f"  {note}" if note else ""
        eprint(yellow(f"<<< {_cut(json.dumps(msg))}{suffix}"))


def trace_info(text: str) -> None:
    eprint(dim(f"--- {_cut(text)}"))


_SECRET_HEADERS = {"authorization", "proxy-authorization", "cookie", "set-cookie"}


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Copy of headers safe to print: credentials are masked."""
    out: dict[str, str] = {}
    for k, v in headers.items():
        if k.lower() in _SECRET_HEADERS:
            scheme = v.split(" ", 1)[0] if " " in v else ""
            out[k] = f"{scheme} <redacted>".strip()
        else:
            out[k] = v
    return out


def check_header(name: str, value: str) -> None:
    """Refuse header names/values that could split or inject headers."""
    if not name or any(c in name for c in "\r\n:\0 \t"):
        raise ValueError(f"invalid header name: {name!r}")
    if any(c in value for c in "\r\n\0"):
        raise ValueError(f"invalid characters in value of header {name}")
