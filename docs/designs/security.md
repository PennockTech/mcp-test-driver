# Security model

The driver connects to arbitrary MCP servers, local (stdio) and remote.
Assume the server is hostile.  Tests for these defences are in
`tests/test_security.py`.

## Threats and where they are stopped

| A malicious server tries | Defence | Code |
|---|---|---|
| Terminal injection: ANSI/OSC escapes, control characters, bidi overrides in any string, including stderr | `sanitize()` / `safe_json()` on everything displayed | `sanitize.py`, `render.py` |
| Shadowing a builtin with a tool named `/quit` | Builtins own the `/` prefix; it is stripped from tool names | `commands/base.py` |
| Memory exhaustion | 16 MiB cap per stdio line, HTTP body and SSE stream; 1 MiB for fetched documents; 100-page cap on lists | `transport/base.py`, `fetch.py`, `protocol.py` |
| Hanging the client | Read timeout (`--timeout`, 120 s) that holds mid-line; 10 s connect timeout | `transport/stdio.py`, `transport/http.py` |
| Flooding with events or notifications | Each event subscription has a bounded queue and printing limits, and says what they left out; what arrives while idle is handled for two seconds at most before a prompt | `events.py`, `protocol.py` |
| SSRF by redirect | Redirects are never followed; a 3xx is an error | `transport/http.py`, `fetch.py` |
| SSRF or credential theft by naming another host | The HTTP+SSE `endpoint` must be same-origin; metadata fetches are GET-only, HTTPS except loopback, with no credentials | `transport/http_sse.py`, `fetch.py` |
| SSRF by a `$ref` in a tool's `outputSchema` | Only references within the schema are followed; a remote one is noted and never fetched | `checks.py` |
| DNS rebinding: a same-origin URL whose name now points elsewhere | Each hostname is pinned to the first address that connected, for the session; TLS and `Host` keep the name | `net.py` |
| Header injection through a session ID or other value | CR, LF and NUL rejected in every header; session ID restricted to visible ASCII | `transport/base.py`, `transport/http.py` |
| Response confusion with mismatched IDs | A response is matched by ID; strays are reported and never handed to a caller; IDs are never reused | `protocol.py` |
| Stealing OAuth credentials (wrong audience, issuer mix-up, CSRF) | See below | `oauth.py` |
| Running code or opening pages on the user's machine | URLs are never opened; HTML and images are never rendered | `interactive.py`, `commands/ext.py`, `commands/web.py` |
| Fetching an icon from somewhere else | `/icon save` fetches only from the origin that named the icon; stdio servers only `data:` icons | `icons.py` |
| Clobbering a file, or writing through a symlink | Saved files are created with `O_EXCL` and `O_NOFOLLOW`; `-f` writes a new file and renames it over the old | `provenance.py` |
| Escapes reaching the terminal through an outside command (`$x \| jq -r .name`) | The command's stderr is always captured and sanitized; its stdout too, except after `\|!`, which the user chose for a pager | `pipes.py` |
| Shadowing a `$` reference with a tool named `$x` | A leading `$` is stripped from tool names, as `/` is | `commands/base.py` |
| Secrets typed at the prompt kept on disk | The history file is off unless asked for, 0600 in a 0700 directory, refused if a symlink, open to others or someone else's; a line typed with a leading space is not kept; `--exec` lines never are; its name drops userinfo, query and fragment | `history.py` |
| Path traversal through server-named files | `/skills save` takes each file's path only from under the skill's root, refuses empty, `.`, `..` and encoded-separator segments, and writes through directory fds opened with `O_NOFOLLOW` | `skillfiles.py` |

## Displaying server text

- `sanitize()` strips ANSI and OSC sequences, control characters
  (0x00-0x08, 0x0B, 0x0C, 0x0E-0x1F, 0x7F-0x9F) and bidirectional
  overrides and isolates (U+202A-202E, U+2066-2069).  Newlines and tabs
  stay.  The range 0x80-0x9F is C1, whose members are one-character
  forms of ESC sequences: U+009D starts an OSC just as `ESC ]` does.
