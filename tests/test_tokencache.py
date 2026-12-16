# Copyright 2026 Phil Pennock — see LICENSE file.

"""What turns the OAuth token cache on, and how its files are kept."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from mcp_test_driver.tokencache import (
    CONFIG_NAME,
    ENV_VAR,
    CacheConfigError,
    Entry,
    Setting,
    TokenCache,
    configured,
    default_dir,
    project_configs,
    resolve_dir,
)

ON = "[oauth]\ntoken_cache = true\n"
OFF = "[oauth]\ntoken_cache = false\n"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A git checkout with a nested working directory, inside an unrelated parent."""
    root = tmp_path / "outer" / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "sub" / "deeper").mkdir(parents=True)
    return root


def _user_config(text: str) -> Path:
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "mcp-test-driver" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class TestConfigFiles:
    def test_none_by_default(self, repo: Path) -> None:
        assert project_configs(repo / "sub") == []
        assert configured(repo / "sub") == Setting(False, "default")

    def test_parent_within_checkout(self, repo: Path) -> None:
        (repo / CONFIG_NAME).write_text(ON)
        assert project_configs(repo / "sub" / "deeper") == [repo / CONFIG_NAME]
        assert configured(repo / "sub" / "deeper").enabled

    def test_nearer_project_file_overrides(self, repo: Path) -> None:
        (repo / CONFIG_NAME).write_text(ON)
        (repo / "sub" / CONFIG_NAME).write_text(OFF)
        assert project_configs(repo / "sub" / "deeper") == [repo / CONFIG_NAME, repo / "sub" / CONFIG_NAME]
        assert not configured(repo / "sub" / "deeper").enabled

    def test_file_without_the_key_does_not_override(self, repo: Path) -> None:
        (repo / CONFIG_NAME).write_text(ON)
        (repo / "sub" / CONFIG_NAME).write_text("# nothing yet\n")
        assert configured(repo / "sub") == Setting(True, str(repo / CONFIG_NAME))

    def test_stops_at_git_root(self, repo: Path) -> None:
        (repo.parent / CONFIG_NAME).write_text(ON)
        assert project_configs(repo / "sub") == []

    def test_outside_a_checkout_only_cwd(self, tmp_path: Path) -> None:
        (tmp_path / CONFIG_NAME).write_text(ON)
        (tmp_path / "a").mkdir()
        assert project_configs(tmp_path / "a") == []
        assert project_configs(tmp_path) == [tmp_path / CONFIG_NAME]

    def test_user_config_alone(self, repo: Path) -> None:
        user = _user_config(ON)
        assert configured(repo) == Setting(True, str(user))

    def test_project_overrides_user(self, repo: Path) -> None:
        _user_config(ON)
        (repo / CONFIG_NAME).write_text(OFF)
        assert configured(repo) == Setting(False, str(repo / CONFIG_NAME))

    def test_user_config_can_ignore_project_files(self, repo: Path) -> None:
        user = _user_config("[config]\nproject_files = false\n" + OFF)
        (repo / CONFIG_NAME).write_text(ON)
        assert configured(repo) == Setting(False, str(user))
        _user_config("[config]\nproject_files = false\n")
        assert configured(repo) == Setting(False, "default")

    def test_project_file_cannot_set_project_files(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _user_config("[config]\nproject_files = false\n")
        (repo / "sub" / CONFIG_NAME).write_text("[config]\nproject_files = true\n" + ON)
        assert not configured(repo / "sub").enabled
        _user_config("")
        assert configured(repo / "sub").enabled
        assert "[config] is only in the user config file" in capsys.readouterr().err

    def test_unknown_key_warns(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        (repo / CONFIG_NAME).write_text("[oauth]\ntoken_cache = true\ntoken_cache_dir = '/tmp/x'\n")
        assert configured(repo).enabled
        assert "unknown setting oauth.token_cache_dir" in capsys.readouterr().err

    @pytest.mark.parametrize("text", ["[oauth]\ntoken_cache = 'yes'\n", "oauth = 1\n", "[oauth\n"])
    def test_bad_project_config_is_an_error(self, repo: Path, text: str) -> None:
        (repo / CONFIG_NAME).write_text(text)
        with pytest.raises(CacheConfigError, match=CONFIG_NAME):
            configured(repo)

    def test_bad_user_config_is_an_error(self, repo: Path) -> None:
        _user_config("[config]\nproject_files = 'no'\n")
        with pytest.raises(CacheConfigError, match="config.toml"):
            configured(repo)


class TestResolve:
    @pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
    def test_env_on(self, repo: Path, value: str) -> None:
        assert resolve_dir(None, False, repo, {**os.environ, ENV_VAR: value}) == default_dir()

    def test_env_off_beats_config(self, repo: Path) -> None:
        (repo / CONFIG_NAME).write_text(ON)
        assert resolve_dir(None, False, repo, {**os.environ, ENV_VAR: "0"}) is None

    def test_env_bad_value(self, repo: Path) -> None:
        with pytest.raises(CacheConfigError, match=ENV_VAR):
            resolve_dir(None, False, repo, {**os.environ, ENV_VAR: "maybe"})

    def test_flags_beat_everything(self, repo: Path, tmp_path: Path) -> None:
        (repo / CONFIG_NAME).write_text(ON)
        env = {**os.environ, ENV_VAR: "1"}
        assert resolve_dir(None, True, repo, env) is None
        (repo / CONFIG_NAME).write_text(OFF)
        assert resolve_dir("", False, repo, {**os.environ, ENV_VAR: "0"}) == default_dir()
        assert resolve_dir(str(tmp_path / "c"), False, repo) == tmp_path / "c"

    def test_xdg_state_home(self, tmp_path: Path) -> None:
        assert default_dir({"XDG_STATE_HOME": str(tmp_path)}) == tmp_path / "mcp-test-driver" / "tokens"
        # A relative value is invalid under the XDG spec.
        assert default_dir({"XDG_STATE_HOME": "rel"}) == Path.home() / ".local/state/mcp-test-driver/tokens"


def _entry(resource: str = "https://a.example/mcp", client: str = "c1", issuer: str = "https://as.example",
           saved_at: float = 1.0) -> Entry:
    return Entry(issuer=issuer, resource=resource, client={"client_id": client, "via": "cimd"},
                 token_endpoint=f"{issuer}/token", refresh_token="r", saved_at=saved_at)


class TestTokenCache:
    def test_one_file_per_issuer_resource_client(self, tmp_path: Path) -> None:
        cache = TokenCache(tmp_path / "t")
        paths = {cache.save(_entry()), cache.save(_entry(client="c2")), cache.save(_entry(issuer="https://b")),
                 cache.save(_entry(resource="https://b.example/mcp")), cache.save(_entry())}
        assert len(paths) == 4
        assert stat.S_IMODE((tmp_path / "t").stat().st_mode) == 0o700
        assert all(p is not None and stat.S_IMODE(p.stat().st_mode) == 0o600 for p in paths)
        assert all(p is not None and p.name.startswith(("a.example-", "b.example-")) for p in paths)

    def test_load_newest_matching(self, tmp_path: Path) -> None:
        cache = TokenCache(tmp_path / "t")
        cache.save(_entry(issuer="https://old", saved_at=1.0))
        cache.save(_entry(issuer="https://new", saved_at=2.0))
        cache.save(_entry(client="c2", saved_at=3.0))
        got = cache.load("https://a.example/mcp", "c1")
        assert got is not None and got.issuer == "https://new"
        assert cache.load("https://a.example/mcp") is not None
        assert cache.load("https://other.example/mcp") is None

    def test_no_temporary_files_left(self, tmp_path: Path) -> None:
        cache = TokenCache(tmp_path / "t")
        cache.save(_entry())
        assert [p.name.endswith(".json") for p in (tmp_path / "t").iterdir()] == [True]

    def test_foreign_files_ignored(self, tmp_path: Path) -> None:
        cache = TokenCache(tmp_path / "t")
        cache.save(_entry())
        bad = tmp_path / "t" / "junk.json"
        bad.write_text("{not json")
        os.chmod(bad, 0o600)
        assert cache.load("https://a.example/mcp") is not None

    def test_forget_one_resource(self, tmp_path: Path) -> None:
        cache = TokenCache(tmp_path / "t")
        cache.save(_entry())
        keep = cache.save(_entry(resource="https://b.example/mcp"))
        assert len(cache.forget("https://a.example/mcp")) == 1
        assert keep is not None and keep.exists()

    def test_forget_everything(self, tmp_path: Path) -> None:
        cache = TokenCache(tmp_path / "t")
        cache.save(_entry())
        cache.save(_entry(client="c2"))
        (tmp_path / "t" / ".stale.json.abcd.tmp").write_text("x")
        assert len(cache.forget()) == 3
        assert not (tmp_path / "t").exists()

    def test_forget_missing_dir(self, tmp_path: Path) -> None:
        assert TokenCache(tmp_path / "none").forget() == []
