# Copyright 2026 Phil Pennock — see LICENSE file.

"""Variables, and the hint shown after each result (decision 0024).

`$name := $ref` at the prompt is the everyday way to set a variable; /var
and /let are the command forms, and /var also lists, shows, explains and
saves them.  References are parsed and resolved in values.py.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from ..color import bold, colour_json, dim
from ..messages import JsonObject, JsonValue
from ..pipes import as_json
from ..render import human_size
from ..sanitize import safe_json, sanitize
from ..tracelog import serialize
from ..values import Result, ResultsNode, Tree, keys_of, plain, resolve, results_listing
from . import Args, Command, ListCommand, OnOffCommand, Param, ViewCommand
from .saving import UNTRUSTED, Payload, SaveCommand, server_provenance

if TYPE_CHECKING:
    from ..repl import Repl

REF = Param("ref", optional=True, shown="[$ref]")
REF_REQUIRED = Param("ref", shown="<$ref>")
NAME = Param("name", convert=lambda w: w.removeprefix("$"), shown="<name>")


def describe(value: JsonValue) -> str:
    if isinstance(value, Result):
        return f"result ${value.number}, {human_size(value.size)}"
    v = plain(value)
    kind = {dict: "object", list: "list", str: "string"}.get(type(v), "value")
    return f"{kind}, {human_size(len(serialize(v)))}"


class Var(ListCommand, name="/var", group="results", also="keep remember",
          summary="Variables naming results and values in them; $name := $ref sets one"):
    own_usage = "list the variables"
    empty = 'No variables.  Set one with $name := $ (the latest result) or /var set name $ref.'
    notes = ("References: $ (latest result)  $3  $-1  $MCP.LATEST  $name, then a path: .key [0] [-1] [*]\n"
             '["odd key"], then :raw (the response it came from) or :keys (what is inside).')

    def provide(self, repl: Repl, a: Args) -> list[JsonObject]:
        return [{"name": n, "source": b.source, "what": describe(b.value),
                 "dropped": isinstance(b.value, Result) and _dropped(repl, b.value),
                 "size": b.value.size if isinstance(b.value, Result) else None}
                for n, b in sorted(repl.values.variables.items())]

    def lines(self, item: JsonObject) -> list[str]:
        line = f"  {bold('$' + item['name']):<20} {dim(sanitize(item['source']))}  {item['what']}"
        if item["dropped"]:
            line += dim(f"  (kept, {human_size(item['size'])}, though the trace history has dropped it)")
        return [line]


def _dropped(repl: Repl, r: Result) -> bool:
    return all(kept.number != r.number for kept in repl.values.results)


class VarAssign(Command):
    """Set a variable from a reference."""

    params = (NAME, REF_REQUIRED)

    def run(self, repl: Repl, a: Args) -> None:
        name, source = a.text("name"), a.text("ref")
        repl.values.assign(name, resolve(repl, source), source)
        print(dim(f"${sanitize(name)} := {sanitize(source)}"))


class VarSet(VarAssign, parent=Var, name="set", summary="set name to what the reference names"):
    pass


class Let(VarAssign, name="/let", group="results", summary="Set a variable: /let name $ref (as /var set)"):
    pass


class VarUnset(Command, parent=Var, name="unset", summary="forget the variables named"):
    params = (Param("names", many=True, shown="<name> ..."),)

    def run(self, repl: Repl, a: Args) -> None:
        gone = []
        for name in (w.removeprefix("$") for w in a.words("names")):
            if repl.values.variables.pop(name, None) is not None:
                gone.append(name)
        print(dim(f"Unset {', '.join('$' + sanitize(n) for n in gone)}." if gone else "No such variables."))


class VarShow(ViewCommand[JsonValue], parent=Var, name="show", summary="show what a reference names (default $)"):
    params = (REF,)

    def provide(self, repl: Repl, a: Args) -> JsonValue:
        node = resolve(repl, a.opt_text("ref") or "$")
        return results_listing(repl) if isinstance(node, ResultsNode) else plain(node)

    def render(self, repl: Repl, data: JsonValue) -> None:
        print(colour_json(safe_json(data)))

    def pipe_data(self, repl: Repl, a: Args) -> bytes:
        return as_json(self.provide(repl, a))


class VarKeys(ListCommand, parent=Var, name="keys",
               summary="list what is inside: each key or index, with its type and size (as $ref:keys)"):
    params = (REF,)

    def provide(self, repl: Repl, a: Args) -> list[JsonObject]:
        return keys_of(resolve(repl, a.opt_text("ref") or "$"))

    def render(self, repl: Repl, data: list[JsonObject]) -> None:
        render_keys(data)

    def lines(self, item: JsonObject) -> list[str]:
        return [key_line(item, 0)]


def key_line(item: JsonObject, width: int) -> str:
    return f"  {item['key']:<{width}}  {item['type']:<8} {dim(sanitize(str(item['detail'])))}"


def render_keys(rows: list[JsonObject]) -> None:
    width = max((len(r["key"]) for r in rows), default=0)
    for r in rows:
        print(key_line(r, width))


class VarSave(SaveCommand, parent=Var, name="save",
              summary="write what a reference names to a file: a string as its text, anything else as JSON"):
    params = (REF_REQUIRED, Param("path"))

    def fetch(self, repl: Repl, a: Args) -> Payload:
        node = resolve(repl, a.text("ref"))
        if isinstance(node, Tree):
            from . import CommandError

            raise CommandError(f"{sanitize(a.text('ref'))} is part of the $MCP tree; save a value from inside it.")
        v = plain(node)
        if isinstance(v, str):
            data = v.encode("utf-8", "replace")
        else:
            data = json.dumps(v, indent=2, ensure_ascii=False).encode("utf-8", "replace") + b"\n"
        return Payload(data, server_provenance(repl), sanitize(a.text("ref")), advice=UNTRUSTED)


class Hints(OnOffCommand, name="/hints", group="results",
            summary="The line after each result that says how to reach it and what is in it"):
    own_usage = "show whether hints are on, or turn them on or off"

    def set(self, repl: Repl, on: bool) -> None:
        repl.hints = on

    def show(self, repl: Repl, *, changed: bool) -> None:
        print(dim(f"Result hints {'on' if repl.hints else 'off'}."))
