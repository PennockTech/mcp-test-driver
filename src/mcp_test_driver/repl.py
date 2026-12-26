# Copyright 2026 Phil Pennock — see LICENSE file.

"""Interactive REPL for exercising an MCP server."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from . import commands
from .color import bold, colour_json, dim, red
from .completion import (
    CompletionState,
    readline_info,
    setup_readline,
)
from .diagnostics import Level, print_findings
from .events import EventHub
from .fetch import JsonFetcher
from .helptext import asks_for_help, show_command_help, text_width, unknown_command, unknown_tool
from .lineinput import read_line
from .net import NetConfig
from .parse import parse_args
from .protocol import McpError, RequestCancelled
from .render import render_error, render_response
from .report import resume_line
from .sanitize import safe_json, sanitize
from .tracelog import HISTORY
from .values import RefError, Result, Values, expand
from .transport import AuthRequiredError, SessionExpiredError, TransportError
from .transport.params import param_headers
from .versions import Feature

if TYPE_CHECKING:
    from .cards import CardReport
    from .history import HistoryFile
    from .protocol import McpSession

# Lists the REPL caches: kind → (method, result key, capability that advertises it).
LISTS: dict[str, tuple[str, str, str]] = {
    "tools": ("tools/list", "tools", "tools"),
    "resources": ("resources/list", "resources", "resources"),
    "templates": ("resources/templates/list", "resourceTemplates", "resources"),
    "prompts": ("prompts/list", "prompts", "prompts"),
}

_LIST_CHANGED = {
    "notifications/tools/list_changed": ("tools",),
    "notifications/resources/list_changed": ("resources", "templates"),
    "notifications/prompts/list_changed": ("prompts",),
}


@dataclass
class SessionCache:
    """Server lists, fetched lazily and refreshed on list_changed."""

    lists: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    stale: set[str] = field(default_factory=set)
    completion: CompletionState = field(default_factory=CompletionState)
    # What fetching had to say (asked without the capability, a list that failed), kept
    # rather than printed so code that gathers data never prints; see flush_notes().
    notes: list[str] = field(default_factory=list)

    def flush_notes(self) -> None:
        for note in self.notes:
            print(note)
        self.notes.clear()

    @property
    def tools(self) -> list[dict[str, Any]]:
        return self.lists.get("tools", [])

    @property
    def resources(self) -> list[dict[str, Any]]:
        return self.lists.get("resources", [])

    @property
    def resource_templates(self) -> list[dict[str, Any]]:
        return self.lists.get("templates", [])

    @property
    def prompts(self) -> list[dict[str, Any]]:
        return self.lists.get("prompts", [])

    def rebuild_completion(self) -> None:
        # From /skills and /event, not from these lists.
        skills, events = self.completion.skill_targets, self.completion.events
        self.completion = CompletionState.from_tools(
            self.tools, prompts=self.prompts, resources=self.resources
        )
        self.completion.skill_targets = skills
        self.completion.events = events

    @classmethod
    def build(cls, session: McpSession) -> SessionCache:
        cache = cls()
        cache.fetch_advertised(session)
        return cache

    def fetch_advertised(self, session: McpSession) -> None:
        """Fetch what the server advertises.  Tools are always tried: many
        servers forget the capability, and a tool-less REPL is no use."""
        caps = session.server_capabilities
        self.lists.clear()
        for kind, (_, _, cap) in LISTS.items():
            if kind == "tools" or cap in caps:
                self.fetch(session, kind, quiet=kind == "tools" and cap not in caps)
        self.stale.clear()
        self.rebuild_completion()
        self.flush_notes()

    def fetch(self, session: McpSession, kind: str, *, quiet: bool = False) -> list[dict[str, Any]]:
        method, key, cap = LISTS[kind]
        try:
            items = session.paginated_list(method, key)
        except (McpError, TransportError, ConnectionError) as e:
            if not quiet:
                self.notes.append(red(f"{method} failed: {e}"))
            items = []
        else:
            if cap not in session.server_capabilities and items:
                session.findings.violation(
                    f"{cap}-without-capability",
                    f"server answered {method} with {len(items)} item(s) but does not "
                    f"advertise the {cap!r} capability",
                    "basic/lifecycle#capability-negotiation",
                    level=Level.WARNING,
                )
        self.lists[kind] = items
        self.stale.discard(kind)
        return items

    def ensure(self, session: McpSession, kind: str) -> list[dict[str, Any]]:
        if kind in self.lists and kind not in self.stale:
            return self.lists[kind]
        cap = LISTS[kind][2]
        if kind not in self.lists and cap not in session.server_capabilities:
            self.notes.append(dim(f"Server does not advertise {cap!r}; asking anyway."))
        items = self.fetch(session, kind)
        self.rebuild_completion()
        return items


def resolve_ref(repl: Repl, text: str | Any) -> Any:
    from .values import resolve

    return resolve(repl, text)


def _home() -> str | None:
    try:
        return str(Path.home())
    except RuntimeError:
        return None  # no home directory to be had: ~/ is sent as typed


def show_node(repl: Repl, node: Any) -> None:
    """Print what a reference names: JSON for a value, a listing for $MCP and $MCP.RESULTS."""
    from .values import ResultsNode, Tree, plain, results_listing

    if isinstance(node, ResultsNode):
        for row in results_listing(repl):
            call = f"{sanitize(row['call'])}  " if row["call"] else ""
            print(f"  ${row['number']:<5} {call}{dim(row['summary'])}")
        return
    if isinstance(node, Tree):
        for key, desc in plain(node).items():
            print(f"  {node.name}.{key:<10} {dim(desc)}")
        return
    print(colour_json(safe_json(plain(node))))


def usage_text(cmd: type[commands.Command] | None) -> str:
    lines = cmd.usage_at(text_width() - len("Usage: ")).splitlines() if cmd is not None else []
    return "\n".join(["Usage: " + (lines[0] if lines else "")] + ["       " + line for line in lines[1:]])


class Repl:
    """Interactive REPL for MCP tool invocation."""

    def __init__(self, session: McpSession, *, cache: SessionCache | None = None, net: NetConfig | None = None) -> None:
        self.session = session
        # Settings for fetches the REPL makes itself (metadata, server cards, icons).
        self.net: NetConfig | None = net if net is not None else session.transport.net
        self._fetcher: JsonFetcher | None = None
        # The last /server-card report, so /icon can list the card's icons.
        self.server_card: CardReport | None = None
        self.prefer_ai_catalog = False  # --prefer-ai-catalog, for /server-card
        self.cache = cache if cache is not None else SessionCache.build(session)
        self.trace_enabled = session.transport.trace
        self.last_response: dict[str, Any] | None = None
        # Every response shown is a numbered result; variables name them (decision 0024).
        self.values = Values()
        self.values.results.handshake = lambda: (self.session.state.handshake, self.session.state.handshake_method)
        # The line after each result; only at an interactive prompt (see run()).
        self.hints = True
        self.interactive = False
        # The opt-in history file (decision 0025), read and written only by run().
        self.history: HistoryFile | None = None
        from .completion import set_home, set_value_source
        from .values import completions

        set_value_source(partial(completions, self))
        set_home(_home() if session.transport.kind == "stdio" else None)
        self.last_probe: list[Any] = []
        # Tool calls returning a task handle are followed to the result.
        self.follow_tasks = True
        # skills/list entries by URI, for digest checks.
        self.skills: dict[str, dict[str, Any]] = {}
        self.events = EventHub(session)
        # Commands that failed (transport or JSON-RPC errors), for --exec.
        self.failures = 0
        session.notification_listeners.append(self._on_notification)

    def fetcher(self) -> JsonFetcher:
        """One fetcher, and so one DNS pin table, for every fetch the REPL makes."""
        if self._fetcher is None:
            if self.net is None:
                self.net = NetConfig.from_env()
            self._fetcher = JsonFetcher(net=self.net)
        return self._fetcher

    def _on_notification(self, msg: dict[str, Any]) -> None:
        kinds = _LIST_CHANGED.get(str(msg.get("method")))
        if kinds:
            self.cache.stale.update(kinds)
        if msg.get("method") == "notifications/events/list_changed":
            self.events.forget()

    def banner(self) -> None:
        server_name = sanitize(str(self.session.server_info.get("name", "MCP server")))
        print()
        print(bold(f"mcp-test-driver — connected to {server_name}"))
        rl_name, rl_version = readline_info()
        rl_line = f"REPL using {rl_name} version {rl_version}."
        if rl_name == "libedit":
            rl_line += "  Warning: tab-completion and F1/Esc-h unavailable."
        print(dim(rl_line))
        print(dim('Type "/list" to see tools, "/help" for usage, Ctrl-D to exit.'))
        print(dim("  Tool args: key=val  key=[a b]  key={k: v}  or raw JSON object."))
        tab_hint = "Tab-completion is available."
        if rl_name != "libedit":
            tab_hint += "  F1 or Esc-h for context help."
        print(dim(tab_hint))
        print()

    def run(self) -> None:
        self.interactive = True
        self.banner()
        setup_readline(self.cache.completion)
        keeping = self.history is not None and self.history.load()
        try:
            while True:
                self.before_prompt()
                try:
                    typed = read_line("mcp> ", partial(resume_line, self.session))
                except (EOFError, KeyboardInterrupt):
                    print()
                    break
                if keeping and typed[:1].isspace():
                    from .history import forget_last

                    forget_last()  # a leading space keeps a line out of the history file
                line = typed.lstrip()
                if line and not self.handle_line(line):
                    break
        finally:
            self.events.close()
            if keeping and self.history is not None:
                self.history.save()

    def before_prompt(self) -> None:
        """Show what arrived while idle, refresh stale lists, report findings."""
        try:
            self.session.pump()
        except TransportError as e:
            print(red(f"Transport error: {e}"))
        self.cache.flush_notes()
        if self.cache.stale:
            for kind in sorted(self.cache.stale):
                if kind in self.cache.lists:
                    self.cache.fetch(self.session, kind)
            self.cache.flush_notes()
            self.cache.stale.clear()
            self.cache.rebuild_completion()
            setup_readline(self.cache.completion)
            print(dim("(lists refreshed after list_changed)"))
        self.events.before_prompt()
        self.flush_findings()

    def flush_findings(self) -> None:
        """Print the findings not yet shown.  This happens before every prompt; a command calls
        it only when findings must come before something it prints last."""
        print_findings(self.session.findings.take_unshown())

    def handle_line(self, line: str) -> bool:
        """Run one input line.  Returns False if the REPL should exit."""
        line = commands.unalias(line)
        parts = line.split(None, 1)
        word = parts[0]
        rest = parts[1] if len(parts) > 1 else ""
        cmd = commands.resolve(word) if word.startswith(commands.BUILTIN_PREFIX) else None
        if cmd is None or cmd.name != "/trace":  # reading the history should not fill it
            HISTORY.comment(line)
        try:
            if self.pipe_line(line, word, rest, cmd):
                return True
            if word.startswith("$"):
                self.value_line(line)
                return True
            if word.startswith(commands.BUILTIN_PREFIX):
                if cmd is None:
                    raise commands.CommandError(unknown_command(word))
                return cmd.dispatch(self, rest) is not False
            self.invoke_tool(word, rest)
        except commands.UsageError as e:
            if (about := asks_for_help(cmd, rest)) is not None:
                show_command_help(about)
                return True
            self.failures += 1
            if str(e):
                print(red(str(e)))
            print(red(usage_text(e.command or cmd)))
        except commands.CommandError as e:
            self.failures += 1
            print(red(str(e)))
        except RefError as e:
            self.failures += 1
            print(red(str(e)))
        except RequestCancelled:
            self.failures += 1
        except SessionExpiredError as e:
            self.failures += 1
            print(red(f"{e}"))
        except AuthRequiredError as e:
            self.failures += 1
            self.session.last_www_authenticate = e.www_authenticate or None
            print(red(f"{e}"))
            print(dim("Run /auth discover to see what the server expects."))
        except TransportError as e:
            self.failures += 1
            print(red(f"Transport error: {e}"))
        except ConnectionError as e:
            self.failures += 1
            print(red(f"Connection lost: {e}"))
        except McpError as e:
            self.failures += 1
            render_error({"code": e.code, "message": e.message, "data": e.data})
        except ValueError as e:
            self.failures += 1
            print(red(f"Error: {e}"))
        except Exception as e:
            self.failures += 1
            print(red(f"Unexpected error: {type(e).__name__}: {sanitize(str(e))}"))
        return True

    def pipe_line(self, line: str, word: str, rest: str, cmd: type[commands.Command] | None) -> bool:
        """`$ref | cmd`, or a command that shows a value, piped: run it and return True.

        A `|` anywhere else (a tool's arguments, a command that cannot pipe) is left alone."""
        from . import pipes
        from .values import parse_ref, plain

        pipe = pipes.split(line)
        if pipe is None:
            return False
        left_rest = pipe.left.split(None, 1)[1] if " " in pipe.left else ""
        if not word.startswith("$") and (cmd is None or cmd.pipe_target(left_rest) is None):
            return False
        try:
            pipe = pipes.settle(pipe)
        except pipes.PipeError as e:
            raise commands.CommandError(str(e)) from e
        if word.startswith("$"):
            ref = parse_ref(pipe.left)
            value = plain(resolve_ref(self, ref))
            data = pipes.as_text(value) if ref.as_text else pipes.as_json(value)
        else:
            assert cmd is not None
            data = cmd.dispatch_pipe(self, left_rest)
        if not pipe.command:
            raise commands.CommandError("Name a command after |, as $ | jq .")
        status = pipes.run(data, pipe)
        if hint := pipes.pager_hint(pipe):
            print(dim(sanitize(hint)))
        if status:
            self.failures += 1
            print(red(f"Exited with status {status}: {sanitize(pipe.command)}"))
        return True

    def value_line(self, line: str) -> None:
        """A line that starts with `$`: `$name := REF` sets a variable; a reference alone shows it."""
        from .values import parse_ref

        line = line.strip()
        name, sep, source = line.partition(" := ")
        if sep:
            source = source.strip()
            self.values.assign(name[1:], resolve_ref(self, source), source)
            return
        ref = parse_ref(line)
        node = resolve_ref(self, ref)
        if ref.as_text:
            text = sanitize(str(node))
            print(text, end="" if text.endswith("\n") else "\n")
            return
        if ref.keys:
            from .commands.variables import render_keys
            from .values import keys_of

            render_keys(keys_of(node))
            return
        show_node(self, node)

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send a request whose reply the command shows, and return its result (or raise
        McpError).  The reply becomes the last response, for /result."""
        resp = self.session.send_request(method, params)
        self.remember(resp)
        return self.session.result_of(method, resp)

    def remember(self, resp: dict[str, Any]) -> Result:
        """Make a reply the last response, for /result, and the newest numbered result."""
        self.last_response = resp
        return self.values.results.add(resp)

    def show(self, resp: dict[str, Any]) -> None:
        """Show a reply in full; it becomes the last response, for /result."""
        result = self.remember(resp)
        if "error" in resp:
            self.failures += 1
        render_response(resp)
        self.show_hint(result)

    def show_hint(self, result: Result) -> None:
        """One dim line saying how to reach the result and what is in it."""
        import shutil
        import sys

        from .values import hint

        if self.hints and self.interactive and sys.stdout.isatty():
            print(dim(hint(result, shutil.get_terminal_size().columns)))

    def show_call(self, resp: dict[str, Any], tool: dict[str, Any] | None = None) -> None:
        """Show a tools/call response, following it if it is a task."""
        from .checks import check_tool_result
        from .tasks import follow, task_in

        handle = task_in(resp.get("result"))
        if handle is not None and self.follow_tasks:
            resp = follow(self.session, handle)
        self.show(resp)
        if tool is not None:
            check_tool_result(self.session.findings, self.session.spec, tool, resp.get("result"))

    def refresh_readline(self) -> None:
        setup_readline(self.cache.completion)

    def arguments(self, rest: str) -> dict[str, Any]:
        """`key=val ...` or a JSON object, with ~/ and ${ref} replaced: what a tool or an event type takes."""
        # ~/ is a home directory only where the server shares this machine: stdio.
        home = _home() if self.session.transport.kind == "stdio" else None
        expanded: list[str] = []
        try:
            arguments = parse_args(rest, home, expanded)
        except (json.JSONDecodeError, ValueError) as exc:
            raise commands.CommandError(f"Could not parse arguments: {exc}") from exc
        for key in expanded:
            print(dim(f"~/ is your home directory: {sanitize(key)}={sanitize(arguments[key])}"))
        return cast("dict[str, Any]", expand(self, arguments))

    def invoke_tool(self, name: str, rest: str) -> None:
        state = self.cache.completion
        if name not in state.tool_names:
            raise commands.CommandError(unknown_tool(name))
        arguments = self.arguments(rest)
        headers = None
        if self.session.transport.kind == "http" and self.session.spec.has(Feature.METHOD_HEADERS):
            headers = param_headers(state.tool_schemas.get(name, {}), arguments) or None
        resp = self.session.call_tool(state.real_tool_name(name), arguments, headers=headers)
        self.show_call(resp, tool=state.tool_defs.get(name))
