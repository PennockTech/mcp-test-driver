# Copyright 2026 Phil Pennock — see LICENSE file.

"""A terminal of its own for a stdio server, and passing its questions to the user.

MCP itself never uses the terminal: it has the server's stdin and stdout.
But what starts the server may ask something there, as ssh does for a
password.  The server gets a pseudo-terminal, in a session of its own, so
it never shares ours: Ctrl-C and Ctrl-Z reach only us, and our prompt and
the server cannot take each other's keys (decision 0030).

What the server writes there is shown, sanitized.  A line that it leaves
unfinished, or a terminal it takes out of its normal mode (echo off for a
password), is a question: converse() passes keys to it until it has its
answer.  Everything here runs on the main thread.
"""

from __future__ import annotations

import codecs
import contextlib
import fcntl
import os
import re
import select
import struct
import subprocess
import sys
import termios
import time
from collections.abc import Callable

from ..color import dim, eprint, yellow
from ..lineinput import Keys, keys, type_ahead
from ..sanitize import sanitize

# The new process must make the terminal its own before it becomes the server, and only code
# that runs in it can.  Not a preexec_fn, which may deadlock when we have threads.
_BECOME_SERVER = """
import fcntl, os, signal, sys, termios
tty, errors = int(sys.argv[1]), int(sys.argv[2])
os.set_inheritable(errors, False)
fcntl.ioctl(tty, termios.TIOCSCTTY, 0)
os.close(tty)
for s in (signal.SIGPIPE, getattr(signal, "SIGXFSZ", None)):  # Python ignores these; a server should not
    if s is not None:
        signal.signal(s, signal.SIG_DFL)
try:
    os.execvp(sys.argv[3], sys.argv[3:])
except OSError as e:
    os.write(errors, b"%d" % e.errno)
    os._exit(127)
"""

_WINDOW_SIZE = struct.calcsize("HHHH")
_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_UNFINISHED_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*|\][^\x07\x1b]{0,200})?\Z")
_ENTER = re.compile(rb"[\r\n\x04]")
_TICK = 0.05
_ECHO_SECS = 1.0  # for the terminal to echo an answer
_ACCEPT_SECS = 1.0  # for a server that has turned the echo off to turn it on again after an answer
_NOTE_SECS = 5.0  # between one explanation and the next


def start_server(command: list[str]) -> tuple[subprocess.Popen[bytes], ServerTerminal | None]:
    """Start a server in its own session, with a terminal if we have one.  Raises OSError."""
    terminal = ServerTerminal.make() if sys.executable else None
    if terminal is None:
        return _start(command), None
    problem, errors = os.pipe()
    try:
        proc = _start(
            [sys.executable, "-I", "-S", "-c", _BECOME_SERVER, str(terminal.server_end), str(errors), *command],
            pass_fds=(terminal.server_end, errors))
        os.close(errors)
        errors = -1
        if number := os.read(problem, 16):  # closed without a word when the server takes over
            proc.communicate()
            raise OSError(int(number), os.strerror(int(number)))
        return proc, terminal
    except BaseException:
        terminal.close()
        raise
    finally:
        os.close(problem)
        if errors >= 0:
            os.close(errors)


def _start(command: list[str], pass_fds: tuple[int, ...] = ()) -> subprocess.Popen[bytes]:
    return subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True, pass_fds=pass_fds)


