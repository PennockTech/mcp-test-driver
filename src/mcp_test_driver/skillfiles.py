# Copyright 2026 Phil Pennock — see LICENSE file.

"""Skills (SEP-2640) as directories: naming them, and writing one out safely.

A skill's `uri` names its SKILL.md; the skill's root is that URI without
`/SKILL.md`, and every file in its `resources` manifest MUST sit under
that root.  `skill://<skill-path>/<file-path>`: the skill path may have
several segments (`acme/billing/refunds`), the last of which is the
skill's name.

File paths come from the server, so before one becomes a local path it
must be a plain relative path: no empty, `.` or `..` segments, nothing
that percent-decodes to a separator, no NUL or backslash.  The tree is
written through directory file descriptors, each opened with O_NOFOLLOW,
so a symlink placed in the target directory cannot redirect a write
outside it: the same confinement Go's `os.Root` gives, built from
openat with O_NOFOLLOW on each component.
"""

from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

SKILL_MD = "SKILL.md"
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


@dataclass(frozen=True)
class Skill:
    uri: str  # the SKILL.md URI
    root: str  # uri without /SKILL.md
    path: str  # root without its scheme: acme/billing/refunds
    name: str  # frontmatter name, or the last path segment
    entry: dict[str, Any]

    @property
    def files(self) -> list[dict[str, Any]] | None:
        """The manifest's file entries, or None when it is "dynamic" or missing."""
        res = self.entry.get("resources")
        return [f for f in res if isinstance(f, dict)] if isinstance(res, list) else None


def skill_of(entry: dict[str, Any]) -> Skill | None:
    uri = entry.get("uri")
    if not isinstance(uri, str) or not uri.endswith("/" + SKILL_MD):
        return None
    root = uri[: -len(SKILL_MD) - 1]
    path = root.split("://", 1)[1] if "://" in root else root
    fm = entry.get("frontmatter")
    name = fm.get("name") if isinstance(fm, dict) else None
    return Skill(uri, root, path, name if isinstance(name, str) and name else path.rsplit("/", 1)[-1], entry)


def relative_parts(skill: Skill, file_uri: str) -> list[str] | None:
    """The local path segments for a file of the skill, or None if it is outside or unsafe."""
    prefix = skill.root + "/"
    if not file_uri.startswith(prefix):
        return None
    parts = [unquote(p) for p in file_uri[len(prefix):].split("/")]
    for p in parts:
        if p in ("", ".", "..") or "/" in p or "\\" in p or "\0" in p:
            return None
    return parts


@dataclass(frozen=True)
class Target:
    """What a /skills save source names: a whole skill, or one file's URI."""

    skill: Skill | None
    file_uri: str | None


def resolve(source: str, skills: list[Skill]) -> Target | str:
    """Resolve a skill name or path (whole skill), `<skill>/<file-path>` or a URI (one file).
    Returns a Target, or a message saying why not."""
    if "://" in source:
        whole = [s for s in skills if s.root == source]
        return Target(whole[0], None) if whole else Target(None, source)
    exact = [s for s in skills if s.path == source] or [s for s in skills if s.name == source]
    if len(exact) == 1:
        return Target(exact[0], None)
    if len(exact) > 1:
        return f"{len(exact)} skills are named {source!r}; give the path: " + ", ".join(s.path for s in exact)
    # The longest skill path (or name) in front wins, so a file of a nested skill goes to it.
    found = {(len(key), s.root, source[len(key) + 1:]) for s in skills for key in {s.path, s.name}
             if source.startswith(key + "/")}
    if not found:
        return f"No listed skill matches {source!r}; /skills lists them."
    longest = max(n for n, _, _ in found)
    best = sorted((root, rest) for n, root, rest in found if n == longest)
    if len(best) > 1:
        return f"{source!r} could be in any of " + ", ".join(r for r, _ in best) + "; give the skill's path."
    return Target(None, f"{best[0][0]}/{best[0][1]}")


def open_tree(base: Path, *, force: bool) -> int:
    """An fd for base, created new; with force an existing directory (not a symlink) is reused.
    The caller closes it.  Raises FileExistsError or OSError."""
    try:
        os.mkdir(base)
    except FileExistsError:
        if not force:
            raise
    return os.open(base, _DIR_FLAGS)


def subdir(base_fd: int, parts: list[str]) -> int:
    """A new fd for the directory parts/... under base_fd, made as needed, never through a symlink.
    The caller closes it.  Raises OSError (ELOOP or ENOTDIR for a symlink or file in the way)."""
    fd = os.dup(base_fd)
    try:
        for p in parts:
            with contextlib.suppress(FileExistsError):
                os.mkdir(p, 0o777, dir_fd=fd)
            nxt = os.open(p, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd
