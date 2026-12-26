# Copyright 2026 Phil Pennock — see LICENSE file.

"""Prompts and single keys, with Ctrl-Z and `fg`, under a real shell on a pseudo-terminal."""

from __future__ import annotations

import os
import pty
import select
import shlex
import shutil
import signal
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import SAMPLE_TOOLS, read_log
from tests.test_events import scenario
from tests.test_subscriptions import STATELESS

BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash for job control")


class Terminal:
    """bash on a pseudo-terminal, driven by what it prints."""

    def __init__(self) -> None:
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            signal.signal(signal.SIGINT, signal.SIG_DFL)  # ignored if the tests run in the background
            os.environ.update(TERM="xterm", PS1="SHELL> ", NO_COLOR="1", BASH_SILENCE_DEPRECATION_WARNING="1")
            os.execv(str(BASH), ["bash", "--norc", "--noprofile", "-i"])
        self.seen = ""
        self.job = 0

    def send(self, text: str) -> None:
        os.write(self.fd, text.encode())

    def expect(self, text: str, timeout: float = 15) -> str:
        """Read until text appears; return what came before it."""
        deadline = time.monotonic() + timeout
        while text not in self.seen:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self.fd], [], [], left)[0]:
                pytest.fail(f"never saw {text!r}; pending output: {self.seen!r}")
            self.seen += os.read(self.fd, 65536).decode(errors="replace")
        before, _, self.seen = self.seen.partition(text)
        return before

    def settle(self) -> None:
        """Let readline go from drawing to waiting for keys: Python acts on a signal only then."""
        time.sleep(0.3)

    def stop(self) -> None:
        self.settle()
        self.send("\x1a")
        self.expect("SHELL> ")

    def close(self) -> None:
        os.close(self.fd)  # hangs up on the shell and its jobs
        deadline = time.monotonic() + 5
        while os.waitpid(self.pid, os.WNOHANG) == (0, 0):
            if time.monotonic() > deadline:
                os.kill(self.pid, signal.SIGKILL)
                os.waitpid(self.pid, 0)
                break
            time.sleep(0.02)


@pytest.fixture
def shell() -> Iterator[Terminal]:
    """A shell whose own terminal mode has ICRNL off: after `fg` that mode turns Enter into a
    literal ^M unless readline's mode is put back."""
    term = Terminal()
    try:
        term.expect("SHELL> ")
        term.send("stty -icrnl\r")
        term.expect("SHELL> ")
        yield term
    finally:
        term.close()


def _start(term: Terminal, target: list[str]) -> None:
    command = [sys.executable, "-m", "mcp_test_driver", "--no-trace", "-q", *target]
    term.send(shlex.join(["sh", "-c", r'echo J\OB=$$; exec "$@"', "sh", *command]) + "\r")
    term.expect("JOB=")  # the backslash keeps the shell's echo of the line from matching
    term.job = int(term.expect("\r\n"))
    term.expect("mcp> ")


@pytest.fixture
def driver(shell: Terminal, fake_stdio: Callable[[dict[str, Any]], list[str]]) -> Terminal:
    """The driver at its prompt."""
    _start(shell, fake_stdio({"versions": ["2025-11-25"], "tools": SAMPLE_TOOLS}))
    return shell


def test_typed_text_and_keys_survive_ctrl_z(driver: Terminal) -> None:
    for _ in range(2):
        driver.send("nosuchtol")
        driver.expect("nosuchtol")
        driver.stop()
        driver.send("fg\r")
        # One line, once per resume, directly above the prompt.
        shown = driver.expect("mcp> nosuchtol")
        assert shown.count("Resuming MCP session to fake-server (stdio: ") == 1
        assert "protocol 2025-11-25, connected " in shown.rstrip().splitlines()[-1]
        # Left, then insert: line editing works, so this is readline and not line mode.
        driver.send("\x1b[Do\r")
        driver.expect("Unknown tool 'nosuchtool'")
        driver.expect("mcp> ")


def test_enter_works_after_sigstop(driver: Terminal) -> None:
    """SIGSTOP cannot be caught, so only the resume can put the terminal right."""
    driver.settle()
    os.killpg(driver.job, signal.SIGSTOP)
    driver.expect("SHELL> ")
    driver.send("fg\r")
    driver.expect("mcp> ")
    driver.send("nosuchtool\r")
    driver.expect("Unknown tool 'nosuchtool'")


def test_bg_then_fg_keeps_text_and_terminal(driver: Terminal) -> None:
    driver.send("nosuchtool")
    driver.expect("nosuchtool")
    driver.stop()
    driver.send("bg\r")
    driver.expect("SHELL> ")
    driver.settle()  # until it has stopped again, as a background job wanting the terminal
    driver.send("fg\r")
    assert driver.expect("mcp> nosuchtool").count("Resuming MCP session") == 1
    driver.send("\r")
    driver.expect("Unknown tool 'nosuchtool'")
    driver.expect("mcp> ")
    # The terminal goes back to the mode it had before the driver, not to bash's editing mode.
    driver.send("\x04")
    driver.expect("SHELL> ")
    driver.send("stty -a\r")
    modes = driver.expect("SHELL> ").split()
    assert "icanon" in modes and "echo" in modes


