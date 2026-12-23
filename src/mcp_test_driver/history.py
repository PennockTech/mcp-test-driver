# Copyright 2026 Phil Pennock — see LICENSE file.

"""The opt-in history file: lines typed at the prompt, kept between runs (decision 0025).

Off unless `[history] enabled = true` in a config file or `--history-file
FILE` asks for it; `--no-history` wins over both.  Each server gets its own
file under $XDG_STATE_HOME/mcp-test-driver/history/, named from its URL
(without userinfo, query or fragment, which may hold a credential) or its
stdio command line, so Up recalls the calls made to this server.  Servers
whose config block sets the same `history.shared` name share one file.

Typed lines can hold secrets, which is why it is opt-in, why the directory
is 0700 and the files 0600, and why a line typed with a leading space is
not kept (bash's `ignorespace`).  A directory or file open to others,
owned by someone else, or reached through a symlink is not used.
`--exec` lines never reach it.  It is not the /trace history, which holds
protocol messages, in memory only.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .color import eprint, red
from .completion import ReadlineModule, _get_readline


def default_dir(env: Mapping[str, str] = os.environ) -> Path:
    value = env.get("XDG_STATE_HOME", "")
    base = Path(value) if value and os.path.isabs(value) else Path.home() / ".local/state"
    return base / "mcp-test-driver" / "history"


def target_key(url: str | None, command: Sequence[str] = ()) -> str:
    """A file name for one server: readable host or program, then a digest of the whole target."""
    if url:
        p = urlsplit(url)
        host = (p.hostname or "").lower()
        netloc = f"{host}:{p.port}" if p.port else host
        whole = urlunsplit((p.scheme, netloc, p.path or "/", "", ""))
        label = host or "server"
    else:
        whole = "\0".join(command)
        label = os.path.basename(command[0]) if command else "stdio"
    digest = hashlib.sha256(whole.encode("utf-8", "surrogatepass")).hexdigest()[:20]
    return f"{re.sub(r'[^A-Za-z0-9.-]+', '_', label)[:64]}-{digest}"


def path_for(url: str | None, command: Sequence[str], shared: str | None,
             env: Mapping[str, str] = os.environ) -> Path:
    name = f"shared-{shared}" if shared else target_key(url, command)
    return default_dir(env) / name


class HistoryFile:
    def __init__(self, path: Path, size: int) -> None:
        self.path = path
        self.size = size
        self.usable = False

    def _refuse(self, why: str) -> None:
        eprint(red(f"Warning: history file {self.path} {why}; not using it."))

    def _check(self, path: Path, kind: str) -> bool:
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode):
            self._refuse(f"({path}) is a symlink")
            return False
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            self._refuse(f"({path}) belongs to another user")
            return False
        if stat.S_IMODE(st.st_mode) & 0o077:
            self._refuse(f"({path}) is open to others (mode {oct(stat.S_IMODE(st.st_mode))}, "
                         f"want {'0700' if kind == 'dir' else '0600'})")
            return False
        return True

    def load(self, rl: ReadlineModule | None = None) -> bool:
        """Make sure the file is safe to use, creating it, and read it into readline."""
        rl = rl or _get_readline()
        if rl is None:
            return False
        directory = self.path.parent
        try:
            if not directory.exists():
                directory.mkdir(mode=0o700, parents=True)
            if not self._check(directory, "dir"):
                return False
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            os.close(fd)
            if not self._check(self.path, "file"):
                return False
            # libedit refuses an empty file (it wants its own header line), so a new one is not read.
            if self.path.stat().st_size:
                rl.read_history_file(str(self.path))
        except OSError as e:
            self._refuse(f"cannot be used: {e.strerror or e}")
            return False
        self.usable = True
        return True

    def save(self, rl: ReadlineModule | None = None) -> None:
        rl = rl or _get_readline()
        if rl is None or not self.usable:
            return
        try:
            if not self._check(self.path, "file"):
                return
            # Trim here, not with set_history_length: libedit then writes the
            # file without its header line, and cannot read it back.
            for _ in range(rl.get_current_history_length() - self.size):
                rl.remove_history_item(0)
            rl.write_history_file(str(self.path))
        except OSError as e:
            self._refuse(f"could not be written: {e.strerror or e}")


def forget_last(rl: ReadlineModule | None = None) -> None:
    """Drop the line just typed from the history: it began with a space."""
    rl = rl or _get_readline()
    if rl is None:
        return
    n = rl.get_current_history_length()
    if n > 0:
        rl.remove_history_item(n - 1)
