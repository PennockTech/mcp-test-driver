# Copyright 2026 Phil Pennock — see LICENSE file.

"""Readline tab-completion and help keybindings for the MCP REPL."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Collection, Generator
from contextlib import contextmanager
from functools import partial
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from . import commands, versions
from .features import APP_MIME, app_uri, resource_names
from .messages import as_obj
from .sanitize import sanitize
from .topics import ALL, INDEX, TOPICS


class ReadlineModule(Protocol):
    """Structural type for the readline module (GNU readline or libedit).

    Captures the subset of the stdlib `readline` C-extension API that this
    module actually uses.  Both GNU readline (via the stdlib `readline` or
    the third-party `gnureadline`) and BSD libedit (via stdlib `readline`
    on macOS without `gnureadline`) expose these methods at runtime,
    although there are divergences between them:

    - Tab-completion bind syntax differs (handled at the call site).
    - libedit historically lacks `set_pre_input_hook`; callers using it
      should still defensively check via `getattr` before calling.
    - Probe attributes such as ``backend``, ``__doc__``, and
      ``_READLINE_LIBRARY_VERSION`` vary between implementations and are
      not part of this protocol; access them via :func:`getattr`.
    """

    def get_line_buffer(self) -> str: ...
    def get_begidx(self) -> int: ...
    def set_completer(
        self,
        function: Callable[[str, int], str | None] | None = ...,
        /,
    ) -> None: ...
    def set_completer_delims(self, string: str, /) -> None: ...
    def parse_and_bind(self, string: str, /) -> None: ...
    def insert_text(self, string: str, /) -> None: ...
    def redisplay(self) -> None: ...
    def set_pre_input_hook(
        self,
        function: Callable[[], object] | None = ...,
        /,
    ) -> None: ...
    def read_history_file(self, filename: str = ..., /) -> None: ...
    def write_history_file(self, filename: str = ..., /) -> None: ...
    def get_current_history_length(self) -> int: ...
    def remove_history_item(self, pos: int, /) -> None: ...


@dataclass(frozen=True)
class ArgWords:
    """What completes `key=val` arguments: the `key=` words, and the choices some keys have."""

    keys: list[str]
    enums: dict[str, list[str]]

    @classmethod
    def from_schema(cls, schema: Any) -> ArgWords:
        props = as_obj(as_obj(schema).get("properties"))
        return cls([sanitize(str(k)) + "=" for k in props],
                   {sanitize(str(k)): e for k, v in props.items() if (e := _enum_values(as_obj(v)))})

    def matches(self, text: str) -> list[str]:
        key, sep, partial = text.partition("=")
        if not sep:
            return sorted(k for k in self.keys if k.startswith(text))
        if partial.startswith("~/"):
            return _home_matches(key, partial)
        if partial == "~" and home is not None:
            return [f"{key}=~/"]
        return sorted(f"{key}={v}" for v in self.enums.get(key, []) if v.startswith(partial))


@dataclass
class CompletionState:
    """Completion and help data derived from the server's tools, prompts and resources.

    Every server-supplied string is sanitized here, once.  Tool names are
    also made readline-safe (no spaces) and stripped of the builtin prefix,
    so `display → real` maps what the user types to what the server expects.
    """

    tool_names: set[str] = field(default_factory=set)
    tool_real_names: dict[str, str] = field(default_factory=dict)
    # Raw (unsanitized) definitions, for /describe; sanitize when printing.
    tool_defs: dict[str, dict[str, Any]] = field(default_factory=dict)
    tool_descriptions: dict[str, str] = field(default_factory=dict)
    tool_schemas: dict[str, dict[str, Any]] = field(default_factory=dict)
    tool_args: dict[str, list[str]] = field(default_factory=dict)
    arg_enums: dict[str, list[str]] = field(default_factory=dict)
    arg_descriptions: dict[str, str] = field(default_factory=dict)
    all_first_words: set[str] = field(default_factory=set)
    resource_uris: list[str] = field(default_factory=list)
    # What /resource save takes: the URIs, and each name that picks out exactly one resource.
    resource_targets: list[str] = field(default_factory=list)
    prompt_names: list[str] = field(default_factory=list)
    prompt_args: dict[str, list[str]] = field(default_factory=dict)
    # What /app save takes: tools that render a ui:// resource, and app resources.
    app_targets: list[str] = field(default_factory=list)
    # What /skills save takes: skill names and paths, and path/file for each file, from /skills.
    skill_targets: list[str] = field(default_factory=list)
    # What /event subscribe takes: each event type's name and arguments, from /event.
    events: dict[str, ArgWords] = field(default_factory=dict)

    @classmethod
    def from_tools(
        cls,
        tools: list[dict[str, Any]],
        *,
        prompts: list[dict[str, Any]] | None = None,
        resources: list[dict[str, Any]] | None = None,
    ) -> CompletionState:
        state = cls()
        for t in tools:
            raw_name = t.get("name", "")
            if not isinstance(raw_name, str):
                continue
            name = commands.display_tool_name(raw_name)
            if not name:
                continue
            state.tool_names.add(name)
            if app_uri(t):
                state.app_targets.append(name)
            state.tool_real_names[name] = raw_name
            state.tool_defs[name] = t
            state.tool_descriptions[name] = sanitize(str(t.get("description", "")))
            schema = t.get("inputSchema", {})
            if not isinstance(schema, dict):
                schema = {}
            state.tool_schemas[name] = schema
            props = schema.get("properties", {})
            if not isinstance(props, dict):
                props = {}
            keys = sorted(sanitize(str(k)) for k in props)
            state.tool_args[name] = [k + "=" for k in keys if k]
            for k, v in props.items():
                k = sanitize(str(k))
                if not k or not isinstance(v, dict):
                    continue
                enum = _enum_values(v)
                if enum:
                    state.arg_enums[f"{name}:{k}"] = enum
                desc_parts: list[str] = []
                if "type" in v:
                    desc_parts.append(f"type: {sanitize(str(v['type']))}")
                if "description" in v:
                    desc_parts.append(sanitize(str(v["description"])))
                if enum:
                    desc_parts.append(f"enum: {', '.join(enum)}")
                state.arg_descriptions[f"{name}:{k}"] = " | ".join(desc_parts)
        for p in prompts or []:
            pname = p.get("name")
            if not isinstance(pname, str) or not sanitize(pname):
                continue
            pname = sanitize(pname)
            state.prompt_names.append(pname)
            args = p.get("arguments")
            if isinstance(args, list):
                state.prompt_args[pname] = [
                    sanitize(str(a.get("name"))) + "="
                    for a in args
                    if isinstance(a, dict) and a.get("name")
                ]
        state.resource_uris = [
            sanitize(str(r.get("uri"))) for r in resources or [] if isinstance(r, dict) and r.get("uri")
        ]
        state.resource_targets = state.resource_uris + [
            n for n, uris in resource_names(resources or []).items()
            if len(uris) == 1 and n not in state.resource_uris and n == sanitize(n) and not any(c.isspace() for c in n)
        ]
        state.app_targets += [
            sanitize(str(r.get("uri"))) for r in resources or []
            if isinstance(r, dict) and r.get("uri") and str(r.get("mimeType", "")).startswith(APP_MIME)
        ]
        state.all_first_words = commands.all_words() | state.tool_names
        return state

    def set_events(self, types: list[dict[str, Any]]) -> None:
        self.events = {
            sanitize(name): ArgWords.from_schema(t.get("inputSchema"))
            for t in types if isinstance(name := t.get("name"), str) and name and not any(c.isspace() for c in name)}

    def real_tool_name(self, display: str) -> str:
        return self.tool_real_names.get(display, display)


def _enum_values(prop: dict[str, Any]) -> list[str]:
    """Enum choices from a property schema, including titled oneOf/anyOf forms."""
    if isinstance(prop.get("enum"), list):
        return [sanitize(str(e)) for e in prop["enum"]]
    for key in ("oneOf", "anyOf"):
        alts = prop.get(key)
        if isinstance(alts, list) and alts and all(isinstance(a, dict) and "const" in a for a in alts):
            return [sanitize(str(a["const"])) for a in alts]
    items = prop.get("items")
    if prop.get("type") == "array" and isinstance(items, dict):
        return _enum_values(items)
    return []


# What Tab offers for a `$` reference, each with a note to show beside it; set by the REPL.
type ValueSource = Callable[[str], list[tuple[str, str]]]
value_source: ValueSource | None = None


def set_value_source(source: ValueSource | None) -> None:
    global value_source
    value_source = source


# The home directory that ~/ stands for in a tool argument (decision 0028): set only for a
# stdio server, which shares this machine, so Tab offers local files only where they mean something.
home: str | None = None


def set_home(path: str | None) -> None:
    global home
    home = path


# A name the argument parser would split or read differently unquoted, and a quote would make
# ~ literal, so such names are not offered: whitespace, commas, quotes, brackets, backslashes.
_BREAKS_A_VALUE = re.compile(r"""[\s,"'\[\]{}\\]""")


def _home_matches(key: str, partial: str) -> list[str]:
    """`key=~/sr` completes to the entries of the home directory; a directory ends in `/`."""
    if home is None:
        return []
    head, _, stem = partial[2:].rpartition("/")
    try:
        entries = list(os.scandir(os.path.join(home, head)))
    except OSError:
        return []
    out = []
    for e in entries:
        name = e.name
        if not name.startswith(stem) or (name.startswith(".") and not stem.startswith(".")):
            continue
        if sanitize(name) != name or _BREAKS_A_VALUE.search(name):
            continue  # control characters, bidi overrides, or a name that cannot be typed bare
        try:
            slash = "/" if e.is_dir() else ""
        except OSError:
            slash = ""
        out.append(f"{key}=~/{head + '/' if head else ''}{name}{slash}")
    return sorted(out)


def _open_reference(text: str) -> int:
    """Where an unclosed `${` starts in a tool argument word (`cursor=${.next`), or -1."""
    at = text.rfind("${")
    if at < 0 or "}" in text[at:] or text[at - 1:at] == "$":
        return -1
    return at


def _value_matches(rl: ReadlineModule, text: str) -> list[str]:
    """`$` words: variables, result numbers, $MCP fields and keys inside values, with notes.

    Inside a tool argument, `key=${ref` completes the reference the same
    way; the `$` after the brace may be left out, as `${.nextCursor}`.
    """
    prefix, ref, added = "", text, 0
    if not text.startswith("$") and (at := _open_reference(text)) >= 0:
        prefix, ref = text[:at + 2], text[at + 2:]
        if not ref.startswith("$"):
            ref, added = "$" + ref, 1
    pairs = value_source(ref) if value_source is not None else []
    return _with_notes(rl, {prefix + word[added:]: note for word, note in pairs})


