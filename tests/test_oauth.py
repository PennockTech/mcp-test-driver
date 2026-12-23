# Copyright 2026 Phil Pennock — see LICENSE file.

"""OAuth login flows against the fake authorization server."""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path
from typing import Any

import pytest
import urllib3

from mcp_test_driver.commands import Args
from mcp_test_driver.commands.web import AuthStatus
from mcp_test_driver.diagnostics import DiagnosticLog
from mcp_test_driver.negotiate import ConnectOptions, connect
from mcp_test_driver.oauth import CIMD_CLIENT_ID, OAuthClient, OAuthError, OAuthOptions, pkce_pair, status_lines
from mcp_test_driver.protocol import McpSession
from mcp_test_driver.repl import Repl
from mcp_test_driver.tokencache import DirCache, FileCache
from mcp_test_driver.transport import AuthRequiredError, HttpTransport
from mcp_test_driver.transport.http_sse import HttpSseTransport
from tests.conftest import SAMPLE_TOOLS


def browser(url: str) -> None:
    """Play the user's browser: follow the authorize redirect to the loopback callback."""
    pool = urllib3.PoolManager()
    r = pool.request("GET", url, redirect=False)
    loc = r.headers.get("Location")
    if loc:
        pool.request("GET", loc)


def _session(srv, cls: type[HttpTransport] = HttpTransport, **opts: Any) -> tuple[McpSession, OAuthClient]:  # noqa: ANN001
    t = cls(srv.url, timeout=10)
    t.trace = False
    s = McpSession(t)
    client = OAuthClient(srv.url, OAuthOptions(callback_port=0, **opts), s.findings, open_url=browser)
    t.auth = client
    return s, client


def _log(srv, kind: str) -> list[dict[str, Any]]:  # noqa: ANN001
    return [d for k, d in srv.auth.log if k == kind]


def _codes(s: McpSession) -> set[str]:
    return {f.code for f in s.findings}


SCEN: dict[str, Any] = {"tools": SAMPLE_TOOLS, "versions": ["2025-11-25"]}


