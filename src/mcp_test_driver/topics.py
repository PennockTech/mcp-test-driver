# Copyright 2026 Phil Pennock — see LICENSE file.

"""The help topics: the groups that commands belong to, and what each needs said besides them.

A command joins a topic with `group=`; its page (`/help results`), the
panels of a bare `/help` and the search take the commands from the
registry.  Only what no command declares is written here: the forms that
are not commands (tool calls, `$` references), which
`tests/test_helptext.py` runs.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Topic:
    name: str
    # A short sentence on what the topic covers: its line in `/help topics`, on its own page and in Tab.
    summary: str
    # Related topics, for "See also".
    see: tuple[str, ...]
    # What to show under the title in the panels, when commands are not the whole story.
    panel: str = ""
    # What can be typed that is not a command, each with what it does.  TOOL stands for a tool's name.
    forms: tuple[tuple[str, str], ...] = ()
    # Other names that open it, as `/help tools`; a real topic, tool or command wins.
    aliases: tuple[str, ...] = ()
    # Commands to show first; the rest follow in alphabetical order.
    lead: tuple[str, ...] = ()
    # Other words people may search for; never shown.
    also: str = ""

    def __post_init__(self) -> None:
        if not (self.summary[:1].isupper() and self.summary.endswith(".")):
            raise ValueError(f"help topic {self.name!r}: summary must be a short sentence saying what it covers")


# What `/help` takes for every command, where a topic's name would go.
ALL = "all"
# ... and for the list of the topics.
INDEX = "topics"

TOPICS: dict[str, Topic] = {t.name: t for t in (
    Topic(
        "calling", "Call the server's tools: arguments, listing them, tasks.",
        see=("results", "server"), aliases=("tools", "tool"),
        panel="TOOL key=val",
        forms=(
            ("TOOL", "call it with no arguments"),
            ("TOOL key=val", "a string, number or true/false; quote spaces as in a shell"),
            ("TOOL key=[a b]", 'a list; also ["hello world", foo, 42]'),
            ("TOOL key={k: v}", "an object, as {type: file, recursive: true}"),
            ('TOOL {"key": "val"}', "all the arguments as one JSON object"),
            ("TOOL key=${.id}", "a value from an earlier result (/help results)"),
            ("TOOL dir=${MCP.ENV.HOME}", "a variable from the driver's own environment, for any server"),
            ("TOOL repo=~/src", "stdio servers only: an unquoted ~/ is your home directory; Tab completes files"),
        ),
        lead=("/list",),
        also="tool arguments invoke run syntax boolean integer string list dict environment env home tilde",
    ),
    Topic(
        "results", "Look back at responses, and reuse values from them with $.",
        see=("calling", "protocol"), aliases=("variables",),
        panel="$  $3  $name  $ | jq .",
        forms=(
            ("$", "the latest result; every response gets a number"),
            ("$3  $-2", "result 3; the one before the latest"),
            ("$0", "the server's handshake response: $0.instructions:text shows its instructions"),
            ("$.items[0].name", "a value inside it; Tab completes the keys"),
            ("$:keys", "what is inside; also :length, :text and :raw (the whole response)"),
            ("$name := $", "keep it under a name"),
            ("$ | jq .", "pipe it to a command"),
            ("$ |! less", "pipe it to a pager, which gets the terminal"),
            ("TOOL key=${.id}", "send part of it to a tool"),
        ),
        lead=("/result", "/var", "/let"),
        also="list all so far response answer output previous earlier variable reference pipe next page "
             "handshake initialize instructions capabilities block number numbering zero index",
    ),
    Topic("resources", "Read, save and watch resources; also skills and apps.",
          see=("prompts", "results"),
          lead=("/resource", "/read", "/templates", "/subscribe", "/unsubscribe"), also="file uri watch"),
    Topic("prompts", "List and fetch the server's prompts; complete arguments.",
          see=("calling", "resources"), lead=("/prompts", "/prompt")),
    Topic("server", "See what the server is and offers; ping it, listen to it.",
          see=("checks", "client"), lead=("/info", "/features", "/discover", "/server-card", "/icon", "/ping")),
    Topic("checks", "Test how the server behaves, and list the problems found.",
          see=("server", "protocol"), aliases=("diagnostics",), lead=("/check", "/probe", "/matrix"),
          also="conformance diagnose problem error warning"),
    Topic("client", "Choose which capabilities we declare to the server.",
          see=("server", "session"), aliases=("capabilities",),
          lead=("/client", "/roots", "/sampling", "/elicitation"), also="capability"),
    Topic("protocol", "Trace the JSON-RPC traffic, and send your own messages.",
          see=("results", "checks"), lead=("/trace", "/send", "/notify", "/raw"),
          also="message wire debug"),
    Topic("session", "Log in, reconnect, refresh the lists, leave.",
          see=("client", "cli"), lead=("/auth", "/reconnect")),
    # Its options come from the argument parser (cli.options), not from here.
    Topic("cli", "See the options that mcp-test-driver itself starts with.",
          see=("session", "client"), panel="mcp-test-driver [options] TARGET", aliases=("options", "option", "flags"),
          also="command line argument start"),
)}


def find_topic(name: str) -> Topic | None:
    """A topic by its name or another name for it, in any case."""
    name = name.lower()
    return TOPICS.get(name) or next((t for t in TOPICS.values() if name in t.aliases), None)
