# Copyright 2026 Phil Pennock — see LICENSE file.

"""Reading from the user, a line or a key at a time, across Ctrl-Z and `fg`.

Python turns readline's own signal handling off, so nothing puts the
terminal back into readline's mode after a stop: the shell leaves it in line
mode, where Tab and the arrow keys are dead and, if the shell runs with
`-icrnl`, Enter only echoes `^M`.  Python's readline module exposes no way to
set the mode again, so a stop or a resume during a prompt abandons the
`input()` call and starts another, with what was typed put back.

The handlers are installed only while a prompt is open.  At any other time
the terminal is not in readline's mode and the default actions are right.

`keys()` is for a command that shows things live and takes single keys
meanwhile.  Its terminal mode must not outlast it, a stop, or a prompt that
opens in between because the server asks something.
"""

from __future__ import annotations

import errno
import os
import re
import select
import signal
import sys
import termios
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from types import FrameType


def leave_job_signals_to_main() -> None:
    """Call first in any thread that lives while a prompt is open.

    The kernel gives a signal to any one thread that does not block it, and only the main
    thread's wait for a key can act on these; delivered elsewhere, a resume goes unnoticed.
    """
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTSTP, signal.SIGCONT})


class _JobSignal(Exception):
    """A stop or a resume arrived while a prompt was open."""

    def __init__(self, signum: int, typed: str) -> None:
        super().__init__(signum)
        self.signum = signum
        self.typed = typed


@contextmanager
def _job_signals_raise() -> Generator[None]:
    from .completion import current_input  # it imports the commands, which import us

    armed = True

    def handler(signum: int, frame: FrameType | None) -> None:
        nonlocal armed
        # Raise only out of input() itself.  In a readline callback (the completer, the hook
        # that puts text back) Python discards the exception and the callback is cut short.
        if armed and frame is not None and frame.f_code is _read_line.__code__:
            armed = False  # a second signal must not interrupt the clean-up
            raise _JobSignal(signum, current_input())

    # SIGCONT too: SIGSTOP cannot be caught, so only the resume shows it.
    # A signal the parent ignores stays ignored (a shell without job control).
    signals = [s for s in (signal.SIGTSTP, signal.SIGCONT) if signal.getsignal(s) is signal.SIG_DFL]
    try:
        for s in signals:
            signal.signal(s, handler)
        yield
    finally:
        armed = False
        for s in signals:
            signal.signal(s, signal.SIG_DFL)


def _in_foreground(tty: int | None = None) -> bool:
    try:
        return os.tcgetpgrp(sys.stdin.fileno() if tty is None else tty) == os.getpgrp()
    except OSError:  # not our controlling terminal, so no job control
        return True


def _wait_for_foreground(tty: int | None = None) -> None:
    """Stop, as a background job reading the terminal does, until in the foreground.

    readline saves the terminal's mode when a prompt opens and restores it at the end.  In
    the background (after `bg`) it would save the mode of the shell's own line editor.
    """
    # Bounded because the kernel ignores the stop when no shell is left to resume us.
    for _ in range(10):
        if _in_foreground(tty):
            return
        signal.raise_signal(signal.SIGTTIN)


_typed_ahead: list[str] = []


def type_ahead(typed: bytes) -> None:
    """Keep keys that were read while looking for others, for the next prompt."""
    if typed and sys.stdin.isatty():
        _typed_ahead.append(typed.decode(errors="replace").replace("\r", "\n"))


def read_line(prompt: str, on_resume: Callable[[], str] | None = None) -> str:
    """`input()`, but usable again after the process is stopped and resumed.

    on_resume gives a line to show above the prompt when it comes back.
    """
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return input(prompt)
    if _typed_ahead:
        line, newline, rest = "".join(_typed_ahead).partition("\n")
        _typed_ahead[:] = [rest] if rest else []
        if newline:
            print(prompt + line)
            return line
        from .completion import schedule_restore_input
        _typed_ahead.clear()
        schedule_restore_input(line)
    with _no_keys():
        return _read_line(prompt, on_resume)


def _read_line(prompt: str, on_resume: Callable[[], str] | None) -> str:
    from .completion import schedule_restore_input

    resumed = False
    while True:
        _wait_for_foreground()
        if resumed and on_resume is not None:
            print(on_resume())
        try:
            with _job_signals_raise():
                return input(prompt)
        except _JobSignal as e:
            # readline has now restored the terminal, so the shell gets it clean.
            if e.signum == signal.SIGTSTP:
                signal.raise_signal(signal.SIGTSTP)  # stops here until resumed
            if e.typed:
                schedule_restore_input(e.typed)
            # Draw over the old prompt if nothing else was printed meanwhile.
            sys.stdout.write("\r")
            sys.stdout.flush()
            resumed = True