# ── single keys ────────────────────────────────────────────────────────

SHOW_KEYS = """
import readline
import time
from mcp_test_driver.lineinput import keys, read_line
with keys() as k:
    print("READY", flush=True)
    seen = ""
    while "q" not in seen:
        if seen := k.pressed():
            print(ascii(seen), flush=True)
        if "a" in seen:
            try:
                print("ANSWER", read_line("ask> "), flush=True)
            except KeyboardInterrupt:
                print("INTERRUPTED", flush=True)
        time.sleep(0.02)
print("OVER", flush=True)
"""


@pytest.fixture
def key_reader(shell: Terminal, tmp_path: Path) -> Terminal:
    script = tmp_path / "keys.py"
    script.write_text(SHOW_KEYS)
    shell.send(shlex.join([sys.executable, str(script)]) + "\r")
    shell.expect("READY")
    return shell


def _modes(term: Terminal) -> str:
    """What the shell sees, away from its line editor, which has a mode of its own."""
    term.send("stty -a | cat\r")
    term.expect("speed")
    return term.expect("SHELL> ")


def _is_restored(term: Terminal) -> bool:
    modes = _modes(term)
    return {"icanon", "echo"} <= set(modes.split())


def test_keys_come_at_once_and_escape_sequences_never(key_reader: Terminal) -> None:
    for sent, seen in (("x", "'x'"), ("\x04", "'\\x04'"), ("\x1b[Ay", "'y'"), ("\x1b[1;5Cz", "'z'"), ("\x1bOPw", "'w'")):
        key_reader.send(sent)
        assert key_reader.expect(seen).strip() == ""  # nothing else, and no echo
    # One that arrives in pieces, as over a slow link.
    key_reader.send("\x1b[")
    time.sleep(0.01)
    key_reader.send("Bv")
    assert key_reader.expect("'v'").strip() == ""
    key_reader.send("qrest\r")  # the rest was typed at the reader, not at what follows it
    key_reader.expect("OVER")
    assert "rest" not in key_reader.expect("SHELL> ")
    assert _is_restored(key_reader)


@pytest.mark.parametrize("sig", [signal.SIGTSTP, signal.SIGSTOP])
def test_keys_give_the_terminal_back_while_stopped(key_reader: Terminal, sig: signal.Signals) -> None:
    for _ in range(2):
        key_reader.settle()
        if sig == signal.SIGTSTP:
            key_reader.send("\x1a")
        else:
            os.killpg(os.tcgetpgrp(key_reader.fd), sig)
        key_reader.expect("SHELL> ")
        if sig == signal.SIGTSTP:
            assert _is_restored(key_reader)
        key_reader.send("fg\r")
        key_reader.expect("keys.py\r\n")  # the shell names the job
        key_reader.settle()
        key_reader.send("e")
        assert key_reader.expect("'e'") == ""  # a key again, and no echo
    key_reader.send("q")
    key_reader.expect("OVER")
    key_reader.expect("SHELL> ")
    assert _is_restored(key_reader)


def test_a_prompt_during_keys_is_an_ordinary_one(key_reader: Terminal) -> None:
    key_reader.send("a")
    key_reader.expect("ask> ")
    key_reader.settle()
    key_reader.send("on\x1b[Dw\r")
    key_reader.expect("ANSWER own")
    key_reader.send("a")
    key_reader.expect("ask> ")
    key_reader.send("unfinished")
    key_reader.expect("unfinished")  # so it is surely waiting for keys
    key_reader.settle()
    key_reader.send("\x03")
    key_reader.expect("INTERRUPTED")
    key_reader.send("e")
    key_reader.expect("'e'")


