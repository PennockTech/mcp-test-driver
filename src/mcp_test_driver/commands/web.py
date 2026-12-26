# Copyright 2026 Phil Pennock — see LICENSE file.

"""Builtins that fetch documents beside the MCP endpoint: auth metadata, server cards, icons."""

from __future__ import annotations

from abc import abstractmethod
from typing import TYPE_CHECKING, Any

from ..color import bold, dim
from ..render import human_size
from ..sanitize import sanitize, sanitize_any
from ..transport.http_sse import HttpSseTransport
from ..messages import JsonObject
from . import Args, Command, CommandError, ListCommand, Param, ViewCommand, whole_number
from .saving import Payload, SaveCommand

if TYPE_CHECKING:
    from ..icons import IconRef
    from ..repl import Repl


def _http_url(repl: Repl) -> str:
    url = repl.session.transport.url
    if not url:
        raise CommandError("This is an HTTP feature; the current transport is stdio.")
    return url


def auth_discover(repl: Repl) -> Any:
    from ..auth_diag import describe, discover

    url = _http_url(repl)
    fetcher = repl.fetcher()
    disc = discover(url, repl.session.last_www_authenticate, repl.session.findings, fetcher,
                    protocol_version=repl.session.state.version)
    print(bold("OAuth discovery"))
    for line in describe(disc):
        print(f"  {line}")
    return disc


def _oauth_client(repl: Repl, create: bool) -> Any:
    from ..oauth import OAuthClient, OAuthOptions

    transport = repl.session.transport
    auth = transport.auth
    if auth is None and create:
        url = _http_url(repl)
        auth = OAuthClient(url, OAuthOptions(), repl.session.findings,
                           fetcher=repl.fetcher(),
                           protocol_version=repl.session.state.version)
        setattr(transport, "auth", auth)
    return auth


class Auth(Command, name="/auth", group="session",
           also="login logout sign token password credential", summary="OAuth: discovery, login, status, refresh, logout"):
    default = "status"


class AuthCommand(Command):
    """An /auth subcommand: an OAuth refusal is a command error, shown after the findings that explain it."""

    def run(self, repl: Repl, a: Args) -> None:
        from ..oauth import OAuthError

        try:
            self.auth(repl)
        except OAuthError as e:
            raise CommandError(f"OAuth: {sanitize(str(e))}") from e
        finally:
            repl.flush_findings()

    @abstractmethod
    def auth(self, repl: Repl) -> None:
        raise NotImplementedError


class AuthDiscover(AuthCommand, parent=Auth, name="discover",
                   summary="show the protected-resource and authorization-server metadata chain"):
    def auth(self, repl: Repl) -> None:
        auth_discover(repl)


class AuthLogin(AuthCommand, parent=Auth, name="login",
                summary="log in now (authorization code + PKCE unless --auth-flow chose otherwise)"):
    def auth(self, repl: Repl) -> None:
        auth = _oauth_client(repl, create=True)
        tokens = auth.login(repl.session.last_www_authenticate)
        setattr(repl.session.transport, "authorization", tokens.header())


_NOT_IN_USE = "OAuth is not in use; /auth login starts it."


def _in_use(repl: Repl) -> Any:
    auth = _oauth_client(repl, create=False)
    if auth is None:
        print(dim(_NOT_IN_USE))
    return auth


def _print_status(status: JsonObject) -> None:
    from ..oauth import status_lines

    for line in status_lines(status):
        print(f"  {line}")


class AuthStatus(ViewCommand[JsonObject | None], parent=Auth, name="status",
                 summary="who we are logged in as, scopes, expiry"):
    empty = _NOT_IN_USE

    def provide(self, repl: Repl, a: Args) -> JsonObject | None:
        auth = _oauth_client(repl, create=False)
        return auth.status() if auth is not None else None

    def render(self, repl: Repl, data: JsonObject | None) -> None:
        if data is not None:
            _print_status(data)


class AuthRefresh(AuthCommand, parent=Auth, name="refresh", summary="use the refresh token"):
    def auth(self, repl: Repl) -> None:
        auth = _in_use(repl)
        if auth is not None:
            setattr(repl.session.transport, "authorization", auth.refresh().header())
            _print_status(auth.status())


class AuthLogout(AuthCommand, parent=Auth, name="logout", summary="forget tokens (and the cached copy)"):
    def auth(self, repl: Repl) -> None:
        auth = _in_use(repl)
        if auth is not None:
            auth.logout()
            setattr(repl.session.transport, "authorization", None)
            print(dim("Logged out."))


class ServerCard(Command, name="/server-card", group="server",
                 summary="Fetch and check the Server Card and AI Catalog (SEP-2127), and compare with the live "
                         "server"):
    params = (Param("mcp-url", optional=True),)
    own_usage = "default: the connected endpoint"

    def run(self, repl: Repl, a: Args) -> None:
        _server_card(repl, a.opt_text("mcp-url") or _http_url(repl))


