# Copyright 2026 Phil Pennock — see LICENSE file.

"""Help output: the overview, topics, commands, tools, and searching them (decision 0027)."""

from __future__ import annotations

import difflib
import re
import shutil
import sys
import textwrap
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import commands
from .commands.base import USAGE_WIDTH
from .color import bold, cyan_out, dim, green, red, yellow
from .messages import JsonObject, as_obj
from .sanitize import safe_json, sanitize, sanitize_any
from .topics import ALL, INDEX, TOPICS, Topic, find_topic
from .values import MCP

if TYPE_CHECKING:
    from .cli import Option
    from .completion import CompletionState


# A panel is at least this wide, and no more than _PANEL_MAX; so 2 across from 74 columns,
# 3 from 112, 4 from 150.
_PANEL_MIN, _PANEL_MAX, _PANEL_GAP, _PANELS_ACROSS = 36, 44, 2, 4
_COL = 22


def _terminal_width() -> int | None:
    return shutil.get_terminal_size().columns if sys.stdout.isatty() else None


def text_width() -> int:
    """The width to wrap text to: the terminal's, up to the one used without a terminal."""
    return max(min(_terminal_width() or USAGE_WIDTH, USAGE_WIDTH), 40)


def show_general_help() -> None:
    """The topics and their commands, by name only, to fit one screen; without a terminal,
    every command on a line of its own."""
    width = _terminal_width()
    if width is None:
        show_all_help()
        return
    print("\n".join(overview(width)))


def _has_help_keys() -> bool:
    from .completion import readline_info  # which imports the commands, and they import this

    return readline_info()[0] != "libedit"  # which cannot bind them


def _more_help() -> list[str]:
    rows = [("/help topics", "what each topic is"), ("/help NAME", "a command or tool"), ("/help WORDS", "search"),
            ("/help all", "every command")]
    if _has_help_keys():
        rows.append(("F1, Esc-h", "help on this line"))
    return [f"{bold(f'{left:<12}')}  {right}" for left, right in rows]


def _flow(topic: Topic, width: int, *, inline: bool = False) -> list[str]:
    """A topic's panel text and its commands' names, in lines of at most `width`."""
    names = [c.name for c in commands.in_group(topic.name) if c.name != "/help"]
    lines = [topic.panel] if topic.panel else []
    fresh = not inline
    for name in names:
        if lines and not fresh and len(lines[-1]) + 2 + len(name) <= width:
            lines[-1] += "  " + name
        else:
            lines.append(name)
        fresh = False
    return lines


