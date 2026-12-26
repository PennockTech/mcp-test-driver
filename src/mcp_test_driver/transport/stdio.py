# Copyright 2026 Phil Pennock — see LICENSE file.

"""MCP over a subprocess's stdin/stdout."""

from __future__ import annotations

import json
import os
import queue
import select
import signal
import subprocess
import threading
import time
from collections import deque
from collections.abc import Mapping
from typing import IO, TYPE_CHECKING, Any

from ..color import bold_err, dim, eprint, red
from ..lineinput import leave_job_signals_to_main
from ..messages import Payload, expand
from ..sanitize import sanitize
from .base import (
    DEFAULT_TIMEOUT,
    MAX_LINE_BYTES,
    AuthProvider,
    ConnectionClosed,
    ReceiveTimeout,
    TransportError,
    TransportKind,
    WireProfile,
    trace_info,
    trace_recv,
    trace_send,
)
from .terminal import ServerTerminal, start_server

if TYPE_CHECKING:
    from ..net import NetConfig

# While blocked waiting for stdout we wake this often to show stderr lines,
# so they appear promptly but are printed by the main thread only.
_STDERR_FLUSH_INTERVAL = 0.2
# How many messages one poll() returns at most.
_POLL_MESSAGES = 1000
_STUCK = "Interrupted while the server was not reading its input; /reconnect starts it again"
# How long to wait, after the server closes stdout, for its exit status.
EOF_EXIT_GRACE = 1.0


def _frame(payload: Payload) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode() + b"\n"


def _stderr_reader(pipe: IO[bytes], out: queue.Queue[str]) -> None:
    leave_job_signals_to_main()
    try:
        for raw_line in pipe:
            out.put(raw_line.decode("utf-8", errors="replace").rstrip("\r\n"))
    except (OSError, ValueError):
        pass  # pipe closed


