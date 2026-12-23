# Copyright 2026 Phil Pennock — see LICENSE file.

"""The opt-in OAuth credential cache, and the settings that turn it on.

Off unless something asks for it, so test harnesses see no state carried
between runs.  In order, first answer wins:

  1. --no-token-cache, or --token-cache FILE (that file and nowhere else)
  2. $MCP_TEST_DRIVER_TOKEN_CACHE (1/0, true/false, yes/no, on/off)
  3. `[oauth] token_cache` in the config files, read in layers, later
     ones overriding: $XDG_CONFIG_HOME/mcp-test-driver/config.toml, then
     each .mcp-test-driver.toml from the enclosing git checkout's root
     down to the current directory (only the current directory outside a
     checkout).  The user file alone can set `[config] project_files =
     false`, which skips the project files entirely.

A config file holds no secrets and cannot move the cache, so a project
file committed by accident does no harm; only the command line names a
file.  Even so, a project file usually should not be committed: whether
to keep credentials between runs is each user's own choice, not one to
make for everyone who clones the checkout, and that is why the user file
can turn project files off.  Otherwise the cache
lives in $XDG_STATE_HOME/mcp-test-driver/tokens (default
~/.local/state/...), a directory of mode 0700 with one file of mode 0600
per issuer, resource and client.  A file holds the client registration,
the token endpoint and the refresh token; never an access token, which
is minted afresh from the refresh token on each run.  A file or
directory that others can read, or that another user owns, is ignored
with a warning.  Design and reasons: docs/decisions/0019.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import time
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .color import eprint, red, yellow

CONFIG_NAME = ".mcp-test-driver.toml"
ENV_VAR = "MCP_TEST_DRIVER_TOKEN_CACHE"
FORMAT_VERSION = 1

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off", ""})
_KEYS = {"oauth": frozenset({"token_cache"}), "config": frozenset({"project_files"})}
# Read and checked by config.py, so skipped here.
REPL_SETTINGS = frozenset({"hints", "result_value", "history", "server"})


class CacheConfigError(ValueError):
    """A setting that turns the cache on or off could not be understood."""


# ── where things live ──────────────────────────────────────────────────


def _xdg(var: str, fallback: str, env: Mapping[str, str]) -> Path:
    # The XDG spec says a relative value is invalid and must be ignored.
    value = env.get(var, "")
    return Path(value) if value and os.path.isabs(value) else Path.home() / fallback


def default_dir(env: Mapping[str, str] = os.environ) -> Path:
    return _xdg("XDG_STATE_HOME", ".local/state", env) / "mcp-test-driver" / "tokens"


def user_config(env: Mapping[str, str] = os.environ) -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config", env) / "mcp-test-driver" / "config.toml"


def project_configs(cwd: Path | None = None) -> list[Path]:
    """The project config files that apply here, outermost first."""
    here = (cwd or Path.cwd()).resolve()
    chain = [here, *here.parents]
    root = next((d for d in chain if (d / ".git").exists()), None)
    dirs = chain[: chain.index(root) + 1] if root else [here]
    return [d / CONFIG_NAME for d in reversed(dirs) if (d / CONFIG_NAME).is_file()]


# ── turning it on ──────────────────────────────────────────────────────


@dataclass
class Setting:
    enabled: bool
    # What decided it, for messages: a flag, the variable or a file path.
    source: str


def _parse_bool(value: str, source: str) -> bool:
    v = value.strip().lower()
    if v in _TRUE:
        return True
    if v in _FALSE:
        return False
    raise CacheConfigError(f"{source}: expected 1/0, true/false, yes/no or on/off, got {value!r}")


def read_config(path: Path, *, user: bool) -> dict[str, dict[str, bool]]:
    """The known settings in one config file, as {table: {key: value}}."""
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise CacheConfigError(f"{path}: {e}") from e
    out: dict[str, dict[str, bool]] = {}
    for name, table in data.items():
        if name in REPL_SETTINGS:
            continue
        if name not in _KEYS or (name == "config" and not user):
            # Only the user's own file may decide whether project files count.
            where = "only in the user config file" if name == "config" else "unknown"
            eprint(yellow(f"Warning: {path}: [{name}] is {where}; ignored."))
            continue
        if not isinstance(table, dict):
            raise CacheConfigError(f"{path}: [{name}] must be a table")
        for key in sorted(set(table) - _KEYS[name]):
            eprint(yellow(f"Warning: {path}: unknown setting {name}.{key}; ignored."))
        for key in _KEYS[name] & set(table):
            if not isinstance(table[key], bool):
                raise CacheConfigError(f"{path}: {name}.{key} must be true or false")
            out.setdefault(name, {})[key] = table[key]
    return out


def configured(cwd: Path | None = None, env: Mapping[str, str] = os.environ) -> Setting:
    """The setting from the environment and config files, ignoring flags."""
    if ENV_VAR in env:
        return Setting(_parse_bool(env[ENV_VAR], f"${ENV_VAR}"), f"${ENV_VAR}")
    setting = Setting(False, "default")
    user = user_config(env)
    allow_projects = True
    if user.is_file():
        settings = read_config(user, user=True)
        allow_projects = settings.get("config", {}).get("project_files", True)
        if "token_cache" in settings.get("oauth", {}):
            setting = Setting(settings["oauth"]["token_cache"], str(user))
    if allow_projects:
        for path in project_configs(cwd):
            value = read_config(path, user=False).get("oauth", {}).get("token_cache")
            if value is not None:
                setting = Setting(value, str(path))
    return setting


def resolve(flag: str | None, disable: bool, cwd: Path | None = None,
            env: Mapping[str, str] = os.environ) -> TokenCache | None:
    """The cache to use, or None.  `flag` is --token-cache's FILE, if given."""
    if disable:
        return None
    if flag is not None:
        return FileCache(Path(flag).expanduser())
    return DirCache(default_dir(env)) if configured(cwd, env).enabled else None


