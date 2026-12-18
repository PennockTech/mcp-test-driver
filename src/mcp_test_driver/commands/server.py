# Copyright 2026 Phil Pennock — see LICENSE file.

"""Builtins for the server's primitives: tools, resources, prompts, completion."""

from __future__ import annotations

import base64
import binascii
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..color import bold, dim, yellow
from ..features import resource_names
from ..helptext import annotation_tags, show_tool_help
from ..messages import as_obj
from ..parse import parse_args
from ..provenance import Provenance
from ..render import render_result
from ..sanitize import sanitize, sanitize_any
from . import FORCE, Arg, Args, Command, CommandError, Flag, Param, display_tool_name
from .saving import quiet_trace, save_to_file

if TYPE_CHECKING:
    from ..handlers import RootsHandler
    from ..repl import Repl


# ── tools ──────────────────────────────────────────────────────────────


class ToolList(Command, name="/list", alias="/l", group="Tools", summary="List available tools"):
    def run(self, repl: Repl, a: Args) -> None:
        tools = repl.cache.ensure(repl.session, "tools")
        if not tools:
            print(dim("No tools available."))
            return
        for t in tools:
            raw = t.get("name")
            if not isinstance(raw, str):
                continue
            name = display_tool_name(raw)
            title = t.get("title")
            desc = sanitize_any(t.get("description", "")).split("\n", 1)[0]
            line = f"  {bold(name)}"
            if title:
                line += f" ({sanitize_any(title)})"
            tags = annotation_tags(t)
            if tags:
                line += " " + yellow("[" + ", ".join(tags) + "]")
            print(f"{line}: {dim(desc)}")


class Describe(Command, name="/describe", alias="/d", group="Tools", summary="Show a tool's full definition"):
    params = (Param("tool", complete=Arg.TOOL),)

    def run(self, repl: Repl, a: Args) -> None:
        show_tool_help(repl.cache.completion, a.text("tool"))


# ── resources ──────────────────────────────────────────────────────────


def _print_resource_like(items: list[dict[str, Any]], uri_key: str) -> None:
    for r in items:
        uri = sanitize_any(r.get(uri_key, "?"))
        name = r.get("title") or r.get("name")
        mime = r.get("mimeType")
        line = f"  {bold(uri)}"
        if name:
            line += f"  {sanitize_any(name)}"
        if mime:
            line += f"  {dim('[' + sanitize_any(mime) + ']')}"
        if isinstance(r.get("size"), int):
            line += dim(f"  {r['size']} bytes")
        print(line)
        if r.get("description"):
            print(f"    {dim(sanitize_any(r['description']))}")


class Resource(Command, name="/resource", alias="/lr", hidden_alias=("/resources",), group="Resources",
               summary="List resources, or save one to a file"):
    default = "list"


class ResourceList(Command, parent=Resource, name="list", summary="list resources"):
    def run(self, repl: Repl, a: Args) -> None:
        items = repl.cache.ensure(repl.session, "resources")
        if not items:
            print(dim("No resources available."))
            return
        _print_resource_like(items, "uri")


class ResourceSave(Command, parent=Resource, name="save",
                   summary="write the resource's content to a new file: text as UTF-8, a blob decoded; a name "
                           "works when only one listed resource has it; -f replaces an existing file, never "
                           "writing through a symlink"):
    flags = (FORCE,)
    params = (Param("target", complete=Arg.RESOURCE_TARGET, shown="<uri|name>"), Param("file"))

    def run(self, repl: Repl, a: Args) -> None:
        _save_resource(repl, _resource_uri(repl, a.text("target")), a.path("file"), force=a.flag("force"))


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


def _save_resource(repl: Repl, uri: str, path: Path, *, force: bool) -> None:
    with quiet_trace():
        result = repl.session.call("resources/read", {"uri": uri})
    contents = [as_obj(c) for c in result.get("contents", []) if isinstance(c, dict)]
    if not contents:
        raise CommandError(f"No contents at {sanitize(uri)}")
    # A read may return several parts (a directory, say); the one named by the URI asked for is
    # the one wanted, and otherwise the first is as good a guess as any.
    content = next((c for c in contents if c.get("uri") == uri), contents[0])
    if isinstance(content.get("text"), str):
        data = content["text"].encode("utf-8", "replace")  # a lone surrogate cannot be UTF-8
        kind = "of UTF-8 text"
    elif isinstance(content.get("blob"), str):
        try:
            data = base64.b64decode(content["blob"], validate=True)
        except binascii.Error:
            raise CommandError(f"The blob at {sanitize(uri)} is not valid base64; nothing written.")
        kind = "decoded from the blob"
    else:
        raise CommandError(f"The content at {sanitize(uri)} has neither text nor blob; nothing written.")
    prov = Provenance(referrer_url=getattr(repl.session.transport, "url", None))
    save_to_file(path, data, prov, force=force)
    mime = content.get("mimeType")
    note = f" ({sanitize_any(mime)}, as the server says)" if mime else ""
    print(dim(f"Wrote {len(data)} bytes {kind}{note} to {path}.  It is server-supplied content."))
    if len(contents) > 1:
        print(dim(f"  The read returned {len(contents)} parts and only this one was saved; "
                  "/trace save -1 <file> keeps the whole response."))


