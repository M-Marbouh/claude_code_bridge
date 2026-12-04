"""
Codex dual-window bridge
Sends commands to Codex, supports tmux and WezTerm.
"""

from __future__ import annotations

import argparse
import json
import os
import selectors
import signal
import stat
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from terminal import TmuxBackend, WeztermBackend


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(0.0, value)


def _resolve_launcher_pid(initial_parent_pid: int) -> int:
    """The launcher process this bridge belongs to, 0 when it no longer exists.

    The launcher exports `CCB_PARENT_PID` before starting the bridge, so a bridge
    started with `start_new_session=True` can still name its owner. Manual runs
    fall back to the parent pid captured at startup; pid 1 there means the process
    was already reparented to init and has no owner left.
    """
    raw = (os.environ.get("CCB_PARENT_PID") or "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return initial_parent_pid if initial_parent_pid > 1 else 0


def _orphan_reason(runtime_dir: Path, launcher_pid: int) -> str:
    """Why this bridge has no reason to keep running, or "" while it has one.

    Cheap on purpose (one stat plus getppid): it runs on every loop iteration
    that returned no request, and again on a monotonic interval.
    """
    try:
        runtime_present = runtime_dir.exists()
    except OSError:
        runtime_present = False
    if not runtime_present:
        return f"runtime directory {runtime_dir} is gone"
    if launcher_pid <= 0:
        return "launcher process is already gone"
    parent_pid = os.getppid()
    if parent_pid != launcher_pid:
        return f"launcher {launcher_pid} is gone (parent pid is now {parent_pid})"
    return ""


class PersistentFifoReader:
    """Holds the input FIFO's read end open for the bridge's whole lifetime.

    Re-opening the FIFO on every iteration left a window with no reader while
    the bridge slept, so a writer racing into it blocked or failed. Holding the
    read end -- plus a keepalive write end so EOF is never observed when senders
    disconnect -- removes that window entirely.

    Port of the upstream (bfly123 v6) `PersistentFifoReader` with deliberate
    differences: both opens are nonblocking (a blocking O_WRONLY would hang the
    bridge when the FIFO was replaced), no provider logging dependencies, a
    missing FIFO sleeps the full poll timeout instead of spinning at 20 Hz, and
    an unterminated fragment is discarded once its writer stops sending.

    That last point is the price of the keepalive end: EOF never arrives, so a
    writer that died mid-line would otherwise leave a partial fragment in the
    buffer that gets glued to the NEXT writer's valid line and takes both down.
    One line is written in immediate succession (`codex_comm.py`), so a
    multi-second silence mid-line means the writer is gone.
    """

    def __init__(self, fifo_path: Path, log: Callable[[str], None], *, fragment_timeout: float):
        self._path = fifo_path
        self._log = log
        self._fragment_timeout = fragment_timeout
        self._read_fd: int | None = None
        self._keepalive_fd: int | None = None
        self._selector: selectors.BaseSelector | None = None
        self._buffer = b""
        self._buffer_changed_at = time.monotonic()

    def _ensure_open(self) -> bool:
        if self._read_fd is not None:
            return True
        if not self._path.exists():
            return False
        try:
            if not stat.S_ISFIFO(os.stat(str(self._path)).st_mode):
                # A regular file here would always be "readable", so `select`
                # would return at once forever: exactly the 20 Hz spin this
                # reader exists to remove.
                self._log(f"error: {self._path} is not a fifo")
                return False
        except OSError:
            return False
        # Nonblocking: with no writer attached, a blocking open() never returns.
        try:
            read_fd = os.open(str(self._path), os.O_RDONLY | os.O_NONBLOCK)
        except OSError as exc:
            self._log(f"error: fifo open (read) failed: {exc}")
            return False
        try:
            # Also nonblocking: this process holds a reader, so O_WRONLY would be
            # safe, but a FIFO replaced since the read open answers ENXIO.
            keepalive_fd = os.open(str(self._path), os.O_WRONLY | os.O_NONBLOCK)
        except OSError as exc:
            os.close(read_fd)
            self._log(f"error: fifo open (keepalive) failed: {exc}")
            return False
        selector = selectors.DefaultSelector()
        try:
            selector.register(read_fd, selectors.EVENT_READ)
        except PermissionError:
            # `poll()` is not available everywhere; `select()` is.
            selector.close()
            selector = selectors.SelectSelector()
            try:
                selector.register(read_fd, selectors.EVENT_READ)
            except OSError as exc:
                selector.close()
                os.close(read_fd)
                os.close(keepalive_fd)
                self._log(f"error: fifo selector register failed: {exc}")
                return False
        except OSError as exc:
            selector.close()
            os.close(read_fd)
            os.close(keepalive_fd)
            self._log(f"error: fifo selector register failed: {exc}")
            return False
        self._read_fd = read_fd
        self._keepalive_fd = keepalive_fd
        self._selector = selector
        return True

    def _pop_line(self) -> str | None:
        while b"\n" in self._buffer:
            raw, self._buffer = self._buffer.split(b"\n", 1)
            if not raw.strip():
                continue
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                # One bad line must not poison the rest of the buffer.
                self._log(f"error: dropping non-utf8 request line: {exc}")
                continue
        return None

    def _has_fragment(self) -> bool:
        """Bytes buffered with no newline yet: a line whose writer is mid-write."""
        return bool(self._buffer) and b"\n" not in self._buffer

    def _fragment_deadline_left(self) -> float | None:
        """Seconds until the pending fragment ages out, or None when there is none.

        The stamp is set ONLY when bytes arrive, so this is "time since the last
        byte of the fragment" -- which is what a writer that died mid-line looks
        like.
        """
        if not self._has_fragment():
            return None
        return max(0.0, self._buffer_changed_at + self._fragment_timeout - time.monotonic())

    def _drop_stale_fragment(self) -> None:
        """Discard a partial line whose writer clearly stopped mid-line.

        Deliberately no attempt to re-sync on a `{` character: a duplicate or
        invented request is worse than a dropped one.
        """
        left = self._fragment_deadline_left()
        if left is None or left > 0:
            return
        dropped = len(self._buffer)
        self._buffer = b""
        self._log(f"error: dropping incomplete request fragment ({dropped} bytes)")

    def read_line(self, timeout: float) -> str | None:
        """Wait up to `timeout` seconds for one complete line."""
        self._drop_stale_fragment()
        line = self._pop_line()
        if line is not None:
            return line
        if not self._ensure_open():
            # No FIFO (deleted, or not created yet). Sleep the full poll timeout:
            # upstream sleeps 0.05 s here, which spins at 20 Hz for the whole
            # life of a leaked bridge.
            if timeout > 0:
                time.sleep(timeout)
            return None
        assert self._selector is not None and self._read_fd is not None
        # A pending fragment must not outlive its deadline just because the poll
        # timeout is longer: wake at whichever comes first.
        wait = timeout
        deadline_left = self._fragment_deadline_left()
        if deadline_left is not None:
            wait = min(timeout, deadline_left)
        self._selector.select(max(0.0, wait))
        # BEFORE appending anything new: bytes that arrive after the deadline
        # must never be glued onto an expired fragment. (Bytes that arrive
        # BEFORE the deadline are still joined -- no re-sync, by design.)
        self._drop_stale_fragment()
        try:
            chunk = os.read(self._read_fd, 65536)
        except BlockingIOError:
            return None
        except OSError as exc:
            self._log(f"error: fifo read failed: {exc}")
            self.close()
            return None
        if chunk:
            self._buffer += chunk
            self._buffer_changed_at = time.monotonic()
            return self._pop_line()
        # Empty read is EOF, which the keepalive write end should make
        # unreachable. If it happens (the FIFO was replaced), drop the fds so
        # the next call retries the open instead of spinning on a ready fd.
        self._log("error: fifo reached EOF; reopening on the next attempt")
        self.close()
        return None

    def close(self) -> None:
        if self._selector is not None:
            with suppress(Exception):
                self._selector.close()
            self._selector = None
        for attr in ("_read_fd", "_keepalive_fd"):
            fd = getattr(self, attr)
            if fd is not None:
                with suppress(OSError):
                    os.close(fd)
                setattr(self, attr, None)


class TerminalCodexSession:
    """Inject commands to Codex CLI via terminal session"""

    def __init__(self, terminal_type: str, pane_id: str):
        self.terminal_type = terminal_type
        self.pane_id = pane_id
        self.backend = WeztermBackend() if terminal_type == "wezterm" else TmuxBackend()

    def send(self, text: str) -> None:
        command = text.replace("\r", " ").replace("\n", " ").strip()
        if command:
            self.backend.send_text(self.pane_id, command)


class DualBridge:
    """Claude ↔ Codex bridge main process"""

    def __init__(self, runtime_dir: Path, session_id: str, *, launcher_pid: int):
        self.runtime_dir = runtime_dir
        self.session_id = session_id
        self.launcher_pid = launcher_pid
        self.input_fifo = self.runtime_dir / "input.fifo"
        self.history_dir = self.runtime_dir / "history"
        self.history_file = self.history_dir / "session.jsonl"
        self.bridge_log = self.runtime_dir / "bridge.log"
        self.codex_session: TerminalCodexSession | None = None

        # Nothing may happen before this check: `history_dir.mkdir(parents=True)`
        # would RECREATE a runtime dir the launcher already deleted, and opening
        # the FIFO can block. An orphaned bridge must exit without touching disk.
        self._exit_reason = _orphan_reason(self.runtime_dir, self.launcher_pid)
        if self._exit_reason:
            self._running = False
            return

        # `parents=False`: the runtime dir is the launcher's to own, never ours.
        self.history_dir.mkdir(parents=False, exist_ok=True)

        terminal_type = os.environ.get("CODEX_TERMINAL", "tmux")
        pane_id = os.environ.get("CODEX_WEZTERM_PANE") if terminal_type == "wezterm" else os.environ.get("CODEX_TMUX_SESSION")
        if not pane_id:
            raise RuntimeError(f"Missing {'CODEX_WEZTERM_PANE' if terminal_type == 'wezterm' else 'CODEX_TMUX_SESSION'} environment variable")

        self.codex_session = TerminalCodexSession(terminal_type, pane_id)
        self._running = True
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

    def _handle_signal(self, signum: int, _: Any) -> None:
        self._running = False
        self._log_console(f"⚠️ Received signal {signum}, exiting...")

    @staticmethod
    def _clamp(value: float, low: float, high: float) -> float:
        return max(low, min(high, value))

    def _make_reader(self) -> PersistentFifoReader:
        """The input reader for one run; a seam so tests can inject a failing one."""
        fragment_timeout = self._clamp(_env_float("CCB_BRIDGE_FRAGMENT_TIMEOUT_S", 2.0), 0.1, 30.0)
        return PersistentFifoReader(self.input_fifo, self._log_bridge, fragment_timeout=fragment_timeout)

    def run(self) -> int:
        if self._exit_reason:
            self._log_console(f"👋 Codex bridge exiting: {self._exit_reason}")
            return 0

        self._log_console("🔌 Codex bridge started, waiting for Claude commands...")
        # CCB_BRIDGE_IDLE_SLEEP is still accepted from the environment but no
        # longer drives the loop: the FIFO read itself blocks for the timeout.
        # The floor keeps a zero (or tiny) timeout from turning the loop into a
        # spin; 0.05 s is the old idle sleep, so it never gets FASTER than before.
        # The ceiling stops a typo from parking the loop so long that the
        # lifecycle check below is the only thing still running.
        poll_timeout = self._clamp(_env_float("CCB_BRIDGE_POLL_TIMEOUT", 1.0), 0.05, 5.0)
        error_backoff_min = _env_float("CCB_BRIDGE_ERROR_BACKOFF_MIN", 0.05)
        error_backoff_max = _env_float("CCB_BRIDGE_ERROR_BACKOFF_MAX", 0.2)
        error_backoff = max(0.0, min(error_backoff_min, error_backoff_max))
        reader = self._make_reader()
        exit_reason = ""
        try:
            while self._running:
                # FIRST, and on EVERY iteration: an orphan must exit whether the
                # read succeeded, returned nothing, or raised. Gating this on the
                # read result would let a persistent read/selector error keep a
                # leaked bridge alive forever. It costs one stat plus getppid.
                exit_reason = _orphan_reason(self.runtime_dir, self.launcher_pid)
                if exit_reason:
                    break

                line: str | None = None
                try:
                    line = reader.read_line(poll_timeout)
                except KeyboardInterrupt:
                    self._running = False
                    break
                except Exception as exc:
                    self._log_console(f"❌ Failed to read request: {exc}")
                    self._log_bridge(f"error: read failed: {exc}")
                    if error_backoff:
                        time.sleep(error_backoff)
                    continue
                if not self._running or line is None:
                    continue

                payload = self._parse_line(line)
                if payload is None:
                    continue
                try:
                    self._process_request(payload)
                    error_backoff = max(0.0, min(error_backoff_min, error_backoff_max))
                except KeyboardInterrupt:
                    self._running = False
                except Exception as exc:
                    self._log_console(f"❌ Failed to process message: {exc}")
                    self._log_bridge(f"error: {exc}")
                    if error_backoff:
                        time.sleep(error_backoff)
                    if error_backoff_max:
                        error_backoff = min(error_backoff_max, max(error_backoff_min, error_backoff * 2))
        finally:
            reader.close()

        if exit_reason:
            self._log_console(f"👋 Codex bridge exiting: {exit_reason}")
            self._log_bridge(f"exit: {exit_reason}")
        else:
            self._log_console("👋 Codex bridge exited")
        return 0

    def _parse_line(self, line: str) -> dict[str, Any] | None:
        """One JSON object per line; a line that is not JSON is dropped and logged."""
        if not line.strip():
            return None
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            self._log_bridge(f"error: dropping unparseable request line: {exc}")
            return None
        if not isinstance(payload, dict):
            self._log_bridge("error: dropping request line that is not a JSON object")
            return None
        return payload

    def _process_request(self, payload: dict[str, Any]) -> None:
        content = payload.get("content", "")
        marker = payload.get("marker") or self._generate_marker()

        timestamp = self._timestamp()
        self._log_bridge(json.dumps({"marker": marker, "question": content, "time": timestamp}, ensure_ascii=False))
        self._append_history("claude", content, marker)

        try:
            if self.codex_session is not None:
                self.codex_session.send(content)
        except Exception as exc:
            msg = f"❌ Failed to send to Codex: {exc}"
            self._append_history("codex", msg, marker)
            self._log_console(msg)

    def _append_history(self, role: str, content: str, marker: str) -> None:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "role": role,
            "marker": marker,
            "content": content,
        }
        try:
            with self.history_file.open("a", encoding="utf-8") as handle:
                json.dump(entry, handle, ensure_ascii=False)
                handle.write("\n")
        except Exception as exc:
            self._log_console(f"⚠️ Failed to write history: {exc}")

    def _log_bridge(self, message: str) -> None:
        # Last-resort logger: it cannot report its own failure anywhere, so a
        # failing log write must never take the bridge down with it.
        with suppress(Exception), self.bridge_log.open("a", encoding="utf-8") as handle:
            handle.write(f"{self._timestamp()} {message}\n")

    @staticmethod
    def _timestamp() -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _generate_marker() -> str:
        return f"ask-{int(time.time())}-{os.getpid()}"

    @staticmethod
    def _log_console(message: str) -> None:
        print(message, flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Claude-Codex bridge")
    parser.add_argument("--runtime-dir", required=True, help="Runtime directory")
    parser.add_argument("--session-id", required=True, help="Session ID")
    return parser.parse_args()


def main() -> int:
    # Captured before anything else can change the parent: this is the fallback
    # owner identity for a manually started bridge (no CCB_PARENT_PID).
    initial_parent_pid = os.getppid()
    args = parse_args()
    runtime_dir = Path(args.runtime_dir)
    launcher_pid = _resolve_launcher_pid(initial_parent_pid)
    bridge = DualBridge(runtime_dir, args.session_id, launcher_pid=launcher_pid)
    return bridge.run()


if __name__ == "__main__":
    raise SystemExit(main())
