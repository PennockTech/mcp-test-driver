# Copyright 2026 Phil Pennock — see LICENSE file.

"""Server Cards and AI Catalogs: the Server Card extension (SEP-2127).

A Server Card is public metadata about a remote server, so it can be read
without logging in.  The report fetches `<mcp-url>/server-card` and
`/.well-known/ai-catalog.json`, checks them against the extension's
schema and discovery rules (vendored in docs/specs/ext-server-card/), and,
when the driver is connected, against what the live server says.  Cards
are fetched only when asked for (decision 0008), and to find the endpoint
of a URL with no path (decision 0022).

Both also follow the ways to find a catalog that the draft ai-catalog
specification adds and MCP does not have.  All are looked at and
reported; route_order() says whose card is used, and what a draft route
turns up is only ever a note (decision 0023).

Card fields are advisory: when a card and the live server disagree, the
live server wins, and a disagreement is a finding for the maintainer.
Everything printed goes through sanitize() or safe_json(); findings go
to the caller's DiagnosticLog.
"""

from __future__ import annotations

import ipaddress
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import urlsplit, urlunsplit

from . import icons, links, versions
from .color import bold, dim
from .diagnostics import DiagnosticLog, Level
from .fetch import Fetched, JsonFetcher, base_type, same_origin, well_formed
from .messages import as_obj
from .net import is_loopback
from .sanitize import safe_json, sanitize, sanitize_any

CARD_MEDIA_TYPE = "application/mcp-server-card+json"
CATALOG_MEDIA_TYPE = "application/ai-catalog+json"
CARD_SCHEMA_URI = "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json"
SCHEMA_REF = "ext-server-card schema.ts"
DISCOVERY_REF = "ext-server-card docs/discovery.md"
MAX_CATALOG_CARDS = 10

# The ai-catalog specification (github.com/Agent-Card/ai-catalog) is a release
# candidate that MCP has not adopted.  What only it defines is called draft
# wherever the user sees it.
AI_CATALOG_SPEC = "ai-catalog v0.9"
AI_CATALOG_MAX_MAJOR = 1
CATALOG_REL = "ai-catalog"
MAX_CATALOG_DEPTH = 4  # levels of catalogs below the first; the depth the specification recommends
MAX_DRAFT_CATALOGS = 10

# The routes to a card.  A draft one is named for the user by its value.
MCP_ROUTE = ""  # `<url>/server-card`, and the well-known catalog's card entries
NESTED_ROUTE = "nested catalog"
HEADER_ROUTE = "Link header"
HTML_ROUTE = "HTML link element"


def route_order(prefer_ai_catalog: bool = False) -> tuple[str, ...]:
    """The routes in order of precedence: the card used is from the earliest one that names an endpoint.

    By default MCP's own locations, then nested catalogs, the Link header and
    the HTML link element.  Preferring ai-catalog gives that specification's
    order: Link header, HTML, the well-known catalog (with `/server-card`,
    which ai-catalog does not know), then what is nested in that catalog.
    """
    if prefer_ai_catalog:
        return (HEADER_ROUTE, HTML_ROUTE, MCP_ROUTE, NESTED_ROUTE)
    return (MCP_ROUTE, NESTED_ROUTE, HEADER_ROUTE, HTML_ROUTE)


def _route_name(route: str) -> str:
    return f"the draft {route}" if route else "MCP's own locations"

_NAME_RE = re.compile(r"[a-zA-Z0-9.-]+/[a-zA-Z0-9._-]+")
_REMOTE_URL_RE = re.compile(r"(https?://[^\s]+|\{[a-zA-Z_][a-zA-Z0-9_]*\}[^\s]*)")
_VERSION_RANGE_RE = re.compile(r"^\s*[\^~<>=]|[*]|(^|[.])[xX]($|[.])|\s-\s|\|\|")
_SEMVER_RE = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?")
_TEMPLATE_VAR_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
# _meta keys: an optional prefix of dot-separated labels ending in "/", then a name.
_LABEL = r"[A-Za-z](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
_META_NAME = r"(?:[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)?"
_META_KEY_RE = re.compile(rf"(?:{_LABEL}(?:\.{_LABEL})*/)?{_META_NAME}")
_PREFIXED_KEY_RE = re.compile(rf"{_LABEL}(?:\.{_LABEL})*/{_META_NAME}")


def card_url_for(mcp_url: str) -> str:
    return mcp_url.rstrip("/") + "/server-card"


def catalog_url_for(url: str) -> str:
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, "/.well-known/ai-catalog.json", "", ""))


def _list(value: Any) -> list[Any]:
    return cast("list[Any]", value) if isinstance(value, list) else []


def _shown(value: Any, limit: int = 80) -> str:
    text = sanitize_any(value)
    return text if len(text) <= limit else text[:limit] + "…"


# ── HTTP: media type, CORS, caching ────────────────────────────────────


def check_http(log: DiagnosticLog, got: Fetched, what: str, media_type: str, *, card: bool) -> None:
    ctype = base_type(got.content_type)
    if ctype != media_type:
        log.violation(f"{'server-card' if card else 'ai-catalog'}-content-type",
                      f"{what} is served as {sanitize(ctype) or 'no Content-Type'!r}, not {media_type}",
                      DISCOVERY_REF, level=Level.WARNING)
    if not card:
        return
    h = got.headers
    acao = h.get("access-control-allow-origin")
    if acao is None:
        log.violation("server-card-cors",
                      "server card response has no Access-Control-Allow-Origin, so browser-based clients "
                      "cannot read it (discovery.md requires CORS headers)", DISCOVERY_REF + "#cors-requirements")
    elif acao.strip() != "*":
        log.violation("server-card-cors",
                      f"server card Access-Control-Allow-Origin is {sanitize(acao)!r}, not '*'",
                      DISCOVERY_REF + "#cors-requirements", level=Level.WARNING)
    expose = {v.strip().lower() for v in h.get("access-control-expose-headers", "").split(",")}
    if "etag" in h and "etag" not in expose and "*" not in expose:
        log.violation("server-card-cors",
                      "server card sends ETag but Access-Control-Expose-Headers does not list it",
                      DISCOVERY_REF + "#cors-requirements", level=Level.WARNING)
    if "cache-control" not in h:
        log.violation("server-card-caching", "server card response has no Cache-Control",
                      DISCOVERY_REF + "#caching", level=Level.WARNING)
    if "etag" not in h:
        log.violation("server-card-caching", "server card response has no ETag", DISCOVERY_REF + "#caching",
                      level=Level.WARNING)


