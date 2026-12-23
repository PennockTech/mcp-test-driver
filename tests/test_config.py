# Copyright 2026 Phil Pennock — see LICENSE file.
# ruff: noqa: F811

"""REPL settings from the config files: per-server blocks and the history file (decision 0025)."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

import pytest

from mcp_test_driver import cli
from mcp_test_driver.completion import _get_readline
from mcp_test_driver.config import ConfigError, Settings, load, matches
from mcp_test_driver.history import HistoryFile, forget_last, path_for, target_key
from mcp_test_driver.tokencache import CONFIG_NAME, configured
from tests.test_repl import ReplFactory, make_repl  # noqa: F401


def readline_or_skip() -> Any:
    """The readline the prompt uses: gnureadline where installed, else readline (perhaps libedit)."""
    rl = _get_readline()
    if rl is None:
        pytest.skip("no readline")
    return rl


def user_file(text: str) -> Path:
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "mcp-test-driver" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


class TestMatching:
    @pytest.mark.parametrize("pattern, url", [
        ("https://*.mcp.example.org/", "https://a.mcp.example.org/mcp"),
        ("https://*.mcp.example.org/", "https://a.b.mcp.example.org/"),
        ("https://MCP.example.org/", "https://mcp.example.org/x"),
        ("https://mcp.example.org/v1", "https://mcp.example.org/v1/mcp"),
        ("https://mcp.example.org/v1/", "https://mcp.example.org/v1"),
        ("http://localhost/", "http://localhost:8080/mcp"),  # no port given: any port
        ("http://localhost:8080/", "http://localhost:8080/mcp"),
    ])
    def test_matches(self, pattern: str, url: str) -> None:
        assert matches(pattern, url, stdio=False)

    @pytest.mark.parametrize("pattern, url", [
        ("https://*.mcp.example.org/", "https://mcp.example.org/"),  # * is at least one label
        ("https://*.mcp.example.org/", "https://evilmcp.example.org/"),
        ("https://mcp.example.org/", "http://mcp.example.org/"),
        ("https://mcp.example.org/v1", "https://mcp.example.org/v10"),
        ("http://localhost:8080/", "http://localhost:9090/"),
        ("stdio", "https://mcp.example.org/"),
    ])
    def test_does_not_match(self, pattern: str, url: str) -> None:
        assert not matches(pattern, url, stdio=False)

    def test_stdio_block_is_for_stdio_servers_only(self) -> None:
        assert matches("stdio", None, stdio=True)
        assert not matches("https://a.example/", None, stdio=True)


class TestLayers:
    def test_defaults(self, repo: Path) -> None:
        s = load("https://a.example/mcp", stdio=False, cwd=repo)
        assert (s.hints, s.result_value, s.history, s.history_shared) == (True, "json", False, None)

    def test_blocks_apply_in_order_over_the_top_level(self, repo: Path) -> None:
        user_file('hints = false\nresult_value = "envelope"\n[history]\nenabled = true\nsize = 50\n'
                  '[server."https://*.example.org/"]\nhints = true\nhistory.shared = "ex"\n'
                  '[server."https://a.example.org/"]\nresult_value = "json"\n')
        (repo / CONFIG_NAME).write_text('[server."https://a.example.org/mcp"]\nhints = false\n')
        s = load("https://a.example.org/mcp", stdio=False, cwd=repo)
        assert (s.hints, s.result_value, s.history, s.history_size, s.history_shared) == (
            False, "json", True, 50, "ex")
        other = load("https://b.example.org/", stdio=False, cwd=repo)
        assert (other.hints, other.result_value, other.history_shared) == (True, "envelope", "ex")
        assert load(None, stdio=True, cwd=repo).history_shared is None

    def test_stdio_block(self, repo: Path) -> None:
        user_file("[server.stdio]\nhints = false\n")
        assert load(None, stdio=True, cwd=repo).hints is False
        assert load("https://a.example/", stdio=False, cwd=repo).hints is True

    def test_project_files_can_be_turned_off(self, repo: Path) -> None:
        user_file("[config]\nproject_files = false\n")
        (repo / CONFIG_NAME).write_text("hints = false\n")
        assert load(None, stdio=True, cwd=repo).hints is True

    def test_token_cache_settings_still_read_beside_them(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        user_file('hints = false\n[oauth]\ntoken_cache = true\n[server.stdio]\nhints = true\n')
        assert configured(repo).enabled
        assert load(None, stdio=True, cwd=repo).hints is True
        assert "Warning" not in capsys.readouterr().err


class TestMistakes:
    def test_every_block_is_checked_even_unused(self, repo: Path) -> None:
        user_file('[server."https://other.example/"]\nresult_value = "xml"\n')
        with pytest.raises(ConfigError, match='"json" or "envelope"'):
            load("https://a.example/", stdio=False, cwd=repo)

    @pytest.mark.parametrize("text, why", [
        ("hints = 1\n", "hints in top level must be true or false"),
        ('[server."ftp://x/"]\nhints = true\n', "http or https URL"),
        ('[server."https://x/"]\nhistory.shared = "../up"\n', "history.shared"),
        ("[history]\nsize = 0\n", "history.size"),
        ("[server]\nhints = true\n", "[server.stdio]"),
        ("hints = [", "config.toml"),
    ])
    def test_errors_name_the_file(self, repo: Path, text: str, why: str) -> None:
        user_file(text)
        with pytest.raises(ConfigError) as e:
            load(None, stdio=True, cwd=repo)
        assert why in str(e.value) and "config.toml" in str(e.value)

    def test_unknown_settings_are_warned_about(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        user_file('colour = true\n[server.stdio]\nhint = false\nhistory.enabled = true\n')
        load(None, stdio=True, cwd=repo)
        err = capsys.readouterr().err
        assert "'colour'" in err and "'hint'" in err and "history.enabled in [server.stdio]" in err


class TestHistoryFile:
    def test_one_file_per_server_without_credentials_in_the_key(self) -> None:
        a = target_key("https://user:pw@MCP.example.org/mcp?token=x#f")
        assert a == target_key("https://mcp.example.org/mcp") and a.startswith("mcp.example.org-")
        assert target_key("https://mcp.example.org/other") != a
        assert target_key(None, ("uvx", "server", "--token=x")).startswith("uvx-")
        assert path_for(None, (), "ex").name == "shared-ex"
        assert path_for("https://a/", (), None).parent.name == "history"

    def test_kept_between_runs_with_safe_modes(self, tmp_path: Path) -> None:
        rl = readline_or_skip()
        path = tmp_path / "state" / "h" / "server"
        rl.clear_history()
        h = HistoryFile(path, size=2)
        assert h.load(rl)
        for line in ("one", "two", "three"):
            rl.add_history(line)
        h.save(rl)
        lines = path.read_text().split()
        assert lines[-2:] == ["two", "three"] and "one" not in lines  # cut to size
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        rl.clear_history()
        assert HistoryFile(path, 10).load(rl) and rl.get_history_item(1) == "two"

    def test_a_line_typed_with_a_space_is_forgotten(self) -> None:
        rl = readline_or_skip()
        rl.clear_history()
        rl.add_history("kept")
        rl.add_history(" secret")
        forget_last(rl)
        assert rl.get_current_history_length() == 1 and rl.get_history_item(1) == "kept"

    @pytest.mark.parametrize("make", ["open-dir", "open-file", "symlink"])
    def test_unsafe_places_are_refused(self, tmp_path: Path, make: str, capsys: pytest.CaptureFixture[str]) -> None:
        rl = readline_or_skip()
        d = tmp_path / "h"
        d.mkdir(mode=0o700)
        path = d / "server"
        if make == "open-dir":
            d.chmod(0o755)
        elif make == "open-file":
            path.write_text("x\n")
            path.chmod(0o644)
        else:
            (tmp_path / "elsewhere").write_text("")
            path.symlink_to(tmp_path / "elsewhere")
        h = HistoryFile(path, 10)
        assert not h.load(rl) and not h.usable
        assert "not using it" in capsys.readouterr().err


class TestChoosingTheFile:
    class Args:
        no_history = False
        history_file: Path | None = None

    def test_flags_and_config(self, tmp_path: Path) -> None:
        class T:
            kind = "http"
            url = "https://a.example/mcp"

        args = self.Args()
        assert cli.history_file(T(), args, Settings()) is None  # type: ignore[arg-type]
        on = Settings(history=True, history_size=7)
        chosen = cli.history_file(T(), args, on)  # type: ignore[arg-type]
        assert chosen is not None and chosen.path == path_for(T.url, (), None) and chosen.size == 7
        args.history_file = tmp_path / "h"
        chosen = cli.history_file(T(), args, Settings())  # type: ignore[arg-type]
        assert chosen is not None and chosen.path == tmp_path / "h"
        args.no_history = True
        assert cli.history_file(T(), args, on) is None  # type: ignore[arg-type]


class TestAtThePrompt:
    def test_lines_kept_except_those_typed_with_a_space(
        self, make_repl: ReplFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        rl = readline_or_skip()
        rl.clear_history()
        typed = iter(["/ping", " /result show", "/tools"])

        def read_line(prompt: str, hook: object = None) -> str:  # what input() does with readline loaded
            line = next(typed, None)
            if line is None:
                raise EOFError
            rl.add_history(line)
            return line

        monkeypatch.setattr("mcp_test_driver.repl.read_line", read_line)
        monkeypatch.setattr("mcp_test_driver.repl.setup_readline", lambda *a: None)
        monkeypatch.setattr("mcp_test_driver.history._get_readline", lambda: rl)
        repl = make_repl()
        repl.history = HistoryFile(tmp_path / "h" / "server", 100)
        repl.run()
        lines = (tmp_path / "h" / "server").read_text().splitlines()
        assert "/ping" in lines and "/tools" in lines
        assert not any("result" in line for line in lines)
