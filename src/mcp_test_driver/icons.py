# Copyright 2026 Phil Pennock — see LICENSE file.

"""Icons a server declares: in serverInfo, on tools, resources and prompts, and in a Server Card.

Icons are checked and can be saved to a file; they are never rendered
(decision 0017).  Checking reads only what is already in hand: a `data:`
icon is decoded, its type is identified from its first bytes and its
pixel size from its header, and both are compared with what the server
declared.  An `http(s)` icon is fetched only by `/icon save`, and only
from the origin of the document that named it, so with DNS pinning
(decision 0018) it comes from the host the user connected to.  A stdio
server has no origin, so only its `data:` icons can be saved.

The type we report or record is always our own name for the bytes we
saw, never a string the server sent.
"""

from __future__ import annotations

import base64
import binascii
import re
import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote_to_bytes, urlsplit

from .diagnostics import DiagnosticLog, Level
from .fetch import MAX_METADATA_BYTES, JsonFetcher, same_origin
from .net import is_loopback
from .sanitize import sanitize, sanitize_any

if TYPE_CHECKING:
    from .protocol import McpSession

MAX_ICON_BYTES = MAX_METADATA_BYTES
SPEC_REF = "schema#icon"

# Types identified from their first bytes.  SVG is text and cannot be
# identified for sure that way, so it is never in this table.
RASTER_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "image/png": (".png",),
    "image/jpeg": (".jpg", ".jpeg"),
    "image/gif": (".gif",),
    "image/webp": (".webp",),
}
SVG = "image/svg+xml"
_SIZE_RE = re.compile(r"[1-9][0-9]*x[1-9][0-9]*")


