# Copyright 2026 Phil Pennock — see LICENSE file.

"""The opt-in OAuth credential cache, and the settings that turn it on.

Off unless something asks for it, so test harnesses see no state carried
between runs.  In order, first answer wins:

  1. --no-token-cache, or --token-cache[=DIR]
  2. $MCP_TEST_DRIVER_TOKEN_CACHE (1/0, true/false, yes/no, on/off)
  3. `[oauth] token_cache` in the config files, read in layers, later
     ones overriding: $XDG_CONFIG_HOME/mcp-test-driver/config.toml, then
     each .mcp-test-driver.toml from the enclosing git checkout's root
     down to the current directory (only the current directory outside a
     checkout).  The user file alone can set `[config] project_files =
     false`, which skips the project files entirely.

A config file holds no secrets and cannot move the cache, so committing
one is safe.  The cache lives in $XDG_STATE_HOME/mcp-test-driver/tokens
(default ~/.local/state/...), a directory of mode 0700 with one file of
mode 0600 per issuer, resource and client.  A file holds the client
registration, the token endpoint and the refresh token; never an access
token, which is minted afresh from the refresh token on each run.  A
file or directory that others can read, or that another user owns, is
ignored with a warning.  Design and reasons: docs/decisions/0019.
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


def resolve_dir(flag: str | None, disable: bool, cwd: Path | None = None,
                env: Mapping[str, str] = os.environ) -> Path | None:
    """The cache directory to use, or None for no cache.

    `flag` is --token-cache's value: None when absent, "" for the default
    directory.
    """
    if disable:
        return None
    if flag is not None:
        return Path(flag).expanduser() if flag else default_dir(env)
    return default_dir(env) if configured(cwd, env).enabled else None


# ── the cache itself ───────────────────────────────────────────────────


@dataclass
class Entry:
    issuer: str
    resource: str
    client: dict[str, Any]
    token_endpoint: str | None
    refresh_token: str
    scope: str | None = None
    saved_at: float = field(default_factory=time.time)
    path: Path | None = None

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


class TokenCache:
    """One directory of credential files, checked on every read and write."""

    def __init__(self, directory: Path) -> None:
        self.dir = directory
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

    def _dir_ok(self) -> bool:
        try:
            st = os.lstat(self.dir)
        except FileNotFoundError:
            return False
        if not stat.S_ISDIR(st.st_mode):
            self._warn(self.dir, "is not a directory")
            return False
        return self._safe(self.dir, st, "dir")

    @staticmethod
    def filename(issuer: str, resource: str, client_id: str) -> str:
        digest = hashlib.sha256("\n".join((issuer, resource, client_id)).encode()).hexdigest()[:20]
        host = re.sub(r"[^A-Za-z0-9.-]+", "_", urlsplit(resource).hostname or "server")[:64]
        return f"{host}-{digest}.json"

    def _files(self) -> list[Path]:
        try:
            return sorted(p for p in self.dir.iterdir() if p.suffix == ".json" and not p.name.startswith("."))
        except OSError:
            return []

    def _read(self, path: Path) -> Entry | None:
        """An entry, if the file is a regular file only we can read."""
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError:
            return None
        with os.fdopen(fd) as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or not self._safe(path, st, "file"):
                return None
            try:
                return Entry.from_json(json.load(f), path)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                return None

    def load(self, resource: str, client_id: str | None = None) -> Entry | None:
        """The newest entry for this resource (and client, if one is required)."""
        if not self._dir_ok():
            return None
        found = [e for p in self._files() if (e := self._read(p)) is not None and e.resource == resource
                 and (client_id is None or e.client.get("client_id") == client_id)]
        return max(found, key=lambda e: e.saved_at, default=None)

    def save(self, entry: Entry) -> Path | None:
        if not self.dir.exists():
            self.dir.parent.mkdir(parents=True, exist_ok=True)
            try:
                self.dir.mkdir(mode=0o700)
            except FileExistsError:
                pass
        if not self._dir_ok():
            return None
        path = self.dir / self.filename(entry.issuer, entry.resource, str(entry.client["client_id"]))
        tmp = self.dir / f".{path.name}.{secrets.token_hex(4)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp, flags, 0o600)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(entry.to_json(), f, indent=2)
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        entry.path = path
        return path

    def delete(self, path: Path) -> None:
        if path.parent == self.dir:
            path.unlink(missing_ok=True)

    def forget(self, resource: str | None = None) -> list[Path]:
        """Delete every entry, or every entry for one resource; the paths deleted.

        Permissions are not checked: removing a file is safe whoever could
        read it.  Leftover temporary files go too.
        """
        gone = []
        candidates = self._files()
        if resource is None and self.dir.is_dir():
            candidates += sorted(p for p in self.dir.glob(".*.tmp"))
        for p in candidates:
            if not p.is_file() and not p.is_symlink():
                continue
            if resource is not None:
                try:
                    data = json.loads(p.read_text())
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(data, dict) or data.get("resource") != resource:
                    continue
            p.unlink(missing_ok=True)
            gone.append(p)
        if resource is None:
            try:
                self.dir.rmdir()
            except OSError:
                pass
        return gone
