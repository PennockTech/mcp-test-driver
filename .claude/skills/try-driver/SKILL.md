---
name: try-driver
description: Run mcp-test-driver non-interactively against a scenario-configured fake MCP server (stdio or HTTP) to see a change working end to end. Use to verify REPL, protocol, transport or rendering changes beyond the unit tests.
---

# Try the driver against a fake server

The fakes in `tests/fakes/` behave as any MCP server you describe in a
scenario dict.  Scenario keys are documented in the docstrings of
`tests/fakes/engine.py` (all transports), `http_server.py` (HTTP extras)
and `auth_server.py` (OAuth).

Put scratch files outside the repository.

## stdio

Write a scenario, then run REPL lines with `-c` (repeatable; exit status
1 if any line failed):

```sh
cat > "${TMPDIR:-/tmp}/scenario.json" <<'JSON'
{"mode": "dual", "versions": ["2025-11-25", "2026-07-28"],
 "tools": [{"name": "echo", "description": "Echo text",
            "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}}]}
JSON
uv run mcp-test-driver --no-trace -c '/list' -c 'echo text=hi' -c '/findings' \
    python -I tests/fakes/stdio_server.py "${TMPDIR:-/tmp}/scenario.json"
```

Options go before the target.  Useful ones:

- `--era handshake` / `--era stateless`: force one side of a `dual`
  server.
- `--trace` (the default) shows the JSON-RPC traffic; `--no-trace` hides it.
- `-q`: skip the connection report.
- `--check --json` / `--probe --json`: one JSON document on stdout; the
  report goes to stderr.
- `--elicitation-auto`: answer form elicitations without a prompt.

To inspect a whole message rather than its cut trace line, list the
history and save the one you want by its number:
`-c '/trace list 5' -c '/trace save 42 /tmp/msg.json'`, then `jq` it.
Prefer a number from the list over `-1` (the newest) when notifications
or server requests can arrive between the lines: `-1` may not be the
message you think.

Results are numbered too, so a value can be checked without saving it:
`-c 'echo text=hi' -c '$1.text' -c '$1:keys'`.  Use the number (`$1`),
not `$` or `$-1`, for the same reason as above.  `-c 'echo again=${1.text}'`
sends a value from one result in a later call (decision 0026); keep the
single quotes, or the shell expands it first.  `$0` is the server's
handshake response, there before any call: `-c '$0.capabilities'` or
`-c '$0.instructions:text'` checks what it said it offers.
`-c 'echo dir=${MCP.ENV.HOME}'` sends a variable from the driver's
environment (decision 0028).  Against the stdio fake, an unquoted `~/`
is expanded to the home directory, so quote a value that must reach the
fake as typed.

A tool with a `tool_scripts` entry can send notifications, server
requests, MRTR results, task handles, stderr, or exit mid-call.

## HTTP

The HTTP fake has no command line; start it from Python and point the
driver at its URL:

```sh
uv run python - <<'PY'
import subprocess, sys
from tests.fakes.http_server import FakeHttpServer

scenario = {
    "mode": "stateless", "versions": ["2026-07-28"], "http_mode": "sse",
    "tools": [{"name": "echo", "inputSchema": {"type": "object"}}],
}
srv = FakeHttpServer(scenario).start()
try:
    subprocess.run([sys.executable, "-m", "mcp_test_driver", "--no-trace", "-q",
                    "-c", "/list", "-c", "echo text=hi", srv.url])
finally:
    srv.stop()
PY
```

Run it from the repository root so `tests.fakes` imports.

## Interactive behaviour

Tab-completion, F1 help, prompts and pagers after `|!` need a terminal,
and `-c` does not exercise them.  Cover those with tests (`tests/test_completion.py`,
`tests/test_interactive.py`), or say plainly that they were not run.

## Help and values

`-c '/help <topic>'`, `-c '/help topics'` and `-c '/help <word>'` show
what a change to the help looks like; `-c '/help cli'` lists the
command-line options.  `-c '/result blocks $1'` lists a result's
content blocks with the path to each, and `:text` prints a string as
its text rather than as JSON (`-c '$1.message:text'`).

## Then

If the behaviour is worth keeping, turn the scenario into a test; see
`tests/AGENTS.md`.
