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
from . import Arg, CommandError, UsageError, command, display_tool_name
from .saving import quiet_trace, save_args, save_to_file

if TYPE_CHECKING:
    from ..repl import Repl


# ── tools ──────────────────────────────────────────────────────────────


@command("/list", alias="/l", group="Tools", summary="List available tools")
def cmd_list(repl: Repl, rest: str) -> None:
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


@command("/describe", alias="/d", group="Tools", arg=Arg.TOOL,
         summary="Show a tool's full definition", usage="/describe <tool>")
def cmd_describe(repl: Repl, rest: str) -> None:
    name = rest.strip()
    if not name:
        raise UsageError
    show_tool_help(repl.cache.completion, name)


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


@command(
    "/resource",
    alias="/lr",
    hidden_alias=("/resources",),
    group="Resources",
    arg=Arg.NONE,
    summary="List resources, or save one to a file",
    usage="/resource [list]        list resources\n"
          "/resource save [-f] <uri|name> <file>   write the resource's content to a new file;\n"
          "                         a name works when only one listed resource has it:\n"
          "                         text as UTF-8, a blob decoded to its bytes;\n"
          "                         -f replaces an existing file, never writing through a symlink",
    words=("list", "save"),
    word_args={"save": Arg.RESOURCE_TARGET},
)
def cmd_resource(repl: Repl, rest: str) -> None:
    words = rest.split()
    if not words or words == ["list"]:
        _list_resources(repl)
        return
    force, args = save_args(words[1:])
    if words[0] != "save" or len(args) != 2:
        raise UsageError
    _save_resource(repl, _resource_uri(repl, args[0]), Path(args[1]), force=force)


def _list_resources(repl: Repl) -> None:
    items = repl.cache.ensure(repl.session, "resources")
    if not items:
        print(dim("No resources available."))
        return
    _print_resource_like(items, "uri")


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


@command("/templates", alias="/lt", group="Resources", summary="List resource templates")
def cmd_templates(repl: Repl, rest: str) -> None:
    items = repl.cache.ensure(repl.session, "templates")
    if not items:
        print(dim("No resource templates available."))
        return
    _print_resource_like(items, "uriTemplate")


@command("/read", alias="/r", group="Resources", arg=Arg.RESOURCE,
         summary="Read a resource by URI", usage="/read <uri>")
def cmd_read(repl: Repl, rest: str) -> None:
    uri = rest.strip()
    if not uri:
        raise UsageError
    repl.show(repl.session.read_resource(uri))


@command("/subscribe", alias="/sub", group="Resources", arg=Arg.RESOURCE,
         summary="Subscribe to resource updates", usage="/subscribe <uri>")
def cmd_subscribe(repl: Repl, rest: str) -> None:
    uri = rest.strip()
    if not uri:
        raise UsageError
    repl.session.subscribe_resource(uri)
    print(dim(f"Subscribed to {sanitize(uri)}."))


@command("/unsubscribe", alias="/unsub", group="Resources", arg=Arg.RESOURCE,
         summary="Unsubscribe from resource updates", usage="/unsubscribe <uri>")
def cmd_unsubscribe(repl: Repl, rest: str) -> None:
    uri = rest.strip()
    if not uri:
        raise UsageError
    repl.session.unsubscribe_resource(uri)
    print(dim(f"Unsubscribed from {sanitize(uri)}."))


# ── prompts ────────────────────────────────────────────────────────────


@command("/prompts", alias="/lp", group="Prompts", summary="List prompts")
def cmd_prompts(repl: Repl, rest: str) -> None:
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


@command("/prompt", alias="/p", group="Prompts", arg=Arg.PROMPT,
         summary="Get a prompt (with optional arguments)", usage="/prompt <name> [key=val ...]")
def cmd_prompt(repl: Repl, rest: str) -> None:
    parts = rest.strip().split(None, 1)
    if not parts:
        raise UsageError
    name = parts[0]
    arguments = parse_args(parts[1]) if len(parts) > 1 else {}
    repl.show(repl.session.get_prompt(name, _string_args(arguments) or None))


# ── completion ─────────────────────────────────────────────────────────


