---
name: add-command
description: Add or change a builtin REPL /command in mcp-test-driver (its class, parameters, flags, tests). Use when asked for a new slash command or a new subcommand of one, or when a command class is refused at import.
---

# Add a builtin `/command`

A command is a class ([decision 0021](../../../docs/decisions/0021-shared-command-behaviour.md)).
Declaring it is all the wiring: dispatch, parsing, usage text, `/help`,
Tab completion and usage errors come from the declaration
(`src/mcp_test_driver/commands/base.py`; read its module docstring).
A mistake in the declaration is a `TypeError` at import that points here.

1. **Pick the module** under `commands/` by area: `server.py` (tools,
   resources, prompts, completion), `client.py` (capabilities we declare),
   `protocol_cmds.py` (raw access), `streams.py` (discover, listen),
   `diag.py` (report, findings, results, probes), `web.py` (auth, server
   cards, icons), `ext.py` (tasks, apps, skills, extensions),
   `trace_history.py` (`/trace`), `core.py` (session).  A new module must
   be added to the import in `commands/__init__.py`.

2. **Declare it:**

   ```python
   class Read(Command, name="/read", alias="/r", group="resources",
              summary="Read a resource by URI"):
       params = (Param("uri", complete=Arg.RESOURCE),)

       def run(self, repl: Repl, a: Args) -> None:
           repl.show(repl.session.read_resource(a.text("uri")))
   ```

   - `group` is a help topic from `topics.py`; `summary` is the line that
     topic shows (for a subcommand, its line in the parent's usage).
     `also="..."` holds other words people would search `/help` for,
     never shown (decision 0027).  `own_usage` describes
     what a command with subcommands does by itself; `notes` adds lines.
   - **Subcommands** are classes with `parent=`: `class TasksGet(Command,
     parent=Tasks, name="get", summary=...)`.  Their words match in any
     case.  A command that only holds subcommands has no `run()`; give it
     `default = "list"` to run one when typed bare, or leave it bare to
     print its usage.
   - **Parameters**, in order: `Param(name, convert=whole_number,
     optional=True, choices=(...), complete=Arg.X, shown="<id>")`.
     `rest=True` takes the rest of the line as typed (JSON, `key=val`,
     a path with spaces); `many=True` takes every remaining word.  Only
     the last parameter may do either, and a required one never follows
     an optional one, except after an optional one with `only=`, a
     predicate: the word goes to it only when it says yes, else to the
     next parameter (`/result show [$ref] [n]` uses `only=is_ref`).  A
     `ValueError` from `convert` is a usage error with its message.
   - **Flags:** `Flag("--limit", "limit", value=whole_number)` or a
     switch `Flag("-v", "verbose")`.  They may go anywhere before `--` or
     before a `rest` parameter.  Every command that writes a file takes
     `FORCE` (`-f`) to replace one.
   - Read values with the typed getters: `a.text`, `a.opt_text`,
     `a.number`, `a.opt_number`, `a.path`, `a.flag`, `a.words`.
   - Return `False` only to end the REPL.

3. **Use the shared bases** instead of writing the behaviour again.
   `OnOffCommand` is a setting: implement `set(repl, on)` and
   `show(repl, changed=)`; bare, it shows the setting and never toggles.
   `SaveCommand` (`commands/saving.py`) writes a file: declare the
   parameters, the last being where to write, and implement
   `fetch(repl, a)` returning a `Payload` (one file) or a `Tree` (files
   under a directory, which may be a generator).  It adds `-f` and its
   help, quietens the trace, writes with provenance and never through a
   symlink, and prints the one "Wrote ..." line.
   A command that lists or shows something is a `ListCommand` (implement
   `provide()` returning a list of JSON objects, and `lines(item)`) or a
   `ViewCommand[T]` (`provide()` and `render()`).  `provide()` gathers
   JSON-shaped data and never prints; set `empty` for the line shown
   when there is nothing.  Leave server text as sent in the data and
   sanitize it in `render()`; never put a secret in the data.  A flag
   that only changes the printing (`/trace list -w`) is read in
   `render()`, from `self.args`.
   A command that shows one value can also implement `pipe_data(repl,
   a)`, returning the octets that `/cmd ... | outside-command` sends;
   the REPL then pipes it like a `$` reference (`/var show`, `/result`).
   Their `run()` is `typing.final`; overriding it is refused at import,
   and so is a named command that leaves an abstract method out.  If
   several commands would share a new behaviour, add a base to
   `base.py` with a final `run()`, an `@abstractmethod` for each method
   subclasses implement and a `hook` naming them, rather than copying
   code between handlers.

4. **Follow the rules:**
   - Never print a usage line or parse words yourself.  Raise
     `UsageError("why")` when the words do not fit (the usage of the
     subcommand typed is printed) and `CommandError("what failed")` when
     the command cannot do what was asked.  Both make `--exec` exit 1.
     Sanitize server text before putting it in either.
   - Print server-supplied data only through `repl.show()`, `render.py`,
     `sanitize()` or `safe_json()`.
   - Sizes in output say "octets" (or "characters" for text), never
     "bytes".
   - A number the user types or sees as an index (a block, a message,
     an icon, a choice) counts from 0, and a negative one counts back
     from the last, so `-1` is the newest (decision 0024).  Take it with
     `whole_number` or your own check that allows negatives;
     `positive_number` is only for counts, as in `/trace list n`.
   - Never refuse because the negotiated revision lacks the method.  Send
     it; the session records a note.  Use `repl.session.spec` only to
     choose a default mechanism.
   - Send a request whose reply the command shows with `repl.call(...)`
     (returns the result) or show a whole reply with `repl.show(...)`,
     so `/result` can show and save it and it becomes a numbered result
     for `$` references (decision 0024).  Requests the user does not see
     (fetching lists, reading what a save writes) use `repl.session`.
     Never build JSON-RPC IDs yourself.
   - Fetch lists through `repl.cache`, so unadvertised lists are fetched
     on demand with a note.
   - **Renaming** a command or subcommand: the new name is `name=`, the
     old one goes in `hidden_alias=(...)` so it keeps working but is
     never shown in `/help` or offered by Tab.  A hidden top-level word
     for a subcommand goes in `hidden_top_alias=(...)` on the
     subcommand (`/results` runs `/result list`).

5. **Test** in the file for that area (`tests/test_repl.py`,
   `tests/test_extensions.py`, ...): build a REPL on a fake server with
   the `make_repl` fixture pattern, call `r.handle_line("/name ...")`,
   and assert on `capsys` output and on what the fake logged
   (`read_log(log_path)`).  Check a failure with `r.failures`.  If the
   server side is new, add a scenario key to `tests/fakes/engine.py` and
   document it in the docstring.  `tests/test_commands.py` already checks
   every registered command's usage, errors and grammar.

6. **Docs:** `/help` is the command reference, built from the
   declarations; nothing else lists commands.  `src/mcp_test_driver/topics.py`
   holds only what no declaration can: a topic's `lead` (the commands it
   shows first, when the new one should be among them) and its `forms`,
   lines that are not commands (`$3`, `TOOL key=val`), which
   `tests/test_helptext.py` types at the prompt.  Check the page with
   `/help <topic>` and the search with `/help <word>`.  Mention the command in `docs/user-guide.md` only if it
   introduces a capability worth a sentence there, and update the Driver
   column of `docs/mcp-feature-matrix.md` if it adds support for a spec
   feature.

7. Try it (`try-driver` skill), then run the gate: `uv run ruff check`,
   `uv run ty check`, `uv run pytest`, and `uv run tox run-parallel` if
   completion changed.