- `safe_json()` sanitizes *after* encoding: with `ensure_ascii=False`,
  `json.dumps` passes C1 controls and bidi characters through.
- `render.py` shows unknown fields rather than dropping them, all through
  those two functions.  Binary content is summarised by type and size.
- Tool names: sanitized, spaces to underscores, leading `/` stripped,
  empty names skipped.  The server's real name is kept for the call.
- Stderr lines are queued by the reader thread, then sanitized and printed
  by the main thread with a `[server stderr]` prefix.

## Network

- TLS is verified unless `--insecure`.  `--ca-bundle` only adds CAs.
- Every client is built by `net.HttpClient`, so proxy and trust settings
  cannot be bypassed; a test enforces it.
- Direct connections are DNS-pinned per session
  ([decision 0018](../decisions/0018-dns-pinning.md)); through a proxy,
  the proxy resolves and nothing is pinned.
- Loopback targets are never proxied, which keeps local servers and the
  OAuth redirect listener local.  Proxy credentials go only in
  `Proxy-Authorization` and are redacted wherever the proxy URL is shown.
  An unusable proxy setting (SOCKS, a bad URL) is an error, never a
  silent direct connection.
- A proxy sees everything sent to `http://` targets, and a TLS-re-signing
  proxy sees `https://` traffic too, bearer tokens included.
- `--bearer-env` and `--client-secret-env` read secrets from the
  environment, never argv.  Trace output omits request headers;
  `redact_headers()` masks `Authorization` and cookies wherever headers
  are shown.
- HTTP 404 with an active session raises `SessionExpiredError`; `close()`
  sends DELETE for an active session.

## OAuth

- The redirect listener binds 127.0.0.1 only, accepts one request on
  `/callback`, and lives at most 5 minutes.
- `state` must match.  A present `iss` must equal the issuer (RFC 9207),
  and a missing `iss` is refused when the AS advertises it.  PKCE (S256)
  is always used.
- Protected-resource metadata naming a different `resource` is refused
  (RFC 9728 §3.3); every authorization and token request carries the
  RFC 8707 `resource` indicator.
- Tokens are never traced; `/auth status` shows only their first
  characters.  The opt-in token cache keeps refresh tokens only, in
  files of mode 0600 (under a 0700 directory in `$XDG_STATE_HOME`, or
  the one `--token-cache` file); a file
  or directory that others can read, another user owns, or a symlink
  reaches is ignored with a warning
  ([decision 0019](../decisions/0019-token-cache-opt-in.md)).
- The authorization URL is printed, sanitized; a browser opens only with
  `--browser`, and only for an `http` or `https` URL.

## Interactive handlers

- Elicitation and sampling are off unless enabled; without them the
  client declares no such capability and answers "method not supported".
- URL-mode elicitation shows the URL's host separately, to expose
  look-alike links, and never opens it.
- Form mode echoes input; the spec forbids servers asking for secrets
  there.
- Tab-completion is off while answering, so server-controlled names
  cannot be completed into an answer.
- Input requested by a task goes through the same handlers and the same
  opt-in.

## Deliberate non-defences

- `/send`, `/notify` and `/raw` send whatever the user types, invalid
  JSON-RPC included.  Only the user can trigger them; nothing a server
  sends becomes a raw send.
- `/app save`, `/icon save` and `/skills save` write server content to a new file the
  user names (or, with `-f`, replace one), labelled with where it came from (and quarantined on
  macOS) when the filesystem allows
  ([decision 0017](../decisions/0017-icons-saved-never-rendered.md)).
  Only a cleaned URL of server origin reaches those attributes.  SVG and
  HTML can carry script: open them sandboxed.
- Roots are a hint to the server, not an access grant.  Root paths are
  canonicalised and added roots must be under the base path.
