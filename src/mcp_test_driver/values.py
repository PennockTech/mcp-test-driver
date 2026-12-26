# Copyright 2026 Phil Pennock — see LICENSE file.

"""Results, variables, and the `$` references that name them (decision 0024).

Every response the REPL shows becomes a numbered result, the same one
`/result` sees.  A reference names a result or a value inside one:

    $            the latest result           $3, $-1   result 3, the newest
    $MCP.LATEST  the latest, spelled out      $name     a variable
    $x.key  $x[0]  $x[-1]  $x[*]  $x["odd key"]       a path into a value
    $x:raw       the JSON-RPC response a result came from
    $x:keys      what is inside: each key or index, with its type and size
    $x:length    how many: items in a list, keys in an object, characters in a string
    $x:text      a string as its text, not as JSON: real line breaks, no quotes

A bare `$` is one not followed by a letter, `_`, a digit, `-` or `{`; what
follows it is an ordinary path, as `$` is the root in JSONPath (RFC 9535).
`$MCP` is a read-only tree that the driver fills; every name starting
with "mcp", in any case, is reserved for it.

The value of a result is the JSON inside it: `structuredContent` if
present, else the JSON in its only text block, else the result object.
Server data is kept here as sent; whoever prints it sanitizes it.
"""

from __future__ import annotations

import json
import os
import re
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .messages import JsonObject, JsonValue, as_obj
from .render import human_size
from .results import blocks_of
from .sanitize import sanitize
from .tracelog import HISTORY, Message, Unavailable, serialize

if TYPE_CHECKING:
    from .repl import Repl

# A variable's name; ones matching RESERVED are ours.
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
RESERVED = re.compile(r"mcp", re.IGNORECASE)
# A key typed after a dot; any other key is written ["like this"].
_DOT_KEY = re.compile(r"[A-Za-z0-9_-]+")
_INDEX = re.compile(r"-?[0-9]+")

# How many results are listed.  Each is only a number and a trace message
# number; the responses themselves live in the trace history.
KEEP_RESULTS = 1000
# A value bigger than this, serialized, earns a `:keys` hint.
BIG = 2048

VALUE_MODES = ("json", "envelope")


class RefError(ValueError):
    """A reference that does not parse or names nothing.  The text is safe to print."""


# ── results ────────────────────────────────────────────────────────────


@dataclass(eq=False)
class Result:
    """A numbered result.  Its response lives in the trace history (decision 0020), so the
    history's one memory budget covers results too; only the newest result, and one a
    variable holds, keeps its own parsed copy."""

    number: int
    held: JsonObject | None  # the newest result's response, or one a variable pinned
    size: int  # octets, serialized
    mode: str = "json"  # VALUE_MODES: what value() gives
    message: int | None = None  # its number in the trace history
    call: str = ""  # the request it answered, in brief: "tools/call echo"

    @property
    def response(self) -> JsonObject:
        """The JSON-RPC response, as the server sent it.  Raises RefError once it is dropped."""
        if self.held is not None:
            return self.held
        return _from_history(self)

    @property
    def value(self) -> JsonValue:
        return value_of(self.response, self.mode)

    @property
    def available(self) -> bool:
        if self.held is not None:
            return True
        if self.message is None:
            return False
        try:
            return HISTORY.get(self.message).data is not None
        except Unavailable:
            return False

    def pinned(self) -> Result:
        """A copy that keeps its response whatever the trace history drops, for a variable."""
        return Result(self.number, self.response, self.size, self.mode, self.message, self.call)


# One parsed response from the history is kept, so the several reads one
# command makes of the same result parse it once.
_parsed: tuple[Message, JsonObject] | None = None