def _server_card(repl: Repl, url: str) -> None:
    from ..cards import Live, report

    live = None
    state, transport = repl.session.state, repl.session.transport
    # The live server is compared only when the card is about the endpoint we are connected to.
    if state.initialized and transport.url == url:
        kind = "sse" if isinstance(transport, HttpSseTransport) else "streamable-http"
        live = Live(state.server_info, state.version, list(state.supported), kind)
    rep = report(repl.session.findings, repl.fetcher(), url, live, prefer_ai_catalog=repl.prefer_ai_catalog)
    repl.server_card = rep
    for line in rep.lines:
        print(line)


def _icon_refs(repl: Repl) -> list[IconRef]:
    from .. import icons
    from ..cards import SCHEMA_REF

    refs = icons.collect(repl.session, repl.cache.lists)
    rep = repl.server_card
    if rep is not None and rep.card is not None:
        refs += icons.refs_in("server card", rep.card.get("icons"), rep.referrer, SCHEMA_REF)
    return refs


def _icon_item(n: int, ref: IconRef) -> JsonObject:
    """An icon as /icon lists it: the declaration, and for a data: URI what its data is."""
    from .. import icons

    item: JsonObject = {"number": n, "label": ref.label, "icon": ref.icon, "src": ref.src or ""}
    if item["src"][:5].lower() == "data:":
        got = icons.parse_data_uri(item["src"])
        item["data"] = ({"error": got} if isinstance(got, str)
                        else {"size": len(got.data), "identified": _identified(got.data)})
    return item


def _identified(data: bytes) -> str:
    """What the data is, by its own octets: "png 16x16", or "not a recognised image"."""
    from .. import icons

    kind = icons.sniff(data) or (icons.SVG if icons.looks_like_svg(data) else None)
    if kind is None:
        return "not a recognised image"
    dims = icons.dimensions(data)
    return kind + (f" {dims[0]}x{dims[1]}" if dims else "")


class Icon(ListCommand, name="/icon", group="server", also="image picture logo",
           summary="List the server's icons, or save one to a file (icons are never displayed)"):
    own_usage = "list icons from serverInfo, tools, resources, prompts and the last /server-card"
    empty = "No icons declared.  A Server Card's icons are listed after /server-card."

    def provide(self, repl: Repl, a: Args) -> list[JsonObject]:
        return [_icon_item(n, ref) for n, ref in enumerate(_icon_refs(repl))]

    def lines(self, item: JsonObject) -> list[str]:
        icon = item["icon"] if isinstance(item["icon"], dict) else {}
        declared = " ".join(sanitize_any(icon[k]) for k in ("mimeType", "theme") if isinstance(icon.get(k), str))
        sizes = icon.get("sizes")
        if isinstance(sizes, list):
            declared += " " + ",".join(sanitize_any(s) for s in sizes)
        data, src = item.get("data"), item["src"]
        if data is None:
            where = sanitize(src[:100]) + ("…" if len(src) > 100 else "")
        elif "error" in data:
            where = f"data: ({sanitize(data['error'])})"
        else:
            where = f"data: {human_size(data['size'])}, {data['identified']}"
        return [f"  {item['number']:>2}  {bold(item['label'])}  {dim(declared.strip())}", f"      {where}"]


class IconSave(SaveCommand, parent=Icon, name="save",
               summary="write icon n to a new file; http(s) icons are fetched only from the origin that named them"):
    params = (Param("n", convert=whole_number), Param("file"))

    def fetch(self, repl: Repl, a: Args) -> Payload:
        from .. import icons
        from ..provenance import Provenance

        n, path = a.number("n"), a.path("file")
        refs = _icon_refs(repl)
        if not 0 <= n < len(refs):
            raise CommandError(f"No icon {n}; /icon lists {len(refs)}, numbered from 0.")
        ref = refs[n]
        got = icons.load(ref, repl.fetcher())
        if isinstance(got, str):
            raise CommandError(got)
        if got.origin_url is not None:
            icons.check_fetched(repl.session.findings, ref, got.data)
        prov = Provenance(referrer_url=ref.referrer, origin_url=got.origin_url, mime_type=got.kind,
                          web=got.origin_url is not None)
        warnings = []
        exts = icons.RASTER_EXTENSIONS.get(got.kind or "")
        if exts and path.suffix.lower() not in exts:
            warnings.append(f"The data is {got.kind}; {path.name} does not end in {' or '.join(exts)}.")
        if got.kind == icons.SVG:
            warnings.append("SVG can carry script: open it only with a viewer that does not run it.")
        return Payload(got.data, prov, f"icon {n} ({_identified(got.data)})", warnings=tuple(warnings))
