# Copyright 2026 Phil Pennock — see LICENSE file.

"""Fetching documents a server points us at (auth metadata, server cards, icons).

The URLs come from the server, so the fetch is deliberately narrow:
GET only, no redirects, HTTPS required except for loopback hosts, a small
size cap, and no credentials sent unless the caller passes them.  The
connection is DNS-pinned like every other (decision 0018), so a fetch
from the same origin as the MCP endpoint reaches the same host.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import urllib3
import urllib3.exceptions
import urllib3.util

from .net import HttpClient, NetConfig, describe_error, is_loopback
from .sanitize import sanitize

MAX_METADATA_BYTES = 1024 * 1024
FETCH_TIMEOUT = 10.0


@dataclass
class Fetched:
    url: str
    status: int | None
    data: Any = None  # parsed JSON, when the body was JSON
    error: str | None = None
    content_type: str = ""
    headers: dict[str, str] = field(default_factory=dict)  # names lower-cased
    body: bytes = b""

    @property
    def ok(self) -> bool:
        return self.status == 200 and self.error is None and self.data is not None

    def describe(self) -> str:
        if self.error:
            return sanitize(self.error)
        if self.status != 200:
            return f"HTTP {self.status}"
        return "ok" if self.data is not None else "not JSON"


def url_allowed(url: str) -> str | None:
    """None if we may fetch url, else the reason not to."""
    parts = urlsplit(url)
    if parts.scheme == "https":
        return None
    if parts.scheme == "http" and is_loopback(parts.hostname):
        return None
    return f"refusing to fetch {sanitize(url)}: only https (or http to loopback) is allowed"


def base_type(content_type: str) -> str:
    """The media type in a Content-Type, without its parameters."""
    return content_type.split(";")[0].strip().lower()


def well_formed(url: str) -> bool:
    """Whether url parses: urlsplit() and .port raise ValueError on "https://[x" and "https://h:99999"."""
    try:
        urlsplit(url).port  # noqa: B018  (raises on a malformed port)
    except ValueError:
        return False
    return True


def same_origin(a: str, b: str) -> bool:
    """Whether both URLs have one scheme, host and port; a malformed URL has no origin to share."""
    if not (well_formed(a) and well_formed(b)):
        return False
    pa, pb = urlsplit(a), urlsplit(b)

    def port(p: Any) -> int | None:
        return p.port or {"http": 80, "https": 443}.get(p.scheme)

    return (pa.scheme, pa.hostname, port(pa)) == (pb.scheme, pb.hostname, port(pb))


class JsonFetcher:
    def __init__(self, *, net: NetConfig | None = None, timeout: float = FETCH_TIMEOUT) -> None:
        self._pool = HttpClient(
            net,
            retries=urllib3.util.Retry(total=1, redirect=0),
            timeout=urllib3.util.Timeout(connect=timeout, read=timeout),
        )

    def get(self, url: str, headers: dict[str, str] | None = None) -> Fetched:
        """GET a JSON document.  Headers given here override the default Accept."""
        got = self.get_bytes(url, {"Accept": "application/json", **(headers or {})})
        if got.body.strip() and got.error is None:
            try:
                got.data = json.loads(got.body)
            except (json.JSONDecodeError, UnicodeDecodeError):
                got.data = None
        return got

    def get_bytes(self, url: str, headers: dict[str, str] | None = None, *,
                  max_bytes: int = MAX_METADATA_BYTES, body_types: tuple[str, ...] | None = None) -> Fetched:
        """GET without interpreting the body; 304 is a normal answer, not a redirect.

        With body_types, a body of any other media type is left unread: a
        GET on an MCP endpoint may answer with an event stream that never ends.
        """
        reason = url_allowed(url)
        if reason:
            return Fetched(url, None, error=reason)
        try:
            resp = self._pool.request("GET", url, headers=dict(headers or {}), preload_content=False, redirect=False)
        except urllib3.exceptions.HTTPError as e:
            return Fetched(url, None, error=f"fetch failed: {_reason(self._pool, url, e)}")
        try:
            ctype = resp.headers.get("Content-Type", "")
            # Merged, because a header such as Link may be sent more than once.
            hdrs = {k.lower(): v for k, v in resp.headers.itermerged()}
            if 300 <= resp.status < 400 and resp.status != 304:
                return Fetched(url, resp.status, error=f"redirect to {resp.headers.get('Location', '?')} not followed",
                               content_type=ctype, headers=hdrs)
            if body_types is not None and base_type(ctype) not in body_types:
                resp.close()  # unread, so the connection cannot be used again
                return Fetched(url, resp.status, content_type=ctype, headers=hdrs)
            try:
                body = resp.read(max_bytes + 1)
            except urllib3.exceptions.HTTPError as e:  # it stalled, or ended early
                return Fetched(url, resp.status, error=f"fetch failed: {_reason(self._pool, url, e)}",
                               content_type=ctype, headers=hdrs)
            if len(body) > max_bytes:
                return Fetched(url, resp.status, error="document too large", content_type=ctype, headers=hdrs)
            return Fetched(url, resp.status, content_type=ctype, headers=hdrs, body=body)
        finally:
            resp.release_conn()

    def post_form(self, url: str, fields: dict[str, str], headers: dict[str, str] | None = None) -> Fetched:
        """POST application/x-www-form-urlencoded (OAuth token endpoints)."""
        from urllib.parse import urlencode

        return self._post(url, urlencode(fields).encode(),
                          {"Content-Type": "application/x-www-form-urlencoded", **(headers or {})})

    def post_json(self, url: str, body: Any, headers: dict[str, str] | None = None) -> Fetched:
        return self._post(url, json.dumps(body).encode(), {"Content-Type": "application/json", **(headers or {})})

    def _post(self, url: str, body: bytes, headers: dict[str, str]) -> Fetched:
        reason = url_allowed(url)
        if reason:
            return Fetched(url, None, error=reason)
        try:
            resp = self._pool.request("POST", url, body=body, headers={"Accept": "application/json", **headers},
                                      preload_content=False, redirect=False)
        except urllib3.exceptions.HTTPError as e:
            return Fetched(url, None, error=f"request failed: {_reason(self._pool, url, e)}")
        try:
            raw = resp.read(MAX_METADATA_BYTES + 1)
            data = None
            if raw.strip() and len(raw) <= MAX_METADATA_BYTES:
                try:
                    data = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    data = None
            return Fetched(url, resp.status, data, content_type=resp.headers.get("Content-Type", ""))
        finally:
            resp.release_conn()


def _reason(pool: HttpClient, url: str, e: urllib3.exceptions.HTTPError) -> str:
    inner = e.reason if isinstance(e, urllib3.exceptions.MaxRetryError) and e.reason else e
    return describe_error(pool, url, inner)