class Templates(Command, name="/templates", alias="/lt", group="Resources", summary="List resource templates"):
    def run(self, repl: Repl, a: Args) -> None:
        items = repl.cache.ensure(repl.session, "templates")
        if not items:
            print(dim("No resource templates available."))
            return
        _print_resource_like(items, "uriTemplate")


class Read(Command, name="/read", alias="/r", group="Resources", summary="Read a resource by URI"):
    params = (Param("uri", complete=Arg.RESOURCE),)

    def run(self, repl: Repl, a: Args) -> None:
        repl.show(repl.session.read_resource(a.text("uri")))


class Subscribe(Command, name="/subscribe", alias="/sub", group="Resources", summary="Subscribe to resource updates"):
    params = (Param("uri", complete=Arg.RESOURCE),)

    def run(self, repl: Repl, a: Args) -> None:
        repl.session.subscribe_resource(a.text("uri"))
        print(dim(f"Subscribed to {sanitize(a.text('uri'))}."))


class Unsubscribe(Command, name="/unsubscribe", alias="/unsub", group="Resources",
                  summary="Unsubscribe from resource updates"):
    params = (Param("uri", complete=Arg.RESOURCE),)

    def run(self, repl: Repl, a: Args) -> None:
        repl.session.unsubscribe_resource(a.text("uri"))
        print(dim(f"Unsubscribed from {sanitize(a.text('uri'))}."))


# ── prompts ────────────────────────────────────────────────────────────


class Prompts(Command, name="/prompts", alias="/lp", group="Prompts", summary="List prompts"):
    def run(self, repl: Repl, a: Args) -> None:
        _print_prompts(repl)


def _print_prompts(repl: Repl) -> None:
    prompts = repl.cache.ensure(repl.session, "prompts")
    if not prompts:
        print(dim("No prompts available."))
        return
    for p in prompts:
        name = sanitize_any(p.get("name", "?"))
        title = p.get("title")
        desc = sanitize_any(p.get("description", ""))
        head = f"  {bold(name)}"
        if title:
            head += f" ({sanitize_any(title)})"
        print(f"{head}: {dim(desc)}")
        args = p.get("arguments", [])
        if isinstance(args, list):
            for arg in args:
                if not isinstance(arg, dict):
                    continue
                aname = sanitize_any(arg.get("name", "?"))
                adesc = sanitize_any(arg.get("description", ""))
                req = " (required)" if arg.get("required") else ""
                print(f"    {bold(aname + '=')}{req}  {dim(adesc)}")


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


class Prompt(Command, name="/prompt", alias="/p", group="Prompts", summary="Get a prompt (with optional arguments)"):
    params = (Param("name", complete=Arg.PROMPT), ARGUMENTS)

    def run(self, repl: Repl, a: Args) -> None:
        text = a.opt_text("arguments")
        arguments = parse_args(text) if text else {}
        repl.show(repl.session.get_prompt(a.text("name"), _string_args(arguments) or None))


# ── completion ─────────────────────────────────────────────────────────


class Complete(Command, name="/complete", alias="/c", group="Server",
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
    result = repl.session.complete(ref, arg_name, partial, ctx)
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


class Ping(Command, name="/ping", group="Server", summary="Ping the server"):
    def run(self, repl: Repl, a: Args) -> None:
        repl.session.ping()
        print(dim("Pong."))


LOG_LEVELS = ("debug", "info", "notice", "warning", "error", "critical", "alert", "emergency")


class LogLevel(Command, name="/loglevel", alias="/ll", group="Server", summary="Set the server log level"):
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
        repl.session.set_log_level(level)
        print(dim(f"Log level set to {sanitize(level)}."))


class Roots(Command, name="/roots", group="Server", summary="Show or change the roots capability"):
    own_usage = "show roots"

    def run(self, repl: Repl, a: Args) -> None:
        handler = repl.session.roots_handler
        if handler is None:
            print(dim("Roots: disabled"))
            print(dim("  Use /roots on [path] to enable, then /reconnect."))
            return
        print(bold("Roots: enabled"))
        print(f"  Base: {handler.base}")
        for r in handler.roots:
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