def _from_history(r: Result) -> JsonObject:
    global _parsed
    if r.message is None:
        raise RefError(f"Result {r.number} is no longer kept: the trace history is off (see /trace keep).")
    try:
        m = HISTORY.get(r.message)
    except Unavailable:
        raise RefError(f"Result {r.number} has been dropped from the trace history; "
                       "keep more with /trace keep, or keep a result with $name := $.") from None
    if m.data is None:
        raise RefError(f"Result {r.number} was large, and only the newest large message is kept whole; "
                       "keep one with $name := $ while it is the latest, or see /trace keep.")
    if _parsed is not None and _parsed[0] is m:
        return _parsed[1]
    response = as_obj(json.loads(m.data))
    _parsed = (m, response)
    return response


def value_of(response: JsonObject, mode: str = "json") -> JsonValue:
    """The value of a response: the JSON inside it, or with mode "envelope" the result object."""
    if "error" in response:
        return response["error"]
    result = response.get("result")
    if mode == "envelope" or not isinstance(result, dict):
        return result
    if "structuredContent" in result:
        return result["structuredContent"]
    blocks = blocks_of(result)
    if len(blocks) == 1 and blocks[0].kind in ("text", "resource") and blocks[0].data is not None:
        text = blocks[0].data.decode("utf-8", "replace").strip()
        if text[:1] in ("{", "["):
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                pass
    return result


class ResultStore:
    """The numbered results.  $0 is the server's handshake response, kept whole for the
    session; $1 on are the responses since, in the trace history; a variable keeps its own."""

    def __init__(self, keep: int = KEEP_RESULTS) -> None:
        self.keep = keep
        self._items: deque[Result] = deque()
        self.last = 0  # the newest number given; 0 until a command has a response
        self.mode = "json"
        # Where $0 comes from: the session's last successful handshake (set by the REPL).
        self.handshake: Callable[[], tuple[JsonObject | None, str]] = lambda: (None, "")
        self._zero: Result | None = None

    def add(self, response: JsonObject) -> Result:
        data = serialize(response)
        if self._items:
            self._items[-1].held = None  # it is in the trace history now, or gone with it
        self.last += 1
        r = Result(self.last, response, len(data), self.mode, HISTORY.find_received(data),
                   describe_call(HISTORY.find_request(response.get("id"))))
        self._items.append(r)
        while len(self._items) > self.keep:
            self._items.popleft()
        return r

    def zero(self) -> Result | None:
        """$0, the handshake response; a new successful handshake replaces it, and renumbers nothing."""
        response, method = self.handshake()
        if response is None:
            return None
        if self._zero is None or self._zero.held is not response:
            self._zero = Result(0, response, len(serialize(response)), self.mode, None, method)
        self._zero.mode = self.mode
        return self._zero

    def get(self, n: int) -> Result:
        """Result n; -1 is the newest, -2 the one before.  Before any command, the newest is $0."""
        zero = self.zero()
        if zero is None and not self.last:
            raise RefError("No results yet.")
        number = self.last + 1 + n if n < 0 else n
        first = 0 if zero is not None else 1
        if number < first or number > self.last:
            raise RefError(f"No result {n}: results are numbered {first} to {self.last}.")
        if number == 0 and zero is not None:
            return zero
        for r in self._items:
            if r.number == number:
                _ = r.response  # raises, saying why, if it has been dropped
                return r
        raise RefError(f"Result {number} is no longer kept; the oldest kept is {self._items[0].number}.")

    def __iter__(self) -> Iterator[Result]:
        """$0, then the results whose responses are still kept."""
        zero = self.zero()
        return iter(([zero] if zero is not None else []) + [r for r in self._items if r.available])


# ── variables ──────────────────────────────────────────────────────────


@dataclass
class Bound:
    """A variable: a whole result (so :raw works) or a value taken from one."""

    value: Result | JsonValue
    source: str  # the reference it was set from, for /var list


@dataclass
class Values:
    """Everything a reference can name, for one REPL."""

    results: ResultStore = field(default_factory=ResultStore)
    variables: dict[str, Bound] = field(default_factory=dict)

    def assign(self, name: str, node: Node, source: str) -> None:
        check_name(name)
        if isinstance(node, Tree):
            raise RefError(f"{source} is part of the $MCP tree; take a value from inside it.")
        self.variables[name] = Bound(node.pinned() if isinstance(node, Result) else node, source)


