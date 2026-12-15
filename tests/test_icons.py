# Copyright 2026 Phil Pennock — see LICENSE file.

"""Icons: identifying bytes, the lint, fetching only from the naming origin, and /icon."""

from __future__ import annotations

import base64
import os
import struct
import zlib
from pathlib import Path
from typing import Any

import pytest

from mcp_test_driver import icons
from mcp_test_driver.diagnostics import DiagnosticLog
from mcp_test_driver.fetch import JsonFetcher
from mcp_test_driver.negotiate import ConnectOptions, connect
from mcp_test_driver.protocol import McpSession
from mcp_test_driver.repl import Repl
from mcp_test_driver.transport import HttpTransport, StdioTransport
from tests.conftest import SAMPLE_TOOLS


def png(w: int, h: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    chunk = struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr))
    return b"\x89PNG\r\n\x1a\n" + chunk


def gif(w: int, h: int) -> bytes:
    return b"GIF89a" + struct.pack("<HH", w, h) + b"\x00\x00\x00;"


def jpeg(w: int, h: int) -> bytes:
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, h, w, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + app0 + sof + b"\xff\xd9"


def webp(w: int, h: int) -> bytes:
    body = b"VP8X" + struct.pack("<I", 10) + b"\x00\x00\x00\x00" + (w - 1).to_bytes(3, "little") \
        + (h - 1).to_bytes(3, "little")
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body


def data_uri(data: bytes, media: str = "image/png") -> str:
    return f"data:{media};base64,{base64.b64encode(data).decode()}"


SVG = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


def _codes(log: DiagnosticLog) -> set[str]:
    return {f.code for f in log}


def _check(icon: Any, referrer: str | None = "https://mcp.example.com/mcp") -> set[str]:
    log = DiagnosticLog()
    icons.check(log, icons.IconRef("serverInfo", 0, icon, referrer))
    return _codes(log)


class TestBytes:
    @pytest.mark.parametrize(("data", "kind"), [
        (png(48, 32), "image/png"), (gif(16, 17), "image/gif"), (jpeg(640, 480), "image/jpeg"),
        (webp(300, 200), "image/webp"),
    ])
    def test_sniffed_with_dimensions(self, data: bytes, kind: str) -> None:
        assert icons.sniff(data) == kind
        assert icons.dimensions(data) is not None

    def test_dimensions(self) -> None:
        assert icons.dimensions(png(48, 32)) == (48, 32)
        assert icons.dimensions(gif(16, 17)) == (16, 17)
        assert icons.dimensions(jpeg(640, 480)) == (640, 480)
        assert icons.dimensions(webp(300, 200)) == (300, 200)

    def test_svg_and_junk(self) -> None:
        assert icons.sniff(SVG) is None and icons.looks_like_svg(SVG)
        assert icons.sniff(b"<html>") is None and not icons.looks_like_svg(b"<html>")
        assert icons.dimensions(b"\x89PNG\r\n\x1a\n") is None  # truncated

    def test_data_uris(self) -> None:
        got = icons.parse_data_uri(data_uri(png(1, 1), "IMAGE/PNG;charset=x"))
        assert isinstance(got, icons.DataUri) and got.base64 and got.media_type == "image/png"
        plain = icons.parse_data_uri("data:image/svg+xml,%3Csvg%3E")
        assert isinstance(plain, icons.DataUri) and plain.data == b"<svg>" and not plain.base64
        assert isinstance(icons.parse_data_uri("data:image/png;base64,!!!"), str)
        assert isinstance(icons.parse_data_uri("data:image/png;base64"), str)
        assert isinstance(icons.parse_data_uri("https://x/"), str)


