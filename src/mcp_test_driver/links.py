# Copyright 2026 Phil Pennock — see LICENSE file.

"""Typed links on a web page: the HTTP `Link` header (RFC 8288) and HTML `<link>` elements.

Both functions return the absolute http(s) URLs a page links with one
relation, in order, without repeats.  They only parse: whether a URL may
be fetched is the caller's decision.  The input is untrusted and often
sloppy, so anything malformed is passed over, never an error.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlsplit

from .fetch import well_formed

HTML_TYPES = ("text/html", "application/xhtml+xml")

_PARAM_RE = re.compile(r'(?:\s*;)+\s*([^\s=;,"<>]+)(?:\s*=\s*("(?:[^"\\]|\\.)*"|[^\s;,"]*))?')
# The elements a head may hold are in two sets: those whose tags are read as they come, and those whose
# content is skipped because it is not markup of this page.  A tag in neither set, or text outside the
# second kind, means the body has begun, even without a <body> tag.
_HEAD_TAGS = frozenset({"html", "head", "base", "basefont", "bgsound", "link", "meta", "noscript"})
_INERT_TAGS = frozenset({"title", "style", "script", "template"})


def resolve(base: str, ref: str) -> str | None:
    """ref as an absolute http(s) URL without a fragment, or None."""
    try:
        url = urldefrag(urljoin(base, ref.strip())).url
    except ValueError:
        return None
    return url if well_formed(url) and urlsplit(url).scheme in ("http", "https") else None


def _targets(base: str, refs: list[str]) -> list[str]:
    urls = (resolve(base, ref) for ref in refs)
    return list(dict.fromkeys(u for u in urls if u is not None))


def _has_rel(value: str | None, rel: str) -> bool:
    return rel in (value or "").lower().split()  # one rel may hold several relations


def from_header(value: str, page_url: str, rel: str) -> list[str]:
    """Targets of a Link header; repeated headers are given joined with commas."""
    refs: list[str] = []
    pos = 0
    while (start := value.find("<", pos)) >= 0 and (end := value.find(">", start)) >= 0:
        ref, pos = value[start + 1:end], end + 1
        params: dict[str, str] = {}
        while m := _PARAM_RE.match(value, pos):
            pos = m.end()
            text = m[2] or ""
            if text.startswith('"'):
                text = re.sub(r"\\(.)", r"\1", text[1:-1])
            params.setdefault(m[1].lower(), text)  # RFC 8288 §3.3: only the first rel counts
        # An anchor makes it a link from somewhere other than this page.
        if _has_rel(params.get("rel"), rel) and "anchor" not in params:
            refs.append(ref)
    return _targets(page_url, refs)


class _HeadParser(HTMLParser):
    """Collects the head's links.  The body is ignored: on many sites other people write part of it."""

    def __init__(self, rel: str) -> None:
        super().__init__(convert_charrefs=True)
        self.rel = rel
        self.refs: list[str] = []
        self.base: str | None = None
        self.done = False
        self._inert: str | None = None
        self._depth = 0  # templates nest

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.done:
            return
        if self._inert is not None:
            self._depth += tag == self._inert == "template"
            return
        if tag in _INERT_TAGS:
            self._inert, self._depth = tag, 1
            return
        if tag not in _HEAD_TAGS:
            self.done = True
            return
        values = dict(reversed(attrs))  # HTML keeps the first of a repeated attribute
        href = values.get("href")
        if href is None:
            return
        if tag == "base" and self.base is None:
            self.base = href
        elif tag == "link" and _has_rel(values.get("rel"), self.rel):
            self.refs.append(href)

    def handle_endtag(self, tag: str) -> None:
        if self._inert is not None:
            if tag == self._inert:
                self._depth -= 1
                if self._depth == 0:
                    self._inert = None
        elif tag == "head":
            self.done = True

    def handle_data(self, data: str) -> None:
        if self._inert is None and data.strip():
            self.done = True


def from_html(body: bytes, page_url: str, rel: str) -> list[str]:
    """Targets of the `<link>` elements in an HTML page's head."""
    parser = _HeadParser(rel)
    # A link's markup is ASCII in every encoding a page is likely to use, so its declared charset is not needed.
    parser.feed(body.decode("utf-8-sig", errors="replace"))
    parser.close()
    return _targets(resolve(page_url, parser.base or "") or page_url, parser.refs)
