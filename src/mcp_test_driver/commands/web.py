# Copyright 2026 Phil Pennock — see LICENSE file.

"""Builtins that fetch documents beside the MCP endpoint: auth metadata, server cards, icons."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..color import bold, dim, red
from ..diagnostics import print_findings
from ..sanitize import sanitize
from ..transport.http_sse import HttpSseTransport
from . import command

if TYPE_CHECKING:
    from ..repl import Repl


def _http_url(repl: Repl) -> str | None:
    url = getattr(repl.session.transport, "url", None)
    if not url:
        print(dim("This is an HTTP feature; the current transport is stdio."))
    return url


def auth_discover(repl: Repl) -> Any:
    from ..auth_diag import describe, discover

    url = _http_url(repl)
    if url is None:
        return None
    fetcher = repl.fetcher()
    disc = discover(url, repl.session.last_www_authenticate, repl.session.findings, fetcher,
                    protocol_version=repl.session.state.version)
    print(bold("OAuth discovery"))
    for line in describe(disc):
        print(f"  {line}")
    print_findings(repl.session.findings.take_unshown())
    return disc


def _oauth_client(repl: Repl, create: bool) -> Any:
    from ..oauth import OAuthClient, OAuthOptions

    transport = repl.session.transport
    auth = getattr(transport, "auth", None)
    if auth is None and create:
        url = _http_url(repl)
        if url is None:
            return None
        auth = OAuthClient(url, OAuthOptions(), repl.session.findings,
                           fetcher=repl.fetcher(),
                           protocol_version=repl.session.state.version)
        setattr(transport, "auth", auth)
    return auth


@command(
    "/auth",
    group="Auth",
    summary="OAuth: discovery, login, status, refresh, logout",
    usage=(
        "/auth discover   show the protected-resource and authorization-server metadata chain\n"
        "/auth login      log in now (authorization code + PKCE unless --auth-flow chose otherwise)\n"
        "/auth status     who we are logged in as, scopes, expiry\n"
        "/auth refresh    use the refresh token\n"
        "/auth logout     forget tokens (and the cached copy)"
    ),
    words=("discover", "login", "status", "refresh", "logout"),
)
def cmd_auth(repl: Repl, rest: str) -> None:
    from ..oauth import OAuthError

    sub = rest.split()[0] if rest.split() else "status"
    try:
        if sub == "discover":
            auth_discover(repl)
        elif sub == "login":
            auth = _oauth_client(repl, create=True)
            if auth is not None:
                tokens = auth.login(repl.session.last_www_authenticate)
                setattr(repl.session.transport, "authorization", tokens.header())
        elif sub in ("status", "refresh", "logout"):
            auth = _oauth_client(repl, create=False)
            if auth is None:
                print(dim("OAuth is not in use; /auth login starts it."))
                return
            if sub == "refresh":
                setattr(repl.session.transport, "authorization", auth.refresh().header())
            elif sub == "logout":
                auth.logout()
                setattr(repl.session.transport, "authorization", None)
                print(dim("Logged out."))
                return
            for line in auth.status_lines():
                print(f"  {line}")
        else:
            print(red(f"Unknown /auth subcommand {sanitize(sub)!r}"))
    except OAuthError as e:
        print(red(f"OAuth: {sanitize(str(e))}"))
    print_findings(repl.session.findings.take_unshown())


@command("/server-card", group="Diagnostics",
         summary="Fetch and check the Server Card and AI Catalog (SEP-2127), and compare with the live server",
         usage="/server-card [mcp-url]   default: the connected endpoint")
def cmd_server_card(repl: Repl, rest: str) -> None:
    from ..cards import Live, report

    url = rest.strip() or _http_url(repl)
    if not url:
        return
    live = None
    state, transport = repl.session.state, repl.session.transport
    # The live server is compared only when the card is about the endpoint we are connected to.
    if state.initialized and getattr(transport, "url", None) == url:
        kind = "sse" if isinstance(transport, HttpSseTransport) else "streamable-http"
        live = Live(state.server_info, state.version, list(state.supported), kind)
    rep = report(repl.session.findings, repl.fetcher(), url, live)
    repl.server_card = rep
    for line in rep.lines:
        print(line)
    print_findings(repl.session.findings.take_unshown())
