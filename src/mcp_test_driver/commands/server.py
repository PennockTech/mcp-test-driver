# Copyright 2026 Phil Pennock — see LICENSE file.

"""Builtins for the server's primitives: tools, resources, prompts, completion."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from ..color import bold, dim, yellow
from ..features import resource_names
from ..helptext import annotation_tags, render_tool_help, tool_help
from ..messages import JsonObject, as_obj
from ..results import content_data
from ..parse import parse_args
from ..protocol import completion_params
from ..render import human_size, render_result
from ..sanitize import sanitize, sanitize_any
from ..subscriptions import ListenRequest, resource_subscriptions
from . import Arg, Args, Command, CommandError, Flag, ListCommand, Param, ViewCommand, display_tool_name
from .saving import Payload, SaveCommand, server_provenance

if TYPE_CHECKING:
    from ..handlers import RootsHandler
    from ..repl import Repl

# How long /resource subscribe waits for the server's acknowledgment before saying it has none.
_ACK_WAIT = 10.0

# ── tools ──────────────────────────────────────────────────────────────


class _CachedList(ListCommand):
    """One of the server's lists, fetched through the cache (on demand, with a note, if not advertised)."""

    kind: ClassVar[str] = ""

    def provide(self, repl: Repl, a: Args) -> list[JsonObject]:
        return repl.cache.ensure(repl.session, self.kind)


class ToolList(_CachedList, name="/list", alias="/l", group="calling", summary="List available tools"):
    kind = "tools"
    empty = "No tools available."

    def lines(self, item: JsonObject) -> list[str]:
        raw = item.get("name")
        if not isinstance(raw, str):
            return []
        line = f"  {bold(display_tool_name(raw))}"
        if item.get("title"):
            line += f" ({sanitize_any(item['title'])})"
        tags = annotation_tags(item)
        if tags:
            line += " " + yellow("[" + ", ".join(tags) + "]")
        first_line = sanitize_any(item.get("description", "")).split("\n", 1)[0]
        return [f"{line}: {dim(first_line)}"]


class Describe(ViewCommand[JsonObject], name="/describe", alias="/d", group="calling", also="schema argument help",
               summary="Show a tool's full definition"):
    params = (Param("tool", complete=Arg.TOOL),)

    def provide(self, repl: Repl, a: Args) -> JsonObject:
        name = a.text("tool")
        data = tool_help(repl.cache.completion, name)
        if data is None:
            raise CommandError(f"Unknown tool: {sanitize(name)}")
        return data

    def render(self, repl: Repl, data: JsonObject) -> None:
        render_tool_help(data)


# ── resources ──────────────────────────────────────────────────────────


def _resource_like_lines(r: JsonObject, uri_key: str) -> list[str]:
    name = r.get("title") or r.get("name")
    mime = r.get("mimeType")
    line = f"  {bold(sanitize_any(r.get(uri_key, '?')))}"
    if name:
        line += f"  {sanitize_any(name)}"
    if mime:
        line += f"  {dim('[' + sanitize_any(mime) + ']')}"
    if isinstance(r.get("size"), int):
        line += dim(f"  {human_size(r['size'])}")
    return [line] + ([f"    {dim(sanitize_any(r['description']))}"] if r.get("description") else [])


class Resource(Command, name="/resource", alias="/lr", hidden_alias=("/resources",), group="resources",
               also="watch change update notification",
               summary="List resources, save one to a file, or subscribe to its changes"):
    default = "list"


class ResourceList(_CachedList, parent=Resource, name="list", summary="list resources"):
    kind = "resources"
    empty = "No resources available."

    def lines(self, item: JsonObject) -> list[str]:
        return _resource_like_lines(item, "uri")