def _with_notes(rl: ReadlineModule, notes: dict[str, str]) -> list[str]:
    """The words, to be listed each with its note when Tab shows them."""
    hook = getattr(rl, "set_completion_display_matches_hook", None)
    if hook is not None:
        hook(partial(_show_notes, rl, notes) if notes else None)
    return sorted(notes)


def help_words() -> dict[str, str]:
    """What /help takes besides commands and tools, each with a note."""
    return {**{t.name: t.summary for t in TOPICS.values()}, INDEX: "what each topic covers", ALL: "every command, one per line"}


def _help_matches(rl: ReadlineModule, state: CompletionState, before: list[str], text: str, idx: int) -> list[str]:
    """/help: the topics first; commands and tools once a letter is typed; then a command's subcommands."""
    if len(before) == 1:
        if text.startswith("-"):
            from .cli import options

            return sorted(n for o in options() for n in o.names if n.startswith(text))
        if text:
            return sorted(w for w in _pool(commands.Arg.HELP, state) if w.startswith(text))
        return _with_notes(rl, help_words()) if idx == 0 else sorted(help_words())
    if before[1] == "topic":
        return sorted(w for w in help_words() if w.startswith(text))
    cmd = commands.resolve(before[1]) if len(before) == 2 else None
    if cmd is None:
        return []
    if cmd.arg == commands.Arg.TOOL:
        return sorted(w for w in state.tool_names if w.startswith(text))
    return sorted(w for w in cmd.subcommands if w.startswith(text))


def _show_notes(rl: ReadlineModule, notes: dict[str, str], substitution: str, matches: list[str],
                longest: int) -> None:
    """List the matches with what each holds, then draw the prompt and line again."""
    import sys

    from .color import dim

    print()
    for m in matches:
        print(f"  {m:<{longest}}  {dim(notes.get(m, ''))}")
    sys.stdout.write("mcp> " + rl.get_line_buffer())
    sys.stdout.flush()


_LOG_LEVELS = ["debug", "info", "notice", "warning", "error", "critical", "alert", "emergency"]


