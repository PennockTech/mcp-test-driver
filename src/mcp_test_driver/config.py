# Copyright 2026 Phil Pennock — see LICENSE file.

"""REPL settings from the config files: defaults, per-server blocks, history (decision 0025).

The files are those of the token cache (tokencache.py): the user's
$XDG_CONFIG_HOME/mcp-test-driver/config.toml, then each
.mcp-test-driver.toml from the git root down to the current directory,
unless the user file says `[config] project_files = false`.

    hints = true                 # the line after each result
    result_value = "json"        # or "envelope": what $ref gives (decision 0024)

    [history]
    enabled = true               # off unless asked for
    size = 2000

    [server."https://*.mcp.example.org/"]
    result_value = "envelope"
    hints = false
    history.shared = "example"   # servers naming the same key share one history

    [server.stdio]               # every stdio server
    hints = false

Every file is read and every block checked, whichever ends up used: a
mistake anywhere is reported.  Settings apply in order: top-level keys,
then each matching server block, file by file and in file order; a later
one overrides an earlier one.  In a URL block, scheme and host must match,
`*` stands for one or more whole host labels, a port given must match
(none given matches any), and the block's path is a prefix of the URL's.
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .color import eprint, yellow
from .tokencache import project_configs, user_config

DEFAULT_HISTORY_SIZE = 2000
# The tables tokencache.py reads; here they are only skipped.
TOKEN_CACHE_TABLES = frozenset({"oauth", "config"})
_SHARED = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


class ConfigError(ValueError):
    """A setting that could not be understood.  The text names the file."""


@dataclass
class Settings:
    hints: bool = True
    result_value: str = "json"
    history: bool = False
    history_size: int = DEFAULT_HISTORY_SIZE
    history_shared: str | None = None
    # Where each setting came from, for messages: (setting, "file [table]").
    sources: list[tuple[str, str]] = field(default_factory=list)


def files(cwd: Path | None = None, env: Mapping[str, str] = os.environ) -> list[tuple[Path, dict[str, Any]]]:
    """Every config file that applies here, parsed, user file first."""
    out: list[tuple[Path, dict[str, Any]]] = []
    user = user_config(env)
    allow_projects = True
    if user.is_file():
        data = _load(user)
        out.append((user, data))
        allow_projects = data.get("config", {}).get("project_files", True) is not False
    if allow_projects:
        out += [(p, _load(p)) for p in project_configs(cwd)]
    return out


def _load(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{path}: {e}") from e


def load(url: str | None, *, stdio: bool, cwd: Path | None = None,
         env: Mapping[str, str] = os.environ) -> Settings:
    """The settings for a server: its URL, or stdio=True for a stdio server."""
    s = Settings()
    layers = files(cwd, env)
    for path, data in layers:
        _apply(s, path, "top level", data, top=True)
    for path, data in layers:
        servers = data.get("server", {})
        if not isinstance(servers, dict):
            raise ConfigError(f"{path}: [server] holds blocks, as [server.\"https://host/\"] or [server.stdio]")
        for pattern, block in servers.items():
            where = f'[server.{pattern}]' if pattern == "stdio" else f'[server."{pattern}"]'
            if not isinstance(block, dict):
                raise ConfigError(f'{path}: {where} must be a table, as [server."https://host/"] or [server.stdio]')
            if pattern != "stdio":
                _check_pattern(path, where, pattern)
            # Check every block, used or not, so a mistake shows before it matters.
            scratch = Settings()
            _apply(scratch, path, where, block, top=False)
            if matches(pattern, url, stdio=stdio):
                _apply(s, path, where, block, top=False)
    return s


_TOP = {"hints", "result_value", "history", "server"} | TOKEN_CACHE_TABLES
_IN_BLOCK = {"hints", "result_value", "history"}


def _apply(s: Settings, path: Path, where: str, table: dict[str, Any], *, top: bool) -> None:
    for key in sorted(set(table) - (_TOP if top else _IN_BLOCK)):
        eprint(yellow(f"Warning: {path}: unknown setting {key!r} in {where}; ignored."))
    if "hints" in table:
        s.hints = _bool(path, where, "hints", table["hints"])
        s.sources.append(("hints", f"{path} {where}"))
    if "result_value" in table:
        value = table["result_value"]
        if value not in ("json", "envelope"):
            raise ConfigError(f'{path}: result_value in {where} is "json" or "envelope", not {value!r}')
        s.result_value = value
        s.sources.append(("result_value", f"{path} {where}"))
    if "history" in table:
        h = table["history"]
        if not isinstance(h, dict):
            raise ConfigError(f"{path}: history in {where} must be a table")
        known = {"enabled", "size"} if top else {"shared"}
        for key in sorted(set(h) - known):
            eprint(yellow(f"Warning: {path}: unknown setting history.{key} in {where}; ignored."))
        if "enabled" in h and top:
            s.history = _bool(path, where, "history.enabled", h["enabled"])
            s.sources.append(("history", f"{path} [history]"))
        if "size" in h and top:
            if not isinstance(h["size"], int) or isinstance(h["size"], bool) or h["size"] < 1:
                raise ConfigError(f"{path}: history.size must be a whole number from 1")
            s.history_size = h["size"]
        if "shared" in h and not top:
            if not isinstance(h["shared"], str) or not _SHARED.fullmatch(h["shared"]):
                raise ConfigError(f"{path}: history.shared in {where} is a name of letters, digits, "
                                  "'.', '_' and '-'")
            s.history_shared = h["shared"]
            s.sources.append(("history.shared", f"{path} {where}"))


def _bool(path: Path, where: str, key: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{path}: {key} in {where} must be true or false")
    return value


def _check_pattern(path: Path, where: str, pattern: str) -> None:
    parts = urlsplit(pattern)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(f"{path}: {where} names a server as an http or https URL, or as stdio")


def matches(pattern: str, url: str | None, *, stdio: bool) -> bool:
    """Whether a server block applies to this server."""
    if pattern == "stdio" or stdio or url is None:
        return pattern == "stdio" and stdio
    p, u = urlsplit(pattern), urlsplit(url)
    if p.scheme != u.scheme or not u.hostname:
        return False
    try:
        if p.port is not None and p.port != u.port:
            return False
    except ValueError:
        return False
    if not _host_matches(p.hostname or "", u.hostname):
        return False
    prefix, path = p.path or "/", u.path or "/"
    if prefix.endswith("/"):
        return path.startswith(prefix) or path + "/" == prefix
    return path == prefix or path.startswith(prefix + "/")


def _host_matches(pattern: str, host: str) -> bool:
    """`*` stands for one or more whole labels, anywhere in the name."""
    regex = r"\.".join(r"[^.]+(?:\.[^.]+)*" if label == "*" else re.escape(label) for label in pattern.split("."))
    return re.fullmatch(regex, host, re.IGNORECASE) is not None