def check_name(name: str) -> None:
    if not NAME.fullmatch(name):
        raise RefError(f"{sanitize(name)!r} is not a variable name: use letters, digits and _, "
                       "starting with a letter or _.")
    if RESERVED.match(name):
        raise RefError(f"Names starting with MCP, in any case, are reserved: {sanitize(name)!r}.")


# ── the $MCP tree ──────────────────────────────────────────────────────


@dataclass
class Tree:
    """A read-only node of $MCP.  Each field is computed only when read."""

    fields: dict[str, tuple[str, Callable[[Repl], Node]]]
    name: str
    # Other words people may search /help for, by field; never shown.
    also: dict[str, str] = field(default_factory=dict)
    # What to say for a field it lacks, when listing them all would not help.
    missing: str = ""


@dataclass
class ResultsNode:
    """$MCP.RESULTS: index it by result number."""


type Node = Result | Tree | ResultsNode | JsonValue


def _latest(repl: Repl) -> Node:
    return repl.values.results.get(-1)


def _url(repl: Repl) -> Node:
    url = repl.session.transport.url
    return url if url else None


def _tools(repl: Repl) -> Node:
    return repl.cache.tools


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _env(repl: Repl) -> Node:
    # Names only until one is asked for: $MCP.ENV, its :keys and Tab show no values,
    # since the environment can hold secrets.  Read when asked, so a change is seen.
    return Tree({name: ("environment variable", lambda repl, v=value: v)
                 for name, value in sorted(os.environ.items()) if _ENV_NAME.fullmatch(name)},
                "$MCP.ENV", missing="it is not set in the driver's environment")


MCP = Tree({
    "LATEST": ("the latest result, as $", _latest),
    "RESULTS": ("every kept result, by number: $MCP.RESULTS[3] is $3", lambda repl: ResultsNode()),
    "URL": ("the endpoint connected to (null over stdio)", _url),
    "TOOLS": ("the tools the server listed", _tools),
    "ENV": ("the driver's environment, one variable at a time: $MCP.ENV.HOME", _env),
}, "$MCP", also={"RESULTS": "list all so far previous earlier history", "LATEST": "last",
                 "ENV": "environment variable home path os.environ"})


# ── parsing ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Ref:
    base: str  # "latest", "number", "name" or "mcp"
    arg: str | int | None
    steps: tuple[tuple[str, str | int | None], ...]  # ("key", k) ("index", i) ("star", None) ("raw", None) ("length", None)
    keys: bool  # ends in :keys
    text: str
    as_text: bool = False  # ends in :text: a string, shown or piped as its text


def is_ref(word: str) -> bool:
    return word.startswith("$")


def bare_dollar_at(text: str, i: int) -> bool:
    """Whether the `$` at i stands alone for the latest result."""
    nxt = text[i + 1:i + 2]
    return not (nxt.isalnum() or nxt in ("_", "-", "{"))


def parse_ref(text: str) -> Ref:
    """Parse a whole reference; anything left over is an error."""
    ref, end = scan_ref(text, 0)
    if end != len(text):
        raise RefError(f"Cannot read {sanitize(text)!r} as a reference: unexpected {sanitize(text[end:])!r}.")
    return ref


