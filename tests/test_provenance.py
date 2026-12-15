# Copyright 2026 Phil Pennock — see LICENSE file.

"""Saving to a new file only, and the provenance attributes written on it."""

from __future__ import annotations

import errno
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mcp_test_driver import provenance
from mcp_test_driver.provenance import Provenance, clean_url, replace_file, save_new_file

PROV = Provenance(referrer_url="https://user:pw@mcp.example.com/mcp?key=1#x",
                  origin_url="https://mcp.example.com/icons/a b.png?sig=abc", mime_type="image/png", web=True)


def _xattrs(path: Path) -> dict[str, str]:
    """The user attributes on path, or skip where the platform or filesystem keeps none."""
    if not hasattr(os, "listxattr"):
        pytest.skip("no os.listxattr on this platform")
    probe = path.with_name(path.name + ".probe")
    probe.write_bytes(b"")
    try:
        os.setxattr(probe, "user.probe", b"1")
    except OSError:
        pytest.skip("filesystem keeps no user attributes")
    finally:
        probe.unlink()
    return {n: os.getxattr(path, n).decode() for n in os.listxattr(path)}


class TestCleanUrl:
    def test_credentials_query_and_fragment_dropped(self) -> None:
        assert clean_url("https://user:pw@mcp.example.com/mcp?key=1#frag") == "https://mcp.example.com/mcp"

    def test_unprintable_and_non_ascii_encoded(self) -> None:
        assert clean_url("https://bücher.example/a b/\x1b[31m/é") == \
            "https://xn--bcher-kva.example/a%20b/%1B%5B31m/%C3%A9"

    def test_port_and_ipv6_kept(self) -> None:
        assert clean_url("HTTP://[::1]:8080/mcp") == "http://[::1]:8080/mcp"
        assert clean_url("http://127.0.0.1:9/x") == "http://127.0.0.1:9/x"

    @pytest.mark.parametrize("url", [
        None, "", "data:image/png;base64,AA==", "javascript:alert(1)", "file:///etc/passwd", "ftp://x/y",
        "https:///nohost", "https://bad host/", "https://x:99999/", "https://x/" + "a" * 3000,
    ])
    def test_refused(self, url: str | None) -> None:
        assert clean_url(url) is None