def check_revalidation(log: DiagnosticLog, fetcher: JsonFetcher, got: Fetched, accept: str) -> str | None:
    """Repeat the GET with If-None-Match; hosts SHOULD answer 304.  Returns a report line."""
    etag = got.headers.get("etag")
    if not etag:
        return None
    again = fetcher.get_bytes(got.url, {"Accept": accept, "If-None-Match": etag})
    if again.status == 304:
        return dim("  If-None-Match with its ETag → 304 Not Modified")
    log.violation("server-card-caching",
                  f"server card answered If-None-Match with its own ETag by {again.describe()}, not 304",
                  DISCOVERY_REF + "#caching", level=Level.WARNING)
    return None


# ── the card document ──────────────────────────────────────────────────


def _is_uri(value: Any) -> bool:
    if not isinstance(value, str) or not well_formed(value):
        return False
    p = urlsplit(value)
    return bool(p.scheme) and bool(p.netloc or p.path)


def _check_input(log: DiagnosticLog, what: str, inp: Any) -> None:
    if not isinstance(inp, dict):
        log.violation("server-card-input", f"{what} is not an object", SCHEMA_REF)
        return
    for key in ("isRequired", "isSecret"):
        if key in inp and not isinstance(inp[key], bool):
            log.violation("server-card-input", f"{what} {key} is not a boolean", SCHEMA_REF)
    for key in ("description", "default", "placeholder", "value"):
        if key in inp and not isinstance(inp[key], str):
            log.violation("server-card-input", f"{what} {key} is not a string", SCHEMA_REF)
    if "format" in inp and inp["format"] not in ("string", "number", "boolean", "filepath"):
        log.violation("server-card-input", f"{what} format {_shown(inp['format'])!r} is not one of "
                      "string, number, boolean, filepath", SCHEMA_REF)
    choices = inp.get("choices")
    if "choices" in inp and not (isinstance(choices, list) and all(isinstance(c, str) for c in choices)):
        log.violation("server-card-input", f"{what} choices is not a list of strings", SCHEMA_REF)
    # Cards are public: a secret may be described, never supplied.
    if inp.get("isSecret") is True:
        if isinstance(inp.get("default"), str) and inp["default"]:
            log.violation("server-card-secret", f"{what} is secret but has a default value; cards are public "
                          "and must not include credentials", DISCOVERY_REF + "#information-disclosure")
        value = inp.get("value")
        if isinstance(value, str) and value and not _TEMPLATE_VAR_RE.search(value):
            log.violation("server-card-secret", f"{what} is secret but has a fixed value; cards are public "
                          "and must not include credentials", DISCOVERY_REF + "#information-disclosure")


def _check_inputs_map(log: DiagnosticLog, what: str, value: Any) -> None:
    if not isinstance(value, dict):
        log.violation("server-card-input", f"{what} is not an object", SCHEMA_REF)
        return
    for name, inp in value.items():
        _check_input(log, f"{what} {_shown(name)!r}", inp)


def _private_host(host: str) -> bool:
    if is_loopback(host) or host.endswith((".local", ".internal", ".lan", ".home.arpa")) or "." not in host:
        return True
    try:
        addr = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return addr.is_private or addr.is_link_local or addr.is_loopback or addr.is_unspecified