def scan_ref(text: str, start: int) -> tuple[Ref, int]:
    """Read a reference starting at text[start] (a `$`); return it and where it ends."""
    if text[start:start + 1] != "$":
        raise RefError(f"A reference starts with $: {sanitize(text)!r}.")
    i = start + 1
    base: str
    arg: str | int | None = None
    if bare_dollar_at(text, start):
        base = "latest"
    elif m := _INDEX.match(text, i):
        base, arg, i = "number", int(m[0]), m.end()
    elif m := NAME.match(text, i):
        name, i = m[0], m.end()
        if name == "MCP":
            base = "mcp"
        elif RESERVED.match(name):
            raise RefError(f"Names starting with MCP are reserved: did you mean $MCP? ({sanitize(name)!r})")
        else:
            base, arg = "name", name
    else:
        raise RefError(f"Cannot read {sanitize(text[start:])!r} as a reference.")
    steps: list[tuple[str, str | int | None]] = []
    keys = as_text = False
    while i < len(text) and not (keys or as_text):
        c = text[i]
        if c == ".":
            m = _DOT_KEY.match(text, i + 1)
            if not m:
                raise RefError(f"Expected a key after '.' in {sanitize(text)!r}; write [\"...\"] for other keys.")
            steps.append(("key", m[0]))
            i = m.end()
        elif c == "[":
            step, i = _bracket(text, i)
            steps.append(step)
        elif text.startswith(":raw", i) and not text[i + 4:i + 5].isalnum():
            steps.append(("raw", None))  # resolve() checks that it follows a whole result
            i += 4
        elif text.startswith(":length", i) and not text[i + 7:i + 8].isalnum():
            steps.append(("length", None))
            i += 7
        elif text.startswith(":text", i) and not text[i + 5:i + 6].isalnum():
            as_text = True
            i += 5
        elif text.startswith(":keys", i) and not text[i + 5:i + 6].isalnum():
            keys = True
            i += 5
        else:
            break
    return Ref(base, arg, tuple(steps), keys, text[start:i], as_text), i


def _bracket(text: str, i: int) -> tuple[tuple[str, str | int | None], int]:
    close = text.find("]", i)
    inner = text[i + 1:close] if close > 0 else ""
    if inner[:1] in ('"', "'"):
        quote = inner[0]
        end = i + 1
        while True:  # a quoted key may hold ]: find its closing quote, skipping escapes
            end = text.find(quote, end + 1)
            if end < 0:
                raise RefError(f"Unterminated quoted key in {sanitize(text)!r}.")
            if text[end - 1] != "\\":
                break
        if text[end + 1:end + 2] != "]":
            raise RefError(f"Expected ] after the quoted key in {sanitize(text)!r}.")
        raw = text[i + 1:end + 1]
        try:
            key = json.loads(raw) if quote == '"' else raw[1:-1].replace("\\'", "'")
        except json.JSONDecodeError as e:
            raise RefError(f"Bad quoted key {sanitize(raw)!r}: {e}.") from None
        return ("key", key), end + 2
    if close < 0:
        raise RefError(f"Unmatched [ in {sanitize(text)!r}.")
    if inner == "*":
        return ("star", None), close + 1
    if _INDEX.fullmatch(inner):
        return ("index", int(inner)), close + 1
    raise RefError(f"Expected a number, * or a quoted key inside [ ] in {sanitize(text)!r}.")


# ── evaluation ─────────────────────────────────────────────────────────


def resolve(repl: Repl, ref: Ref | str) -> Node:
    """What a reference names.  A result stays a Result until a path goes inside it."""
    if isinstance(ref, str):
        ref = parse_ref(ref)
    values = repl.values
    node: Node
    match ref.base:
        case "latest":
            node = values.results.get(-1)
        case "number":
            node = values.results.get(int(ref.arg or 0))
        case "mcp":
            node = MCP
        case _:
            bound = values.variables.get(str(ref.arg))
            if bound is None:
                raise RefError(f"No variable ${sanitize(str(ref.arg))}" + _known(values))
            node = bound.value
    where = _base_text(ref)
    fanned = False  # after [*], each later step applies to every item, as in JSONPath
    for kind, arg in ref.steps:
        if fanned and isinstance(node, list):
            items = []
            for item in node:
                try:
                    items.append(_step(repl, item, kind, arg, where)[0])
                except RefError:
                    continue  # an item without the key is left out
            node, where = items, where + _shown(kind, arg)
            continue
        node, where = _step(repl, node, kind, arg, where)
        fanned = fanned or kind == "star"
    if ref.as_text:
        value = plain(node)
        if not isinstance(value, str):
            what = "part of the $MCP tree" if isinstance(node, (Tree, ResultsNode)) else type_name(value)
            raise RefError(f"{sanitize(where)} is {what}, not text; :text takes a string. "
                           "To print other values as text, pipe them: | jq -r .")
        return value
    return node