def _pool(arg: commands.Arg, state: CompletionState) -> Collection[str]:
    match arg:
        case commands.Arg.TOOL:
            return state.tool_names
        case commands.Arg.PROMPT:
            return state.prompt_names
        case commands.Arg.RESOURCE:
            return state.resource_uris
        case commands.Arg.RESOURCE_TARGET:
            return state.resource_targets
        case commands.Arg.HELP:
            return state.all_first_words | set(help_words())
        case commands.Arg.LEVEL:
            return _LOG_LEVELS
        case commands.Arg.METHOD:
            return _ALL_CLIENT_METHODS
        case commands.Arg.APP:
            return state.app_targets
        case commands.Arg.EVENT:
            return state.events
        case commands.Arg.SKILL:
            return state.skill_targets
        case _:
            return []


def _arg_matches(cmd: type[commands.Command], state: CompletionState, text: str) -> list[str]:
    matches = sorted(m for m in {*_pool(cmd.arg, state), *cmd.words} if m.startswith(text))
    if len(matches) == 1 and (then := cmd.word_args.get(matches[0])):
        # `/app sav<Tab>` with one app goes straight to `/app save that_app `.  The
        # space is ours: Python's readline appends none, and a file name comes next.
        following = sorted(set(_pool(then, state)))
        if len(following) == 1:
            return [f"{matches[0]} {following[0]} "]
    return matches


def _word_arg_matches(cmd: type[commands.Command], state: CompletionState, args: list[str], text: str) -> list[str]:
    """Complete the argument after a subcommand word, skipping its -flags."""
    then = cmd.word_args.get(args[0])
    if then is commands.Arg.EVENT and (event := next((state.events[a] for a in args[1:] if a in state.events), None)):
        return event.matches(text) if args[0] == "subscribe" else []
    if then is None or any(not a.startswith("-") for a in args[1:]):
        return []
    return sorted(m for m in set(_pool(then, state)) if m.startswith(text))


_ALL_CLIENT_METHODS = frozenset().union(
    *(s.client_requests | s.client_notifications for s in versions.SPECS.values())
)


def make_completer(state: CompletionState):  # noqa: ANN201
    """Return a readline completer function with closure over completion state."""
    # Value matches are worked out once per Tab, for idx 0, not again for each match.
    _last_values: list[str] = []

    def completer(text: str, idx: int) -> str | None:
        rl = _get_readline()
        if rl is None:
            return None
        buf = rl.get_line_buffer()
        begin = rl.get_begidx()
        before = buf[:begin].split()

        if idx == 0:
            hook = getattr(rl, "set_completion_display_matches_hook", None)
            if hook is not None:
                hook(None)  # only `$` words and help topics get the listing with notes
        values = text.startswith("$") or _open_reference(text) >= 0
        if values:
            matches = _value_matches(rl, text) if idx == 0 else _last_values
        elif begin == 0 or not before:
            matches = sorted(c for c in state.all_first_words if c.startswith(text))
        else:
            # An old name for a subcommand is never offered, but its argument still completes.
            before = [*commands.unalias(before[0]).split(), *before[1:]]
            first = before[0]
            cmd = commands.resolve(first)
            if cmd is not None:
                if cmd.arg == commands.Arg.HELP:
                    matches = _help_matches(rl, state, before, text, idx)
                elif len(before) == 1:
                    matches = _arg_matches(cmd, state, text)
                elif before[1] in cmd.word_args:
                    matches = _word_arg_matches(cmd, state, before[1:], text)
                elif cmd.arg == commands.Arg.PROMPT and before[1] in state.prompt_args:
                    matches = [a for a in state.prompt_args[before[1]] if a.startswith(text)]
                else:
                    matches = []
            elif first in state.tool_names:
                matches = _tool_arg_matches(state, first, text)
            else:
                matches = []

        if idx == 0 and values:
            _last_values[:] = matches
        return matches[idx] if idx < len(matches) else None

    return completer


def _tool_arg_matches(state: CompletionState, tool: str, text: str) -> list[str]:
    key = text.partition("=")[0]
    return ArgWords(state.tool_args.get(tool, []), {key: state.arg_enums.get(f"{tool}:{key}", [])}).matches(text)


def show_context_help(state: CompletionState) -> None:
    """Display context-sensitive help based on the current readline buffer."""
    rl = _get_readline()
    if rl is None:
        return
    from .helptext import show_context_help_for

    show_context_help_for(state, rl.get_line_buffer())


def _get_readline() -> ReadlineModule | None:
    """Return the best available readline module, or None.

    Preference order: gnureadline (always GNU) → readline (may be libedit).
    """
    try:
        # Beware: gnureadline installs a .so but no .py or .pyi, so `ty check` won't find it.
        # Thus we tell ty to not complain about something it's failing to handle, rather than being wrong.
        import gnureadline  # ty: ignore[import-not-found]
        return cast("ReadlineModule", gnureadline)
    except ImportError:
        pass
    try:
        import readline
        return cast("ReadlineModule", readline)
    except ImportError:
        return None