class TestAuthorizationCode:
    def test_cimd_login_on_first_401(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({**SCEN, "oauth": {"cimd": True}})
        s, client = _session(srv)
        connect(s, ConnectOptions(era="handshake"))
        assert s.state.initialized and client.tokens is not None
        [auth] = _log(srv, "authorize")
        assert auth["client_id"] == CIMD_CLIENT_ID
        assert auth["code_challenge_method"] == "S256"
        assert auth["resource"] == srv.url
        assert auth["scope"] == "mcp"  # from scopes_supported
        [tok] = _log(srv, "token")
        assert tok["resource"] == srv.url and tok["code_verifier"] and tok["_auth_method"] == "none"
        assert [t["name"] for t in s.list_tools()] == ["echo"]
        s.transport.close()

    def test_challenge_scope_wins(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({**SCEN, "oauth": {"cimd": True, "challenge_scope": "mcp:special"}})
        s, _ = _session(srv)
        connect(s, ConnectOptions(era="handshake"))
        assert _log(srv, "authorize")[0]["scope"] == "mcp:special"
        s.transport.close()

    def test_offline_access_added_when_supported(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({**SCEN, "oauth": {"cimd": True, "scopes_supported": ["mcp", "offline_access"]}})
        s, _ = _session(srv)
        connect(s, ConnectOptions(era="handshake"))
        assert _log(srv, "authorize")[0]["scope"].split() == ["mcp", "offline_access"]
        s.transport.close()

    def test_dynamic_registration(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({**SCEN, "oauth": {"registration": True}})
        s, client = _session(srv)
        connect(s, ConnectOptions(era="handshake"))
        [reg] = _log(srv, "register")
        assert reg["application_type"] == "native" and reg["token_endpoint_auth_method"] == "none"
        assert client.registration and client.registration.via == "dcr"
        assert "dcr-used" in _codes(s)
        s.transport.close()

    @pytest.mark.parametrize("methods,expected", [
        (["client_secret_basic", "client_secret_post"], "client_secret_basic"),
        (["client_secret_post"], "client_secret_post"),
    ])
    def test_pre_registered_confidential(self, fake_http, methods: list[str], expected: str) -> None:  # noqa: ANN001
        srv = fake_http({**SCEN, "oauth": {"clients": {"c1": "s:1&"}, "auth_methods": methods}})
        s, _ = _session(srv, client_id="c1", client_secret="s:1&")
        connect(s, ConnectOptions(era="handshake"))
        assert _log(srv, "token")[0]["_auth_method"] == expected
        s.transport.close()

    def test_step_up_on_insufficient_scope(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({**SCEN, "oauth": {"cimd": True, "tool_scopes": {"echo": "write"}}})
        s, _ = _session(srv)
        connect(s, ConnectOptions(era="handshake"))
        resp = s.call_tool("echo", {"text": "hi"})
        assert "result" in resp
        scopes = [a["scope"].split() for a in _log(srv, "authorize")]
        assert scopes == [["mcp"], ["mcp", "write"]]
        s.transport.close()

    def test_refresh_when_expired(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({**SCEN, "oauth": {"cimd": True}})
        s, client = _session(srv)
        connect(s, ConnectOptions(era="handshake"))
        assert client.tokens is not None
        client.tokens.expires_at = time.time() - 1
        s.list_tools()
        grants = [t["grant_type"] for t in _log(srv, "token")]
        assert grants == ["authorization_code", "refresh_token"]
        s.transport.close()


    def test_revoked_refresh_token_means_a_new_login(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({**SCEN, "oauth": {"cimd": True}})
        s, client = _session(srv)
        connect(s, ConnectOptions(era="handshake"))
        assert client.tokens is not None
        client.tokens.expires_at = time.time() - 1
        srv.auth.tokens.clear()
        srv.auth.refresh.clear()
        assert s.list_tools()
        assert len(_log(srv, "authorize")) == 2
        s.transport.close()

    def test_server_rejecting_every_token_is_given_up_on(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({**SCEN, "oauth": {"cimd": True, "reject_tokens": True}})
        s, _ = _session(srv)
        with pytest.raises(AuthRequiredError):
            connect(s, ConnectOptions(era="handshake"))
        assert "auth-retry-limit" in _codes(s)
        s.transport.close()

    @pytest.mark.parametrize("cls", [HttpTransport, HttpSseTransport])
    def test_http_sse_server(self, fake_http, cls: type[HttpTransport]) -> None:  # noqa: ANN001
        """Both the fallback from Streamable HTTP and --transport sse log in."""
        srv = fake_http({**SCEN, "versions": ["2024-11-05"], "http_sse": True, "oauth": {"cimd": True}})
        s, _ = _session(srv, cls)
        connect(s, ConnectOptions())
        assert s.transport.kind == "sse" and s.list_tools()
        assert len(_log(srv, "authorize")) == 1
        s.transport.close()


class TestRefusals:
    @pytest.mark.parametrize("cfg,match", [
        ({"iss": "wrong"}, "not the expected issuer"),
        ({"iss_advertised": True, "iss": "missing"}, "sent none"),
        ({"deny": True}, "access_denied"),
        ({"prm_override": {"resource": "https://elsewhere.example/mcp"}}, "refusing to log in"),
    ])
    def test_refused(self, fake_http, cfg: dict[str, Any], match: str) -> None:  # noqa: ANN001
        srv = fake_http({**SCEN, "oauth": {"cimd": True, **cfg}})
        s, _ = _session(srv)
        with pytest.raises(OAuthError, match=match):
            connect(s, ConnectOptions(era="handshake"))
        s.transport.close()

    @pytest.mark.parametrize("endpoint,opened", [(None, True), ("file:///etc/passwd", False), ("vscode://x/y", False)])
    def test_browser_opens_only_web_urls(self, fake_http, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
                                         endpoint: str | None, opened: bool) -> None:
        urls: list[str] = []
        monkeypatch.setattr("webbrowser.open", urls.append)
        monkeypatch.setattr("mcp_test_driver.oauth.LOGIN_TIMEOUT", 0.3)  # nobody answers
        override = {"authorization_endpoint": endpoint} if endpoint else {}
        srv = fake_http({**SCEN, "oauth": {"cimd": True, "as_override": override}})
        log = DiagnosticLog()
        client = OAuthClient(srv.url, OAuthOptions(callback_port=0, browser=True), log)
        with pytest.raises(OAuthError, match="timed out"):
            client.login()
        assert bool(urls) == opened
        assert ("authorization-endpoint-scheme" in {f.code for f in log}) != opened

    def test_iss_correct_and_advertised(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({**SCEN, "oauth": {"cimd": True, "iss_advertised": True}})
        s, _ = _session(srv)
        connect(s, ConnectOptions(era="handshake"))
        assert s.state.initialized
        s.transport.close()

    def test_no_registration_route(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({**SCEN, "oauth": {}})
        s, _ = _session(srv)
        with pytest.raises(OAuthError, match="--client-id"):
            connect(s, ConnectOptions(era="handshake"))
        s.transport.close()

    def test_without_oauth_401_surfaces(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({**SCEN, "oauth": {"cimd": True}})
        t = HttpTransport(srv.url, timeout=10)
        t.trace = False
        with pytest.raises(AuthRequiredError):
            connect(McpSession(t), ConnectOptions(era="handshake"))


class TestOtherFlows:
    def test_client_credentials(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({**SCEN, "oauth": {"clients": {"m2m": "sec"}}})
        s, _ = _session(srv, flow="client-credentials", client_id="m2m", client_secret="sec")
        connect(s, ConnectOptions(era="handshake"))
        [tok] = _log(srv, "token")
        assert tok["grant_type"] == "client_credentials" and tok["resource"] == srv.url
        assert not _log(srv, "authorize")
        s.transport.close()

    def test_device_grant(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({**SCEN, "oauth": {"device": True}})
        s, _ = _session(srv, flow="device", client_id="public-cli")
        connect(s, ConnectOptions(era="handshake"))
        assert [t["grant_type"] for t in _log(srv, "token")][-1].endswith("device_code")
        assert "device-grant" in _codes(s)
        s.transport.close()


class TestCache:
    @staticmethod
    def _files(cache: Path) -> list[Path]:
        return sorted(cache.glob("*.json"))

    def test_refresh_token_cached_and_reused(self, fake_http, tmp_path: Path,
                                             capsys: pytest.CaptureFixture[str]) -> None:  # noqa: ANN001
        cache = tmp_path / "tokens"
        srv = fake_http({**SCEN, "oauth": {"cimd": True}})
        s, _ = _session(srv, token_cache=DirCache(cache))
        connect(s, ConnectOptions(era="handshake"))
        assert stat.S_IMODE(cache.stat().st_mode) == 0o700
        [f] = self._files(cache)
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
        saved = json.loads(f.read_text())
        assert saved["resource"] == srv.url and saved["issuer"] and saved["refresh_token"].startswith("ref-")
        assert "tok-" not in f.read_text()  # never an access token
        s.transport.close()
        capsys.readouterr()
        s2, client2 = _session(srv, token_cache=DirCache(cache))
        assert client2.tokens is not None and client2.tokens.access_token == ""
        connect(s2, ConnectOptions(era="handshake"))
        assert len(_log(srv, "authorize")) == 1  # no second login
        assert _log(srv, "token")[-1]["grant_type"] == "refresh_token"
        err = capsys.readouterr().err
        assert err.count("Using the cached OAuth refresh token") == 1 and str(f) in err
        # The refreshed token replaced the old one in the same file.
        assert self._files(cache) == [f] and json.loads(f.read_text())["refresh_token"] != saved["refresh_token"]
        s2.transport.close()

    def test_no_cache_by_default(self, fake_http, tmp_path: Path) -> None:  # noqa: ANN001
        srv = fake_http({**SCEN, "oauth": {"cimd": True}})
        s, client = _session(srv)
        connect(s, ConnectOptions(era="handshake"))
        assert client.cache is None
        assert not any(Path(os.environ["XDG_STATE_HOME"]).parent.rglob("*.json"))
        s.transport.close()

    def test_rejected_refresh_token_is_removed_then_login(self, fake_http, tmp_path: Path) -> None:  # noqa: ANN001
        cache = tmp_path / "tokens"
        srv = fake_http({**SCEN, "oauth": {"cimd": True}})
        s, _ = _session(srv, token_cache=DirCache(cache))
        connect(s, ConnectOptions(era="handshake"))
        s.transport.close()
        srv.auth.refresh.clear()  # the AS forgets every refresh token
        s2, client2 = _session(srv, token_cache=DirCache(cache))
        connect(s2, ConnectOptions(era="handshake"))
        assert s2.state.initialized and len(_log(srv, "authorize")) == 2
        [f] = self._files(cache)
        assert json.loads(f.read_text())["refresh_token"] == client2.tokens.refresh_token
        s2.transport.close()

    def test_other_client_not_reused(self, fake_http, tmp_path: Path) -> None:  # noqa: ANN001
        cache = tmp_path / "tokens"
        srv = fake_http({**SCEN, "oauth": {"cimd": True}})
        s, _ = _session(srv, token_cache=DirCache(cache))
        connect(s, ConnectOptions(era="handshake"))
        s.transport.close()
        _, other = _session(srv, token_cache=DirCache(cache), client_id="someone-else")
        assert other.tokens is None

    def test_preregistered_secret_never_written(self, fake_http, tmp_path: Path) -> None:  # noqa: ANN001
        cache = tmp_path / "tokens"
        srv = fake_http({**SCEN, "oauth": {"clients": {"conf": "s3cret"}}})
        s, _ = _session(srv, token_cache=DirCache(cache), client_id="conf", client_secret="s3cret")
        connect(s, ConnectOptions(era="handshake"))
        [f] = self._files(cache)
        assert "s3cret" not in f.read_text()
        s.transport.close()
        s2, client2 = _session(srv, token_cache=DirCache(cache), client_id="conf", client_secret="s3cret")
        assert client2.registration is not None and client2.registration.client_secret == "s3cret"
        connect(s2, ConnectOptions(era="handshake"))
        assert len(_log(srv, "authorize")) == 1
        s2.transport.close()

    @pytest.mark.parametrize("mode", [0o644, 0o640, 0o604])
    def test_loose_file_ignored(self, fake_http, tmp_path: Path, mode: int,
                                capsys: pytest.CaptureFixture[str]) -> None:  # noqa: ANN001
        cache = tmp_path / "tokens"
        srv = fake_http({**SCEN, "oauth": {"cimd": True}})
        s, _ = _session(srv, token_cache=DirCache(cache))
        connect(s, ConnectOptions(era="handshake"))
        s.transport.close()
        [f] = self._files(cache)
        os.chmod(f, mode)
        _, client = _session(srv, token_cache=DirCache(cache))
        assert client.tokens is None
        assert "is open to others" in capsys.readouterr().err

    def test_loose_directory_ignored(self, fake_http, tmp_path: Path) -> None:  # noqa: ANN001
        cache = tmp_path / "tokens"
        srv = fake_http({**SCEN, "oauth": {"cimd": True}})
        s, _ = _session(srv, token_cache=DirCache(cache))
        connect(s, ConnectOptions(era="handshake"))
        s.transport.close()
        os.chmod(cache, 0o755)
        _, client = _session(srv, token_cache=DirCache(cache))
        assert client.tokens is None

    def test_symlinked_file_ignored(self, fake_http, tmp_path: Path) -> None:  # noqa: ANN001
        cache = tmp_path / "tokens"
        srv = fake_http({**SCEN, "oauth": {"cimd": True}})
        s, _ = _session(srv, token_cache=DirCache(cache))
        connect(s, ConnectOptions(era="handshake"))
        s.transport.close()
        [f] = self._files(cache)
        real = tmp_path / "elsewhere.json"
        f.rename(real)
        f.symlink_to(real)
        _, client = _session(srv, token_cache=DirCache(cache))
        assert client.tokens is None

    def test_logout_deletes_the_file(self, fake_http, tmp_path: Path) -> None:  # noqa: ANN001
        cache = tmp_path / "tokens"
        srv = fake_http({**SCEN, "oauth": {"cimd": True}})
        s, client = _session(srv, token_cache=DirCache(cache))
        connect(s, ConnectOptions(era="handshake"))
        assert self._files(cache)
        client.logout()
        assert not self._files(cache)
        s.transport.close()


class TestCacheFile:
    def test_one_file_per_run_reused(self, fake_http, tmp_path: Path) -> None:  # noqa: ANN001
        srv = fake_http({**SCEN, "oauth": {"cimd": True}})
        files = [tmp_path / f"run{i}.json" for i in range(2)]
        for f in files:
            s, _ = _session(srv, token_cache=FileCache(f))
            connect(s, ConnectOptions(era="handshake"))
            s.transport.close()
            assert stat.S_IMODE(f.stat().st_mode) == 0o600
            assert "tok-" not in f.read_text()
        assert len(_log(srv, "authorize")) == 2
        seeded = tmp_path / "seeded.json"
        seeded.write_bytes(files[0].read_bytes())
        os.chmod(seeded, 0o600)
        s, client = _session(srv, token_cache=FileCache(seeded))
        connect(s, ConnectOptions(era="handshake"))
        assert len(_log(srv, "authorize")) == 2 and _log(srv, "token")[-1]["grant_type"] == "refresh_token"
        assert "token cache: " + str(seeded) in "\n".join(status_lines(client.status()))
        s.transport.close()

    def test_older_format_replaced_not_read(self, fake_http, tmp_path: Path) -> None:  # noqa: ANN001
        f = tmp_path / "tokens.json"
        srv = fake_http({**SCEN, "oauth": {"cimd": True}})
        f.write_text(json.dumps({srv.url: {"issuer": "x", "registration": {}, "tokens": {"access_token": "old"}}}))
        os.chmod(f, 0o600)
        s, client = _session(srv, token_cache=FileCache(f))
        assert client.tokens is None
        connect(s, ConnectOptions(era="handshake"))
        assert json.loads(f.read_text())["version"] == 1 and "old" not in f.read_text()
        s.transport.close()

    def test_foreign_file_never_overwritten(self, fake_http, tmp_path: Path,
                                            capsys: pytest.CaptureFixture[str]) -> None:  # noqa: ANN001
        f = tmp_path / "package.json"
        f.write_text('{"name": "precious"}')
        os.chmod(f, 0o600)
        srv = fake_http({**SCEN, "oauth": {"cimd": True}})
        s, _ = _session(srv, token_cache=FileCache(f))
        connect(s, ConnectOptions(era="handshake"))
        assert f.read_text() == '{"name": "precious"}'
        assert "is not an mcp-test-driver token cache" in capsys.readouterr().err
        s.transport.close()


def test_repl_auth_commands(fake_http, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: ANN001
    srv = fake_http({**SCEN, "oauth": {"cimd": True}})
    s, _ = _session(srv)
    connect(s, ConnectOptions(era="handshake"))
    r = Repl(s)
    r.handle_line("/auth status")
    out = capsys.readouterr().out
    assert "refresh token: yes" in out and "tok-" in out and "client:" in out
    status = AuthStatus().provide(r, Args({}))
    assert status is not None and status["logged_in"] and status["refresh_token"]
    tokens = s.transport.auth.tokens  # type: ignore[union-attr]
    assert tokens.access_token not in json.dumps(status) and tokens.refresh_token not in json.dumps(status)
    assert capsys.readouterr().out == ""
    r.handle_line("/auth refresh")
    r.handle_line("/auth logout")
    assert "Logged out" in capsys.readouterr().out
    r.handle_line("/auth status")
    assert "not logged in" in capsys.readouterr().out and r.failures == 0
    s.transport.close()


def test_pkce_pair() -> None:
    verifier, challenge = pkce_pair()
    assert 43 <= len(verifier) <= 128 and "=" not in challenge


def test_cli_client_credentials(fake_http) -> None:  # noqa: ANN001
    import subprocess
    import sys

    srv = fake_http({**SCEN, "oauth": {"clients": {"m2m": "zq-s3cr3t-77"}}})
    r = subprocess.run(
        [sys.executable, "-m", "mcp_test_driver", "--auth-flow", "client-credentials",
         "--client-id", "m2m", "--client-secret-env", "M2M_SECRET", srv.url],
        input="echo text=authed\n", capture_output=True, text=True, timeout=30,
        env={**os.environ, "M2M_SECRET": "zq-s3cr3t-77"},
    )
    assert r.returncode == 0, r.stderr
    assert '"text": "authed"' in r.stdout
    assert "Logged in." in r.stderr
    assert "zq-s3cr3t-77" not in r.stdout + r.stderr  # never echoed, even with tracing


def test_bare_host_refusal_names_the_endpoint(fake_http) -> None:  # noqa: ANN001
    srv = fake_http({**SCEN, "oauth": {"cimd": True}})
    client = OAuthClient(srv.origin, OAuthOptions(callback_port=0), DiagnosticLog(), open_url=browser)
    # The bare host's 401 points at the metadata of the server at /mcp.
    challenge = f'Bearer resource_metadata="{srv.origin}/.well-known/oauth-protected-resource/mcp"'
    with pytest.raises(OAuthError, match="connect to it instead"):
        client.login(challenge)
