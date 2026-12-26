# Architecture

Each module's docstring states its own design; read it before editing the
module.  This file is the map and the parts that span modules.

## Module map

```
src/mcp_test_driver/
  cli.py         argparse entry point; non-interactive modes (--check, --exec, ...)
  repl.py        the interactive loop, SessionCache (lists), task following
  commands/      builtin /commands: base.py (Command, grammar, registry), one module per area
  completion.py  readline tab-completion, help keybindings, ReadlineModule Protocol
  lineinput.py   the terminal: read_line(), keys(); across Ctrl-Z and fg
  helptext.py    /help: overview, topics, commands, tools, search
  topics.py      the help topics commands are grouped in
  protocol.py    McpSession: receive loop, per-revision framing, MRTR, dispatch
  events.py      the Events extension, for /event: subscriptions, their limits, sampling
  subscriptions.py  subscriptions/listen requests, for /listen and /resource subscribe
  negotiate.py   era and revision selection; fallback to initialize, then HTTP+SSE
  versions.py    registry of spec revisions: methods, capabilities, features
  messages.py    JSON-RPC message shapes; classify() and batch expansion
  transport/     stdio, Streamable HTTP, HTTP+SSE, SSE parser, x-mcp-header
  handlers.py    registry of client-side handlers for server requests (roots/list, ...)
  interactive.py elicitation and sampling handlers (interactive and automatic)
  tasks.py       tasks: 2025-11-25 core and the 2026 extension
  checks.py      passive conformance checks -> findings
  probe.py       active probes and the /check suite
  diagnostics.py Finding, DiagnosticLog, print_findings
  report.py      the connection report (start-up, /info)
  features.py    what the server offers, per facility, for /features and the report
  render.py      rendering results and content blocks, sanitized
  sanitize.py    sanitize() / safe_json() for all server-supplied text
  fetch.py       narrow fetcher for server-supplied URLs (JSON documents, icon bytes)
  net.py         proxy selection, TLS trust, DNS pinning; the only builder of HTTP clients
  cards.py       Server Cards and AI Catalogs: checks and the /server-card, --server-card report
  links.py       Link headers and HTML <link> elements, for the draft ways to find a catalog
  icons.py       icon lint (type and size from the bytes, origin) and same-origin loading
  tracelog.py    the trace history: recent messages kept whole and numbered, for /trace list|show|save
  skillfiles.py  skills as directories: naming them, and safe local paths for their files
  results.py     a result split into numbered blocks, their safe file names, manifest and zip
  pipes.py       sending a value to an outside command ($x | jq), its output sanitized
  values.py      numbered results, variables, `$` references and paths, the $MCP tree, hints and :keys
  provenance.py  writing new or replacement files, with provenance attributes (xdg, macOS quarantine)
  auth_diag.py   OAuth discovery (PRM, AS metadata) and its checks
  oauth.py       OAuth client: PKCE, CIMD/DCR, refresh, step-up
  tokencache.py  the opt-in refresh-token cache and the config that turns it on
  config.py      REPL settings from the same files: defaults and [server."URL"] / [server.stdio] blocks
  history.py     the opt-in history file of typed lines, one per server, kept private
  parse.py       key=value argument parsing for the REPL
  color.py       ANSI colour helpers
tests/           one test file per module; fakes/ and integration/ (see tests/AGENTS.md)
docs/specs/      vendored upstream schemas and conformance lists
scripts/         fetch-specs.sh, conformance-client.sh
site/            GitHub Pages: the OAuth client metadata document
```

## Message flow

1. A `Transport` (`transport/base.py` Protocol) sends and receives parsed
   JSON-RPC messages.  It does not interpret them and holds no handlers.
2. `McpSession` (`protocol.py`) owns the receive loop.  It sends a
   request, then reads until the response with that ID arrives.  On the
   way, `messages.classify()` sorts each message:
   - notification: listeners (display, cache invalidation, diagnostics);
   - server request: the `handlers.py` registry, whose answer is sent back;
   - stray response: reported as a finding, never handed to another caller.
3. `checks.py` inspects what passes through and records findings in the
   session's `DiagnosticLog`; `render.py` prints results.
4. Before each prompt, `Repl.before_prompt()` drains idle-time messages,
   refreshes lists marked stale by `list_changed`, and prints new findings.