class TestEventWatch:
    """The keys of /event watch, with a stdio server that would die of SIGINT."""

    @pytest.fixture
    def watching(self, shell: Terminal, fake_stdio: Callable[[dict[str, Any]], list[str]]) -> Terminal:
        _start(shell, fake_stdio({**STATELESS, **scenario()}))
        shell.send("/event subscribe beat\r")
        shell.expect("mcp> ")
        self.watch(shell)
        return shell

    @staticmethod
    def watch(term: Terminal, secs: str = "") -> None:
        term.send(f"/event watch {secs}\r")
        term.expect("space pauses, any other key stops")
        term.settle()

    @staticmethod
    def still_subscribed(term: Terminal) -> bool:
        term.expect("mcp> ")
        term.send("/event status\r")
        return "open for" in term.expect("mcp> ")

    @pytest.mark.parametrize("key", ["x", "\r", "\x03", "\x04"])
    def test_a_key_stops_it_and_the_server_lives(self, watching: Terminal, key: str) -> None:
        watching.send("\x1b[A")  # an arrow key does nothing
        watching.settle()
        watching.send(key)
        watching.expect("Stopped watching; the subscriptions stay.")
        assert self.still_subscribed(watching)

    def test_space_pauses_and_goes_on(self, watching: Terminal) -> None:
        watching.send(" ")
        watching.expect("Paused.")
        watching.send(" ")
        watching.expect("Going on, with 0 events that waited.")
        watching.send("\x1a")
        watching.expect("SHELL> ")
        assert _is_restored(watching)
        watching.send("fg\r")
        watching.expect("\n")
        watching.settle()
        watching.send(" ")
        watching.expect("Paused.")
        watching.send("\x03")
        assert self.still_subscribed(watching)

    def test_the_prompt_is_ordinary_after_the_time_is_up(self, watching: Terminal) -> None:
        watching.send("x")
        watching.expect("mcp> ")
        self.watch(watching, "0.5")
        assert self.still_subscribed(watching)
        watching.send("\x04")
        watching.expect("SHELL> ")
        assert _is_restored(watching)

    def test_the_server_dies(self, watching: Terminal) -> None:
        watching.settle()
        children = Path(f"/proc/{watching.job}/task/{watching.job}/children")
        if not children.exists():
            pytest.skip("needs /proc to find the server")
        for pid in children.read_text().split():
            os.kill(int(pid), signal.SIGKILL)
        watching.expect("event 0: over")
        watching.expect("mcp> ")
        watching.send("/event status\r")
        watching.expect("push, over: Server closed its stdout")


# ── Ctrl-C, and servers that use the terminal ──────────────────────────


@pytest.fixture
def slow(shell: Terminal, fake_stdio: Callable[[dict[str, Any]], list[str]], log_path: Path) -> Terminal:
    """The driver on a server that would die of SIGINT, with a tool that takes a while."""
    _start(shell, fake_stdio({
        "versions": ["2025-11-25"], "log_path": str(log_path),
        "tools": [{"name": n, "inputSchema": {"type": "object"}} for n in ("nap", "quick")],
        "tool_scripts": {"nap": [{"sleep": 2}, {"reply": {"content": []}}],
                         "quick": [{"reply": {"content": [{"type": "text", "text": "still here"}]}}]}}))
    return shell


@pytest.mark.parametrize("line", ["nap", "/listen 20"])
def test_ctrl_c_stops_the_command_and_not_the_server(slow: Terminal, line: str, log_path: Path) -> None:
    slow.send(line + "\r")
    slow.expect("\n")
    slow.settle()
    start = time.monotonic()
    slow.send("\x03")
    slow.expect("mcp> ")
    assert time.monotonic() - start < 1.5  # it does not wait for the server to agree
    slow.send("quick\r")
    slow.expect("still here")
    cancelled = [m for m in read_log(log_path) if m.get("method") == "notifications/cancelled"]
    assert len(cancelled) == (line == "nap")


def test_lines_typed_during_a_request_are_kept(slow: Terminal) -> None:
    slow.send("nap\r")
    slow.settle()
    slow.send("quick\n")
    slow.expect("still here")


class TestServerUsesTheTerminal:
    """Like ssh asking for a password, with the echo off."""

    ASK = 'stty -echo </dev/tty; printf "Secret: " >/dev/tty; read x </dev/tty; stty echo </dev/tty; echo "got $x" >&2; '

    @pytest.fixture
    def asking(self, shell: Terminal, fake_stdio: Callable[[dict[str, Any]], list[str]]) -> Terminal:
        server = ["sh", "-c", self.ASK + 'exec "$@"', "sh", *fake_stdio({"versions": ["2025-11-25"]})]
        shell.send(shlex.join([sys.executable, "-m", "mcp_test_driver", "--no-trace", "-q", *server]) + "\r")
        shell.expect("The server wants to use the terminal")
        shell.expect("Secret: ")
        shell.settle()
        return shell

    def test_it_gets_the_answer(self, asking: Terminal) -> None:
        asking.send("hunter2\n")
        assert "hunter2" not in asking.expect("[server stderr] got ")
        asking.expect("hunter2")
        asking.expect("mcp> ")
        asking.send("/ping\r")
        asking.expect("mcp> ")

    def test_ctrl_c_ends_it_and_the_echo_is_back(self, asking: Terminal) -> None:
        asking.send("\x03")
        asking.expect("SHELL> ")
        assert _is_restored(asking)

    def test_ctrl_z(self, asking: Terminal) -> None:
        asking.send("\x1a")
        asking.expect("SHELL> ")
        assert _is_restored(asking)
        asking.send("fg\r")
        asking.expect("The server wants to use the terminal")
        asking.settle()
        asking.send("hunter2\n")
        asking.expect("got hunter2")
        asking.expect("mcp> ")
