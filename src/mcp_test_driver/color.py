# Copyright 2026 Phil Pennock — see LICENSE file.

"""ANSI color helpers for terminal output."""

import re
import sys
from typing import IO


def _colour(code: str, s: str, stream: IO[str]) -> str:
    if stream.isatty():
        return f"\033[{code}m{s}\033[0m"
    return s


def _err(code: str, s: str) -> str:
    return _colour(code, s, sys.stderr)


def _out(code: str, s: str) -> str:
    return _colour(code, s, sys.stdout)


def cyan(s: str) -> str:
    return _err("36", s)


def yellow(s: str) -> str:
    return _err("33", s)


def bold_err(s: str) -> str:
    return _err("1", s)


def bold(s: str) -> str:
    return _out("1", s)


def red(s: str) -> str:
    return _out("31", s)


def dim(s: str) -> str:
    return _out("2", s)


def green(s: str) -> str:
    return _out("32", s)


def eprint(*args: object) -> None:
    print(*args, file=sys.stderr)


def cyan_out(s: str) -> str:
    return _out("36", s)


def yellow_out(s: str) -> str:
    return _out("33", s)


_JSON_TOKEN = re.compile(r'("(?:\\.|[^"\\])*")(\s*:)?|(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)|\b(true|false|null)\b')


def _paint(m: re.Match[str]) -> str:
    if m[1] is not None:
        return f"\033[34;1m{m[1]}\033[0m{m[2]}" if m[2] else f"\033[32m{m[1]}\033[0m"
    if m[3] is not None:
        return f"\033[36m{m[3]}\033[0m"
    return f"\033[35m{m[4]}\033[0m"


def colour_json(text: str) -> str:
    """Colour JSON for the terminal: keys, strings, numbers and literals; plain without one.
    Colour the output of safe_json(): every escape code in the result is then our own."""
    return _JSON_TOKEN.sub(_paint, text) if sys.stdout.isatty() else text