class ResourceSave(SaveCommand, parent=Resource, name="save",
                   summary="write the resource's content to a new file: text as UTF-8, a blob decoded; a name "
                           "works when only one listed resource has it"):
    params = (Param("target", complete=Arg.RESOURCE_TARGET, shown="<uri|name>"), Param("file"))

    def fetch(self, repl: Repl, a: Args) -> Payload:
        uri = _resource_uri(repl, a.text("target"))
        result = repl.session.call("resources/read", {"uri": uri})
        contents = [as_obj(c) for c in result.get("contents", []) if isinstance(c, dict)]
        if not contents:
            raise CommandError(f"No contents at {sanitize(uri)}")
        # A read may return several parts (a directory, say); the one named by the URI asked for is
        # the one wanted, and otherwise the first is as good a guess as any.
        content = next((c for c in contents if c.get("uri") == uri), contents[0])
        data, why = content_data(content)
        if data is None:
            raise CommandError(f"The content at {sanitize(uri)} cannot be saved ({why}); nothing written.")
        kind = "the UTF-8 text" if isinstance(content.get("text"), str) else "the decoded blob"
        mime = content.get("mimeType")
        note = f" ({sanitize_any(mime)}, as the server says)" if mime else ""
        more = ((f"The read returned {len(contents)} parts and only this one was saved; "
                 "/trace save -1 <file> keeps the whole response."),) if len(contents) > 1 else ()
        return Payload(data, server_provenance(repl), f"{kind} of {sanitize(uri)}{note}", notes=more)


class ResourceSubscribe(Command, parent=Resource, name="subscribe", hidden_top_alias=("/subscribe", "/sub"),
                        summary="be told when the resource changes, until you unsubscribe"):
    params = (Param("uri", complete=Arg.RESOURCE),)
    notes = ("Before 2026-07-28 this sends resources/subscribe.  From 2026-07-28 it opens a "
             "subscriptions/listen request for the URI and keeps it open.")

    def run(self, repl: Repl, a: Args) -> None:
        uri = a.text("uri")
        session = repl.session
        if session.state.era != "stateless":
            repl.call("resources/subscribe", {"uri": uri})
            print(dim(f"Subscribed to {sanitize(uri)}."))
            return
        r = ListenRequest(session, {"resourceSubscriptions": [uri]}, uri=uri)
        session.open_request(r, wait=_ACK_WAIT)
        if r.ended is not None:
            if r.response is not None:
                repl.remember(r.response)
            raise r.error or CommandError(f"Not subscribed to {sanitize(uri)}: {sanitize(r.ended)}.")
        if r.declined() and r.confirmed:
            session.stop_request(r, "nothing to wait for")
            raise CommandError(f"The server declined to send updates of {sanitize(uri)}.")
        r.note_if_unconfirmed()
        r.announce = True
        print(dim(f"Subscribed to {sanitize(uri)}.  Updates show before the next prompt; /listen shows them live."))


class ResourceUnsubscribe(Command, parent=Resource, name="unsubscribe", hidden_top_alias=("/unsubscribe", "/unsub"),
                          summary="stop being told"):
    params = (Param("uri", complete=Arg.RESOURCE),)

    def run(self, repl: Repl, a: Args) -> None:
        uri = a.text("uri")
        session = repl.session
        if session.state.era != "stateless":
            repl.call("resources/unsubscribe", {"uri": uri})
        else:
            open_now = resource_subscriptions(session)
            mine = [r for r in open_now if r.uri == uri]
            if not mine:
                others = ", ".join(dict.fromkeys(sanitize(r.uri or "") for r in open_now))
                raise CommandError(f"Not subscribed to {sanitize(uri)}.  Subscribed to: {others or 'nothing'}.")
            for r in mine:
                session.stop_request(r, "unsubscribed")
        print(dim(f"Unsubscribed from {sanitize(uri)}."))


def _resource_uri(repl: Repl, target: str) -> str:
    """The URI a save target means: a listed URI wins, then a name only one resource has.

    Anything else is sent as typed, since a server may serve URIs it does not
    list (from a template, say).  An ambiguous name is refused."""
    resources = repl.cache.ensure(repl.session, "resources")
    if any(r.get("uri") == target for r in resources):
        return target
    uris = resource_names(resources).get(target, [])
    if len(uris) > 1:
        raise CommandError("\n  ".join([f"{len(uris)} resources are named {sanitize(target)!r}; "
                                          "give the URI of the one to save:", *map(sanitize, uris)]))
    return uris[0] if uris else target


class Templates(_CachedList, name="/templates", alias="/lt", group="resources", summary="List resource templates"):
    kind = "templates"
    empty = "No resource templates available."

    def lines(self, item: JsonObject) -> list[str]:
        return _resource_like_lines(item, "uriTemplate")


class Read(Command, name="/read", alias="/r", group="resources", summary="Read a resource by URI"):
    params = (Param("uri", complete=Arg.RESOURCE),)

    def run(self, repl: Repl, a: Args) -> None:
        repl.show(repl.session.read_resource(a.text("uri")))


