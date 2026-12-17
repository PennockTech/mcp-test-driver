# 0020: `/trace save` always writes the whole message; the history is bounded by one budget

Status: Accepted (2026-12-17)

## Context

The live trace cuts each message at the trace limit (1024 octets by
default), and `/app save` cuts harder, so a large reply could only be
inspected by turning the limit off and copying it out of the terminal.
Keeping past messages for `/trace list`, `show` and `save` costs memory,
and a single huge reply must not push out every other recent message.

## Decision

- Every JSON-RPC message sent or received is recorded in
  `tracelog.HISTORY`, numbered from 1 for the whole session, whether or
  not tracing is shown.  Typed lines are kept between them as comments;
  `/trace` lines themselves are not.
- `/trace save` writes the whole message, as compact UTF-8 JSON on one
  line with a newline.  No trace limit, override or option ever cuts it.
- Memory has one budget, S (64 MiB by default).  A message of S/100 or
  more is large; only the newest large message is kept whole, and older
  ones become stubs that keep their number, size and a 200-octet
  preview.  Small messages and comments share S, oldest dropped first,
  so the newest 100 small messages always survive.  A count cap (1000)
  bounds the entries.  The worst case is S plus one message, and
  received messages are already capped at 16 MiB.
- What is kept is our serialization of the parsed message, not the
  wire bytes.  Key order survives; whitespace, escapes and duplicate
  keys may not.  That is fine while MCP is JSON: if MCP gains non-JSON
  payloads, revisit this and record the wire bytes instead.
- The live `>>>` / `<<<` trace lines carry no numbers; numbers appear
  only in `/trace list`.

## Consequences

- A large message can be saved only until the next large one arrives;
  raising the budget (`--trace-keep-size`, `/trace keep`) raises the
  threshold with it.
- `/trace list` and `/trace show` print through the same escaping as
  the live trace (JSON `\u` escapes, then `sanitize`), so decision 0004
  holds.
- `tests/test_tracelog.py` covers the bound; `tests/test_repl.py`
  checks that a save is whole whatever the limits.