def _check_remote(log: DiagnosticLog, what: str, remote: Any, card_url: str | None) -> None:
    if not isinstance(remote, dict):
        log.violation("server-card-remote", f"{what} is not an object", SCHEMA_REF)
        return
    if remote.get("type") not in ("streamable-http", "sse"):
        log.violation("server-card-remote", f"{what} type {_shown(remote.get('type'))!r} is not "
                      "'streamable-http' or 'sse'", SCHEMA_REF)
    url = remote.get("url")
    if not isinstance(url, str) or not _REMOTE_URL_RE.fullmatch(url):
        log.violation("server-card-remote", f"{what} url {_shown(url)!r} must start with http://, https:// or "
                      "a {variable}", SCHEMA_REF)
        url = None
    elif not _TEMPLATE_VAR_RE.search(url) and not well_formed(url):
        log.violation("server-card-remote", f"{what} url {_shown(url)!r} is malformed", SCHEMA_REF)
        url = None
    variables = remote.get("variables")
    if "variables" in remote:
        _check_inputs_map(log, f"{what} variables", variables)
    headers = remote.get("headers")
    if "headers" in remote:
        if not isinstance(headers, list):
            log.violation("server-card-remote", f"{what} headers is not a list", SCHEMA_REF)
        else:
            for i, hdr in enumerate(headers):
                hw = f"{what} headers[{i}]"
                _check_input(log, hw, hdr)
                fields = as_obj(hdr)
                if isinstance(hdr, dict) and not isinstance(fields.get("name"), str):
                    log.violation("server-card-input", f"{hw} has no name", SCHEMA_REF)
                if "variables" in fields:
                    _check_inputs_map(log, f"{hw} variables", fields["variables"])
    spv = remote.get("supportedProtocolVersions")
    if "supportedProtocolVersions" in remote:
        if not (isinstance(spv, list) and all(isinstance(v, str) for v in spv)):
            log.violation("server-card-remote", f"{what} supportedProtocolVersions is not a list of strings",
                          SCHEMA_REF)
        else:
            unknown = [v for v in spv if not versions.is_known(v)]
            if unknown:
                log.note("server-card-unknown-version",
                         f"{what} lists protocol versions this driver does not know: "
                         f"{', '.join(_shown(v) for v in unknown)}", SCHEMA_REF)
    ext = remote.get("extensionsInfo")
    if "extensionsInfo" in remote:
        if not isinstance(ext, dict):
            log.violation("server-card-extensions-info", f"{what} extensionsInfo is not an object", SCHEMA_REF)
        else:
            for key, val in ext.items():
                if not _PREFIXED_KEY_RE.fullmatch(key):
                    log.violation("server-card-extensions-info", f"{what} extensionsInfo key {_shown(key)!r} needs "
                                  "a prefix, like io.modelcontextprotocol/events", SCHEMA_REF)
                if not isinstance(val, dict):
                    log.violation("server-card-extensions-info",
                                  f"{what} extensionsInfo {_shown(key)!r} is not an object", SCHEMA_REF)
            if ext and card_url is not None and url and not _TEMPLATE_VAR_RE.search(url) \
                    and not same_origin(card_url, url):
                log.note("server-card-cross-origin",
                         f"{what} carries extensionsInfo but the card is not on the remote's origin; clients "
                         "must not rely on it for security decisions", DISCOVERY_REF + "#consistency-with-runtime-behavior")
            if ext and card_url is None:
                log.note("server-card-cross-origin",
                         f"{what} carries extensionsInfo in a card inlined in a catalog; clients must not rely "
                         "on it for security decisions", DISCOVERY_REF + "#consistency-with-runtime-behavior")
    if url is None:
        return
    declared = set(variables) if isinstance(variables, dict) else set()
    missing = sorted(set(_TEMPLATE_VAR_RE.findall(url)) - declared)
    if missing:
        log.violation("server-card-remote", f"{what} url uses {{{', '.join(missing)}}} but does not declare it in "
                      "variables", SCHEMA_REF, level=Level.WARNING)
    if not _TEMPLATE_VAR_RE.search(url):
        host = (urlsplit(url).hostname or "").lower()
        local_card = card_url is not None and is_loopback(urlsplit(card_url).hostname)
        if host and _private_host(host) and not local_card:
            log.violation("server-card-private-endpoint", f"{what} url {_shown(url)!r} names a private or local "
                          "host; public cards must not expose internal endpoints",
                          DISCOVERY_REF + "#information-disclosure", level=Level.WARNING)
        if url.startswith("http://") and not is_loopback(host):
            log.violation("server-card-remote", f"{what} url {_shown(url)!r} is plain http", DISCOVERY_REF,
                          level=Level.WARNING)


def check_card(log: DiagnosticLog, card: Any, *, what: str = "server card", card_url: str | None,
               referrer: str | None = None) -> None:
    """Check a card against the schema and the discovery rules.  card_url is None for an inline card;
    referrer is then the catalog it was inlined in, whose origin its icons must share."""
    if not isinstance(card, dict):
        log.violation("server-card-not-object", f"{what} is not a JSON object", SCHEMA_REF)
        return
    schema = card.get("$schema")
    if schema != CARD_SCHEMA_URI:
        log.violation("server-card-schema",
                      f"{what} $schema is {_shown(schema)!r}; it must be {CARD_SCHEMA_URI}"
                      if "$schema" in card else f"{what} has no $schema; it must be {CARD_SCHEMA_URI}", SCHEMA_REF)
    name = card.get("name")
    if not isinstance(name, str):
        log.violation("server-card-name", f"{what} has no name string", SCHEMA_REF)
    elif not (3 <= len(name) <= 200 and _NAME_RE.fullmatch(name)):
        log.violation("server-card-name", f"{what} name {_shown(name)!r} must be reverse-DNS with one slash, "
                      "like com.example/weather", SCHEMA_REF)
    version = card.get("version")
    if not isinstance(version, str):
        log.violation("server-card-version", f"{what} has no version string", SCHEMA_REF)
    elif len(version) > 255 or not version.strip():
        log.violation("server-card-version", f"{what} version must be 1 to 255 characters", SCHEMA_REF)
    elif _VERSION_RANGE_RE.search(version):
        log.violation("server-card-version", f"{what} version {_shown(version)!r} is a range; a card describes "
                      "one version", SCHEMA_REF)
    elif not _SEMVER_RE.fullmatch(version):
        # A git tag such as v1.2.3 is the commonest cause; semver.org says the version there is 1.2.3.
        fix = (f" (drop the leading {version[0]!r}: {_shown(version[1:])!r})"
               if version[0] in "vV" and _SEMVER_RE.fullmatch(version[1:]) else "")
        log.note("server-card-version", f"{what} version {_shown(version)!r} is not semantic versioning{fix}, "
                 "so it may not sort predictably", SCHEMA_REF)
    for key, required in (("description", True), ("title", False)):
        value = card.get(key)
        if key not in card:
            if required:
                log.violation(f"server-card-{key}", f"{what} has no {key}", SCHEMA_REF)
        elif not (isinstance(value, str) and 1 <= len(value) <= 100):
            log.violation(f"server-card-{key}", f"{what} {key} must be a string of 1 to 100 characters",
                          SCHEMA_REF)
    if "websiteUrl" in card and not _is_uri(card["websiteUrl"]):
        log.violation("server-card-website-url", f"{what} websiteUrl is not a URI", SCHEMA_REF)
    if "repository" in card:
        _check_repository(log, what, card["repository"])
    if "icons" in card:
        if not isinstance(card["icons"], list):
            log.violation("icon-not-list", f"{what} icons is not a list", SCHEMA_REF)
        icons.check_all(log, icons.refs_in(what, card["icons"], card_url or referrer, SCHEMA_REF))
    remotes = card.get("remotes")
    if "remotes" in card:
        if not isinstance(remotes, list):
            log.violation("server-card-remote", f"{what} remotes is not a list", SCHEMA_REF)
        else:
            for i, remote in enumerate(remotes):
                _check_remote(log, f"{what} remotes[{i}]", remote, card_url)
    if "_meta" in card:
        meta = card["_meta"]
        if not isinstance(meta, dict):
            log.violation("server-card-meta", f"{what} _meta is not an object", SCHEMA_REF)
        else:
            for key in meta:
                if not _META_KEY_RE.fullmatch(key):
                    log.violation("server-card-meta", f"{what} _meta key {_shown(key)!r} is not a valid _meta "
                                  "key", SCHEMA_REF, level=Level.WARNING)


