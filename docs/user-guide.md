# User guide

What the [README](../README.md) leaves out.  For the full list of
options run `mcp-test-driver --help`, or `/help cli` at the prompt; for
commands, `/help` at the prompt: it names the commands in each topic,
`/help topics` says what the topics cover, `/help <topic|command|tool>`
says more, and any other words are searched for (`/help save image`).
This guide explains behaviour, not syntax.

## Calling things

A line that does not start with `/` is a tool call: the tool's name, then
`key=value` arguments (values may be JSON lists or objects), or one JSON
object.  Builtin commands start with `/`; a leading `/` is stripped from
tool names, so a server cannot shadow a builtin.

Lists the server does not advertise are still fetched on demand, with a
note.  Capability changes you make at the prompt reach a handshake-era
server after `/reconnect`.

`/resource subscribe <uri>` asks to be told when a resource changes,
until `/resource unsubscribe <uri>`; on a 2026-07-28 server it holds a
`subscriptions/listen` request open for that.  Each update is shown
before the next prompt, or live while `/listen` runs.  If the server ends
the subscription, or the connection goes, the driver says so.  The
subscription is not opened again by itself.

After Ctrl-Z and `fg`, a line above the prompt says which session this
is.  It shows what was known before the stop, without asking the server,
and the time since connecting includes the time stopped.  It leaves out
the URL's query and a stdio command's arguments, which may hold a
credential.

Ctrl-C cancels the request under way and gives the prompt back; a stdio
server is told of the cancellation and goes on running.  At the prompt
Ctrl-C ends the session.

A stdio server has a terminal of its own, apart from yours.  If it asks
for something there, as `ssh` does for a password, the question is shown
and what you type goes to the server until it has its answer.  The
request's timeout waits for you.  Ctrl-C still comes back to the driver.
Other lines the server writes there are marked `[server terminal]`.

## Results and variables

Every response shown at the prompt is a numbered result, and a dim line
after it says how to reach it and what is in it:

```
mcp> unicode_search query=LEFTWARD
…
→ $1  {results: list[168] of {character, name, hex, …}, count: 168, total: 168}  · $1:keys
mcp> $leftwards := $
mcp> $leftwards.results[0].name
"BLACK LEFTWARDS BULLET"
```

- `$` is the latest result, `$3` result 3, `$-1` the newest and `$-2` the
  one before; `$MCP.LATEST` spells out `$`.  `$0` is the server's answer
  to the handshake, with its instructions and capabilities
  (`$0.instructions:text`, or `/info instructions`); it is kept for the session, and `$1` is the
  first response after it.  Use numbers in scripts:
  "latest" moves when replies arrive between lines.
- Every number the driver shows or takes counts from 0, as `[0]` does:
  results, content blocks (and the `00-` file names `/result save
  all:dir` gives them), `/trace` messages, `/icon` and the choices of an
  elicitation form.  A negative number counts back from the newest or
  last, so `-1` is always the last one.
- A result's value is the JSON inside it: its `structuredContent`, else
  the JSON in its only text block, else the result itself.  `:raw` after
  a result is the JSON-RPC response it came in (`$3:raw`).
- Paths go inside: `.key`, `[0]`, `[-1]`, `[*]` (every item), and
  `["any key"]`.  `:keys` lists what is inside, each key with its type
  and size; Tab completes keys and shows the same.  `:length` counts the
  items of a list, the keys of an object or the characters of a string:
  `$leftwards.results:length`.
- `$name := $ref` keeps something under a name; `/var` lists, shows,
  unsets and saves variables.  Names starting with "mcp" are reserved.
- `$MCP` is what the driver knows, read-only: `$MCP` alone lists its
  fields.
- `/result list` lists every result kept so far, with the call each
  answered and its shape, as `$MCP.RESULTS` does.  `/result`, `/result
  show`, `/result blocks` and `/result save` take a result first
  (`/result show $3 1`, block 1 of `$3`, counting from 0); without one they mean the last response.
- In a tool line, `${ref}` sends what a reference names: `unicode_search
  query=LEFTWARD cursor=${.nextCursor}` asks for the next page, and
  `item=${x.items[0]}` sends the object itself, not its text.  Inside
  longer text the value is spliced in.  Only the braced form expands;
  write `$${` for a literal `${`.