def _readline_is_libedit(rl: ReadlineModule) -> bool:
    """Return True if the readline module is backed by libedit/editline."""
    backend = getattr(rl, "backend", None)
    if backend is not None:
        return backend == "editline"
    doc = getattr(rl, "__doc__", "") or ""
    lib_ver = getattr(rl, "_READLINE_LIBRARY_VERSION", "") or ""
    return "libedit" in doc or "EditLine" in lib_ver


def readline_info() -> tuple[str, str]:
    """Return (name, version) for the active readline library.

    Name is 'libedit' or 'readline'.  Version is a 'major.minor' string, or
    'unknown' if no version information is available.
    """
    rl = _get_readline()
    if rl is None:
        return ("readline", "unknown")

    lib_ver = getattr(rl, "_READLINE_LIBRARY_VERSION", "") or ""
    ver_int = getattr(rl, "_READLINE_VERSION", None)

    is_libedit = _readline_is_libedit(rl)
    name = "libedit" if is_libedit else "readline"

    # _READLINE_LIBRARY_VERSION is e.g. "8.2" for GNU readline but
    # "EditLine wrapper" for libedit, so fall back to decoding the integer.
    import re

    if re.match(r"^\d+\.\d+", lib_ver):
        version = lib_ver
    elif ver_int is not None:
        version = f"{ver_int >> 8}.{ver_int & 0xFF}"
    else:
        version = "unknown"

    return (name, version)


@contextmanager
def suspend_completion() -> Generator[None]:
    """Turn tab-completion off while the user answers a server's question."""
    rl = _get_readline()
    if rl is None:
        yield
        return
    get = getattr(rl, "get_completer", None)
    previous = get() if get else None
    rl.set_completer(None)
    try:
        yield
    finally:
        rl.set_completer(previous)


def current_input() -> str:
    """Return what has been typed at the open prompt."""
    rl = _get_readline()
    return rl.get_line_buffer() if rl is not None else ""


def schedule_restore_input(text: str) -> None:
    """Pre-fill the readline buffer with text on the next prompt.

    Called after the F1/Esc-h help macro to restore the line that was
    submitted as '/help <text>', and after Ctrl-Z and `fg`.
    """
    rl = _get_readline()
    if rl is None:
        return
    # libedit historically lacks set_pre_input_hook; probe defensively even
    # though the protocol declares it.
    set_hook = getattr(rl, "set_pre_input_hook", None)
    if set_hook is None:
        return

    def _hook() -> None:
        rl.set_pre_input_hook(None)
        rl.insert_text(text)
        rl.redisplay()

    set_hook(_hook)


def setup_readline(state: CompletionState) -> bool:
    """Configure readline with completion and help keybindings.

    Returns True if readline was successfully configured.
    """
    import sys

    rl = _get_readline()
    if rl is None:
        return False

    rl.set_completer(make_completer(state))
    rl.set_completer_delims(" ")

    is_libedit = _readline_is_libedit(rl)

    # Tab completion binding syntax differs between GNU readline and libedit.
    if is_libedit:
        rl.parse_and_bind("bind ^I rl_complete")
    else:
        rl.parse_and_bind("tab: complete")

    # F1 and Esc-h: context-sensitive help.
    # Macro: go-to-start, insert "/help ", submit.  Prepending rather than
    # kill/yank avoids kill-ring contamination: \C-k on an empty line does
    # not update the kill ring, so a subsequent \C-y would yank stale content
    # from a previous F1 press forever.  With prepend, an empty buffer yields
    # "/help " with empty rest, which correctly falls through to general help.
    # Only bind when stdin is a TTY — macro bindings emit errors to stderr
    # when there is no terminal.
    # libedit macro bindings corrupt key state (binding \eH/\eOP makes the
    # letter 'e' unenterable), so skip them on libedit entirely.
    if sys.stdin.isatty() and not is_libedit:
        macro = r'"\C-a/help \C-m"'
        rl.parse_and_bind(r'"\eh": ' + macro)     # Esc-h
        rl.parse_and_bind(r'"\eOP": ' + macro)    # F1 (xterm/VT220)
        rl.parse_and_bind(r'"\e[11~": ' + macro)  # F1 alternate

    return True
