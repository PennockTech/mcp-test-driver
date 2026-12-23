# Copyright 2026 Phil Pennock — see LICENSE file.

"""Ctrl-Z and `fg` at a prompt, under a real shell on a pseudo-terminal."""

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
from typing import Any

import pytest

from tests.conftest import SAMPLE_TOOLS

BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash for job control")


class Terminal:
    """bash on a pseudo-terminal, driven by what it prints."""

    def __init__(self) -> None:
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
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
def driver(fake_stdio: Callable[[dict[str, Any]], list[str]]) -> Iterator[Terminal]:
    """The driver at its prompt, started by a shell whose own terminal mode has ICRNL off:
    after `fg` that mode turns Enter into a literal ^M unless readline's mode is put back."""
    target = fake_stdio({"versions": ["2025-11-25"], "tools": SAMPLE_TOOLS})
    term = Terminal()
    try:
        term.expect("SHELL> ")
        term.send("stty -icrnl\r")
        term.expect("SHELL> ")
        command = [sys.executable, "-m", "mcp_test_driver", "--no-trace", "-q", *target]
        term.send(shlex.join(["sh", "-c", r'echo J\OB=$$; exec "$@"', "sh", *command]) + "\r")
        term.expect("JOB=")  # the backslash keeps the shell's echo of the line from matching
        term.job = int(term.expect("\r\n"))
        term.expect("mcp> ")
        yield term
    finally:
        term.close()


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