def _check_repository(log: DiagnosticLog, what: str, repo: Any) -> None:
    if not isinstance(repo, dict):
        log.violation("server-card-repository", f"{what} repository is not an object", SCHEMA_REF)
        return
    if not _is_uri(repo.get("url")):
        log.violation("server-card-repository", f"{what} repository has no url", SCHEMA_REF)
    if not isinstance(repo.get("source"), str):
        log.violation("server-card-repository", f"{what} repository has no source", SCHEMA_REF)
    sub = repo.get("subfolder")
    if "subfolder" in repo and not (isinstance(sub, str) and sub and not sub.startswith("/")
                                    and "\\" not in sub and ".." not in sub.split("/")):
        log.violation("server-card-repository", f"{what} repository subfolder must be a clean relative path",
                      SCHEMA_REF)
    if "id" in repo and not isinstance(repo["id"], str):
        log.violation("server-card-repository", f"{what} repository id is not a string", SCHEMA_REF)


# ── the card against the endpoint and the live server ──────────────────


def _normal(url: str) -> str:
    p = urlsplit(url)
    scheme = p.scheme.lower()
    host = (p.hostname or "").lower()
    port = p.port
    netloc = host if port in (None, {"https": 443, "http": 80}.get(scheme)) else f"{host}:{port}"
    if ":" in host:
        netloc = f"[{host}]" if port in (None, {"https": 443, "http": 80}.get(scheme)) else f"[{host}]:{port}"
    return urlunsplit((scheme, netloc, p.path.rstrip("/"), p.query, ""))


def _template_matches(template: str, url: str) -> bool:
    target = _normal(url)
    if not _TEMPLATE_VAR_RE.search(template):
        return well_formed(template) and _normal(template) == target
    parts: list[str] = []
    pos = 0
    for m in _TEMPLATE_VAR_RE.finditer(template.rstrip("/")):
        parts.append(re.escape(template[pos:m.start()]))
        parts.append(".+?" if m.start() == 0 else "[^/?#]+")
        pos = m.end()
    parts.append(re.escape(template.rstrip("/")[pos:]))
    return re.fullmatch("".join(parts), target, re.IGNORECASE) is not None


def matching_remote(card: dict[str, Any], mcp_url: str) -> int | None:
    for i, remote in enumerate(_list(card.get("remotes"))):
        url = as_obj(remote).get("url")
        if isinstance(url, str) and _template_matches(url, mcp_url):
            return i
    return None


def describe_remotes(log: DiagnosticLog, card: dict[str, Any], mcp_url: str) -> list[str]:
    """Report lines: what a client needs to connect, and which remote is the endpoint under test."""
    lines: list[str] = []
    remotes = _list(card.get("remotes"))
    match = matching_remote(card, mcp_url)
    if remotes and match is None:
        log.violation("server-card-remote-missing", f"no remote in the server card matches {sanitize(mcp_url)}",
                      DISCOVERY_REF + "#consistency-with-runtime-behavior", level=Level.WARNING)
    for i, raw in enumerate(remotes):
        remote = as_obj(raw)
        if not remote:
            continue
        tag = "  ← this endpoint" if i == match else ""
        lines.append(f"  remote[{i}]: {_shown(remote.get('type'))} {_shown(remote.get('url'), 120)}{tag}")
        spv = remote.get("supportedProtocolVersions")
        if isinstance(spv, list):
            lines.append(f"    protocol versions: {', '.join(_shown(v) for v in spv) or '(none)'}")
        for raw_hdr in _list(remote.get("headers")):
            hdr = as_obj(raw_hdr)
            if isinstance(hdr.get("name"), str):
                lines.append("    header " + _input_line(_shown(hdr["name"]), hdr))
        for name, inp in as_obj(remote.get("variables")).items():
            if isinstance(inp, dict):
                lines.append("    variable " + _input_line(_shown(name), as_obj(inp)))
    return lines


def _input_line(name: str, inp: dict[str, Any]) -> str:
    flags = [f for f, on in (("required", inp.get("isRequired") is True), ("secret", inp.get("isSecret") is True))
             if on]
    desc = f": {_shown(inp['description'], 120)}" if isinstance(inp.get("description"), str) else ""
    return f"{name}{' (' + ', '.join(flags) + ')' if flags else ''}{desc}"


@dataclass(frozen=True)
class Live:
    """What the connected server says about itself."""

    server_info: dict[str, Any]
    version: str | None
    supported: list[str] = field(default_factory=list)  # from server/discover
    transport: str | None = None  # "streamable-http" or "sse"