def sniff(data: bytes) -> str | None:
    """The raster type of data, from its magic bytes, or None."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def looks_like_svg(data: bytes) -> bool:
    head = data[:512].lstrip().lower()
    return head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in data[:4096].lower())


def dimensions(data: bytes) -> tuple[int, int] | None:
    """Width and height from the image header, without decoding pixels."""
    kind = sniff(data)
    try:
        if kind == "image/png" and data[12:16] == b"IHDR":
            w, h = struct.unpack(">II", data[16:24])
            return w, h
        if kind == "image/gif":
            w, h = struct.unpack("<HH", data[6:10])
            return w, h
        if kind == "image/jpeg":
            return _jpeg_dimensions(data)
        if kind == "image/webp":
            return _webp_dimensions(data)
    except struct.error:
        return None
    return None


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    i = 2
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:  # no length field
            i += 2
            continue
        (length,) = struct.unpack(">H", data[i + 2:i + 4])
        # SOF0-15 carry the frame size, except DHT (C4), JPG (C8) and DAC (CC).
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        if length < 2:
            return None
        i += 2 + length
    return None


def _webp_dimensions(data: bytes) -> tuple[int, int] | None:
    chunk = data[12:16]
    if chunk == b"VP8X":
        w = int.from_bytes(data[24:27], "little") + 1
        h = int.from_bytes(data[27:30], "little") + 1
        return w, h
    if chunk == b"VP8L" and data[20:21] == b"\x2f":
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if chunk == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
        w, h = struct.unpack("<HH", data[26:30])
        return w & 0x3FFF, h & 0x3FFF
    return None


@dataclass(frozen=True)
class DataUri:
    media_type: str  # lower-cased, parameters dropped; "" when absent
    data: bytes
    base64: bool


def parse_data_uri(src: str) -> DataUri | str:
    """The decoded data: URI (RFC 2397), or why it cannot be decoded."""
    if not src[:5].lower() == "data:":
        return "not a data: URI"
    header, sep, payload = src[5:].partition(",")
    if not sep:
        return "data: URI has no comma"
    if len(payload) > MAX_ICON_BYTES * 4 // 3 + 4:
        return f"data: URI is larger than {MAX_ICON_BYTES} bytes"
    params = [p.strip() for p in header.split(";")]
    is_b64 = bool(params) and params[-1].lower() == "base64"
    media = params[0].lower() if params and "/" in params[0] else ""
    if is_b64:
        try:
            data = base64.b64decode("".join(unquote_to_bytes(payload).decode("ascii").split()), validate=True)
        except (binascii.Error, ValueError, UnicodeDecodeError):
            return "data: URI is marked base64 but does not decode"
    else:
        data = unquote_to_bytes(payload)
    return DataUri(media, data, is_b64)


@dataclass(frozen=True)
class IconRef:
    """One declared icon and where it came from."""

    where: str  # for messages: "serverInfo", "tool 'echo'", "server card"
    index: int  # position in that icons array
    icon: Any
    # The document or endpoint that named the icon: the origin an http(s)
    # icon must share, and the referrer recorded on a saved file.
    referrer: str | None
    spec_ref: str = SPEC_REF

    @property
    def label(self) -> str:
        return f"{self.where} icons[{self.index}]"

    @property
    def src(self) -> str | None:
        src = self.icon.get("src") if isinstance(self.icon, dict) else None
        return src if isinstance(src, str) else None


def refs_in(where: str, icons: Any, referrer: str | None, spec_ref: str = SPEC_REF) -> list[IconRef]:
    if not isinstance(icons, list):
        return []
    return [IconRef(where, i, icon, referrer, spec_ref) for i, icon in enumerate(icons)]


def collect(session: McpSession, lists: dict[str, list[dict[str, Any]]]) -> list[IconRef]:
    """Every icon the connected server declares, in /icon order."""
    referrer = getattr(session.transport, "url", None)
    out = refs_in("serverInfo", session.server_info.get("icons"), referrer)
    for kind, key in (("tool", "name"), ("resource", "uri"), ("resource template", "uriTemplate"),
                      ("prompt", "name")):
        plural = {"resource template": "templates"}.get(kind, kind + "s")
        for item in lists.get(plural, []):
            if isinstance(item, dict) and "icons" in item:
                out += refs_in(f"{kind} {sanitize_any(item.get(key, '?'))!r}", item["icons"], referrer)
    return out


def check(log: DiagnosticLog, ref: IconRef) -> None:
    """Lint one icon against the schema and against its own bytes, when they are inline."""
    label, sref = ref.label, ref.spec_ref
    icon = ref.icon
    if not isinstance(icon, dict):
        log.violation("icon-not-object", f"{label} is not an object", sref)
        return
    src = ref.src
    if src is None:
        log.violation("icon-no-src", f"{label} has no src string", sref)
        return
    declared = icon.get("mimeType")
    if declared is not None and not isinstance(declared, str):
        log.violation("icon-mime-type", f"{label} mimeType is not a string", sref)
        declared = None
    sizes = icon.get("sizes")
    if sizes is not None and (not isinstance(sizes, list)
                              or not all(isinstance(s, str) and (s == "any" or _SIZE_RE.fullmatch(s))
                                         for s in sizes)):
        log.violation("icon-sizes", f"{label} sizes must be strings like '48x48' or 'any'", sref,
                      level=Level.WARNING)
        sizes = None
    theme = icon.get("theme")
    if theme is not None and theme not in ("light", "dark"):
        log.violation("icon-theme", f"{label} theme {sanitize_any(theme)!r} is not 'light' or 'dark'", sref)
    scheme = urlsplit(src).scheme.lower() if ":" in src else ""
    shown = sanitize(src[:80]) + ("…" if len(src) > 80 else "")
    if scheme == "data":
        _check_data(log, ref, src, declared.lower() if declared else None, sizes)
        return
    if scheme not in ("http", "https"):
        log.violation("icon-scheme", f"{label} src {shown!r} is neither http(s) nor a data: URI", sref,
                      level=Level.WARNING)
        return
    host = urlsplit(src).hostname
    if scheme == "http" and not is_loopback(host):
        log.violation("icon-insecure", f"{label} src {shown!r} is plain http", sref, level=Level.WARNING)
    if ref.referrer and not same_origin(src, ref.referrer):
        log.violation("icon-cross-origin",
                      f"{label} src {shown!r} is not on the origin of {sanitize(ref.referrer)}; consumers "
                      "should only use icons from the server's own origin, and /icon save will not fetch it",
                      sref, level=Level.WARNING)
    if declared and declared.split(";")[0].strip() == SVG:
        log.note("icon-svg", f"{label} is SVG, which can carry script; it is never rendered here", sref)


def _check_data(log: DiagnosticLog, ref: IconRef, src: str, declared: str | None, sizes: list[str] | None) -> None:
    label, sref = ref.label, ref.spec_ref
    got = parse_data_uri(src)
    if isinstance(got, str):
        log.violation("icon-data-uri", f"{label}: {got}", sref)
        return
    if not got.base64:
        log.violation("icon-data-not-base64", f"{label} data: URI is not base64-encoded", sref,
                      level=Level.WARNING)
    _check_bytes(log, ref, got.data, (declared, got.media_type), sizes)


def check_fetched(log: DiagnosticLog, ref: IconRef, data: bytes) -> None:
    """Compare a fetched icon's bytes with its declared mimeType and sizes."""
    icon = ref.icon if isinstance(ref.icon, dict) else {}
    declared = icon.get("mimeType")
    sizes = icon.get("sizes")
    ok_sizes = isinstance(sizes, list) and all(isinstance(x, str) for x in sizes)
    _check_bytes(log, ref, data, (declared.lower() if isinstance(declared, str) else None,),
                 sizes if ok_sizes else None)


