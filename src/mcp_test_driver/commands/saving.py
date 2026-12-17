# Copyright 2026 Phil Pennock — see LICENSE file.

"""What /app save and /icon save share: the -f flag and writing the file (decision 0017)."""

from __future__ import annotations

from contextlib import AbstractContextManager
from pathlib import Path

from ..color import red
from ..provenance import Provenance, replace_file, save_new_file
from ..sanitize import sanitize
from ..transport.base import trace_truncated

# A saved body goes to the file, so its trace only needs enough to recognise it.
SAVE_TRACE_LIMIT = 200


def quiet_trace() -> AbstractContextManager[None]:
    """Trace a save's messages cut to SAVE_TRACE_LIMIT octets."""
    return trace_truncated(SAVE_TRACE_LIMIT)


def save_args(words: list[str]) -> tuple[bool, list[str]]:
    """Split a save subcommand's arguments into the -f flag and the rest; -f only comes first."""
    if words[:1] == ["-f"]:
        return True, words[1:]
    return False, words


def save_to_file(path: Path, data: bytes, prov: Provenance, *, force: bool) -> bool:
    """Write server content for a save subcommand; print why not and return False on failure."""
    try:
        (replace_file if force else save_new_file)(path, data, prov)
    except FileExistsError:
        print(red(f"{path} already exists; use -f to replace it."))
        return False
    except OSError as e:
        print(red(f"Cannot write {path}: {sanitize(e.strerror or str(e))}"))
        return False
    return True