def _base_text(ref: Ref) -> str:
    match ref.base:
        case "latest":
            return "$"
        case "number":
            return f"${ref.arg}"
        case "mcp":
            return "$MCP"
        case _:
            return f"${ref.arg}"


def _known(values: Values) -> str:
    names = sorted(values.variables)
    return f"; there are {', '.join('$' + n for n in names)}." if names else "; none is set (/var set)."


def _step(repl: Repl, node: Node, kind: str, arg: str | int | None, where: str) -> tuple[Node, str]:
    if kind == "raw":
        if not isinstance(node, Result):
            text = "; for a string's text, use :text" if isinstance(node, str) else ""
            raise RefError(f"{sanitize(where)} is not a result, so it has no :raw; "
                           f":raw follows a whole result, as $3:raw or $MCP.LATEST:raw{text}.")
        return node.response, where + ":raw"
    if kind == "length":
        value = node.value if isinstance(node, Result) else node
        if isinstance(value, (list, dict, str)):
            return len(value), where + ":length"
        what = "part of the $MCP tree" if isinstance(value, (Tree, ResultsNode)) else type_name(value)
        raise RefError(f"{sanitize(where)} is {what}; :length counts the items of a list, "
                       "the keys of an object or the characters of a string.")
    if isinstance(node, Tree):
        if kind != "key" or arg not in node.fields:
            has = node.missing or f"it has {', '.join(node.fields)}"
            raise RefError(f"{node.name} has no {sanitize(_shown(kind, arg))}; {has}.")
        return node.fields[str(arg)][1](repl), f"{node.name}.{arg}"
    if isinstance(node, ResultsNode):
        if kind != "index":
            raise RefError("Index $MCP.RESULTS by result number, as $MCP.RESULTS[3].")
        return repl.values.results.get(int(arg or 0)), f"${arg}"
    if isinstance(node, Result):
        node = node.value
    here = where + _shown(kind, arg)
    if kind == "star":
        if isinstance(node, list):
            return node, where + "[*]"
        if isinstance(node, dict):
            return list(node.values()), where + "[*]"
        raise RefError(f"{sanitize(where)} is {type_name(node)}, so [*] has nothing to take.")
    if kind == "index":
        if not isinstance(node, list):
            raise RefError(f"{sanitize(where)} is {type_name(node)}, not a list.")
        i = int(arg or 0)
        if not -len(node) <= i < len(node):
            raise RefError(f"{sanitize(here)}: {sanitize(where)} has {len(node)} items.")
        return node[i], here
    if not isinstance(node, dict):
        raise RefError(f"{sanitize(where)} is {type_name(node)}, so it has no key {sanitize(str(arg))!r}.")
    if arg not in node:
        raise RefError(f"{sanitize(where)} has no key {sanitize(str(arg))!r}" + _some_keys(node))
    return node[str(arg)], here


def _shown(kind: str, arg: str | int | None) -> str:
    if kind == "key":
        return f".{arg}" if _DOT_KEY.fullmatch(str(arg)) else f"[{json.dumps(arg, ensure_ascii=False)}]"
    if kind == "index":
        return f"[{arg}]"
    return {"star": "[*]", "raw": ":raw", "length": ":length"}[kind]


def _some_keys(node: dict[str, Any]) -> str:
    keys = [sanitize(str(k)) for k in list(node)[:8]]
    more = ", …" if len(node) > 8 else ""
    return f"; it has {', '.join(keys)}{more}." if keys else "; it is empty."


