# Copyright 2026 Phil Pennock — see LICENSE file.

"""Raw protocol access: arbitrary requests, notifications and payloads.

These exist for negative and edge-case testing, so they deliberately do not
validate what the user sends.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from ..color import bold, dim
from ..messages import Kind, classify
from ..parse import parse_args
from ..sanitize import safe_json, sanitize
from ..transport import NoPendingMessages, ReceiveTimeout, check_header, redact_headers
from . import Arg, Args, Command, Param, UsageError

if TYPE_CHECKING:
    from ..repl import Repl
    from ..transport.base import WireProfile

# How long /raw waits for replies it cannot tie to a request id.
_RAW_COLLECT_TIMEOUT = 2.0


def _params(text: str | None) -> dict[str, Any] | None:
    return parse_args(text) if text else None


_METHOD = Param("method", complete=Arg.METHOD)
_PARAMS = Param("params", rest=True, optional=True, shown="[key=val ... | {json}]")


class Send(Command, name="/send", group="protocol",
           also="request method", summary="Send any JSON-RPC request and show the response"):
    params = (_METHOD, _PARAMS)
    notes = "Framing (_meta, headers) follows the negotiated revision; use /raw to bypass it."

    def run(self, repl: Repl, a: Args) -> None:
        method = a.text("method")
        resp = repl.session.send_request(method, _params(a.opt_text("params")))
        if method == "tools/call":
            repl.show_call(resp)
        else:
            repl.show(resp)


class Notify(Command, name="/notify", group="protocol", summary="Send any JSON-RPC notification"):
    params = (_METHOD, _PARAMS)

    def run(self, repl: Repl, a: Args) -> None:
        repl.session.notify(a.text("method"), _params(a.opt_text("params")))
        print(dim("Sent."))


def _ids(payload: Any) -> list[Any]:
    items = payload if isinstance(payload, list) else [payload]
    return [m["id"] for m in items if isinstance(m, dict) and "id" in m and "method" in m]


class Raw(Command, name="/raw", group="protocol",
          summary="Send a payload exactly as typed (JSON, batch array, or invalid text)"):
    params = (Param("text", rest=True),)
    notes = ("Valid JSON is sent as-is (no _meta added); anything else is sent as raw\n"
             "octets, for testing the server's error handling.  Replies are shown raw.")

    def run(self, repl: Repl, a: Args) -> None:
        text = a.text("text")
        session = repl.session
        try:
            payload: Any = json.loads(text)
        except json.JSONDecodeError:
            payload = None
        if payload is None:
            print(dim("(not valid JSON; sending raw octets)"))
            session.transport.send_bytes(text.encode())
            expected: list[Any] = []
        else:
            session.reserve_ids(_ids(payload))
            session.send_raw(payload)
            expected = _ids(payload)
        _collect(repl, expected)


def _collect(repl: Repl, expected: list[Any]) -> None:
    """Show replies: wait for each expected id, then whatever else is pending."""
    session = repl.session
    pending = list(expected)
    while True:
        # Expected replies get the normal timeout; after that (or for payloads
        # with no ids, such as malformed input) linger briefly for errors.
        timeout = None if pending else _RAW_COLLECT_TIMEOUT
        try:
            msg = session.transport.receive(timeout)
        except (ReceiveTimeout, NoPendingMessages):
            break
        if classify(msg) == Kind.RESPONSE and isinstance(msg, dict):
            rid = msg.get("id")
            repl.remember(msg)
            print(bold(f"response id={sanitize(str(rid))}:"))
            print(safe_json(msg))
            if rid in pending:
                pending.remove(rid)
            if not pending and expected:
                break
            continue
        session.handle_incoming(msg)
    if pending:
        print(dim(f"(no response for id(s) {', '.join(map(str, pending))})"))


class Meta(Command, name="/meta", group="protocol", summary="Show or set sticky _meta fields added to every request"):
    params = (Param("fields", rest=True, optional=True, shown="[key=val ...]"),)
    own_usage = "show, or set"

    def run(self, repl: Repl, a: Args) -> None:
        session = repl.session
        text = a.opt_text("fields")
        if text:
            fields = parse_args(text)
            if not fields and not text.startswith("{"):  # words without `=` parse to nothing
                raise UsageError("Expected key=val")
            session.meta_overrides.update(fields)
        if session.meta_overrides:
            print(safe_json(session.meta_overrides))
        else:
            print(dim("No sticky _meta."))


class MetaClear(Command, parent=Meta, name="clear", summary="remove all"):
    def run(self, repl: Repl, a: Args) -> None:
        repl.session.meta_overrides.clear()
        print(dim("Sticky _meta cleared."))


class Header(Command, name="/header", group="protocol", also="http", summary="Show or set sticky HTTP headers"):
    params = (Param("header", rest=True, optional=True, shown="[Name: value]"),)
    own_usage = "show, or set (an empty value removes it)"

    def run(self, repl: Repl, a: Args) -> None:
        text = a.opt_text("header")
        name, sep, value = (text or "").partition(":")
        if text and not sep:
            raise UsageError("Expected Name: value")
        wire = _wire(repl)
        if text:
            name, value = name.strip(), value.strip()
            if value:
                check_header(name, value)
                wire.extra_headers[name] = value
            else:
                wire.extra_headers.pop(name, None)
        _show_headers(wire.extra_headers)


class HeaderClear(Command, parent=Header, name="clear", summary="remove all"):
    def run(self, repl: Repl, a: Args) -> None:
        wire = _wire(repl)
        wire.extra_headers.clear()
        _show_headers(wire.extra_headers)


def _wire(repl: Repl) -> WireProfile:
    if repl.session.transport.kind == "stdio":
        print(dim("Note: stdio has no header layer; headers are only sent over HTTP."))
    return repl.session.transport.wire


def _show_headers(headers: dict[str, str]) -> None:
    if headers:
        for k, v in redact_headers(headers).items():
            print(f"  {sanitize(k)}: {sanitize(v)}")
    else:
        print(dim("No sticky headers."))
