# 0028: The local environment reaches a tool line only when named: `${MCP.ENV.NAME}` anywhere, a leading `~/` for stdio servers

Status: Accepted (2026-12-26)

## Context

`aifr_log repo=~/.personal` and `repo=$HOME/.personal` were sent as
typed, so the server refused them, while the absolute path worked.  A
shell would have expanded both.  But a tool line is not a shell line:
`$5` may be a price (decision 0026), and the driver's environment can
hold secrets that must not reach a server unasked.

## Decision

- `$MCP.ENV.NAME` is the driver's environment variable NAME, read when
  the reference runs, for any server; in a tool line it is
  `${MCP.ENV.NAME}`, by decision 0026's rules.  An unset NAME is an
  error that stops the line.
- `$MCP.ENV` by itself, its `:keys` and Tab show the names only, never
  the values: a value is shown or sent only when it is named.  It
  cannot be bound to a variable, saved or sent whole.  Only names that
  can be typed after a `.` (letters, digits and `_`) are listed.
- For a stdio server, an unquoted top-level `key=~/…` has its `~`
  replaced by the home directory, and a dim line shows the result.
  The server runs on this machine, so the path means the same to it.
  Tab after `key=~/` completes the files there, keeping `~/` as typed,
  with a `/` after a directory so Tab can carry on.  A name the parser
  would split or read differently unquoted (whitespace, commas, quotes,
  brackets, backslashes) is not offered, since quoting it would make
  `~` literal, and nor is one holding control or bidi characters.
  Hidden files are offered only after a typed `.`.
- Left as typed: bare `$HOME` (decision 0026), `~` alone, `~user/`, a
  quoted value (`repo="~/x"`), a value inside a list or object, the
  JSON form, and every value sent to an HTTP server.

## Consequences

- A literal `~/` for a stdio server needs quotes: `key="~/x"`.
- Over HTTP, a home directory is sent only as `${MCP.ENV.HOME}`, which
  says plainly that a local path is leaving the machine.
- Tests: `tests/test_parse.py` (`TestHome`) and `tests/test_values.py`
  (`TestEnvironment`).