def plain(node: Node) -> JsonValue:
    """The JSON value of a node: a result's value; a tree shows its keys, never its whole self."""
    if isinstance(node, Result):
        return node.value
    if isinstance(node, Tree):
        return {k: desc for k, (desc, _) in node.fields.items()}
    if isinstance(node, ResultsNode):
        return None
    return node


def results_listing(repl: Repl) -> list[JsonObject]:
    return [{"number": r.number, "call": r.call, "size": r.size, "summary": summary(r)} for r in repl.values.results]


# What names the thing a request asked for, by method.
_CALL_NAMES = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri", "skills/get": "uri",
               "tasks/result": "taskId", "tasks/get": "taskId"}


def describe_call(request: JsonObject | None) -> str:
    """A request in brief, for /result list: its method and what it named.  Kept raw."""
    if request is None:
        return ""
    method = str(request.get("method", ""))
    params = as_obj(request.get("params"))
    what = params.get(_CALL_NAMES.get(method, ""))
    return f"{method} {cut(str(what), 40)}" if isinstance(what, str) else method


# ── describing values ──────────────────────────────────────────────────


def type_name(v: JsonValue) -> str:
    if isinstance(v, dict):
        return "an object"
    if isinstance(v, list):
        return "a list"
    if isinstance(v, str):
        return "a string"
    if isinstance(v, bool) or v is None:
        return json.dumps(v)
    return "a number"


def _brief(v: JsonValue, depth: int) -> str:
    """One value, briefly, for a hint: nested containers show only their keys or length."""
    if isinstance(v, dict):
        if depth > 0:  # only the first few keys, so the keys beside it still fit
            keys = [_key(k) for k in list(v)[:3]] + (["…"] if len(v) > 3 else [])
            return "{" + ", ".join(keys) + "}"
        return "{" + ", ".join(f"{_key(k)}: {_brief(x, depth + 1)}" for k, x in v.items()) + "}"
    if isinstance(v, list):
        head = f"list[{len(v)}]"
        if v and depth < 2 and isinstance(v[0], dict):
            return f"{head} of {_brief(v[0], 1)}"
        return head
    if isinstance(v, str):
        if depth == 0:
            return f"string, {len(v)} characters"
        return json.dumps(v if len(v) <= 24 else v[:20] + "…", ensure_ascii=False)
    return json.dumps(v)


def _key(k: object) -> str:
    return sanitize(str(k))


def summary(r: Result) -> str:
    """A result's shape on one line, uncut."""
    v = r.value
    result = as_obj(r.response.get("result"))
    if v is result and "error" not in r.response:
        blocks = blocks_of(result)
        if blocks:
            parts = [f"{b.kind} {human_size(len(b.data))}" if b.data is not None else b.kind for b in blocks]
            return parts[0] if len(parts) == 1 else f"{len(parts)} blocks: {', '.join(parts)}"
    return sanitize(_brief(v, 0))


def cut(text: str, width: int) -> str:
    return text if len(text) <= width else text[:max(width - 1, 0)] + "…"


def next_step(r: Result) -> str:
    """One step the data suggests, or nothing."""
    v = r.value
    if isinstance(v, dict) and isinstance(v.get("nextCursor"), str):
        return "next page: ${.nextCursor}"
    blocks = blocks_of(as_obj(r.response.get("result")))
    binary = next((b for b in blocks if b.data is not None and b.kind in ("image", "audio")
                   or b.kind == "resource" and isinstance(b.raw, dict) and "blob" in b.raw), None)
    if binary is not None:
        return f"/result save ${r.number} {binary.number} FILE"
    if v is not r.response.get("result") and isinstance(v, (dict, list)) and len(serialize(v)) > BIG:
        return f"${r.number}:keys"
    return ""


def hint(r: Result, width: int) -> str:
    """The line shown after a result: its reference, its shape, and maybe a next step."""
    head = f"→ ${r.number}  "
    step = next_step(r)
    tail = f"  · {step}" if step else ""
    return head + cut(summary(r), width - len(head) - len(tail)) + tail