def compare_live(log: DiagnosticLog, card: dict[str, Any], mcp_url: str, live: Live) -> None:
    """Cards are static; when they disagree with the live server, the server wins."""
    ref = DISCOVERY_REF + "#consistency-with-runtime-behavior"
    info = live.server_info
    for key in ("name", "version", "title", "description"):
        if key in card and key in info and card[key] != info[key]:
            hint = ("; set serverInfo.name to the card's reverse-DNS name so that clients can match them"
                    if key == "name" else "")
            log.violation("server-card-mismatch",
                          f"server card {key} {_shown(card[key])!r} differs from live serverInfo.{key} "
                          f"{_shown(info[key])!r}{hint}", ref, level=Level.WARNING)
    match = matching_remote(card, mcp_url)
    if match is None:
        return
    remote = as_obj(_list(card.get("remotes"))[match])
    if live.transport and remote.get("type") != live.transport:
        log.violation("server-card-remote-type",
                      f"server card says remotes[{match}] is {_shown(remote.get('type'))}, but this endpoint "
                      f"speaks {live.transport}", ref, level=Level.WARNING)
    spv = remote.get("supportedProtocolVersions")
    if not (isinstance(spv, list) and all(isinstance(v, str) for v in spv)):
        return
    if live.version and live.version not in spv:
        log.violation("server-card-versions",
                      f"server card remotes[{match}] does not list the negotiated version {live.version}", ref,
                      level=Level.WARNING)
    if live.supported and set(live.supported) != set(spv):
        log.violation("server-card-versions",
                      f"server card remotes[{match}] lists {', '.join(_shown(v) for v in spv)}, but "
                      f"server/discover reports {', '.join(_shown(v) for v in live.supported)}", ref,
                      level=Level.WARNING)


# ── the AI Catalog ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class CatalogEntry:
    identifier: str
    url: str | None
    data: Any


def check_catalog(log: DiagnosticLog, catalog: Any, entry_type: str = CARD_MEDIA_TYPE) -> list[CatalogEntry]:
    """The catalog's entries of one type, by default its Server Cards, recording what is malformed."""
    ref = DISCOVERY_REF + "#server-card-entries"
    if not isinstance(catalog, dict):
        log.violation("ai-catalog-not-object", "AI catalog is not a JSON object", ref)
        return []
    entries = catalog.get("entries")
    if not isinstance(entries, list):
        log.violation("ai-catalog-entries", "AI catalog has no entries list", ref)
        return []
    out: list[CatalogEntry] = []
    for i, raw in enumerate(entries):
        entry = as_obj(raw)
        if entry.get("type") != entry_type:
            continue
        ident = entry.get("identifier")
        what = f"AI catalog entries[{i}]"
        if not isinstance(ident, str) or not ident:
            log.violation("ai-catalog-entry", f"{what} has no identifier", ref)
            ident = f"entries[{i}]"
        elif not ident.startswith("urn:air:"):
            log.note("ai-catalog-entry", f"{what} identifier {_shown(ident)!r} is not domain-anchored "
                     "(urn:air:{publisher}:{namespace}:{name})", ref)
        has_url, has_data = "url" in entry, "data" in entry
        if has_url == has_data:
            log.violation("ai-catalog-entry", f"{what} must have exactly one of url and data", ref)
            continue
        url = entry.get("url")
        if has_url and not (isinstance(url, str) and well_formed(url)
                            and urlsplit(url).scheme in ("http", "https")):
            log.violation("ai-catalog-entry", f"{what} url {_shown(url)!r} is not an http(s) URL", ref)
            continue
        out.append(CatalogEntry(ident, url if has_url else None, entry.get("data")))
    return out


# ── looking everywhere for cards ───────────────────────────────────────
#
# Every place is looked at and reported, whatever the others gave; which
# card is then used is a separate question (decision 0023).


_ALREADY_READ = "already read"


@dataclass
class Look:
    """One place looked at for cards, or seen and left alone."""

    kind: str  # "server-card", "ai-catalog" or "page"
    label: str
    source: str  # the URL it was read from; for an embedded document, that of the catalog holding it
    draft: str = ""  # the draft ai-catalog route that led here; empty for MCP's own locations
    embedded: bool = False
    got: Fetched | None = None  # None when embedded or not fetched
    data: Any = None  # the document; for a page, the catalog URLs its links give, by route
    note: str = ""  # why it was not read, or cannot be used
    parent: Look | None = field(default=None, repr=False, compare=False)  # the catalog or page that led here

    @property
    def card(self) -> dict[str, Any] | None:
        if self.kind == "server-card" and isinstance(self.data, dict) and not self.note:
            return cast("dict[str, Any]", self.data)
        return None

    @property
    def found(self) -> bool:
        """Whether a card or catalog was there."""
        return self.kind != "page" and self.data is not None and not self.note

    def result(self) -> str:
        """What came of it, sanitized."""
        parts: list[str] = []
        if self.got is not None:
            page = self.kind == "page" and not self.got.error
            parts.append(f"HTTP {self.got.status}" if page else self.got.describe())
        elif self.embedded:
            parts.append("embedded")
        if self.kind == "page":
            for route, urls in as_obj(self.data).items():
                parts.append(f'{route} rel="{CATALOG_REL}": {", ".join(sanitize(u) for u in urls)}')
            if not self.data:
                parts.append(f'no link with rel="{CATALOG_REL}"')
        if self.note:
            parts.append(sanitize(self.note))
        return "; ".join(parts)

    def as_dict(self) -> dict[str, Any]:
        """For --json: one entry of "documents"."""
        return {"kind": self.kind, "url": self.source, "embedded": self.embedded, "draft_route": self.draft or None,
                "result": self.result(), "data": self.data}


@dataclass(frozen=True)
class _CatalogRef:
    """A catalog that only the draft ai-catalog specification leads to."""

    entry: CatalogEntry
    parent: Look  # where the reference was
    route: str
    depth: int = 0  # how many catalogs it is nested in


def _draft_catalog_problem(catalog: Any) -> str:
    """Why a document is not a catalog this driver can read (ai-catalog, Version Handling), or ""."""
    version = as_obj(catalog).get("specVersion")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,9}\.[0-9]{1,9}", version):
        return "not an AI Catalog: no valid specVersion"
    if int(version.split(".")[0]) > AI_CATALOG_MAX_MAJOR:
        return f"specVersion {version} is newer than this driver knows"
    return ""


