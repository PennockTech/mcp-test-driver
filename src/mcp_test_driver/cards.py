# Copyright 2026 Phil Pennock — see LICENSE file.

"""Server Cards and AI Catalogs: the Server Card extension (SEP-2127).

A Server Card is public metadata about a remote server, so it can be read
without logging in.  The report fetches `<mcp-url>/server-card` and
`/.well-known/ai-catalog.json`, checks them against the extension's
schema and discovery rules (vendored in docs/specs/ext-server-card/), and,
when the driver is connected, against what the live server says.  Cards
are fetched only when asked for (decision 0008), and to find the endpoint
of a URL with no path (decision 0022).

Card fields are advisory: when a card and the live server disagree, the
live server wins, and a disagreement is a finding for the maintainer.
Everything printed goes through sanitize() or safe_json(); findings go
to the caller's DiagnosticLog.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import urlsplit, urlunsplit

from . import icons, versions
from .color import bold, dim
from .diagnostics import DiagnosticLog, Level
from .fetch import Fetched, JsonFetcher, same_origin, well_formed
from .messages import as_obj
from .net import is_loopback
from .sanitize import safe_json, sanitize, sanitize_any

CARD_MEDIA_TYPE = "application/mcp-server-card+json"
CATALOG_MEDIA_TYPE = "application/ai-catalog+json"
CARD_SCHEMA_URI = "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json"
SCHEMA_REF = "ext-server-card schema.ts"
DISCOVERY_REF = "ext-server-card docs/discovery.md"
MAX_CATALOG_CARDS = 10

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


def _media_type(content_type: str) -> str:
    return content_type.split(";")[0].strip().lower()


def _list(value: Any) -> list[Any]:
    return cast("list[Any]", value) if isinstance(value, list) else []


def _shown(value: Any, limit: int = 80) -> str:
    text = sanitize_any(value)
    return text if len(text) <= limit else text[:limit] + "…"


# ── HTTP: media type, CORS, caching ────────────────────────────────────


def check_http(log: DiagnosticLog, got: Fetched, what: str, media_type: str, *, card: bool) -> None:
    ctype = _media_type(got.content_type)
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
class CatalogCard:
    identifier: str
    url: str | None
    data: Any


def check_catalog(log: DiagnosticLog, catalog: Any) -> list[CatalogCard]:
    """The catalog's Server Card entries, recording what is malformed."""
    ref = DISCOVERY_REF + "#server-card-entries"
    if not isinstance(catalog, dict):
        log.violation("ai-catalog-not-object", "AI catalog is not a JSON object", ref)
        return []
    entries = catalog.get("entries")
    if not isinstance(entries, list):
        log.violation("ai-catalog-entries", "AI catalog has no entries list", ref)
        return []
    out: list[CatalogCard] = []
    for i, raw in enumerate(entries):
        entry = as_obj(raw)
        if entry.get("type") != CARD_MEDIA_TYPE:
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
        out.append(CatalogCard(ident, url if has_url else None, entry.get("data")))
    return out


# ── the whole report ───────────────────────────────────────────────────


@dataclass
class CardReport:
    lines: list[str] = field(default_factory=list)
    card: dict[str, Any] | None = None  # the card that describes the endpoint
    card_url: str | None = None  # where it came from; None when inlined in a catalog
    referrer: str | None = None  # the document it came from: card_url, or the catalog's URL
    found: bool = False  # a card or a catalog was fetched


def _accept(media_type: str) -> str:
    return f"{media_type}, application/json;q=0.9"


def _fetch_card(log: DiagnosticLog, fetcher: JsonFetcher, url: str, rep: CardReport, label: str) -> Any:
    got = fetcher.get(url, {"Accept": _accept(CARD_MEDIA_TYPE)})
    rep.lines.append(f"{bold(label)}: {sanitize(url)} → {got.describe()}")
    if not got.ok:
        return None
    rep.found = True
    check_http(log, got, label, CARD_MEDIA_TYPE, card=True)
    line = check_revalidation(log, fetcher, got, _accept(CARD_MEDIA_TYPE))
    if line:
        rep.lines.append(line)
    rep.lines.append(safe_json(got.data))
    check_card(log, got.data, what=label, card_url=url)
    return got.data


def report(log: DiagnosticLog, fetcher: JsonFetcher, mcp_url: str, live: Live | None = None) -> CardReport:
    """Fetch and check the endpoint's card and its origin's AI Catalog."""
    rep = CardReport()
    card_url = card_url_for(mcp_url)
    data = _fetch_card(log, fetcher, card_url, rep, "server card")
    if isinstance(data, dict):
        rep.card, rep.card_url, rep.referrer = data, card_url, card_url

    catalog_url = catalog_url_for(mcp_url)
    got = fetcher.get(catalog_url, {"Accept": _accept(CATALOG_MEDIA_TYPE)})
    rep.lines.append(f"{bold('AI catalog')}: {sanitize(catalog_url)} → {got.describe()}")
    if got.ok:
        rep.found = True
        check_http(log, got, "AI catalog", CATALOG_MEDIA_TYPE, card=False)
        rep.lines.append(safe_json(got.data))
        fetched = 0
        for entry in check_catalog(log, got.data):
            label = f"catalog card {_shown(entry.identifier)!r}"
            if entry.url is None:
                rep.lines.append(f"{bold(label)}: inline")
                check_card(log, entry.data, what=label, card_url=None, referrer=catalog_url)
                data = entry.data
            elif entry.url == card_url:
                rep.lines.append(f"{bold(label)}: {sanitize(entry.url)} (the server card above)")
                continue
            elif not same_origin(entry.url, catalog_url):
                rep.lines.append(f"{bold(label)}: {sanitize(entry.url)} " + dim("(another origin; not fetched)"))
                continue
            elif fetched >= MAX_CATALOG_CARDS:
                rep.lines.append(f"{bold(label)}: {sanitize(entry.url)} " + dim("(not fetched: too many entries)"))
                continue
            else:
                fetched += 1
                data = _fetch_card(log, fetcher, entry.url, rep, label)
            if rep.card is None and isinstance(data, dict) and matching_remote(data, mcp_url) is not None:
                rep.card, rep.card_url, rep.referrer = data, entry.url, entry.url or catalog_url

    if rep.card is not None:
        rep.lines.append(bold("Connecting, according to the card:"))
        rep.lines += describe_remotes(log, rep.card, mcp_url)
        if live is not None:
            compare_live(log, rep.card, mcp_url, live)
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