def keys_of(node: Node) -> list[JsonObject]:
    """What :keys lists: each key or index, with its type and size."""
    if isinstance(node, Tree):
        return [{"key": k, "type": "field", "detail": desc} for k, (desc, _) in node.fields.items()]
    v = plain(node)
    if isinstance(v, dict):
        return [{"key": _key(k), "type": _kind(x), "detail": _detail(x)} for k, x in v.items()]
    if isinstance(v, list):
        kinds: dict[str, int] = {}
        for x in v:
            kinds[_kind(x)] = kinds.get(_kind(x), 0) + 1
        rows: list[JsonObject] = [{"key": f"[0]..[{len(v) - 1}]" if v else "[]", "type": "list",
                                   "detail": f"{len(v)} items" + (": " + ", ".join(f"{k} ×{n}" for k, n in kinds.items())
                                                                  if kinds else "")}]
        first = next((x for x in v if isinstance(x, dict)), None)
        if first is not None:
            rows.append({"key": "[0]", "type": "object", "detail": "keys " + ", ".join(_key(k) for k in first)})
        return rows
    return [{"key": "", "type": _kind(v), "detail": _detail(v)}]


def _kind(x: JsonValue) -> str:
    if isinstance(x, dict):
        return "object"
    if isinstance(x, list):
        return "list"
    if isinstance(x, str):
        return "string"
    if isinstance(x, bool):
        return "boolean"
    return "null" if x is None else "number"


def _detail(x: JsonValue) -> str:
    if isinstance(x, dict):
        return f"{len(x)} key{'' if len(x) == 1 else 's'}, {human_size(len(serialize(x)))}"
    if isinstance(x, list):
        return f"{len(x)} item{'' if len(x) == 1 else 's'}, {human_size(len(serialize(x)))}"
    if isinstance(x, str):
        return f"{len(x)} character{'' if len(x) == 1 else 's'}"
    return json.dumps(x)


# ── completion ─────────────────────────────────────────────────────────


def completions(repl: Repl, text: str) -> list[tuple[str, str]]:
    """What Tab offers for a word that starts with `$`, each with a note: (word, note)."""
    head = max(text.rfind("."), text.rfind("["))
    colon = text.rfind(":")
    if colon > max(head, text.rfind("]")) and colon > 0:
        return _modifiers(repl, text[:colon], text[colon + 1:])
    if head <= 0:
        words = [(f"${n}", f"variable, from {sanitize(b.source)}") for n, b in sorted(repl.values.variables.items())]
        words.append(("$MCP", "what the driver knows"))
        if repl.values.results.last:
            words.append(("$-1", "the latest result"))
        return [(w, note) for w, note in words if w.startswith(text)]
    prefix, partial = text[:head], text[head + 1:]
    try:
        node = resolve(repl, prefix)
    except RefError:
        return []
    out: list[tuple[str, str]] = []
    if isinstance(node, Tree):
        return [(f"{prefix}.{k}", desc) for k, (desc, _) in node.fields.items() if k.startswith(partial)]
    v = plain(node)
    if isinstance(v, dict):
        for k, x in v.items():
            k = str(k)
            if sanitize(k) != k:
                continue  # it could not be typed or shown safely
            word = f"{prefix}.{k}" if _DOT_KEY.fullmatch(k) else f"{prefix}[{json.dumps(k, ensure_ascii=False)}]"
            if word.startswith(text) or (not partial and not word.startswith(prefix + ".")):
                out.append((word, f"{_kind(x)}, {_detail(x)}"))
    elif isinstance(v, list) and text[head] == "[":
        out = [(f"{prefix}[{i}]", f"{_kind(x)}, {_detail(x)}") for i, x in enumerate(v[:50])
               if f"{prefix}[{i}]".startswith(text)]
    return out