class _Survey:
    """Looks in every place that may lead to a card for url, all on url's origin.

    The order here is only that of reading: `<url>/server-card`, the
    well-known catalog and the cards it lists; then by the draft ai-catalog
    routes, catalogs nested in the well-known one, and those that url's page,
    or the origin's front page, links to.  A document that several routes
    lead to is read, and reported, on the first; _cards_by_route() knows the
    others.  Which card is used is up to route_order().
    """

    def __init__(self, fetcher: JsonFetcher, url: str) -> None:
        self.fetcher = fetcher
        self.url = url
        self.looks: list[Look] = []
        self._seen: set[str] = set()
        self._cards = {False: 0, True: 0}  # fetched from catalogs, by whether a draft route led there

    def run(self) -> list[Look]:
        card_url = card_url_for(self.url)
        self._fetch(Look("server-card", "server card", card_url), CARD_MEDIA_TYPE)
        well_known = Look("ai-catalog", "AI catalog", catalog_url_for(self.url))
        self._fetch(well_known, CATALOG_MEDIA_TYPE)
        nested: list[_CatalogRef] = []
        if well_known.data is not None:
            self._read_cards(well_known)
            nested = self._nested(well_known, NESTED_ROUTE, 1)
        self._read_draft(nested)
        pages = [self.url]
        if urlsplit(self.url).path not in ("", "/"):
            pages.append(front_page_for(self.url))
        self._read_draft([ref for page in pages for ref in self._linked(page)])
        return self.looks

    def _fetch(self, look: Look, media_type: str) -> None:
        self.looks.append(look)
        self._seen.add(look.source)
        look.got = self.fetcher.get(look.source, {"Accept": _accept(media_type)})
        if look.got.ok:
            look.data = look.got.data

    def _may_fetch(self, look: Look) -> bool:
        """False, with the reason noted, for a URL that is not ours to fetch or was already read."""
        if look.source in self._seen:
            look.note = _ALREADY_READ
        elif not same_origin(look.source, self.url):
            look.note = "another origin; not fetched"
        else:
            return True
        self._seen.add(look.source)
        self.looks.append(look)
        return False

    def _read_cards(self, catalog: Look) -> None:
        # What is malformed is reported by report(); here it is just skipped.
        for entry in check_catalog(DiagnosticLog(), catalog.data):
            label = f"catalog card {_shown(entry.identifier)!r}"
            if entry.url is None:
                self.looks.append(Look("server-card", label, catalog.source, catalog.draft, embedded=True,
                                       data=entry.data, parent=catalog))
                continue
            look = Look("server-card", label, entry.url, catalog.draft, parent=catalog)
            if not self._may_fetch(look):
                continue
            if self._cards[bool(catalog.draft)] >= MAX_CATALOG_CARDS:
                look.note = "not fetched: too many entries"
                self.looks.append(look)
                continue
            self._cards[bool(catalog.draft)] += 1
            self._fetch(look, CARD_MEDIA_TYPE)

    # ── the draft ai-catalog routes ────────────────────────────────────

    @staticmethod
    def _nested(catalog: Look, route: str, depth: int) -> list[_CatalogRef]:
        return [_CatalogRef(e, catalog, route, depth)
                for e in check_catalog(DiagnosticLog(), catalog.data, CATALOG_MEDIA_TYPE)]

    def _linked(self, page: str) -> list[_CatalogRef]:
        """The catalogs a page links to, in its Link header or its HTML head."""
        got = self.fetcher.get_bytes(page, {"Accept": ", ".join(links.HTML_TYPES)}, body_types=links.HTML_TYPES)
        by_route = {HEADER_ROUTE: links.from_header(got.headers.get("link", ""), page, CATALOG_REL)}
        if got.status == 200:
            by_route[HTML_ROUTE] = links.from_html(got.body, page, CATALOG_REL)
        look = Look("page", "page", page, "page links", got=got,
                    data={route: urls for route, urls in by_route.items() if urls})
        self.looks.append(look)
        return [_CatalogRef(CatalogEntry(route, u, None), look, route) for route, urls in by_route.items()
                for u in urls]

    def _read_draft(self, refs: list[_CatalogRef]) -> None:
        """Read these catalogs and those nested in them, nearest first."""
        read = 0  # per call, so that much nesting in one place never hides what another has
        queue = deque(refs)
        while queue:
            ref = queue.popleft()
            url = ref.entry.url
            label = f"nested catalog {_shown(ref.entry.identifier)!r}" if ref.depth else "linked catalog"
            look = Look("ai-catalog", label, url or ref.parent.source, ref.route, embedded=url is None,
                        parent=ref.parent)
            if url is not None and not self._may_fetch(look):
                continue
            if read >= MAX_DRAFT_CATALOGS:
                look.note = f"this and {len(queue)} more not read: the limit is {MAX_DRAFT_CATALOGS}"
                self.looks.append(look)
                return
            read += 1
            if url is None:
                look.data = ref.entry.data
                self.looks.append(look)
            else:
                self._fetch(look, CATALOG_MEDIA_TYPE)
                if look.got is None or not look.got.ok:
                    continue
                # A link can point at anything, so the specification asks for a JSON media type there.
                ctype = base_type(look.got.content_type)
                if ref.depth == 0 and ctype != "application/json" and not ctype.endswith("+json"):
                    look.note = f"not an AI Catalog: served as {ctype or 'no Content-Type'}"
            look.note = look.note or _draft_catalog_problem(look.data)
            if look.note:
                continue
            self._read_cards(look)
            nested = self._nested(look, ref.route, ref.depth + 1)
            if nested and ref.depth >= MAX_CATALOG_DEPTH:
                self.looks.append(Look("ai-catalog", f"{len(nested)} catalog(s) nested in it", look.source, ref.route,
                                       note=f"not read: the limit is {MAX_CATALOG_DEPTH} levels deep"))
                continue
            queue.extend(nested)


