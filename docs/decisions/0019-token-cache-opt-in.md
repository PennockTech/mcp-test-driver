# 0019: The OAuth token cache is opt-in, outside the project, and holds refresh tokens only

Status: Accepted (2026-12-16)

## Context

Logging in on every run is tedious, but the driver also runs inside test
harnesses, where state carried between runs hides bugs, and a secret left
somewhere unexpected outlives the test.  A single `--token-cache PATH`
file also kept access tokens, and every caller had to pass the flag.
OS keyrings were rejected: on Linux they are often absent or unlocked
for every process.

## Decision

- The cache is off unless asked for.  First answer wins:
  `--no-token-cache` / `--token-cache[=DIR]`, then
  `$MCP_TEST_DRIVER_TOKEN_CACHE`, then `[oauth] token_cache` from the
  config files, layered: `$XDG_CONFIG_HOME/mcp-test-driver/config.toml`
  first, then each `.mcp-test-driver.toml` from the git root down to the
  current directory, a nearer file overriding.  The user file alone can
  set `[config] project_files = false` to ignore project files; a project
  file can never re-enable them.  `--conformance-client` never uses the
  cache.
- Config files hold no secrets and cannot choose the cache location, so a
  committed config cannot steer credentials into a checkout.  Only the
  command line can pick another directory.
- Credentials live in `$XDG_STATE_HOME/mcp-test-driver/tokens/` (mode
  0700), one file (mode 0600) per issuer, resource and client.  State, not
  config: people sync and commit `~/.config`.
- A file holds the client registration, token endpoint and refresh token.
  Never an access token: each run mints one, and says so in one line on
  stderr.  A pre-registered client's secret is never written (it comes
  from `--client-secret-env` each run); a dynamically registered one is,
  because it cannot be obtained again.
- A file or directory open to group or others, owned by another user, or
  reached through a symlink is ignored with a warning.  A refresh token
  the server rejects (`invalid_grant`) is deleted.
- `--oauth-forget [URL]` deletes cached credentials whatever the setting.

## Consequences

- `--token-cache PATH` (a file) is gone; a path naming a file is refused
  with a message.  `--token-cache` alone takes no value word, like
  `--roots`.
- Harnesses that set nothing behave exactly as before; one that runs in a
  checkout whose config turns caching on sets
  `MCP_TEST_DRIVER_TOKEN_CACHE=0` or passes `--no-token-cache`.
- `tests/conftest.py` points `XDG_*` at temporary directories for every
  test; `tests/test_tokencache.py` and `TestCache` in `test_oauth.py`
  hold the rules above.
