# 0021: A builtin command is a class that declares its words; everything else about it is derived

Status: Accepted (2026-12-18)

## Context

Each of the 45 builtin commands parsed its own words, wrote its own usage
string, printed its own usage errors and returned without a failure, so
`--exec` exited 0 after a bad line.  Behaviour drifted between commands
(where `-f` may go, whether a bare on/off command toggles), and a change
to shared behaviour meant hunting through every handler.  Work is often
done by agents without the whole history, so the rules must be enforced
by the code, not remembered.

## Decision

- A command or subcommand is a subclass of `commands.base.Command`.  The
  class keywords name and place it (`name`, `parent`, `group`, `summary`,
  `alias`, `hidden_alias`); the body declares `params` and `flags` and
  implements `run(repl, args)`.  A class without `name` is an abstract
  base for others.
- Creating the class checks the declaration and registers it.  A
  mistake (no summary, a clash, a required parameter after an optional
  one, a subclass overriding a `typing.final` method, a named class
  leaving an `abc.abstractmethod` unimplemented, a missing group) is a
  `TypeError` at import that names the add-command skill.
- Dispatch, parsing, the usage text, `/help`, Tab completion and usage
  errors come from the declaration.  No command splits its own words or
  writes its own usage line; `tests/test_commands.py` scans the source
  for the old patterns.
- One grammar for every command: subcommand words match in any case;
  flags go anywhere before `--` or before a parameter that takes the rest
  of the line, as `-f`, `--limit=5` or `--limit 5`; every command that
  writes a file takes `-f` (`FORCE`) to replace one.
- A handler that cannot do what was asked raises `CommandError`; one
  whose words do not fit raises `UsageError`, and the REPL prints the
  usage of the subcommand that was typed.  Both count as a failure, so
  `--exec` exits 1.
- Shared behaviour lives in an abstract base with a final `run()` and
  named hooks, each an `abc.abstractmethod`.  `OnOffCommand`: a bare command shows its setting and
  never toggles.  `SaveCommand`: `fetch()` returns what to write, and
  the base adds `-f`, writes it (decision 0017) and says what it wrote,
  with sizes in octets.  `ViewCommand` and `ListCommand`, for commands
  that list or show: `provide()` returns JSON-shaped data and never
  prints, `render()` (or `lines()` per item) prints it, and an empty
  result prints the class's `empty` line.  Server text stays as sent in
  the data and is sanitized when printed; a secret never goes in it.  The data can later be
  reached without the terminal (`--json`, result variables).
- A command that shows a server's reply sends it with `repl.call()` or
  shows it with `repl.show()`, so the reply is the last response that
  `/result` shows raw and saves.
- A renamed command keeps its old name as a hidden alias: it still
  works, but `/help` and Tab never show it.
- `__init_subclass__` with `typing.final` is used, not a metaclass: it
  gives the same checks at class creation with ordinary classes, and ty
  reports a final override before the runtime check does.  For the same
  reason `Command` is not an `ABC`, whose metaclass would refuse a
  missing method only when the command is typed, not at import.

## Consequences

- A command cannot be added without a summary and a declared shape, and
  the usage it shows cannot drift from what it accepts.
- Handlers get typed values (`Args.number`, `Args.path`, ...) and never
  see raw words, unless a parameter takes the rest of the line verbatim
  (JSON, `key=val` arguments, a path with spaces).
- A command whose words cannot be declared this way needs a change to
  `commands/base.py`, made once for every command, not a private parser.
- Enforced by `tests/test_commands.py` (declaration refusals, the
  grammar, every registered command's usage and errors, and the source
  scan) and by the `--exec` tests in `tests/test_cli.py`.