def overview(width: int) -> list[str]:
    """The panels of a bare /help for a terminal this wide.  Each title is the command that
    opens the topic, so nobody has to be told that it is one."""
    across = min(_PANELS_ACROSS, (width + _PANEL_GAP) // (_PANEL_MIN + _PANEL_GAP))
    if across < 2:
        return _narrow_overview(width)
    each = min((width - _PANEL_GAP * (across - 1)) // across, _PANEL_MAX)
    panels = [_panel(f"/help {t.name}", [(s, bold(s)) for s in _flow(t, each - 3)], each) for t in TOPICS.values()]
    more = [(sanitize(s), s) for s in _more_help()]
    alone = len(panels) % across == 0
    if not alone:
        panels.append(_panel("more help", more, each))
    out: list[str] = []
    for i in range(0, len(panels), across):
        row = panels[i:i + across]
        for k in range(max(len(p) for p in row)):
            cells = [p[k] if k < len(p) else ("", "") for p in row]
            line = ""
            for n, (plain, shown) in enumerate(cells):
                last = not any(c[0] for c in cells[n + 1:])
                line += shown + ("" if last else " " * (each - len(plain) + _PANEL_GAP))
                if last:
                    break
            out.append(line)
    if alone:  # a row to itself: use its width, not its height
        out.append(_panel("more help", [], (each + _PANEL_GAP) * across - _PANEL_GAP)[0][1])
        for i in range(0, len(more), across):
            out.append("".join("   " + shown + " " * (each + _PANEL_GAP - 3 - len(plain))
                               for plain, shown in more[i:i + across]).rstrip())
    return out


def _panel(title: str, body: list[tuple[str, str]], width: int) -> list[tuple[str, str]]:
    """Lines as (plain text, text with colour); only the first knows its width."""
    dash = _rule()
    rest = dash * (width - len(title) - 4)
    head = (f"{dash * 2} {title} {rest}", f"{dim(dash * 2)} {cyan_out(title)} {dim(rest)}")
    return [head, *(("   " + plain, "   " + shown) for plain, shown in body)]


def _rule() -> str:
    try:
        "─".encode(sys.stdout.encoding or "ascii")
    except (UnicodeEncodeError, LookupError):
        return "-"
    return "─"


def _narrow_overview(width: int) -> list[str]:
    label = max(len(f"/help {t}") for t in TOPICS) + 2
    out: list[str] = []
    for t in TOPICS.values():
        for i, line in enumerate(_flow(t, max(width - label, 20), inline=True)):
            out.append((cyan_out(f"/help {t.name}".ljust(label)) if i == 0 else " " * label) + bold(line))
    keys = f"  {bold('F1, Esc-h')}: this line" if _has_help_keys() else ""
    return [*out, f"{bold('/help topics')}: what each is  {bold('/help WORDS')}: search",
            f"{bold('/help NAME')}: a command{keys}"]


def _row(left: str, text: str, *, width: int | None = None) -> None:
    """`left` in bold, and text beside it, wrapped under itself; server text comes in sanitized."""
    pad = max(_COL - 2 - len(left), 2)
    wrapped = textwrap.wrap(text, max((width or text_width()) - _COL, 20)) or [""]
    if len(left) > _COL - 4:
        print(f"  {bold(left)}")
        print(" " * _COL + wrapped[0])
    else:
        print(f"  {bold(left)}{' ' * pad}{wrapped[0]}")
    for line in wrapped[1:]:
        print(" " * _COL + line)


def _heading(name: str, text: str) -> None:
    first, *more = textwrap.wrap(name + text, text_width(), initial_indent="  ", subsequent_indent="    ")
    print("\n" + "\n".join([first.replace(name, bold(name), 1), *more]))


def show_topic_help(topic: Topic) -> None:
    _heading(topic.name, f": {topic.summary}")
    print()
    for form, meaning in topic.forms:
        _row(form, meaning)
    if topic.name == "results":
        for name, (meaning, _) in MCP.fields.items():
            _row(f"$MCP.{name}", meaning)
    if topic.forms:
        print()
    if topic.name == "cli":
        _show_options()
    cmds = commands.in_group(topic.name)
    for cmd in cmds:
        _row(" ".join([cmd.name, *cmd.aliases]), cmd.summary)
        if cmd.subcommands:
            for line in textwrap.wrap(", ".join(cmd.subcommands), max(text_width() - _COL, 20)):
                print(" " * _COL + dim(line))
    example = cmds[0].name if cmds else next(o.name for o in _options() if "\n" in o.help)
    print(dim(f"\n  {'How to type one' if cmds else 'More on one'}: /help {example}"))
    print(dim(f"  See also: {', '.join(f'/help {t}' for t in topic.see)}\n"))


def _options() -> tuple[Option, ...]:
    from .cli import options  # which imports the REPL when it starts one

    return options()


def _elsewhere(option: Option) -> str:
    """The command or setting that does what an option does."""
    from .cli import AT_PROMPT, IN_CONFIG

    return AT_PROMPT.get(option.name, "") or IN_CONFIG.get(option.name, "")


def _show_options() -> None:
    """The command-line options, one a line, each with what does the same at the prompt."""
    for line in textwrap.wrap("Typed after mcp-test-driver, before the server's command or URL.  On the right: the command "
                              "here, or the setting in config.toml, for the same thing.", text_width() - 2):
        print("  " + line)
    left = max(len(o.name) for o in _options()) + 4
    group = ""
    for o in _options():
        if o.group != group:
            group = o.group
            print(f"\n  {group}:")
        also = _elsewhere(o)
        room = text_width() - left - (len(also) + 2 if also else 0)
        text = textwrap.shorten(o.help.splitlines()[0], max(room, 12), placeholder=" …")
        print(f"  {bold(o.name)}{' ' * (left - 2 - len(o.name))}{text:<{room}}{'  ' + dim(also) if also else ''}".rstrip())


def show_option(option: Option) -> None:
    from .cli import AT_PROMPT, IN_CONFIG

    print(f"\n  {bold(', '.join(option.names))} {option.metavar}".rstrip())
    for line in option.help.splitlines():
        indent = line[:len(line) - len(line.lstrip())]
        print("\n".join(textwrap.wrap(line.strip(), text_width(), initial_indent="    " + indent,
                                      subsequent_indent="      " + indent)))
    print("  Given when mcp-test-driver starts.")
    if option.name in AT_PROMPT:
        print(f"  At this prompt: {bold(AT_PROMPT[option.name])}")
    if option.name in IN_CONFIG:
        print(f"  In config.toml: {bold(IN_CONFIG[option.name])}")
    print(dim("  Topic: /help cli\n"))


def _show_option_named(word: str) -> None:
    """`--timeout`, `-c`, or the start of a long name."""
    word = word.partition("=")[0]
    exact = [o for o in _options() if word in o.names]
    starts = exact or [o for o in _options() if any(n.startswith(word) for n in o.names)]
    if len(starts) == 1:
        show_option(starts[0])
    elif starts:
        print()
        for o in starts:
            _row(o.name, o.help.splitlines()[0])
        print()
    else:
        print(f"\n  {red('Unknown option:')} {sanitize(word)}  " + dim("/help cli lists them.\n"))


def show_topics() -> None:
    """What each topic covers, in alphabetical order, by the command that opens it."""
    print()
    for name in sorted(TOPICS):
        _row(f"/help {name}", TOPICS[name].summary)
    print()
    for line in textwrap.wrap("/help names the commands in each topic; /help all has a line on each.", text_width() - 2):
        print(dim("  " + line))
    print()


def show_all_help() -> None:
    """Every topic's forms and commands, one a line, never wrapped: something to grep."""
    print()
    for topic in TOPICS.values():
        print(f"  {topic.name}: {topic.summary}")
        for form, meaning in topic.forms:
            print(f"    {bold(f'{form:<24}')} {dim(meaning)}")
        for c in commands.in_group(topic.name):
            print(f"    {bold(f'{c.name:<16}')} {' '.join(c.aliases):7} {dim(c.summary)}")
        if topic.name == "cli":
            for o in _options():
                print(f"    {bold(f'{o.name:<24}')} {dim(' '.join(o.help.split()))}")
        print()


def show_command_help(cmd: type[commands.Command]) -> None:
    """A command's usage, or one subcommand's."""
    alias = f" ({', '.join(cmd.aliases)})" if cmd.aliases else ""
    # A subcommand's usage line has its summary already.
    _heading(cmd.path(), alias + (f": {cmd.summary}" if cmd.parent is None else ""))
    if cmd.usage != cmd.name:
        for line in cmd.usage_at(text_width() - 4).splitlines():
            print(f"    {dim(line)}")
    top = cmd.parent or cmd
    others = ", ".join(c.name for c in commands.in_group(cmd.group) if c is not top)
    for line in textwrap.wrap(f"See also: {others}", text_width(), initial_indent="  ", subsequent_indent=" " * 12,
                              break_on_hyphens=False):
        print(dim(line))
    print(dim(f"  Topic: /help {cmd.group}"))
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


# ── finding help from what was typed ───────────────────────────────────

# `/help topic NAME` reaches a topic, `topics` or `all`, past a tool of that name.
_TOPIC = "topic"


def is_input_line(state: CompletionState, text: str) -> bool:
    """Whether text is (the start of) a line for the prompt, not a topic or words to search for."""
    words = text.split()
    if not words:
        return False
    if words[0][0] in "/$" or _is_tool_line(state, text):
        return True
    return len(words) == 1 and any(t.startswith(words[0]) for t in state.tool_names)


def _is_tool_line(state: CompletionState, text: str) -> bool:
    """A tool's name, alone or with arguments; `list all results` is a search even when a
    server has a tool called list."""
    words = text.split()
    return words[0] in state.tool_names and (len(words) <= 2 or any("=" in w or w[0] == "{" for w in words[1:]))


def show_context_help_for(state: CompletionState, text: str) -> None:
    """Help for a partial input line (the F1 / Esc-h macro), a name, or words to search for."""
    parts = commands.unalias(text.strip()).split()
    if not parts:
        show_general_help()
        return
    first = parts[0]
    if first.startswith("$"):
        show_topic_help(TOPICS["results"])
    elif first.startswith("-") and first not in state.tool_names:
        _show_option_named(first)
    elif first.startswith(commands.BUILTIN_PREFIX):
        _show_builtin_help(state, parts)
    elif len(parts) == 2 and first == _TOPIC and _show_named_topic(parts[1]):
        pass
    elif _is_tool_line(state, text):
        _show_tool_line_help(state, parts)
        if len(parts) == 1 and (find_topic(first) or first in (ALL, INDEX)):
            print(dim(f"  There is a help topic called {first} too: /help {_TOPIC} {first}"))
    elif len(parts) == 1 and _show_named_topic(first):
        pass
    elif (cmd := _command_named(parts)) is not None:
        show_command_help(cmd)
    else:
        show_search(state, text)


def _show_named_topic(name: str) -> bool:
    if name.lower() == ALL:
        show_all_help()
        return True
    if name.lower() == INDEX:
        show_topics()
        return True
    topic = find_topic(name)
    if topic is not None:
        show_topic_help(topic)
    return topic is not None


def _command_named(parts: list[str]) -> type[commands.Command] | None:
    """`trace`, `trace save`: a command or subcommand, typed without its slash and nothing after."""
    cmd = commands.resolve(commands.BUILTIN_PREFIX + parts[0].lower())
    if cmd is None or len(parts) == 1:
        return cmd
    sub = cmd.sub_words.get(parts[1].lower())
    return cmd.subcommands[sub] if sub is not None and len(parts) == 2 else None


def _show_builtin_help(state: CompletionState, parts: list[str]) -> None:
    cmd = commands.resolve(parts[0])
    if cmd is None:
        # F1 part way through a name, or a slip.
        starts = sorted({c for w in commands.all_words() if w.startswith(parts[0]) and (c := commands.resolve(w))},
                        key=lambda c: c.name)
        if starts:
            print()
            for c in starts:
                _row(c.name, c.summary)
            print()
        else:
            print(f"\n  {red(unknown_command(parts[0]))}\n")
    elif cmd.arg == commands.Arg.TOOL and len(parts) > 1:
        show_tool_help(state, parts[1])
    elif cmd.arg == commands.Arg.HELP and len(parts) > 1:
        show_context_help_for(state, " ".join(parts[1:]))
    elif len(parts) > 1 and (sub := cmd.sub_words.get(parts[1].lower())) is not None:
        show_command_help(cmd.subcommands[sub])
    else:
        show_command_help(cmd)


def _show_tool_line_help(state: CompletionState, parts: list[str]) -> None:
    if len(parts) > 1 and "=" in parts[-1]:
        key = parts[-1].partition("=")[0]
        desc = state.arg_descriptions.get(f"{parts[0]}:{key}")
        if desc:
            print(f"\n  {bold(key)}: {desc}")
            return
    show_tool_help(state, parts[0])


_HELP_WORDS = frozenset({"help", "-h", "--help"})


def asks_for_help(cmd: type[commands.Command] | None, rest: str) -> type[commands.Command] | None:
    """The (sub)command that `/resource help` or `/resource save --help` asks about, or None.
    Only for words that did not fit the command: `help` can also be a value, as in `/read help`."""
    *before, last = rest.split() or [""]
    if cmd is None or last.lower() not in _HELP_WORDS:
        return None
    if not before:
        return cmd
    sub = cmd.sub_words.get(before[0].lower()) if len(before) == 1 else None
    return cmd.subcommands[sub] if sub is not None else None


def unknown_command(word: str) -> str:
    """The error for a command that does not exist, with the names closest to it."""
    close = difflib.get_close_matches(word.lower(), sorted(commands.all_words()), n=3, cutoff=0.7)
    names = list(dict.fromkeys(c.name for w in close if (c := commands.resolve(w))))
    hint = f"Did you mean {' or '.join(names)}?  " if names else ""
    return f"Unknown command: {sanitize(word)}\n" + dim(f'{hint}Type "/help" for the topics.')


def unknown_tool(name: str) -> str:
    """The error for a tool that does not exist: `help` or `?` was probably meant for us."""
    line = commands.unalias(commands.BUILTIN_PREFIX + name.lower())
    cmd = commands.resolve(line.split()[0])
    hint = f"Did you mean {cmd.name if line.split()[1:] == [] else line}?  " if cmd is not None else ""
    return f"Unknown tool '{sanitize(name)}'. " + dim(f"{hint}(type '/list' to see tools)")


# ── search ─────────────────────────────────────────────────────────────

_STOP = frozenset("a an and any are as at by can do does for from get how i in is it me my of on or see show that the "
                  "then this to want was what when where which with".split())
_WORDS = re.compile(r"[a-z0-9]+")
_LOG_IN = re.compile(r"\blog (in|out)\b", re.IGNORECASE)
_MAX_FOUND, _MAX_OTHER = 8, 5
_OPTIONS, _TOOLS = "Options of mcp-test-driver itself:", "Tools on this server:"


@dataclass(frozen=True)
class Entry:
    """Something search can find: how to show it, and its words by how much each counts."""

    shown: str
    summary: str
    names: str
    also: str = ""
    # The heading it is listed under; ours have none.
    section: str = ""


def _words(text: str) -> set[str]:
    """Lower-case words, a plural as its singular."""
    return {w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in _WORDS.findall(text.lower())}


def _entries() -> list[Entry]:
    """Topics, commands, subcommands and $MCP fields.  A hidden alias counts as a name, but what
    is shown is always the current one."""
    out = [Entry(f"/help {t.name}", t.summary, " ".join([t.name, *t.aliases]), " ".join([t.also, *(m for _, m in t.forms)]))
           for t in TOPICS.values()]
    for c in commands.REGISTRY.values():
        out.append(Entry(c.name, c.summary, " ".join([c.name, *c.aliases, *c.hidden_aliases]), c.also))
        out += [Entry(s.path(), s.summary, " ".join([s.path(), *s.aliases, *s.hidden_aliases]), f"{s.also} {c.also}")
                for s in c.subcommands.values()]
    out += [Entry(f"$MCP.{k}", desc, f"$MCP {k}", MCP.also.get(k, "")) for k, (desc, _) in MCP.fields.items()]
    return out


def _option_entries() -> list[Entry]:
    return [Entry(o.name, " ".join(o.help.split()), " ".join(o.names), section=_OPTIONS) for o in _options()]


def _tool_entries(state: CompletionState) -> list[Entry]:
    return [Entry(n, " ".join(state.tool_descriptions.get(n, "").split()), n.replace("_", " "), section=_TOOLS)
            for n in sorted(state.tool_names)]


def search(query: str, entries: list[Entry]) -> list[Entry]:
    """The entries that match the query, best first: by how many of its words they have, then by
    where, then the shortest name.  One with less than half as many as the best is left out."""
    wanted = _words(_LOG_IN.sub(r"log\1", query)) - _STOP
    found: list[tuple[int, int, int, int, Entry]] = []
    for n, e in enumerate(entries):
        names, also, summary = _words(e.names), _words(e.also), _words(e.summary)
        scores = [3 if w in names else 2 if w in also or w in summary else 0 for w in wanted]
        hits = sum(s > 0 for s in scores)
        if hits:
            found.append((-hits, -sum(scores), len(names), n, e))
    found.sort(key=lambda f: f[:4])
    return [f[4] for f in found if -f[0] * 2 >= -found[0][0]]


def show_search(state: CompletionState, query: str) -> None:
    # One search over all of them, so that a weak match among the tools is dropped for a strong one of ours.
    found = search(query, [*_entries(), *_option_entries(), *_tool_entries(state)])
    if not found:
        print(f"\n  Nothing matches {sanitize(query.strip())!r}.  "
              + dim("/help topics lists the topics, /list the tools.\n"))
        return
    for section, most in (("", _MAX_FOUND), (_OPTIONS, _MAX_OTHER), (_TOOLS, _MAX_OTHER)):
        entries = [e for e in found if e.section == section]
        if entries:
            print(f"\n  {dim(section)}" if section else "")
        for e in entries[:most]:
            _row(e.shown, _brief(e.summary))
        if len(entries) > most:
            print(dim(f"  … and {len(entries) - most} more; add a word to narrow it"))
    print()


def _brief(text: str) -> str:
    return textwrap.shorten(text, max(text_width() - _COL, 20), placeholder=" …")
