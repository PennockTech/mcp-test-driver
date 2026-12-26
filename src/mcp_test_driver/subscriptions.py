# Copyright 2026 Phil Pennock — see LICENSE file.

"""subscriptions/listen (2026-07-28): opting in to notifications, on a request that stays open.

One request carries a filter of list changes and resource URIs, and the
server first acknowledges the part it will honour.  /listen holds one for
a while; /resource subscribe holds one per URI until told to stop, which
is how that revision replaced resources/subscribe.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .color import bold, dim, yellow
from .diagnostics import Level
from .messages import JsonObject, as_obj
from .protocol import OpenRequest
from .sanitize import safe_json, sanitize

if TYPE_CHECKING:
    from .protocol import McpSession

ACKNOWLEDGED = "notifications/subscriptions/acknowledged"


class ListenRequest(OpenRequest):
    """One subscriptions/listen request; `uri` when it is for one resource's updates."""

    def __init__(self, session: McpSession, flt: JsonObject, *, uri: str | None = None) -> None:
        super().__init__("subscriptions/listen", {"notifications": flt})
        self.session = session
        self.filter = flt
        self.uri = uri
        # The part of the filter the server agreed to.
        self.acked: JsonObject = {}
        # Whether to say when it ends: not while the command that opened it is still waiting,
        # since that says so itself.
        self.announce = False

    def on_notification(self, msg: JsonObject) -> bool:
        if msg.get("method") != ACKNOWLEDGED:
            if not self.confirmed:
                self.session.findings.violation(
                    "subscription-notification-before-ack",
                    f"server sent {sanitize(str(msg.get('method')))} on a subscription before acknowledging it",
                    "basic/patterns/subscriptions#acknowledgment",
                )
            return False
        self.confirmed = True
        self.acked = as_obj(as_obj(msg.get("params")).get("notifications"))
        print(bold(f"Subscription {self.id} acknowledged: ") + safe_json(self.acked, indent=None))
        declined = self.declined()
        if declined:
            print(dim(f"  server declined: {', '.join(sanitize(d) for d in declined)}"))
        extra = {k for k in self.acked if k not in self.filter}
        if extra:
            self.session.findings.violation(
                "subscription-extra-types",
                f"server acknowledged notification types we did not request: {sanitize(', '.join(sorted(extra)))}",
                "basic/patterns/subscriptions",
            )
        return True

    def declined(self) -> list[str]:
        """What we asked for and the server left out: types, and URIs within resourceSubscriptions."""
        out = sorted(k for k in self.filter if k not in self.acked)
        uris = self.acked.get("resourceSubscriptions")
        if isinstance(uris, list):
            out += [u for u in self.filter.get("resourceSubscriptions", []) if u not in uris]
        return out

    def note_if_unconfirmed(self) -> None:
        if not self.confirmed:
            self.session.findings.violation(
                "subscription-not-acknowledged",
                f"server never sent {ACKNOWLEDGED}",
                "basic/patterns/subscriptions#acknowledgment",
                level=Level.WARNING,
            )

    def on_end(self) -> None:
        if self.announce and self.uri is not None:
            print(yellow(f"Subscription to {sanitize(self.uri)} is over: {sanitize(self.ended or '')}."))


def resource_subscriptions(session: McpSession) -> list[ListenRequest]:
    """The open /resource subscribe requests, oldest first."""
    return [r for r in session.open_requests.values() if isinstance(r, ListenRequest) and r.uri is not None]