# ── prompts ────────────────────────────────────────────────────────────


class Prompts(_CachedList, name="/prompts", alias="/lp", group="prompts", summary="List prompts"):
    kind = "prompts"
    empty = "No prompts available."

    def lines(self, item: JsonObject) -> list[str]:
        head = f"  {bold(sanitize_any(item.get('name', '?')))}"
        if item.get("title"):
            head += f" ({sanitize_any(item['title'])})"
        out = [f"{head}: {dim(sanitize_any(item.get('description', '')))}"]
        args = item.get("arguments", [])
        for arg in args if isinstance(args, list) else []:
            if isinstance(arg, dict):
                req = " (required)" if arg.get("required") else ""
                out.append(f"    {bold(sanitize_any(arg.get('name', '?')) + '=')}{req}  "
                           f"{dim(sanitize_any(arg.get('description', '')))}")
        return out


def _string_args(args: dict[str, Any]) -> dict[str, str]:
    """Prompt arguments are strings in every revision; convert parsed values."""
    out = {}
    for k, v in args.items():
        if isinstance(v, str):
            out[k] = v
        elif isinstance(v, bool):
            out[k] = "true" if v else "false"
        elif isinstance(v, (int, float)):
            out[k] = str(v)
        else:
            out[k] = json.dumps(v, ensure_ascii=False)
    return out


ARGUMENTS = Param("arguments", rest=True, optional=True, shown="[key=val ...]")


class Prompt(Command, name="/prompt", alias="/p", group="prompts", summary="Get a prompt (with optional arguments)"):
    params = (Param("name", complete=Arg.PROMPT), ARGUMENTS)

    def run(self, repl: Repl, a: Args) -> None:
        text = a.opt_text("arguments")
        arguments = parse_args(text) if text else {}
        repl.show(repl.session.get_prompt(a.text("name"), _string_args(arguments) or None))


# ── completion ─────────────────────────────────────────────────────────


class Complete(Command, name="/complete", alias="/c", group="prompts",
               summary="Ask the server to complete a prompt or resource-template argument"):
    notes = "Extra key=val pairs are sent as context.arguments (2025-06-18+)."


def _argspec(word: str) -> str:
    if "=" not in word:
        raise ValueError(f"Expected <arg>=<partial>, not {sanitize(word)!r}")
    return word


_ARGSPEC = Param("argspec", convert=_argspec, shown="<arg>=<partial>")
_CONTEXT = Param("context", rest=True, optional=True, shown="[ctx_key=val ...]")


class CompletePrompt(Command, parent=Complete, name="prompt", summary="complete an argument of a prompt"):
    params = (Param("name", complete=Arg.PROMPT), _ARGSPEC, _CONTEXT)

    def run(self, repl: Repl, a: Args) -> None:
        _complete(repl, {"type": "ref/prompt", "name": a.text("name")}, a)


class CompleteResource(Command, parent=Complete, name="resource",
                       summary="complete a variable of a resource template"):
    params = (Param("uri-template"), _ARGSPEC, _CONTEXT)

    def run(self, repl: Repl, a: Args) -> None:
        _complete(repl, {"type": "ref/resource", "uri": a.text("uri-template")}, a)


def _complete(repl: Repl, ref: dict[str, str], a: Args) -> None:
    arg_name, _, partial = a.text("argspec").partition("=")
    text = a.opt_text("context")
    ctx = _string_args(parse_args(text)) if text else None
    result = repl.call("completion/complete", completion_params(ref, arg_name, partial, ctx))
    completion = result.get("completion")
    if not isinstance(completion, dict):
        render_result(result)
        return
    values = completion.get("values")
    for v in values if isinstance(values, list) else []:
        print(f"  {sanitize_any(v)}")
    extra = []
    if "total" in completion:
        extra.append(f"total={sanitize_any(completion['total'])}")
    if completion.get("hasMore"):
        extra.append("more available")
    if extra:
        print(dim("  (" + ", ".join(extra) + ")"))
    if isinstance(values, list) and len(values) > 100:
        repl.session.findings.violation(
            "completion-too-many",
            f"completion/complete returned {len(values)} values; the spec caps it at 100",
            "server/utilities/completion",
        )


# ── utilities ──────────────────────────────────────────────────────────


class Ping(Command, name="/ping", group="server", summary="Ping the server"):
    def run(self, repl: Repl, a: Args) -> None:
        repl.call("ping")
        print(dim("Pong."))


