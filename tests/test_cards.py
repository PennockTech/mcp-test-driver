# Copyright 2026 Phil Pennock — see LICENSE file.

"""Server Cards and AI Catalogs (SEP-2127): checks, the report, and --server-card."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from mcp_test_driver import cards
from mcp_test_driver.diagnostics import DiagnosticLog, Level
from mcp_test_driver.fetch import JsonFetcher
from mcp_test_driver.negotiate import ConnectOptions, connect
from mcp_test_driver.protocol import McpSession
from mcp_test_driver.repl import Repl
from mcp_test_driver.transport import HttpTransport
from tests.conftest import SAMPLE_TOOLS

EXAMPLES = Path(__file__).parent.parent / "docs" / "specs" / "ext-server-card" / "examples" / "ServerCard"
PUBLIC_CARD_URL = "https://mcp.example.com/mcp/server-card"

GOOD_HEADERS = {
    "Content-Type": cards.CARD_MEDIA_TYPE,
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET",
    "Access-Control-Allow-Headers": "Content-Type, If-None-Match",
    "Access-Control-Expose-Headers": "ETag",
    "Cache-Control": "public, max-age=3600",
    "ETag": '"v1"',
}


def _card(**over: Any) -> dict[str, Any]:
    card: dict[str, Any] = {"$schema": cards.CARD_SCHEMA_URI, "name": "com.example/weather", "version": "1.0.0",
                            "description": "Weather forecasts"}
    card.update(over)
    return {k: v for k, v in card.items() if v is not None}


def _codes(log: DiagnosticLog, level: Level | None = None) -> set[str]:
    return {f.code for f in log if level is None or f.level == level}


def _errors(log: DiagnosticLog) -> set[str]:
    return _codes(log, Level.ERROR)


class TestUpstreamExamples:
    """The extension's own valid and invalid example cards."""

    @pytest.mark.parametrize("path", sorted((EXAMPLES / "valid").glob("*.json")), ids=lambda p: p.stem)
    def test_valid_cards_have_no_errors(self, path: Path) -> None:
        log = DiagnosticLog()
        cards.check_card(log, json.loads(path.read_text()), card_url=PUBLIC_CARD_URL)
        assert not _errors(log), [f.message for f in log]

    @pytest.mark.parametrize("path", sorted((EXAMPLES / "invalid").glob("*.json")), ids=lambda p: p.stem)
    def test_invalid_cards_have_errors(self, path: Path) -> None:
        log = DiagnosticLog()
        cards.check_card(log, json.loads(path.read_text()), card_url=PUBLIC_CARD_URL)
        assert _errors(log)

    def test_examples_agree_with_the_vendored_schema(self) -> None:
        jsonschema = pytest.importorskip("jsonschema")
        schema = json.loads((EXAMPLES.parent.parent / "schema.json").read_text())
        validator = jsonschema.Draft7Validator({**schema, "$ref": "#/$defs/ServerCard"})
        for kind in ("valid", "invalid"):
            for path in (EXAMPLES / kind).glob("*.json"):
                assert validator.is_valid(json.loads(path.read_text())) == (kind == "valid"), path.name