def _cards_by_route(looks: list[Look]) -> dict[str, list[Look]]:
    """The cards each route leads to, including through a document that another route had already read."""
    read = {look.source: look for look in reversed(looks)
            if look.got is not None and look.kind != "page"}
    below: dict[int, list[Look]] = {}
    for look in looks:
        below.setdefault(id(look.parent), []).append(look)
    out: dict[str, list[Look]] = {}

    def follow(look: Look, route: str, seen: set[int]) -> None:
        if look.note == _ALREADY_READ and look.source in read:
            look = read[look.source]
        if id(look) in seen:
            return
        seen.add(id(look))
        if look.card is not None:
            out.setdefault(route, []).append(look)
        for child in below.get(id(look), []):
            # MCP does not follow nested catalogs.
            if route != MCP_ROUTE or not child.draft:
                follow(child, route, seen)

    seen_on: dict[str, set[int]] = {}
    for look in looks:
        root = look.parent is None or look.parent.kind == "page" or (look.draft and not look.parent.draft)
        if root and look.kind != "page":
            follow(look, look.draft, seen_on.setdefault(look.draft, set()))
    return out


def front_page_for(url: str) -> str:
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, "/", "", ""))


# ── the whole report ───────────────────────────────────────────────────


@dataclass
class CardReport:
    lines: list[str] = field(default_factory=list)
    card: dict[str, Any] | None = None  # the card that describes the endpoint
    card_url: str | None = None  # where it came from; None when inlined in a catalog
    referrer: str | None = None  # the document it came from: card_url, or the catalog's URL
    draft: str = ""  # the draft ai-catalog route that led to it; empty for MCP's own locations
    found: bool = False  # a card or a catalog was fetched
    looks: list[Look] = field(default_factory=list)  # every place looked at

    def use(self, look: Look, route: str) -> None:
        self.card, self.referrer, self.draft = look.card, look.source, route
        self.card_url = None if look.embedded else look.source


def _accept(media_type: str) -> str:
    return f"{media_type}, application/json;q=0.9"


def _lists(look: Look, url: str) -> bool:
    return look.card is not None and matching_remote(look.card, url) is not None


def _draft_heading() -> str:
    return f"Draft {AI_CATALOG_SPEC} routes, which are not part of MCP:"


def _add_draft_findings(log: DiagnosticLog, found: DiagnosticLog) -> None:
    """Keep what was seen on a draft route, as notes: MCP does not hold a server to it."""
    for f in found:
        log.note(f.code, f"draft {AI_CATALOG_SPEC} route: {f.message}", f.spec_ref)


def _report_look(log: DiagnosticLog, draft_log: DiagnosticLog, fetcher: JsonFetcher, look: Look) -> list[str]:
    """Report one place looked at, with the findings about the document there."""
    if look.draft:
        log = draft_log
    where = f"in {sanitize(look.source)}" if look.embedded else sanitize(look.source)
    lines = [f"{bold(look.label)}: {where} → {look.result()}"]
    if look.kind == "page" or look.data is None:
        return lines
    card = look.kind == "server-card"
    media_type = CARD_MEDIA_TYPE if card else CATALOG_MEDIA_TYPE
    if look.got is not None:
        check_http(log, look.got, look.label, media_type, card=card)
        again = check_revalidation(log, fetcher, look.got, _accept(media_type)) if card else None
        if again:
            lines.append(again)
        lines.append(safe_json(look.data))
    # An embedded document is already shown, as part of the one that holds it.
    if card:
        check_card(log, look.data, what=look.label, card_url=None if look.embedded else look.source,
                   referrer=look.source)
    elif not look.note:
        check_catalog(log, look.data)
        check_catalog(draft_log, look.data, CATALOG_MEDIA_TYPE)  # MCP says nothing about nested catalogs
    return lines


def report(log: DiagnosticLog, fetcher: JsonFetcher, mcp_url: str, live: Live | None = None, *,
           prefer_ai_catalog: bool = False) -> CardReport:
    """Fetch and check every card and catalog that can be found for the endpoint."""
    rep = CardReport(looks=_Survey(fetcher, mcp_url).run())
    rep.found = any(look.found for look in rep.looks)
    draft_log = DiagnosticLog()
    headed = False
    for look in rep.looks:
        if look.draft and not headed:
            rep.lines.append(bold(_draft_heading()))
            headed = True
        rep.lines += _report_look(log, draft_log, fetcher, look)

    # The endpoint's own card describes it even when no remote matches; others must list it.
    by_route = _cards_by_route(rep.looks)
    own = card_url_for(mcp_url)
    describing = {route: [look for look in looks if look.source == own or _lists(look, mcp_url)]
                  for route, looks in by_route.items()}
    for route in route_order(prefer_ai_catalog):
        if describing.get(route):
            rep.use(describing[route][0], route)
            break
    if rep.card is not None:
        # A card that MCP's own locations also give is held to MCP's rules, whatever led to it.
        used_log = log if any(look.card is rep.card for look in by_route.get(MCP_ROUTE, [])) else draft_log
        via = f" (found by a draft {AI_CATALOG_SPEC} route: {rep.draft})" if rep.draft else ""
        rep.lines.append(bold(f"Connecting, according to the card{via}:"))
        rep.lines += describe_remotes(used_log, rep.card, mcp_url)
        if live is not None:
            compare_live(used_log, rep.card, mcp_url, live)
        for route in by_route:
            if not describing[route]:
                log.note("ai-catalog-routes-differ",
                         f"{_route_name(route)} gave only cards that do not list {sanitize(mcp_url)}, "
                         f"unlike {_route_name(rep.draft)}", AI_CATALOG_SPEC)
    _add_draft_findings(log, draft_log)
    return rep