def catalog_urls_for(url: str) -> list[str]:
    """Where to look for the origin's AI Catalogs, in order; a list so other locations can join it."""
    return [catalog_url_for(url)]


@dataclass(frozen=True)
class FoundCard:
    label: str  # how the user knows it: its name, else the catalog identifier
    source: str  # the URL it was read from (a catalog, for an inline card)
    card: dict[str, Any]
    inline: bool = False  # embedded in the catalog at source


@dataclass
class Discovery:
    url: str  # the URL to connect to: the typed one unless a card chose another
    lines: list[str] = field(default_factory=list)  # what was looked at and why, for the user
    candidates: list[tuple[str, str]] = field(default_factory=list)  # (url, card label) when ambiguous
    found: bool = False  # a card or catalog was read
    chosen: FoundCard | None = None  # the card that lists url, when one does
    own: FoundCard | None = None  # the card at `<typed url>/server-card`, which /server-card reports even unmatched

    def card_report(self) -> CardReport:
        """What was learnt, in the shape /server-card keeps, so /features and /icon need not fetch again."""
        rep = CardReport(found=self.found)
        # With nothing chosen, url is still the typed one, so its own card is the one /server-card would keep.
        fc = self.chosen or self.own
        if fc is not None:
            rep.card, rep.referrer = fc.card, fc.source
            rep.card_url = None if fc.inline else fc.source
        return rep

    @property
    def ambiguous(self) -> bool:
        return len(self.candidates) > 1


def _card_label(card: dict[str, Any], fallback: str) -> str:
    name = card.get("name")
    return _shown(name) if isinstance(name, str) and name else _shown(fallback)


def gather_cards(fetcher: JsonFetcher, url: str) -> tuple[list[FoundCard], list[str], bool]:
    """The cards for url's origin, without findings: `<url>/server-card`, then catalog entries on the same origin.

    Also returns whether any card or catalog was there at all."""
    cards: list[FoundCard] = []
    lines: list[str] = []
    card_url = card_url_for(url)
    got = fetcher.get(card_url, {"Accept": _accept(CARD_MEDIA_TYPE)})
    lines.append(f"  server card {sanitize(card_url)} → {got.describe()}")
    found = got.ok
    if got.ok and isinstance(got.data, dict):
        data = cast("dict[str, Any]", got.data)
        cards.append(FoundCard(_card_label(data, card_url), card_url, data))
    seen = {card_url}
    for catalog_url in catalog_urls_for(url):
        got = fetcher.get(catalog_url, {"Accept": _accept(CATALOG_MEDIA_TYPE)})
        lines.append(f"  AI catalog {sanitize(catalog_url)} → {got.describe()}")
        if not got.ok:
            continue
        found = True
        fetched = 0
        # Malformed entries are reported by --server-card; here they are just skipped.
        for entry in check_catalog(DiagnosticLog(), got.data):
            if entry.url is None:
                if isinstance(entry.data, dict):
                    data = cast("dict[str, Any]", entry.data)
                    cards.append(FoundCard(_card_label(data, entry.identifier), catalog_url, data, inline=True))
                continue
            if entry.url in seen:
                continue
            seen.add(entry.url)
            if not same_origin(entry.url, url):
                lines.append(f"  catalog card {sanitize(entry.url)} " + dim("(another origin; not fetched)"))
                continue
            if fetched >= MAX_CATALOG_CARDS:
                lines.append(f"  catalog card {sanitize(entry.url)} " + dim("(not fetched: too many entries)"))
                continue
            fetched += 1
            card = fetcher.get(entry.url, {"Accept": _accept(CARD_MEDIA_TYPE)})
            if card.ok and isinstance(card.data, dict):
                data = cast("dict[str, Any]", card.data)
                cards.append(FoundCard(_card_label(data, entry.identifier), entry.url, data))
            else:
                lines.append(f"  catalog card {sanitize(entry.url)} → {card.describe()}")
    return cards, lines, found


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
        disc.lines.append(f"  using {sanitize(disc.url)} ({fc.label}, from {sanitize(fc.source)})")
        return disc
    disc.candidates = list(distinct.values())
    return disc


def discover_endpoint(fetcher: JsonFetcher, url: str, *, transport: str = "streamable-http") -> Discovery:
    cards, lines, found = gather_cards(fetcher, url)
    disc = choose_endpoint(cards, url, transport=transport)
    disc.lines[:0] = lines
    disc.found = found
    if cards and cards[0].source == card_url_for(url):
        disc.own = cards[0]
    return disc