class TestCardChecks:
    def test_minimal_card_is_clean(self) -> None:
        log = DiagnosticLog()
        cards.check_card(log, _card(), card_url=PUBLIC_CARD_URL)
        assert not log.items

    @pytest.mark.parametrize("over, code", [
        ({"name": "weather"}, "server-card-name"),
        ({"name": "a/b/c"}, "server-card-name"),
        ({"version": "^1.2.3"}, "server-card-version"),
        ({"version": "1.x"}, "server-card-version"),
        ({"description": ""}, "server-card-description"),
        ({"description": "x" * 101}, "server-card-description"),
        ({"title": 7}, "server-card-title"),
        ({"$schema": "https://static.modelcontextprotocol.io/schemas/v1/server.schema.json"}, "server-card-schema"),
        ({"repository": {"url": "https://github.com/x/y", "source": "github", "subfolder": "../up"}},
         "server-card-repository"),
        ({"remotes": [{"type": "websocket", "url": "https://mcp.example.com/mcp"}]}, "server-card-remote"),
        ({"remotes": [{"type": "streamable-http", "url": "ftp://x/y"}]}, "server-card-remote"),
        ({"remotes": [{"type": "sse", "url": "https://x.example/mcp", "extensionsInfo": {"events": {}}}]},
         "server-card-extensions-info"),
    ])
    def test_schema_errors(self, over: dict[str, Any], code: str) -> None:
        log = DiagnosticLog()
        cards.check_card(log, _card(**over), card_url=PUBLIC_CARD_URL)
        assert code in _errors(log)

    def test_non_semver_is_only_a_note(self) -> None:
        log = DiagnosticLog()
        cards.check_card(log, _card(version="2026.12"), card_url=PUBLIC_CARD_URL)
        assert _codes(log) == {"server-card-version"} and not _errors(log)
        assert "leading" not in next(iter(log)).message

    @pytest.mark.parametrize("version", ["v0.5.3", "V1.0.0-rc.1"])
    def test_leading_v_names_the_fix(self, version: str) -> None:
        log = DiagnosticLog()
        cards.check_card(log, _card(version=version), card_url=PUBLIC_CARD_URL)
        [finding] = [f for f in log if f.code == "server-card-version"]
        assert f"(drop the leading {version[0]!r}: {version[1:]!r})" in finding.message
        assert not _errors(log)

    @pytest.mark.parametrize("inp", [
        {"name": "X-Api-Key", "isSecret": True, "value": "sk-live-123"},
        {"name": "X-Api-Key", "isSecret": True, "default": "sk-live-123"},
    ])
    def test_secrets_must_not_be_published(self, inp: dict[str, Any]) -> None:
        log = DiagnosticLog()
        remote = {"type": "streamable-http", "url": "https://mcp.example.com/mcp", "headers": [inp]}
        cards.check_card(log, _card(remotes=[remote]), card_url=PUBLIC_CARD_URL)
        assert "server-card-secret" in _errors(log)

    def test_templated_secret_value_is_fine(self) -> None:
        log = DiagnosticLog()
        hdr = {"name": "Authorization", "isSecret": True, "value": "Bearer {token}",
               "variables": {"token": {"isSecret": True}}}
        remote = {"type": "streamable-http", "url": "https://mcp.example.com/mcp", "headers": [hdr]}
        cards.check_card(log, _card(remotes=[remote]), card_url=PUBLIC_CARD_URL)
        assert not log.items

    @pytest.mark.parametrize("url", ["https://10.1.2.3/mcp", "https://mcp.internal/mcp", "https://intranet/mcp"])
    def test_private_endpoints(self, url: str) -> None:
        log = DiagnosticLog()
        cards.check_card(log, _card(remotes=[{"type": "streamable-http", "url": url}]), card_url=PUBLIC_CARD_URL)
        assert "server-card-private-endpoint" in _codes(log)

    def test_local_card_may_name_local_endpoints(self) -> None:
        log = DiagnosticLog()
        card = _card(remotes=[{"type": "streamable-http", "url": "http://127.0.0.1:8000/mcp"}])
        cards.check_card(log, card, card_url="http://127.0.0.1:8000/mcp/server-card")
        assert not log.items

    def test_undeclared_template_variable(self) -> None:
        log = DiagnosticLog()
        cards.check_card(log, _card(remotes=[{"type": "streamable-http", "url": "https://{tenant}.example.com/mcp"}]),
                         card_url=PUBLIC_CARD_URL)
        assert "server-card-remote" in _codes(log, Level.WARNING)

    def test_extensions_info_on_another_origin_is_noted(self) -> None:
        log = DiagnosticLog()
        remote = {"type": "streamable-http", "url": "https://api.example.net/mcp",
                  "extensionsInfo": {"io.modelcontextprotocol/events": {}}}
        cards.check_card(log, _card(remotes=[remote]), card_url=PUBLIC_CARD_URL)
        assert _codes(log) == {"server-card-cross-origin"}

    def test_unknown_protocol_version_is_noted(self) -> None:
        log = DiagnosticLog()
        remote = {"type": "streamable-http", "url": "https://mcp.example.com/mcp",
                  "supportedProtocolVersions": ["2025-06-18", "2099-01-01"]}
        cards.check_card(log, _card(remotes=[remote]), card_url=PUBLIC_CARD_URL)
        assert _codes(log) == {"server-card-unknown-version"} and "2099-01-01" in log.items[0].message


MALFORMED_URLS = ("https://[mcp.example.com/mcp", "https://mcp.example.com:99999/mcp", "https://mcp.example.com:x/mcp")