- The driver's own environment is `$MCP.ENV`, one variable at a time:
  `dir=${MCP.ENV.HOME}` sends your home directory to any server.
  `$MCP.ENV` by itself lists the names, never the values, since the
  environment can hold secrets.  For a stdio server, which runs on
  this machine, an unquoted value starting `~/` has the `~` replaced
  by your home directory, as a shell would (`repo=~/.personal`), and a
  dim line shows what was sent; Tab after `~/` completes file names.  Quote it (`repo="~/x"`) to send it as
  typed; `~user/`, bare `$HOME` and HTTP servers are never expanded
  (decision 0028).
- The hint shows only at an interactive prompt; `/hints off` hides it.

To query with a real tool, pipe a value to it: `$leftwards | jq -r
'.results[].name'`.  The command gets the value as JSON and runs under
`/bin/sh`; what it prints is cleaned of escape sequences, as server text
is.  A pager needs the terminal, so pipe to it with `|!` (`$ |! less -R`,
`$ |! jless`); write the `|!` at the first pipe or the last one, where the
pager is (`$ | jq -r '.results[].name' |! less`); its errors are still
cleaned.  `$x.message:text` shows a string as its text, with real line
breaks and no quotes, and `$x.message:text | grep foo` sends the text
rather than JSON.  `/var show`, `/result` and
`/result show` can be piped too; `/result show $3 1 | file -` sends block
1's octets.  Ctrl-Z and `fg` stop and resume the pager with the REPL.

### Settings per server

