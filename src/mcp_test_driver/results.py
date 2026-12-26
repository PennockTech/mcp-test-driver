# Copyright 2026 Phil Pennock — see LICENSE file.

"""The parts of a result that can be saved, and the local names they get.

A tool result's `content`, a prompt's messages' `content`, and a resource
read's `contents` are each split into numbered blocks; `structuredContent`
is one more.  A block's octets are its text as UTF-8 or its base64 data
decoded.

Saving them all to a directory or a zip names each file after the last
segment of its URI when that name passes an allowlist, so files that refer
to each other by name (an HTML page and its stylesheet) still work.
Anything else, and every block without a URI, gets a name of our own.
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlsplit

MANIFEST = "manifest.json"

# Media types we name an extension for; anything else is .bin.  Parameters
# (`;profile=mcp-app`) are ignored.
_EXTENSIONS = {
    "text/plain": ".txt", "text/markdown": ".md", "text/html": ".html", "text/css": ".css",
    "text/csv": ".csv", "text/javascript": ".js", "application/javascript": ".js",
    "application/json": ".json", "application/pdf": ".pdf",
    "image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp",
    "image/svg+xml": ".svg", "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg", "audio/webm": ".webm",
}

# A name we will take from a server: starts with a letter or digit, then letters,
# digits and . _ + -, at most 128 long, and not ending in a dot (Windows drops it).
_GOOD_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")
# Names Windows reserves whatever the extension, for zips unpacked there.
_RESERVED = re.compile(r"(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?", re.IGNORECASE)


@dataclass
class Block:
    number: int
    kind: str  # text, image, audio, resource, resource_link, structured, or the server's type
    mime: str | None  # as the server says; never trusted for anything but choosing an extension
    uri: str | None
    data: bytes | None  # None: nothing to save (a link, an unknown type, bad base64)
    note: str = ""  # why there is no data
    annotations: dict[str, Any] = field(default_factory=dict)
    file: str = ""  # the name it gets in a directory or zip
    raw: object = None  # the block, resource contents or structuredContent as the server sent it
    path: str = ""  # where it is in the result, counting from 0: "content[0]", "structuredContent"


def _decode(b64: object) -> tuple[bytes | None, str]:
    if not isinstance(b64, str):
        return None, "no data"
    try:
        return base64.b64decode(b64, validate=True), ""
    except binascii.Error:
        return None, "not valid base64"


def _text(value: str) -> bytes:
    return value.encode("utf-8", "replace")  # a lone surrogate cannot be UTF-8


def _str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def content_data(contents: object) -> tuple[bytes | None, str]:
    """The octets of a resource's contents (text as UTF-8, a blob decoded), or None and why not."""
    contents = contents if isinstance(contents, dict) else {}
    if isinstance(contents.get("text"), str):
        return _text(contents["text"]), ""
    if "blob" in contents:
        return _decode(contents.get("blob"))
    return None, "neither text nor blob"


def _from_contents(n: int, res: object) -> Block:
    res = res if isinstance(res, dict) else {}
    b = Block(n, "resource", _str(res.get("mimeType")), _str(res.get("uri")), None, raw=res)
    b.data, b.note = content_data(res)
    return b


def _from_block(n: int, block: object) -> Block:
    if not isinstance(block, dict):
        return Block(n, "?", None, None, None, "not an object", raw=block)
    kind = _str(block.get("type")) or "?"
    ann = block.get("annotations")
    if kind == "resource":
        b = _from_contents(n, block.get("resource"))
    else:
        b = Block(n, kind, _str(block.get("mimeType")), _str(block.get("uri")), None, raw=block)
        if kind == "text" and isinstance(block.get("text"), str):
            b.data = _text(block["text"])
        elif kind in ("image", "audio"):
            b.data, b.note = _decode(block.get("data"))
        elif kind == "resource_link":
            b.note = "a link; read it with /resource save"
        else:
            b.note = "no content to save"
    b.annotations = ann if isinstance(ann, dict) else {}
    b.raw = block
    return b


def blocks_of(result: object) -> list[Block]:
    """The numbered blocks of a tools/call, prompts/get or resources/read result."""
    if not isinstance(result, dict):
        return []
    raw: list[tuple[str, object]] = []
    if isinstance(result.get("content"), list):
        raw += [(f"content[{i}]", b) for i, b in enumerate(result["content"])]
    for j, m in enumerate(result.get("messages") or []):
        content = m.get("content") if isinstance(m, dict) else None
        if isinstance(content, list):
            raw += [(f"messages[{j}].content[{i}]", b) for i, b in enumerate(content)]
        else:
            raw.append((f"messages[{j}].content", content))
    # Blocks are numbered from 1, as /result show n and save n have always taken them;
    # each also says where it is, as a path counting from 0 like every [n].
    out = []
    for n, (path, b) in enumerate(raw, 1):
        out.append(_from_block(n, b))
        out[-1].path = path
    for i, c in enumerate(result.get("contents") or []):
        out.append(_from_contents(len(out) + 1, c))
        out[-1].path = f"contents[{i}]"
    if "structuredContent" in result:
        data = json.dumps(result["structuredContent"], indent=2, ensure_ascii=False).encode() + b"\n"
        out.append(Block(len(out) + 1, "structured", "application/json", None, data,
                         raw=result["structuredContent"], path="structuredContent"))
    _name_all(out)
    return out


def good_name(name: str) -> bool:
    """Whether a server-supplied name is safe as a file name: enumerated goodness, not badness."""
    return (bool(_GOOD_NAME.fullmatch(name)) and not name.endswith(".")
            and not _RESERVED.fullmatch(name) and name.lower() != MANIFEST)


def _uri_name(uri: str | None) -> str | None:
    if not uri:
        return None
    try:
        path = urlsplit(uri).path
    except ValueError:
        return None
    name = unquote(path.rstrip("/").rsplit("/", 1)[-1])
    return name if good_name(name) else None


def _own_name(b: Block) -> str:
    base = (b.mime or "").split(";", 1)[0].strip().lower()
    ext = _EXTENSIONS.get(base) or (".txt" if b.kind == "text" else ".json" if b.kind == "structured" else ".bin")
    return f"{b.number:02d}-{b.kind if good_name(b.kind) else 'block'}{ext}"


def _name_all(blocks: list[Block]) -> None:
    taken: set[str] = set()  # compared without case, as macOS and Windows file systems do
    for b in blocks:
        if b.data is None:
            continue
        name = _uri_name(b.uri)
        if name is None or name.lower() in taken:
            name = _own_name(b)
        while name.lower() in taken:  # a server name can look like one of ours
            name = f"{b.number:02d}-{name}"
        b.file = name
        taken.add(name.lower())


def manifest(blocks: list[Block]) -> bytes:
    rows = [{"n": b.number, "type": b.kind, "mimeType": b.mime, "uri": b.uri, "file": b.file or None,
             "size": None if b.data is None else len(b.data), "note": b.note or None,
             "annotations": b.annotations or None} for b in blocks]
    return json.dumps([{k: v for k, v in r.items() if v is not None} for r in rows], indent=2,
                      ensure_ascii=False).encode() + b"\n"


def zip_of(blocks: list[Block]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for b in blocks:
            if b.data is not None:
                z.writestr(b.file, b.data)
        z.writestr(MANIFEST, manifest(blocks))
    return buf.getvalue()
