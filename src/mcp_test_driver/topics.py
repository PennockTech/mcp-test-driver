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
    summary: str
    # What to show under the title in the panels, when commands are not the whole story.
    panel: str = ""
    # What can be typed that is not a command, each with what it does.  TOOL stands for a tool's name.
    forms: tuple[tuple[str, str], ...] = ()
    # Commands to show first; the rest follow in alphabetical order.
    lead: tuple[str, ...] = ()
    # Other words people may search for; never shown.
    also: str = ""


# What `/help` takes for every command, where a topic's name would go.
ALL = "all"

TOPICS: dict[str, Topic] = {t.name: t for t in (
    Topic(
        "calling", "call the server's tools",
        panel="TOOL key=val",
        forms=(
            ("TOOL", "call it with no arguments"),
            ("TOOL key=val", "a string, number or true/false; quote spaces as in a shell"),
            ("TOOL key=[a b]", 'a list; also ["hello world", foo, 42]'),
            ("TOOL key={k: v}", "an object, as {type: file, recursive: true}"),
            ('TOOL {"key": "val"}', "all the arguments as one JSON object"),
            ("TOOL key=${.id}", "a value from an earlier result (/help results)"),
        ),
        lead=("/list",),
        also="tool arguments invoke run syntax boolean integer string list dict",
    ),
    Topic(
        "results", "every response gets a number; use it again by name",
        panel="$  $3  $name  $ | jq .",
        forms=(
            ("$", "the latest result"),
            ("$3  $-2", "result 3; the one before the latest"),
            ("$.items[0].name", "a value inside it; Tab completes the keys"),
            ("$:keys", "what is inside; also :length, :text and :raw (the whole response)"),
            ("$name := $", "keep it under a name"),
            ("$ | jq .", "pipe it to a command; |! instead of | for a pager"),
            ("TOOL key=${.id}", "send part of it to a tool"),
        ),
        lead=("/result", "/var", "/let"),
        also="list all so far response answer output previous earlier variable reference pipe next page",
    ),
    Topic("resources", "read, save and watch what the server publishes",
          lead=("/resource", "/read", "/templates", "/subscribe", "/unsubscribe"), also="file uri watch"),
    Topic("prompts", "the server's prompt templates", lead=("/prompts", "/prompt")),
    Topic("server", "what the server is and offers", lead=("/info", "/features", "/discover", "/server-card", "/icon", "/ping")),
    Topic("checks", "test how the server behaves", lead=("/check", "/probe", "/matrix"),
          also="conformance diagnose problem error warning"),
    Topic("client", "what we tell the server we can do", lead=("/client", "/roots", "/sampling", "/elicitation"), also="capability"),
    Topic("protocol", "see the JSON-RPC traffic, and send your own", lead=("/trace", "/send", "/notify", "/raw"),
          also="message wire debug"),
    Topic("session", "log in, reconnect, leave", lead=("/auth", "/reconnect")),
)}
