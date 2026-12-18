# Copyright 2026 Phil Pennock — see LICENSE file.

"""Saving server-supplied bytes to a new file, labelled with where they came from.

`save_new_file` never replaces or follows anything already at the path:
the file is created with O_EXCL and O_NOFOLLOW, and removed again if
writing fails.  `replace_file`, for an explicit overwrite, writes a new
file the same way and renames it over the path, so it too never writes
through a symlink.  A tree of files is written through directory file
descriptors from `open_tree` and `subdir`, each opened with O_NOFOLLOW,
so a symlink placed in the target directory cannot redirect a write
outside it: the same confinement Go's `os.Root` gives, built from
openat with O_NOFOLLOW on each component.  Before it is closed, the file gets the extended
attributes a desktop uses to say where a download came from (decision
0017):

- Linux and other systems with `os.setxattr`: the freedesktop.org
  `user.xdg.origin.url`, `user.xdg.referrer.url`, `user.xdg.publisher`
  and `user.xdg.comment`, plus `user.mime_type` and `user.creator` as
  curl writes them.
- macOS: `com.apple.metadata:kMDItemWhereFroms`, as browsers write it,
  and the quarantine properties through the public CoreFoundation API,
  so Gatekeeper and Finder treat the file as downloaded.

Attributes are a convenience for the user's desktop: every failure to
set them (no support in the filesystem, no library, an unexpected
platform) is silent and the save still succeeds.  Nothing a server
wrote reaches an attribute except a URL cleaned by `clean_url`; the
media type is our own name for bytes we identified, and the comment is
our own text.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import os
import plistlib
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

PUBLISHER = "mcp-test-driver"
COMMENT = "Server-supplied content saved by mcp-test-driver; treat it as untrusted."
# The only types recorded: those identified from the bytes themselves (icons.sniff),
# and the JSON we serialize ourselves for /trace save.
MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp", "application/json"})
MAX_URL = 2048
_PATH_SAFE = "/%:@!$&'()*+,;=-._~"

_WRITE_FLAGS = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0))
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


@dataclass(frozen=True)
class Provenance:
    referrer_url: str | None  # the card or MCP endpoint that named the content; None for stdio
    origin_url: str | None = None  # the http(s) URL the bytes were fetched from; None for data: and MCP reads
    mime_type: str | None = None  # recorded only if in MIME_TYPES
    web: bool = False  # fetched over the web (an http(s) icon), rather than read from the server


def clean_url(url: str | None) -> str | None:
    """A URL safe to record: http(s) only, ASCII host, no credentials, query or fragment, nothing unprintable.

    The query and fragment are dropped because they are where tokens live,
    and because neither is needed to say where a file came from."""
    if not url:
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
        host = parts.hostname
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not host:
        return None
    if ":" in host:  # IPv6 literal; urlsplit has already checked it
        host = f"[{host}]"
    else:
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return None
    if not all(c.isalnum() or c in "-._[]:" for c in host):
        return None
    path = quote(parts.path, safe=_PATH_SAFE)
    out = f"{scheme}://{host}{f':{port}' if port is not None else ''}{path}"
    return out if len(out) <= MAX_URL else None


def save_new_file(path: Path, data: bytes, prov: Provenance, *, dir_fd: int | None = None,
                  name: str | None = None) -> None:
    """Create path holding data, with provenance attributes.  Raises FileExistsError or OSError.

    With dir_fd, the file is created as `name` in that open directory, so
    nothing above it is looked up again; path is then only where it is,
    for the attributes that need one."""
    entry: str | Path = path if dir_fd is None else _entry_name(name)
    fd = os.open(entry, _WRITE_FLAGS, 0o666, dir_fd=dir_fd)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    except BaseException:
        os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(entry, dir_fd=dir_fd)
        raise
    try:
        set_attributes(fd, path, prov)
    except Exception:  # noqa: BLE001 — attributes are best-effort by design (decision 0017)
        pass
    finally:
        os.close(fd)


def _entry_name(name: str | None) -> str:
    if not name or "/" in name or name in (".", ".."):
        raise ValueError(f"not a single directory entry: {name!r}")
    return name


def replace_file(path: Path, data: bytes, prov: Provenance, *, dir_fd: int | None = None,
                 name: str | None = None) -> None:
    """Put a new file holding data at path, replacing whatever entry is there.

    The data goes to a new temporary file beside path, which is then
    renamed over it.  A rename replaces the directory entry: a symlink
    at path is itself replaced and its target never touched, a failed
    write leaves the old file whole, and a directory at path makes the
    rename fail.  Raises OSError.  dir_fd and name are as for save_new_file."""
    if dir_fd is None:
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
        save_new_file(tmp, data, prov)
        target: str | Path = path
        made: str | Path = tmp
    else:
        target = _entry_name(name)
        made = f".{target}.{secrets.token_hex(6)}.tmp"
        save_new_file(path.with_name(made), data, prov, dir_fd=dir_fd, name=made)
    try:
        os.replace(made, target, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(made, dir_fd=dir_fd)
        raise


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


def set_attributes(fd: int, path: Path, prov: Provenance) -> None:
    origin, referrer = clean_url(prov.origin_url), clean_url(prov.referrer_url)
    mime = prov.mime_type if prov.mime_type in MIME_TYPES else None
    if sys.platform == "darwin":
        _set_macos(fd, path, origin, referrer, prov.web)
    elif hasattr(os, "setxattr"):
        _set_xdg(fd, origin, referrer, mime)


def xdg_attributes(origin: str | None, referrer: str | None, mime: str | None) -> dict[str, str]:
    attrs = {"user.xdg.origin.url": origin, "user.xdg.referrer.url": referrer, "user.mime_type": mime,
             "user.xdg.publisher": PUBLISHER, "user.creator": PUBLISHER, "user.xdg.comment": COMMENT}
    return {k: v for k, v in attrs.items() if v}


def _set_xdg(fd: int, origin: str | None, referrer: str | None, mime: str | None) -> None:
    for name, value in xdg_attributes(origin, referrer, mime).items():
        try:
            os.setxattr(fd, name, value.encode("ascii"))
        except OSError as e:
            if e.errno in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM, errno.EACCES, errno.EROFS):
                return  # the filesystem will refuse the rest too
        except (UnicodeError, ValueError):
            continue


# ── macOS ──────────────────────────────────────────────────────────────

WHERE_FROMS = "com.apple.metadata:kMDItemWhereFroms"
_LIBSYSTEM = "/usr/lib/libSystem.B.dylib"
_CORE_FOUNDATION = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
_K_CFSTRING_ENCODING_UTF8 = 0x08000100

# LaunchServices' quarantine keys and values (LSQuarantine.h), as
# CFStrings with these contents.  CoreFoundation dictionaries compare
# keys by value, so these need not be the exported constants, and
# LaunchServices need not be loaded.
_LS_AGENT_NAME = "LSQuarantineAgentName"
_LS_TYPE = "LSQuarantineType"
_LS_TYPE_WEB = "LSQuarantineTypeWebDownload"
_LS_TYPE_OTHER = "LSQuarantineTypeOtherDownload"
_LS_DATA_URL = "LSQuarantineDataURL"
_LS_ORIGIN_URL = "LSQuarantineOriginURL"


def where_froms(origin: str | None, referrer: str | None) -> bytes | None:
    """kMDItemWhereFroms as Safari and Chrome write it: a binary plist of [download URL, page URL]."""
    urls = [u for u in (origin, referrer) if u]
    return plistlib.dumps(urls, fmt=plistlib.FMT_BINARY) if urls else None


def quarantine_properties(origin: str | None, referrer: str | None, web: bool) -> dict[str, str]:
    props = {_LS_AGENT_NAME: PUBLISHER, _LS_TYPE: _LS_TYPE_WEB if web else _LS_TYPE_OTHER,
             _LS_DATA_URL: origin, _LS_ORIGIN_URL: referrer}
    return {k: v for k, v in props.items() if v}


def _set_macos(fd: int, path: Path, origin: str | None, referrer: str | None, web: bool) -> None:
    plist = where_froms(origin, referrer)
    if plist is not None:
        with contextlib.suppress(OSError, AttributeError):
            libc = ctypes.CDLL(_LIBSYSTEM, use_errno=True)
            fsetxattr = libc.fsetxattr
            fsetxattr.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t,
                                  ctypes.c_uint32, ctypes.c_int]
            fsetxattr.restype = ctypes.c_int
            fsetxattr(fd, WHERE_FROMS.encode(), plist, len(plist), 0, 0)
    # The quarantine API takes a path; make sure it still names the file we wrote.
    st, now = os.fstat(fd), os.stat(path, follow_symlinks=False)
    if (st.st_dev, st.st_ino) == (now.st_dev, now.st_ino):
        with contextlib.suppress(OSError, AttributeError, ValueError):
            _quarantine(os.fsencode(path), quarantine_properties(origin, referrer, web))


class _CoreFoundation:
    """The few CoreFoundation calls the quarantine needs, with their C signatures."""

    def __init__(self) -> None:
        c = ctypes
        cf = c.CDLL(_CORE_FOUNDATION)
        self.lib = cf
        self.string = cf.CFStringCreateWithCString
        self.string.argtypes = [c.c_void_p, c.c_char_p, c.c_uint32]
        self.string.restype = c.c_void_p
        self.file_url = cf.CFURLCreateFromFileSystemRepresentation
        self.file_url.argtypes = [c.c_void_p, c.c_char_p, c.c_long, c.c_bool]
        self.file_url.restype = c.c_void_p
        self.dictionary = cf.CFDictionaryCreate
        self.dictionary.argtypes = [c.c_void_p, c.POINTER(c.c_void_p), c.POINTER(c.c_void_p), c.c_long,
                                    c.c_void_p, c.c_void_p]
        self.dictionary.restype = c.c_void_p
        self.set_property = cf.CFURLSetResourcePropertyForKey
        self.set_property.argtypes = [c.c_void_p, c.c_void_p, c.c_void_p, c.c_void_p]
        self.set_property.restype = c.c_bool
        self.release = cf.CFRelease
        self.release.argtypes = [c.c_void_p]
        self.release.restype = None

    def address(self, symbol: str) -> int:
        return ctypes.addressof(ctypes.c_void_p.in_dll(self.lib, symbol))

    def constant(self, symbol: str) -> int | None:
        return ctypes.c_void_p.in_dll(self.lib, symbol).value


def _quarantine(path: bytes, props: dict[str, str]) -> None:
    cf = _CoreFoundation()
    key = cf.constant("kCFURLQuarantinePropertiesKey")
    if not key:
        return
    owned: list[int] = []
    try:
        url = cf.file_url(None, path, len(path), False)
        if not url:
            return
        owned.append(url)
        strings: list[int] = []
        for s in [x for kv in props.items() for x in kv]:
            ref = cf.string(None, s.encode("utf-8"), _K_CFSTRING_ENCODING_UTF8)
            if not ref:
                return
            owned.append(ref)
            strings.append(ref)
        n = len(props)
        keys = (ctypes.c_void_p * n)(*strings[0::2])
        values = (ctypes.c_void_p * n)(*strings[1::2])
        d = cf.dictionary(None, keys, values, n, cf.address("kCFTypeDictionaryKeyCallBacks"),
                          cf.address("kCFTypeDictionaryValueCallBacks"))
        if not d:
            return
        owned.append(d)
        cf.set_property(url, key, d, None)
    finally:
        for ref in reversed(owned):
            cf.release(ref)
