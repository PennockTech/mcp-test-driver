# Copyright 2026 Phil Pennock — see LICENSE file.

"""Tests for the command-line entry point."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

import pytest

from mcp_test_driver import cli
from tests.conftest import SAMPLE_TOOLS


def _run(args: list[str], stdin: str = "", timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "mcp_test_driver", *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


class TestHelp:
    @pytest.mark.parametrize("flag", ["--help", "-h"])
    def test_help(self, flag: str) -> None:
        r = _run([flag])
        assert r.returncode == 0
        assert "usage:" in r.stdout and "--protocol-version" in r.stdout
        assert "2026-07-28" in r.stdout

    def test_era_help_is_a_table_dated_from_the_registry(self) -> None:
        text = cli.build_parser().format_help()
        rows = [line.strip() for line in text.splitlines()]
        assert "handshake  initialize only, 2024-11-05 to 2025-11-25" in rows
        assert "stateless  per-request _meta only, from 2026-07-28" in rows

    def test_help_rows_wrap_under_their_description(self) -> None:
        fmt = cli._HelpFormatter("prog")
        assert fmt._split_lines("intro\n  key  one two three four", 16) == [
            "intro",
            "  key  one two",
            "       three",
            "       four",
        ]
        assert fmt._split_lines("a plain sentence that is reflowed", 18) == ["a plain sentence", "that is reflowed"]

    def test_no_args_shows_usage(self) -> None:
        r = _run([])
        assert r.returncode == 1 and "usage:" in r.stdout

    def test_version(self) -> None:
        r = _run(["--version"])
        assert r.returncode == 0 and "mcp-test-driver" in r.stdout


class TestArgv:
    def test_bare_roots_means_cwd(self) -> None:
        argv = cli._normalise_argv(["--roots", "aifr", "mcp"])
        assert argv == [f"--roots={Path.cwd()}", "aifr", "mcp"]

    def test_options_after_target_belong_to_server(self) -> None:
        args = cli.build_parser().parse_args(cli._normalise_argv(["--no-trace", "srv", "--roots", "-x"]))
        assert args.target == ["srv", "--roots", "-x"]
        assert args.roots is None and args.trace is False

    def test_parse_headers(self) -> None:
        assert cli.parse_headers(["X-A: 1", "X-B:two words"]) == {"X-A": "1", "X-B": "two words"}
        with pytest.raises(ValueError):
            cli.parse_headers(["no-colon"])
        with pytest.raises(ValueError):
            cli.parse_headers(["X: a\r\nY: b"])

    def test_bearer_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MY_TOKEN", "abc")
        args = cli.build_parser().parse_args(["--bearer-env", "MY_TOKEN", "https://example.com/mcp"])
        t = cli.make_transport(args)
        assert t.wire.extra_headers["Authorization"] == "Bearer abc"

    def test_bearer_env_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("NOPE_TOKEN", raising=False)
        args = cli.build_parser().parse_args(["--bearer-env", "NOPE_TOKEN", "https://example.com/mcp"])
        with pytest.raises(ValueError, match="NOPE_TOKEN"):
            cli.make_transport(args)

    def test_http_target_takes_no_args(self) -> None:
        args = cli.build_parser().parse_args(["https://example.com/mcp", "extra"])
        with pytest.raises(ValueError):
            cli.make_transport(args)


class TestTransportDetection:
    @pytest.mark.parametrize("url", ["http://127.0.0.1:1/nonexistent", "https://127.0.0.1:1/nonexistent"])
    def test_url_uses_http(self, url: str) -> None:
        r = _run([url])
        assert r.returncode != 0
        assert "Connection failed" in r.stderr or "TLS" in r.stderr

    def test_command_uses_stdio(self) -> None:
        r = _run(["/nonexistent/command"])
        assert r.returncode != 0
        assert "Command not found" in r.stderr


class TestEndToEnd:
    def test_stdio_session(self, fake_stdio) -> None:  # noqa: ANN001
        cmd = fake_stdio({"tools": SAMPLE_TOOLS, "versions": ["2025-06-18"]})
        r = _run(["--no-trace", *cmd], stdin="echo text=hi\n/quit\n")
        assert r.returncode == 0, r.stderr
        assert "2025-06-18 via initialize handshake" in r.stdout
        assert '"text": "hi"' in r.stdout

    def test_quiet_skips_report(self, fake_stdio) -> None:  # noqa: ANN001
        r = _run(["-q", "--no-trace", *fake_stdio({"tools": SAMPLE_TOOLS})], stdin="")
        assert r.returncode == 0
        assert "Server capabilities" not in r.stdout

    def test_protocol_version_offered(self, fake_stdio) -> None:  # noqa: ANN001
        cmd = fake_stdio({"tools": SAMPLE_TOOLS, "versions": ["2024-11-05", "2025-11-25"]})
        r = _run(["--no-trace", "--protocol-version", "2024-11-05", *cmd], stdin="")
        assert "2024-11-05 via initialize handshake" in r.stdout

    def test_http_session(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({"tools": SAMPLE_TOOLS, "session_id": "s-1"})
        r = _run(["--no-trace", srv.url], stdin="echo text=web\n")
        assert r.returncode == 0, r.stderr
        assert "Mcp-Session-Id s-1" in r.stdout
        assert '"text": "web"' in r.stdout
        assert any(m == "DELETE" for (m, *_) in srv.requests)

    def test_exec_exits_zero_when_every_line_works(self, fake_stdio) -> None:  # noqa: ANN001
        r = _run(["-q", "--no-trace", "-c", "/list", "-c", "echo text=hi", *fake_stdio({"tools": SAMPLE_TOOLS})])
        assert r.returncode == 0, r.stdout

    @pytest.mark.parametrize("line", [
        "/nosuchcommand",
        "nosuchtool",
        "echo {not json",
        "/tasks frob",
        "/progress maybe",
        "/icon save 7 x.png",
        "/trace show 999",
    ])
    def test_exec_exits_one_when_a_line_fails(self, fake_stdio, line: str) -> None:  # noqa: ANN001
        r = _run(["-q", "--no-trace", "-c", line, "-c", "/list", *fake_stdio({"tools": SAMPLE_TOOLS})])
        assert r.returncode == 1, r.stdout
        assert "echo" in r.stdout  # a failed line does not stop the ones after it

    def test_initialize_failure_exits_nonzero(self, fake_stdio) -> None:  # noqa: ANN001
        r = _run(["--no-trace", "--era", "handshake", *fake_stdio({"mode": "stateless", "versions": ["2026-07-28"]})])
        assert r.returncode == 1 and "MCP error" in r.stderr

    def test_auto_era_reaches_stateless_server(self, fake_stdio) -> None:  # noqa: ANN001
        cmd = fake_stdio({"mode": "stateless", "versions": ["2026-07-28"], "tools": SAMPLE_TOOLS})
        r = _run(["--no-trace", *cmd], stdin="echo text=new\n")
        assert r.returncode == 0, r.stderr
        assert "2026-07-28 via stateless requests" in r.stdout
        assert '"text": "new"' in r.stdout

    DUAL = {"mode": "dual", "versions": ["2025-11-25", "2026-07-28"], "tools": SAMPLE_TOOLS}

    def test_protocol_version_selects_its_era(self, fake_stdio) -> None:  # noqa: ANN001
        # Under --era auto the probe would win, and the revision asked for would be ignored.
        r = _run(["--no-trace", "--protocol-version", "2025-11-25", *fake_stdio(self.DUAL)])
        assert "2025-11-25 via initialize handshake" in r.stdout
        r = _run(["--no-trace", "--protocol-version", "2026-07-28", *fake_stdio(self.DUAL)])
        assert "2026-07-28 via stateless requests" in r.stdout

    def test_explicit_era_overrides_protocol_version(self, fake_stdio) -> None:  # noqa: ANN001
        r = _run(["--no-trace", "--era", "stateless", "--protocol-version", "2025-11-25", *fake_stdio(self.DUAL)])
        assert "2026-07-28 via stateless requests" in r.stdout
        r = _run(["--no-trace", "--era", "auto", "--protocol-version", "2025-11-25", *fake_stdio(self.DUAL)])
        assert "2026-07-28 via stateless requests" in r.stdout

    def test_unknown_protocol_version_leaves_era_auto(self, fake_stdio) -> None:  # noqa: ANN001
        r = _run(["--no-trace", "--protocol-version", "2099-01-01", *fake_stdio({"tools": SAMPLE_TOOLS})])
        assert "via initialize handshake" in r.stdout

    def test_era_stateless_against_handshake_server_fails(self, fake_stdio) -> None:  # noqa: ANN001
        r = _run(["--no-trace", "--era", "stateless", "--probe-timeout", "1", *fake_stdio({"tools": SAMPLE_TOOLS})])
        assert r.returncode == 1 and "stateless" in r.stderr


class TestTokenCacheFlags:
    def _args(self, *argv: str) -> argparse.Namespace:
        return cli.build_parser().parse_args(cli._normalise_argv([*argv, "https://example.com/mcp"]))

    def test_off_unless_asked(self) -> None:
        assert cli.token_cache(self._args()) is None

    def test_file_flag_overrides_settings(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from mcp_test_driver.tokencache import FileCache

        monkeypatch.setenv("MCP_TEST_DRIVER_TOKEN_CACHE", "1")
        got = cli.token_cache(self._args("--token-cache", str(tmp_path / "t.json")))
        assert isinstance(got, FileCache) and got.location == tmp_path / "t.json"

    def test_contradiction(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="contradict"):
            cli.token_cache(self._args("--token-cache", str(tmp_path / "t.json"), "--no-token-cache"))

    def test_directory_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="names a file"):
            cli.token_cache(self._args("--token-cache", str(tmp_path)))

    def test_env_turns_on_default_dir_and_conformance_turns_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from mcp_test_driver.tokencache import DirCache, default_dir

        monkeypatch.setenv("MCP_TEST_DRIVER_TOKEN_CACHE", "1")
        got = cli.token_cache(self._args())
        assert isinstance(got, DirCache) and got.location == default_dir()
        assert cli.token_cache(self._args("--conformance-client")) is None

    def test_oauth_forget(self, tmp_path: Path) -> None:
        from mcp_test_driver.tokencache import DirCache, Entry, FileCache, default_dir

        def fill(cache: DirCache | FileCache) -> None:
            for host in ("a", "b"):
                cache.save(Entry(issuer="https://as", resource=f"https://{host}.example/mcp",
                                 client={"client_id": "c"}, token_endpoint=None, refresh_token="r"))

        f = FileCache(tmp_path / "t.json")
        fill(f)
        r = _run(["--token-cache", str(f.location), "--oauth-forget", "https://a.example/mcp"])
        assert r.returncode == 0 and "Deleted 1 " in r.stderr and len(f.entries()) == 1
        r = _run(["--token-cache", str(f.location), "--oauth-forget"])
        assert r.returncode == 0 and "Deleted 1 " in r.stderr and not f.location.exists()
        d = DirCache(default_dir())
        fill(d)
        r = _run(["--oauth-forget"])
        assert r.returncode == 0 and "Deleted 2 " in r.stderr and not d.location.exists()
        r = _run(["--oauth-forget"])
        assert r.returncode == 0 and "No cached OAuth credentials" in r.stderr
        assert _run(["--oauth-forget", "some-command"]).returncode == 1
