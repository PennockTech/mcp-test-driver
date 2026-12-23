# 0025: Settings can differ per server, and typed lines are kept per server only when asked

Status: Accepted (2026-12-23)

## Context

Servers differ: one puts its answer in `structuredContent`, another wraps
everything in one text block, and a noisy one makes hints a nuisance.
People also want Up to recall the calls they made to *this* server last
time, but a typed line can hold a token, so keeping lines is a risk the
user must choose.

## Decision

- REPL settings live in the token cache's config files (user file, then
  project files root to cwd, `[config] project_files = false` honoured).
  Top-level `hints` and `result_value` set defaults; `[history]` holds
  `enabled` and `size`.
- `[server."URL"]` blocks override them for matching servers: same
  scheme, a port given must match, `*` is one or more whole host labels,
  and the block's path is a prefix of the server's.  `[server.stdio]`
  applies to every stdio server; stdio command lines are never matched.
  Blocks apply in file order, so a later or nearer one wins.
- Every file and every block is read and checked, used or not.  A bad
  value stops the run before connecting; an unknown key is a warning.
- The history file is off unless `[history] enabled = true` or
  `--history-file FILE`; `--no-history` wins.  It is per server, under
  `$XDG_STATE_HOME/mcp-test-driver/history/`, named from the URL without
  userinfo, query or fragment (or from the stdio argv), as a readable
  label plus a digest.  `history.shared = "name"` in a server block makes
  servers share `shared-name`.
- Directory 0700, file 0600, created with `O_NOFOLLOW`; a symlink, a
  file or directory open to others, or one owned by someone else is
  refused with a warning.  A line typed with a leading space is not kept,
  and `--exec` lines never reach the file.

## Consequences

- No per-command-line matching for stdio: a pattern over argv would
  match too much or too little, and argv can hold a token.
- The file is plain text in readline's own format, so a secret typed
  without the leading space is on disk; the user guide says so.
- libedit cannot read back a file written after `set_history_length`, so
  the history is trimmed in memory before writing.
- Tests: `tests/test_config.py`.
