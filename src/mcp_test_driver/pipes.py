# Copyright 2026 Phil Pennock — see LICENSE file.

"""Sending a value to an outside command: `$x | jq .name`, `$x |! less` (decision 0024).

The value goes in as plain JSON, octet for octet: sanitizing it would
corrupt what jq is asked to query.  What comes back is untrusted, because
`jq -r` prints server strings as they are, so:

- `|`   the command's stdout and stderr are captured and printed through
        sanitize().
- `|!`  stdout goes straight to the terminal, for a pager such as `less -R`
        or `jless` that owns the screen.  stderr is still captured and
        sanitized: error messages echo input too.  It is written at the
        first pipe or the last one, where the pager is: `$x |! less` and
        `$x | jq -r .name |! less` mean the same.  The shell never sees
        it; anywhere else in the pipeline it is refused.

The command line runs under /bin/sh, as typed.  While it runs, Ctrl-C goes
to it and not to the REPL, so quitting a pager does not end the session;
Ctrl-Z stops it and the REPL together, and `fg` resumes both.
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, TextIO

from .sanitize import sanitize

if TYPE_CHECKING:
    from collections.abc import Generator

    from .messages import JsonValue

SHELL = "/bin/sh"


@dataclass(frozen=True)
class Pipe:
    left: str  # what produces the value
    command: str  # the shell command line, as typed but for a last |!
    raw: bool  # |!: stdout straight to the terminal


class PipeError(ValueError):
    """A pipeline we will not hand to the shell.  The text is safe to print."""


# Programs that want the terminal; through a plain `|` they get none.
PAGERS = frozenset({"less", "more", "most", "pg", "jless", "fx", "ov"})


def split(line: str) -> Pipe | None:
    """Split at the first `|` outside quotes and brackets, or None if there is none."""
    quote = ""
    depth = 0
    for i, c in enumerate(line):
        if quote:
            if c == "\\":
                continue
            if c == quote and line[i - 1] != "\\":
                quote = ""
        elif c in "\"'":
            quote = c
        elif c in "[{":
            depth += 1
        elif c in "]}":
            depth = max(depth - 1, 0)
        elif c == "|" and depth == 0:
            raw = line[i + 1:i + 2] == "!"
            return Pipe(line[:i].strip(), line[i + (2 if raw else 1):].strip(), raw)
    return None


def shell_pipes(command: str) -> list[int]:
    """Where the shell's own `|` operators are: not quoted, not escaped, not half of `||`."""
    found: list[int] = []
    quote = ""
    i = 0
    while i < len(command):
        c = command[i]
        if quote == "'":
            quote = "" if c == "'" else quote
        elif c == "\\":
            i += 1  # the next character is taken literally (in "" too, near enough)
        elif quote == '"':
            quote = "" if c == '"' else quote
        elif c in "\"'":
            quote = c
        elif c == "|":
            if command[i + 1:i + 2] == "|":
                i += 1  # || is "or"
            elif command[i - 1:i] != "|" or i == 0:
                found.append(i)
        i += 1
    return found


def settle(pipe: Pipe) -> Pipe:
    """Take a `|!` at the command's last pipe as ours, so the shell gets a plain `|`."""
    at = shell_pipes(pipe.command)
    bangs = [i for i in at if pipe.command[i + 1:i + 2] == "!"]
    if not bangs:
        return pipe
    if bangs != [at[-1]]:
        raise PipeError("|! goes at the first pipe or the last one, where the pager is, "
                        "as $x | jq -r . |! less.")
    i = at[-1]
    return Pipe(pipe.left, pipe.command[:i + 1] + pipe.command[i + 2:], True)


def pager_hint(pipe: Pipe) -> str | None:
    """When a pager ends a plain `|`, say why it showed no screen."""
    if pipe.raw:
        return None
    at = shell_pipes(pipe.command)
    last = pipe.command[at[-1] + 1:] if at else pipe.command
    words = last.split()
    program = words[0].rsplit("/", 1)[-1] if words else ""
    if program not in PAGERS:
        return None
    return f"{program} gets the terminal only with |!, as …|! {program}"


def as_json(value: JsonValue) -> bytes:
    """A value as the JSON a command reads: pretty, UTF-8, \\u escapes only where UTF-8 cannot go."""
    text = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate from the server
        return (json.dumps(value, indent=2) + "\n").encode("ascii")


def as_text(value: JsonValue) -> bytes:
    """A string as a command reads it after `:text`: UTF-8, ending in a newline, as `jq -r` gives it."""
    text = str(value)
    return (text if text.endswith("\n") else text + "\n").encode("utf-8", "replace")


@contextmanager
def _interrupts_go_to_the_command() -> Generator[None]:
    # A handler, not SIG_IGN: an ignored signal stays ignored in the child, a handled one
    # is reset to the default when the child starts.
    previous = signal.signal(signal.SIGINT, lambda signum, frame: None)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


def run(data: bytes, pipe: Pipe) -> int:
    """Run the pipe's command with data on its stdin; return its exit status."""
    with _interrupts_go_to_the_command():
        proc = subprocess.run([SHELL, "-c", pipe.command], input=data, check=False,
                              stdout=None if pipe.raw else subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.stdout:
        _print(proc.stdout, sys.stdout)
    if proc.stderr:
        _print(proc.stderr, sys.stderr)
    return proc.returncode


def _print(data: bytes, stream: TextIO) -> None:
    text = sanitize(data.decode("utf-8", "replace"))
    print(text, end="" if text.endswith("\n") else "\n", file=stream)
