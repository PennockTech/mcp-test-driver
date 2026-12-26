# Copyright 2026 Phil Pennock — see LICENSE file.

"""The connection report printed at start-up and by /info: report() gathers it, render_report() prints it.

resume_line() is the one-line version, shown when a stopped driver is resumed."""

from __future__ import annotations

import time
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from . import versions
from .checks import check_session
from .features import Facility, facilities, summary
from .color import bold, dim, green, yellow
from .diagnostics import finding_line
from .messages import JsonObject, as_obj
from .render import human_duration
from .sanitize import safe_json, sanitize, sanitize_any

if TYPE_CHECKING:
    from .cards import CardReport
    from .protocol import McpSession
    from .repl import SessionCache

_INSTRUCTION_LINES = 8
# The order the report counts the server's lists in.
_LISTS = ("tools", "resources", "templates", "prompts")


def _all_server_capabilities() -> list[str]:
    seen: list[str] = []
    for spec in versions.SPECS.values():
        for c in sorted(spec.server_capabilities):
            if c not in seen:
                seen.append(c)
    return seen


def _subflags(value: Any) -> str:
    if isinstance(value, dict):
        flags = [f"{sanitize_any(k)}={sanitize_any(v) if not isinstance(v, dict) else '{…}'}" for k, v in value.items()]
        return ", ".join(flags)
    return safe_json(value, indent=None)


def capability_rows(caps: JsonObject, spec: versions.SpecVersion) -> list[JsonObject]:
    """Every capability the revision defines or the server declares, with what it declared.

    `note` says when a declared one is not in this revision, or in none we know."""
    rows: list[JsonObject] = []
    for key in _all_server_capabilities():
        intro = versions.introduced_capability("server", key) or ""
        in_spec = key in spec.server_capabilities
        if key in caps or in_spec:
            note = "" if in_spec else (f"from {intro}" if intro > spec.name else f"not in {spec.name}")
            rows.append({"name": key, "declared": key in caps, "known": True, "value": caps.get(key), "note": note})
    for key, value in caps.items():
        if versions.introduced_capability("server", key) is None:
            rows.append({"name": key, "declared": True, "known": False, "value": value, "note": "unknown"})
    return rows


def _capability_line(row: JsonObject) -> str:
    if not row["declared"]:
        return f"  {row['name']:<13} {dim('-'):<4} {dim('')}"
    parts = [_subflags(row["value"]), row["note"]]
    detail = "  ".join(p for p in (parts if row["known"] else reversed(parts)) if p)
    return f"  {sanitize_any(row['name']):<13} {green('yes'):<4} {dim(detail)}"


def report(session: McpSession, cache: SessionCache | None = None,
           server_card: CardReport | None = None) -> JsonObject:
    """What the connection report says, as JSON-shaped data with server text as it was sent.

    Checks the session first, so `findings`, which holds all of them, is up to date."""
    state = session.state
    if cache is not None:
        check_session(session, cache.lists)
    net, url = session.transport.net, session.transport.url
    return {
        "transport": {"target": session.transport.describe(),
                      "network": net.describe(url) if net is not None and url else [],
                      "session_id": session.transport.session_id},
        "protocol": {"era": state.era, "version": state.version, "offered": state.offered,
                     "supported": state.supported, "how_chosen": state.how_chosen},
        "server": {"info": state.server_info, "instructions": state.instructions},
        "capabilities": capability_rows(state.capabilities, session.spec),
        "extensions": as_obj(state.capabilities.get("extensions")),
        "client_capabilities": state.client_capabilities or session.client_capabilities(),
        "lists": {k: len(items) for k, items in cache.lists.items()} if cache is not None else None,
        "features": [asdict(f) for f in facilities(session, cache.lists, server_card)] if cache is not None else None,
        "findings": [f.as_dict() for f in session.findings],
    }


def print_report(session: McpSession, cache: SessionCache | None = None,
                 server_card: CardReport | None = None) -> None:
    """The start-up report: it lists only the findings not shown yet."""
    data = report(session, cache, server_card)
    data["findings"] = [f.as_dict() for f in session.findings.take_unshown()]
    render_report(data)


# Named in the resume line; the first word of any other Authorization value may be the secret.
_AUTH_SCHEMES = {"basic", "bearer", "digest", "negotiate"}