# ── finding the endpoint of a bare-host URL ────────────────────────────
#
# Not in any spec: a convenience for URLs typed without a path, governed by
# decision 0022.  Only a URL on the typed origin is ever chosen, and only
# when the cards leave one sensible answer.


def wants_discovery(url: str) -> bool:
    """Whether url names an origin only (no path beyond "/", no query), so its MCP path may be discovered."""
    p = urlsplit(url)
    return p.scheme in ("http", "https") and p.path in ("", "/") and not p.query


@dataclass(frozen=True)
class FoundCard:
    label: str  # how the user knows it: its name, else the catalog identifier
    source: str  # the URL it was read from (a catalog, for an inline card)
    card: dict[str, Any]
    draft: str = ""  # the draft ai-catalog route that led to it; empty for MCP's own locations
    look: Look | None = None


@dataclass
class Discovery:
    url: str  # the URL to connect to: the typed one unless a card chose another
    lines: list[str] = field(default_factory=list)  # what was looked at and why, for the user
    candidates: list[tuple[str, str]] = field(default_factory=list)  # (url, card label) when ambiguous
    found: bool = False  # a card or catalog was read
    chosen: FoundCard | None = None  # the card that lists url, when one does
    looks: list[Look] = field(default_factory=list)  # every place looked at

    def card_report(self) -> CardReport:
        """What was learnt, in the shape /server-card keeps, so /features and /icon need not fetch again."""
        rep = CardReport(found=self.found, looks=self.looks)
        if self.chosen is not None and self.chosen.look is not None:
            rep.use(self.chosen.look, self.chosen.draft)
        else:
            # With nothing chosen, url is still the typed one, so its own card is the one /server-card would keep.
            own = card_url_for(self.url)
            for look in self.looks:
                if look.source == own and look.card is not None:
                    rep.use(look, look.draft)
                    break
        return rep

    @property
    def ambiguous(self) -> bool:
        return len(self.candidates) > 1


def _card_label(card: dict[str, Any], fallback: str) -> str:
    name = card.get("name")
    return _shown(name) if isinstance(name, str) and name else fallback


def choose_endpoint(cards: list[FoundCard], url: str, *, transport: str = "streamable-http") -> Discovery:
    """Pick the endpoint for a bare-host url from its cards.

    The typed URL wins whenever a card lists it.  Otherwise the candidates are
    the remotes of the wanted transport on the typed origin with no
    {variables}; one URL, or one card's first, is chosen, and anything more
    is left for the user to pick.
    """
    disc = Discovery(url, found=bool(cards))
    for fc in cards:
        if matching_remote(fc.card, url) is not None:
            disc.lines.append(f"  {sanitize(url)} is listed by {fc.label}; connecting to it as given")
            disc.chosen = fc
            return disc
    by_card: list[tuple[FoundCard, list[str]]] = []
    for fc in cards:
        urls: list[str] = []
        for raw in _list(fc.card.get("remotes")):
            remote = as_obj(raw)
            r_url = remote.get("url")
            if not isinstance(r_url, str) or remote.get("type") != transport:
                continue
            if _TEMPLATE_VAR_RE.search(r_url):
                disc.lines.append(f"  {fc.label}: {sanitize(r_url)} " + dim("(has variables; not used)"))
            elif not r_url.startswith(("http://", "https://")) or not same_origin(r_url, url):
                disc.lines.append(f"  {fc.label}: {sanitize(r_url)} " + dim("(another origin; not used)"))
            else:
                urls.append(r_url)
        if urls:
            by_card.append((fc, urls))
    distinct: dict[str, tuple[str, str]] = {}
    for fc, urls in by_card:
        for u in urls:
            distinct.setdefault(_normal(u), (u, fc.label))
    if not distinct:
        return disc
    if len(distinct) == 1 or len(by_card) == 1:
        fc, urls = by_card[0]
        disc.url, disc.chosen = urls[0], fc
        via = f"; found by a draft {AI_CATALOG_SPEC} route: {fc.draft}" if fc.draft else ""
        disc.lines.append(f"  using {sanitize(disc.url)} ({fc.label}, from {sanitize(fc.source)}{via})")
        return disc
    disc.candidates = list(distinct.values())
    return disc


def discover_endpoint(fetcher: JsonFetcher, url: str, *, transport: str = "streamable-http",
                      prefer_ai_catalog: bool = False) -> Discovery:
    """Look everywhere for cards, then use the earliest route, by route_order(), that names an endpoint.

    A later route that names something else is reported and changes nothing.
    """
    looks = _Survey(fetcher, url).run()
    lines: list[str] = []
    headed = False
    for look in looks:
        if look.draft and not headed:
            lines.append(f"  {_draft_heading()}")
            headed = True
        where = f"in {sanitize(look.source)}" if look.embedded else sanitize(look.source)
        lines.append(f"  {look.label} {where} → {look.result()}")
    by_route = _cards_by_route(looks)
    disc: Discovery | None = None
    for route in route_order(prefer_ai_catalog):
        cards = [FoundCard(_card_label(look.card, look.label), look.source, look.card, route, look)
                 for look in by_route.get(route, []) if look.card is not None]
        got = choose_endpoint(cards, url, transport=transport)
        named = [got.url] if got.chosen else [u for u, _ in got.candidates]
        if disc is None:
            lines += got.lines
            if named:
                disc = got
        elif disc.chosen is not None and named and not any(matching_remote(fc.card, disc.url) is not None
                                                           for fc in cards):
            lines.append(f"  {_route_name(route)} gave {', '.join(sanitize(u) for u in named)} instead "
                         + dim(f"(not used: {_route_name(disc.chosen.draft)} has precedence)"))
    disc = disc or Discovery(url)
    disc.lines, disc.looks = lines, looks
    disc.found = any(look.found for look in looks)
    return disc
