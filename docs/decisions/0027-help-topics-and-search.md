# 0027: `/help` fits a screen; topics and search lead to the rest, all built from the declarations

Status: Accepted (2026-12-26)

## Context

`/help` had grown to 83 lines, up to 128 columns wide, with nothing on
`$` references.  Someone who knew the task ("the list of results so
far") but not the command's name had no way to find it.

## Decision

- Every command belongs to a topic: `group=` names one in `topics.py`,
  and a command without one is refused at import (0021).
- On a terminal, `/help` shows names only, in panels: as many across as
  fit, up to four; one label per topic when two do not fit.  It stays
  within 24 lines at 50 columns or more.  A panel's title is the command
  that opens the topic (`/help results`), so it explains itself.
- `/help topics` lists the topics alphabetically, each with a sentence on
  what it covers.  The sentence is part of the topic's definition, and a
  topic without one is refused at import.
- Without a terminal, `/help` is `/help all`: every command on a line of
  its own, never wrapped, for `grep`.
- `/help WORDS`, when the words name nothing, searches topics, commands,
  subcommands, `$MCP` fields, options and the server's tools.  Words people use
  that the summary lacks go in `also=`; they are never shown.
- What no command declares (tool calls, `$` references) is written once,
  in `topics.py`, and a test types every form at the prompt.
- The `cli` topic is the command-line options, read from the argument
  parser, each with the command or setting that does the same
  (`cli.AT_PROMPT`, `cli.IN_CONFIG`).  Search and `/help --name` find them.
- A topic may have other names (`/help tools` opens `calling`); Tab offers
  only its own.  Each page names related topics.
- A command's page names the other commands of its topic.  `help`, `-h` or
  `--help` after a command shows its page, but only when the words do not
  fit the command: `/read help` still reads a resource called help.
- A builtin typed without its slash (`help`, `?`) is an unknown tool, and
  the error names the command.
- A server's tool wins over a topic of the same name, with a line saying
  so; `/help topic NAME` always reaches the topic.  Tool text is
  sanitized (0004) and listed apart from ours.
- A hidden alias may match a search, but only the current name is shown.
- F1 puts back the line it was pressed on.  A topic or a search typed
  after `/help` is not put back: the prompt could not run it.

## Consequences

- A new command appears in its panel, its topic and the search with no
  help text to write; one that people cannot find needs an `also=`.
- A new panel entry can push the overview past a screen: the size is
  tested, so the panel or the grouping has to change then.
- Tests: `tests/test_helptext.py`.