class StdioTransport:
    """MCP transport over subprocess stdin/stdout.

    Reads use select() on the raw stdout fd plus our own line buffer, so a
    timeout holds even if the server writes a partial line and stalls.

    The server has a session and a terminal of its own (terminal.py), so that
    Ctrl-C interrupts our wait and not the server.
    """

    kind: TransportKind = "stdio"
    # HTTP-only parts of the Transport protocol.
    url: str | None = None
    net: NetConfig | None = None
    auth: AuthProvider | None = None

    def __init__(self, command: list[str], *, timeout: float = DEFAULT_TIMEOUT) -> None:
        self._command = command
        self.timeout = timeout
        self.trace = True
        self.wire = WireProfile(sessions=False)
        self._proc: subprocess.Popen[bytes] | None = None
        self._terminal: ServerTerminal | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_q: queue.Queue[str] = queue.Queue()
        self._buf = bytearray()
        self._discarding = False
        self._eof_told = False
        self._stuck = False  # a write was interrupted, so its rest may be missing
        self._ready: deque[Any] = deque()
        # Counts batches received, for diagnostics.
        self.batches_received = 0
        self._launch()

    # ── lifecycle ──────────────────────────────────────────────────────

    def _launch(self) -> None:
        try:
            self._proc, self._terminal = start_server(self._command)
        except FileNotFoundError:
            raise TransportError(f"Command not found: {self._command[0]}") from None
        except PermissionError:
            raise TransportError(f"Permission denied: {self._command[0]}") from None
        except OSError as e:
            raise TransportError(f"Cannot start {self._command[0]}: {e}") from None
        self._buf.clear()
        self._discarding = False
        self._eof_told = False
        self._stuck = False
        self._ready.clear()
        if self._proc.stderr is not None:
            self._stderr_thread = threading.Thread(
                target=_stderr_reader,
                args=(self._proc.stderr, self._stderr_q),
                daemon=True,
            )
            self._stderr_thread.start()

    @property
    def session_id(self) -> str | None:
        return None

    @property
    def command(self) -> tuple[str, ...]:
        """The command line that starts the server.  Its arguments may hold a token: never print it."""
        return tuple(self._command)

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc else None

    def describe(self) -> str:
        return "stdio: " + " ".join(self._command)

    def brief(self) -> str:
        return f"stdio: {os.path.basename(self._command[0])}"  # its arguments may hold a token

    def returncode(self) -> int | None:
        return self._proc.poll() if self._proc else None

    def _exit_status_after_eof(self) -> int | None:
        # stdout reaches EOF a moment before the exit is reapable, so poll()
        # alone often misses the status; a server that closed stdout but keeps
        # running gets reported without one rather than holding us up.
        if self._proc is None:
            return None
        try:
            return self._proc.wait(timeout=EOF_EXIT_GRACE)
        except subprocess.TimeoutExpired:
            return None

    def close(self) -> None:
        if self._proc is None:
            return
        proc = self._proc
        self._proc = None
        if self._stuck:
            self._signal_group(proc, signal.SIGTERM)  # else closing its stdin could wait for ever
        if proc.stdin:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if self._terminal is not None and self._terminal.asking:
            self._terminal.close()  # it waits for a user who will not answer
        # Spec shutdown sequence: close stdin, then SIGTERM, then SIGKILL.
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self._signal_group(proc, signal.SIGTERM)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._signal_group(proc, signal.SIGKILL)
                proc.wait()
        if self._terminal is not None:
            self._terminal.close()
            self._terminal = None
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=1)
            self._stderr_thread = None
        self.flush_stderr()

    @staticmethod
    def _signal_group(proc: subprocess.Popen[bytes], sig: signal.Signals) -> None:
        """Signal the server and what it started: a wrapper such as npx may not pass the signal on."""
        if proc.poll() is None:  # else its number may be another's by now
            try:
                os.killpg(proc.pid, sig)
                os.killpg(proc.pid, signal.SIGCONT)  # one that is stopped would not notice
            except OSError:
                pass

    def reconnect(self) -> None:
        eprint(bold_err("Restarting server process..."))
        self.close()
        self._launch()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    # ── I/O ────────────────────────────────────────────────────────────

    def send(self, payload: Payload, *, headers: Mapping[str, str] | None = None) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise TransportError("Not connected")
        trace_send(payload, show=self.trace)
        self._write(proc.stdin, _frame(payload))

    def send_bytes(self, data: bytes) -> None:
        """Write raw bytes plus a newline, for malformed-input testing."""
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise TransportError("Not connected")
        if self.trace:
            trace_info(f"raw write: {sanitize(data.decode('utf-8', errors='replace'))}")
        self._write(proc.stdin, data.rstrip(b"\n") + b"\n")

    def _write(self, pipe: IO[bytes], data: bytes) -> None:
        if self._stuck:
            raise TransportError(_STUCK)
        try:
            pipe.write(data)
            pipe.flush()
        except BrokenPipeError:
            raise ConnectionClosed("Server process has exited") from None
        except OSError as e:
            raise TransportError(f"Write error: {e}") from None
        except KeyboardInterrupt:
            # The pipe is full, or the write would have been over at once.
            self._stuck = True
            raise TransportError(_STUCK) from None

    def flush_stderr(self) -> None:
        while True:
            try:
                text = self._stderr_q.get_nowait()
            except queue.Empty:
                return
            text = sanitize(text)
            if text:
                eprint(dim(f"[server stderr] {text}"))

    def receive(self, timeout: float | None = None) -> Any:
        if timeout is None:
            timeout = self.timeout
        deadline = time.monotonic() + timeout
        looked = False  # even with no time to wait, take what is there already
        while True:
            if self._ready:
                return self._ready.popleft()
            line = self._take_line()
            if line is not None:
                self._decode(line)
                continue
            self.flush_stderr()
            remaining = deadline - time.monotonic()
            if remaining <= 0 and looked:
                raise ReceiveTimeout(f"Server did not respond within {timeout:g}s")
            looked = True
            self._fill(min(remaining, _STDERR_FLUSH_INTERVAL))
            deadline += self._ask_user(waiting=timeout > 0)  # the user may take their time

    # ── the server's terminal ──────────────────────────────────────────

    def _ask_user(self, *, waiting: bool) -> float:
        """If the server asks something at its terminal, let the user answer; how many seconds that took."""
        terminal = self._terminal
        if terminal is None or self._has_more() or not terminal.wants_the_user(waiting=waiting):
            return 0
        try:
            return terminal.converse(self._has_more)
        except KeyboardInterrupt:
            if waiting:
                raise
            return 0  # the prompt is what Ctrl-C asks for, and it comes next

    def _has_more(self) -> bool:
        self.flush_stderr()
        return b"\n" in self._buf or bool(select.select([self._fd()], [], [], 0)[0])

    def poll(self) -> list[Any]:
        """What has arrived, up to a limit.  That the server has gone is raised once, after its last message."""
        out: list[Any] = []
        while not self._eof_told and len(out) < _POLL_MESSAGES:
            try:
                out.append(self.receive(timeout=0))
            except ReceiveTimeout:
                break
            except ConnectionClosed:
                if out:
                    break
                self._eof_told = True
                raise
        return out

    def _fd(self) -> int:
        proc = self._proc
        if proc is None or proc.stdout is None:
            raise TransportError("Not connected")
        return proc.stdout.fileno()

    def _fill(self, wait: float) -> None:
        fd = self._fd()
        try:
            ready, _, _ = select.select([fd], [], [], max(wait, 0))
        except (ValueError, OSError) as e:
            raise ConnectionClosed(f"Server stdout unavailable: {e}") from None
        if not ready:
            return
        try:
            chunk = os.read(fd, 65536)
        except OSError as e:
            raise TransportError(f"Read error: {e}") from None
        if not chunk:
            self.flush_stderr()
            if self._buf.strip() and not self._discarding:
                # A final message without its newline; still deliver it.
                line = bytes(self._buf)
                self._buf.clear()
                self._decode(line)
                return
            code = self._exit_status_after_eof()
            if self._terminal is not None:
                self._terminal.last_words()
            detail = f" (exit status {code})" if code is not None else ""
            raise ConnectionClosed(f"Server closed its stdout{detail}")
        self._buf += chunk

    def _take_line(self) -> bytes | None:
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                if len(self._buf) > MAX_LINE_BYTES:
                    if not self._discarding:
                        eprint(red(f"Server sent a line over {MAX_LINE_BYTES} octets; discarding"))
                    self._discarding = True
                    self._buf.clear()
                return None
            if self._discarding or nl > MAX_LINE_BYTES:
                if not self._discarding:
                    eprint(red(f"Server sent a line over {MAX_LINE_BYTES} octets; discarding"))
                self._discarding = False
                del self._buf[: nl + 1]
                continue
            line = bytes(self._buf[:nl])
            del self._buf[: nl + 1]
            if line.strip():
                return line

    def _decode(self, line: bytes) -> None:
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            eprint(red(f"Malformed JSON from server: {e}"))
            eprint(red(f"  Raw line: {sanitize(repr(line[:200]))}"))
            return
        trace_recv(obj, show=self.trace)
        items, is_batch = expand(obj)
        if is_batch:
            self.batches_received += 1
        self._ready.extend(items)
        if self._terminal is not None and any(isinstance(m, dict) and "method" not in m for m in items):
            self._terminal.answered()