class TestLint:
    def test_good_inline_icon(self) -> None:
        assert _check({"src": data_uri(png(48, 48)), "mimeType": "image/png", "sizes": ["48x48"],
                       "theme": "dark"}) == set()

    def test_type_and_size_disagree_with_the_bytes(self) -> None:
        codes = _check({"src": data_uri(gif(32, 32), "image/png"), "sizes": ["48x48"]})
        assert {"icon-type-mismatch", "icon-size-mismatch"} <= codes

    def test_schema_shapes(self) -> None:
        assert "icon-not-object" in _check("https://x/icon.png")
        assert "icon-no-src" in _check({"mimeType": "image/png"})
        assert "icon-theme" in _check({"src": "https://mcp.example.com/i.png", "theme": "blue"})
        assert "icon-sizes" in _check({"src": "https://mcp.example.com/i.png", "sizes": "48x48"})
        assert "icon-scheme" in _check({"src": "ftp://mcp.example.com/i.png"})
        assert "icon-data-uri" in _check({"src": "data:image/png;base64,%%%"})
        assert "icon-unrecognised" in _check({"src": data_uri(b"MZ\x90\x00", "image/png")})

    def test_origin_and_transport(self) -> None:
        assert "icon-cross-origin" in _check({"src": "https://cdn.example.net/i.png"})
        assert "icon-insecure" in _check({"src": "http://cdn.example.net/i.png"}, referrer=None)
        assert "icon-insecure" not in _check({"src": "http://127.0.0.1:8000/i.png"},
                                             referrer="http://127.0.0.1:8000/mcp")

    def test_svg_is_noted(self) -> None:
        assert "icon-svg" in _check({"src": data_uri(SVG, "image/svg+xml")})
        assert "icon-svg" in _check({"src": "https://mcp.example.com/i.svg", "mimeType": "image/svg+xml"})

    def test_server_text_in_findings_is_sanitized(self) -> None:
        log = DiagnosticLog()
        icons.check(log, icons.IconRef("serverInfo", 0, {"src": "https://x/i.png", "theme": "\x1b]0;pwn\x07"},
                                       None))
        assert all("\x1b" not in f.message for f in log)