def _brief_auth(session: McpSession) -> str:
    """The credentials in use, by kind only.  A header that may or may not be one is named."""
    if session.transport.auth is not None:
        return session.transport.auth.brief()
    headers = session.transport.wire.extra_headers
    for name, value in headers.items():
        if name.lower() == "authorization":
            scheme = value.partition(" ")[0].lower()
            return scheme if scheme in _AUTH_SCHEMES else "Authorization header"
    return f"none (extra headers: {', '.join(headers)})" if headers else "none"


def resume_line(session: McpSession) -> str:
    """Which session this is, from what we knew before the stop: nothing is asked of the server."""
    state = session.state
    target = session.transport.brief()
    name = " ".join(str(state.server_info.get("name") or "").split())
    if session.transport.kind == "stdio" and name:  # the command alone is often just "python" or "npx"
        target = f"{name[:60]} ({target})"
    if state.connected_at is None:
        return dim(sanitize(f"Resuming, not connected to {target}"))
    parts = [f"Resuming MCP session to {target}"]
    if session.transport.kind != "stdio":
        parts.append(f"auth: {_brief_auth(session)}")
    parts += [f"protocol {state.version}", f"connected {human_duration(time.time() - state.connected_at)} ago"]
    return dim(sanitize(", ".join(parts)))


def render_report(data: JsonObject) -> None:
    _render_connection(data["transport"], data["protocol"])
    _render_server(data["server"])

    print(bold("Server capabilities"))
    for row in data["capabilities"]:
        print(_capability_line(row))
    if data["extensions"]:
        print(bold("Server extensions"))
        for ext_id, settings in data["extensions"].items():
            print(f"  {sanitize_any(ext_id)}  {dim(safe_json(settings, indent=None))}")
    client_caps = data["client_capabilities"]
    print(bold("Client capabilities sent"))
    print(f"  {dim(safe_json(client_caps, indent=None)) if client_caps else dim('(none)')}")

    if data["lists"]:
        print(bold("Lists"))
        print("  " + ", ".join(f"{data['lists'][k]} {k}" for k in _LISTS if k in data["lists"]))
    if data["features"] is not None:
        offered = summary([Facility(**f) for f in data["features"]])
        print(bold("Features"))
        print(f"  {offered or dim('(none found)')}  {dim('/features for details')}")

    print(bold("Findings"))
    for f in data["findings"]:
        print(finding_line(f))
    if not data["findings"]:
        print(dim("  none"))


def _render_connection(transport: JsonObject, protocol: JsonObject) -> None:
    print(bold("Connection"))
    print(f"  transport  {sanitize(transport['target'])}")
    for line in transport["network"]:
        print(f"  network    {sanitize(line)}")
    if transport["session_id"]:
        print(f"  session    Mcp-Session-Id {sanitize(transport['session_id'])}")
    era = "stateless requests" if protocol["era"] == "stateless" else "initialize handshake"
    version = protocol["version"] or "?"
    known = "" if versions.is_known(version) else yellow("  (unknown to this client)")
    print(f"  protocol   {bold(version)} via {era}{known}")
    if protocol["offered"] and protocol["offered"] != protocol["version"]:
        print(f"  offered    {protocol['offered']}")
    if protocol["supported"]:
        print(f"  server supports  {', '.join(sanitize_any(v) for v in protocol['supported'])}")
    for line in protocol["how_chosen"]:
        print(dim(f"    {sanitize(line)}"))


def _render_server(server: JsonObject) -> None:
    info = server["info"]
    print(bold("Server"))
    name = sanitize_any(info.get("name", "?"))
    ver = sanitize_any(info.get("version", "?"))
    title = info.get("title")
    print(f"  {name} {ver}" + (f"  ({sanitize_any(title)})" if title else ""))
    if info.get("description"):
        print(f"  {dim(sanitize_any(info['description']))}")
    if info.get("websiteUrl"):
        print(f"  {dim(sanitize_any(info['websiteUrl']))}")
    if isinstance(info.get("icons"), list) and info["icons"]:
        print(dim(f"  {len(info['icons'])} icon(s); /icon lists them"))
    if server["instructions"]:
        lines = sanitize(server["instructions"]).splitlines()
        print(bold("Instructions"))
        for line in lines[:_INSTRUCTION_LINES]:
            print(f"  {dim(line)}")
        if len(lines) > _INSTRUCTION_LINES:
            more = len(lines) - _INSTRUCTION_LINES
            print(dim(f"  … {more} more line{'' if more == 1 else 's'}; /info instructions shows them all"))