# ── the cache itself ───────────────────────────────────────────────────


def entry_key(issuer: str, resource: str, client_id: str) -> str:
    """One name per issuer, resource and client: a file name in a DirCache."""
    digest = hashlib.sha256("\n".join((issuer, resource, client_id)).encode()).hexdigest()[:20]
    host = re.sub(r"[^A-Za-z0-9.-]+", "_", urlsplit(resource).hostname or "server")[:64]
    return f"{host}-{digest}.json"


@dataclass
class Entry:
    issuer: str
    resource: str
    client: dict[str, Any]
    token_endpoint: str | None
    refresh_token: str
    scope: str | None = None
    saved_at: float = field(default_factory=time.time)
    # Where it was read from or written to, for messages.
    path: Path | None = None

    @property
    def key(self) -> str:
        return entry_key(self.issuer, self.resource, str(self.client["client_id"]))

    def to_json(self) -> dict[str, Any]:
        return {
            "version": FORMAT_VERSION,
            "issuer": self.issuer,
            "resource": self.resource,
            "client": self.client,
            "token_endpoint": self.token_endpoint,
            "refresh_token": self.refresh_token,
            "scope": self.scope,
            "saved_at": self.saved_at,
        }

    @classmethod
    def from_json(cls, data: Any, path: Path) -> Entry | None:
        if not isinstance(data, dict) or data.get("version") != FORMAT_VERSION:
            return None
        client = data.get("client")
        strings = ("issuer", "resource", "refresh_token")
        if not all(isinstance(data.get(k), str) for k in strings) or not isinstance(client, dict) \
                or not isinstance(client.get("client_id"), str):
            return None
        endpoint, scope, saved = data.get("token_endpoint"), data.get("scope"), data.get("saved_at")
        return cls(
            issuer=data["issuer"],
            resource=data["resource"],
            client=client,
            token_endpoint=endpoint if isinstance(endpoint, str) else None,
            refresh_token=data["refresh_token"],
            scope=scope if isinstance(scope, str) else None,
            saved_at=float(saved) if isinstance(saved, (int, float)) else 0.0,
            path=path,
        )


def _ours(st: os.stat_result) -> bool:
    return not hasattr(os, "getuid") or st.st_uid == os.getuid()


