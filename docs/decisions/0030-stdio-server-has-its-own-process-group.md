# 0030: A stdio server has its own process group, and borrows the terminal

Status: Accepted (2026-12-26)

## Context

A terminal sends Ctrl-C to its whole foreground process group.  A stdio
server used to be in ours, so Ctrl-C during `/listen` or a slow tool call
reached it too, and many servers exit on that.  The user meant to cancel
a request, and lost the session.  A diagnostic tool should also show what
the server does with the cancellation.

## Decision

- The server is started in its own process group.  Ctrl-C reaches only
  us; we cancel the request and say so to the server.
- The kernel stops a process outside the foreground group when it reads
  the terminal or changes its mode, as `ssh` does to ask for a password.
  While waiting for a message we look for such a stop, say that the
  server has the terminal, and make its group the foreground until it
  sends something, ends, or Ctrl-Z.  Time it has the terminal does not
  count towards the timeout.
- A signal that ends the server goes to its group, since a wrapper such
  as `npx` or `sh -c` may not pass it on.

Rejected: turning Ctrl-C into an ordinary key while we wait.  We would
have to read the terminal during every request, so we would take keys
meant for the server's own question, and commands typed ahead would need
to be kept and replayed.  Starting the server with the signal ignored
does not work either: Node.js, for one, sets it back.

## Consequences

- Ctrl-Z stops the driver but not the server, which goes on until `fg`.
- A server that asks at the terminal while we sit at the prompt waits,
  stopped, until the next request.
- Only the main thread may wait for messages: it alone may hand over the
  terminal.
- Tests: `tests/test_lineinput.py`, with a shell on a pseudo-terminal.