def _modifiers(repl: Repl, prefix: str, partial: str) -> list[tuple[str, str]]:
    """The `:` modifiers that apply to what prefix names, for Tab."""
    try:
        ref = parse_ref(prefix)
        if ref.keys or ref.as_text:
            return []  # those end a reference
        node = resolve(repl, ref)
    except RefError:
        return []
    offer: list[tuple[str, str]] = []
    if isinstance(node, Result):
        offer.append(("raw", "the JSON-RPC response it came in"))
    if isinstance(node, Tree):
        offer.append(("keys", "its fields"))
    elif not isinstance(node, ResultsNode):
        v = plain(node)
        if isinstance(v, (dict, list)):
            offer.append(("keys", "what is inside, with types and sizes"))
        if isinstance(v, (dict, list, str)):
            unit = {dict: "key", list: "item", str: "character"}[type(v)]
            offer.append(("length", f"{len(v)} {unit}" + ("" if len(v) == 1 else "s")))
        if isinstance(v, str):
            offer.append(("text", "the string as its text, not JSON"))
    return [(f"{prefix}:{m}", note) for m, note in offer if m.startswith(partial)]


# ── ${...} in tool arguments (decision 0026) ───────────────────────────


def expand(repl: Repl, value: JsonValue, where: str = "") -> JsonValue:
    """Replace each `${ref}` in the string values of parsed tool arguments.

    A string that is one `${ref}` and nothing else becomes the value it
    names, of whatever type: `key=${x.results[0]}` sends the object.  A
    `${ref}` inside longer text is spliced in, a string as itself and
    anything else as compact JSON.  `$${` is a literal `${`.  Only the
    braced form expands, so `$5` typed today still means "$5".  Keys are
    never expanded.
    """
    if isinstance(value, dict):
        return {k: expand(repl, v, f"{where}.{k}" if where else k) for k, v in value.items()}
    if isinstance(value, list):
        return [expand(repl, v, f"{where}[{i}]") for i, v in enumerate(value)]
    if not isinstance(value, str) or "${" not in value:
        return value
    try:
        return _expand_text(repl, value)
    except RefError as e:
        raise RefError(f"In {sanitize(where) or 'the arguments'}: {e}") from e


def _expand_text(repl: Repl, text: str) -> JsonValue:
    pieces: list[JsonValue] = []
    literal: list[str] = []
    i = 0
    while i < len(text):
        if text.startswith("$${", i):
            literal.append("${")
            i += 3
        elif text.startswith("${", i):
            value, i = _braced(repl, text, i)
            if literal:
                pieces.append("".join(literal))
                literal = []
            pieces.append(value)
        else:
            literal.append(text[i])
            i += 1
    if literal:
        pieces.append("".join(literal))
    if len(pieces) == 1 and not literal and text.startswith("${"):
        return pieces[0]  # the whole string was one reference: send its value as it is
    return "".join(p if isinstance(p, str) else json.dumps(p, ensure_ascii=False, separators=(",", ":"))
                   for p in pieces)


def _braced(repl: Repl, text: str, start: int) -> tuple[JsonValue, int]:
    """Read `${ref}` at text[start]; the `$` may be left out: `${.nextCursor}`, `${3}`, `${x.y}`."""
    body = text[start + 2:]
    shift = 0 if body.startswith("$") else 1
    inner = body if shift == 0 else "$" + body
    ref, end = scan_ref(inner, 0)
    if inner[end:end + 1] != "}":
        rest = inner[end:]
        raise RefError(f"Cannot read {sanitize(text[start:])!r}: expected }} after the reference"
                       + (f", not {sanitize(rest[:20])!r}." if rest else "."))
    if ref.keys:
        raise RefError(f"{sanitize(ref.text)}: :keys lists what is inside for you to read; it is not sent.")
    node = resolve(repl, ref)
    if isinstance(node, (Tree, ResultsNode)):
        raise RefError(f"{sanitize(ref.text)} is part of the $MCP tree, not a value to send; name one of its fields.")
    return plain(node), start + 2 + end - shift + 1
