# 0017: Icons are checked and saved, never rendered; saved files say where they came from

Status: Accepted (2026-12-15)

## Context

Servers declare icons in `serverInfo`, on tools, resources and prompts,
and in Server Cards.  Maintainers want to know their icons are right:
the declared type and size match the bytes, the URL is fetchable and on
their own origin.  Showing an image in a terminal means feeding
server-chosen bytes to a terminal graphics protocol and an image parser,
which is a larger attack surface than this tool needs (decision 0004).

Files the driver writes for the user (`/icon save`, `/app save`) hold
server content.  Desktops record where a download came from, and macOS
quarantines it, so the user's own tools can treat it with suspicion.

## Decision

- Icons are never rendered.  They are linted from what is already in
  hand: a `data:` icon is decoded and its type identified from its magic
  bytes and its size from its header; an `http(s)` icon is checked for
  scheme and origin.
- `/icon save` fetches an `http(s)` icon only from the origin of the
  document that named it (the MCP endpoint, a card, or the catalog that
  inlined the card), through `net.HttpClient` with its limits and DNS
  pinning (decision 0018).  A stdio server has no origin, so only its
  `data:` icons can be saved.
- Saved files are created new, never replacing or following anything
  (`O_CREAT|O_EXCL|O_NOFOLLOW`), and removed if writing fails.  With
  `-f` the user asks to replace what is there: the file is still
  written new, beside the target, then renamed over it, so a symlink is
  replaced rather than written through, and a failed write leaves the
  old file whole.
- Provenance attributes are always written where possible, and every
  failure to write them is silent; they are a convenience, not a
  control, and asking for them would be noise.
  - Linux: `user.xdg.origin.url`, `user.xdg.referrer.url`,
    `user.xdg.publisher`, `user.xdg.comment`, `user.creator` and
    `user.mime_type`.
  - macOS: `com.apple.metadata:kMDItemWhereFroms`, and quarantine
    through `CFURLSetResourcePropertyForKey` with agent
    `mcp-test-driver`; a web download for a fetched icon, another
    download otherwise.  `user.*` names are not used there.
  - Through the standard library and ctypes: no extra dependency.
- Nothing a server wrote reaches an attribute except a URL cleaned to
  http(s), an ASCII host, a percent-encoded path, and no credentials,
  query or fragment.  The media type is recorded only when it is our own
  name for bytes we identified (PNG, JPEG, GIF, WebP); never for SVG or
  HTML, and never the server's claim.  The comment is our own text.

## Consequences

- No image library and no terminal capability detection.
- A user who wants to see an icon opens the saved file in a viewer of
  their choosing; SVG is flagged because it can carry script.
- macOS behaviour is covered by tests that run only on macOS: for
  releases and by hand, not on every commit
  ([../releasing.md](../releasing.md)).
- `tests/test_icons.py` and `tests/test_provenance.py`.