LOG_LEVELS = ("debug", "info", "notice", "warning", "error", "critical", "alert", "emergency")


class LogLevel(Command, name="/loglevel", alias="/ll", group="server",
               also="logging verbose", summary="Set the server log level"):
    flags = (Flag("--rpc", "rpc"),)
    params = (Param("level", optional=True, complete=Arg.LEVEL),)
    own_usage = "bare, show the per-request level and the levels; else set the level"
    notes = ("Handshake era: sends logging/setLevel.  2026-07-28+: sets the per-request\n"
             "_meta log level instead, unless --rpc forces logging/setLevel.\n"
             "/loglevel off clears the per-request level.")

    def run(self, repl: Repl, a: Args) -> None:
        level = a.opt_text("level")
        if level is None:
            current = repl.session.log_level or "(none)"
            print(dim(f"Per-request log level: {current}.  Levels: {', '.join(LOG_LEVELS)}."))
            return
        if level not in LOG_LEVELS and level != "off":
            print(yellow(f"Note: {sanitize(level)!r} is not an RFC 5424 level; sending anyway."))
        if repl.session.state.era == "stateless" and not a.flag("rpc"):
            repl.session.log_level = None if level == "off" else level
            print(dim(f"Per-request log level: {repl.session.log_level or 'off'}."))
            return
        repl.call("logging/setLevel", {"level": level})
        print(dim(f"Log level set to {sanitize(level)}."))


class Roots(ViewCommand[JsonObject], name="/roots", group="client", summary="Show or change the roots capability"):
    own_usage = "show roots"

    def provide(self, repl: Repl, a: Args) -> JsonObject:
        handler = repl.session.roots_handler
        if handler is None:
            return {"enabled": False}
        return {"enabled": True, "base": str(handler.base), "roots": list(handler.roots)}

    def render(self, repl: Repl, data: JsonObject) -> None:
        if not data["enabled"]:
            print(dim("Roots: disabled"))
            print(dim("  Use /roots on [path] to enable, then /reconnect."))
            return
        print(bold("Roots: enabled"))
        print(f"  Base: {data['base']}")
        for r in data["roots"]:
            print(f"  {dim(r['uri'])}  {r.get('name', '')}")


class RootsOn(Command, parent=Roots, name="on", summary="advertise path (default cwd); takes effect on /reconnect"):
    params = (Param("path", rest=True, optional=True),)

    def run(self, repl: Repl, a: Args) -> None:
        session = repl.session
        path = a.opt_text("path")
        try:
            session.enable_roots(Path(path) if path else Path.cwd())
        except (OSError, ValueError) as e:
            raise CommandError(f"Cannot set roots: {e}") from e
        print(dim(f"Roots enabled for {session.roots_handler.base if session.roots_handler else '?'}."))
        print(dim("Run /reconnect for the server to see this."))


class RootsOff(Command, parent=Roots, name="off", summary="stop advertising roots; takes effect on /reconnect"):
    def run(self, repl: Repl, a: Args) -> None:
        repl.session.disable_roots()
        print(dim("Roots disabled.  Run /reconnect for the server to see this."))


class RootsAdd(Command, parent=Roots, name="add", summary="add a root under the base path, then notify the server"):
    params = (Param("path", rest=True),)

    def run(self, repl: Repl, a: Args) -> None:
        handler = _roots_handler(repl)
        try:
            handler.add_root(Path(a.text("path")))
        except (OSError, ValueError) as e:
            raise CommandError(f"Cannot add root: {e}") from e
        _roots_changed(repl)


class RootsRemove(Command, parent=Roots, name="remove", summary="remove a root, then notify the server"):
    params = (Param("uri", rest=True),)

    def run(self, repl: Repl, a: Args) -> None:
        uri = a.text("uri")
        if not _roots_handler(repl).remove_root(uri):
            raise CommandError(f"No root {sanitize(uri)}")
        _roots_changed(repl)


def _roots_handler(repl: Repl) -> RootsHandler:
    handler = repl.session.roots_handler
    if handler is None:
        raise CommandError("Roots are not enabled; use /roots on first.")
    return handler


def _roots_changed(repl: Repl) -> None:
    if repl.session.roots_list_changed():
        print(dim("Sent notifications/roots/list_changed."))
    else:
        print(dim("Roots updated; the server learns of it on its next roots/list."))
