# 0022: A URL with no path may move to one endpoint on the same origin, named by its Server Cards

Status: Accepted (2026-12-23); draft ways to find a catalog: 0023

## Context

People often type `https://host` for a server that lives at
`https://host/mcp`.  Server Cards (SEP-2127) list each server's
`remotes`, and an origin's AI Catalog lists its cards, so the cards can
say where the endpoint is.  No spec describes a client doing this, and
0008 fetched cards only on request.  Choosing the wrong endpoint is
worse than not choosing: the next step may be logging in to it.

## Decision

- Only for an HTTP target whose path is empty or `/` with no query, and
  not with `--no-discover` or `--conformance-client`, the driver reads
  `<url>/server-card` and the origin's AI Catalog (with the cards it
  links on the same origin) before it connects.  The GETs follow 0008:
  no redirects, no credentials.
- When any card lists the typed URL, it is used as typed.
- Otherwise the candidates are remotes of the wanted transport
  (streamable-http; sse with `--transport sse`) on the typed origin:
  scheme, host and port all equal, so no downgrade to http and no
  other port.  Remotes with `{variables}` are not candidates.
- One distinct candidate, or one card offering candidates, gives that
  card's first one.  Candidates from several cards are listed and the
  driver exits with status 1, never guessing (not shortest-first).
- Discovery runs before the transport and OAuth exist, so the RFC 8707
  `resource` and the token-cache key are the discovered URL.
- What was read and chosen is printed to stderr.  When nothing is
  found and the connection fails, a hint suggests `/mcp`, which is
  never probed: it is a convention, not a reserved path.

## Consequences

- Two to a dozen extra GETs on start-up, only for path-less URLs.
- Moving within the typed origin gives the server nothing it did not
  already have: the user's headers and token were going to that origin.
- Other catalog locations (a `Link` header, nested catalogs) can join
  later without changing the rule; 0023 adds them.
- Tested by `tests/test_cards.py::TestChooseEndpoint` and
  `TestDiscoverCli`.
