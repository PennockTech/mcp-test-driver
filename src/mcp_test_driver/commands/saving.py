# Copyright 2026 Phil Pennock — see LICENSE file.

"""What /app save, /icon save, /resource save and /skills save share: the -f flag and writing the file (decision 0017)."""

from __future__ import annotations

from contextlib import AbstractContextManager
from pathlib import Path

from ..provenance import Provenance, replace_file, save_new_file
from ..sanitize import sanitize
from ..transport.base import trace_truncated
from . import CommandError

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


def save_to_file(path: Path, data: bytes, prov: Provenance, *, force: bool, dir_fd: int | None = None,
                 name: str | None = None) -> None:
    """Write server content for a save subcommand, raising CommandError to say why not.
    dir_fd and name write `name` inside an open directory (see provenance.save_new_file)."""
    try:
        (replace_file if force else save_new_file)(path, data, prov, dir_fd=dir_fd, name=name)
    except FileExistsError:
        raise CommandError(f"{path} already exists; use -f to replace it.") from None
    except OSError as e:
        raise CommandError(f"Cannot write {path}: {sanitize(e.strerror or str(e))}") from e