@command(
    "/complete",
    alias="/c",
    group="Server",
    summary="Ask the server to complete a prompt or resource-template argument",
    usage=(
        "/complete prompt <name> <arg>=<partial> [ctx_key=val ...]\n"
        "/complete resource <uri-template> <arg>=<partial> [ctx_key=val ...]\n"
        "Extra key=val pairs are sent as context.arguments (2025-06-18+)."
    ),
    words=("prompt", "resource"),
)
def cmd_complete(repl: Repl, rest: str) -> None:
    parts = rest.split(None, 3)
    if len(parts) < 3 or parts[0] not in ("prompt", "resource") or "=" not in parts[2]:
        raise UsageError
    kind, target, argspec = parts[0], parts[1], parts[2]
    arg_name, _, partial = argspec.partition("=")
    ctx = _string_args(parse_args(parts[3])) if len(parts) > 3 else None
    ref = (
        {"type": "ref/prompt", "name": target}
        if kind == "prompt"
        else {"type": "ref/resource", "uri": target}
    )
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


@command("/ping", group="Server", summary="Ping the server")
def cmd_ping(repl: Repl, rest: str) -> None:
    repl.session.ping()
    print(dim("Pong."))


LOG_LEVELS = ("debug", "info", "notice", "warning", "error", "critical", "alert", "emergency")


@command(
    "/loglevel",
    alias="/ll",
    group="Server",
    arg=Arg.LEVEL,
    summary="Set the server log level",
    usage=(
        "/loglevel               show the per-request level and the levels there are\n"
        "/loglevel <level> [--rpc]\n"
        "Handshake era: sends logging/setLevel.  2026-07-28+: sets the per-request\n"
        "_meta log level instead, unless --rpc forces logging/setLevel.\n"
        "/loglevel off clears the per-request level."
    ),
)
def cmd_loglevel(repl: Repl, rest: str) -> None:
    words = rest.split()
    force_rpc = "--rpc" in words
    words = [w for w in words if w != "--rpc"]
    if not words:
        current = repl.session.log_level or "(none)"
        print(dim(f"Per-request log level: {current}.  Levels: {', '.join(LOG_LEVELS)}."))
        return
    if len(words) > 1:
        raise UsageError
    level = words[0]
    if level not in LOG_LEVELS and level != "off":
        print(yellow(f"Note: {sanitize(level)!r} is not an RFC 5424 level; sending anyway."))
    if repl.session.state.era == "stateless" and not force_rpc:
        repl.session.log_level = None if level == "off" else level
        print(dim(f"Per-request log level: {repl.session.log_level or 'off'}."))
        return
    repl.session.set_log_level(level)
    print(dim(f"Log level set to {sanitize(level)}."))


@command(
    "/roots",
    group="Server",
    summary="Show or change the roots capability",
    usage=(
        "/roots                show roots\n"
        "/roots on [path]      advertise path (default cwd); takes effect on /reconnect\n"
        "/roots off            stop advertising roots; takes effect on /reconnect\n"
        "/roots add <path>     add a root under the base path, then notify the server\n"
        "/roots remove <uri>   remove a root, then notify the server"
    ),
    words=("on", "off", "add", "remove"),
)
def cmd_roots(repl: Repl, rest: str) -> None:
    session = repl.session
    parts = rest.split(None, 1)
    sub = parts[0].lower() if parts else ""
    arg = parts[1].strip() if len(parts) > 1 else ""
    handler = session.roots_handler
    if not sub:
        if handler is None:
            print(dim("Roots: disabled"))
            print(dim("  Use /roots on [path] to enable, then /reconnect."))
            return
        print(bold("Roots: enabled"))
        print(f"  Base: {handler.base}")
        for r in handler.roots:
            print(f"  {dim(r['uri'])}  {r.get('name', '')}")
        return
    if sub == "on":
        try:
            session.enable_roots(Path(arg) if arg else Path.cwd())
        except (OSError, ValueError) as e:
            raise CommandError(f"Cannot set roots: {e}")
        print(dim(f"Roots enabled for {session.roots_handler.base if session.roots_handler else '?'}."))
        print(dim("Run /reconnect for the server to see this."))
    elif sub == "off":
        session.disable_roots()
        print(dim("Roots disabled.  Run /reconnect for the server to see this."))
    elif sub in ("add", "remove"):
        if handler is None:
            raise CommandError("Roots are not enabled; use /roots on first.")
        if not arg:
            raise UsageError
        try:
            if sub == "add":
                handler.add_root(Path(arg))
            elif not handler.remove_root(arg):
                raise CommandError(f"No root {sanitize(arg)}")
        except (OSError, ValueError) as e:
            raise CommandError(f"Cannot {sub} root: {e}")
        if session.roots_list_changed():
            print(dim("Sent notifications/roots/list_changed."))
        else:
            print(dim("Roots updated; the server learns of it on its next roots/list."))
    else:
        raise UsageError