def _check_bytes(log: DiagnosticLog, ref: IconRef, data: bytes, said: tuple[str | None, ...],
                 sizes: list[str] | None) -> None:
    label, sref = ref.label, ref.spec_ref
    actual = sniff(data) or (SVG if looks_like_svg(data) else None)
    claims = {c.split(";")[0].strip() for c in said if c}
    if actual is None:
        log.violation("icon-unrecognised", f"{label} data is not PNG, JPEG, GIF, WebP or SVG", sref,
                      level=Level.WARNING)
    elif claims - {actual}:
        shown = " and ".join(sorted(sanitize(c) for c in claims))
        log.violation("icon-type-mismatch", f"{label} is declared {shown} but its bytes are {actual}", sref,
                      level=Level.WARNING)
    if actual == SVG:
        log.note("icon-svg", f"{label} is SVG, which can carry script; it is never rendered here", sref)
    dims = dimensions(data)
    if dims and sizes and "any" not in sizes and f"{dims[0]}x{dims[1]}" not in sizes:
        log.violation("icon-size-mismatch",
                      f"{label} is {dims[0]}x{dims[1]} pixels but declares sizes {', '.join(sizes)}", sref,
                      level=Level.WARNING)


def check_all(log: DiagnosticLog, refs: list[IconRef]) -> None:
    for ref in refs:
        check(log, ref)


@dataclass(frozen=True)
class IconBytes:
    data: bytes
    origin_url: str | None  # where an http(s) icon was fetched from
    kind: str | None  # our name for the bytes: a RASTER_EXTENSIONS key, SVG, or None


def load(ref: IconRef, fetcher: JsonFetcher) -> IconBytes | str:
    """The icon's bytes, or why they will not be fetched.  Fetches only same-origin http(s)."""
    src = ref.src
    if src is None:
        return f"{ref.label} has no src"
    if src[:5].lower() == "data:":
        got = parse_data_uri(src)
        if isinstance(got, str):
            return got
        data, origin = got.data, None
    else:
        if urlsplit(src).scheme.lower() not in ("http", "https"):
            return f"{ref.label} src is neither http(s) nor a data: URI"
        if ref.referrer is None:
            return "a stdio server has no origin to check an icon URL against; only data: icons can be saved"
        if not same_origin(src, ref.referrer):
            return f"{sanitize(src)} is not on the origin of {sanitize(ref.referrer)}; not fetched"
        fetched = fetcher.get_bytes(src, {"Accept": "image/*"}, max_bytes=MAX_ICON_BYTES)
        if fetched.error:
            return fetched.describe()
        if fetched.status != 200:
            return f"{sanitize(src)}: HTTP {fetched.status}"
        data, origin = fetched.body, src
    kind = sniff(data) or (SVG if looks_like_svg(data) else None)
    return IconBytes(data, origin, kind)
