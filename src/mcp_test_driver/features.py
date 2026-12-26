# Copyright 2026 Phil Pennock — see LICENSE file.

"""What a connected server offers: one line per facility, and the commands that explore it.

Built only from what is already known (the handshake, the cached lists,
the last /server-card), so asking never sends a request.  A facility is
"yes" when the server declared it or was seen using it; a mismatch
between the two is said, not resolved.  Nothing here gates a command
(decision 0001): "no" says where not to expect much, not what may be
sent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import icons
from .messages import as_obj
from .sanitize import sanitize_any
from .tasks import TASKS_EXTENSION

if TYPE_CHECKING:
    from .cards import CardReport
    from .protocol import McpSession

APPS_EXTENSION = "io.modelcontextprotocol/ui"
SKILLS_EXTENSION = "io.modelcontextprotocol/skills"
EVENTS_EXTENSION = "io.modelcontextprotocol/events"
APP_MIME = "text/html;profile=mcp-app"
_KNOWN_EXTENSIONS = {EVENTS_EXTENSION, APPS_EXTENSION, SKILLS_EXTENSION, TASKS_EXTENSION}


def app_uri(tool: dict[str, Any]) -> str | None:
    """The ui:// resource an MCP App tool renders, if it has one."""
    uri = as_obj(as_obj(tool.get("_meta")).get("ui")).get("resourceUri")
    return uri if isinstance(uri, str) else None


def resource_names(resources: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Each listed resource name with the URIs that carry it.

    The spec does not make names unique, so a name may stand for several
    resources; callers use it only when it stands for one."""
    names: dict[str, list[str]] = {}
    for r in resources:
        name, uri = r.get("name"), r.get("uri")
        if isinstance(name, str) and name and isinstance(uri, str):
            names.setdefault(name, []).append(uri)
    return names


@dataclass(frozen=True)
class Facility:
    name: str
    status: str  # "yes", "no", or "?" (not known without asking)
    detail: str  # our own words and counts; server text only through sanitize
    commands: str  # where to look


def _count(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _listed(name: str, declared: bool, items: list[Any] | None, counted: str, commands: str) -> Facility:
    if items is None:  # not fetched: the server did not declare it
        return Facility(name, "yes" if declared else "no", "", commands)
    detail = counted
    if items and not declared:
        detail += ", listed but not declared"
    return Facility(name, "yes" if declared or items else "no", detail, commands)


def facilities(session: McpSession, lists: dict[str, list[dict[str, Any]]],
               server_card: CardReport | None = None) -> list[Facility]:
    caps = session.server_capabilities
    exts = as_obj(caps.get("extensions"))
    tools = lists.get("tools")
    resources, templates = lists.get("resources"), lists.get("templates")
    out = [_listed("tools", "tools" in caps, tools, _count(len(tools or []), "tool"),
                   "/list, /describe, /task")]

    res = _listed("resources", "resources" in caps, resources, _count(len(resources or []), "resource"),
                  "/resource, /templates, /read")
    if templates:
        res = Facility(res.name, "yes", ", ".join(filter(None, [res.detail, _count(len(templates), "template")])),
                       res.commands)
    out.append(res)
    subscribe = as_obj(caps.get("resources")).get("subscribe") is True
    out.append(Facility("subscribe", "yes" if subscribe else "no", "", "/resource subscribe"))
    out.append(_listed("prompts", "prompts" in caps, lists.get("prompts"),
                       _count(len(lists.get("prompts") or []), "prompt"), "/prompts, /prompt"))
    out.append(Facility("completions", "yes" if "completions" in caps else "no", "", "/complete"))
    out.append(Facility("logging", "yes" if "logging" in caps else "no", "", "/loglevel"))

    how = [w for w, on in (("2025-11-25 capability", "tasks" in caps), ("extension", TASKS_EXTENSION in exts)) if on]
    out.append(Facility("tasks", "yes" if how else "no", " and ".join(how), "/task, /tasks"))

    app_tools = [t for t in tools or [] if isinstance(t, dict) and app_uri(t)]
    app_res = [r for r in resources or [] if isinstance(r, dict) and str(r.get("mimeType", "")).startswith(APP_MIME)]
    parts = [p for p, n in ((_count(len(app_tools), "tool"), app_tools),
                            (_count(len(app_res), "resource"), app_res)) if n]
    apps_declared = APPS_EXTENSION in exts
    if (app_tools or app_res) and not apps_declared:
        parts.append("not declared")
    out.append(Facility("apps", "yes" if apps_declared or parts else "no", ", ".join(parts), "/app"))
    out.append(Facility("skills", "yes" if SKILLS_EXTENSION in exts else "no", "", "/skills"))

    out.append(Facility("events", "yes" if EVENTS_EXTENSION in exts else "no", "", "/event"))

    found = icons.collect(session, lists)
    if server_card is not None and server_card.card is not None:
        found += icons.refs_in("server card", server_card.card.get("icons"), server_card.referrer)
    out.append(Facility("icons", "yes" if found else "no", _count(len(found), "icon") if found else "", "/icon"))

    if session.transport.url:
        if server_card is None:
            out.append(Facility("server card", "?", "not checked", "/server-card"))
        elif server_card.card is not None:
            out.append(Facility("server card", "yes", "", "/server-card"))
        else:
            out.append(Facility("server card", "no", "AI catalog only" if server_card.found else "",
                                "/server-card"))

    for ext_id in exts:
        if ext_id not in _KNOWN_EXTENSIONS:
            out.append(Facility("extension", "yes", sanitize_any(ext_id), "/extension"))
    return out


def summary(found: list[Facility]) -> str:
    """The facilities offered, for the start-up report's one line."""
    return ", ".join(dict.fromkeys(f.name for f in found if f.status == "yes"))