class TestMalformedUrls:
    """A URL that does not parse is a finding or is passed over, never a traceback."""

    @pytest.mark.parametrize("url", MALFORMED_URLS)
    def test_reported(self, url: str) -> None:
        log = DiagnosticLog()
        cards.check_card(log, _card(remotes=[{"type": "streamable-http", "url": url}], websiteUrl=url),
                         card_url=PUBLIC_CARD_URL)
        assert {"server-card-remote", "server-card-website-url"} <= _errors(log)
        entry = {"identifier": "urn:air:example.com:weather", "type": cards.CARD_MEDIA_TYPE, "url": url}
        log = DiagnosticLog()
        assert cards.check_catalog(log, {"entries": [entry]}) == []
        assert "ai-catalog-entry" in _errors(log)

    @pytest.mark.parametrize("url", MALFORMED_URLS)
    def test_never_chosen(self, url: str) -> None:
        d = cards.choose_endpoint([_found("com.example/a", ("streamable-http", url))], ORIGIN)
        assert d.url == ORIGIN and "not used" in "\n".join(d.lines)

    def test_document_cut_short_is_an_error(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({"pages": {"/doc": {"body": "{}", "truncate": True}}})
        got = JsonFetcher().get(f"{srv.origin}/doc")
        assert not got.ok and "fetch failed" in got.describe()


class TestRemoteMatching:
    @pytest.mark.parametrize("template, url, matches", [
        ("https://mcp.example.com/mcp", "https://MCP.example.com:443/mcp/", True),
        ("https://mcp.example.com/mcp", "https://mcp.example.com/other", False),
        ("https://{tenant}.example.com/mcp", "https://acme.example.com/mcp", True),
        ("https://{tenant}.example.com/mcp", "https://example.com/mcp", False),
        ("{base}/mcp", "https://anything.example/x/mcp", True),
        ("http://127.0.0.1:8000/mcp", "http://127.0.0.1:8000/mcp", True),
    ])
    def test_matching(self, template: str, url: str, matches: bool) -> None:
        card = {"remotes": [{"type": "streamable-http", "url": template}]}
        assert (cards.matching_remote(card, url) == 0) is matches


def _connected(srv: Any) -> McpSession:
    t = HttpTransport(srv.url, timeout=10)
    t.trace = False
    s = McpSession(t)
    connect(s, ConnectOptions(era="handshake"))
    return s


class TestReport:
    def test_good_card_compared_with_live_server(self, fake_http, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: ANN001
        srv = fake_http({"tools": SAMPLE_TOOLS})
        live = _connected(srv)
        card = _card(name="other-name", remotes=[{
            "type": "sse", "url": srv.url, "supportedProtocolVersions": ["2025-06-18"],
            "headers": [{"name": "X-Tenant", "isRequired": True, "description": "Your tenant"}],
        }])
        srv.scenario["documents"] = {"/mcp/server-card": card}
        srv.scenario["document_headers"] = {"/mcp/server-card": GOOD_HEADERS}
        r = Repl(live)
        r.handle_line("/server-card")
        out = capsys.readouterr().out
        codes = {f.code for f in live.findings}
        assert "server-card-versions" in codes and "server-card-remote-type" in codes
        mismatch = [f.message for f in live.findings if f.code == "server-card-mismatch"]
        assert any("reverse-DNS" in m for m in mismatch)
        assert not codes & {"server-card-cors", "server-card-caching", "server-card-content-type"}
        assert "304 Not Modified" in out and "← this endpoint" in out and "X-Tenant (required): Your tenant" in out
        assert r.server_card is not None and r.server_card.card == card
        accepts = [h.get("Accept", "") for (m, p, h, _) in srv.requests if m == "GET" and p == "/mcp/server-card"]
        assert accepts and all(a.startswith(cards.CARD_MEDIA_TYPE) for a in accepts)
        live.transport.close()

    def test_bare_hosting_is_reported(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({"tools": SAMPLE_TOOLS, "documents": {"/mcp/server-card": _card()}})
        log = DiagnosticLog()
        cards.report(log, JsonFetcher(), srv.url)
        assert "server-card-cors" in _errors(log)
        assert {"server-card-caching", "server-card-content-type"} <= _codes(log, Level.WARNING)

    def test_card_without_this_remote(self, fake_http) -> None:  # noqa: ANN001
        card = _card(remotes=[{"type": "streamable-http", "url": "https://elsewhere.example.com/mcp"}])
        srv = fake_http({"documents": {"/mcp/server-card": card}})
        log = DiagnosticLog()
        cards.report(log, JsonFetcher(), srv.url)
        assert "server-card-remote-missing" in _codes(log)

    def test_catalog_entries(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({})
        mine = _card(name="com.example/mine", remotes=[{"type": "streamable-http", "url": srv.url}])
        catalog = {"specVersion": "1.0", "entries": [
            {"identifier": "urn:air:example.com:mcp:inline", "type": cards.CARD_MEDIA_TYPE,
             "data": _card(name="bad name")},
            {"identifier": "urn:air:example.com:mcp:mine", "type": cards.CARD_MEDIA_TYPE,
             "url": f"{srv.origin}/cards/mine"},
            {"identifier": "urn:air:example.net:mcp:far", "type": cards.CARD_MEDIA_TYPE,
             "url": "https://far.example.net/server-card"},
            {"identifier": "both", "type": cards.CARD_MEDIA_TYPE, "url": f"{srv.origin}/x", "data": {}},
            {"identifier": "urn:air:example.com:agent:a2a", "type": "application/a2a-agent-card+json", "url": "x"},
        ]}
        srv.scenario["documents"] = {"/.well-known/ai-catalog.json": catalog, "/cards/mine": mine}
        log = DiagnosticLog()
        rep = cards.report(log, JsonFetcher(), srv.url)
        text = "\n".join(rep.lines)
        assert "server-card-name" in _errors(log)  # the inline card was checked
        assert "ai-catalog-entry" in _errors(log)  # url and data both given
        assert "ai-catalog-content-type" in _codes(log)
        assert "another origin; not fetched" in text
        assert not any(p == "/x" for (_, p, _, _) in srv.requests)
        assert rep.card == mine and rep.card_url == f"{srv.origin}/cards/mine"
        assert "← this endpoint" in text

    def test_server_text_is_sanitized(self, fake_http) -> None:  # noqa: ANN001
        card = _card(remotes=[{"type": "streamable-http", "url": "https://mcp.example.com/mcp",
                               "headers": [{"name": "X-\x1b[31mRed", "description": "\x1b]0;title\x07"}]}])
        srv = fake_http({"documents": {"/mcp/server-card": card}})
        rep = cards.report(DiagnosticLog(), JsonFetcher(), srv.url)
        assert not any("\x1b" in line for line in rep.lines)


def _cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-m", "mcp_test_driver", *args], capture_output=True, text=True,
                          timeout=60)


class TestNoLogin:
    def test_card_read_without_credentials(self, fake_http) -> None:  # noqa: ANN001
        card = _card(remotes=[{"type": "streamable-http", "url": "https://mcp.example.com/mcp"}])
        srv = fake_http({"require_bearer": "secret", "documents": {"/mcp/server-card": card},
                         "document_headers": {"/mcp/server-card": GOOD_HEADERS}})
        r = _cli("--server-card", "--json", srv.url)
        doc = json.loads(r.stdout)
        assert r.returncode == 0, r.stderr
        assert doc["card"]["name"] == "com.example/weather" and doc["result"] == "pass"
        assert "server-card-remote-missing" in {f["code"] for f in doc["findings"]}
        assert not any(m == "POST" for (m, _, _, _) in srv.requests)  # never connected

    def test_errors_and_not_found_statuses(self, fake_http) -> None:  # noqa: ANN001
        bad = fake_http({"documents": {"/mcp/server-card": {"name": "x"}}})
        assert _cli("--server-card", bad.url).returncode == 1
        none = fake_http({})
        r = _cli("--server-card", none.url)
        assert r.returncode == 2 and "HTTP 404" in r.stdout

    def test_needs_a_url(self) -> None:
        r = _cli("--server-card", "python3", "server.py")
        assert r.returncode == 2 and "http(s) MCP endpoint URL" in r.stderr

    def test_auth_failure_suggests_it(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({"require_bearer": "secret", "tools": SAMPLE_TOOLS})
        r = _cli("--check", srv.url)
        assert "--server-card" in r.stderr


ORIGIN = "https://mcp.example.com"


def _found(name: str, *remotes: tuple[str, str]) -> cards.FoundCard:
    return cards.FoundCard(name, f"{ORIGIN}/server-card",
                           _card(name=name, remotes=[{"type": t, "url": u} for t, u in remotes]))


class TestChooseEndpoint:
    @pytest.mark.parametrize("url,wanted", [
        ("https://h.example", True), ("https://h.example/", True), ("http://127.0.0.1:8080", True),
        ("https://h.example/mcp", False), ("https://h.example/?x=1", False), ("python3", False),
    ])
    def test_wants_discovery(self, url: str, wanted: bool) -> None:
        assert cards.wants_discovery(url) is wanted

    def test_nothing_found_keeps_url(self) -> None:
        d = cards.choose_endpoint([], ORIGIN)
        assert d.url == ORIGIN and not d.found and not d.ambiguous

    def test_listed_bare_host_wins(self) -> None:
        # The typed URL is a remote, so a longer one never replaces it.
        fc = _found("com.example/a", ("streamable-http", f"{ORIGIN}/mcp"), ("streamable-http", f"{ORIGIN}/"))
        other = _found("com.example/b", ("streamable-http", f"{ORIGIN}/b/mcp"))
        d = cards.choose_endpoint([other, fc], ORIGIN)
        assert d.url == ORIGIN and not d.ambiguous

    def test_one_card_first_remote(self) -> None:
        fc = _found("com.example/a", ("sse", f"{ORIGIN}/sse"), ("streamable-http", f"{ORIGIN}/mcp"),
                    ("streamable-http", f"{ORIGIN}/v2/mcp"))
        d = cards.choose_endpoint([fc], ORIGIN)
        assert d.url == f"{ORIGIN}/mcp" and "com.example/a" in "\n".join(d.lines)

    def test_sse_transport_picks_sse_remote(self) -> None:
        fc = _found("com.example/a", ("streamable-http", f"{ORIGIN}/mcp"), ("sse", f"{ORIGIN}/sse"))
        assert cards.choose_endpoint([fc], ORIGIN, transport="sse").url == f"{ORIGIN}/sse"

    @pytest.mark.parametrize("remote", [
        "http://mcp.example.com/mcp",  # scheme downgrade
        "https://mcp.example.com:8443/mcp",  # another port
        "https://other.example.com/mcp",  # another host
        "https://{tenant}.mcp.example.com/mcp",  # needs variables
        "{base}/mcp",
    ])
    def test_never_leaves_the_origin(self, remote: str) -> None:
        d = cards.choose_endpoint([_found("com.example/a", ("streamable-http", remote))], ORIGIN)
        assert d.url == ORIGIN and d.found and "not used" in "\n".join(d.lines)

    def test_default_port_is_the_same_origin(self) -> None:
        d = cards.choose_endpoint([_found("com.example/a", ("streamable-http", f"{ORIGIN}:443/mcp"))], ORIGIN)
        assert d.url == f"{ORIGIN}:443/mcp"

    def test_two_servers_are_not_guessed(self) -> None:
        a = _found("com.example/a", ("streamable-http", f"{ORIGIN}/mcp"))
        b = _found("com.example/admin", ("streamable-http", f"{ORIGIN}/mcp-admin"))
        d = cards.choose_endpoint([a, b], ORIGIN)
        assert d.ambiguous and d.url == ORIGIN
        assert d.candidates == [(f"{ORIGIN}/mcp", "com.example/a"), (f"{ORIGIN}/mcp-admin", "com.example/admin")]

    def test_same_endpoint_in_two_cards_is_one(self) -> None:
        a = _found("com.example/a", ("streamable-http", f"{ORIGIN}/mcp"))
        b = _found("com.example/a", ("streamable-http", f"{ORIGIN}/mcp/"))
        d = cards.choose_endpoint([a, b], ORIGIN)
        assert not d.ambiguous and d.url == f"{ORIGIN}/mcp"


class TestDiscoverCli:
    def _posts(self, srv: Any) -> set[str]:
        return {p for (m, p, _, _) in srv.requests if m == "POST"}

    def test_catalog_card_names_the_endpoint(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({"tools": SAMPLE_TOOLS, "mcp_paths": ["/mcp"]})
        mine = _card(remotes=[{"type": "streamable-http", "url": srv.url}])
        srv.scenario["documents"] = {"/.well-known/ai-catalog.json": {"specVersion": "1.0", "entries": [
            {"identifier": "urn:air:example.com:mcp:weather", "type": cards.CARD_MEDIA_TYPE,
             "url": f"{srv.origin}/cards/weather"}]}, "/cards/weather": mine}
        r = _cli("--quiet", "--no-trace", "-c", "/list", "-c", "/features", srv.origin)
        assert r.returncode == 0, r.stderr
        assert f"using {srv.url}" in r.stderr and "--no-discover" in r.stderr
        assert self._posts(srv) == {"/mcp"}
        # What discovery read is kept: /features knows the card without fetching it again.
        assert self._card_status(r.stdout) == "yes"
        assert [p for (m, p, _, _) in srv.requests if m == "GET" and p == "/cards/weather"] == ["/cards/weather"]

    def test_nothing_found_is_remembered(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({"tools": SAMPLE_TOOLS})
        r = _cli("--quiet", "--no-trace", "-c", "/features", srv.origin)
        assert r.returncode == 0, r.stderr
        assert self._card_status(r.stdout) == "no"

    @staticmethod
    def _card_status(out: str) -> str:
        row = next(line for line in out.splitlines() if line.strip().startswith("server card"))
        return row.split()[2]

    def test_card_at_root_lists_root(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({"tools": SAMPLE_TOOLS})
        srv.scenario["documents"] = {"/server-card": _card(remotes=[
            {"type": "streamable-http", "url": srv.origin + "/"}, {"type": "streamable-http", "url": srv.url}])}
        r = _cli("--quiet", "--no-trace", "-c", "/list", srv.origin)
        assert r.returncode == 0, r.stderr
        assert "connecting to it as given" in r.stderr and self._posts(srv) == {"/"}

    def test_no_discover(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({"tools": SAMPLE_TOOLS, "documents": {"/server-card": _card()}})
        r = _cli("--quiet", "--no-trace", "--no-discover", "-c", "/list", srv.origin)
        assert r.returncode == 0, r.stderr
        assert not any(m == "GET" and "card" in p for (m, p, _, _) in srv.requests)

    def test_ambiguous_stops(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({})
        srv.scenario["documents"] = {"/.well-known/ai-catalog.json": {"specVersion": "1.0", "entries": [
            {"identifier": f"urn:air:example.com:mcp:{n}", "type": cards.CARD_MEDIA_TYPE,
             "data": _card(name=f"com.example/{n}", remotes=[{"type": "streamable-http",
                                                               "url": f"{srv.origin}/{n}/mcp"}])}
            for n in ("one", "two")]}}
        r = _cli("--no-trace", "-c", "/list", srv.origin)
        assert r.returncode == 1
        assert "name 2 MCP endpoints" in r.stderr and f"{srv.origin}/two/mcp" in r.stderr
        assert not self._posts(srv)

    def test_nothing_found_hints_mcp(self, fake_http) -> None:  # noqa: ANN001
        srv = fake_http({"mcp_paths": ["/mcp"]})
        r = _cli("--no-trace", "-c", "/list", srv.origin)
        assert r.returncode == 1
        assert "nothing found; connecting as given" in r.stderr
        assert f"try {srv.origin}/mcp" in r.stderr

    def test_oauth_resource_is_the_discovered_url(self, fake_http) -> None:  # noqa: ANN001
        import os

        srv = fake_http({"tools": SAMPLE_TOOLS, "oauth": {"clients": {"m2m": "s3cr3t"}}})
        srv.scenario["documents"] = {"/server-card": _card(remotes=[{"type": "streamable-http", "url": srv.url}])}
        r = subprocess.run(
            [sys.executable, "-m", "mcp_test_driver", "--quiet", "--no-trace", "--auth-flow", "client-credentials",
             "--client-id", "m2m", "--client-secret-env", "M2M_SECRET", "-c", "/list", srv.origin],
            capture_output=True, text=True, timeout=60, env={**os.environ, "M2M_SECRET": "s3cr3t"})
        assert r.returncode == 0, r.stderr
        tokens = [d for k, d in srv.auth.log if k == "token"]
        assert tokens and all(t["resource"] == srv.url for t in tokens)

    def test_discovery_and_session_share_dns_pins(self, fake_http) -> None:  # noqa: ANN001
        from mcp_test_driver import cli

        # "localhost" is pinned (an IP literal would not be), so this shows one resolution per session.
        srv = fake_http({"tools": SAMPLE_TOOLS, "host": "localhost"})
        srv.scenario["documents"] = {"/server-card": _card(remotes=[{"type": "streamable-http", "url": srv.url}])}
        args = cli.build_parser().parse_args([srv.origin])
        assert cli.discover_path(args) and args.target == [srv.url]
        pinned = args.net.pins.pinned("localhost")
        assert pinned is not None
        transport = cli.make_transport(args)
        try:
            assert transport.net is args.net and args.net.pins.pinned("localhost") == pinned
        finally:
            transport.close()
