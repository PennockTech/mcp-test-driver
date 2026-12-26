# Copyright 2026 Phil Pennock — see LICENSE file.

"""The REPL's builtin commands.

Each command is a class (see base.py); defining it registers it, and one
registry drives dispatch, /help and tab-completion.  Importing this package
loads every command module.
"""

from __future__ import annotations

from .base import (
    ALIASES,
    BUILTIN_PREFIX,
    FORCE,
    GROUPS,
    HIDDEN_ALIASES,
    LINE_ALIASES,
    ON_OFF,
    REGISTRY,
    Arg,
    Args,
    Command,
    CommandError,
    Flag,
    ListCommand,
    OnOffCommand,
    Param,
    UsageError,
    ViewCommand,
    all_words,
    display_tool_name,
    in_group,
    on_off,
    positive_number,
    resolve,
    unalias,
    whole_number,
)

__all__ = [
    "ALIASES", "BUILTIN_PREFIX", "FORCE", "GROUPS", "HIDDEN_ALIASES", "LINE_ALIASES", "ON_OFF", "REGISTRY", "Arg", "Args",
    "Command", "CommandError", "Flag", "ListCommand", "OnOffCommand", "Param", "UsageError", "ViewCommand",
    "all_words", "display_tool_name", "in_group", "on_off", "positive_number", "resolve", "unalias", "whole_number",
]

# Register the command modules.  Imported last: they use the names above.
from . import client, core, diag, events, ext, protocol_cmds, server, streams, trace_history, variables, web  # noqa: E402, F401  # isort: skip