The config files that turn on the token cache (see "Staying logged in
between runs") also hold settings for the prompt, and blocks that change
them for some servers:

```toml
hints = true                  # the line after each result
result_value = "json"         # or "envelope": $ is the whole result

[history]
enabled = true                # keep typed lines between runs
size = 2000

[server."https://*.mcp.example.org/"]
result_value = "envelope"
history.shared = "example"    # these servers share one history

[server.stdio]                # every stdio server
hints = false
```

A URL block applies when the scheme and host match (`*` is one or more
whole labels), its port if it names one, and its path as a prefix.  A
later block, or one in a nearer file, wins.  Every block is checked even
when it does not apply, and a bad value stops the run.

The history file keeps what you type, one file per server, under
`~/.local/state/mcp-test-driver/history/` (or `$XDG_STATE_HOME`),
readable only by you; Up then recalls last time's calls.  Start a line
with a space to keep it out, as you would a token.  `--history-file FILE`
uses that file for one run, and `--no-history` keeps nothing.

## Protocol eras and revisions

MCP has two eras: the `initialize` handshake (2024-11-05 to 2025-11-25)
and the stateless protocol (2026-07-28 onwards), where every request
carries its protocol version and capabilities in `_meta`.

By default the driver acts as the spec's dual-era client.  It probes with
`server/discover`, stays stateless if the server understands, and
otherwise falls back to `initialize`.  The start-up report (`/info`)
shows what was tried and why.  Its "Features" line names what the
server offers; `/features` gives one line per facility (tools, apps,
skills, tasks, logging, icons, ...) with the commands that explore it,
from what is already known, without sending anything.  The report
shows the first lines of the server's instructions; `/info
instructions` shows them all, and can be piped (`/info instructions |
grep -i auth`).  After `/reconnect`, a dim line says if the
instructions or capabilities changed.

- `--era handshake` skips the probe; `--era stateless` refuses
  handshake-era servers.
- `--protocol-version REV` offers or requests a specific revision, and a
  known revision also selects its era: `--protocol-version 2025-06-18`
  goes straight to `initialize`.  An explicit `--era` wins.
- The revision sets defaults only.  `/ping` and other methods a revision
  removed are still sent if you ask, with a note.  `/loglevel` sets the
  per-request log level in the stateless era; `/loglevel <level> --rpc`
  sends `logging/setLevel` regardless.

## Findings

While you work, the driver notes anything worth knowing.  New findings
print before each prompt; `/findings` lists them all.

- **violation**: breaks a requirement of the revision the server claims
  (malformed tool schemas, duplicate tool names, unmatched response IDs,
  JSON-RPC batches outside 2025-03-26, ...).
- **beyond-claimed**: a feature from a later revision, seen while the
  server claims an older one.  Useful to know, not wrong.
- **deprecated**: a feature deprecated at the claimed revision.
- **note**: everything else, such as your sending a method the revision
  lacks.

## Probes and checks

The negotiated revision says what a server *claims*; these find out what
it *does*.

- `/probe` (`--probe`) sends targeted requests, such as `server/discover`
  to a handshake-era server, `ping` to a stateless one, methods without
  their capability, a JSON-RPC batch, the HTTP GET stream.  `/matrix`
  lays the results out as claimed versus observed.
- `/probe versions` (`--probe-versions`) reconnects offering each known
  revision and reports what the server negotiates, which also reveals
  dual-era servers.
- `/check` (`--check`) runs conformance checks: list results, completion,
  caching fields, error codes for unknown methods, unknown tools, missing
  resources and malformed JSON, and over HTTP whether a bad
  `MCP-Protocol-Version`, a mismatched `Mcp-Method` and a foreign `Origin`
  are rejected.  Check IDs follow the official conformance suite's
  scenario names where they test the same thing.

Probes never call the server's own tools; the only tool call names a tool
that does not exist.

For CI, `--check --json` prints one JSON document (protocol, server,
checks, findings) and exits 1 on failures, 2 if the server is
unreachable.  `-c LINE` (repeatable) runs any REPL lines and exits 1 if
one failed.

## Client capabilities

All are off until you enable them, so the server sees only what you
chose.  `/client` shows what is being sent.

- **Roots** (`--roots[=PATH]`, `/roots`): advertises directories as
  relevant.  It is a hint; it grants no access.  Paths are made
  canonical, and added roots must be under the base path.
- **Elicitation** (`--elicitation`, `/elicitation on`): the driver asks
  you.  Form mode walks the requested schema field by field.  URL mode
  shows the URL and its host and asks for consent; it never opens a
  browser.  `!decline` or `!cancel` at any prompt ends with that action.
  `--elicitation-auto` accepts forms with the schema's defaults, for
  scripted runs.
- **Sampling** (`--sampling`, `/sampling on`): you play the model.  The
  server's messages, system prompt and offered tools are shown; type the
  reply, `!json {...}` for a complete result such as a `tool_use` block,
  or `!decline`.
- **Progress tokens** (`--progress`) and **OpenTelemetry**
  `traceparent` (`--otel`) are attached to requests on request.

In the stateless era the same handlers answer multi round-trip requests:
the driver fulfils an `input_required` result and retries the call.

## Events

A server with the Events extension can tell you when something happens.
`/event` lists the event types it offers, `/event describe <name>` shows
what one takes and holds, and `/event subscribe <name> key=val` starts
showing its events: a few before each prompt, or live in `/event watch`.
They come by push if the server offers it, else by polling, which happens
only before a prompt and during `/event watch`.

**There are limits, on purpose.**  The server decides how much it sends,
so the driver protects your terminal and memory:

| Limit | What happens over it |
|---|---|
| 10 events shown before a prompt, 20 a second in `/event watch` | the rest are counted, not shown |
| 1,000 events or 16 MiB waiting to be shown | more are dropped |
| 1 MiB for one event | it is dropped, and is a finding |
| 1024 octets of an event's data shown | the rest is cut; by push, `/trace show` has the whole message |

Whenever a limit leaves events out, a line says how many and which limit
it was, and `/event status` keeps the totals.  So this is a tool for
seeing what a server's events do.  **It is not one for connecting event
systems with:** use a client made for that, which may not drop events.

- `--sample=2%` (or `0.02%`) shows only that share of a busy event type.
  The first event is always shown, so that you see it works.  The rest
  are chosen by event ID, so the same events are kept each time.  The
  counts say `kept 3 of 412 received (sampling 2%)`.
- `--limit=EVENTS` and `--limit-size=SIZE` end the subscription after that
  much; by default there is no end.
- In `/event watch`, space pauses the display and space again goes on.
  Events wait meanwhile, up to the limits above, and are then shown at 20 a
  second.  Nothing is polled during a pause.  Any other character, Enter or Ctrl-C stops the watch, and the
  subscriptions stay.  `/event watch 30` stops by itself, paused or not.
- When a subscription ends, whoever ended it, the driver says why and
  gives the command that goes on from the last event, if the server gave
  a cursor.  It is not opened again by itself.

## Extensions

Extensions are off by default, as the spec asks.  `--extension ID` or
`/extension add ID` declares one; the start-up report lists the server's.

- **Tasks**, both generations.  `/task <tool>` calls a tool as a task
  and follows it to the end, polling at the server's interval and
  answering any input it asks for.  A plain tool call answered with a
  task handle is followed the same way.  Ctrl-C detaches; `/tasks`
  lists, gets, waits for, updates and cancels.
- **MCP Apps**: `/app` lists tools with a UI resource; `/app save`
  writes the HTML to a new file; `/app save -f` replaces an existing
  one.  It is never rendered in the terminal; open it in a sandboxed
  browser profile.  While saving, the traffic trace cuts each message
  past 200 octets, even with the trace limit off, since the full text
  is in the file.  Tab completes
  the app names, and fills in the only one when there is just one.
- **Icons**: icons in `serverInfo`, on tools, resources and prompts, and
  in a Server Card are checked against the schema and, for `data:`
  icons, against their own data.  `/icon` lists them and
  `/icon save [-f] <n> <file>` writes one to a new file (`-f` replaces
  an existing one); an `http(s)` icon is
  fetched only from the origin that named it.  Icons are never shown in
  the terminal.
- **Saved files** carry the usual "downloaded from" attributes where the
  filesystem keeps them (`user.xdg.origin.url` and friends on Linux,
  Where From and quarantine on macOS), so file managers show where they
  came from.  `/resource save [-f] <uri|name> <file>` writes any
  resource the same way: text as UTF-8, a blob decoded.  A
  name works when only one listed resource has it.  Every `save`
  subcommand works the same way: it writes a new file or directory,
  `-f` replaces existing files (or writes into an existing directory),
  and it ends with one line saying what it wrote and its size in
  octets.  No save command writes through a symlink: without `-f` it
  refuses, and with `-f` it replaces the link itself.  A save that
  writes nothing, or only some of a directory's files, counts as a
  failed line, so `--exec` exits 1.
- **Skills**: `/skills` lists them with their files; `/skills read`
  reads a file and checks it against the size and digest from the
  listing.  A skill is a directory: `/skills save <skill> <dir>` writes
  all its files under a new directory, and `/skills save
  <skill>/<path> <file>` writes one under any name.  Files that differ
  from the listing are still written, and flagged, so you can see what
  the server sent.
- **Structured output**: a tool with an `outputSchema` that returns no
  `structuredContent` is flagged.  If the `jsonschema` package is
  installed alongside (`uvx 'mcp-test-driver[validate]'`), the content
  is validated against the schema too.

## Raw protocol access

`/send` and `/notify` send any method with any params, framed for the
negotiated revision.  `/raw` sends text exactly as typed, valid or not.
`/meta` and `/header` set `_meta` fields and HTTP headers that stay on
every request.  `/result` shows the last response as raw JSON, and
`/result blocks` numbers its content blocks (text, images, audio,
embedded resources, `structuredContent`); `/result show` shows it again
as it was first shown, and `/result show <n>` only block n.  `/result save <n> <file>`
writes one block; `all:dir <dir>` writes them all, with a
`manifest.json`, into a new directory, and `all:zip <file>` into a zip.
Inside those, a block keeps the last segment of its URI as its name when
that is plainly safe (letters, digits and `._+-`), so files that refer
to each other still do; others get names such as `00-text.txt` and `01-image.png`, by block number from 0.  `/trace on`
and `/trace off` turn display of all traffic on and off; a bare on/off
command, such as `/trace` or `/progress`, only shows the setting.  The trace cuts each message past 1024
UTF-8 octets and says how many it left out, so a large `data:` icon or
tool list does not flood the terminal; `--trace-limit` and `/trace
limit` change that, and `0` or `off` shows everything.

Every message is also kept whole in a history numbered from 0, even while
tracing is off.  `/trace list` shows the history one line per message,
with the lines you typed between them as `#` comments, like a shell
history file; `/trace show N` shows one message again, and `/trace save
N file` writes it, always whole, as one line of JSON for `jq` and other
tools.  A negative N counts back from the newest, so `-1` is the last
message; with notifications arriving on their own, list first and save
by number.  The history keeps up to 1000 messages in 64 MiB
(`--trace-keep`, `--trace-keep-size`, `/trace keep`).  A message of 1%
of that size or more is large, and only the newest large one is kept
whole, so one huge reply never pushes out the small messages around it
([decision 0020](decisions/0020-trace-history.md)).

## HTTP transports

- **Streamable HTTP** (2025-03-26 onwards): JSON or SSE replies,
  sessions, the GET listening stream (`/listen`), and resumption of
  broken streams.  A request whose stream ends unanswered and cannot be
  resumed is reported as soon as no other request is still waiting for
  its answer, rather than at the timeout: the answer could only come on
  that stream.
- **HTTP+SSE** (2024-11-05, deprecated): used automatically when
  `initialize` over Streamable HTTP gets a 400, 404 or 405, or forced
  with `--transport sse`.  The POST endpoint must be on the same origin
  as the SSE URL.

Redirects are never followed.

## Proxies and TLS trust

Every HTTP request the driver makes (MCP traffic, metadata and OAuth
fetches, server cards, icons) follows the same proxy and certificate
settings.

**DNS pinning:** each host name is looked up once per session, and every
direct connection to it goes to the address that first answered, so a
server cannot move the session, or a same-origin fetch, to another host
by changing its DNS records.  TLS still checks the certificate against
the name.  `/reconnect resolve` looks names up again; the start-up
report shows the pinned address.  Through a proxy, the proxy resolves.

**Proxies** come from the usual environment variables, as curl reads
them: `https_proxy` for https targets, `http_proxy` for http, then
`all_proxy`; the lowercase name wins.  `no_proxy` lists exceptions: `*`,
host names (`example.com` also covers its subdomains), IP addresses,
CIDR blocks, each optionally with `:port`.  Host names are matched as
written, never resolved.

- `--proxy URL` overrides the variables (`no_proxy` still applies);
  `--proxy direct` ignores them.
- Loopback targets are never proxied.
- `http://` and `https://` proxies are supported, with credentials in
  the URL; they are never printed.  SOCKS is not supported, and a SOCKS
  setting is an error rather than a silent direct connection.
- The start-up report shows the route, and connection errors name the
  proxy.

**TLS trust**: `--ca-bundle PATH` (or `MCP_TEST_DRIVER_CA_BUNDLE`) adds
the CA certificates in a PEM file, or an OpenSSL hashed directory, to the
system trust store, for both the server and an `https://` proxy.  To
*replace* the system store, use OpenSSL's `SSL_CERT_FILE` /
`SSL_CERT_DIR`.  `--insecure` turns verification off, for testing only.

```sh
# Inspect traffic with mitmproxy:
mcp-test-driver --proxy http://127.0.0.1:8080 \
    --ca-bundle ~/.mitmproxy/mitmproxy-ca-cert.pem https://example.com/mcp

# A sandbox (AI agents, CI) whose egress proxy re-signs TLS:
export HTTPS_PROXY=http://127.0.0.1:3128
export MCP_TEST_DRIVER_CA_BUNDLE=/path/to/sandbox-ca.pem
mcp-test-driver https://example.com/mcp
```

A proxy that re-signs TLS sees everything, bearer tokens included; use
one you control.

## Server Cards

A Server Card (SEP-2127) is public metadata about a remote server: its
identity, its endpoints and the headers or variables a client must
supply.  `--server-card URL` reads it, and the AI Catalog at
`/.well-known/ai-catalog.json`, with plain HTTP GETs, **without an MCP session or logging in**, so
it works on a server you have no credentials for yet; `--json` gives one
document.  When the driver is connected, `/server-card` also compares
the card with the live server; the live server wins, and a
disagreement is a finding.

Findings cover the card's schema, its media type, CORS and caching
headers (including a conditional GET that should get `304`), secrets or
private endpoints published in it, its icons, and catalog entries.
Cards linked from a catalog are fetched only from the catalog's own
origin.

Both commands, and the start-up look below, also follow routes that are
**not part of MCP**, only of the draft
[ai-catalog specification](https://github.com/Agent-Card/ai-catalog)
(v0.9): catalogs nested in the well-known one, up to 4 deep, and catalogs
that the URL's own page or the site's front page names in a `Link` header
or an HTML `<link>` element with `rel="ai-catalog"`.  Everything found is
reported, with these marked as draft and their findings only notes; a
client that follows only MCP will not see them.

The card used is from the earliest of these that names an endpoint:
MCP's own locations, then nested catalogs, the `Link` header, the HTML
`<link>`.  `--prefer-ai-catalog` takes the draft's order instead: header,
HTML, MCP's own locations, nested catalogs.  The default may change if
MCP adopts the ai-catalog specification; `--no-prefer-ai-catalog` pins
today's order.

**A URL with no path**, such as `https://example.com`, is checked
against these documents before connecting.  If a card lists that URL,
it is used as typed; if the cards name one endpoint on the same origin
(same scheme, host and port), such as `https://example.com/mcp`, the
driver says so and connects there, and logs in for that URL.  If they
name several servers, the driver lists them and stops, so you choose.
`--no-discover` connects as typed.  A remote on another origin is
never used.  What was read is kept, so `/features` and `/icon` know
the card (or that there is none) without fetching again.

## Authorization

**Static credentials:** `--bearer-env VAR` (the token stays out of argv)
or `--header 'Name: value'`.

**OAuth** (`--oauth`, or `/auth login`): when the server answers 401, the
driver follows the MCP authorization spec and retries with the new token.

1. *Discovery*: the `WWW-Authenticate` challenge, Protected Resource
   Metadata, then authorization-server metadata.  `/auth discover` shows
   this chain on its own, without logging in.
2. *Client registration*, in the spec's order: your `--client-id` (with
   `--client-secret-env` for a confidential client), else our published
   [Client ID Metadata Document](https://mcp-test-driver.pennock.tech/oauth/client.json),
   else Dynamic Client Registration.
3. *Login*: authorization code with PKCE and a redirect to `127.0.0.1`
   (port 33418 if free; `--callback-port`).  The URL is printed, and
   `--browser` opens it.  If your browser is on another machine, paste
   the final redirect URL at the prompt.
4. *Afterwards*: expired tokens are refreshed, and a 403
   `insufficient_scope` triggers step-up re-authorization.

Other flows: `--auth-flow client-credentials` (machine to machine) and
`--auth-flow device` (headless machines, when the server offers it).
`/auth status`, `/auth refresh` and `/auth logout` manage the session.

### Staying logged in between runs

Nothing is kept between runs unless you ask.  To keep the refresh token,
so the next run logs in silently, set `MCP_TEST_DRIVER_TOKEN_CACHE=1` or
add a config file:

```toml
# ~/.config/mcp-test-driver/config.toml for every project,
# or .mcp-test-driver.toml in one checkout
[oauth]
token_cache = true
```

A project `.mcp-test-driver.toml` holds no secrets, so committing one by
accident does no harm, but it usually belongs in your ignore list rather
than in git.  Keeping credentials between runs is each user's own choice,
and a committed file would make it for everyone who clones the checkout;
that is why your own config file can ignore project files (below).

Settings layer: your own `~/.config/mcp-test-driver/config.toml` is read
first, then each `.mcp-test-driver.toml` from the checkout's root down to
the current directory, and a nearer file overrides.  To ignore project
files altogether, put `[config]` `project_files = false` in your own
file; a project file cannot turn that back on.

Tokens go in `~/.local/state/mcp-test-driver/tokens/` (or under
`$XDG_STATE_HOME`), readable only by you; never next to the config.  A
run that uses one says so on stderr.  `--oauth-forget URL` deletes one
server's credentials and `--oauth-forget` alone deletes them all;
`--no-token-cache` or `MCP_TEST_DRIVER_TOKEN_CACHE=0` turns the cache off
for one run, for example in a test harness.

`--token-cache FILE` overrides all of this and keeps credentials in that
one file (mode 0600).  A harness running several tests at once can give
each its own file, seeded by copying one from an earlier login.

Anything unusual becomes a finding.  The driver refuses to continue only
where continuing would leak credentials: metadata naming a different
resource, or an issuer that does not match.

## Limits

See [roadmap.md](roadmap.md) for what is not implemented, and
[designs/security.md](designs/security.md) for how the driver protects
you from a hostile server.
