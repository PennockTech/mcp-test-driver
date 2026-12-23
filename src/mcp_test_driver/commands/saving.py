# Copyright 2026 Phil Pennock — see LICENSE file.

"""What every command that writes a file shares (decisions 0017 and 0021).

A save subcommand subclasses `SaveCommand`.  It declares its parameters,
the last of which is where to write, and implements `fetch()`, which
returns a `Payload` (one file) or a `Tree` (files under a directory).
`SaveCommand.run()` is final: it fetches with the trace cut short, writes
with provenance attributes and never through a symlink, refuses to
replace anything without `-f`, and says what it wrote in one line, with
the size in octets.  A save that writes only some of a tree fails, so
`--exec` exits 1.
"""

from __future__ import annotations

import os
from abc import abstractmethod
from collections.abc import Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, final

from ..color import dim, red, yellow
from ..provenance import Provenance, open_tree, replace_file, save_new_file, subdir
from ..render import human_size
from ..sanitize import sanitize
from ..transport.base import trace_truncated
from .base import FORCE, Args, Command, CommandError, _refuse

if TYPE_CHECKING:
    from ..repl import Repl

# A saved body goes to the file, so its trace only needs enough to recognise it.
SAVE_TRACE_LIMIT = 200

# Added to the summary of every save subcommand.
FORCE_HELP = "-f replaces existing files, never writing through a symlink"

UNTRUSTED = "It is server-supplied: treat it as untrusted."
UNTRUSTED_MANY = "They are server-supplied: treat them as untrusted."


def quiet_trace() -> AbstractContextManager[None]:
    """Trace a save's messages cut to SAVE_TRACE_LIMIT octets."""
    return trace_truncated(SAVE_TRACE_LIMIT)


def server_provenance(repl: Repl, mime_type: str | None = None) -> Provenance:
    """Provenance for content read over this session: the endpoint is the referrer (none on stdio)."""
    return Provenance(referrer_url=repl.session.transport.url, mime_type=mime_type)


@dataclass
class Payload:
    """One file to write."""

    data: bytes
    prov: Provenance
    what: str  # what was written, after "Wrote": "block 2", "message 7 (received, JSON)"
    advice: str = UNTRUSTED
    notes: tuple[str, ...] = ()  # more lines, shown dim
    warnings: tuple[str, ...] = ()  # more lines, shown yellow


@dataclass
class Skipped:
    """A file of a tree that will not be written; `why` is printed, unless a finding already says it."""

    why: str = ""


@dataclass
class TreeFile:
    parts: tuple[str, ...]  # its path under the directory, each part already checked as a plain name
    data: bytes


@dataclass
class Tree:
    """Files to write under a directory, made new unless -f is given.  `files` may be
    a generator, so each file is fetched only when its turn comes."""

    files: Iterable[TreeFile | Skipped]
    count: int
    prov: Provenance
    advice: str = UNTRUSTED_MANY


class SaveCommand(Command):
    """A subcommand that writes server content to a file or a directory."""

    hook = "fetch()"
    flags = (FORCE,)

    def __init_subclass__(cls, *, name: str = "", summary: str = "", **kw: Any) -> None:  # noqa: ANN401
        if name:
            last = cls.params[-1] if cls.params else None
            if last is None or last.optional or last.rest or last.many:
                _refuse(cls, "a save's last parameter is where to write: one word, not optional")
            if FORCE not in cls.flags:
                _refuse(cls, "a save takes FORCE (-f) among its flags")
            summary = f"{summary}; {FORCE_HELP}" if summary else ""
        super().__init_subclass__(name=name, summary=summary, **kw)

    @final
    def run(self, repl: Repl, a: Args) -> None:
        path, force = a.path(self.params[-1].name), a.flag("force")
        with quiet_trace():
            got = self.fetch(repl, a)
            repl.cache.flush_notes()
            if isinstance(got, Tree):  # its files may be fetched as they are written
                _write_tree(path, got, force=force)
                return
        write_file(path, got.data, got.prov, force=force)
        print(dim(f"Wrote {got.what} to {path} ({human_size(len(got.data))}).  {got.advice}".rstrip()))
        for line in got.notes:
            print(dim(f"  {line}"))
        for line in got.warnings:
            print(yellow(f"  {line}"))

    @abstractmethod
    def fetch(self, repl: Repl, a: Args) -> Payload | Tree:
        """What to write; raise CommandError to say why there is nothing."""
        raise NotImplementedError


def write_file(path: Path, data: bytes, prov: Provenance, *, force: bool, dir_fd: int | None = None,
               name: str | None = None) -> None:
    """Write one file, raising CommandError to say why not.  dir_fd and name write
    `name` inside an open directory (see provenance.save_new_file)."""
    try:
        (replace_file if force else save_new_file)(path, data, prov, dir_fd=dir_fd, name=name)
    except FileExistsError:
        raise CommandError(f"{path} already exists; use -f to replace it.") from None
    except OSError as e:
        raise CommandError(f"Cannot write {path}: {sanitize(e.strerror or str(e))}") from e


def _write_tree(base: Path, tree: Tree, *, force: bool) -> None:
    try:
        base_fd = open_tree(base, force=force)
    except FileExistsError:
        raise CommandError(f"{base} already exists; use -f to write into it.") from None
    except OSError as e:
        raise CommandError(f"Cannot use {base} as a directory: {sanitize(e.strerror or str(e))}") from e
    written = total = 0
    try:
        for f in tree.files:
            if isinstance(f, Skipped):
                if f.why:
                    print(red(f.why))
                continue
            try:
                dir_fd = subdir(base_fd, list(f.parts[:-1]))
            except OSError as e:
                print(red(f"Cannot make {base.joinpath(*f.parts[:-1])}: {sanitize(e.strerror or str(e))}"))
                continue
            try:
                write_file(base.joinpath(*f.parts), f.data, tree.prov, force=force, dir_fd=dir_fd, name=f.parts[-1])
            except CommandError as e:
                print(red(str(e)))
                continue
            finally:
                os.close(dir_fd)
            written += 1
            total += len(f.data)
    finally:
        os.close(base_fd)
    count = f"{written} of {tree.count}" if written < tree.count else f"{written}"
    print(dim(f"Wrote {count} file{'' if tree.count == 1 else 's'} under {base} ({human_size(total)}).  {tree.advice}"))
    if written < tree.count:
        raise CommandError(f"{tree.count - written} of the files were not saved.")