class ServerTerminal:
    """The terminal that a stdio server sees, and what is being asked there."""

    def __init__(self, tty: int, our_end: int, server_end: int) -> None:
        self._tty = tty  # the user's
        self._our_end = our_end
        self.server_end = server_end  # kept open, to look at its mode
        self._open = True
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._held = ""  # the start of an escape sequence
        self._line = ""  # the last line it wrote, while that is unfinished
        self._answered = False  # in the mode that is now set
        self._dismissed = False  # by Ctrl-C, until there is something new or a request waits
        self._echo_until = 0.0  # what comes before the next newline is the echo of an answer
        self._explained = -_NOTE_SECS

    @classmethod
    def make(cls) -> ServerTerminal | None:
        """None if we have no terminal ourselves: then the server gets none, and can tell."""
        try:
            tty = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY | os.O_CLOEXEC)
        except OSError:
            return None
        try:
            our_end, server_end = os.openpty()
        except OSError:
            os.close(tty)
            return None
        os.set_blocking(our_end, False)
        self = cls(tty, our_end, server_end)
        with contextlib.suppress(termios.error):
            # The user's own keys for erase and the like, but the mode of a terminal at rest.
            iflag, oflag, cflag, lflag, ispeed, ospeed, cc = termios.tcgetattr(tty)
            iflag |= termios.ICRNL
            oflag |= termios.OPOST | termios.ONLCR
            lflag |= termios.ICANON | termios.ECHO | termios.ECHOE | termios.ISIG
            termios.tcsetattr(server_end, termios.TCSANOW, [iflag, oflag, cflag, lflag, ispeed, ospeed, cc])
        self._copy_size()
        return self

    def _copy_size(self) -> None:
        with contextlib.suppress(OSError):
            size = fcntl.ioctl(self._tty, termios.TIOCGWINSZ, b"\0" * _WINDOW_SIZE)
            fcntl.ioctl(self.server_end, termios.TIOCSWINSZ, size)

    def close(self) -> None:
        """Hang up: whatever still reads this terminal gets SIGHUP."""
        if self._open:
            self._open = False
            for fd in (self._our_end, self.server_end, self._tty):
                os.close(fd)

    # ── what the server does ───────────────────────────────────────────

    def _mode(self) -> tuple[bool, bool]:
        """Whether it echoes, and whether it reads whole lines."""
        try:
            lflag = termios.tcgetattr(self.server_end)[3]
        except termios.error:  # macOS: revoked, as the server has gone
            return True, True
        return bool(lflag & termios.ECHO), bool(lflag & termios.ICANON)

    @property
    def asking(self) -> bool:
        """Whether the server seems to wait for keys."""
        if not self._open:
            return False
        if self._mode() == (True, True):
            self._answered = False
        elif not self._answered:
            return True
        return bool(self._line.strip())

    def wants_the_user(self, *, waiting: bool) -> bool:
        """Show what the server wrote; whether to converse().  waiting is for a message, not at the prompt."""
        if waiting:
            self._dismissed = False
        text = self._read()
        *lines, _ = text.split("\n")
        for line in lines:
            if line.strip():
                eprint(dim(f"[server terminal] {line.strip()}"))
        return self.asking and not self._dismissed

    def answered(self) -> None:
        """The server has replied to a request, so an unfinished line was no question, or is one no more."""
        self._line = ""

    def last_words(self) -> None:
        """The server has gone: show what it wrote and did not finish."""
        self.wants_the_user(waiting=False)
        if self._line.strip():
            eprint(dim(f"[server terminal] {self._line.strip()}"))
            self._line = ""

    def _read(self, *, echo: bool = False) -> str:
        """What the server wrote since, sanitized.  With echo, also the terminal's echo of the answer;
        the lines it finished include the start that was in _line."""
        if not self._open:
            return ""
        data = b""
        with contextlib.suppress(OSError):  # EAGAIN: no more; EIO: the server has closed it
            while len(data) < 65536 and (more := os.read(self._our_end, 65536)):
                data += more
        if not data:
            return ""
        text = self._held + self._decoder.decode(data)
        self._held = m[0] if (m := _UNFINISHED_ESCAPE.search(text)) else ""
        text = text.removesuffix(self._held) if self._held else text
        text = "\b".join(sanitize(part) for part in _CSI.sub("", text).split("\b"))
        shown = text
        if time.monotonic() < self._echo_until:
            _, newline, rest = text.partition("\n")
            if not newline:
                return shown if echo else ""
            self._echo_until = 0
            text = rest
        if text.strip():
            self._answered = self._dismissed = False
        whole = self._line + text
        self._line = whole.rpartition("\n")[2][-1000:]
        return shown if echo else whole

    # ── the user's answer ──────────────────────────────────────────────

    def converse(self, over: Callable[[], bool]) -> float:
        """Pass keys to the server until it has its answer, or over(); how many seconds that took.

        Ctrl-C and Ctrl-Z stay ours.  Ctrl-C raises KeyboardInterrupt, and the question stays open."""
        start = time.monotonic()
        try:
            with keys(self._tty) as k:
                if k is None:
                    return 0
                if start - self._explained > _NOTE_SECS:
                    eprint(yellow("The server asks at its terminal, and gets what you type until it has its answer.  "
                                  "Ctrl-C comes back here."))
                self._copy_size()
                type_ahead(k.read_all())  # typed before the question, so meant for us
                self._show(self._line)
                self._pass_keys(k, over)
        except EOFError:
            raise KeyboardInterrupt from None
        except KeyboardInterrupt:
            self._dismissed = True
            raise
        finally:
            self._explained = time.monotonic()
        return self._explained - start

    def _pass_keys(self, k: Keys, over: Callable[[], bool]) -> None:
        last = self._line
        entered = 0.0
        single = False  # keys were sent to a server that takes them one at a time
        try:
            while not over():
                select.select([self._tty, *([self._our_end] if self._line_open() else [])], [], [], _TICK)
                if out := self._read(echo=True):
                    self._show(out)
                    last = out
                    if self._line.strip():
                        entered = 0
                if pressed := k.read_all():
                    single |= not self._mode()[1]
                    entered = self._send(pressed) or entered
                if single and self._mode() == (True, True):
                    single, self._line = False, ""  # it has what it wanted
                if entered and not self._mode()[0] and time.monotonic() > entered + _ACCEPT_SECS:
                    self._answered = True
                if not self.asking and time.monotonic() > self._echo_until:
                    return
        finally:
            if last and not last.endswith("\n"):
                self._show("\r\n")

    def _line_open(self) -> bool:
        """Whether select() can wait for output: at a hang-up it would never wait again."""
        poller = select.poll()
        poller.register(self._our_end, select.POLLIN)
        return not any(state & (select.POLLHUP | select.POLLERR) for _, state in poller.poll(0))

    def _send(self, pressed: bytes) -> float:
        """Pass keys on; if one ended an answer, when that was."""
        echoes, by_line = self._mode()
        if by_line and (m := _ENTER.search(pressed)):
            type_ahead(pressed[m.end():])  # pasted after the answer
            pressed = pressed[:m.end()]
            self._line = ""
            if echoes and m[0] != b"\x04":
                self._echo_until = time.monotonic() + _ECHO_SECS
        with contextlib.suppress(BlockingIOError):
            # Enter is a carriage return; the server's terminal makes it a newline if it should.
            os.write(self._our_end, pressed.replace(b"\n", b"\r"))
        return time.monotonic() if by_line and _ENTER.search(pressed) else 0

    def _show(self, text: str) -> None:
        with contextlib.suppress(OSError):
            os.write(self._tty, text.encode(errors="replace"))