class TestLoad:
    def test_data_icon_needs_no_fetch(self) -> None:
        got = icons.load(icons.IconRef("t", 0, {"src": data_uri(png(2, 2))}, None), JsonFetcher())
        assert isinstance(got, icons.IconBytes) and got.kind == "image/png" and got.origin_url is None

    def test_stdio_cannot_fetch(self) -> None:
        got = icons.load(icons.IconRef("t", 0, {"src": "https://x.example/i.png"}, None), JsonFetcher())
        assert isinstance(got, str) and "data: icons" in got

    def test_only_the_naming_origin_is_fetched(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({"raw_documents": {"/i.png": ["image/png", base64.b64encode(png(4, 4)).decode()]}})
        origin = srv.url.rsplit("/mcp", 1)[0]
        other = origin.replace("127.0.0.1", "localhost")
        refused = icons.load(icons.IconRef("t", 0, {"src": f"{other}/i.png"}, srv.url), JsonFetcher())
        assert isinstance(refused, str) and "not fetched" in refused
        assert not any(p == "/i.png" for (_, p, _, _) in srv.requests)
        got = icons.load(icons.IconRef("t", 0, {"src": f"{origin}/i.png"}, srv.url), JsonFetcher())
        assert isinstance(got, icons.IconBytes) and got.origin_url == f"{origin}/i.png"
        assert [h.get("Accept") for (_, p, h, _) in srv.requests if p == "/i.png"] == ["image/*"]


INFO_ICONS = [{"src": data_uri(png(48, 48)), "mimeType": "image/png", "sizes": ["48x48"]},
              {"src": data_uri(SVG, "image/svg+xml")},
              {"src": "https://cdn.example.net/remote.png"}]
TOOL = {**SAMPLE_TOOLS[0], "icons": [{"src": data_uri(gif(8, 8)), "mimeType": "image/png"}]}


@pytest.fixture
def stdio_repl(fake_stdio):  # noqa: ANN001, ANN201
    made: list[Repl] = []

    def build(scenario: dict[str, Any]) -> Repl:
        t = StdioTransport(fake_stdio(scenario), timeout=10)
        t.trace = False
        s = McpSession(t)
        connect(s, ConnectOptions(era="handshake"))
        r = Repl(s)
        made.append(r)
        return r

    yield build
    for r in made:
        r.session.transport.close()


SCENARIO = {"server_info": {"name": "iconic", "version": "1", "icons": INFO_ICONS}, "tools": [TOOL]}


class TestIconCommand:
    def test_lint_runs_on_connect(self, stdio_repl) -> None:  # noqa: ANN001
        from mcp_test_driver.checks import check_session

        r = stdio_repl(SCENARIO)
        check_session(r.session, r.cache.lists)
        msgs = [f.message for f in r.session.findings if f.code == "icon-type-mismatch"]
        assert any("tool 'echo' icons[0]" in m for m in msgs)

    def test_list(self, stdio_repl, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: ANN001
        r = stdio_repl(SCENARIO)
        r.handle_line("/icon")
        out = capsys.readouterr().out
        assert "serverInfo icons[0]" in out and "image/png 48x48" in out
        assert "tool 'echo' icons[0]" in out and "cdn.example.net" in out

    def test_save_data_icon(self, stdio_repl, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: ANN001
        r = stdio_repl(SCENARIO)
        out = tmp_path / "icon.png"
        r.handle_line(f"/icon save 1 {out}")
        assert out.read_bytes() == png(48, 48)
        r.handle_line(f"/icon save 4 {out}")
        assert "use -f to replace it" in capsys.readouterr().out
        assert out.read_bytes() == png(48, 48)
        r.handle_line(f"/icon save -f 4 {out}")
        assert out.read_bytes() == gif(8, 8)

    def test_save_warns(self, stdio_repl, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: ANN001
        r = stdio_repl(SCENARIO)
        r.handle_line(f"/icon save 2 {tmp_path / 'logo.png'}")
        assert "SVG can carry script" in capsys.readouterr().out
        r.handle_line(f"/icon save 4 {tmp_path / 'tool.png'}")
        assert "does not end in .gif" in capsys.readouterr().out

    def test_stdio_http_icon_refused(self, stdio_repl, tmp_path: Path,  # noqa: ANN001
                                     capsys: pytest.CaptureFixture[str]) -> None:
        r = stdio_repl(SCENARIO)
        r.handle_line(f"/icon save 3 {tmp_path / 'r.png'}")
        assert "only data: icons" in capsys.readouterr().out
        assert not (tmp_path / "r.png").exists()

    def test_usage(self, stdio_repl, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: ANN001
        r = stdio_repl(SCENARIO)
        r.handle_line("/icon save 99 x.png")
        r.handle_line("/icon frob")
        r.handle_line("/icon save 1 -f x.png")
        out = capsys.readouterr().out
        assert "No icon 99" in out and out.count("Usage: /icon save [-f]") == 2

    def test_http_icon_saved_with_provenance(self, fake_http, tmp_path: Path) -> None:  # noqa: ANN001
        srv = fake_http({"tools": SAMPLE_TOOLS})
        origin = srv.url.rsplit("/mcp", 1)[0]
        srv.scenario["server_info"] = {"name": "n", "version": "1", "icons": [
            {"src": f"{origin}/i.png?token=secret", "mimeType": "image/gif", "sizes": ["4x4"]}]}
        srv.scenario["raw_documents"] = {"/i.png": ["image/png", base64.b64encode(png(4, 4)).decode()]}
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        s = McpSession(t)
        connect(s, ConnectOptions(era="handshake"))
        r = Repl(s)
        out = tmp_path / "i.png"
        r.handle_line(f"/icon save 1 {out}")
        t.close()
        assert out.read_bytes() == png(4, 4)
        assert "icon-type-mismatch" in {f.code for f in s.findings}
        try:
            attrs = {n: os.getxattr(out, n).decode() for n in os.listxattr(out)}
        except (AttributeError, OSError):
            pytest.skip("no extended attributes here")
        if not attrs:
            pytest.skip("filesystem keeps no user attributes")
        assert attrs["user.xdg.origin.url"] == f"{origin}/i.png"
        assert attrs["user.xdg.referrer.url"] == srv.url
        assert attrs["user.mime_type"] == "image/png"

    def test_card_icons_listed(self, fake_http, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: ANN001
        srv = fake_http({"tools": SAMPLE_TOOLS})
        card = {"$schema": "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json",
                "name": "com.example/x", "version": "1.0.0", "description": "x",
                "icons": [{"src": data_uri(png(16, 16)), "mimeType": "image/png"}]}
        srv.scenario["documents"] = {"/mcp/server-card": card}
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        s = McpSession(t)
        connect(s, ConnectOptions(era="handshake"))
        r = Repl(s)
        r.handle_line("/server-card")
        capsys.readouterr()
        r.handle_line("/icon")
        assert "server card icons[0]" in capsys.readouterr().out
        t.close()