class TestSaveNewFile:
    def test_writes_bytes(self, tmp_path: Path) -> None:
        path = tmp_path / "f.bin"
        save_new_file(path, b"\x00\x01data", PROV)
        assert path.read_bytes() == b"\x00\x01data"

    def test_never_replaces(self, tmp_path: Path) -> None:
        path = tmp_path / "f.bin"
        path.write_bytes(b"mine")
        with pytest.raises(FileExistsError):
            save_new_file(path, b"theirs", PROV)
        assert path.read_bytes() == b"mine"

    def test_never_follows_a_symlink(self, tmp_path: Path) -> None:
        target = tmp_path / "target"
        link = tmp_path / "link"
        link.symlink_to(target)  # dangling: following it would create target
        with pytest.raises(OSError, match=r"exists|symbolic|loop"):
            save_new_file(link, b"x", PROV)
        assert not target.exists()

    def test_removed_when_writing_fails(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def full(fd: int, data: bytes) -> int:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(provenance.os, "write", full)
        path = tmp_path / "f.bin"
        with pytest.raises(OSError, match="No space"):
            save_new_file(path, b"x", PROV)
        assert not path.exists()

    def test_attribute_failures_are_silent(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def refuse(*_: object) -> None:
            raise RuntimeError("anything at all")

        monkeypatch.setattr(provenance, "set_attributes", refuse)
        path = tmp_path / "f.bin"
        save_new_file(path, b"ok", PROV)
        assert path.read_bytes() == b"ok"


class TestReplaceFile:
    def _only(self, tmp_path: Path, *names: str) -> None:
        assert sorted(p.name for p in tmp_path.iterdir()) == sorted(names)  # no temporary file left

    def test_replaces_a_file_with_a_new_one(self, tmp_path: Path) -> None:
        path, link = tmp_path / "f.html", tmp_path / "hard"
        path.write_bytes(b"old")
        os.link(path, link)
        replace_file(path, b"new", PROV)
        assert path.read_bytes() == b"new"
        assert link.read_bytes() == b"old"  # a new file, not the old one rewritten
        self._only(tmp_path, "f.html", "hard")

    def test_creates_when_absent(self, tmp_path: Path) -> None:
        replace_file(tmp_path / "f.html", b"new", PROV)
        assert (tmp_path / "f.html").read_bytes() == b"new"

    def test_replaces_a_symlink_never_its_target(self, tmp_path: Path) -> None:
        target, link = tmp_path / "target", tmp_path / "link"
        target.write_bytes(b"keep")
        link.symlink_to(target)
        replace_file(link, b"new", PROV)
        assert not link.is_symlink() and link.read_bytes() == b"new"
        assert target.read_bytes() == b"keep"

    def test_dangling_symlink_target_not_created(self, tmp_path: Path) -> None:
        target, link = tmp_path / "target", tmp_path / "link"
        link.symlink_to(target)
        replace_file(link, b"new", PROV)
        assert not target.exists() and link.read_bytes() == b"new"

    def test_refuses_a_directory(self, tmp_path: Path) -> None:
        (tmp_path / "d").mkdir()
        with pytest.raises(OSError):
            replace_file(tmp_path / "d", b"new", PROV)
        assert (tmp_path / "d").is_dir()
        self._only(tmp_path, "d")

    def test_failed_write_keeps_the_old_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def full(fd: int, data: bytes) -> int:
            raise OSError(errno.ENOSPC, "No space left on device")

        path = tmp_path / "f.html"
        path.write_bytes(b"old")
        monkeypatch.setattr(provenance.os, "write", full)
        with pytest.raises(OSError, match="No space"):
            replace_file(path, b"new", PROV)
        assert path.read_bytes() == b"old"
        self._only(tmp_path, "f.html")

    @pytest.mark.skipif(sys.platform == "darwin", reason="macOS has its own names")
    def test_replacement_has_attributes(self, tmp_path: Path) -> None:
        path = tmp_path / "f.png"
        path.write_bytes(b"old")
        replace_file(path, b"new", PROV)
        assert _xattrs(path)["user.xdg.origin.url"] == "https://mcp.example.com/icons/a%20b.png"


class TestFreedesktopAttributes:
    def test_names_and_values(self) -> None:
        attrs = provenance.xdg_attributes("https://o/x.png", "https://r/mcp", "image/png")
        assert attrs == {"user.xdg.origin.url": "https://o/x.png", "user.xdg.referrer.url": "https://r/mcp",
                         "user.mime_type": "image/png", "user.xdg.publisher": "mcp-test-driver",
                         "user.creator": "mcp-test-driver", "user.xdg.comment": provenance.COMMENT}
        assert set(provenance.xdg_attributes(None, None, None)) == {
            "user.xdg.publisher", "user.creator", "user.xdg.comment"}

    @pytest.mark.skipif(sys.platform == "darwin", reason="macOS has its own names")
    def test_written(self, tmp_path: Path) -> None:
        path = tmp_path / "f.png"
        save_new_file(path, b"x", PROV)
        attrs = _xattrs(path)
        assert attrs["user.xdg.origin.url"] == "https://mcp.example.com/icons/a%20b.png"
        assert attrs["user.xdg.referrer.url"] == "https://mcp.example.com/mcp"
        assert attrs["user.mime_type"] == "image/png"
        assert attrs["user.xdg.publisher"] == "mcp-test-driver"

    @pytest.mark.skipif(sys.platform == "darwin", reason="macOS has its own names")
    def test_only_our_own_types_recorded(self, tmp_path: Path) -> None:
        path = tmp_path / "f.html"
        save_new_file(path, b"x", Provenance(referrer_url=None, mime_type="text/html"))
        attrs = _xattrs(path)
        assert "user.mime_type" not in attrs and "user.xdg.referrer.url" not in attrs
        assert attrs["user.creator"] == "mcp-test-driver"


class TestMacosValues:
    def test_where_froms_is_a_binary_plist(self) -> None:
        raw = provenance.where_froms("https://o/i.png", "https://r/mcp")
        assert raw is not None and raw.startswith(b"bplist00")
        assert plistlib.loads(raw) == ["https://o/i.png", "https://r/mcp"]
        data_icon = provenance.where_froms(None, "https://r/mcp")
        assert data_icon is not None and plistlib.loads(data_icon) == ["https://r/mcp"]
        assert provenance.where_froms(None, None) is None

    def test_quarantine_properties(self) -> None:
        assert provenance.quarantine_properties("https://o/i.png", "https://r/mcp", True) == {
            "LSQuarantineAgentName": "mcp-test-driver", "LSQuarantineType": "LSQuarantineTypeWebDownload",
            "LSQuarantineDataURL": "https://o/i.png", "LSQuarantineOriginURL": "https://r/mcp"}
        assert provenance.quarantine_properties(None, None, False) == {
            "LSQuarantineAgentName": "mcp-test-driver", "LSQuarantineType": "LSQuarantineTypeOtherDownload"}


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
class TestOnMacos:
    def _xattr(self, path: Path, *args: str) -> str:
        tool = shutil.which("xattr")
        if tool is None:
            pytest.skip("no xattr command")
        return subprocess.run([tool, *args, str(path)], capture_output=True, text=True, check=True).stdout

    def test_where_froms_and_quarantine(self, tmp_path: Path) -> None:
        path = tmp_path / "f.png"
        save_new_file(path, b"x", PROV)
        names = self._xattr(path).split()
        assert provenance.WHERE_FROMS in names
        assert "com.apple.quarantine" in names
        assert not any(n.startswith("user.") for n in names)
        raw = bytes.fromhex("".join(self._xattr(path, "-px", provenance.WHERE_FROMS).split()))
        assert plistlib.loads(raw) == ["https://mcp.example.com/icons/a%20b.png", "https://mcp.example.com/mcp"]
        # flags;hex time;agent;UUID
        assert self._xattr(path, "-p", "com.apple.quarantine").split(";")[2] == "mcp-test-driver"

    def test_replacement_is_quarantined(self, tmp_path: Path) -> None:
        path = tmp_path / "f.png"
        path.write_bytes(b"old")
        replace_file(path, b"new", PROV)
        assert "com.apple.quarantine" in self._xattr(path).split()

    def test_stdio_save_is_quarantined_without_where_froms(self, tmp_path: Path) -> None:
        path = tmp_path / "app.html"
        save_new_file(path, b"<html>", Provenance(referrer_url=None))
        names = self._xattr(path).split()
        assert "com.apple.quarantine" in names and provenance.WHERE_FROMS not in names