def _write_atomically(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


class TokenCache:
    """Refresh-token storage, checked on every read and write."""

    def __init__(self, location: Path) -> None:
        self.location = location
        self._warned: set[Path] = set()

    def _warn(self, path: Path, why: str) -> None:
        if path not in self._warned:
            self._warned.add(path)
            eprint(red(f"Warning: token cache {path} {why}; not using it."))

    def _safe(self, path: Path, st: os.stat_result, kind: str) -> bool:
        if not _ours(st):
            self._warn(path, "belongs to another user")
            return False
        loose = stat.S_IMODE(st.st_mode) & 0o077
        if loose:
            limit = "0700" if kind == "dir" else "0600"
            self._warn(path, f"is open to others (mode {oct(stat.S_IMODE(st.st_mode))}, want {limit})")
            return False
        return True

    def _read_json(self, path: Path) -> Any:
        """Parsed JSON, if the file is a regular file only we can read; else None."""
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError as e:
            if path.is_symlink():
                self._warn(path, "is a symbolic link")
            elif path.exists():
                self._warn(path, f"cannot be read ({e.strerror})")
            return None
        with os.fdopen(fd) as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or not self._safe(path, st, "file"):
                return None
            try:
                return json.load(f)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                return None

    def entries(self) -> list[Entry]:
        raise NotImplementedError

    def load(self, resource: str, client_id: str | None = None) -> Entry | None:
        """The newest entry for this resource (and client, if one is required)."""
        found = [e for e in self.entries() if e.resource == resource
                 and (client_id is None or e.client.get("client_id") == client_id)]
        return max(found, key=lambda e: e.saved_at, default=None)

    def save(self, entry: Entry) -> Path | None:
        raise NotImplementedError

    def delete(self, key: str) -> None:
        raise NotImplementedError

    def forget(self, resource: str | None = None) -> int:
        """Delete every entry, or every entry for one resource; how many went."""
        raise NotImplementedError


class DirCache(TokenCache):
    """A 0700 directory with one 0600 file per issuer, resource and client: the default."""

    def _dir_ok(self) -> bool:
        try:
            st = os.lstat(self.location)
        except FileNotFoundError:
            return False
        if not stat.S_ISDIR(st.st_mode):
            self._warn(self.location, "is not a directory")
            return False
        return self._safe(self.location, st, "dir")

    def _files(self) -> list[Path]:
        try:
            return sorted(p for p in self.location.iterdir() if p.suffix == ".json" and not p.name.startswith("."))
        except OSError:
            return []

    def entries(self) -> list[Entry]:
        if not self._dir_ok():
            return []
        return [e for p in self._files() if (e := Entry.from_json(self._read_json(p), p)) is not None]

    def save(self, entry: Entry) -> Path | None:
        if not self.location.exists():
            self.location.parent.mkdir(parents=True, exist_ok=True)
            try:
                self.location.mkdir(mode=0o700)
            except FileExistsError:
                pass
        if not self._dir_ok():
            return None
        path = self.location / entry.key
        _write_atomically(path, entry.to_json())
        entry.path = path
        return path

    def delete(self, key: str) -> None:
        (self.location / key).unlink(missing_ok=True)

    def forget(self, resource: str | None = None) -> int:
        """Permissions are not checked: removing a file is safe whoever could read it."""
        gone = 0
        candidates = self._files()
        if resource is None and self.location.is_dir():
            candidates += sorted(self.location.glob(".*.tmp"))
        for p in candidates:
            if resource is not None:
                try:
                    data = json.loads(p.read_text())
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(data, dict) or data.get("resource") != resource:
                    continue
            p.unlink(missing_ok=True)
            gone += 1
        if resource is None:
            try:
                self.location.rmdir()
            except OSError:
                pass
        return gone


class FileCache(TokenCache):
    """One 0600 file holding every entry, keyed as a DirCache names its files.

    For --token-cache FILE: a harness can seed one file per run.  A file
    in neither this format nor the older one (keyed by server URL, which
    held access tokens) is never overwritten.
    """

    def _document(self) -> tuple[dict[str, Any], bool]:
        """(entries by key, whether we may write the file)."""
        if not self.location.exists() and not self.location.is_symlink():
            return {}, True
        data = self._read_json(self.location)
        if isinstance(data, dict) and data.get("version") == FORMAT_VERSION \
                and isinstance(data.get("entries"), dict):
            return data["entries"], True
        if isinstance(data, dict) and data.get("version") is None and all(
                isinstance(v, dict) and {"tokens", "registration"} & set(v) for v in data.values()):
            return {}, True  # the older format: replaced, never read
        if data is not None:
            self._warn(self.location, "is not an mcp-test-driver token cache")
        return {}, False

    def entries(self) -> list[Entry]:
        raw, _ = self._document()
        return [e for v in raw.values() if (e := Entry.from_json(v, self.location)) is not None]

    def _write(self, raw: dict[str, Any]) -> None:
        _write_atomically(self.location, {"version": FORMAT_VERSION, "entries": raw})

    def save(self, entry: Entry) -> Path | None:
        raw, writable = self._document()
        if not writable:
            return None
        raw[entry.key] = entry.to_json()
        self._write(raw)
        entry.path = self.location
        return self.location

    def delete(self, key: str) -> None:
        raw, writable = self._document()
        if writable and raw.pop(key, None) is not None:
            self._write(raw)

    def forget(self, resource: str | None = None) -> int:
        raw, writable = self._document()
        if not writable:
            return 0
        if resource is None:
            if self.location.exists():
                self.location.unlink()
            return len(raw)
        keep = {k: v for k, v in raw.items() if not (isinstance(v, dict) and v.get("resource") == resource)}
        if len(keep) != len(raw):
            self._write(keep)
        return len(raw) - len(keep)
