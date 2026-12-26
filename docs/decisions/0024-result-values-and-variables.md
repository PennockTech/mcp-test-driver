# 0024: Every shown response is a numbered result; `$` references name results and the JSON inside them

Status: Accepted (2026-12-18)

## Context

A long result (`unicode_search query=LEFTWARD` returns 64.7 KiB of JSON in
one text block, with no `structuredContent`) scrolls away, and `/result`
could only show the last response again or save its blocks.  People want
to re-show earlier results, look inside them and keep the parts they
care about, without a query language built into the driver.

## Decision

- Every response `/result` sees (`Repl.show()`, `Repl.call()`, `/request`
  replies) gets a result number in its own sequence, separate from trace
  message numbers; the handshake response is `$0`.  A result's response lives in the trace history
  (0020), so that history's one budget, and its rule that only the
  newest large message is kept whole, bound results too.  The newest
  result and any result a variable holds keep their own parsed copy.
- References: `$3`, `$-1` (newest), `$MCP.LATEST`, and a bare `$` (a `$` not
  followed by a letter, `_`, a digit, `-` or `{`) for the latest.  Paths
  follow: `.key`, `[0]`, `[-1]`, `[*]`, `["odd key"]`.  `:raw` (straight
  after a result) is its JSON-RPC response; `:keys` (last) lists what is
  inside; `:length` is how many items a list has, keys an object has or
  characters a string has (after `[*]`, of each item); `:text` (last)
  takes a string and shows or pipes it as its text, not as JSON.  Modifiers are never path keys, so a server's keys cannot
  collide with ours.  `$_` is never bound: in a shell it is the previous
  command's last argument.
- The value of a result is the JSON inside it: `structuredContent`, else
  the JSON in its only text block (or only resource contents), else the
  result object.
- Variables are `[A-Za-z_][A-Za-z0-9_]*`; every name starting with "mcp",
  in any case, is reserved.  `$name := $ref` (a space before `:=`), `/var
  set` and `/let` set one.  A line starting with `$` is a reference, so a
  tool name loses a leading `$` as it loses a leading `/`.
- `$MCP` is a read-only tree whose fields are computed when read
  (`LATEST`, `RESULTS[n]`, `URL`, `TOOLS`).  `$MCP` alone lists its
  fields; it is never dumped.  Before 1.0 its fields may change.
- At an interactive prompt, a dim hint line follows each shown result:
  its reference, its shape cut to the terminal width, and at most one next
  step taken from the data.  Never under `--exec`, `--json`, `-q` or
  without a terminal; `/hints off` turns it off.  One shape summary feeds
  the hint, `:keys` and Tab.
- `$ref | cmd` sends the value to `/bin/sh -c cmd` as plain JSON, exact,
  never sanitized.  The command's stderr is always captured and printed
  through `sanitize()`; so is its stdout, except after `|!`, which hands
  the terminal to a pager.  `|!` is written at the first pipe or the
  last, where the pager is; it is ours, never the shell's, so anywhere
  else in the pipeline it is refused.  A pager after a plain `|` gets a
  hint to use `|!`.  After `:text` the string goes in as UTF-8 text.  `/var show`, `/result` and `/result show`
  pipe the same way; a `|` in a tool's arguments, or after a command
  that shows no value, is left alone.  Colour on JSON we print is ours,
  added after `safe_json()`, and only on a terminal.
- Server data stays as sent in the store; everything printed from it
  goes through `sanitize()` / `safe_json()` (0004), names and keys in our
  own error messages included.

## Consequences

- A builtin that shows a response must use `repl.show()` or `repl.call()`
  (already the rule, 0021), or it gets no number.
- Numbering: results count from 0, as positions in brackets do (jq,
  JSONPath), so `$MCP.RESULTS[3]` is `$3`.  `$0` is the response to the
  last successful handshake (`initialize`, or `server/discover` in the
  stateless era): kept whole for the session, never pruned, and replaced
  only by a later successful handshake, which renumbers nothing.  `$1`
  is the first response after it.  Before any command `$`, `$-1` and
  `$MCP.LATEST` are `$0`.  A pruned result keeps its number, so `[3]`
  always means `$3`.  Every other number counts from 0 too: content
  blocks (and the file names `/result save all:dir` gives them, from
  `00-`), `/trace` messages, `/icon` and the choices of an elicitation
  form.  This broke the 1-based numbers v0.3.1 shipped, by Phil's choice:
  one rule is easier than remembering which count is which.  Negative
  numbers count back from the newest or last everywhere.  `/result
  blocks` shows beside each block its path, as
  `$3:raw.result.content[0]`.
- `/result` forms take an optional leading `$ref`; a bare number after
  `show` or `save` is still a block number.
- `/result list` lists the results, as `/trace list` and `/var list`
  list theirs; one result's content blocks moved to `/result blocks`.
  `/results` is a hidden alias for `/result list`, so the slip works.
- An older result can be dropped with the trace history: `$3` then says
  why and points at `/trace keep` and `$name := $3`.  With the history
  off (`/trace keep 0`), only the newest result and variables remain.
- A result finds its trace message by its serialization among the
  recently received messages, so the transport must record a response
  unchanged before the REPL sees it.
- Tests: `tests/test_values.py`.
