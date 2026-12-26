# 0029: Events are bounded, and whatever a limit or sampling leaves out is said when it happens

Status: Accepted (2026-12-26)

## Context

With the Events extension the server decides how many events come and how
big they are, so it can flood the terminal, memory, or later a disk.  But
a diagnostic tool that drops messages quietly misleads: people would take
"nothing was shown" for "nothing was sent".  Nor should anyone build on
`/event` as a way to connect systems, and find the limits in production.

## Decision

- Everything about a subscription is bounded: events shown before a
  prompt and per second in `/event watch`, the queue, one event's size,
  the event IDs remembered, the pages polled at once.  The numbers are
  the constants at the top of `events.py`.
- **Nobody is surprised.**  Whatever a limit leaves out is said with its
  count and that limit: before the next prompt, or within a second in
  `/event watch`.  While that is paused, the first is said within a
  second and later ones every 10 seconds, so that the screen can be
  read.  Every event received is counted as exactly one of shown,
  waiting, not shown, dropped, too big, repeated or sampled out, and
  `/event status` shows the totals.  `/event subscribe`, `/help /event`
  and the user guide say beforehand that there are limits.
- A subscription that ends says why, and gives the command that goes on
  from its cursor, or says that none can.
- Sampling (`--sample=2%`) is by event ID, not by chance: 56 bits of the
  ID's SHA-256 against a threshold, as OpenTelemetry samples by trace ID.
  A replay therefore shows the same sample.  The first event is always
  kept, so that a working subscription is seen to work, and so is an
  event without an ID, which is a fault worth seeing.  Limits count only
  what sampling keeps.
- This is a diagnostic tool.  Features whose use is to wire event systems
  together are refused.

## Consequences

- A new limit, or a new way to handle events, needs its count, its line
  when it drops something, and its place in `LIMITS_HELP`.
- The trace history records every event received, but the trace prints
  only those shown: otherwise it would undo the limits.
- Over HTTP events go from the reader thread straight to the
  subscription's queue, since the transport's own has no bound.  That
  code never prints (0005).
- Tests: `tests/test_events.py`, `TestLimitsAreSaid` and `TestCounts`.