Request IDs are monotonic across reconnects and skip IDs the user chose
in `/raw`.  IDs of requests abandoned by Ctrl-C or a timeout are kept, so
late replies are dropped quietly.

### Requests that stay open

`subscriptions/listen` is answered only when it ends, and carries
notifications until then.  An `OpenRequest` (`protocol.py`) stands for
one: `open_request()` sends it, the receive loop routes its notifications
to it by the ID in `_meta`, and `stop_request()` ends it.  However it ends
(a response, the server's `notifications/cancelled`, a closed stream, a
lost connection, `/reconnect`), its `on_end()` runs, so no subscription
ends silently.

Over HTTP each has a stream of its own, which the transport treats
differently (`HttpTransport.open_ended`): silence is not a timeout, the
size limit is per event, a dead stream of another request does not wait
for it, and Ctrl-C or a timeout elsewhere leaves it open.

An `events/stream` request goes further, since a server may send events
faster than anyone reads: over HTTP the reader thread hands each message
to the request's `intake()` before it reaches the transport's queue, which
has no bound.  `events.Subscription` counts it, and queues it if the
limits and the sampling allow; when a limit ends the subscription the
reader closes the stream at once.  `EventHub` (`Repl.events`) polls,
shows and reports on the main thread, before a prompt or in
`/event watch` ([decision 0029](../decisions/0029-event-limits-are-announced.md)).

`/event watch` takes single keys through `lineinput.keys()`, which changes
the terminal's mode and always puts it back: at the end, on Ctrl-Z, and
around a prompt that a server's request opens.
`McpSession.while_waiting` lets a key stop a request that is under way.

One handler serves both eras: handshake-era server requests and the
`inputRequests` of a 2026-07-28 `InputRequiredResult` (MRTR) go through
the same registry.  The registry also derives the client capabilities the
driver declares.

## The terminal and a stdio server

A stdio server has a session and a pseudo-terminal of its own, so Ctrl-C
cancels our request and never reaches the server.  `transport/terminal.py`
shows what the server writes there and, when it asks something, as ssh
does for a password, passes keys to it until it has the answer
([decision 0030](../decisions/0030-stdio-server-has-its-own-terminal.md)).

## Threads

Reader threads exist for stdio stderr and for each open SSE stream.  They
parse and queue, nothing else; the main thread takes items off the queue
and is the only one that prints, so output never lands inside the readline
prompt ([decision 0005](../decisions/0005-main-thread-prints.md)).
A thread that outlives the call that made it first calls
`lineinput.leave_job_signals_to_main()`, so that `fg` wakes the prompt.

## Commands

Every builtin command and subcommand is a class in `commands/`
([decision 0021](../decisions/0021-shared-command-behaviour.md)).  The
class keywords name it and place it (`name`, `parent`, `group`,
`summary`, `alias`, `hidden_alias`); the body declares its `Param`s and
`Flag`s and implements `run()`.  `commands/base.py` checks the
declaration when the class is created, registers it, and derives from it
the dispatch, the parsing of its words, its usage text, `/help` and Tab
completion.  A handler raises `UsageError` or `CommandError` instead of
printing; the REPL prints them and counts the failure, so `--exec` exits
1.  Shared behaviour lives in base classes with a final `run()`:
`OnOffCommand` (settings), `SaveCommand` (`commands/saving.py`: writing
server content to files) and `ViewCommand`/`ListCommand` (gather
JSON-shaped data in `provide()`, print it in `render()`).  A line that does not start with `/` is a tool call.  Tool names are
displayed through `display_tool_name()`, which strips the `/` prefix, so
a server cannot shadow a builtin; the server's real name is kept for the
call.

## Readline

`gnureadline` is preferred; stdlib `readline` may be libedit (macOS),
which binds keys differently and may lack `set_pre_input_hook`.
`completion.py` handles both: keep its branches and `getattr` guards (see
the `ReadlineModule` docstring).  Interactive prompts for elicitation and
sampling switch the completer off while they run.

## Outbound HTTP

MCP transports, metadata fetches and OAuth all build clients with
`net.HttpClient` from the session's `NetConfig`, so proxy and CA settings
apply everywhere ([decision 0006](../decisions/0006-one-http-client.md)).