# ── single keys ────────────────────────────────────────────────────────

# What an arrow or function key, or Alt with a key, sends.  Without its end if that is still to come.
_ESCAPE = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*(?P<csi>[@-~])?|O(?P<ss3>.)?|(?P<alt>.))?", re.DOTALL)
_ESCAPE_SECS = 0.05  # for the rest of one to arrive

_open_keys: Keys | None = None


class Keys:
    """The terminal, giving each key as it is pressed and echoing none.  Made by keys()."""

    def __init__(self, tty: int | None = None) -> None:
        self._fd = sys.stdin.fileno() if tty is None else tty
        self._discard = tty is None
        self._saved = termios.tcgetattr(self._fd)
        self._signals: list[signal.Signals] = []
        self._on = False

    def pressed(self) -> str:
        """The keys pressed since the last call, without those that send an escape sequence."""
        data = self._read(0)
        while (tail := data.rfind(b"\x1b")) >= 0 and (m := _ESCAPE.match(data, tail)) \
                and m.lastgroup is None and (more := self._read(_ESCAPE_SECS)):
            data += more
        return _ESCAPE.sub(b"", data).decode(errors="replace")

    def read_all(self) -> bytes:
        """The keys pressed since the last call, just as the terminal sends them."""
        data = b""
        while more := self._read(0):
            data += more
        return data

    def _read(self, secs: float) -> bytes:
        if not select.select([self._fd], [], [], secs)[0]:
            return b""
        try:
            data = os.read(self._fd, 1024)
        except OSError:
            data = b""
        if not data:  # readable but empty: the terminal has gone, as at Ctrl-D
            raise EOFError
        return data

    def start(self) -> None:
        _wait_for_foreground(self._fd)
        self._on = True
        # A signal the parent ignores stays ignored (a shell without job control).
        self._signals = [s for s in (signal.SIGTSTP, signal.SIGCONT) if signal.getsignal(s) is signal.SIG_DFL]
        for s in self._signals:
            signal.signal(s, self._on_job_signal)
        self._set_mode()

    def finish(self) -> None:
        """Give the terminal back as it was."""
        self._on = False
        self._set_mode()
        for s in self._signals:
            signal.signal(s, signal.SIG_DFL)
        if self._discard:  # keys not looked at yet are not meant for the prompt
            termios.tcflush(self._fd, termios.TCIFLUSH)

    def _on_job_signal(self, signum: int, frame: FrameType | None) -> None:
        if signum == signal.SIGTSTP:
            on, self._on = self._on, False
            self._set_mode()  # the shell gets it as it was
            signal.signal(signal.SIGTSTP, signal.SIG_DFL)
            signal.raise_signal(signal.SIGTSTP)  # stops here until resumed
            signal.signal(signal.SIGTSTP, self._on_job_signal)
            self._on = on
        # SIGSTOP cannot be caught, so on SIGCONT too: the shell may have changed the mode since.
        if self._on:
            _wait_for_foreground(self._fd)
            self._set_mode()

    def _set_mode(self) -> None:
        iflag, oflag, cflag, lflag, ispeed, ospeed, cc = self._saved
        if self._on:
            lflag &= ~(termios.ICANON | termios.ECHO)
            cc = list(cc)
            cc[termios.VMIN], cc[termios.VTIME] = 1, 0
        mode = [iflag, oflag, cflag, lflag, ispeed, ospeed, cc]
        while True:
            try:
                termios.tcsetattr(self._fd, termios.TCSANOW, mode)
                return
            except termios.error as e:
                if e.args[0] != errno.EINTR:
                    return  # the terminal has gone; there is nothing to put right


@contextmanager
def keys(tty: int | None = None) -> Generator[Keys | None]:
    """Take single keys from the terminal for a while; None if standard input is not ours to read.

    With `tty`, take them from there, and stop until we are in the foreground if we are not.
    Keys that are not looked at then stay for whoever reads next.  Ctrl-C and Ctrl-Z are
    signals still, not keys."""
    global _open_keys
    if tty is None and not (sys.stdin.isatty() and _in_foreground()):
        yield None
        return
    with _no_keys():
        outer = _open_keys
        try:
            k = Keys(tty)
        except termios.error:  # the terminal has gone
            yield None
            return
        try:
            _open_keys = k
            k.start()
            yield k
        finally:
            _open_keys = outer
            k.finish()


@contextmanager
def _no_keys() -> Generator[None]:
    """A prompt while keys() is in use needs the terminal's own mode."""
    k = _open_keys
    if k is None:
        yield
        return
    k.finish()
    try:
        yield
    finally:
        k.start()
