# 0030: A stdio server has a terminal of its own

Status: Accepted (2026-12-26)

## Context

A terminal sends Ctrl-C to its whole foreground process group.  A stdio
server used to be in ours, so Ctrl-C during `/listen` or a slow tool call
reached it too, and many servers exit on that.  The user meant to cancel
a request, and lost the session.  A diagnostic tool should also show what
the server does with the cancellation.

Some servers use the terminal themselves: one started through `ssh` may
ask for a password.  So the server cannot simply be cut off from it.

## Decision

- The server runs in its own session, with a pseudo-terminal that we
  made.  Ctrl-C and Ctrl-Z on the real terminal reach only us.  MCP
  still uses pipes for stdin, stdout and stderr.
- We show what the server writes to its terminal, sanitized.  Finished
  lines are shown as information.
- A line left unfinished, or a terminal with echo or line mode turned
  off, is a question.  We say so, and pass keys on until it is answered.
  Keys typed before the question stay ours, for the next prompt.
- Ctrl-C during a question comes back to us, and is never passed on.
- The timeout stands still while a question waits for the user, and runs
  again after the answer.
- When we close, or die, the server's terminal hangs up.  A signal that
  ends the server goes to its process group, since a wrapper such as
  `npx` or `sh -c` may not pass it on.
- If we have no terminal, as in CI, the server has none either.

Rejected:

- Lending the server the real terminal, by making its process group the
  foreground.  Nothing tells us that the server is done, so one that
  goes silent after the answer keeps the terminal, and Ctrl-C with it.
- Turning Ctrl-C into an ordinary key while we wait.  We would read the
  terminal during every request, and so take the answers to the server's
  own questions.
- Starting the server with the signal ignored.  Node.js, for one, sets
  it back.

## Consequences

- Whether the server asks is a guess from what we see.  A server that
  reads its terminal without a prompt, with the echo on, is not noticed.
  One that leaves a line unfinished without asking anything looks like a
  question, and holds the timeout until it goes on or the user presses
  Ctrl-C.
- Escape sequences are dropped, so a server that draws full screens on
  its terminal looks wrong.
- A question asked while we sit at the prompt is shown after the next
  line is entered.
- A short Python program takes the terminal and then becomes the server,
  as a `preexec_fn` is not safe in a program with threads.
- Only the main thread may wait for messages: it alone reads keys.
- Tests: `tests/test_lineinput.py`, with a shell on a pseudo-terminal.
