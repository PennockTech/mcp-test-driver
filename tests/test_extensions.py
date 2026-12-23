# Copyright 2026 Phil Pennock — see LICENSE file.

"""Tests for tasks (both generations), MCP Apps, skills and declared extensions."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from mcp_test_driver.negotiate import ConnectOptions, connect
from mcp_test_driver.protocol import McpSession
from mcp_test_driver.repl import Repl
from mcp_test_driver.tasks import TASKS_EXTENSION, task_in
from mcp_test_driver.transport import StdioTransport
from tests.conftest import SAMPLE_TOOLS, read_log

ELICIT = {"ok": {"method": "elicitation/create", "params": {
    "message": "Proceed?", "requestedSchema": {"type": "object", "properties": {"go": {"type": "boolean"}},
                                               "required": ["go"]}}}}

Factory = Callable[..., Repl]


@pytest.fixture
def make(fake_stdio, log_path: Path) -> Iterator[Factory]:  # noqa: ANN001
    made: list[Repl] = []

    def build(scenario: dict[str, Any], era: str = "auto") -> Repl:
        t = StdioTransport(fake_stdio({"log_path": str(log_path), "tools": SAMPLE_TOOLS, **scenario}), timeout=10)
        t.trace = False
        s = McpSession(t)
        connect(s, ConnectOptions(era=era))  # type: ignore[arg-type]
        r = Repl(s)
        made.append(r)
        return r

    yield build
    for r in made:
        r.session.transport.close()


def _methods(log_path: Path) -> list[str]:
    return [m.get("method") for m in read_log(log_path) if isinstance(m, dict) and m.get("method")]


class TestCoreTasks:
    SCEN = {"versions": ["2025-11-25"], "capabilities": {"tools": {}, "tasks": {"list": {}, "requests": {"tools": {"call": {}}}}},
            "tool_scripts": {"echo": [{"task": {"polls": 2, "result": {"content": [{"type": "text", "text": "finished"}]}}}]}}

    def test_task_followed_to_result(self, make: Factory, log_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        r = make(self.SCEN)
        r.handle_line("/task echo text=hi")
        assert "finished" in capsys.readouterr().out
        sent = [m for m in read_log(log_path) if isinstance(m, dict) and m.get("method") == "tools/call"]
        assert sent[0]["params"]["task"] == {}
        assert _methods(log_path).count("tasks/get") >= 2 and "tasks/result" in _methods(log_path)

    def test_list_get_cancel(self, make: Factory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make(self.SCEN)
        r.follow_tasks = False
        r.handle_line("/task echo")
        r.handle_line("/tasks list")
        out = capsys.readouterr().out
        assert "task-1" in out
        r.handle_line("/tasks cancel task-1")
        assert "cancelled" in capsys.readouterr().out
        r.handle_line("/tasks cancel task-1")
        assert "already finished" in capsys.readouterr().out


class TestExtensionTasks:
    SCEN = {"mode": "stateless", "versions": ["2026-07-28"],
            "tool_scripts": {"echo": [{"task": {"polls": 1, "input": ELICIT}}]}}

    def test_task_with_input_required(self, make: Factory, log_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        r = make(self.SCEN)
        r.session.enable_auto_elicitation()
        r.handle_line("/task echo")
        assert TASKS_EXTENSION in r.session.extensions
        calls = [m for m in read_log(log_path) if isinstance(m, dict) and m.get("method") == "tools/call"]
        meta = calls[0]["params"]["_meta"]["io.modelcontextprotocol/clientCapabilities"]
        assert TASKS_EXTENSION in meta["extensions"]
        update = [m for m in read_log(log_path) if isinstance(m, dict) and m.get("method") == "tasks/update"][0]
        assert update["params"]["inputResponses"] == {"ok": {"action": "accept", "content": {"go": True}}}
        assert '"go": true' in capsys.readouterr().out

    def test_unsolicited_task_handle_followed(self, make: Factory, capsys: pytest.CaptureFixture[str]) -> None:
        scen = {**self.SCEN, "tool_scripts": {"echo": [{"task": {"polls": 1}}]}}
        r = make(scen)
        r.handle_line("echo text=x")
        assert "done" in capsys.readouterr().out

    def test_failed_task_is_a_failure(self, make: Factory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make({**self.SCEN, "tool_scripts": {"echo": [{"task": {"error": {"code": -32603, "message": "disk full"}}}]}})
        r.handle_line("/task echo")
        out = capsys.readouterr()
        assert "disk full" in out.out + out.err and r.failures == 1

    def test_input_we_cannot_give_leaves_the_task_running(self, make: Factory, log_path: Path,
                                                          capsys: pytest.CaptureFixture[str]) -> None:
        r = make(self.SCEN)  # elicitation not enabled
        r.handle_line("/task echo")
        assert "still running" in capsys.readouterr().err
        r.session.enable_auto_elicitation()
        r.handle_line("/tasks wait task-1")
        assert '"go": true' in capsys.readouterr().out
        assert _methods(log_path).count("tasks/update") == 1

    def test_task_in(self) -> None:
        assert task_in({"resultType": "task", "taskId": "t", "status": "working"}).generation == "extension"  # type: ignore[union-attr]
        assert task_in({"task": {"taskId": "t", "status": "working"}}).generation == "core"  # type: ignore[union-attr]
        assert task_in({"content": []}) is None


class TestApps:
    UI = "ui://demo/view"
    SCEN = {"tools": [{"name": "chart", "inputSchema": {"type": "object"}, "_meta": {"ui": {"resourceUri": UI}}}],
            "resource_contents": {UI: [{"uri": UI, "mimeType": "text/html;profile=mcp-app", "text": "<html>hi</html>"}],
                                  "ui://demo/bad": [{"uri": "ui://demo/bad", "mimeType": "text/plain", "text": "x"}]}}

    def test_list_and_save(self, make: Factory, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        r = make(self.SCEN)
        r.handle_line("/app")
        assert "chart" in capsys.readouterr().out
        out = tmp_path / "chart.html"
        r.handle_line(f"/app save chart {out}")
        assert out.read_text() == "<html>hi</html>"
        out.write_text("mine")
        r.handle_line(f"/app save chart {out}")
        assert "already exists" in capsys.readouterr().out and out.read_text() == "mine"
        target = tmp_path / "target.html"
        target.write_text("keep")
        out.unlink()
        out.symlink_to(target)
        r.handle_line(f"/app save -f chart {out}")
        assert not out.is_symlink() and out.read_text() == "<html>hi</html>"
        assert target.read_text() == "keep"
        r.handle_line(f"/app save ui://demo/bad {tmp_path / 'b.html'}")
        assert any(f.code == "app-mime" for f in r.session.findings)

    def test_save_trace_is_truncated(self, make: Factory, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        body = "<html>" + "é" * 5000 + "</html>"
        r = make({**self.SCEN, "resource_contents": {self.UI: [
            {"uri": self.UI, "mimeType": "text/html;profile=mcp-app", "text": body}]}})
        r.session.transport.trace = True
        capsys.readouterr()
        out = tmp_path / "big.html"
        r.handle_line(f"/app save chart {out}")
        err = capsys.readouterr().err
        assert out.read_text() == body
        traced = next(line for line in err.splitlines() if "<<<" in line and '"id"' in line and "more octets" in line)
        assert len(traced[traced.index("<<< ") + 4:traced.index("…[")]) == 200
        r.handle_line(f"/read {self.UI}")
        traced = next(line for line in capsys.readouterr().err.splitlines() if "<<<" in line and "more octets" in line)
        assert len(traced[traced.index("<<< ") + 4:traced.index("…[")]) == 1024  # outside a save


class TestSkills:
    def _scenario(self, text: str, listed: str) -> dict[str, Any]:
        uri = "skill://git-workflow/SKILL.md"
        digest = "sha256:" + hashlib.sha256(listed.encode()).hexdigest()
        return {"skills": [{"uri": uri, "frontmatter": {"name": "git-workflow", "description": "Git rules"},
                            "resources": [{"uri": uri, "digest": digest, "size": len(listed)}]}],
                "resource_contents": {uri: [{"uri": uri, "mimeType": "text/markdown", "text": text}]}}

    def test_list_get_read_verified(self, make: Factory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make(self._scenario("# skill", "# skill"))
        r.handle_line("/skills")
        assert "git-workflow" in capsys.readouterr().out
        r.handle_line("/skills get skill://git-workflow/SKILL.md")
        r.handle_line("/skills read skill://git-workflow/SKILL.md")
        assert "size and digest verified" in capsys.readouterr().out

    def test_digest_mismatch(self, make: Factory) -> None:
        r = make(self._scenario("# tampered", "# skill"))
        r.handle_line("/skills")
        r.handle_line("/skills read skill://git-workflow/SKILL.md")
        assert any(f.code == "skill-digest-mismatch" for f in r.session.findings)

    @staticmethod
    def _tree() -> dict[str, Any]:
        """A two-level skill with a binary file, a tampered file and two unsafe entries."""
        root = "skill://acme/git-workflow"
        files = {"SKILL.md": b"# skill", "scripts/check.sh": b"#!/bin/sh\nexit 0\n", "img/logo.bin": b"\x00\x01"}
        resources = [{"uri": f"{root}/{p}", "digest": "sha256:" + hashlib.sha256(b).hexdigest(), "size": len(b)}
                     for p, b in files.items()]
        resources += [{"uri": f"{root}/notes.md", "digest": "sha256:" + hashlib.sha256(b"listed").hexdigest(),
                       "size": 6},
                      {"uri": f"{root}/../escape.md", "digest": "sha256:00", "size": 1},
                      {"uri": "skill://other/x.md", "digest": "sha256:00", "size": 1}]
        contents: dict[str, Any] = {
            f"{root}/{p}": [{"uri": f"{root}/{p}", "text": b.decode()} if p.endswith((".md", ".sh"))
                            else {"uri": f"{root}/{p}", "blob": base64.b64encode(b).decode()}]
            for p, b in files.items()}
        contents[f"{root}/notes.md"] = [{"uri": f"{root}/notes.md", "text": "tampered"}]
        return {"skills": [{"uri": f"{root}/SKILL.md", "frontmatter": {"name": "git-workflow"},
                            "resources": resources}],
                "resource_contents": contents}

    def test_list_shows_files_and_completes(self, make: Factory, capsys: pytest.CaptureFixture[str]) -> None:
        r = make(self._tree())
        r.handle_line("/skills")
        out = capsys.readouterr().out
        assert "scripts/check.sh  17 octets" in out and "skill://other/x.md" in out
        assert {"git-workflow", "acme/git-workflow", "acme/git-workflow/scripts/check.sh"} <= set(
            r.cache.completion.skill_targets)
        r.cache.rebuild_completion()
        assert "git-workflow" in r.cache.completion.skill_targets  # kept across list refreshes

    def test_save_whole_skill(self, make: Factory, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        r = make(self._tree())  # no /skills first: save lists them itself
        out = tmp_path / "skill"
        r.handle_line(f"/skills save git-workflow {out}")
        assert (out / "SKILL.md").read_text() == "# skill"
        assert (out / "scripts" / "check.sh").read_text() == "#!/bin/sh\nexit 0\n"
        assert (out / "img" / "logo.bin").read_bytes() == b"\x00\x01"
        assert (out / "notes.md").read_text() == "tampered"  # saved, and flagged
        assert not (tmp_path / "escape.md").exists() and not (out / "x.md").exists()
        codes = {f.code for f in r.session.findings}
        assert {"skill-digest-mismatch", "skill-size-mismatch", "skill-file-outside"} <= codes
        assert "Wrote 4 of 6 files" in capsys.readouterr().out
        r.handle_line(f"/skills save acme/git-workflow {out}")
        assert "already exists" in capsys.readouterr().out
        (out / "scripts" / "check.sh").unlink()
        (out / "scripts").rmdir()
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (out / "scripts").symlink_to(elsewhere)
        r.handle_line(f"/skills save -f git-workflow {out}")
        assert "Cannot make" in capsys.readouterr().out
        assert list(elsewhere.iterdir()) == []  # never written through the symlink

    def test_save_one_file(self, make: Factory, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        r = make(self._tree())
        out = tmp_path / "check"
        r.handle_line(f"/skills save git-workflow/scripts/check.sh {out}")
        assert out.read_text() == "#!/bin/sh\nexit 0\n"
        r.handle_line(f"/skills save git-workflow/scripts/check.sh {out}")
        assert "already exists" in capsys.readouterr().out
        r.handle_line(f"/skills save -f skill://acme/git-workflow/img/logo.bin {out}")
        assert out.read_bytes() == b"\x00\x01"
        r.handle_line(f"/skills save nosuch {out}")
        assert "No listed skill" in capsys.readouterr().out
        r.handle_line("/skills save git-workflow")
        assert "Usage" in capsys.readouterr().out


def test_extension_command_and_report(make: Factory, capsys: pytest.CaptureFixture[str]) -> None:
    r = make({"capabilities": {"tools": {}, "extensions": {"io.modelcontextprotocol/ui": {"v": 1}}}}, era="handshake")
    r.handle_line("/extension add com.example/thing {x: 1}")
    assert r.session.client_capabilities()["extensions"] == {"com.example/thing": {"x": 1}}
    out = capsys.readouterr().out
    assert "io.modelcontextprotocol/ui" in out
    r.handle_line("/extension remove com.example/thing")
    assert "extensions" not in r.session.client_capabilities()
    from mcp_test_driver.report import print_report

    print_report(r.session, r.cache)
    assert "Server extensions" in capsys.readouterr().out


def test_cli_extension_flag(fake_stdio) -> None:  # noqa: ANN001
    import subprocess
    import sys

    log = Path(fake_stdio({})[-1]).with_name("ext.jsonl")
    cmd = fake_stdio({"tools": SAMPLE_TOOLS, "log_path": str(log)})
    r = subprocess.run([sys.executable, "-m", "mcp_test_driver", "-q", "--no-trace", "--era", "handshake",
                        "--extension", 'com.example/x={"a": 1}', *cmd], input="", capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    init = json.loads(log.read_text().splitlines()[0])
    assert init["params"]["capabilities"]["extensions"] == {"com.example/x": {"a": 1}}
