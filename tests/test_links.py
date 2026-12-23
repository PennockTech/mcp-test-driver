# Copyright 2026 Phil Pennock — see LICENSE file.

"""Typed links in HTTP Link headers and HTML heads."""

from __future__ import annotations

import pytest

from mcp_test_driver import links

PAGE = "https://h.example/docs/"
REL = "ai-catalog"


class TestHeader:
    @pytest.mark.parametrize("value, want", [
        ('<https://h.example/ai.json>; rel="ai-catalog"', ["https://h.example/ai.json"]),
        ("<ai.json>;rel=ai-catalog", ["https://h.example/docs/ai.json"]),
        ("</a.json>; rel=\"next AI-Catalog\"; type=\"application/json\"", ["https://h.example/a.json"]),
        ("</a.css>; rel=preload; as=style, </a.json>; rel=ai-catalog", ["https://h.example/a.json"]),
        ("</a.json>; rel=ai-catalog, </b.json>; rel=ai-catalog, </a.json#x>; rel=ai-catalog",
         ["https://h.example/a.json", "https://h.example/b.json"]),
        # A comma, semicolon or link inside a quoted value is only text.
        ('</x>; title="a, </no.json>; rel=ai-catalog"; rel=next, </a.json>; rel=ai-catalog',
         ["https://h.example/a.json"]),
        (r'</a.json>; title="say \"hi\""; rel="ai-catalog"', ["https://h.example/a.json"]),
        ("</a.json>; rel=next; rel=ai-catalog", []),  # only the first rel counts
        ('</a.json>; rel=ai-catalog; anchor="https://other.example/"', []),
        ("</a.json>; rel=ai-catalog-x", []),
        ("<javascript:x>; rel=ai-catalog, <https://[x>; rel=ai-catalog", []),
        ("", []), ("<", []), ("</a.json", []), ("rel=ai-catalog", []), ("</a.json>", []),
    ])
    def test_targets(self, value: str, want: list[str]) -> None:
        assert links.from_header(value, PAGE, REL) == want


LINK = '<link rel="ai-catalog" href="ai.json">'
FOUND = ["https://h.example/docs/ai.json"]


class TestHtml:
    @pytest.mark.parametrize("html, want", [
        (f"<!DOCTYPE html><html><head><meta charset=utf-8><title>t</title>{LINK}</head></html>", FOUND),
        (f"\ufeff<!DOCTYPE html>\n{LINK}", FOUND),  # head tags may be left out
        ('<LINK HREF=ai.json REL="alternate AI-CATALOG" />', FOUND),
        ('<link rel="ai-catalog" href="ai.json?a=1&amp;b=2">', ["https://h.example/docs/ai.json?a=1&b=2"]),
        (f'<head><base href="/other/">{LINK}</head>', ["https://h.example/other/ai.json"]),
        (f'<head><base href="https://[x">{LINK}</head>', FOUND),
        ('<link rel="ai-catalog" href="ai.json" href="no.json">', FOUND),
        (f"<style>p {{}}</style><script>if (a < b) x()</script>{LINK}", FOUND),
        ('<link rel="ai-catalog">', []),
        ('<link rel="stylesheet" href="ai.json">', []),
        # Not markup of this page's head: comments, inert elements, and the body, which others may write in.
        (f"<!-- {LINK} -->", []),
        (f"<title>{LINK}</title>", []),
        (f"<script>'{LINK}'</script>", []),
        (f"<template><template></template>{LINK}</template>", []),
        (f"<head></head><body>{LINK}</body>", []),
        (f"<p>hello</p>{LINK}", []),
        (f"hello {LINK}", []),
    ])
    def test_targets(self, html: str, want: list[str]) -> None:
        assert links.from_html(html.encode(), PAGE, REL) == want

    def test_binary_is_not_an_error(self) -> None:
        assert links.from_html(b"\xff\x00<\x80", PAGE, REL) == []
