# Copyright 2026 Phil Pennock — see LICENSE file.

"""Help output: general help, per-command help, per-tool help."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from . import commands
from .color import bold, dim, green, red, yellow
from .messages import JsonObject, as_obj
from .sanitize import safe_json, sanitize, sanitize_any

if TYPE_CHECKING:
    from .completion import CompletionState


def show_general_help() -> None:
    print()
    for group, cmds in commands.by_group():
        print(f"  {group}:")
        for c in cmds:
            alias = " ".join(c.aliases)
            print(f"    {bold(c.name):24s} {alias:7s} {dim(c.summary)}")
        print()
    print("  Tool invocation:")
    rows = [
        ("<tool>", "call with no arguments"),
        ("<tool> key=val ...", "call with keyword arguments"),
        ("<tool> key=[a b] ...", "list value"),
        ("<tool> key={k: v}", "dict value"),
        ("<tool> {...}", "call with a raw JSON object"),
    ]
    for left, right in rows:
        print(f"    {bold(left):<24s}         {right}")
    print()
    print("  Key=value notes:")
    print("    Booleans: exact=true  exact=false")
    print("    Integers: decimal=10003  (parsed automatically)")
    print("    Strings:  all other values; quote with shell rules if they contain spaces")
    print('    Lists:    paths=[src/foo.py src/bar.py]  tags=["hello world", foo, 42]')
    print("    Dicts:    filter={type: file, recursive: true}")
    print()
    print(f"  Press {bold('Tab')} to complete, {bold('F1')}/{bold('Esc-h')} for help.")
    print()


def show_command_help(cmd: type[commands.Command]) -> None:
    alias = f" ({', '.join(cmd.aliases)})" if cmd.aliases else ""
    print(f"\n  {bold(cmd.name)}{alias}: {cmd.summary}")
    if cmd.usage != cmd.name:
        for line in cmd.usage.splitlines():
            print(f"    {dim(line)}")
    print()


# (annotation key, label when true, label when false)
_HINTS = (
    ("readOnlyHint", "read-only", "writes"),
    ("destructiveHint", "destructive", "non-destructive"),
    ("idempotentHint", "idempotent", "non-idempotent"),
    ("openWorldHint", "open-world", "closed-world"),
)


def annotation_tags(tool: dict[str, Any]) -> list[str]:
    """Short tags for the behaviour hints a tool states (2025-03-26+).

    Only hints the server actually sent are shown; spec defaults are not
    filled in, so a developer sees exactly what their server declares.
    """
    ann = tool.get("annotations")
    if not isinstance(ann, dict):
        return []
    tags = []
    for key, yes, no in _HINTS:
        value = ann.get(key)
        if value is True:
            tags.append(yes)
        elif value is False:
            tags.append(no)
    return tags


def tool_help(state: CompletionState, name: str) -> JsonObject | None:
    """What there is to say about a tool, by the name shown at the prompt, or None if there is
    no such tool: its definition as the server sent it, and its arguments worked out from that."""
    if name not in state.tool_names:
        return None
    schema = state.tool_schemas.get(name, {})
    props, required = as_obj(schema.get("properties")), schema.get("required")
    arguments: list[JsonObject] = []
    for key, raw in sorted(props.items()):
        prop = as_obj(raw)
        arg = {"name": key, "required": isinstance(required, list) and key in required, "type": prop.get("type", ""),
               "description": prop.get("description", ""),
               "values": state.arg_enums.get(f"{name}:{sanitize(key)}", [])}
        if "default" in prop:
            arg["default"] = prop["default"]
        arguments.append(arg)
    return {"name": name, "server_name": state.real_tool_name(name), "definition": state.tool_defs.get(name, {}),
            "arguments": arguments}


def render_tool_help(data: JsonObject) -> None:
    name, real, tool = data["name"], data["server_name"], data["definition"]
    head = f"\n  {bold(name)}"
    if real != name:
        head += dim(f"  (server name {sanitize_any(repr(real))})")
    title = tool.get("title") or as_obj(tool.get("annotations")).get("title")
    if title:
        head += f"  {sanitize_any(title)}"
    print(head)
    for line in sanitize_any(tool.get("description", "")).splitlines():
        print(f"    {line}")
    tags = annotation_tags(tool)
    if tags:
        print(f"    {yellow('[' + ', '.join(tags) + ']')}")
    if data["arguments"]:
        print("  Arguments:")
    for arg in data["arguments"]:
        req = " (required)" if arg["required"] else ""
        line = f"    {bold(sanitize(arg['name']) + '='):<24s} {dim(sanitize_any(arg['type']))}{req}"
        desc = sanitize_any(arg["description"])
        print(f"{line}  {desc}" if desc else line)
        if arg["values"]:
            print(f"      values: {', '.join(sanitize_any(v) for v in arg['values'])}")
        if "default" in arg:
            print(f"      default: {safe_json(arg['default'], indent=None)}")
    output = tool.get("outputSchema")
    if output is not None:
        print(f"  {green('Output schema:')}")
        for line in safe_json(output).splitlines():
            print(f"    {line}")
    execution = as_obj(tool.get("execution"))
    if execution.get("taskSupport"):
        print(f"  Task support: {sanitize_any(execution['taskSupport'])}")
    icons = tool.get("icons")
    if isinstance(icons, list) and icons:
        print(dim(f"  Icons: {len(icons)}"))
    meta = as_obj(tool.get("_meta"))
    if meta:
        print(dim(f"  _meta: {safe_json(meta, indent=None)}"))
    print()


def show_tool_help(state: CompletionState, name: str) -> None:
    """A tool's help for /help and F1, where an unknown name is not a failure."""
    data = tool_help(state, name)
    if data is None:
        print(f"\n  {red('Unknown tool:')} {sanitize(name)}")
    else:
        render_tool_help(data)


def show_context_help_for(state: CompletionState, text: str) -> None:
    """Help for a partial input line (the F1 / Esc-h macro, and /help <x>)."""
    parts = text.strip().split()
    if not parts:
        show_general_help()
        return
    first = parts[0]
    cmd = commands.resolve(first)
    if cmd is not None:
        if cmd.arg == commands.Arg.TOOL and len(parts) > 1:
            show_tool_help(state, parts[1])
        elif cmd.name == "/help" and len(parts) > 1:
            show_context_help_for(state, " ".join(parts[1:]))
        else:
            show_command_help(cmd)
        return
    if first in state.tool_names:
        if len(parts) > 1 and "=" in parts[-1]:
            key = parts[-1].partition("=")[0]
            desc = state.arg_descriptions.get(f"{first}:{key}")
            if desc:
                print(f"\n  {bold(key)}: {desc}")
                return
        show_tool_help(state, first)
        return
    print(f"\n  {red('Unknown:')} {sanitize(first)}", dim("(type '/list' to see tools)"))
