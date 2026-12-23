# Copyright 2026 Phil Pennock — see LICENSE file.

"""Reading a line from the user, across Ctrl-Z and `fg`.

Python turns readline's own signal handling off, so nothing puts the
terminal back into readline's mode after a stop: the shell leaves it in line
mode, where Tab and the arrow keys are dead and, if the shell runs with
`-icrnl`, Enter only echoes `^M`.  Python's readline module exposes no way to
set the mode again, so a stop or a resume during a prompt abandons the
`input()` call and starts another, with what was typed put back.

The handlers are installed only while a prompt is open.  At any other time
the terminal is not in readline's mode and the default actions are right.
"""

from __future__ import annotations

import os
import signal
import sys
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
        if armed and frame is not None and frame.f_code is read_line.__code__:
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


def _wait_for_foreground() -> None:
    """Stop, as a background job reading the terminal does, until in the foreground.

    readline saves the terminal's mode when a prompt opens and restores it at the end.  In
    the background (after `bg`) it would save the mode of the shell's own line editor.
    """
    # Bounded because the kernel ignores the stop when no shell is left to resume us.
    for _ in range(10):
        try:
            if os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp():
                return
        except OSError:  # not our controlling terminal, so no job control
            return
        signal.raise_signal(signal.SIGTTIN)


def read_line(prompt: str, on_resume: Callable[[], str] | None = None) -> str:
    """`input()`, but usable again after the process is stopped and resumed.

    on_resume gives a line to show above the prompt when it comes back.
    """
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return input(prompt)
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
